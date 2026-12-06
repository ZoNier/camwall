from types import SimpleNamespace

import asyncio
import pytest

import app.api.routes as routes
import app.core.config as config_store
from app.core.config import Camera, ConfigModel

class FakeRequest:
    headers = {"content-type": "image/jpeg", "content-length": "4"}

    def __init__(self, data):
        self.data = data

    async def stream(self):
        yield self.data


def test_preview_upload_stores_authenticated_jpeg(monkeypatch):
    original = config_store.config
    original_streams = routes.manager.streams.copy()
    config_store.config = ConfigModel(cameras=[Camera(name="Cam", url="rtsp://127.0.0.1/live")])
    cached = SimpleNamespace(preview=None)
    routes.manager.streams[0] = cached
    monkeypatch.setattr(routes, "require_same_origin", lambda request: None)
    monkeypatch.setattr(routes, "require_login", lambda request: "admin")
    try:
        image = bytes((255, 216, 255, 217))
        result = asyncio.run(routes.upload_preview(0, FakeRequest(image)))
        assert result == {"ok": True, "bytes": 4}
        assert cached.preview == image
    finally:
        config_store.config = original
        routes.manager.streams.clear()
        routes.manager.streams.update(original_streams)


def test_preview_upload_rejects_non_jpeg(monkeypatch):
    original = config_store.config
    original_streams = routes.manager.streams.copy()
    config_store.config = ConfigModel(cameras=[Camera(name="Cam", url="rtsp://127.0.0.1/live")])
    routes.manager.streams[0] = SimpleNamespace(preview=None)
    monkeypatch.setattr(routes, "require_same_origin", lambda request: None)
    monkeypatch.setattr(routes, "require_login", lambda request: "admin")
    try:
        with pytest.raises(routes.HTTPException) as exc:
            asyncio.run(routes.upload_preview(0, FakeRequest(b"nope")))
        assert exc.value.status_code == 400
    finally:
        config_store.config = original
        routes.manager.streams.clear()
        routes.manager.streams.update(original_streams)
