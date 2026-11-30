#!/usr/bin/env bash
set -Eeuo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Запусти: sudo bash install.sh" >&2
  exit 1
fi

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${CAMWALL_INSTALL_DIR:-/opt/camwall}"
SERVICE="${CAMWALL_SERVICE:-camwall}"
APP_USER="camwall"

for file in app/__init__.py app/main.py app/core/config.py app/core/security.py app/services/streams.py app/api/routes.py requirements.txt playlist.example.json settings.example.json static/index.html static/favicon.svg static/vendor/hls.min.js static/vendor/HLSJS-LICENSE.txt systemd/camwall.service update.sh uninstall.sh camwall_cli.py camwall; do
  if [[ ! -f "$APP_DIR/$file" ]]; then
    echo "Помилка: не знайдено $APP_DIR/$file" >&2
    exit 1
  fi
done

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates ffmpeg git openssl python3 python3-pip python3-venv

if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$INSTALL_DIR" --shell /usr/sbin/nologin "$APP_USER"
fi

install -d -o "$APP_USER" -g "$APP_USER" -m 0750 "$INSTALL_DIR" "$INSTALL_DIR/static" "$INSTALL_DIR/static/vendor" "$INSTALL_DIR/app"
# Stop an existing instance before removing its former on-disk HLS cache.
systemctl stop "$SERVICE" 2>/dev/null || true
rm -rf "$INSTALL_DIR/hls"

# Preserve existing camera and UI configuration on reinstall.
if [[ ! -f "$INSTALL_DIR/playlist.json" ]]; then
  install -o "$APP_USER" -g "$APP_USER" -m 0600 "$APP_DIR/playlist.example.json" "$INSTALL_DIR/playlist.json"
fi
if [[ ! -f "$INSTALL_DIR/settings.json" ]]; then
  install -o "$APP_USER" -g "$APP_USER" -m 0600 "$APP_DIR/settings.example.json" "$INSTALL_DIR/settings.json"
fi

rm -rf "$INSTALL_DIR/app"
install -d -o "$APP_USER" -g "$APP_USER" -m 0750 "$INSTALL_DIR/app"
cp -a "$APP_DIR/app/." "$INSTALL_DIR/app/"
chown -R "$APP_USER:$APP_USER" "$INSTALL_DIR/app"
find "$INSTALL_DIR/app" -type d -exec chmod 0750 {} +
find "$INSTALL_DIR/app" -type f -exec chmod 0640 {} +
rm -f "$INSTALL_DIR/app.py"
install -o root -g root -m 0640 "$APP_DIR/camwall_cli.py" "$INSTALL_DIR/camwall_cli.py"
install -o root -g root -m 0755 "$APP_DIR/camwall" /usr/local/bin/camwall
install -o "$APP_USER" -g "$APP_USER" -m 0640 "$APP_DIR/requirements.txt" "$INSTALL_DIR/requirements.txt"
install -o "$APP_USER" -g "$APP_USER" -m 0640 "$APP_DIR/static/index.html" "$INSTALL_DIR/static/index.html"
install -o "$APP_USER" -g "$APP_USER" -m 0644 "$APP_DIR/static/vendor/hls.min.js" "$INSTALL_DIR/static/vendor/hls.min.js"
install -o root -g root -m 0644 "$APP_DIR/static/vendor/HLSJS-LICENSE.txt" "$INSTALL_DIR/static/vendor/HLSJS-LICENSE.txt"
install -o root -g root -m 0644 "$APP_DIR/static/favicon.svg" "$INSTALL_DIR/static/favicon.svg"
install -o root -g root -m 0750 "$APP_DIR/update.sh" "$INSTALL_DIR/update.sh"
install -o root -g root -m 0750 "$APP_DIR/uninstall.sh" "$INSTALL_DIR/uninstall.sh"

python3 -m venv "$INSTALL_DIR/venv"
"$INSTALL_DIR/venv/bin/pip" install --upgrade pip
"$INSTALL_DIR/venv/bin/pip" install -r "$INSTALL_DIR/requirements.txt"

# Create the first administrator credentials only once. Existing credentials survive updates.
install -d -o root -g root -m 0700 /etc/camwall
if [[ ! -f "$INSTALL_DIR/auth.json" ]]; then
  INITIAL_PASSWORD="$(openssl rand -hex 18)"
  CAMWALL_AUTH_OUT="$INSTALL_DIR/auth.json" CAMWALL_INITIAL_PASSWORD="$INITIAL_PASSWORD" "$INSTALL_DIR/venv/bin/python" - <<'PY'
import json, os
from pwdlib import PasswordHash
path = os.environ["CAMWALL_AUTH_OUT"]
data = {"username": "admin", "password_hash": PasswordHash.recommended().hash(os.environ["CAMWALL_INITIAL_PASSWORD"])}
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f)
    f.write("\n")
os.chmod(path, 0o600)
PY
  chown camwall:camwall "$INSTALL_DIR/auth.json"
  echo "CAMWALL_INITIAL_PASSWORD=$INITIAL_PASSWORD"
  echo "Збережи цей пароль адміністратора — він показується лише один раз."
fi
if [[ ! -f /etc/camwall/camwall.env ]] || ! grep -q '^CAMWALL_SESSION_SECRET=' /etc/camwall/camwall.env; then
  SESSION_SECRET="$(openssl rand -hex 32)"
  printf 'CAMWALL_SESSION_SECRET=%s\nCAMWALL_COOKIE_SECURE=0\n' "$SESSION_SECRET" > /etc/camwall/camwall.env
  chmod 0600 /etc/camwall/camwall.env
fi
chmod 0600 /etc/camwall/camwall.env
if [[ -f "$INSTALL_DIR/auth.json" ]]; then
  chown camwall:camwall "$INSTALL_DIR/auth.json"
  chmod 0600 "$INSTALL_DIR/auth.json"
fi

install -o root -g root -m 0644 "$APP_DIR/systemd/camwall.service" "/etc/systemd/system/$SERVICE.service"
systemctl daemon-reload
systemctl enable "$SERVICE"
systemctl restart "$SERVICE"

if ! systemctl is-active --quiet "$SERVICE"; then
  echo "Помилка: CamWall не запустився. Останні логи:" >&2
  journalctl -u "$SERVICE" -n 80 --no-pager >&2 || true
  exit 1
fi

echo
echo "CamWall успішно встановлено."
echo "Камери:          $INSTALL_DIR/playlist.json"
echo "Налаштування UI: $INSTALL_DIR/settings.json"
echo "Стан:            sudo systemctl status $SERVICE"
echo "Логи:            sudo camwall logs --follow"
echo "CLI:             camwall --help"
echo "Web UI:          http://IP_СЕРВЕРА:8080"
echo "Увага: автентифікація не налаштована; обмеж доступ до порту 8080."
