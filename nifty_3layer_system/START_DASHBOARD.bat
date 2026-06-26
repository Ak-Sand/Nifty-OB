@echo off
setlocal

cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deployment\windows\start-dashboard.ps1" -OpenBrowser

if errorlevel 1 (
    echo Failed to start dashboard.
    pause
    exit /b 1
)
