# Windows Runtime Setup

This folder gives you a no-VS-Code runtime path for the dashboard on Windows.

## Recommended local setup

Use the scheduled task path. It is the cleanest built-in Windows option when you want the app to start without opening a terminal.

## Files

- `run_dashboard.py` starts uvicorn from a fixed project root.
- `start-dashboard.ps1` starts the server in the background and can open the browser.
- `stop-dashboard.ps1` stops the background dashboard process.
- `register-startup-task.ps1` registers auto-start through Windows Task Scheduler.
- `unregister-startup-task.ps1` removes the scheduled task.

## One-click start

You can double-click `START_DASHBOARD.bat` from the repo root.

## Register auto-start at login

Run this once in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\deployment\windows\register-startup-task.ps1
```

That creates a scheduled task named `NiftyScalpingEngine` for the current user.

## Register auto-start at machine startup

Run this in an elevated PowerShell window:

```powershell
powershell -ExecutionPolicy Bypass -File .\deployment\windows\register-startup-task.ps1 -TriggerMode Startup
```

## Manual control

Start:

```powershell
powershell -ExecutionPolicy Bypass -File .\deployment\windows\start-dashboard.ps1 -OpenBrowser
```

Stop:

```powershell
powershell -ExecutionPolicy Bypass -File .\deployment\windows\stop-dashboard.ps1
```

Stop a specific port only:

```powershell
powershell -ExecutionPolicy Bypass -File .\deployment\windows\stop-dashboard.ps1 -Port 8000
```

Remove auto-start:

```powershell
powershell -ExecutionPolicy Bypass -File .\deployment\windows\unregister-startup-task.ps1
```

## Professional note

For a wider rollout to multiple operator machines, the next step after this is an installer that drops the repo, Python runtime, and scheduled task together. On Windows, this is commonly done with Inno Setup plus a frozen Python runtime or a controlled embedded environment.