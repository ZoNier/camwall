from __future__ import annotations

import asyncio
import json
import ipaddress
import logging
import os
import re
import shutil
import signal
import time
from collections import deque
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from starlette.middleware.sessions import SessionMiddleware
from pwdlib import PasswordHash
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.getenv("CAMWALL_CONFIG", str(BASE_DIR / "playlist.json")))
SETTINGS_PATH = Path(os.getenv("CAMWALL_SETTINGS", str(BASE_DIR / "settings.json")))
WEB_DIR = BASE_DIR / "static"
FFMPEG = os.getenv("CAMWALL_FFMPEG", "ffmpeg")
FFPROBE = os.getenv("CAMWALL_FFPROBE", "ffprobe")
AUTH_PATH = Path(os.getenv("CAMWALL_AUTH_FILE", str(BASE_DIR / "auth.json")))
HLS_DIR = Path(os.getenv("CAMWALL_HLS_DIR", str(BASE_DIR / "hls")))
SESSION_SECRET = os.getenv("CAMWALL_SESSION_SECRET", "")
PASSWORD_HASHER = PasswordHash.recommended()
LOGIN_ATTEMPTS: dict[str, tuple[int, float]] = {}
logging.basicConfig(level=os.getenv("CAMWALL_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("camwall")

GST_LAUNCH = os.getenv("CAMWALL_GST_LAUNCH", "gst-launch-1.0")
GST_INSPECT = os.getenv("CAMWALL_GST_INSPECT", "gst-inspect-1.0")
PREVIEW_INTERVAL = 12
PREVIEW_BACKEND = os.getenv("CAMWALL_PREVIEW_BACKEND", "auto").strip().lower()
if PREVIEW_BACKEND not in {"auto", "gstreamer", "ffmpeg"}:
    log.warning("Unknown CAMWALL_PREVIEW_BACKEND=%r; using auto", PREVIEW_BACKEND)
    PREVIEW_BACKEND = "auto"
_GST_H264_DECODER_AVAILABLE: bool | None = None
_GST_PREVIEW_RUNTIME_DISABLED = False
_GST_PREVIEW_RUNTIME_CONFIRMED = False
_GST_PREVIEW_CHECK_LOCK = asyncio.Lock()


async def _gst_h264_decoder_available() -> bool:
    """Check for the optional stateless V4L2 H.264 decoder without making it a dependency."""
    global _GST_H264_DECODER_AVAILABLE
    if PREVIEW_BACKEND == "ffmpeg" or _GST_PREVIEW_RUNTIME_DISABLED:
        return False
    if _GST_H264_DECODER_AVAILABLE is not None:
        return _GST_H264_DECODER_AVAILABLE
    async with _GST_PREVIEW_CHECK_LOCK:
        if _GST_H264_DECODER_AVAILABLE is not None:
            return _GST_H264_DECODER_AVAILABLE
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                GST_INSPECT, "v4l2slh264dec",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(proc.wait(), timeout=5)
            _GST_H264_DECODER_AVAILABLE = proc.returncode == 0
        except (FileNotFoundError, PermissionError):
            _GST_H264_DECODER_AVAILABLE = False
        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                proc.kill()
                with suppress(Exception):
                    await proc.wait()
            _GST_H264_DECODER_AVAILABLE = False
        if _GST_H264_DECODER_AVAILABLE:
            log.info("GStreamer v4l2slh264dec detected; hardware H.264 preview is available")
        else:
            log.info("GStreamer stateless H.264 decoder unavailable; using FFmpeg previews")
        return _GST_H264_DECODER_AVAILABLE


async def _run_gstreamer_preview(path: Path, source_width: int | None,
                                source_height: int | None) -> bytes | None:
    """Decode one H.264 preview frame with the optional V4L2 Request API decoder."""
    global _GST_PREVIEW_RUNTIME_DISABLED, _GST_PREVIEW_RUNTIME_CONFIRMED
    if not await _gst_h264_decoder_available():
        return None

    width = 480
    aspect_width = source_width if source_width and source_width > 0 else 16
    aspect_height = source_height if source_height and source_height > 0 else 9
    height = max(2, int(round((width * aspect_height / aspect_width) / 2)) * 2)
    args = [
        GST_LAUNCH, "-q",
        "filesrc", f"location={path}",
        "!", "qtdemux", "name=demux",
        "demux.video_0", "!", "queue",
        "!", "h264parse",
        "!", "v4l2slh264dec",
        "!", "videoconvert",
        "!", "videoscale",
        "!", f"video/x-raw,width={width},height={height}",
        "!", "identity", "eos-after=1",
        "!", "jpegenc", "quality=80",
        "!", "fdsink", "fd=1",
    ]
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=8)
        if proc.returncode == 0 and stdout.startswith(bytes((255, 216))):
            if not _GST_PREVIEW_RUNTIME_CONFIRMED:
                _GST_PREVIEW_RUNTIME_CONFIRMED = True
                log.info("GStreamer hardware H.264 preview pipeline is working")
            return stdout
        detail = (stderr or b"").decode("utf-8", "replace").strip()
        _GST_PREVIEW_RUNTIME_DISABLED = True
        log.warning("GStreamer hardware preview failed; disabling it and falling back to FFmpeg: %s",
                    detail[-400:] or f"exit code {proc.returncode}")
    except asyncio.TimeoutError:
        if proc and proc.returncode is None:
            proc.kill()
            with suppress(Exception):
                await proc.wait()
        _GST_PREVIEW_RUNTIME_DISABLED = True
        log.warning("GStreamer hardware preview timed out; falling back to FFmpeg")
    except (FileNotFoundError, PermissionError) as exc:
        _GST_PREVIEW_RUNTIME_DISABLED = True
        log.warning("GStreamer hardware preview unavailable (%s); falling back to FFmpeg",
                    type(exc).__name__)
    except asyncio.CancelledError:
        if proc and proc.returncode is None:
            proc.kill()
            with suppress(Exception):
                await proc.wait()
        raise
    return None


def _prepare_preview_input(hls_dir: Path, run_token: str) -> Path | None:
    """Join the fMP4 init segment and newest complete media segment off the event loop."""
    try:
        newest_segment: Path | None = None
        newest_mtime = -1
        for candidate in hls_dir.glob(f"segment_{run_token}_*.m4s"):
            try:
                stat = candidate.stat()
            except FileNotFoundError:
                continue
            if stat.st_size >= 188 * 10 and stat.st_mtime_ns > newest_mtime:
                newest_segment = candidate
                newest_mtime = stat.st_mtime_ns
        if newest_segment is None:
            return None
        init_segment = hls_dir / f"init_{run_token}.mp4"
        if not init_segment.is_file():
            return None
        preview_input = hls_dir / ".preview-input.mp4"
        preview_input.write_bytes(init_segment.read_bytes() + newest_segment.read_bytes())
        return preview_input
    except OSError:
        return None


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


def load_config() -> ConfigModel:
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        legacy_settings: dict[str, Any] = {}
        if isinstance(raw, list):
            cameras_raw = raw
        elif isinstance(raw, dict):
            cameras_raw = raw.get("cameras", [])
            legacy_settings = raw.get("settings", {}) or {}
        else:
            raise ValueError("playlist.json must contain a camera list or an object with cameras")
        if SETTINGS_PATH.exists():
            settings_raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        else:
            settings_raw = legacy_settings
        legacy_autoplay = bool(settings_raw.get("autoplay", False))
        legacy_audio = bool(settings_raw.get("stream_audio", False))
        migrated_cameras = []
        for item in cameras_raw:
            item = dict(item)
            item.setdefault("autoplay", legacy_autoplay)
            item.setdefault("audio", legacy_audio)
            migrated_cameras.append(item)
        settings = Settings.model_validate(settings_raw)
        cameras = [Camera.model_validate(item) for item in migrated_cameras]
        for index, camera in enumerate(cameras, 1):
            validate_camera_source(camera, index)
        _atomic_write_json(CONFIG_PATH, {"cameras": [c.model_dump() for c in cameras]}, 0o600)
        _atomic_write_json(SETTINGS_PATH, settings.model_dump(), 0o600)
        return ConfigModel(settings=settings, cameras=cameras)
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


class CameraStream:
    """One persistent RTSP-to-HLS FFmpeg process per enabled camera; no transcoding."""
    def __init__(self, camera_id: int):
        self.camera_id = camera_id
        self.task: asyncio.Task | None = None
        self.preview_task: asyncio.Task | None = None
        self.probe_task: asyncio.Task | None = None
        self.process: asyncio.subprocess.Process | None = None
        self.hls_dir = HLS_DIR / str(camera_id)
        self.preview: bytes | None = None
        self.ffmpeg_stderr: deque[str] = deque(maxlen=20)
        self.state = "starting"
        self.codec = "unknown"
        self.width: int | None = None
        self.height: int | None = None
        self.last_error: str | None = None
        self.last_data_at: float | None = None
        self.probe_attempted = False
        self.run_token: str | None = None
        # Enable only after FFmpeg confirms that copied AAC arrives as ADTS.
        self.audio_bsf_adtstoasc = False

    async def probe(self, url: str) -> None:
        args = [FFPROBE, "-v", "error"]
        if url.lower().startswith(("rtsp://", "rtsps://")):
            args += ["-rtsp_transport", "tcp"]
        args += ["-select_streams", "v:0", "-show_entries", "stream=codec_name,width,height", "-of", "json", url]
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=8)
            if proc.returncode != 0:
                detail = (stderr or b"").decode("utf-8", "replace").strip()
                detail = re.sub(r"(?i)(rtsps?://)[^/@\s]+@", r"\1[credentials]@", detail)
                self.last_error = "ffprobe failed" + (f": {detail[-500:]}" if detail else "")
                log.warning("Codec probe failed camera=%d exit=%s: %s",
                            self.camera_id, proc.returncode, detail[-500:] or "(no details)")
                return
            data = json.loads(stdout or b"{}")
            streams = data.get("streams") or []
            if streams:
                stream = streams[0]
                self.codec = str(stream.get("codec_name") or "unknown").lower()
                self.width = stream.get("width")
                self.height = stream.get("height")
            else:
                self.last_error = "ffprobe: video stream not found"
        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                proc.kill()
                with suppress(Exception):
                    await proc.wait()
            self.last_error = "ffprobe timed out after 8 seconds"
            log.warning("Codec probe timed out camera=%d", self.camera_id)
        except asyncio.CancelledError:
            if proc and proc.returncode is None:
                proc.kill()
                with suppress(Exception):
                    await proc.wait()
            raise
        except Exception as exc:
            self.last_error = f"ffprobe: {type(exc).__name__}"
            log.warning("Codec probe failed camera=%d: %s", self.camera_id, type(exc).__name__)

    async def capture_stderr(self, reader: asyncio.StreamReader | None) -> None:
        if reader is None:
            return
        while line := await reader.readline():
            message = line.decode("utf-8", "replace").strip()
            if not message:
                continue
            message = re.sub(r"(?i)(rtsps?://)[^/@\s]+@", r"\1[credentials]@", message)
            self.ffmpeg_stderr.append(message[-1000:])

    async def preview_loop(self) -> None:
        """Create a JPEG preview from the latest HLS segment without blocking the event loop."""
        camera_count = max(1, len(config.cameras))
        # Spread cameras across the unchanged 12-second preview interval.
        await asyncio.sleep(1 + PREVIEW_INTERVAL * self.camera_id / camera_count)
        while True:
            await asyncio.sleep(PREVIEW_INTERVAL)
            try:
                if not self.run_token:
                    continue
                preview_input = await asyncio.to_thread(
                    _prepare_preview_input, self.hls_dir, self.run_token)
                if preview_input is None:
                    continue
                try:
                    preview = None
                    if self.codec == "h264" and PREVIEW_BACKEND != "ffmpeg":
                        preview = await _run_gstreamer_preview(
                            preview_input, self.width, self.height)
                    if preview is None:
                        args = [FFMPEG, "-hide_banner", "-loglevel", "error",
                                "-i", str(preview_input), "-an",
                                "-vf", "scale=480:-2:flags=fast_bilinear",
                                "-frames:v", "1", "-q:v", "7",
                                "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
                        proc = None
                        try:
                            proc = await asyncio.create_subprocess_exec(
                                *args, stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.DEVNULL)
                            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
                            if stdout.startswith(bytes((255, 216))):
                                preview = stdout
                        except asyncio.TimeoutError:
                            if proc and proc.returncode is None:
                                proc.kill()
                                with suppress(Exception):
                                    await proc.wait()
                            log.debug("FFmpeg preview timed out camera=%d", self.camera_id)
                        except asyncio.CancelledError:
                            if proc and proc.returncode is None:
                                proc.kill()
                                with suppress(Exception):
                                    await proc.wait()
                            raise
                    if preview:
                        self.preview = preview
                finally:
                    await asyncio.to_thread(preview_input.unlink, missing_ok=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("Preview generation skipped camera=%d: %s", self.camera_id, exc)

    async def run(self) -> None:
        while True:
            camera = config.cameras[self.camera_id] if self.camera_id < len(config.cameras) else None
            if camera is None or not camera.enabled:
                self.state = "disabled"
                return
            self.state = "connecting"
            self.run_token = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"_{time.time_ns() % 1_000_000_000:09d}"
            init_filename = f"init_{self.run_token}.mp4"
            self.last_data_at = None
            self.ffmpeg_stderr.clear()
            self.codec = "unknown"
            self.width = None
            self.height = None
            self.hls_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(self.hls_dir, ignore_errors=True)
            self.hls_dir.mkdir(parents=True, exist_ok=True)
            # ffprobe is diagnostic only. Never block or gate the RTSP-to-HLS pipeline.
            self.probe_attempted = False
            segment_seconds = "1" if config.settings.low_latency else "2"
            source_scheme = camera.url.split(":", 1)[0].lower()
            args = [FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostdin", "-fflags", "+discardcorrupt"]
            if source_scheme in {"rtsp", "rtsps"}:
                args += ["-rtsp_transport", "tcp", "-timeout", "15000000"]
            args += ["-i", camera.url, "-map", "0:v:0"]
            if camera.video_mode == "h264":
                args += ["-c:v", "libx264", "-preset", camera.encoder_preset,
                         "-crf", str(camera.encoder_crf), "-pix_fmt", "yuv420p", "-profile:v", "main"]
            else:
                args += ["-c:v", "copy"]
            if camera.audio:
                args += ["-map", "0:a:0?"]
                if camera.video_mode == "h264":
                    args += ["-c:a", "aac", "-b:a", "128k"]
                else:
                    args += ["-c:a", "copy"]
                    if self.audio_bsf_adtstoasc:
                        # ADTS -> AudioSpecificConfig; bitstream conversion only, no re-encoding.
                        args += ["-bsf:a", "aac_adtstoasc"]
            else:
                args += ["-an"]
            args += ["-f", "hls", "-hls_time", segment_seconds, "-hls_list_size", "6",
                     "-hls_delete_threshold", "2",
                     "-hls_flags", "delete_segments+omit_endlist+independent_segments+temp_file",
                     "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", init_filename,
                     "-hls_segment_filename", str(self.hls_dir / f"segment_{self.run_token}_%09d.m4s"),
                     str(self.hls_dir / "playlist.m3u8")]
            proc = None
            stderr_task = None
            last_segment_mtime = 0
            start_time = time.monotonic()
            try:
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE, start_new_session=True)
                except FileNotFoundError:
                    self.state = "error"
                    self.last_error = f"FFmpeg executable not found: {FFMPEG}"
                    log.exception("Cannot start FFmpeg executable: %s", FFMPEG)
                    return
                self.process = proc
                stderr_task = asyncio.create_task(self.capture_stderr(proc.stderr),
                                                  name=f"camwall-stderr-{self.camera_id}")
                log.info("RTSP-to-HLS FFmpeg started camera=%d codec=%s pid=%d segment=%ss",
                         self.camera_id, self.codec, proc.pid, segment_seconds)
                while proc.returncode is None:
                    await asyncio.sleep(1)
                    # FFmpeg may delete an old HLS segment between glob() and stat().
                    # Ignore that expected race instead of terminating the camera task.
                    newest_mtime = 0
                    newest_size = 0
                    for segment in self.hls_dir.glob("segment_*.m4s"):
                        try:
                            stat = segment.stat()
                        except FileNotFoundError:
                            continue
                        if stat.st_mtime_ns > newest_mtime:
                            newest_mtime = stat.st_mtime_ns
                            newest_size = stat.st_size
                    if newest_size > 0 and newest_mtime != last_segment_mtime:
                        last_segment_mtime = newest_mtime
                        self.last_data_at = time.monotonic()
                        if self.state != "live":
                            self.state = "live"
                            self.last_error = None
                            log.info("HLS segment produced camera=%d", self.camera_id)
                            if not self.probe_attempted and self.probe_task is None:
                                self.probe_attempted = True
                                self.probe_task = asyncio.create_task(
                                    self.probe(camera.url), name=f"camwall-probe-{self.camera_id}")
                    idle = (time.monotonic() - self.last_data_at
                            if self.last_data_at is not None else time.monotonic() - start_time)
                    if idle > 30:
                        self.last_error = "No HLS segment produced for 30 seconds"
                        log.warning("HLS output stalled camera=%d pid=%d; restarting FFmpeg",
                                    self.camera_id, proc.pid)
                        break
                if proc.returncode is not None:
                    if stderr_task:
                        await stderr_task
                    details = " | ".join(self.ffmpeg_stderr)
                    self.last_error = f"FFmpeg exited with code {proc.returncode}" + (f": {details}" if details else "")
                    if (camera.audio and camera.video_mode != "h264"
                            and "malformed aac bitstream detected" in details.lower()
                            and not self.audio_bsf_adtstoasc):
                        self.audio_bsf_adtstoasc = True
                        log.warning(
                            "AAC ADTS detected camera=%d; retrying with aac_adtstoasc bitstream filter (audio remains copied)",
                            self.camera_id)
                    log.warning("FFmpeg exited camera=%d code=%s stderr=%s",
                                self.camera_id, proc.returncode, details or "(empty)")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)
                log.exception("HLS stream failed camera=%d", self.camera_id)
            finally:
                self.process = None
                if self.probe_task and not self.probe_task.done():
                    self.probe_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await self.probe_task
                self.probe_task = None
                if proc is not None and proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.send_signal(signal.SIGTERM)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
                if stderr_task and not stderr_task.done():
                    with suppress(asyncio.CancelledError):
                        await stderr_task
                if self.last_error and self.last_error.startswith("No HLS segment produced"):
                    details = " | ".join(self.ffmpeg_stderr)
                    if details:
                        self.last_error += f": {details}"
                        log.warning("HLS stalled camera=%d stderr=%s", self.camera_id, details)
            self.state = "reconnecting"
            await asyncio.sleep(config.settings.reconnect_seconds)

    def status(self) -> dict[str, Any]:
        idle_seconds = (round(time.monotonic() - self.last_data_at, 1)
                        if self.last_data_at is not None else None)
        effective_state = "stalled" if self.state == "live" and idle_seconds is not None and idle_seconds > 15 else self.state
        return {"id": self.camera_id, "state": effective_state, "codec": self.codec,
                "width": self.width, "height": self.height,
                "last_data_seconds_ago": idle_seconds, "error": self.last_error}


class StreamManager:
    def __init__(self):
        self.streams: dict[int, CameraStream] = {}

    async def _start_camera(self, camera_id: int) -> None:
        stream = CameraStream(camera_id)
        self.streams[camera_id] = stream
        stream.task = asyncio.create_task(stream.run(), name=f"camwall-camera-{camera_id}")
        stream.preview_task = asyncio.create_task(stream.preview_loop(), name=f"camwall-preview-{camera_id}")

    async def start(self) -> None:
        HLS_DIR.mkdir(parents=True, exist_ok=True)
        for camera_id, camera in enumerate(config.cameras):
            if camera.enabled:
                await self._start_camera(camera_id)
                # Avoid a burst of simultaneous RTSP handshakes on camera startup.
                await asyncio.sleep(0.35)

    async def restart(self) -> None:
        await self.stop()
        await self.start()

    async def apply_config(self, previous: ConfigModel, candidate: ConfigModel) -> None:
        count = max(len(previous.cameras), len(candidate.cameras))
        for camera_id in range(count):
            old = previous.cameras[camera_id] if camera_id < len(previous.cameras) else None
            new = candidate.cameras[camera_id] if camera_id < len(candidate.cameras) else None
            old_signature = (old.url, old.source_type, old.enabled, old.audio, old.video_mode, old.encoder_preset, old.encoder_crf) if old else None
            new_signature = (new.url, new.source_type, new.enabled, new.audio, new.video_mode, new.encoder_preset, new.encoder_crf) if new else None
            if old_signature == new_signature:
                continue
            stream = self.streams.pop(camera_id, None)
            if stream:
                if stream.task:
                    stream.task.cancel()
                    with suppress(asyncio.CancelledError):
                        await stream.task
                if stream.preview_task:
                    stream.preview_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await stream.preview_task
                if stream.probe_task:
                    stream.probe_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await stream.probe_task
            if new and new.enabled:
                await self._start_camera(camera_id)

    async def stop(self) -> None:
        tasks = [task for s in self.streams.values() for task in (s.task, s.preview_task, s.probe_task) if task]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        self.streams.clear()

    def statuses(self) -> list[dict[str, Any]]:
        return [self.streams[i].status() if i in self.streams else
                {"id": i, "state": "disabled", "codec": None, "viewers": 0, "error": None}
                for i in range(len(config.cameras))]


manager = StreamManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global config
    config = load_config()
    await manager.start()
    yield
    await manager.stop()


app = FastAPI(title="CamWall", version="2.4.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
if not SESSION_SECRET:
    raise RuntimeError("CAMWALL_SESSION_SECRET is not configured")
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, session_cookie="camwall_session",
                   max_age=30 * 24 * 60 * 60, same_site="strict",
                   https_only=os.getenv("CAMWALL_COOKIE_SECURE", "0") == "1")
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

@app.middleware("http")
async def response_cache_policy(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/api/preview/") and response.status_code >= 400:
        response.headers["Cache-Control"] = "no-store"
    elif (path.startswith("/api/") and not path.startswith("/api/preview/")) or path == "/health" or path == "/":
        response.headers["Cache-Control"] = "no-store"
    elif path.startswith("/static/vendor/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=3600, must-revalidate"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


def auth_record() -> dict[str, str]:
    try:
        data = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
        if not isinstance(data.get("username"), str) or not isinstance(data.get("password_hash"), str):
            raise ValueError("invalid auth file")
        return data
    except Exception as exc:
        log.exception("Cannot read auth configuration")
        raise HTTPException(status_code=503, detail="Authentication is not configured") from exc


def require_same_origin(request: Request) -> None:
    from urllib.parse import urlsplit
    origin = request.headers.get("origin", "")
    parsed = urlsplit(origin)
    host = request.headers.get("host", "")
    if not origin or parsed.netloc != host or parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=403, detail="Invalid request origin")


def require_login(request: Request) -> str:
    username = request.session.get("username")
    issued_at = request.session.get("issued_at")
    remember = bool(request.session.get("remember", False))
    max_age = 30 * 24 * 60 * 60 if remember else 12 * 60 * 60
    if not username or not isinstance(issued_at, (int, float)) or time.time() - issued_at > max_age:
        request.session.clear()
        raise HTTPException(status_code=401, detail="Authentication required")
    return str(username)


class LoginPayload(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    remember: bool = False


class FavoritePayload(BaseModel):
    favorite: bool


class PasswordPayload(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


@app.post("/api/auth/login")
async def login(payload: LoginPayload, request: Request):
    require_same_origin(request)
    now = asyncio.get_running_loop().time()
    ip = request.client.host if request.client else "unknown"
    attempts, blocked_until = LOGIN_ATTEMPTS.get(ip, (0, 0.0))
    if now < blocked_until:
        raise HTTPException(status_code=429, detail="Too many login attempts. Try again later.")
    record = auth_record()
    valid = payload.username == record["username"] and PASSWORD_HASHER.verify(payload.password, record["password_hash"])
    if not valid:
        attempts += 1
        LOGIN_ATTEMPTS[ip] = (attempts, now + 300 if attempts >= 5 else 0.0)
        raise HTTPException(status_code=401, detail="Невірний логін або пароль")
    LOGIN_ATTEMPTS.pop(ip, None)
    request.session.clear()
    request.session["username"] = record["username"]
    request.session["issued_at"] = time.time()
    request.session["remember"] = payload.remember
    return {"ok": True, "username": record["username"]}


@app.get("/api/auth/me")
async def auth_me(request: Request):
    try:
        username = require_login(request)
        return {"authenticated": True, "username": username}
    except HTTPException:
        return {"authenticated": False, "username": None}


@app.post("/api/auth/logout")
async def logout(request: Request):
    require_same_origin(request)
    require_login(request)
    request.session.clear()
    return {"ok": True}


@app.post("/api/auth/password")
async def change_password(payload: PasswordPayload, request: Request):
    require_same_origin(request)
    username = require_login(request)
    record = auth_record()
    if username != record["username"] or not PASSWORD_HASHER.verify(payload.current_password, record["password_hash"]):
        raise HTTPException(status_code=403, detail="Поточний пароль неправильний")
    record["password_hash"] = PASSWORD_HASHER.hash(payload.new_password)
    _atomic_write_json(AUTH_PATH, record, 0o600)
    request.session.clear()
    return {"ok": True}


@app.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/health")
async def health():
    # Public liveness endpoint: intentionally exposes no camera or service details.
    return {"status": "ok"}


@app.get("/internal/health")
async def internal_health(request: Request):
    # Detailed diagnostics are available only to local CLI clients.
    client_host = request.client.host if request.client else ""
    try:
        is_loopback = ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        raise HTTPException(status_code=404, detail="Not found")
    ingest = manager.statuses()
    enabled_ids = [i for i, camera in enumerate(config.cameras) if camera.enabled]
    healthy = all(i < len(ingest) and ingest[i]["state"] == "live" for i in enabled_ids)
    return {"status": "ok" if healthy else "degraded", "cameras": len(config.cameras),
            "ffmpeg": FFMPEG, "ingest": ingest}


@app.get("/api/config")
async def get_config(request: Request):
    require_login(request)
    # Includes RTSP credentials for the settings editor. Restrict this app to trusted networks.
    async with config_lock:
        return config.model_dump()


@app.get("/api/streams")
async def get_streams(request: Request):
    require_login(request)
    return manager.statuses()


@app.get("/api/preview/{camera_id}")
async def get_preview(camera_id: int, request: Request):
    require_login(request)
    stream = manager.streams.get(camera_id)
    if stream is None or stream.preview is None:
        raise HTTPException(status_code=404, detail="Preview is not ready")
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
        "Surrogate-Control": "no-store",
    }
    return Response(content=stream.preview, media_type="image/jpeg", headers=headers)


@app.patch("/api/cameras/{camera_id}/favorite")
async def set_favorite(camera_id: int, payload: FavoritePayload, request: Request):
    require_same_origin(request)
    require_login(request)
    async with config_lock:
        if camera_id < 0 or camera_id >= len(config.cameras):
            raise HTTPException(status_code=404, detail="Camera not found")
        config.cameras[camera_id].favorite = payload.favorite
        save_config(config)
    return {"ok": True, "favorite": payload.favorite}


@app.put("/api/config")
async def put_config(payload: dict[str, Any], request: Request):
    global config
    require_same_origin(request)
    require_login(request)
    try:
        candidate = ConfigModel.model_validate(payload)
        for index, camera in enumerate(candidate.cameras, 1):
            validate_camera_source(camera, index)
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    async with config_lock:
        previous = config
        save_config(candidate)
        config = candidate
        await manager.apply_config(previous, candidate)
    return {"ok": True, "cameras": len(config.cameras)}


@app.get("/hls/{camera_id}/{filename}")
async def get_hls_file(camera_id: int, filename: str, request: Request):
    require_login(request)
    if filename != "playlist.m3u8" and not re.fullmatch(r"init_\d{8}T\d{6}_\d{9}\.mp4|segment_\d{8}T\d{6}_\d{9}_\d{9}\.m4s", filename):
        raise HTTPException(status_code=404, detail="HLS resource not found")
    if camera_id < 0 or camera_id >= len(config.cameras) or not config.cameras[camera_id].enabled:
        raise HTTPException(status_code=404, detail="Camera not found")
    path = HLS_DIR / str(camera_id) / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="HLS resource is not ready")
    media_type = ("application/vnd.apple.mpegurl" if filename == "playlist.m3u8"
                  else "video/mp4")
    no_cache_headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
        "Surrogate-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return FileResponse(path, media_type=media_type, headers=no_cache_headers)


