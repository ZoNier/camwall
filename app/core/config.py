"""Configuration models, validation and persistence."""
from __future__ import annotations
import asyncio, json, logging, os
from pathlib import Path
from typing import Any
from pydantic import BaseModel, Field, ValidationError
BASE_DIR=Path(__file__).resolve().parents[2]
CONFIG_PATH=Path(os.getenv("CAMWALL_CONFIG",str(BASE_DIR/"playlist.json")))
SETTINGS_PATH=Path(os.getenv("CAMWALL_SETTINGS",str(BASE_DIR/"settings.json")))
WEB_DIR=BASE_DIR/"static"
FFMPEG=os.getenv("CAMWALL_FFMPEG","ffmpeg")
FFPROBE=os.getenv("CAMWALL_FFPROBE","ffprobe")
AUTH_PATH=Path(os.getenv("CAMWALL_AUTH_FILE",str(BASE_DIR/"auth.json")))
HLS_DIR=Path(os.getenv("CAMWALL_HLS_DIR",str(BASE_DIR/"hls")))
SESSION_SECRET=os.getenv("CAMWALL_SESSION_SECRET","")
logging.basicConfig(level=os.getenv("CAMWALL_LOG_LEVEL","INFO"),format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log=logging.getLogger("camwall")
class Camera(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=8, max_length=2048)
    source_type: str = "auto"
    video_mode: str = "copy"
    encoder_preset: str = "veryfast"
    encoder_crf: int = Field(default=23, ge=18, le=30)
    favorite: bool = False
    country_name: str | None = None
    enabled: bool = True
    autoplay: bool = False
    audio: bool = False


class Settings(BaseModel):
    grid_columns: int = Field(default=4, ge=1, le=6)
    theme: str = "dark"
    low_latency: bool = True
    reconnect_seconds: int = Field(default=3, ge=1, le=30)


class ConfigModel(BaseModel):
    settings: Settings = Settings()
    cameras: list[Camera] = Field(default_factory=list)


def _atomic_write_json(path: Path, data: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    tmp.replace(path)


def validate_config_data(raw: Any, settings_raw: Any = None) -> ConfigModel:
    legacy_settings: dict[str, Any] = {}
    if isinstance(raw, list):
        cameras_raw = raw
    elif isinstance(raw, dict):
        cameras_raw = raw.get("cameras", [])
        legacy_settings = raw.get("settings", {}) or {}
    else:
        raise ValueError("playlist.json must contain a camera list or an object with cameras")
    if settings_raw is None:
        settings_raw = legacy_settings
    legacy_autoplay = bool(settings_raw.get("autoplay", False))
    legacy_audio = bool(settings_raw.get("stream_audio", False))
    migrated = []
    for item in cameras_raw:
        item = dict(item)
        item.setdefault("autoplay", legacy_autoplay)
        item.setdefault("audio", legacy_audio)
        migrated.append(item)
    settings = Settings.model_validate(settings_raw)
    cameras = [Camera.model_validate(item) for item in migrated]
    for index, camera in enumerate(cameras, 1):
        validate_camera_source(camera, index)
    return ConfigModel(settings=settings, cameras=cameras)


def load_config() -> ConfigModel:
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        settings_raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8")) if SETTINGS_PATH.exists() else None
        candidate = validate_config_data(raw, settings_raw)
        _atomic_write_json(CONFIG_PATH, {"cameras": [c.model_dump() for c in candidate.cameras]}, 0o600)
        _atomic_write_json(SETTINGS_PATH, candidate.settings.model_dump(), 0o600)
        return candidate
    except (OSError, json.JSONDecodeError, ValidationError, ValueError) as exc:
        raise RuntimeError(f"Cannot load CamWall configuration: {exc}") from exc


ALLOWED_SCHEMES = {"rtsp", "rtsps", "http", "https", "udp", "srt"}
SOURCE_TYPES = {"auto", "rtsp", "http", "hls", "udp", "srt"}
ENCODER_PRESETS = {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium"}

def validate_camera_source(camera: Camera, index: int = 1) -> None:
    from urllib.parse import urlsplit
    parsed = urlsplit(camera.url)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise ValueError(f"Camera #{index}: unsupported input protocol")
    if camera.source_type not in SOURCE_TYPES or camera.video_mode not in {"copy", "h264"}:
        raise ValueError(f"Camera #{index}: invalid source or video mode")
    if camera.encoder_preset not in ENCODER_PRESETS:
        raise ValueError(f"Camera #{index}: unsupported encoder preset")
    compatible = (camera.source_type == "auto" or camera.source_type == scheme
                  or camera.source_type == "hls" and scheme in {"http", "https"}
                  or camera.source_type == "http" and scheme == "https"
                  or camera.source_type == "rtsp" and scheme == "rtsps")
    if not compatible:
        raise ValueError(f"Camera #{index}: source type does not match URL protocol")
    if scheme in {"rtsp", "rtsps", "http", "https", "srt"} and not parsed.hostname:
        raise ValueError(f"Camera #{index}: URL must include a host")
    if scheme == "udp" and not parsed.netloc:
        raise ValueError(f"Camera #{index}: UDP URL must include a destination or listen address")

def save_config(config: ConfigModel) -> None:
    _atomic_write_json(SETTINGS_PATH, config.settings.model_dump(), 0o600)
    _atomic_write_json(CONFIG_PATH, {"cameras": [camera.model_dump() for camera in config.cameras]}, 0o600)


config = ConfigModel()
config_lock = asyncio.Lock()
