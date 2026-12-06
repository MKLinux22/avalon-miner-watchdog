import importlib
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.update({
    "LOG_FILE": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": "", "HEARTBEAT_URL": "",
    "MINER_1_NAME": "a", "MINER_1_HOST": "miner-a.invalid", "MINER_1_THRESHOLD_GHS": "3500",
    "MINER_2_NAME": "b", "MINER_2_HOST": "miner-b.invalid", "MINER_2_THRESHOLD_GHS": "2300",
    "REBOOT_COOLDOWN_MIN": "20", "POST_REBOOT_GRACE_MIN": "5",
})
import miner_watchdog as wd  # noqa: E402


def test_miners_from_env():
    assert [(m.name, m.host, m.threshold_ghs) for m in wd.CFG.miners] == [
        ("a", "miner-a.invalid", 3500.0), ("b", "miner-b.invalid", 2300.0)]


@pytest.mark.parametrize("raw,expected", [
    ('{"STATS":[{"MM ID0":{"GHSavg":"4929.1","GHSspd":"5000"}}]}', 5000.0),  # current speed first
    ('{"STATS":[{"MM ID0":{"GHSavg":"4929.1"}}]}', 4929.1),               # fallback: average
    ('{"hashrate": 3200}', 3200.0),
    ("Ver[Nano3s] GHSspd[4800.00] GHSavg[4911.52] Freq[500]", 4800.0),
    ("GHSmm=1234.5", 1234.5),
    ("no numbers here", None),
])
def test_parse_hashrate(raw, expected):
    assert wd.parse_hashrate_ghs(raw) == expected


@pytest.fixture()
def cli(monkeypatch):
    calls = {"reboot": [], "stats": "GHSavg[1000]", "msgs": []}
    monkeypatch.setattr(wd, "get_stats_raw", lambda host: calls["stats"])
    monkeypatch.setattr(wd, "reboot_miner", lambda host: calls["reboot"].append(host))
    monkeypatch.setattr(wd, "send_telegram_message", lambda t: calls["msgs"].append(t))
    return calls


def test_reboot_below_threshold_then_cooldown(cli):
    m, st, t0 = wd.CFG.miners[0], wd.MinerState(), datetime(2026, 1, 1, 12, 0)
    wd.check_miner(m, st, t0)                            # 1st check below: only a warning
    assert cli["reboot"] == []
    wd.check_miner(m, st, t0 + timedelta(minutes=5))     # confirmed -> reboot
    assert cli["reboot"] == ["miner-a.invalid"] and len(cli["msgs"]) == 1
    wd.check_miner(m, st, t0 + timedelta(minutes=8))     # grace period
    wd.check_miner(m, st, t0 + timedelta(minutes=15))    # cooldown
    assert len(cli["reboot"]) == 1
    wd.check_miner(m, st, t0 + timedelta(minutes=26))    # cooldown over, still low
    assert len(cli["reboot"]) == 2


def test_no_reboot_above_threshold(cli):
    cli["stats"] = "GHSavg[4000]"
    wd.check_miner(wd.CFG.miners[0], wd.MinerState(), datetime.now())
    assert cli["reboot"] == []


def test_cli_failure_counts(monkeypatch, cli):
    def boom(host):
        raise wd.CliError("offline")
    monkeypatch.setattr(wd, "get_stats_raw", boom)
    st = wd.MinerState()
    for _ in range(3):
        wd.check_miner(wd.CFG.miners[1], st, datetime.now())
    assert st.consecutive_failures == 3 and cli["reboot"] == []


def test_run_cli_missing_binary():
    old = wd.CFG.cli_path
    object.__setattr__(wd.CFG, "cli_path", "/nonexistent/avalon-nano-cli")  # frozen dataclass
    try:
        with pytest.raises(wd.CliError, match="not found"):
            wd.run_cli("stats", "x")
    finally:
        object.__setattr__(wd.CFG, "cli_path", old)


# Real `avalon-nano-cli stats` output (shortened) of a Nano 3: normal, hung, just booted
STATS_OK = """Statistics information:
  ID = AVANANO0
  Elapsed = 86861
  MM ID0 = HashStatus[1] Ver[nano3-24071801] Elapsed[86869] GHSspd[3192.52] GHSmm[3289.48] GHSavg[3130.74] MGHS[3130.74]
  MM Count = 1
  Nonce Mask = 1
"""
STATS_HUNG = """Statistics information:
  ID = AVANANO0
  Elapsed = 2147661
  Calls = 0
  Wait = 0.000000
  Max = 0.000000
  Min = 99999999.000000
  MM Count = 0
  Nonce Mask = 1
"""
STATS_BOOTING = STATS_OK.replace("Elapsed = 86861", "Elapsed = 23").replace("GHSavg[3130.74]", "GHSavg[0.00]")


def test_hung_miner_detection():
    assert wd.parse_hashrate_ghs(STATS_HUNG) is None and wd.has_no_hashboard_data(STATS_HUNG)
    assert not wd.has_no_hashboard_data(STATS_OK)
    assert wd.parse_uptime_sec(STATS_OK) == 86861 and wd.parse_uptime_sec("GHSavg[1]") is None


def test_hung_miner_is_rebooted_after_n_checks(cli):
    m, st, t0 = wd.CFG.miners[1], wd.MinerState(), datetime(2026, 1, 1, 12, 0)
    cli["stats"] = STATS_HUNG
    wd.check_miner(m, st, t0)
    assert cli["reboot"] == []                           # first check: wait
    wd.check_miner(m, st, t0 + timedelta(minutes=5))
    assert cli["reboot"] == ["miner-b.invalid"] and "MM Count = 0" in cli["msgs"][-1]
    assert "2 checks in a row" in cli["msgs"][-1]
    wd.check_miner(m, st, t0 + timedelta(minutes=10))    # grace/cooldown
    assert len(cli["reboot"]) == 1


def test_hung_counter_resets_on_valid_hashrate(cli):
    m, st, t0 = wd.CFG.miners[1], wd.MinerState(), datetime(2026, 1, 1, 12, 0)
    for k, stats in enumerate([STATS_HUNG, STATS_OK, STATS_HUNG]):
        cli["stats"] = stats
        wd.check_miner(m, st, t0 + timedelta(minutes=5 * k))
    assert cli["reboot"] == []


def test_unknown_output_never_reboots(cli):
    cli["stats"] = "something unexpected"
    st = wd.MinerState()
    for k in range(5):
        wd.check_miner(wd.CFG.miners[1], st, datetime(2026, 1, 1, 12, 0) + timedelta(minutes=5 * k))
    assert cli["reboot"] == []


def test_short_uptime_is_grace_period(cli):
    cli["stats"] = STATS_BOOTING                         # e.g. after a manual reboot
    wd.check_miner(wd.CFG.miners[1], wd.MinerState(), datetime.now())
    assert cli["reboot"] == []


def test_reboot_needs_acknowledgement(monkeypatch):
    monkeypatch.setattr(wd, "run_cli", lambda *a, **k: "Miner rebooting, please wait...")
    wd.reboot_miner("x")
    monkeypatch.setattr(wd, "run_cli", lambda *a, **k: "dial tcp x:4028: connect: connection refused")
    with pytest.raises(wd.CliError, match="acknowledge"):
        wd.reboot_miner("x")


def test_failed_reboot_respects_cooldown(monkeypatch, cli):
    def fail(host):
        raise wd.CliError("no ack")
    monkeypatch.setattr(wd, "reboot_miner", fail)
    m, st, t0 = wd.CFG.miners[0], wd.MinerState(), datetime(2026, 1, 1, 12, 0)
    wd.check_miner(m, st, t0)
    wd.check_miner(m, st, t0 + timedelta(minutes=5))
    wd.check_miner(m, st, t0 + timedelta(minutes=10))
    assert len(cli["msgs"]) == 1 and cli["msgs"][0].startswith("🔴")


def test_current_speed_beats_stale_average(cli):
    # months of uptime: GHSavg still high, but the miner currently only does 900 GH/s
    cli["stats"] = STATS_OK.replace("GHSspd[3192.52]", "GHSspd[900.00]")
    m, st, t0 = wd.CFG.miners[1], wd.MinerState(), datetime(2026, 1, 1, 12, 0)
    assert wd.parse_hashrate_ghs(cli["stats"]) == 900.0
    wd.check_miner(m, st, t0)
    wd.check_miner(m, st, t0 + timedelta(minutes=5))
    assert cli["reboot"] == ["miner-b.invalid"] and "900 GH/s" in cli["msgs"][-1]


def test_single_outliers_never_reboot(cli):
    low = STATS_OK.replace("GHSspd[3192.52]", "GHSspd[900.00]")
    m, st, t0 = wd.CFG.miners[1], wd.MinerState(), datetime(2026, 1, 1, 12, 0)
    for k, stats in enumerate([low, STATS_OK, low, STATS_OK, low]):
        cli["stats"] = stats
        wd.check_miner(m, st, t0 + timedelta(minutes=5 * k))
    assert cli["reboot"] == []

