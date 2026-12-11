# Keeps the bot running: if it exits (crash, halt, Edge gone at startup), start it again after 30 s.
# Usage, in PowerShell from this folder:   .\run_forever.ps1
# Stop it with Ctrl+C (twice if the bot is between restarts).
#
# Live trading asks you to type YES each time the bot starts, so an unattended restart would wait
# at that prompt. To let restarts go straight to live trading, add --yes to $botArgs below
# yourself. Only do that if you want every restart to trade without asking.
$botArgs = @("run", "--evals", "--live", "--config", "config.toml")

Set-Location $PSScriptRoot
while ($true) {
    $edgeUp = $false
    try { $edgeUp = (Test-NetConnection 127.0.0.1 -Port 9222 -WarningAction SilentlyContinue).TcpTestSucceeded } catch {}
    if (-not $edgeUp) {
        Write-Host "$(Get-Date -Format HH:mm:ss) Edge is not running: starting it"
        & (Join-Path $PSScriptRoot "open_edge.ps1")
        Start-Sleep -Seconds 20
    }
    Write-Host "$(Get-Date -Format HH:mm:ss) starting the bot: python -m vestbot $($botArgs -join ' ')"
    python -m vestbot @botArgs
    Write-Host "$(Get-Date -Format HH:mm:ss) the bot exited (code $LASTEXITCODE); restarting in 30 s. Ctrl+C to stop."
    Start-Sleep -Seconds 30
}
