param(
    [string]$TaskName = "NiftyScalpingEngine",
    [ValidateSet("Logon", "Startup")]
    [string]$TriggerMode = "Logon",
    [string]$BindHost = $(if ($env:SCALPING_HOST) { $env:SCALPING_HOST } else { "0.0.0.0" }),
    [int]$Port = $(if ($env:SCALPING_PORT) { [int]$env:SCALPING_PORT } else { 8000 })
)

$ScriptDir = Split-Path -Parent $PSCommandPath
$StartScript = Join-Path $ScriptDir "start-dashboard.ps1"
$ActionArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$StartScript`" -BindHost `"$BindHost`" -Port $Port"

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $ActionArgs

if ($TriggerMode -eq "Startup") {
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
} else {
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $userId = if ($env:USERDOMAIN) { "$($env:USERDOMAIN)\$($env:USERNAME)" } else { $env:USERNAME }
    $principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType InteractiveToken -RunLevel Highest
}

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Write-Output "Registered scheduled task '$TaskName' with trigger mode '$TriggerMode'."