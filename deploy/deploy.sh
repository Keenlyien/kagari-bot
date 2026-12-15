#!/usr/bin/env bash
# Update the bot on the server to the latest main and restart it.
# Run on the server:  bash deploy/deploy.sh
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/kagari}"
SERVICE="${SERVICE:-kagari}"

cd "$APP_DIR"
git fetch --prune origin
git checkout main
git pull --ff-only origin main

[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -r requirements.txt

sudo systemctl restart "$SERVICE"
sleep 10
if systemctl is-active --quiet "$SERVICE"; then
  echo "Deployed $(git rev-parse --short HEAD). The service is running; last log lines:"
  journalctl -u "$SERVICE" -n 8 --no-pager
else
  echo "The service is not running after the restart. Last log lines:" >&2
  journalctl -u "$SERVICE" -n 30 --no-pager >&2
  exit 1
fi
