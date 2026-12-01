# Scheduling on Windows

Two options; the Task Scheduler route is recommended because it does not require
anything to stay running.

## Claude authentication requirement (read first)

The LLM provider uses the Claude Code CLI, whose sign-in belongs to **your
Windows user profile**. For scheduled runs to work:

- The task **must run as the same Windows user** that ran `claude` and signed
  in — never a service account or a different user.
- Keep the default **"Run only when user is logged on"** setting. "Run whether
  user is logged on or not" starts a session without your interactive profile
  context, which can block access to Claude's local authentication (and to the
  publisher browser profile); only change it if you have verified both still
  work in your setup.
- The task inherits your user PATH, so the `claude` executable resolves
  normally; `scripts\run_daily.ps1` already uses the repository's `.venv` and
  working directory.
- If Claude authentication expires, scheduled runs fail with
  `CLAUDE_AUTH_REQUIRED` (visible on the dashboard Runs page). Reauthenticate
  manually: open a terminal as your user, run `claude`, sign in, then
  optionally `uv run python -m app.cli run-daily --resume`.
- Publisher authentication (browser profile / Duo) is a separate concern and
  is unchanged — see [authentication.md](authentication.md).
- No Windows credentials are stored in scripts or this repository.

## Factiva session requirement

The same rule applies to publisher access: the saved Factiva/UT session lives
in `data/browser-profile/` under **your** Windows user profile, so the
scheduled task must run as that user. UT sessions expire periodically and Duo
cannot be automated, so expect to rerun
`python -m app.cli auth-init --source factiva` from time to time. Until you
do, scheduled runs still succeed — they produce a New York Post-only brief
that discloses the four missing Factiva publications.

## Option A — Windows Task Scheduler (recommended)

```powershell
.\scripts\install_task_scheduler.ps1              # daily at 05:45 local
.\scripts\install_task_scheduler.ps1 -At "06:30"  # custom time
```

This registers a task named `DimonBrief-Daily` that runs
`scripts\run_daily.ps1` (which activates `.venv` and runs
`python -m app.cli run-daily`). `-StartWhenAvailable` makes a missed run (PC
asleep) fire when the machine wakes.

Verify:

```powershell
Get-ScheduledTask -TaskName "DimonBrief-Daily"
Start-ScheduledTask -TaskName "DimonBrief-Daily"   # trigger a test run now
```

Remove:

```powershell
Unregister-ScheduledTask -TaskName "DimonBrief-Daily" -Confirm:$false
```

Notes:
- Configure the task to run only when you are logged on if your data directory
  is under your user profile (default settings are fine for most setups).
- Overlap safety: the app's filesystem lock prevents a second concurrent run
  even if Task Scheduler and the dashboard scheduler both fire.

## Option B — keep the dashboard running

`uv run python -m app.cli serve` runs an in-process APScheduler that triggers
the daily run at `DAILY_RUN_TIME` (`.env`, default 05:45 America/Chicago) plus
an hourly retention purge.

### Start the dashboard automatically after reboot

1. Press `Win+R`, type `shell:startup`, Enter.
2. Create `DimonBrief.cmd` in that folder containing:

   ```bat
   @echo off
   cd /d "C:\path\to\dimon-brief"
   start "DimonBrief" /min .venv\Scripts\python.exe -m app.cli serve
   ```

The dashboard will be available at http://127.0.0.1:8770 after every login.
