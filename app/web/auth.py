from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

from app.services.auth_service import User, get_session_user
from app.storage.db import db_session

SESSION_COOKIE = "nzp_session"


def get_current_user(request: Request) -> User | None:
    cached = getattr(request.state, "current_user", None)
    if cached is not None or getattr(request.state, "_current_user_loaded", False):
        return cached
    token = request.cookies.get(SESSION_COOKIE, "")
    user = None
    if token:
        settings = request.app.state.settings
        with db_session(settings.db_path) as conn:
            user = get_session_user(conn, token)
    request.state.current_user = user
    request.state._current_user_loaded = True
    return user


def require_user(request: Request) -> User:
    settings = request.app.state.settings
    user = get_current_user(request)
    if user is not None:
        request.state.current_user = user
        return user
    from app.services.auth_service import count_users
    with db_session(settings.db_path) as conn:
        users_exist = count_users(conn) > 0
    if not users_exist and not settings.require_auth:
        # local anonymous mode (pre-auth single-user compatibility)
        local = User(id=0, email="", display_name="Локальный профиль", role="local", is_active=True)
        request.state.current_user = local
        return local
    next_url = request.url.path
    if request.url.query:
        next_url += "?" + request.url.query
    raise _LoginRedirect(next_url)


def current_user_id(request: Request) -> int | None:
    """Return DB user id for authenticated owner/user. None in local anonymous mode."""
    user = getattr(request.state, "current_user", None)
    if user is None:
        user = require_user(request)
    if getattr(user, "role", None) == "local" or not getattr(user, "id", 0):
        return None
    return int(user.id)


class _LoginRedirect(Exception):
    def __init__(self, next_url: str):
        self.next_url = next_url


def require_owner(request: Request) -> User:
    user = require_user(request)
    if user.role not in {"owner", "local"}:
        raise HTTPException(status_code=403, detail="Требуются права владельца")
    return user
