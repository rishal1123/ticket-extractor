"""
Server-side record of admin sign-ins.

The admin panel's own "signed in" state is a sessionStorage flag, which a page
opened in a new tab with rel="noopener" (the formatted-ticket page) never sees.
So a successful /api/admin/login also sets an HttpOnly cookie holding a random
token, and server-side checks (Create in Znuny) accept that cookie instead of
asking for the password again.

Tokens are kept in app_settings (as SHA-256 hashes, so the DB never holds a
usable token), so a restart or redeploy doesn't sign anyone out. The admin
pages check /api/admin/session on load and send a tab whose flag outlived its
cookie back to the login page, keeping the two in step.
"""

import hashlib
import json
import secrets
import threading
import time
from typing import Optional

COOKIE_NAME = "admin_session"
TTL_SECONDS = 12 * 60 * 60
SETTING_KEY = "admin_session_tokens"

_lock = threading.Lock()


def _db():
    from database import Database
    return Database()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _load(db) -> dict:
    try:
        data = json.loads(db.get_setting(SETTING_KEY, "{}") or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _save(db, tokens: dict) -> None:
    db.set_setting(SETTING_KEY, json.dumps(tokens), "Admin sign-in sessions (hashed tokens)")


def issue() -> str:
    token = secrets.token_urlsafe(32)
    with _lock:
        db = _db()
        now = time.time()
        tokens = {h: exp for h, exp in _load(db).items() if exp > now}
        tokens[_hash(token)] = now + TTL_SECONDS
        _save(db, tokens)
    return token


def is_valid(token: Optional[str]) -> bool:
    if not token:
        return False
    exp = _load(_db()).get(_hash(token))
    return exp is not None and exp > time.time()


def revoke(token: Optional[str]) -> None:
    if not token:
        return
    with _lock:
        db = _db()
        tokens = _load(db)
        if tokens.pop(_hash(token), None) is not None:
            _save(db, tokens)


def revoke_all() -> None:
    with _lock:
        _save(_db(), {})


def set_cookie(response, token: str) -> None:
    # Session cookie (no max-age): gone when the browser closes, and the
    # server-side expiry caps it at TTL_SECONDS anyway. SameSite=Strict keeps
    # another site from riding it into a POST.
    response.set_cookie(COOKIE_NAME, token, httponly=True, samesite="strict", path="/")


def clear_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")
