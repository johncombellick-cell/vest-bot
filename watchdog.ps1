# Run by the "Vest bot watchdog" scheduled task every 5 minutes: Telegram alert if the bot's
# heartbeat (logs\heartbeat.json) is more than 3 minutes old while the market is open.
Set-Location $PSScriptRoot
python -m vestbot watchdog --config config.toml *>> logs\watchdog.log
