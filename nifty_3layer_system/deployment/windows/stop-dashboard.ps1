param(
    [int]$Port = 0
)

$runnerMarker = "run_dashboard.py"
$processes = Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -match '^python(\.exe|w\.exe)?$') -and
    $_.CommandLine -and
    $_.CommandLine.Contains($runnerMarker) -and
    ($Port -eq 0 -or $_.CommandLine.Contains("--port $Port"))
}

if (-not $processes) {
    Write-Output "Dashboard is not running."
    exit 0
}

foreach ($process in $processes) {
    Stop-Process -Id $process.ProcessId -Force
}

Write-Output "Stopped $($processes.Count) dashboard process(es)."