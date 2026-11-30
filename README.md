# CamWall

Легка вебвідеостіна для Debian та Armbian. Приймає RTSP/RTSPS, HTTP(S), HLS, UDP і SRT через FFmpeg та віддає відео браузеру через HLS.

## Можливості
- Один постійний FFmpeg-процес на кожну увімкнену камеру.
- Stream copy за замовчуванням; опційне перекодування відео в H.264 через libx264.
- Опційне аудіо, автоматичне перепідключення та діагностика ffprobe.
- HLS fMP4 і тимчасові файли в `/run/camwall/hls` (tmpfs).
- JPEG-прев'ю з уже створеного HLS-сегмента без нового RTSP-з'єднання.
- Argon2-авторизація, сесійні cookie, перевірка Origin і локальний CLI.
- Адаптивна сітка, пошук, обрані камери та налаштування потоків.

У режимі `copy` сервер не перекодовує відео. Підтримка H.265/HEVC та аудіокодеків залежить від браузера, ОС і декодера. Для ширшої сумісності можна ввімкнути H.264 для конкретної камери.

## Встановлення
```bash
git clone https://github.com/ZoNier/camwall.git
cd camwall
sudo bash install.sh
```
Після запуску відкрий `http://IP_СЕРВЕРА:8080`. Початковий пароль адміністратора інсталятор показує один раз.

## Оновлення та видалення
```bash
sudo bash /opt/camwall/update.sh
sudo bash /opt/camwall/uninstall.sh
```
Звичайне видалення зберігає `playlist.json` і `settings.json`. Для повного видалення конфігурації використовуй `sudo bash uninstall.sh --purge`.

## Конфігурація
У `/opt/camwall`:
- `playlist.json` — камери та параметри джерел.
- `settings.json` — налаштування інтерфейсу.
- `auth.json` — обліковий запис та Argon2-хеш пароля.

Секрет сесій і параметри cookie зберігаються в `/etc/camwall/camwall.env`. Не додавай реальні URL камер і паролі до публічного репозиторію. Для HTTPS за reverse proxy встанови `CAMWALL_COOKIE_SECURE=1`. Не відкривай порт 8080 безпосередньо в інтернет.

## CLI
```bash
camwall --help
camwall version
sudo camwall health
sudo camwall status
sudo camwall config-check
sudo camwall logs --follow
sudo camwall debug
sudo camwall reload
sudo camwall restart
sudo camwall reset-password
```
Детальний endpoint `/internal/health` доступний лише з loopback.

## Розробка
Код застосунку розміщений у `app/`, тести — у `tests/`.
```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
pip install -e '.[test]'
pytest
```
Архітектура описана в [docs/architecture.md](docs/architecture.md).
