import time

from app.services.streams import StreamManager


def test_preview_viewer_lease_expires():
    manager = StreamManager()
    manager.set_viewer("viewer-token-123456789", True)
    assert manager.has_active_viewers()

    manager.viewers["viewer-token-123456789"] = time.monotonic() - manager.VIEWER_TTL_SECONDS - 1
    assert not manager.has_active_viewers()
    assert manager.viewers == {}


def test_preview_viewer_can_be_removed():
    manager = StreamManager()
    manager.set_viewer("viewer-token-123456789", True)
    manager.set_viewer("viewer-token-123456789", False)
    assert not manager.has_active_viewers()
