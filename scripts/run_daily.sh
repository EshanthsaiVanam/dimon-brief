#!/usr/bin/env bash
# Dimon Brief — daily run for cron/systemd on macOS/Linux.
# Example crontab (05:45 local): 45 5 * * * /path/to/Dimon-Brief/scripts/run_daily.sh
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

PYTHON="$PROJECT_ROOT/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  echo "Virtual environment not found. Run 'uv sync' in $PROJECT_ROOT first." >&2
  exit 1
fi

exec "$PYTHON" -m app.cli run-daily
