def test_asgi_application_imports():
    from app import app as legacy_app
    from app.main import app
    assert app.title == "CamWall"
    assert app.version == "2.4.0"
    assert legacy_app is app
