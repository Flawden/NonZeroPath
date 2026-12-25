from __future__ import annotations

import hmac
import secrets
import re
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

CSRF_COOKIE = "nzp_csrf"
CSRF_FORM = "csrf_token"
CSRF_HEADER = "X-NZP-CSRF"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def ensure_csrf_token(request: Request) -> str:
    pending = getattr(request.state, "new_csrf_token", None)
    if pending:
        return pending
    token = request.cookies.get(CSRF_COOKIE)
    if token and re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return token
    token = secrets.token_urlsafe(32)
    # store on request state so middleware can set cookie on response
    request.state.new_csrf_token = token
    return token


def _allowed_hosts(request: Request) -> set[str]:
    settings = request.app.state.settings
    port = settings.port
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}", "127.0.0.1", "localhost", "::1", "[::1]"}
    # FastAPI/Starlette TestClient default host.
    if request.scope.get("server", (None,))[0] == "testserver":
        hosts.update({"testserver", f"testserver:{port}"})
    if settings.host in {"127.0.0.1", "localhost", "::1"}:
        hosts.add(f"{settings.host}:{port}")
        hosts.add(settings.host)
    # Server-mode (behind NGINX): explicit allowlist only.
    for raw in (getattr(settings, "trusted_hosts", "") or "").split(","):
        h = raw.strip().lower()
        if h:
            hosts.add(h)
    return hosts


def _host_ok(host_header: str, allowed: set[str]) -> bool:
    host = (host_header or "").strip().lower()
    if not host:
        return False
    if host in allowed:
        return True
    # normalize bracketed ipv6
    if host.startswith("[::1]"):
        return host in allowed
    hostname = host.split(":", 1)[0]
    return hostname in {"127.0.0.1", "localhost", "::1"} and host in allowed


def validate_request_security(request: Request) -> None:
    allowed = _allowed_hosts(request)
    host = request.headers.get("host", "")
    if not _host_ok(host, allowed):
        raise HTTPException(status_code=400, detail="Недопустимый Host")

    if request.method.upper() in SAFE_METHODS:
        return

    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    # Some browsers (Firefox with no-referrer policy / privacy extensions) send
    # "Origin: null" on same-origin form POSTs. Fall back to a validated Referer
    # in that case; CSRF token is still enforced separately.
    explicit_origin = origin and origin.lower() != "null"
    source = origin if explicit_origin else referer
    if not source:
        raise HTTPException(status_code=403, detail="Отсутствует Origin/Referer")
    try:
        parts = urlsplit(source)
    except ValueError:
        raise HTTPException(status_code=403, detail="Недопустимый Origin/Referer")
    settings = request.app.state.settings
    # Behind a TLS-terminating NGINX with --no-proxy-headers, the ASGI scheme is http
    # while the browser Origin is https. Trust only the explicitly configured scheme.
    expected_scheme = settings.public_scheme or ("https" if settings.cookie_secure else request.url.scheme)

    def _norm_netloc(value: str, scheme: str) -> str:
        v = (value or "").strip().lower()
        if not v:
            return v
        # normalize bracketed IPv6
        if v.startswith('['):
            # [::1]:8000 or [::1]
            if v.endswith(']'):
                return v
            return v
        host_part, sep, port = v.rpartition(':')
        if sep and host_part and port.isdigit():
            default = '443' if scheme == 'https' else '80'
            if port == default:
                return host_part
        return v

    source_netloc = _norm_netloc(parts.netloc, parts.scheme or expected_scheme)
    host_netloc = _norm_netloc(host, expected_scheme)
    if (parts.scheme != expected_scheme or source_netloc != host_netloc
        or parts.username is not None or parts.password is not None
        or (explicit_origin and (parts.path or parts.query or parts.fragment))):
        raise HTTPException(status_code=403, detail="Недопустимый Origin/Referer")

    cookie = request.cookies.get(CSRF_COOKIE, "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie):
        raise HTTPException(status_code=403, detail="Отсутствует CSRF cookie")
    header_token = request.headers.get(CSRF_HEADER, "")
    if header_token and (not header_token.isascii() or not hmac.compare_digest(header_token, cookie)):
        raise HTTPException(status_code=403, detail="Неверный CSRF token")


async def require_csrf(request: Request) -> None:
    """Dependency for state-changing routes: validates Origin/Host and CSRF token."""
    validate_request_security(request)
    if request.method.upper() in SAFE_METHODS:
        return
    cookie = request.cookies.get(CSRF_COOKIE, "")
    token = request.headers.get(CSRF_HEADER, "")
    if not token:
        # read from form body (cached by Starlette)
        try:
            form = await request.form()
            token = str(form.get(CSRF_FORM, ""))
        except Exception:
            token = ""
    if not token or not token.isascii() or not cookie or not hmac.compare_digest(token, cookie):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")


async def require_storage_lock(request: Request):
    """Serialize state-changing requests across processes for one data dir."""
    if request.method.upper() in SAFE_METHODS:
        yield
        return
    from app.storage.locks import storage_lock
    settings = request.app.state.settings
    cm = storage_lock(settings.data_dir, timeout_seconds=30.0)
    cm.__enter__()
    try:
        yield
    finally:
        cm.__exit__(None, None, None)
