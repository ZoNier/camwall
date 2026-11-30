"""Authentication and request-origin validation."""
from __future__ import annotations
import json, logging, time
from fastapi import HTTPException, Request
from pwdlib import PasswordHash
from app.core.config import AUTH_PATH, log
PASSWORD_HASHER=PasswordHash.recommended()
LOGIN_ATTEMPTS: dict[str, tuple[int,float]]={}
def auth_record() -> dict[str, str]:
    try:
        data = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
        if not isinstance(data.get("username"), str) or not isinstance(data.get("password_hash"), str):
            raise ValueError("invalid auth file")
        return data
    except Exception as exc:
        log.exception("Cannot read auth configuration")
        raise HTTPException(status_code=503, detail="Authentication is not configured") from exc


def require_same_origin(request: Request) -> None:
    from urllib.parse import urlsplit
    origin = request.headers.get("origin", "")
    parsed = urlsplit(origin)
    host = request.headers.get("host", "")
    if not origin or parsed.netloc != host or parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=403, detail="Invalid request origin")


def require_login(request: Request) -> str:
    username = request.session.get("username")
    issued_at = request.session.get("issued_at")
    remember = bool(request.session.get("remember", False))
    max_age = 30 * 24 * 60 * 60 if remember else 12 * 60 * 60
    if not username or not isinstance(issued_at, (int, float)) or time.time() - issued_at > max_age:
        request.session.clear()
        raise HTTPException(status_code=401, detail="Authentication required")
    return str(username)
