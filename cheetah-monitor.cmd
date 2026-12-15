@echo off
REM Launcher for cmd.exe and for double-clicking. Forwards to the PowerShell
REM launcher, which finds a suitable Python itself.
REM   cheetah-monitor check | status | once | run | test | reset
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0cheetah-monitor.ps1" %*
if "%~1"=="" pause
