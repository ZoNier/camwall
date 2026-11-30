import asyncio
from types import SimpleNamespace

import app.api.routes as routes
import app.core.config as config_store
from app.core.config import Camera, ConfigModel
from app.api.routes import FavoritePayload


def test_set_favorite_persists_shared_config(monkeypatch):
    original = config_store.config
    config_store.config = ConfigModel(cameras=[
        Camera(name="Test camera", url="rtsp://127.0.0.1/live")
    ])
    saved = []
    monkeypatch.setattr(routes, "require_same_origin", lambda request: None)
    monkeypatch.setattr(routes, "require_login", lambda request: "admin")
    monkeypatch.setattr(routes, "save_config", lambda value: saved.append(value))

    try:
        result = asyncio.run(routes.set_favorite(
            0, FavoritePayload(favorite=True), SimpleNamespace()
        ))
        assert result == {"ok": True, "favorite": True}
        assert config_store.config.cameras[0].favorite is True
        assert saved == [config_store.config]
    finally:
        config_store.config = original
