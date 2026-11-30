import pytest
from app.core.config import Camera, ConfigModel, Settings, validate_camera_source, validate_config_data

def make_camera(url="rtsp://user:pass@127.0.0.1/stream", **kwargs):
    data={"name":"Camera 1","url":url}
    data.update(kwargs)
    return Camera.model_validate(data)

def test_camera_defaults():
    camera=make_camera()
    assert camera.source_type=="auto" and camera.video_mode=="copy"
    assert camera.audio is False and camera.enabled is True

@pytest.mark.parametrize(("url","source"),[
    ("rtsp://127.0.0.1/live","auto"),("rtsps://127.0.0.1/live","rtsp"),
    ("http://127.0.0.1/live","hls"),("https://127.0.0.1/live","http"),
    ("udp://239.1.1.1:1234","udp"),("srt://127.0.0.1:9000","srt"),
])
def test_supported_sources(url,source):
    validate_camera_source(make_camera(url,source_type=source))

def test_rejects_unsupported_protocol():
    with pytest.raises(ValueError,match="unsupported input protocol"):
        validate_camera_source(make_camera("ftp://127.0.0.1/file"))

def test_rejects_source_protocol_mismatch():
    with pytest.raises(ValueError,match="does not match"):
        validate_camera_source(make_camera(source_type="udp"))

def test_legacy_settings_are_migrated():
    result=validate_config_data([{"name":"Old","url":"rtsp://127.0.0.1/live"}],
        {"autoplay":True,"stream_audio":True,"grid_columns":3})
    assert result.cameras[0].autoplay is True and result.cameras[0].audio is True
    assert result.settings.grid_columns==3

def test_config_defaults():
    result=ConfigModel()
    assert result.settings==Settings() and result.cameras==[]
