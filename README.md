# avalon-miner-watchdog

A small watchdog for **Canaan Avalon Nano** home miners (Nano 3 / Nano 3S). It checks the
hashrate of each miner every few minutes and **reboots exactly the miner whose hashrate dropped
below its threshold** – with a per-miner cooldown and grace period, so a miner that is still
booting isn't rebooted in a loop. Optional Telegram message on every reboot.

Built to run on a Raspberry Pi in the same network as the miners.

## Features

- Any number of miners, each with its own name, host and threshold
- Reads stats through [`avalon-nano-cli`](https://github.com/homemining/avalon-nano-cli)
  and judges the **current speed** (`GHSspd`); handles both JSON and the raw `Key[value]`
  text format. (`GHSavg` is the average since the miner booted – after months of uptime a
  drop would hardly move it.)
- Reboots only after `LOW_HASHRATE_CYCLES` checks in a row below the threshold, so a single
  outlier doesn't trigger a reboot
- Detects a **hung miner** that still answers but reports no hashboard data
  (`MM Count = 0`) and treats it as 0 GH/s
- Per-miner **reboot cooldown** and **post-reboot grace period** (also based on the miner's
  own uptime, so manual reboots and power outages are covered)
- A reboot only counts as done when the miner acknowledges it (`avalon-nano-cli` exits with 0
  even on failure)
- Logs repeated unreachable miners (network/power problems) without rebooting blindly
- Telegram notification when a reboot is triggered or fails
- Rotating log file (5 × 5 MB) or stdout only (journald)
- Optional heartbeat URL (Uptime Kuma push monitor, healthchecks.io, …)
- Standard library only (`python-dotenv` optional)

## Requirements

- Python 3.8+
- [`avalon-nano-cli`](https://github.com/homemining/avalon-nano-cli) (third-party, MIT) – download
  a release binary for your platform or build it with Go, e.g. to `/usr/local/bin/avalon-nano-cli`.
  Check that it works: `avalon-nano-cli stats <miner-ip>`
- The miners need a fixed IP (DHCP reservation in your router).

## Setup

```bash
git clone https://github.com/MKLinux22/avalon-miner-watchdog.git
cd avalon-miner-watchdog
cp .env.example .env
chmod 600 .env
$EDITOR .env                 # miners, thresholds, optional Telegram
python3 miner_watchdog.py    # test run, Ctrl+C to stop
```

Without systemd, either `pip install python-dotenv` (the script then reads `.env` next to it)
or export the variables yourself.

**Choosing thresholds:** watch `GHSspd` for a while in normal operation and set the threshold
about 25–30 % below it (e.g. ~4900 GH/s normal → 3500).

## systemd

`systemd/miner-watchdog.service`:

```ini
[Unit]
Description=Avalon Nano miner hashrate watchdog
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=miner
WorkingDirectory=/opt/avalon-miner-watchdog
EnvironmentFile=/opt/avalon-miner-watchdog/.env
ExecStart=/usr/bin/python3 /opt/avalon-miner-watchdog/miner_watchdog.py
Restart=on-failure
RestartSec=15

[Install]
WantedBy=multi-user.target
```

```bash
sudo cp systemd/miner-watchdog.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now miner-watchdog
journalctl -u miner-watchdog -f
```

Adjust `User=` and the paths to your installation.

## Configuration

Environment variables (see `.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `MINER_<N>_NAME` | `miner<N>` | display name of miner N (N = 1, 2, 3 … without gaps) |
| `MINER_<N>_HOST` | – | IP/hostname of miner N (required) |
| `MINER_<N>_THRESHOLD_GHS` | `3000` | reboot when the hashrate falls below this (GH/s) |
| `AVALON_CLI_PATH` | `/usr/local/bin/avalon-nano-cli` | path of the CLI binary |
| `CHECK_INTERVAL_SEC` | `300` | seconds between checks |
| `REBOOT_COOLDOWN_MIN` | `20` | no second reboot of the same miner within this time |
| `POST_REBOOT_GRACE_MIN` | `5` | ignore low hashrate right after a reboot (also while the miner's uptime is shorter) |
| `LOW_HASHRATE_CYCLES` | `2` | reboot after this many checks in a row below the threshold or without hashboard data (`MM Count = 0`); old name `NO_HASHBOARD_CYCLES` still works |
| `CLI_TIMEOUT_SEC` | `20` | timeout per CLI call |
| `MAX_CONSECUTIVE_FAILURES` | `6` | extra error log after this many failed queries in a row |
| `LOG_FILE` | `miner_watchdog.log` next to the script | empty = stdout only |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | – | Telegram notification (both needed) |
| `HEARTBEAT_URL` | – | requested after every check cycle |

The single-miner variables `MINER_HOST` / `HASHRATE_THRESHOLD_GHS` are still accepted when no
numbered miner is set.

### Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`).
2. Message your bot once and read your chat id from
   `https://api.telegram.org/bot<TOKEN>/getUpdates`.
3. Put both values into `.env`.

## Tests

```bash
python3 -m pytest -q
```

## License

MIT – see [LICENSE](LICENSE). `avalon-nano-cli` is a separate project with its own MIT license
and is not included here.
