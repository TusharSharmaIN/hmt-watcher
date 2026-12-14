#!/usr/bin/env bash
# Server-side installer for Ubuntu or Oracle Linux. Safe to run again on every
# deploy: it updates Python packages and the systemd timer, and only sends a
# test alert on the first install. You normally run it via `make deploy` on the Mac.
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
RUN_USER="$(id -un)"
UNIT=/etc/systemd/system/hmt-watcher
cd "$APP_DIR"

FIRST_INSTALL=true
[ -f "$UNIT.timer" ] && FIRST_INSTALL=false

[ -f .env ] || { echo "!!  No .env here. Run 'make push-env' (or 'make deploy') from the Mac."; exit 1; }
chmod 600 .env
mkdir -p logs

if $FIRST_INSTALL; then
  echo "==> Checking this server can reach hmtwatches.in"
  code=$(curl -s -o /dev/null -w '%{http_code}' -A "Mozilla/5.0" --max-time 30 https://www.hmtwatches.in/watches || true)
  echo "    HTTP status: $code"
  [ "$code" = "200" ] || echo "!!  The site didn't answer normally from this server (it may block this IP)."
fi

echo "==> Python environment"
find_python() {
  for c in python3.12 python3.11 python3.10 python3.9 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
      echo "$c"; return 0
    fi
  done
  return 1
}
if [ ! -x venv/bin/python ]; then
  PY="$(find_python || true)"
  if [ -z "$PY" ] || ! "$PY" -m venv venv 2>/dev/null; then
    rm -rf venv
    if command -v apt-get >/dev/null 2>&1; then
      sudo apt-get update -y -qq && sudo apt-get install -y -qq python3 python3-venv
    elif command -v dnf >/dev/null 2>&1; then
      sudo dnf install -y -q python39 || sudo dnf install -y -q python3
    fi
    PY="$(find_python)" || { echo "!!  Could not find or install Python 3.9+"; exit 1; }
    "$PY" -m venv venv
  fi
fi
venv/bin/pip install --quiet --upgrade pip
venv/bin/pip install --quiet -r requirements.txt
echo "    $(venv/bin/python --version)"

if $FIRST_INSTALL; then
  echo "==> Sending a test alert"
  venv/bin/python checker.py --test-alert || echo "!!  Test alert failed; check the values in .env"
fi

# Oracle Linux has SELinux on, which can stop systemd running programs from a home folder.
if command -v getenforce >/dev/null 2>&1 && [ "$(getenforce)" = "Enforcing" ]; then
  sudo chcon -R -h -t bin_t venv/bin || true
fi

MIN=$(grep -E '^CHECK_INTERVAL_MINUTES=' .env | tail -1 | cut -d= -f2 | tr -dc '0-9')
INTERVAL="${MIN:-3}min"

echo "==> systemd timer: every $INTERVAL"
sudo tee "$UNIT.service" >/dev/null <<UNITFILE
[Unit]
Description=HMT watch stock checker
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=$RUN_USER
WorkingDirectory=$APP_DIR
Environment=TZ=Asia/Kolkata
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/checker.py
TimeoutStartSec=300
Nice=10
UNITFILE

sudo tee "$UNIT.timer" >/dev/null <<UNITFILE
[Unit]
Description=Run the HMT watch stock checker every $INTERVAL

[Timer]
OnBootSec=1min
OnUnitActiveSec=$INTERVAL
RandomizedDelaySec=20
AccuracySec=5s

[Install]
WantedBy=timers.target
UNITFILE

sudo systemctl daemon-reload
sudo systemctl enable --quiet hmt-watcher.timer
sudo systemctl restart hmt-watcher.timer     # picks up a changed interval

echo "==> Running a check now"
sudo systemctl start hmt-watcher.service || echo "!!  The check failed; see the log below"
tail -n 6 logs/checker.log 2>/dev/null || true

echo
echo "==> Done ($( $FIRST_INSTALL && echo installed || echo updated )). From the Mac: make status"
