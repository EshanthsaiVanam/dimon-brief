# Registers the Dimon Brief production schedule in Windows Task Scheduler.
#
# Tasks (all: wake the computer, run as soon as possible after a missed
# start, never start a second instance while one runs):
#   DimonBrief-Daily    — 7:00 a.m. CT (8:00 a.m. ET) daily production run,
#                         finishing right before the market open
#   DimonBrief-CatchUp  — at logon (+2 min): reruns a missed/failed morning;
#                         exits quietly when today's brief already exists
#   DimonBrief-Watchdog — 7:35 a.m. daily AND at logon (+4 min): verifies the
#                         run happened; alerts on skip/failure/draft
#   DimonBrief-Audit    — Sunday 9:00 a.m. weekly: independent audit of the
#                         latest published brief (report in data\reports)
#
# Tasks run only when the user is logged on (the browser profile and the
# Windows Credential Manager need the user session). If the machine wakes to
# the lock screen at 5:45 and nobody logs in, the daily task cannot start —
# that is exactly what the CatchUp and logon-triggered Watchdog cover.
#
# Wake timers: enabling them under AC/DC power needs an elevated shell; the
# script tries and prints guidance when it cannot.
#
# Rollback:  powershell -File scripts\install_schedule.ps1 -Uninstall

param([switch]$Uninstall)

$ErrorActionPreference = "Stop"
$taskNames = @("DimonBrief-Daily", "DimonBrief-CatchUp", "DimonBrief-Watchdog", "DimonBrief-Audit")

if ($Uninstall) {
    foreach ($name in $taskNames) {
        try {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction Stop
            Write-Host "removed $name"
        } catch {
            Write-Host "not present: $name"
        }
    }
    exit 0
}

$projectDir = Split-Path -Parent $PSScriptRoot
$uv = (Get-Command uv).Source
$logDir = Join-Path $projectDir "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }

function New-DimonAction([string]$cliArgs, [string]$logName) {
    # cmd.exe wrapper: sets the working directory and appends stdout/stderr
    # to a dated log the app's own structured logging complements.
    $cmd = "/c cd /d `"$projectDir`" && `"$uv`" run python -m app.cli $cliArgs >> `"logs\$logName`" 2>&1"
    New-ScheduledTaskAction -Execute "cmd.exe" -Argument $cmd
}

$settings = New-ScheduledTaskSettingsSet `
    -WakeToRun `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 3) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive

# --- Daily 7:00 CT (8:00 ET) production run ---
$dailyTrigger = New-ScheduledTaskTrigger -Daily -At 7:00am
Register-ScheduledTask -TaskName "DimonBrief-Daily" -Force `
    -Action (New-DimonAction "run-scheduled --trigger scheduled" "scheduler.log") `
    -Trigger $dailyTrigger -Settings $settings -Principal $principal | Out-Null
Write-Host "registered DimonBrief-Daily (daily 7:00 CT / 8:00 ET, wake, catch up if missed)"

# --- Logon catch-up (recovers mornings the machine slept through) ---
$logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$logonTrigger.Delay = "PT2M"
Register-ScheduledTask -TaskName "DimonBrief-CatchUp" -Force `
    -Action (New-DimonAction "run-scheduled --trigger logon" "scheduler.log") `
    -Trigger $logonTrigger -Settings $settings -Principal $principal | Out-Null
Write-Host "registered DimonBrief-CatchUp (at logon +2min; skips when done)"

# --- Watchdog: 7:35 daily + at logon ---
$wdDaily = New-ScheduledTaskTrigger -Daily -At 7:35am
$wdLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$wdLogon.Delay = "PT4M"
Register-ScheduledTask -TaskName "DimonBrief-Watchdog" -Force `
    -Action (New-DimonAction "watchdog" "watchdog.log") `
    -Trigger @($wdDaily, $wdLogon) -Settings $settings -Principal $principal | Out-Null
Write-Host "registered DimonBrief-Watchdog (7:35 daily + logon +4min)"

# --- Weekly independent audit: Sunday 9:00 ---
$auditTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At 9:00am
Register-ScheduledTask -TaskName "DimonBrief-Audit" -Force `
    -Action (New-DimonAction "audit-brief --latest" "audit.log") `
    -Trigger $auditTrigger -Settings $settings -Principal $principal | Out-Null
Write-Host "registered DimonBrief-Audit (Sunday 9:00, independent audit of the latest brief)"

# --- Wake timers (best effort; needs elevation) ---
try {
    powercfg /SETACVALUEINDEX SCHEME_CURRENT SUB_SLEEP RTCWAKE 1 2>&1 | Out-Null
    powercfg /SETDCVALUEINDEX SCHEME_CURRENT SUB_SLEEP RTCWAKE 1 2>&1 | Out-Null
    powercfg /SETACTIVE SCHEME_CURRENT 2>&1 | Out-Null
    Write-Host "wake timers enabled (AC + DC)"
} catch {
    Write-Host "NOTE: could not enable wake timers (needs an elevated shell)."
    Write-Host "  Run as admin:  powercfg /SETACVALUEINDEX SCHEME_CURRENT SUB_SLEEP RTCWAKE 1"
    Write-Host "  and:           powercfg /SETACTIVE SCHEME_CURRENT"
}

Write-Host ""
Write-Host "Verify:  schtasks /query /tn DimonBrief-Daily /v /fo LIST"
Write-Host "Dry run: schtasks /run /tn DimonBrief-Daily   (skips if today's brief exists)"
