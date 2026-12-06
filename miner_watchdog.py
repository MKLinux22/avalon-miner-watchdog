#!/usr/bin/env python3
"""
miner_watchdog.py

Periodically checks the hashrate of one or more Canaan Avalon Nano miners via
the avalon-nano-cli tool. If a miner's hashrate falls below its configured
threshold, exactly that miner is rebooted automatically.

Runs as an endless loop (meant for systemd), writes a rotating log file and
keeps a reboot cooldown per miner, so a miner that is still booting is not
rebooted again and again.

Configuration via environment variables or a .env file next to the script
(see .env.example). Multiple miners are defined with numbered variables:
  MINER_1_NAME=nano3s-office
  MINER_1_HOST=<miner-ip>
  MINER_1_THRESHOLD_GHS=3500
  MINER_2_NAME=nano3-basement
  MINER_2_HOST=<miner-ip>
  MINER_2_THRESHOLD_GHS=2300
  ... the script reads MINER_<N>_* until a number is missing.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent

try:  # optional: systemd's EnvironmentFile= works without python-dotenv
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / ".env")
except ImportError:
    pass


def _get_env_float(name: str, default: float) -> float:
    val = os.getenv(name)
    return float(val) if val not in (None, "") else default


def _get_env_int(name: str, default: int) -> int:
    val = os.getenv(name)
    return int(val) if val not in (None, "") else default


@dataclass(frozen=True)
class Miner:
    name: str
    host: str
    threshold_ghs: float


def _load_miners() -> list[Miner]:
    """Reads MINER_<N>_NAME / MINER_<N>_HOST / MINER_<N>_THRESHOLD_GHS from the
    environment, starting at N=1, until a number is missing. Falls back to the
    single-miner format (MINER_HOST / HASHRATE_THRESHOLD_GHS) if no numbered
    variables are set."""
    miners: list[Miner] = []
    n = 1
    while True:
        host = os.getenv(f"MINER_{n}_HOST")
        if not host:
            break
        name = os.getenv(f"MINER_{n}_NAME", f"miner{n}")
        threshold = _get_env_float(f"MINER_{n}_THRESHOLD_GHS", 3000.0)
        miners.append(Miner(name=name, host=host, threshold_ghs=threshold))
        n += 1

    if not miners:
        legacy_host = os.getenv("MINER_HOST", "")
        if legacy_host:
            miners.append(
                Miner(
                    name="miner1",
                    host=legacy_host,
                    threshold_ghs=_get_env_float("HASHRATE_THRESHOLD_GHS", 3000.0),
                )
            )

    return miners


@dataclass(frozen=True)
class Config:
    miners: list[Miner] = None  # filled in __post_init__
    cli_path: str = os.getenv("AVALON_CLI_PATH", "/usr/local/bin/avalon-nano-cli")
    check_interval_sec: int = _get_env_int("CHECK_INTERVAL_SEC", 300)
    reboot_cooldown_min: int = _get_env_int("REBOOT_COOLDOWN_MIN", 20)
    post_reboot_grace_min: int = _get_env_int("POST_REBOOT_GRACE_MIN", 5)
    cli_timeout_sec: int = _get_env_int("CLI_TIMEOUT_SEC", 20)
    max_consecutive_failures: int = _get_env_int("MAX_CONSECUTIVE_FAILURES", 6)
    # checks in a row below threshold / without hashboard data before rebooting
    # (NO_HASHBOARD_CYCLES is the old name and still accepted)
    low_cycles: int = _get_env_int(
        "LOW_HASHRATE_CYCLES", _get_env_int("NO_HASHBOARD_CYCLES", 2))
    # empty LOG_FILE = log to stdout only (journald)
    log_file: str = os.getenv("LOG_FILE", str(BASE_DIR / "miner_watchdog.log"))
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    telegram_bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    telegram_chat_id: str = os.getenv("TELEGRAM_CHAT_ID", "")
    heartbeat_url: str = os.getenv("HEARTBEAT_URL", "")

    def __post_init__(self):
        object.__setattr__(self, "miners", _load_miners())

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)


CFG = Config()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logger = logging.getLogger("miner_watchdog")
logger.setLevel(getattr(logging, CFG.log_level.upper(), logging.INFO))

_formatter = logging.Formatter(
    fmt="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

if CFG.log_file:
    _file_handler = logging.handlers.RotatingFileHandler(
        CFG.log_file, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    _file_handler.setFormatter(_formatter)
    logger.addHandler(_file_handler)

_console_handler = logging.StreamHandler(sys.stdout)
_console_handler.setFormatter(_formatter)
logger.addHandler(_console_handler)


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

def send_telegram_message(text: str) -> None:
    """Sends a plain text message via the Telegram Bot API.
    No parse_mode (Markdown/HTML) to avoid escaping issues with special
    characters in miner names/values. Errors are only logged, never raised -
    a failed notification must not crash the watchdog."""
    if not CFG.telegram_enabled:
        return

    url = f"https://api.telegram.org/bot{CFG.telegram_bot_token}/sendMessage"
    payload = urllib.parse.urlencode({
        "chat_id": CFG.telegram_chat_id,
        "text": text,
    }).encode("utf-8")

    try:
        req = urllib.request.Request(url, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 200:
                logger.warning("Telegram notification: unexpected status %s", resp.status)
    except urllib.error.URLError as exc:
        logger.warning("Telegram notification failed: %s", exc)


def send_heartbeat(msg: str) -> None:
    """Optional liveness ping (Uptime Kuma push URL, healthchecks.io, ...).
    Never allowed to break the watchdog."""
    if not CFG.heartbeat_url:
        return
    sep = "&" if "?" in CFG.heartbeat_url else "?"
    url = f"{CFG.heartbeat_url}{sep}{urllib.parse.urlencode({'status': 'up', 'msg': msg})}"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            resp.read()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Heartbeat failed: %s", exc)


# ---------------------------------------------------------------------------
# CLI calls
# ---------------------------------------------------------------------------

class CliError(Exception):
    """Raised when an avalon-nano-cli call fails."""


def run_cli(*args: str, timeout: int = CFG.cli_timeout_sec) -> str:
    """Runs avalon-nano-cli with the given arguments and returns stdout."""
    cmd = [CFG.cli_path, *args]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CliError(f"avalon-nano-cli not found at '{CFG.cli_path}': {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CliError(f"timeout after {timeout}s for command: {' '.join(cmd)}") from exc

    if result.returncode != 0:
        raise CliError(
            f"command '{' '.join(cmd)}' failed (exit {result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )

    return result.stdout.strip()


def get_stats_raw(host: str) -> str:
    return run_cli("stats", host)


def reboot_miner(host: str) -> None:
    # avalon-nano-cli exits with 0 even when the reboot fails (it only prints the
    # error). Treat it as success only if the miner acknowledged the command.
    out = run_cli("reboot", host, timeout=CFG.cli_timeout_sec)
    if "rebooting" not in out.lower():
        raise CliError(f"miner did not acknowledge the reboot (output: {out[:200]!r})")


# ---------------------------------------------------------------------------
# Hashrate parsing
# ---------------------------------------------------------------------------

# Preferred key order: the current speed (GHSspd) first. GHSavg/MGHS are the
# average SINCE THE MINER BOOTED - after ~100 days of uptime a drop to 0 would take
# months to fall below the threshold. Single outliers of GHSspd are filtered by
# LOW_HASHRATE_CYCLES (confirmation over several checks).
_PREFERRED_KEYS = ["GHSspd", "GHSavg", "GHSmm", "MGHS", "hashrate", "ghs"]


def _search_json_for_hashrate(obj: Any) -> Optional[float]:
    """Searches a (nested) JSON object case-insensitively for one of the
    known hashrate fields."""
    if isinstance(obj, dict):
        # First check all preferred keys on this level
        lower_map = {k.lower(): k for k in obj.keys()}
        for pref in _PREFERRED_KEYS:
            if pref.lower() in lower_map:
                raw_val = obj[lower_map[pref.lower()]]
                try:
                    return float(raw_val)
                except (TypeError, ValueError):
                    pass
        # Then descend into nested structures
        for value in obj.values():
            found = _search_json_for_hashrate(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _search_json_for_hashrate(item)
            if found is not None:
                return found
    return None


def _search_text_for_hashrate(text: str) -> Optional[float]:
    """Fallback: regex search for patterns like GHSavg[123.45],
    GHSavg=123.45 or "GHSavg": 123.45 in the raw text."""
    for key in _PREFERRED_KEYS:
        pattern = rf"{re.escape(key)}\s*[\[:=]\s*\"?(-?\d+(?:\.\d+)?)"
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                continue
    return None


def parse_hashrate_ghs(raw_output: str) -> Optional[float]:
    """Tries JSON parsing first, falls back to a regex search in the raw
    text. Returns None if nothing was found."""
    try:
        data = json.loads(raw_output)
        found = _search_json_for_hashrate(data)
        if found is not None:
            return found
    except json.JSONDecodeError:
        pass

    return _search_text_for_hashrate(raw_output)


_MM_COUNT_RE = re.compile(r"MM\s+Count\s*=\s*(\d+)", re.IGNORECASE)
_ELAPSED_RE = re.compile(r"^\s*Elapsed\s*=\s*(\d+)", re.IGNORECASE | re.MULTILINE)


def has_no_hashboard_data(raw_output: str) -> bool:
    """A hung Nano still answers 'stats', but without the 'MM ID0 = ...' line
    (which holds the hashrate) and with 'MM Count = 0'. That is the failure
    itself, not a parse problem -> counts as 0 GH/s."""
    match = _MM_COUNT_RE.search(raw_output)
    return match is not None and int(match.group(1)) == 0


def parse_uptime_sec(raw_output: str) -> Optional[int]:
    """Miner uptime in seconds ('Elapsed = N' at the top level). Lets the grace
    period also cover manual reboots and power outages, not only our own reboots."""
    match = _ELAPSED_RE.search(raw_output)
    return int(match.group(1)) if match else None


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

@dataclass
class MinerState:
    last_reboot_at: Optional[datetime] = None
    consecutive_failures: int = 0
    low_count: int = 0  # checks in a row below threshold / without hashboard data


def validate_config() -> None:
    if not CFG.miners:
        logger.error(
            "No miner configured (neither MINER_1_HOST nor MINER_HOST is set). Exiting."
        )
        sys.exit(1)
    if not Path(CFG.cli_path).exists():
        logger.warning(
            "CLI path '%s' does not exist (yet) - calls will probably fail.",
            CFG.cli_path,
        )


def check_miner(miner: Miner, state: MinerState, cycle_start: datetime) -> None:
    """Runs one monitoring cycle for exactly one miner and updates its state
    (reboot history, failure counter) in place."""

    in_grace_period = (
        state.last_reboot_at is not None
        and cycle_start - state.last_reboot_at < timedelta(minutes=CFG.post_reboot_grace_min)
    )

    try:
        raw = get_stats_raw(miner.host)
        state.consecutive_failures = 0
    except CliError as exc:
        state.consecutive_failures += 1
        logger.error(
            "[%s] stats query failed (%s. failure in a row): %s",
            miner.name, state.consecutive_failures, exc,
        )
        if state.consecutive_failures >= CFG.max_consecutive_failures:
            logger.error(
                "[%s] unreachable for %s consecutive attempts - "
                "check network/power manually.",
                miner.name, state.consecutive_failures,
            )
        return

    uptime = parse_uptime_sec(raw)
    if uptime is not None and uptime < CFG.post_reboot_grace_min * 60:
        state.low_count = 0
        logger.info(
            "[%s] miner has only been up for %s s (< %s min grace period) - "
            "not judging the hashrate yet.", miner.name, uptime, CFG.post_reboot_grace_min,
        )
        return

    hashrate = parse_hashrate_ghs(raw)

    if hashrate is None:
        if not has_no_hashboard_data(raw):
            state.low_count = 0
            logger.warning(
                "[%s] could not parse the hashrate from the output. "
                "Raw output (for analysis): %s",
                miner.name, raw[:500],
            )
            return
        hashrate = 0.0
        problem = "No hashboard data (MM Count = 0) - miner is hung"
        logger.warning("[%s] %s.", miner.name, problem)
    else:
        problem = f"Hashrate {hashrate:.0f} GH/s below threshold {miner.threshold_ghs:.0f} GH/s"
        logger.info(
            "[%s] current hashrate: %.2f GH/s (threshold: %.2f GH/s)",
            miner.name, hashrate, miner.threshold_ghs,
        )

    if hashrate >= miner.threshold_ghs:
        state.low_count = 0
        return

    state.low_count += 1
    reason = f"{problem} ({state.low_count} checks in a row)."
    if state.low_count < CFG.low_cycles:
        logger.warning(
            "[%s] check %s in a row below threshold - reboot only at %s.",
            miner.name, state.low_count, CFG.low_cycles,
        )
        return

    if in_grace_period:
        logger.info(
            "[%s] hashrate below threshold, but still in the grace period after the "
            "last reboot (%s) - waiting.",
            miner.name, state.last_reboot_at.strftime("%Y-%m-%d %H:%M:%S"),
        )
        return

    if state.last_reboot_at is not None and cycle_start - state.last_reboot_at < timedelta(
        minutes=CFG.reboot_cooldown_min
    ):
        remaining = CFG.reboot_cooldown_min - int(
            (cycle_start - state.last_reboot_at).total_seconds() / 60
        )
        logger.info(
            "[%s] hashrate below threshold, but reboot cooldown active (about %s min left).",
            miner.name, max(remaining, 0),
        )
        return

    logger.warning(
        "[%s] %s Triggering reboot.", miner.name, reason,
    )
    try:
        reboot_miner(miner.host)
        state.last_reboot_at = cycle_start
        state.low_count = 0
        logger.info("[%s] reboot command sent successfully.", miner.name)
        send_telegram_message(
            f"⚠️ Miner watchdog: {miner.name} ({miner.host})\n"
            f"{reason}\n"
            f"Reboot triggered at {cycle_start.strftime('%Y-%m-%d %H:%M:%S')}."
        )
    except CliError as exc:
        logger.error("[%s] reboot command failed: %s", miner.name, exc)
        # wait for the cooldown before the next attempt (no message every cycle)
        state.last_reboot_at = cycle_start
        send_telegram_message(
            f"🔴 Miner watchdog: {miner.name} ({miner.host})\n"
            f"{reason}\nThe reboot command failed: {exc}"
        )


def main() -> None:
    validate_config()
    logger.info(
        "Miner watchdog started | %s miner(s) configured | interval=%ss | "
        "reboot cooldown=%smin | reboot without hashboard data after %s checks",
        len(CFG.miners), CFG.check_interval_sec, CFG.reboot_cooldown_min,
        CFG.low_cycles,
    )
    for m in CFG.miners:
        logger.info("  -> %s (%s), threshold=%.1f GH/s", m.name, m.host, m.threshold_ghs)

    states: dict[str, MinerState] = {m.host: MinerState() for m in CFG.miners}

    while True:
        cycle_start = datetime.now()

        for miner in CFG.miners:
            check_miner(miner, states[miner.host], cycle_start)

        send_heartbeat(f"{len(CFG.miners)} miner(s) checked")

        time.sleep(CFG.check_interval_sec)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Miner watchdog stopped by user.")
