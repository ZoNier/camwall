#!/usr/bin/env python3
"""Local administrative CLI for CamWall."""
from __future__ import annotations

import argparse
import getpass
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

APP_DIR = Path(os.getenv("CAMWALL_INSTALL_DIR", "/opt/camwall"))
AUTH_PATH = Path(os.getenv("CAMWALL_AUTH_FILE", str(APP_DIR / "auth.json")))
ENV_PATH = Path("/etc/camwall/camwall.env")
SERVICE = os.getenv("CAMWALL_SERVICE", "camwall")
HEALTH_URL = "http://127.0.0.1:8080/internal/health"


def require_root() -> None:
    if os.geteuid() != 0:
        raise SystemExit("Помилка: виконай команду через sudo.")


def run(args: list[str], *, check: bool = False, capture: bool = False):
    return subprocess.run(args, check=check, text=True,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.STDOUT if capture else None)


def internal_health() -> dict:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=3) as response:
            return json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Локальний health endpoint недоступний: {exc}") from exc


def command_health(_args) -> int:
    active = run(["systemctl", "is-active", "--quiet", SERVICE]).returncode == 0
    print(f"Service: {'RUNNING' if active else 'STOPPED'}")
    try:
        data = internal_health()
    except RuntimeError as exc:
        print(f"Application: UNAVAILABLE ({exc})")
        return 1
    print(f"Application: {data.get('status', 'unknown').upper()}")
    print(f"FFmpeg: {data.get('ffmpeg', 'unknown')}")
    print(f"Cameras: {len(data.get('ingest', []))}")
    for camera in data.get("ingest", []):
        resolution = (f"{camera.get('width')}x{camera.get('height')}"
                      if camera.get("width") and camera.get("height") else "unknown")
        age = camera.get("last_data_seconds_ago")
        age_text = f"{age}s ago" if age is not None else "n/a"
        print(f"  Camera {camera.get('id')}: {camera.get('state')} | "
              f"{camera.get('codec')} | {resolution} | last data {age_text}")
        if camera.get("error"):
            print(f"    Error: {camera['error']}")
    return 0 if active and data.get("status") == "ok" else 1


def command_status(_args) -> int:
    result = run(["systemctl", "status", SERVICE, "--no-pager", "-l"])
    return result.returncode


def command_logs(args) -> int:
    cmd = ["journalctl", "-u", SERVICE, "--no-pager", f"-n{args.lines}"]
    if args.follow:
        cmd.remove("--no-pager")
        cmd.append("-f")
    return run(cmd).returncode


def command_config_check(_args) -> int:
    errors = []
    try:
        raw = json.loads((APP_DIR / "playlist.json").read_text(encoding="utf-8"))
        cameras = raw.get("cameras", []) if isinstance(raw, dict) else raw
        if not isinstance(cameras, list):
            raise ValueError("playlist.json має містити список камер або об'єкт cameras")
        for index, camera in enumerate(cameras, 1):
            if not isinstance(camera, dict):
                errors.append(f"Камера #{index}: очікується JSON object")
                continue
            url = camera.get("url", "")
            if not isinstance(url, str) or not re.match(r"^(rtsp|rtsps|http|https|udp|srt)://", url, re.I):
                errors.append(f"Камера #{index}: непідтримуваний URL джерела")
            if camera.get("video_mode", "copy") not in {"copy", "h264"}:
                errors.append(f"Камера #{index}: video_mode має бути copy або h264")
            if camera.get("encoder_preset", "veryfast") not in {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium"}:
                errors.append(f"Камера #{index}: некоректний encoder_preset")
            if not 18 <= int(camera.get("encoder_crf", 23)) <= 30:
                errors.append(f"Камера #{index}: encoder_crf має бути в межах 18–30")
        settings_path = APP_DIR / "settings.json"
        if settings_path.exists():
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            if not isinstance(settings, dict):
                errors.append("settings.json має містити JSON object")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        errors.append(str(exc))
    if errors:
        print("Configuration: INVALID")
        for error in errors:
            print(f"  - {error}")
        return 1
    print("Configuration: OK")
    return 0


def command_version(_args) -> int:
    version = "unknown"
    try:
        source = (APP_DIR / "app.py").read_text(encoding="utf-8")
        match = re.search(r'FastAPI\(title="CamWall", version="([^"]+)"', source)
        if match:
            version = match.group(1)
    except OSError:
        pass
    print(f"CamWall {version}")
    return 0


def command_debug(_args) -> int:
    command_health(_args)
    print("\nSystem:")
    run(["python3", "--version"])
    run(["ffmpeg", "-version"])
    print("\nRuntime filesystem:")
    run(["df", "-h", "/run"])
    print("\nFFmpeg processes (arguments intentionally hidden):")
    result = run(["ps", "-C", "ffmpeg", "-o", "pid=,etime=,%cpu=,%mem=,rss="], capture=True)
    print(result.stdout or "(no FFmpeg processes)")
    print("\nRecent CamWall errors:")
    result = run(["journalctl", "-u", SERVICE, "-p", "warning", "--no-pager", "-n", "30"], capture=True)
    # Do not print RTSP credentials if a library or FFmpeg included them in a log line.
    safe = re.sub(r"(?i)(rtsps?://)[^/@\s]+@", r"\1[credentials]@", result.stdout or "")
    print(safe)
    return 0


def rotate_session_secret() -> None:
    import secrets
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    lines = [line for line in lines if not line.startswith("CAMWALL_SESSION_SECRET=")]
    lines.append("CAMWALL_SESSION_SECRET=" + secrets.token_hex(32))
    ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = ENV_PATH.with_suffix(".env.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(ENV_PATH)


def command_reset_password(_args) -> int:
    from pwdlib import PasswordHash
    require_root()
    if not AUTH_PATH.is_file():
        print(f"Не знайдено файл авторизації: {AUTH_PATH}", file=sys.stderr)
        return 1
    password = getpass.getpass("Новий пароль адміністратора: ")
    confirm = getpass.getpass("Повторіть новий пароль: ")
    if password != confirm:
        print("Паролі не збігаються.", file=sys.stderr)
        return 1
    if len(password) < 8:
        print("Пароль має містити щонайменше 8 символів.", file=sys.stderr)
        return 1
    try:
        record = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
        record["password_hash"] = PasswordHash.recommended().hash(password)
        tmp = AUTH_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        # The web service runs as the unprivileged camwall account.
        # A root-owned replacement would make auth.json unreadable to Uvicorn.
        import pwd
        service_uid = pwd.getpwnam("camwall").pw_uid
        service_gid = pwd.getpwnam("camwall").pw_gid
        os.chown(tmp, service_uid, service_gid)
        tmp.replace(AUTH_PATH)
        rotate_session_secret()
    except Exception as exc:
        print(f"Не вдалося оновити пароль: {exc}", file=sys.stderr)
        return 1
    result = run(["systemctl", "restart", SERVICE])
    if result.returncode:
        print("Пароль змінено, але сервіс не перезапустився. Перевір systemctl status.", file=sys.stderr)
        return 1
    print("Пароль адміністратора оновлено. Усі попередні вебсесії анульовано.")
    return 0


def command_restart(_args) -> int:
    require_root()
    return run(["systemctl", "restart", SERVICE]).returncode


def command_reload(_args) -> int:
    require_root()
    if command_config_check(_args):
        return 1
    print("Перезапускаю CamWall, щоб безпечно перечитати конфігурацію...")
    return run(["systemctl", "restart", SERVICE]).returncode


def main() -> int:
    parser = argparse.ArgumentParser(prog="camwall", description="CamWall local administration CLI")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("health", help="стан сервісу та камер").set_defaults(func=command_health)
    sub.add_parser("status", help="детальний стан systemd").set_defaults(func=command_status)
    sub.add_parser("reset-password", help="скинути пароль адміністратора").set_defaults(func=command_reset_password)
    sub.add_parser("reload", help="перевірити конфігурацію та перезапустити CamWall").set_defaults(func=command_reload)
    sub.add_parser("restart", help="перезапустити сервіс").set_defaults(func=command_restart)
    sub.add_parser("version", help="версія CamWall").set_defaults(func=command_version)
    sub.add_parser("debug", help="зібрати локальну діагностику").set_defaults(func=command_debug)
    logs = sub.add_parser("logs", help="перегляд журналу")
    logs.add_argument("-n", "--lines", type=int, default=100)
    logs.add_argument("-f", "--follow", action="store_true")
    logs.set_defaults(func=command_logs)
    sub.add_parser("config-check", help="перевірити JSON конфігурацію").set_defaults(func=command_config_check)
    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return 0
    if args.command in {"reset-password", "reload", "restart", "debug", "status", "logs", "config-check"}:
        require_root()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
