# Installs watch.py autostart: shortcut in the user's Startup folder — runs
# hidden (pythonw) at every logon. No admin rights needed.
# Usage:  powershell -ExecutionPolicy Bypass -File install-autostart.ps1
# Remove: delete DevinTelegramNotifyWatch.lnk from shell:startup
$ErrorActionPreference = "Stop"

$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$watch = Join-Path $dir "watch.py"
if (-not (Test-Path $watch)) { throw "watch.py not found in $dir" }

$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) {
    $py = (Get-Command python.exe).Source
    $pythonw = Join-Path (Split-Path $py) "pythonw.exe"
}
if (-not (Test-Path $pythonw)) { throw "pythonw.exe not found" }

$startup = [Environment]::GetFolderPath("Startup")
$lnkPath = Join-Path $startup "DevinTelegramNotifyWatch.lnk"
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut($lnkPath)
$lnk.TargetPath = $pythonw
$lnk.Arguments = '"{0}"' -f $watch
$lnk.WorkingDirectory = $dir
$lnk.Description = "Devin Telegram notify watcher"
$lnk.Save()
Write-Host "Startup shortcut created: $lnkPath"
Write-Host "watch.py will start hidden at every logon."

$running = Get-Process pythonw -ErrorAction SilentlyContinue
if (-not $running) {
    Start-Process $pythonw -ArgumentList ('"{0}"' -f $watch) -WorkingDirectory $dir
    Write-Host "Daemon started now."
} else {
    Write-Host "pythonw already running - daemon is up, no extra start needed."
}
Write-Host "Uninstall: delete $lnkPath"
