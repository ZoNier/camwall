"""CamWall FastAPI application."""
from __future__ import annotations
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from starlette.middleware.sessions import SessionMiddleware
from fastapi.staticfiles import StaticFiles
import app.core.config as config_store
from app import __version__
from app.api.routes import router
from app.core.config import SESSION_SECRET, WEB_DIR, load_config
from app.services.streams import manager
@asynccontextmanager
async def lifespan(app: FastAPI):
    config_store.config=load_config()
    await manager.start()
    yield
    await manager.stop()
app=FastAPI(title="CamWall",version=__version__,lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
if not SESSION_SECRET:
    raise RuntimeError("CAMWALL_SESSION_SECRET is not configured")
app.add_middleware(SessionMiddleware,secret_key=SESSION_SECRET,session_cookie="camwall_session",
    max_age=30*24*60*60,same_site="strict",https_only=os.getenv("CAMWALL_COOKIE_SECURE","0")=="1")
app.mount("/static",StaticFiles(directory=WEB_DIR),name="static")
@app.middleware("http")
async def response_cache_policy(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/api/preview/") and response.status_code >= 400:
        response.headers["Cache-Control"] = "no-store"
    elif (path.startswith("/api/") and not path.startswith("/api/preview/")) or path == "/health" or path == "/":
        response.headers["Cache-Control"] = "no-store"
    elif path.startswith("/static/vendor/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=3600, must-revalidate"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response
app.include_router(router)
