"""CamWall application package."""
__version__ = "2.4.0"


def __getattr__(name: str):
    """Keep the historical uvicorn app:app entry point working."""
    if name == "app":
        from .main import app
        return app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
