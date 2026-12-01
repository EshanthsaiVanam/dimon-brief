# Dimon Brief — daily run for Windows Task Scheduler.
# Register with scripts\install_task_scheduler.ps1 (or manually; see docs\scheduling-windows.md).

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $projectRoot

$python = Join-Path $projectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Error "Virtual environment not found. Run 'uv sync' in $projectRoot first."
    exit 1
}

& $python -m app.cli run-daily
exit $LASTEXITCODE
