"""FastAPI HTTP routes."""
from __future__ import annotations
import asyncio, ipaddress, json, re, time
from typing import Any
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, ValidationError
import app.core.config as config_store
from app.core.config import (AUTH_PATH, FFMPEG, HLS_DIR, WEB_DIR, ConfigModel, _atomic_write_json, config_lock, save_config, validate_camera_source)
from app.services.streams import manager
from app.core.security import LOGIN_ATTEMPTS, PASSWORD_HASHER, auth_record, require_login, require_same_origin
router=APIRouter()
class LoginPayload(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    remember: bool = False


class FavoritePayload(BaseModel):
    favorite: bool


class PasswordPayload(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


@router.post("/api/auth/login")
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


@router.get("/api/auth/me")
async def auth_me(request: Request):
    try:
        username = require_login(request)
        return {"authenticated": True, "username": username}
    except HTTPException:
        return {"authenticated": False, "username": None}


@router.post("/api/auth/logout")
async def logout(request: Request):
    require_same_origin(request)
    require_login(request)
    request.session.clear()
    return {"ok": True}


@router.post("/api/auth/password")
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


@router.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html")


@router.get("/health")
async def health():
    # Public liveness endpoint: intentionally exposes no camera or service details.
    return {"status": "ok"}


@router.get("/internal/health")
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
    enabled_ids = [i for i, camera in enumerate(config_store.config.cameras) if camera.enabled]
    healthy = all(i < len(ingest) and ingest[i]["state"] == "live" for i in enabled_ids)
    return {"status": "ok" if healthy else "degraded", "cameras": len(config_store.config.cameras),
            "ffmpeg": FFMPEG, "ingest": ingest}


@router.get("/api/config")
async def get_config(request: Request):
    require_login(request)
    # Includes RTSP credentials for the settings editor. Restrict this app to trusted networks.
    async with config_lock:
        return config_store.config.model_dump()


@router.get("/api/streams")
async def get_streams(request: Request):
    require_login(request)
    return manager.statuses()


@router.post("/api/preview/{camera_id}")
async def upload_preview(camera_id: int, request: Request):
    require_same_origin(request)
    require_login(request)
    if camera_id < 0 or camera_id >= len(config_store.config.cameras):
        raise HTTPException(status_code=404, detail="Camera not found")
    camera = config_store.config.cameras[camera_id]
    stream = manager.streams.get(camera_id)
    if not camera.enabled or stream is None:
        raise HTTPException(status_code=404, detail="Camera is disabled")
    content_length = request.headers.get("content-length")
    if content_length and (not content_length.isdigit() or int(content_length) > 512 * 1024):
        raise HTTPException(status_code=413, detail="Preview image too large")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "image/jpeg":
        raise HTTPException(status_code=415, detail="Expected image/jpeg")
    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > 512 * 1024:
            raise HTTPException(status_code=413, detail="Preview image too large")
        chunks.append(chunk)
    image = b"".join(chunks)
    if len(image) < 4 or not image.startswith(bytes((255, 216))) or not image.endswith(bytes((255, 217))):
        raise HTTPException(status_code=400, detail="Invalid JPEG preview")
    stream.preview = image
    return {"ok": True, "bytes": len(image)}


@router.get("/api/preview/{camera_id}")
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


@router.patch("/api/cameras/{camera_id}/favorite")
async def set_favorite(camera_id: int, payload: FavoritePayload, request: Request):
    require_same_origin(request)
    require_login(request)
    async with config_lock:
        if camera_id < 0 or camera_id >= len(config_store.config.cameras):
            raise HTTPException(status_code=404, detail="Camera not found")
        config_store.config.cameras[camera_id].favorite = payload.favorite
        save_config(config_store.config)
    return {"ok": True, "favorite": payload.favorite}


@router.put("/api/config")
async def put_config(payload: dict[str, Any], request: Request):
    require_same_origin(request)
    require_login(request)
    try:
        candidate = ConfigModel.model_validate(payload)
        for index, camera in enumerate(candidate.cameras, 1):
            validate_camera_source(camera, index)
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    async with config_lock:
        previous = config_store.config
        save_config(candidate)
        config_store.config = candidate
        await manager.apply_config(previous, candidate)
    return {"ok": True, "cameras": len(config_store.config.cameras)}


@router.get("/hls/{camera_id}/{filename}")
async def get_hls_file(camera_id: int, filename: str, request: Request):
    require_login(request)
    if filename != "playlist.m3u8" and not re.fullmatch(r"init_\d{8}T\d{6}_\d{9}\.mp4|segment_\d{8}T\d{6}_\d{9}_\d{9}\.m4s", filename):
        raise HTTPException(status_code=404, detail="HLS resource not found")
    if camera_id < 0 or camera_id >= len(config_store.config.cameras) or not config_store.config.cameras[camera_id].enabled:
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
