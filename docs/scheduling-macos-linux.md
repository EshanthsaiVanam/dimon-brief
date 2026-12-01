# Scheduling on macOS / Linux

## cron

```bash
chmod +x scripts/run_daily.sh
crontab -e
# add (05:45 local):
45 5 * * * /path/to/Dimon-Brief/scripts/run_daily.sh >> /path/to/Dimon-Brief/logs/cron.log 2>&1
```

## systemd (Linux)

`/etc/systemd/system/dimon-brief.service`:

```ini
[Unit]
Description=Dimon Brief daily run
After=network-online.target

[Service]
Type=oneshot
User=YOUR_USER
WorkingDirectory=/path/to/Dimon-Brief
ExecStart=/path/to/Dimon-Brief/.venv/bin/python -m app.cli run-daily
```

`/etc/systemd/system/dimon-brief.timer`:

```ini
[Unit]
Description=Dimon Brief daily timer

[Timer]
OnCalendar=*-*-* 05:45:00
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now dimon-brief.timer
systemctl list-timers dimon-brief.timer
```

## launchd (macOS)

`~/Library/LaunchAgents/com.dimonbrief.daily.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
 "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.dimonbrief.daily</string>
  <key>ProgramArguments</key>
  <array><string>/path/to/Dimon-Brief/scripts/run_daily.sh</string></array>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>5</integer><key>Minute</key><integer>45</integer></dict>
  <key>StandardOutPath</key><string>/path/to/Dimon-Brief/logs/launchd.log</string>
  <key>StandardErrorPath</key><string>/path/to/Dimon-Brief/logs/launchd.log</string>
</dict></plist>
```

```bash
launchctl load ~/Library/LaunchAgents/com.dimonbrief.daily.plist
```

## Boot persistence for the dashboard

Run `python -m app.cli serve` under a user systemd service (Linux) or a
launchd agent with `KeepAlive` (macOS) if you want the dashboard always up;
the in-process scheduler then also covers the daily run.
