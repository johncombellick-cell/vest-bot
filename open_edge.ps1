$edge = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
$profileDir = Join-Path $PSScriptRoot "edge-profile"
Start-Process $edge -ArgumentList "--user-data-dir=`"$profileDir`"", "--remote-debugging-port=9222", "--remote-debugging-address=127.0.0.1", "--no-first-run", "--new-window", "https://next.vestmarkets.com/"
