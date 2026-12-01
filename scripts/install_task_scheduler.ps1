# Registers the Dimon Brief daily run with Windows Task Scheduler.
# Run from an elevated-or-normal PowerShell:  .\scripts\install_task_scheduler.ps1
# The time defaults to 05:45 local; pass -At "06:30" to change it.

param(
    [string]$At = "05:45",
    [string]$TaskName = "DimonBrief-Daily"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$script = Join-Path $projectRoot "scripts\run_daily.ps1"

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$script`"" `
    -WorkingDirectory $projectRoot
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -DontStopOnIdleEnd -ExecutionTimeLimit (New-TimeSpan -Hours 3)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Description "Dimon Brief daily news briefing" -Force

Write-Host "Task '$TaskName' registered to run daily at $At."
Write-Host "Remove it later with: Unregister-ScheduledTask -TaskName $TaskName -Confirm:`$false"
