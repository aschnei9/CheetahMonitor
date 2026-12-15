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
    [switch]$Quiet,          # run with no window at all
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

# By default the task runs in a VISIBLE console (python.exe + task_runner.py)
# that says what this is and who owns it. An unexplained window appearing
# every few minutes on a shared machine looks like something to worry about;
# a labelled one answers the question before it is asked. -Quiet uses
# pythonw.exe and shows nothing.
function Find-Python([string]$exe) {
    if ($env:CHEETAHMON_PYTHON) {
        $p = $env:CHEETAHMON_PYTHON -replace "pythonw?\.exe$", $exe
        if (Test-Path $p) { return $p }
    }
    $local = Join-Path $env:LOCALAPPDATA "Programs\Python"
    if (Test-Path $local) {
        $f = Get-ChildItem $local -Filter $exe -Recurse -ErrorAction SilentlyContinue |
             Sort-Object FullName -Descending | Select-Object -First 1
        if ($f) { return $f.FullName }
    }
    $name = [IO.Path]::GetFileNameWithoutExtension($exe)
    $c = Get-Command $name -ErrorAction SilentlyContinue
    if ($c -and $c.Source -notlike "*WindowsApps*") { return $c.Source }
    throw "No $exe found. Set CHEETAHMON_PYTHON, or install Python 3."
}

if ($Quiet) {
    $pythonw = Find-Python "pythonw.exe"
    $runner = Join-Path $here "task_runner.pyw"
} else {
    $pythonw = Find-Python "python.exe"
    $runner = Join-Path $here "task_runner.py"
}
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

# schtasks cannot set a description, so add one through the COM API. Anyone
# who finds this task in Task Scheduler should be able to see what it is and
# whose it is without having to guess.
$owner = $cfg.console_banner.owner
if (-not $owner) { $owner = "the lab" }
try {
    $svc = New-Object -ComObject "Schedule.Service"
    $svc.Connect()
    $folder = $svc.GetFolder("\")
    $task = $folder.GetTask($TaskName)
    $def = $task.Definition
    $def.RegistrationInfo.Author = $owner
    $def.RegistrationInfo.Description =
        "CheetahMonitor, owned by $owner. Checks every $interval minutes that the " +
        "Neuralynx Cheetah recording and the behaviour camera are running correctly, " +
        "and alerts on failure. Reads only the recording files and the video share; " +
        "it does not monitor use of this computer. Source and documentation: $here"
    # 6 = TASK_CREATE_OR_UPDATE, 3 = TASK_LOGON_INTERACTIVE_TOKEN
    $folder.RegisterTaskDefinition($TaskName, $def, 6, $null, $null, 3) | Out-Null
    "Task description set (visible in Task Scheduler)."
} catch {
    "Note: could not set the task description ($($_.Exception.Message))."
}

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
