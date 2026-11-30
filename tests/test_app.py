def test_asgi_application_imports():
    from app.main import app
    assert app.title == "CamWall"
    assert app.version == "2.4.0"
