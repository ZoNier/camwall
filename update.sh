#!/usr/bin/env bash
set -Eeuo pipefail

# Self-contained updater. It can be run from the installed application directory:
#   sudo bash /opt/camwall/update.sh

if [[ $EUID -ne 0 ]]; then
  echo "Запусти від root: sudo bash /opt/camwall/update.sh"
  exit 1
fi

REPO_URL="${CAMWALL_REPO_URL:-https://github.com/ZoNier/camwall.git}"
BRANCH="${CAMWALL_BRANCH:-main}"
INSTALL_DIR="${CAMWALL_INSTALL_DIR:-/opt/camwall}"
SERVICE="${CAMWALL_SERVICE:-camwall}"
COMMIT_FILE="$INSTALL_DIR/.camwall-commit"
TMP_DIR="$(mktemp -d)"
cleanup() { rm -rf "$TMP_DIR"; }
trap cleanup EXIT

if ! command -v git >/dev/null 2>&1; then
  echo "Помилка: git не встановлено. Встанови його через apt install git."
  exit 1
fi
if ! id camwall >/dev/null 2>&1; then
  echo "Помилка: системний користувач camwall не існує. Спочатку встанови CamWall через install.sh."
  exit 1
fi

install_optional_gstreamer_preview() {
  local mode="${CAMWALL_INSTALL_GSTREAMER:-auto}"
  local should_install=0

  case "$mode" in
    1|yes|true) should_install=1 ;;
    0|no|false) return 0 ;;
    auto)
      if [[ -e /dev/video-dec1 || -e /dev/video-dec2 ]] || {
        [[ -r /proc/device-tree/compatible ]] && grep -aqi 'rockchip' /proc/device-tree/compatible
      }; then
        should_install=1
      fi
      ;;
    *)
      echo "Попередження: невідоме CAMWALL_INSTALL_GSTREAMER=$mode; пропускаю GStreamer."
      return 0
      ;;
  esac

  if (( should_install )); then
    if ! command -v gst-inspect-1.0 >/dev/null 2>&1 ||
       ! gst-inspect-1.0 v4l2slh264dec >/dev/null 2>&1; then
      if apt-cache show gstreamer1.0-plugins-bad >/dev/null 2>&1; then
        if ! apt-get install -y --no-install-recommends \
          gstreamer1.0-tools gstreamer1.0-plugins-base \
          gstreamer1.0-plugins-good gstreamer1.0-plugins-bad; then
          echo "Попередження: не вдалося встановити необов'язкові GStreamer-пакети; FFmpeg fallback залишиться доступним."
        fi
      else
        echo "Попередження: GStreamer-пакети недоступні; FFmpeg fallback залишиться доступним."
      fi
    fi
    for device_group in video render; do
      if getent group "$device_group" >/dev/null 2>&1; then
        usermod -aG "$device_group" "camwall"
      fi
    done
  fi
}

install_optional_gstreamer_preview()
if [[ ! -x "$INSTALL_DIR/venv/bin/pip" ]]; then
  echo "Помилка: не знайдено $INSTALL_DIR/venv/bin/pip. Спочатку встанови CamWall через install.sh."
  exit 1
fi

echo "Перевіряю останню версію $REPO_URL ($BRANCH)..."
REMOTE_COMMIT="$(git ls-remote "$REPO_URL" "refs/heads/$BRANCH" | awk 'NR==1 {print $1}')"
if [[ -z "$REMOTE_COMMIT" ]]; then
  echo "Помилка: не вдалося отримати коміт з GitHub. Перевір мережу та назву гілки."
  exit 1
fi

CURRENT_COMMIT=""
if [[ -f "$COMMIT_FILE" ]]; then
  CURRENT_COMMIT="$(cat "$COMMIT_FILE")"
fi
if [[ "$CURRENT_COMMIT" == "$REMOTE_COMMIT" ]]; then
  echo "CamWall вже оновлений ($REMOTE_COMMIT). Змін немає."
  exit 0
fi

echo "Завантажую код..."
git clone --quiet --depth 1 --branch "$BRANCH" "$REPO_URL" "$TMP_DIR/repo"
SOURCE="$TMP_DIR/repo"
NEW_COMMIT="$(git -C "$SOURCE" rev-parse HEAD)"

for file in app.py requirements.txt settings.example.json playlist.example.json update.sh uninstall.sh static/index.html static/favicon.svg static/vendor/hls.min.js static/vendor/HLSJS-LICENSE.txt systemd/camwall.service camwall_cli.py camwall; do
  if [[ ! -f "$SOURCE/$file" ]]; then
    echo "Помилка: у репозиторії відсутній файл $file"
    exit 1
  fi
done

echo "Оновлюю файли застосунку (камери та settings.json не перезаписуються)..."
# HLS media is now transient under /run; remove the former persistent disk cache.
systemctl stop "$SERVICE" 2>/dev/null || true
rm -rf "$INSTALL_DIR/hls"
install -d -o camwall -g camwall -m 0750 "$INSTALL_DIR" "$INSTALL_DIR/static" "$INSTALL_DIR/static/vendor"

if [[ ! -f "$INSTALL_DIR/playlist.json" ]]; then
  install -o camwall -g camwall -m 0600 "$SOURCE/playlist.example.json" "$INSTALL_DIR/playlist.json"
fi
if [[ ! -f "$INSTALL_DIR/settings.json" ]]; then
  install -o camwall -g camwall -m 0600 "$SOURCE/settings.example.json" "$INSTALL_DIR/settings.json"
fi

install -o camwall -g camwall -m 0640 "$SOURCE/app.py" "$INSTALL_DIR/app.py"
install -o root -g root -m 0640 "$SOURCE/camwall_cli.py" "$INSTALL_DIR/camwall_cli.py"
install -o root -g root -m 0755 "$SOURCE/camwall" /usr/local/bin/camwall
install -o camwall -g camwall -m 0640 "$SOURCE/requirements.txt" "$INSTALL_DIR/requirements.txt"
install -o camwall -g camwall -m 0640 "$SOURCE/static/index.html" "$INSTALL_DIR/static/index.html"
install -o camwall -g camwall -m 0644 "$SOURCE/static/vendor/hls.min.js" "$INSTALL_DIR/static/vendor/hls.min.js"
install -o root -g root -m 0644 "$SOURCE/static/vendor/HLSJS-LICENSE.txt" "$INSTALL_DIR/static/vendor/HLSJS-LICENSE.txt"
install -o root -g root -m 0644 "$SOURCE/static/favicon.svg" "$INSTALL_DIR/static/favicon.svg"
install -o root -g root -m 0750 "$SOURCE/update.sh" "$INSTALL_DIR/update.sh"
install -o root -g root -m 0750 "$SOURCE/uninstall.sh" "$INSTALL_DIR/uninstall.sh"
install -o root -g root -m 0644 "$SOURCE/systemd/camwall.service" "/etc/systemd/system/camwall.service"

echo "Оновлюю залежності Python..."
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

systemctl daemon-reload
echo "Перезапускаю сервіс..."
systemctl restart "$SERVICE"
if ! systemctl is-active --quiet "$SERVICE"; then
  echo "Помилка: сервіс не запустився. Логи:"
  journalctl -u "$SERVICE" -n 100 --no-pager
  exit 1
fi

printf '%s\n' "$NEW_COMMIT" > "$COMMIT_FILE"
chmod 0644 "$COMMIT_FILE"
echo
echo "CamWall успішно оновлено до $NEW_COMMIT"
echo "Файли конфігурації збережено:"
echo "  Камери:       $INSTALL_DIR/playlist.json"
echo "  Налаштування: $INSTALL_DIR/settings.json"
