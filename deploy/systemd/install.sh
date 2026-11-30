#!/usr/bin/env bash
# Install the bare-metal path (Path B). Run as root on the target server, from a checkout of this repo.
#
#   sudo deploy/systemd/install.sh /home/b2/b2-intrusion-events
#
# It is idempotent: re-running upgrades the code copy and the units, and leaves /etc/b2/*.env alone
# (those hold site-specific values and possibly a token).
set -euo pipefail
REPO_SRC="${1:-$(cd "$(dirname "$0")/../.." && pwd)}"
APP_DIR="${APP_DIR:-/opt/b2}"
DATA_DIR="${DATA_DIR:-/var/lib/b2}"
CONF_DIR="${CONF_DIR:-/etc/b2}"
USER_NAME="${USER_NAME:-b2}"

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo $0 $*)"; exit 1; }

echo "== user and directories"
id -u "$USER_NAME" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$USER_NAME"
install -d -o "$USER_NAME" -g "$USER_NAME" "$APP_DIR" "$DATA_DIR" "$DATA_DIR/out" "$CONF_DIR"

echo "== code"
command -v rsync >/dev/null || { echo "rsync is required"; exit 1; }
rsync -a --delete --exclude .git --exclude out --exclude .venv --exclude data --exclude '.env' \
  "$REPO_SRC"/ "$APP_DIR"/
rsync -a "$REPO_SRC"/data/ "$DATA_DIR"/media/ 2>/dev/null || true
chown -R "$USER_NAME:$USER_NAME" "$APP_DIR"

echo "== python environment"
command -v python3 >/dev/null || { echo "python3 is required"; exit 1; }
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/app/requirements.txt"
chown -R "$USER_NAME:$USER_NAME" "$APP_DIR/.venv"

echo "== model"
if [ ! -s "$APP_DIR/models/yolov8n_640.onnx" ]; then
  echo "models/yolov8n_640.onnx is missing from the checkout: it ships with the repository (13 MB)"
  exit 1
fi

echo "== configuration"
for f in api worker; do
  if [ ! -f "$CONF_DIR/$f.env" ]; then
    install -o root -g "$USER_NAME" -m 0640 "$APP_DIR/deploy/systemd/b2-$f.env.example" "$CONF_DIR/$f.env"
    sed -i "s#^OUT_DIR=.*#OUT_DIR=$DATA_DIR/out#" "$CONF_DIR/$f.env"
    echo "  wrote $CONF_DIR/$f.env (edit it, then restart the units)"
  fi
done

echo "== units"
install -m 0644 "$APP_DIR"/deploy/systemd/b2-*.service "$APP_DIR"/deploy/systemd/b2-maintenance.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now b2-api.service b2-worker.service b2-maintenance.timer

cat <<MSG

installed. check:
  systemctl status b2-api b2-worker --no-pager
  curl -s localhost:8090/healthz
  journalctl -u b2-worker -n 30 --no-pager

the console is http://<host>:8090 and the fingerprint of this install is the commit you copied:
  git -C $APP_DIR rev-parse --short HEAD 2>/dev/null || echo "(copied without .git)"
MSG
