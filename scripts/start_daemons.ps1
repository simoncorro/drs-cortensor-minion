# Starts watcher, source_monitor and healthcheck in the background, only if every test passes.
# -SkipTests (alias -Fast) skips the test suite for a quick restart; the configuration is still checked.
[CmdletBinding()]
param([Alias('Fast')][switch]$SkipTests)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if ($SkipTests) {
    Write-Host 'Skipping tests (-SkipTests): only the configuration is checked.' -ForegroundColor Yellow
} else {
    python -m unittest
    if ($LASTEXITCODE -ne 0) { Write-Host 'Tests failed: nothing was started.' -ForegroundColor Red; exit 1 }
}

# pythonw has no console, so a configuration error must show up here.
python scripts\healthcheck.py --check-config
if ($LASTEXITCODE -ne 0) { Write-Host 'Bad configuration: nothing was started.' -ForegroundColor Red; exit 1 }

# A second launch is harmless: each daemon refuses to run twice (data\*.pid).
$pythonw = (Get-Command pythonw.exe).Source
function Start-Daemon($name, $arguments) {
    Start-Process -FilePath $pythonw -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden
    Start-Sleep -Seconds 3
    $pidFile = Join-Path $root "data\$name.pid"
    if ((Test-Path $pidFile) -and (Get-Process -Id (Get-Content $pidFile) -ErrorAction SilentlyContinue)) {
        Write-Host "$name running (PID $(Get-Content $pidFile))"
    } else {
        Write-Host "$name did NOT start, see logs\$name.log" -ForegroundColor Red
        exit 1
    }
}

# healthcheck goes last so it does not report the others as down while they start.
Start-Daemon 'watcher' @('-m', 'core.watcher')
Start-Daemon 'source_monitor' @('-m', 'core.source_monitor')
Start-Daemon 'healthcheck' @('scripts\healthcheck.py', '--daemon')
