"""FFmpeg camera ingest, previews and stream lifecycle."""
from __future__ import annotations
import asyncio, json, logging, re, shutil, signal, time
from collections import deque
from contextlib import suppress
from typing import Any
import app.core.config as config_store
from app.core.config import FFMPEG, FFPROBE, HLS_DIR, log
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
        """Generate previews only while at least one authenticated page is active."""
        while True:
            if not manager.has_active_viewers():
                self.preview = None
                await asyncio.sleep(3)
                continue
            await asyncio.sleep(12)
            if not manager.has_active_viewers():
                self.preview = None
                continue
            try:
                if not self.run_token:
                    continue
                segments = sorted(self.hls_dir.glob(f"segment_{self.run_token}_*.m4s"), key=lambda p: p.stat().st_mtime_ns)
                if not segments:
                    continue
                segment = segments[-1]
                if segment.stat().st_size < 188 * 10:
                    continue
                init_segment = self.hls_dir / f"init_{self.run_token}.mp4"
                if not init_segment.is_file():
                    continue
                preview_input = self.hls_dir / ".preview-input.mp4"
                preview_input.write_bytes(init_segment.read_bytes() + segment.read_bytes())
                proc = None
                try:
                    args = [FFMPEG, "-hide_banner", "-loglevel", "error",
                            "-i", str(preview_input), "-an",
                            # Reverse the short segment so the first emitted frame is its newest decoded frame.
                            "-vf", "scale=480:-2", "-frames:v", "1", "-q:v", "7",
                            "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
                    proc = await asyncio.create_subprocess_exec(
                        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                    stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
                    if manager.has_active_viewers() and stdout.startswith(bytes((255, 216))):
                        self.preview = stdout
                except asyncio.CancelledError:
                    if proc and proc.returncode is None:
                        proc.kill()
                        with suppress(Exception):
                            await proc.wait()
                    raise
                finally:
                    preview_input.unlink(missing_ok=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("Preview generation skipped camera=%d: %s", self.camera_id, exc)

    async def run(self) -> None:
        while True:
            camera = config_store.config.cameras[self.camera_id] if self.camera_id < len(config_store.config.cameras) else None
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
            segment_seconds = "1" if config_store.config.settings.low_latency else "2"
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
            await asyncio.sleep(config_store.config.settings.reconnect_seconds)

    def status(self) -> dict[str, Any]:
        idle_seconds = (round(time.monotonic() - self.last_data_at, 1)
                        if self.last_data_at is not None else None)
        effective_state = "stalled" if self.state == "live" and idle_seconds is not None and idle_seconds > 15 else self.state
        return {"id": self.camera_id, "state": effective_state, "codec": self.codec,
                "width": self.width, "height": self.height,
                "last_data_seconds_ago": idle_seconds, "error": self.last_error}


class StreamManager:
    VIEWER_TTL_SECONDS = 35

    def __init__(self):
        self.streams: dict[int, CameraStream] = {}
        self.viewers: dict[str, float] = {}

    def set_viewer(self, viewer_id: str, active: bool) -> None:
        if active:
            self.viewers[viewer_id] = time.monotonic()
        else:
            self.viewers.pop(viewer_id, None)

    def has_active_viewers(self) -> bool:
        now = time.monotonic()
        expired = [key for key, seen in self.viewers.items()
                   if now - seen > self.VIEWER_TTL_SECONDS]
        for key in expired:
            self.viewers.pop(key, None)
        return bool(self.viewers)

    async def _start_camera(self, camera_id: int) -> None:
        stream = CameraStream(camera_id)
        self.streams[camera_id] = stream
        stream.task = asyncio.create_task(stream.run(), name=f"camwall-camera-{camera_id}")
        stream.preview_task = asyncio.create_task(stream.preview_loop(), name=f"camwall-preview-{camera_id}")

    async def start(self) -> None:
        HLS_DIR.mkdir(parents=True, exist_ok=True)
        for camera_id, camera in enumerate(config_store.config.cameras):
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
                for i in range(len(config_store.config.cameras))]


manager = StreamManager()
