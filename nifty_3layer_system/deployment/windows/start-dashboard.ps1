param(
    [string]$BindHost = $env:SCALPING_HOST,
    [int]$Port = $(if ($env:SCALPING_PORT) { [int]$env:SCALPING_PORT } else { 8000 }),
    [switch]$OpenBrowser,
    [int]$StartupTimeoutSeconds = 45
)

$ScriptDir = Split-Path -Parent $PSCommandPath
$ProjectDir = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$RunnerScript = Join-Path $ScriptDir "run_dashboard.py"

if ([string]::IsNullOrWhiteSpace($BindHost)) {
    $BindHost = "0.0.0.0"
}

$HealthHost = if ($BindHost -eq "0.0.0.0") { "127.0.0.1" } else { $BindHost }
$BaseUrl = "http://${HealthHost}:$Port"

function Test-ServerHealth {
    param([string]$Url)

    try {
        $response = Invoke-WebRequest -Uri "$Url/api/health" -TimeoutSec 2 -UseBasicParsing -ErrorAction Stop
        return $response.StatusCode -eq 200
    } catch {
        return $false
    }
}

if (-not (Test-Path $PythonExe)) {
    throw "Python environment not found at $PythonExe"
}

if (-not (Test-Path $RunnerScript)) {
    throw "Runner script not found at $RunnerScript"
}

if (Test-ServerHealth -Url $BaseUrl) {
    if ($OpenBrowser) {
        Start-Process $BaseUrl | Out-Null
    }
    Write-Output "Dashboard already running at $BaseUrl"
    exit 0
}

$process = Start-Process -FilePath $PythonExe `
    -ArgumentList @($RunnerScript, "--host", $BindHost, "--port", $Port.ToString()) `
    -WorkingDirectory $ProjectDir `
    -WindowStyle Hidden `
    -PassThru

$deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
$ready = $false
while ((Get-Date) -lt $deadline) {
    if (Test-ServerHealth -Url $BaseUrl) {
        $ready = $true
        break
    }
    Start-Sleep -Seconds 1
}

if (-not $ready) {
    if ($process -and -not $process.HasExited) {
        Stop-Process -Id $process.Id -Force
    }
    throw "Dashboard failed to become healthy at $BaseUrl within $StartupTimeoutSeconds seconds."
}

if ($OpenBrowser) {
    Start-Process $BaseUrl | Out-Null
}

Write-Output "Dashboard running at $BaseUrl (PID: $($process.Id))"