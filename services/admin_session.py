"""
Server-side record of admin sign-ins.

The admin panel's own "signed in" state is a sessionStorage flag, which a page
opened in a new tab with rel="noopener" (the formatted-ticket page) never sees.
So a successful /api/admin/login also sets an HttpOnly cookie holding a random
token, and server-side checks (Create in Znuny) accept that cookie instead of
asking for the password again.

Tokens live in memory only: a restart signs everyone out of this shortcut, and
the password prompt is the fallback.
"""

import secrets
import threading
import time
from typing import Optional

COOKIE_NAME = "admin_session"
TTL_SECONDS = 12 * 60 * 60

_tokens: dict = {}  # token -> expiry (epoch seconds)
_lock = threading.Lock()


def issue() -> str:
    token = secrets.token_urlsafe(32)
    with _lock:
        now = time.time()
        for t in [t for t, exp in _tokens.items() if exp <= now]:
            del _tokens[t]
        _tokens[token] = now + TTL_SECONDS
    return token


def is_valid(token: Optional[str]) -> bool:
    if not token:
        return False
    with _lock:
        exp = _tokens.get(token)
        if exp is None:
            return False
        if exp <= time.time():
            del _tokens[token]
            return False
        return True


def revoke(token: Optional[str]) -> None:
    if token:
        with _lock:
            _tokens.pop(token, None)


def revoke_all() -> None:
    with _lock:
        _tokens.clear()


def set_cookie(response, token: str) -> None:
    # Session cookie (no max-age): gone when the browser closes, and the
    # server-side expiry caps it at TTL_SECONDS anyway. SameSite=Strict keeps
    # another site from riding it into a POST.
    response.set_cookie(COOKIE_NAME, token, httponly=True, samesite="strict", path="/")


def clear_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")
