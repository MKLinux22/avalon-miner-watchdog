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
    ('{"STATS":[{"MM ID0":{"GHSavg":"4929.1","GHSspd":"5000"}}]}', 4929.1),
    ('{"hashrate": 3200}', 3200.0),
    ("Ver[Nano3s] GHSspd[4800.00] GHSavg[4911.52] Freq[500]", 4911.52),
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
    wd.check_miner(m, st, t0)
    assert cli["reboot"] == ["miner-a.invalid"] and len(cli["msgs"]) == 1
    wd.check_miner(m, st, t0 + timedelta(minutes=3))    # grace period
    wd.check_miner(m, st, t0 + timedelta(minutes=10))   # cooldown
    assert len(cli["reboot"]) == 1
    wd.check_miner(m, st, t0 + timedelta(minutes=21))   # cooldown over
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
