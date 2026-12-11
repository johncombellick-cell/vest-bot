#!/bin/bash
# macOS (and Linux) version of open_edge.ps1: opens the bot's own browser window with its own
# profile folder (browser-profile/, created on first run) and remote debugging on 127.0.0.1:9222.
#
# Usage, from this folder:   ./open_browser.sh
#
# Uses Google Chrome by default. It runs as a separate Chrome instance next to your everyday Chrome:
# different profile, different window, your normal Chrome is not touched. To use Microsoft Edge
# instead:   VESTBOT_BROWSER=edge ./open_browser.sh
#
# browser-profile/ holds your Vest sign-in: never share it (it is in .gitignore).
set -u
cd "$(dirname "$0")"
PROFILE="$PWD/browser-profile"
URL="https://next.vestmarkets.com/"
PORT=9222

if curl -s --max-time 2 "http://127.0.0.1:$PORT/json/version" >/dev/null 2>&1; then
    echo "The bot's browser is already running on port $PORT."
    exit 0
fi

case "${VESTBOT_BROWSER:-chrome}" in
    edge) candidates=("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" microsoft-edge microsoft-edge-stable) ;;
    *)    candidates=("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
                      "$HOME/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
                      google-chrome google-chrome-stable chromium chromium-browser) ;;
esac

BIN=""
for c in "${candidates[@]}"; do
    if [ -x "$c" ]; then BIN="$c"; break; fi
    if command -v "$c" >/dev/null 2>&1; then BIN="$(command -v "$c")"; break; fi
done
if [ -z "$BIN" ]; then
    echo "Could not find ${VESTBOT_BROWSER:-chrome}. Install it, or set VESTBOT_BROWSER=edge / chrome." >&2
    exit 1
fi

mkdir -p "$PROFILE"
# Started straight from the binary (not "open -a") so it is always a new instance with its own
# profile, even while your everyday browser is open.
nohup "$BIN" --user-data-dir="$PROFILE" --remote-debugging-port=$PORT --remote-debugging-address=127.0.0.1 \
    --no-first-run --no-default-browser-check --new-window "$URL" >/dev/null 2>&1 &
echo "Started the bot's browser ($BIN) on port $PORT with profile $PROFILE."
