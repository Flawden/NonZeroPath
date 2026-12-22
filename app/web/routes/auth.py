from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pathlib import Path

from app.services.auth_service import (
    AuthError,
    authenticate_user,
    count_users,
    create_session,
    create_user,
    get_setting,
    registration_enabled,
    revoke_session,
    set_registration_enabled,
)
from app.storage.db import db_session
from app.web.auth import SESSION_COOKIE, get_current_user, require_owner
from app.web.security import ensure_csrf_token, require_csrf

router = APIRouter()

# Minimal in-process brute-force guard (single-process deployment assumption).
_LOGIN_FAILS: dict[str, list[float]] = {}
_LOGIN_WINDOW_SEC = 300
_LOGIN_MAX_FAILS = 10


def _login_key(request: Request, email: str) -> str:
    ip = (request.client.host if request.client else "") or "unknown"
    return f"{ip}|{(email or '').strip().lower()}"


def _is_rate_limited(key: str, now: float) -> bool:
    items = [t for t in _LOGIN_FAILS.get(key, []) if now - t <= _LOGIN_WINDOW_SEC]
    _LOGIN_FAILS[key] = items
    return len(items) >= _LOGIN_MAX_FAILS


def _record_login_fail(key: str, now: float) -> None:
    items = [t for t in _LOGIN_FAILS.get(key, []) if now - t <= _LOGIN_WINDOW_SEC]
    items.append(now)
    _LOGIN_FAILS[key] = items


def _clear_login_fails(key: str) -> None:
    _LOGIN_FAILS.pop(key, None)
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates"))


def _ctx(request: Request, **extra):
    settings = request.app.state.settings
    base = {
        "request": request,
        "app_name": settings.app_name,
        "page_title": extra.pop("page_title", "Вход"),
        "csrf_token": ensure_csrf_token(request),
        "current_user": getattr(request.state, "current_user", None),
    }
    base.update(extra)
    return base


def _safe_next(next_url: str | None) -> str:
    raw = (next_url or "/").strip()
    if not raw.startswith("/") or raw.startswith("//"):
        return "/"
    return raw


@router.get("/auth/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    user = get_current_user(request)
    if user is not None:
        return RedirectResponse(url=_safe_next(next), status_code=303)
    settings = request.app.state.settings
    with db_session(settings.db_path) as conn:
        users_exist = count_users(conn) > 0
        reg_enabled = registration_enabled(conn)
    return templates.TemplateResponse(request, "login.html", _ctx(
        request,
        page_title="Вход",
        next_url=_safe_next(next),
        users_exist=users_exist,
        registration_enabled=reg_enabled,
        error="",
    ))


@router.post("/auth/login", dependencies=[Depends(require_csrf)])
def login_post(request: Request, email: str = Form(""), password: str = Form(""), next: str = Form("/")):
    import time
    settings = request.app.state.settings
    next_url = _safe_next(next)
    key = _login_key(request, email)
    now = time.time()
    if _is_rate_limited(key, now):
        with db_session(settings.db_path) as conn:
            users_exist = count_users(conn) > 0
            reg_enabled = registration_enabled(conn)
        return templates.TemplateResponse(request, "login.html", _ctx(
            request,
            page_title="Вход",
            next_url=next_url,
            users_exist=users_exist,
            registration_enabled=reg_enabled,
            error="Слишком много попыток входа. Подождите несколько минут и попробуйте снова.",
            email=email,
        ), status_code=429)
    with db_session(settings.db_path, immediate=True) as conn:
        users_exist = count_users(conn) > 0
        reg_enabled = registration_enabled(conn)
        try:
            user = authenticate_user(conn, email=email, password=password)
            token = create_session(conn, user_id=user.id, user_agent=request.headers.get("user-agent"))
        except AuthError as e:
            _record_login_fail(key, now)
            return templates.TemplateResponse(request, "login.html", _ctx(
                request,
                page_title="Вход",
                next_url=next_url,
                users_exist=users_exist,
                registration_enabled=reg_enabled,
                error=str(e),
                email=email,
            ), status_code=400)
    _clear_login_fails(key)
    resp = RedirectResponse(url=next_url, status_code=303)
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=bool(settings.cookie_secure),
        path="/",
        max_age=60 * 60 * 24 * 30,
    )
    return resp


@router.get("/auth/register", response_class=HTMLResponse)
def register_page(request: Request):
    settings = request.app.state.settings
    with db_session(settings.db_path) as conn:
        users_exist = count_users(conn) > 0
        reg_enabled = registration_enabled(conn)
        isolation_ready = (get_setting(conn, "multiuser_data_isolation_ready", "0") or "0") == "1"
    if not users_exist:
        return templates.TemplateResponse(request, "register.html", _ctx(
            request, page_title="Регистрация", registration_enabled=False, users_exist=False,
            isolation_ready=isolation_ready,
            error="Первый владелец создаётся только через операторскую CLI-команду (bootstrap-owner). Веб-регистрация отключена до bootstrap.",
            show_form=False,
        ), status_code=403)
    if not reg_enabled:
        return templates.TemplateResponse(request, "register.html", _ctx(
            request, page_title="Регистрация", registration_enabled=False, users_exist=users_exist,
            isolation_ready=isolation_ready, error="Регистрация выключена владельцем.", show_form=False,
        ), status_code=403)
    if not isolation_ready:
        return templates.TemplateResponse(request, "register.html", _ctx(
            request, page_title="Регистрация", registration_enabled=reg_enabled, users_exist=users_exist,
            isolation_ready=isolation_ready,
            error="Многопользовательская изоляция данных ещё не завершена. Новый пользователь не может быть создан до завершения изоляции.",
            show_form=False,
        ), status_code=403)
    return templates.TemplateResponse(request, "register.html", _ctx(
        request, page_title="Регистрация", registration_enabled=reg_enabled, users_exist=users_exist,
        isolation_ready=isolation_ready, error="", show_form=True,
    ))


@router.post("/auth/register", dependencies=[Depends(require_csrf)])
def register_post(
    request: Request,
    email: str = Form(""),
    display_name: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
):
    settings = request.app.state.settings
    with db_session(settings.db_path, immediate=True) as conn:
        users_exist = count_users(conn) > 0
        reg_enabled = registration_enabled(conn)
        isolation_ready = (get_setting(conn, "multiuser_data_isolation_ready", "0") or "0") == "1"
        if not users_exist:
            return templates.TemplateResponse(request, "register.html", _ctx(
                request, page_title="Регистрация", registration_enabled=False, users_exist=False,
                isolation_ready=isolation_ready,
                error="Первый владелец создаётся только через операторскую CLI-команду (bootstrap-owner).", show_form=False,
            ), status_code=403)
        if not reg_enabled:
            return templates.TemplateResponse(request, "register.html", _ctx(
                request, page_title="Регистрация", registration_enabled=False, users_exist=users_exist,
                isolation_ready=isolation_ready, error="Регистрация выключена владельцем.", show_form=False,
            ), status_code=403)
        if not isolation_ready:
            return templates.TemplateResponse(request, "register.html", _ctx(
                request, page_title="Регистрация", registration_enabled=reg_enabled, users_exist=users_exist,
                isolation_ready=isolation_ready,
                error="Многопользовательская изоляция данных ещё не завершена. Новый пользователь не может быть создан до завершения изоляции.",
                show_form=False,
            ), status_code=403)
        if password != password2:
            return templates.TemplateResponse(request, "register.html", _ctx(
                request, page_title="Регистрация", registration_enabled=reg_enabled, users_exist=users_exist,
                isolation_ready=isolation_ready, error="Пароли не совпадают.", show_form=True,
                email=email, display_name=display_name,
            ), status_code=400)
        try:
            user_id = create_user(conn, email=email, password=password, display_name=display_name or email, role="user", is_active=True)
            token = create_session(conn, user_id=user_id, user_agent=request.headers.get("user-agent"))
        except AuthError as e:
            return templates.TemplateResponse(request, "register.html", _ctx(
                request, page_title="Регистрация", registration_enabled=reg_enabled, users_exist=users_exist,
                isolation_ready=isolation_ready, error=str(e), show_form=True,
                email=email, display_name=display_name,
            ), status_code=400)
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie(
        SESSION_COOKIE, token, httponly=True, samesite="lax", secure=bool(settings.cookie_secure),
        path="/", max_age=60 * 60 * 24 * 30,
    )
    return resp


@router.post("/auth/logout", dependencies=[Depends(require_csrf)])
def logout_post(request: Request):
    settings = request.app.state.settings
    token = request.cookies.get(SESSION_COOKIE, "")
    if token:
        with db_session(settings.db_path, immediate=True) as conn:
            revoke_session(conn, token)
    resp = RedirectResponse(url="/auth/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@router.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    user = require_owner(request)
    settings = request.app.state.settings
    with db_session(settings.db_path) as conn:
        reg_enabled = registration_enabled(conn)
        isolation_ready = (get_setting(conn, "multiuser_data_isolation_ready", "0") or "0") == "1"
        users_count = count_users(conn)
    return templates.TemplateResponse(request, "admin.html", _ctx(
        request,
        page_title="Админ-панель",
        registration_enabled=reg_enabled,
        isolation_ready=isolation_ready,
        users_count=users_count,
        is_owner=user.role in {"owner", "local"},
    ))


@router.post("/admin/registration", dependencies=[Depends(require_csrf)])
def admin_registration(request: Request, enabled: str = Form("0")):
    require_owner(request)
    settings = request.app.state.settings
    with db_session(settings.db_path, immediate=True) as conn:
        set_registration_enabled(conn, enabled == "1")
    return RedirectResponse(url="/admin?saved=1", status_code=303)
