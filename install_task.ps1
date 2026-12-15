<#
.SYNOPSIS
    Register the watchdog as a Scheduled Task.

.DESCRIPTION
    Runs one check every few minutes as the current user, while logged on.
    No admin rights, no stored password, no UAC prompt, no console window.

    Uses schtasks.exe rather than Register-ScheduledTask: on a managed
    machine the CIM-based cmdlet is often denied for an unelevated user
    ("Access is denied", HRESULT 0x80070005) while schtasks still works.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install_task.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install_task.ps1 -Uninstall

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install_task.ps1 -Status
#>
param(
    [switch]$Uninstall,
    [switch]$Status,
    [string]$TaskName = "CheetahRecordingWatchdog"
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

if ($Uninstall) {
    schtasks /delete /tn $TaskName /f
    if ($LASTEXITCODE -eq 0) { "Removed '$TaskName'." } else { "No task named '$TaskName'." }
    return
}

if ($Status) {
    schtasks /query /tn $TaskName /v /fo LIST |
        Select-String -Pattern "TaskName|Status|Next Run Time|Last Run Time|Last Result|Repeat: Every"
    return
}

# pythonw.exe runs without a console window.
function Find-Pythonw {
    if ($env:CHEETAHMON_PYTHON) {
        $w = $env:CHEETAHMON_PYTHON -replace "python\.exe$", "pythonw.exe"
        if (Test-Path $w) { return $w }
    }
    $local = Join-Path $env:LOCALAPPDATA "Programs\Python"
    if (Test-Path $local) {
        $f = Get-ChildItem $local -Filter pythonw.exe -Recurse -ErrorAction SilentlyContinue |
             Sort-Object FullName -Descending | Select-Object -First 1
        if ($f) { return $f.FullName }
    }
    $c = Get-Command pythonw -ErrorAction SilentlyContinue
    if ($c -and $c.Source -notlike "*WindowsApps*") { return $c.Source }
    throw "No pythonw.exe found. Set CHEETAHMON_PYTHON, or install Python 3."
}

$pythonw = Find-Pythonw
$runner = Join-Path $here "task_runner.pyw"
$config = Join-Path $here "config.json"

foreach ($p in @($runner, $config)) {
    if (-not (Test-Path $p)) {
        throw "Missing $p. Copy config.example.json to config.json and edit it first."
    }
}

# Read the interval from config.json so the two cannot drift apart.
$cfg = Get-Content $config -Raw | ConvertFrom-Json
$interval = [int]$cfg.check_interval_minutes
if ($interval -lt 1) { $interval = 5 }
if ($interval -gt 1439) { $interval = 1439 }   # schtasks /mo ceiling for minute

$cmd = "`"$pythonw`" `"$runner`""

schtasks /create /tn $TaskName /tr $cmd /sc minute /mo $interval /f
if ($LASTEXITCODE -ne 0) { throw "schtasks failed to create the task (exit $LASTEXITCODE)." }

""
"Registered '$TaskName': one check every $interval minutes."
"  interpreter : $pythonw"
"  runner      : $runner"
"  config      : $config"
""
"Running it once now to confirm it works..."
schtasks /run /tn $TaskName | Out-Null
Start-Sleep -Seconds 20

schtasks /query /tn $TaskName /v /fo LIST |
    Select-String -Pattern "Status|Last Run Time|Last Result|Next Run Time"
""
"Last lines of monitor.log:"
$log = Join-Path $here "monitor.log"
if (Test-Path $log) { Get-Content $log -Tail 6 | ForEach-Object { "  $_" } }
else { "  (no log yet)" }
