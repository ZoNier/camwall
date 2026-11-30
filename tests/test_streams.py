import asyncio

import app.services.streams as streams


class FakeProbeProcess:
    returncode = 0

    async def communicate(self):
        return (
            b'{"streams":[{"codec_name":"h264","width":1920,"height":1080}]}',
            b"",
        )


def test_probe_parses_video_stream_metadata(monkeypatch):
    async def fake_create_subprocess_exec(*args, **kwargs):
        assert args[0] == streams.FFPROBE
        return FakeProbeProcess()

    monkeypatch.setattr(
        streams.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )

    camera = streams.CameraStream(camera_id=0)
    asyncio.run(camera.probe("rtsp://127.0.0.1/live"))

    assert camera.codec == "h264"
    assert camera.width == 1920
    assert camera.height == 1080
    assert camera.last_error is None
