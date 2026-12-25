#!/usr/bin/env bash
# One-time server bootstrap for CI/CD deployment as SSH user `lab`.
# Run on the server: bash deploy/setup-server.sh
# Idempotent: never overwrites /var/lib/nzp/data or an existing /etc/nzp/nzp.env.
set -euo pipefail

NZP_USER="${NZP_USER:-$(id -un)}"
ROOT="${NZP_DEPLOY_ROOT:-/srv/nzp}"
DATA_DIR="/var/lib/nzp/data"
ENV_FILE="/etc/nzp/nzp.env"
SERVICE="nzp"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$(id -un)" != "$NZP_USER" ]; then
  echo "ERROR: run as $NZP_USER (current: $(id -un))" >&2
  exit 1
fi
if ! sudo -n true 2>/dev/null; then
  echo "ERROR: passwordless sudo required for systemctl $SERVICE" >&2
  exit 1
fi

# 1. Directories (data dir is persistent and never replaced by deploys).
sudo mkdir -p "$ROOT/releases" "$DATA_DIR" /etc/nzp
sudo chown -R "$NZP_USER:$NZP_USER" "$ROOT"
sudo chown "$NZP_USER:$NZP_USER" "$DATA_DIR" /etc/nzp
sudo chmod 0700 "$DATA_DIR" /etc/nzp

# 2. Environment file (created once, never overwritten by CI).
if [ ! -f "$ENV_FILE" ]; then
  sudo install -m 0600 -o "$NZP_USER" -g "$NZP_USER" "$SCRIPT_DIR/nzp.env.example" "$ENV_FILE"
  echo "CREATED $ENV_FILE — EDIT domain in NZP_TRUSTED_HOSTS before first deploy."
else
  echo "KEPT existing $ENV_FILE"
fi

# 3. Shared Python venv (outside releases so it survives release switches).
if [ ! -x "$ROOT/venv/bin/python" ]; then
  python3 -m venv "$ROOT/venv"
fi
if ! "$ROOT/venv/bin/python" -c 'import uvicorn, fastapi' 2>/dev/null; then
  "$ROOT/venv/bin/python" -m pip install --disable-pip-version-check -r "$SCRIPT_DIR/../requirements.txt"
fi

# 4. systemd unit (working dir is the release symlink /srv/nzp/current).
sudo install -m 0644 -o root -g root "$SCRIPT_DIR/nzp.service.example" "/etc/systemd/system/$SERVICE.service"
sudo systemctl daemon-reload

# 5. Least-privilege sudoers drop-in for CI deploys only.
sudo tee /etc/sudoers.d/nzp-deploy >/dev/null <<EOF
$NZP_USER ALL=(root) NOPASSWD: /usr/bin/systemctl start $SERVICE, /usr/bin/systemctl restart $SERVICE, /usr/bin/systemctl status $SERVICE, /usr/bin/systemctl is-active $SERVICE, /usr/bin/systemctl is-active --quiet $SERVICE, /usr/bin/journalctl -u $SERVICE -n 30 --no-pager
EOF
sudo chmod 0440 /etc/sudoers.d/nzp-deploy
sudo visudo -cf /etc/sudoers.d/nzp-deploy

echo "SERVER_SETUP_OK"
echo "Next:"
echo "  1) edit $ENV_FILE (domain / NZP_TRUSTED_HOSTS)"
echo "  2) install deploy/nginx-nzp.conf.example + HTTPS certificates"
echo "  3) configure GitHub secrets (see docs/server-deploy.md), then push to main"
echo "  4) load env (set -a; . $ENV_FILE; set +a) and run 'python -m app.manage bootstrap-owner' ONCE manually after first deploy"
