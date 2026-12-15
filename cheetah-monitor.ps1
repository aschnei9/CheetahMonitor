<#
.SYNOPSIS
    Launcher for the Cheetah recording watchdog.

.DESCRIPTION
    Locates a Python 3 interpreter and runs the cheetahmon package from this
    folder, so nothing needs to be installed or added to PATH.

.PARAMETER Args
    Passed straight through to the tool. See the examples.

.EXAMPLE
    .\cheetah-monitor.ps1 check
    Validate paths, tools and alert routes without sending anything.

.EXAMPLE
    .\cheetah-monitor.ps1 status
    Print a reading of the current recording now. Sends nothing.

.EXAMPLE
    .\cheetah-monitor.ps1 once
    One full pass, sending any alerts it finds.

.EXAMPLE
    .\cheetah-monitor.ps1 run
    Loop forever at the configured interval. Ctrl+C to stop.

.EXAMPLE
    .\cheetah-monitor.ps1 test
    Send a test alert over every configured channel.
#>
[CmdletBinding()]
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Args)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Find-Python {
    # An explicit override wins, for rigs with several interpreters.
    if ($env:CHEETAHMON_PYTHON -and (Test-Path $env:CHEETAHMON_PYTHON)) {
        return $env:CHEETAHMON_PYTHON
    }
    # The py launcher is the most reliable way to get a real Python 3 on
    # Windows; `python` may be the Microsoft Store alias, which is not one.
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py) {
        try {
            & $py.Source -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) { return "$($py.Source)|-3" }
        } catch {}
    }
    foreach ($name in @("python3", "python")) {
        $c = Get-Command $name -ErrorAction SilentlyContinue
        if ($c -and $c.Source -notlike "*WindowsApps*") { return $c.Source }
    }
    $local = Join-Path $env:LOCALAPPDATA "Programs\Python"
    if (Test-Path $local) {
        $found = Get-ChildItem $local -Filter python.exe -Recurse -ErrorAction SilentlyContinue |
                 Sort-Object FullName -Descending | Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    throw "No Python 3 found. Install it (winget install Python.Python.3.13 --scope user) or set CHEETAHMON_PYTHON to the interpreter path."
}

$python = Find-Python
$extra = @()
if ($python -like "*|*") {
    $parts = $python -split "\|"
    $python = $parts[0]
    $extra = @($parts[1])
}

Push-Location $here
try {
    & $python @extra -m cheetahmon @Args
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
