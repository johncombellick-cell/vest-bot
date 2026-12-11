#!/bin/bash
# macOS version of run_forever.ps1: keeps the bot running. If it exits (crash, halt, browser gone at
# startup), start it again after 30 s. Starts the bot's browser if it is down.
#
# Usage, from this folder:   ./run_forever.sh
# Stop it with Ctrl+C (twice if the bot is between restarts).
#
# On macOS it runs under `caffeinate`, so the Mac does not go to sleep while it runs (keep it plugged
# in; closing the lid of a laptop still sleeps it unless an external display is attached).
#
# Live trading asks you to type YES each time the bot starts, so an unattended restart would wait
# at that prompt. To let restarts go straight to live trading, add --yes to BOT_ARGS below
# yourself. Only do that if you want every restart to trade without asking.
BOT_ARGS=(run --evals --live --config config.toml)

cd "$(dirname "$0")"
if [ "$(uname)" = "Darwin" ] && [ -z "${VESTBOT_CAFFEINATED:-}" ] && command -v caffeinate >/dev/null; then
    export VESTBOT_CAFFEINATED=1
    exec caffeinate -ims "$PWD/$(basename "$0")" "$@"
fi
# Telegram credentials, if you keep them in ~/.vestbot.env (see README)
[ -f "$HOME/.vestbot.env" ] && . "$HOME/.vestbot.env"
PY="python3"; [ -x .venv/bin/python ] && PY=".venv/bin/python"

while true; do
    if ! curl -s --max-time 2 http://127.0.0.1:9222/json/version >/dev/null 2>&1; then
        echo "$(date +%H:%M:%S) the bot's browser is not running: starting it"
        ./open_browser.sh
        sleep 20
    fi
    echo "$(date +%H:%M:%S) starting the bot: $PY -m vestbot ${BOT_ARGS[*]}"
    "$PY" -m vestbot "${BOT_ARGS[@]}"
    echo "$(date +%H:%M:%S) the bot exited (code $?); restarting in 30 s. Ctrl+C to stop."
    sleep 30
done
