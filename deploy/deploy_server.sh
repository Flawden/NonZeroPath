#!/usr/bin/env bash
# Deploy a tested release archive on the server (run by CI over SSH as `lab`).
# NEVER touches NZP_DATA_DIR, /etc/nzp/nzp.env, NGINX/TLS config, or app_settings.
set -euo pipefail

ROOT=/srv/nzp
SERVICE=nzp
HEALTH_URL=http://127.0.0.1:8000/health
SHA=""
ARCHIVE=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --sha) SHA="${2:-}"; shift 2 ;;
    --archive) ARCHIVE="${2:-}"; shift 2 ;;
    --root) ROOT="${2:-}"; shift 2 ;;
    --service) SERVICE="${2:-}"; shift 2 ;;
    --health-url) HEALTH_URL="${2:-}"; shift 2 ;;
    *) echo "ERROR: unknown argument $1" >&2; exit 2 ;;
  esac
done

if ! [[ "$SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "ERROR: invalid commit SHA" >&2
  exit 2
fi
if [ ! -f "$ARCHIVE" ]; then
  echo "ERROR: release archive not found: $ARCHIVE" >&2
  exit 2
fi
if [ ! -x "$ROOT/venv/bin/python" ]; then
  echo "ERROR: $ROOT/venv missing; run deploy/setup-server.sh once" >&2
  exit 1
fi
if [ ! -d /var/lib/nzp/data ] || [ ! -r /etc/nzp/nzp.env ]; then
  echo "ERROR: server not initialized (/var/lib/nzp/data or /etc/nzp/nzp.env missing)" >&2
  exit 1
fi

CURRENT="$ROOT/current"
RELEASES="$ROOT/releases"
mkdir -p "$RELEASES"

PREVIOUS=""
if [ -L "$CURRENT" ]; then
  PREVIOUS="$(readlink -f "$CURRENT")"
  [ -d "$PREVIOUS" ] || PREVIOUS=""
elif [ -e "$CURRENT" ]; then
  echo "ERROR: $CURRENT is a real directory, not a symlink. Refusing to overwrite manual install." >&2
  exit 1
fi

switch_symlink() {
  local dest="$1"
  rm -f -- "$ROOT/.current.new"
  ln -s "$dest" "$ROOT/.current.new"
  mv -Tf "$ROOT/.current.new" "$CURRENT"
}

restart_service() {
  if sudo -n systemctl is-active --quiet "$SERVICE"; then
    sudo -n systemctl restart "$SERVICE"
  else
    sudo -n systemctl start "$SERVICE"
  fi
}

health_ok() {
  for _ in $(seq 1 30); do
    if curl -fsS --max-time 3 "$HEALTH_URL" \
      | "$ROOT/venv/bin/python" -c 'import json,sys; d=json.load(sys.stdin); assert d.get("db_ok") is True; assert int(d.get("schema_version") or 0) >= 11' 2>/dev/null; then
      return 0
    fi
    sleep 2
  done
  return 1
}

TARGET="$RELEASES/$SHA"
if [ "$PREVIOUS" = "$TARGET" ] && [ -f "$TARGET/app/main.py" ]; then
  # Same SHA redeploy: never delete the currently active release directory.
  echo "Release $SHA already active; restarting service."
  rm -f -- "$ARCHIVE"
  restart_service
  if ! health_ok; then
    echo "ERROR: health check failed after restart" >&2
    sudo -n journalctl -u "$SERVICE" -n 30 --no-pager >&2 || true
    exit 1
  fi
  printf '%s redeploy_ok sha=%s\n' "$(date -u +%FT%TZ)" "$SHA" >> "$ROOT/deploy.log"
  echo "DEPLOY_OK sha=$SHA"
  exit 0
fi

if [ -d "$TARGET" ]; then
  rm -rf -- "$TARGET"
fi
mkdir -p "$TARGET"
tar -xzf "$ARCHIVE" -C "$TARGET"

for required in app/main.py requirements.txt content; do
  if [ ! -e "$TARGET/$required" ]; then
    echo "ERROR: release archive missing $required" >&2
    exit 1
  fi
done
if [ -e "$TARGET/.env" ]; then
  echo "ERROR: release archive contains .env" >&2
  exit 1
fi

switch_symlink "$TARGET"

if [ -z "$PREVIOUS" ] || ! cmp -s "$PREVIOUS/requirements.txt" "$TARGET/requirements.txt"; then
  "$ROOT/venv/bin/python" -m pip install --disable-pip-version-check -r "$TARGET/requirements.txt"
fi

restart_service

if ! health_ok; then
  echo "ERROR: health check failed after deploy; rolling back" >&2
  sudo -n journalctl -u "$SERVICE" -n 30 --no-pager >&2 || true
  if [ -n "$PREVIOUS" ] && [ -d "$PREVIOUS" ]; then
    switch_symlink "$PREVIOUS"
    restart_service
    if ! health_ok; then
      echo "ERROR: rollback also failed; manual intervention required" >&2
      exit 1
    fi
    echo "ROLLED_BACK_TO=$PREVIOUS" >&2
  fi
  exit 1
fi

rm -f -- "$ARCHIVE"
# Keep the last 5 releases (data dir is outside releases and never pruned).
mapfile -t stale < <(
  find "$RELEASES" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' \
    | sort -n | head -n -5 | cut -d' ' -f2-
)
for dir in "${stale[@]}"; do
  if [ "$dir" != "$TARGET" ] && [ "$dir" != "$PREVIOUS" ]; then
    rm -rf -- "$dir"
  fi
done

printf '%s deploy_ok sha=%s previous=%s\n' "$(date -u +%FT%TZ)" "$SHA" "${PREVIOUS:-none}" >> "$ROOT/deploy.log"
echo "DEPLOY_OK sha=$SHA"
