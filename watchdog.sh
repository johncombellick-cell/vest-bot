#!/bin/bash
# macOS version of watchdog.ps1: Telegram alert if the bot's heartbeat (logs/heartbeat.json) is
# more than 3 minutes old while the market is open. Run every 5 minutes by launchd: install it with
#   ./install_watchdog_mac.sh
cd "$(dirname "$0")"
[ -f "$HOME/.vestbot.env" ] && . "$HOME/.vestbot.env"
PY="python3"; [ -x .venv/bin/python ] && PY=".venv/bin/python"
mkdir -p logs
"$PY" -m vestbot watchdog --config config.toml >> logs/watchdog.log 2>&1
