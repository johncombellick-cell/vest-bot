#!/bin/bash
# Installs (or with --remove, removes) a launchd job that runs watchdog.sh every 5 minutes.
# The macOS equivalent of the Windows "Vest bot watchdog" scheduled task.
set -e
cd "$(dirname "$0")"
LABEL="com.vestbot.watchdog"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ "${1:-}" = "--remove" ]; then
    rm -f "$PLIST"; echo "Removed $LABEL."; exit 0
fi
mkdir -p "$HOME/Library/LaunchAgents" logs
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LABEL</string>
    <key>ProgramArguments</key>
    <array><string>/bin/bash</string><string>$PWD/watchdog.sh</string></array>
    <key>StartInterval</key><integer>300</integer>
    <key>RunAtLoad</key><true/>
    <key>StandardErrorPath</key><string>$PWD/logs/watchdog-launchd.log</string>
</dict>
</plist>
PL
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed $LABEL: runs $PWD/watchdog.sh every 5 minutes."
