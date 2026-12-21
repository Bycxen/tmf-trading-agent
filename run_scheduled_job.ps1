param(
    [string]$Backend = "auto"
)

$ErrorActionPreference = "Continue"
$ProjectDir = $PSScriptRoot
$LogFile = Join-Path $ProjectDir "data\scheduler.log"
$PythonExe = if ($env:TMF_PYTHON_EXE -and (Test-Path $env:TMF_PYTHON_EXE)) {
    $env:TMF_PYTHON_EXE
} else {
    (Get-Command python -ErrorAction Stop).Source
}

Set-Location $ProjectDir
$env:PYTHONIOENCODING = "utf-8"

$ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
Add-Content -Path $LogFile -Value "[$ts] === Scheduled TMF Cycle Start (backend=$Backend) ===" -Encoding UTF8

try {
    $output = & $PythonExe "run_live_cycle.py" "--backend" $Backend 2>&1
    $exitCode = $LASTEXITCODE
    if ($output) {
        $output | ForEach-Object { Add-Content -Path $LogFile -Value $_ -Encoding UTF8 }
    }
    $tsEnd = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $LogFile -Value "[$tsEnd] === Finished (exit_code=$exitCode) ===" -Encoding UTF8
} catch {
    $tsErr = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $LogFile -Value "[$tsErr] [ERROR] $($_.Exception.Message)" -Encoding UTF8
}
