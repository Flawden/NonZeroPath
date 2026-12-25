from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient


def make_client(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("NZP_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NZP_HOST", "127.0.0.1")
    monkeypatch.setenv("NZP_PORT", "8000")
    monkeypatch.setenv("NZP_LOG_LEVEL", "WARNING")
    from app.config import get_settings
    get_settings.cache_clear()
    from app.main import create_app
    app = create_app()
    return app, get_settings


def csrf(c: TestClient) -> dict[str, str]:
    return {"X-NZP-CSRF": c.cookies.get("nzp_csrf", ""), "Origin": "http://testserver"}


def test_local_mode_without_users_still_works(tmp_path: Path, monkeypatch):
    app, _s = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        r = c.get("/")
        assert r.status_code == 200
        assert "Локальный режим" in r.text


def test_login_required_after_owner_bootstrap(tmp_path: Path, monkeypatch):
    app, settings = make_client(tmp_path, monkeypatch)
    with TestClient(app):
        pass
    # bootstrap owner via service (CLI uses same service)
    from app.storage.db import db_session
    from app.services.auth_service import bootstrap_owner
    with db_session(settings().db_path, immediate=True) as conn:
        bootstrap_owner(conn, email="owner@example.com", password="owner-password-123", display_name="Owner")

    with TestClient(app) as c:
        r = c.get("/", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"].startswith("/auth/login")

        login_page = c.get("/auth/login")
        assert login_page.status_code == 200

        bad = c.post("/auth/login", data={"email": "owner@example.com", "password": "wrong", "next": "/"}, headers=csrf(c))
        assert bad.status_code == 400

        ok = c.post("/auth/login", data={"email": "owner@example.com", "password": "owner-password-123", "next": "/"}, headers=csrf(c), follow_redirects=False)
        assert ok.status_code == 303
        assert ok.headers["location"] == "/"
        assert c.cookies.get("nzp_session")

        home = c.get("/")
        assert home.status_code == 200
        assert "Выйти" in home.text

        admin = c.get("/admin")
        assert admin.status_code == 200
        assert "Админ-панель" in admin.text


def test_registration_blocked_until_isolation_ready(tmp_path: Path, monkeypatch):
    app, settings = make_client(tmp_path, monkeypatch)
    with TestClient(app):
        pass
    from app.storage.db import db_session
    from app.services.auth_service import bootstrap_owner, set_registration_enabled
    with db_session(settings().db_path, immediate=True) as conn:
        bootstrap_owner(conn, email="owner@example.com", password="owner-password-123", display_name="Owner")
        set_registration_enabled(conn, True)

    with TestClient(app) as c:
        r = c.get("/auth/register")
        assert r.status_code == 403
        assert "изоляция" in r.text.lower()

        r2 = c.post("/auth/register", data={"email": "u@example.com", "display_name": "U", "password": "password-12345", "password2": "password-12345"}, headers=csrf(c))
        assert r2.status_code == 403


def test_admin_toggle_registration_and_logout(tmp_path: Path, monkeypatch):
    app, settings = make_client(tmp_path, monkeypatch)
    with TestClient(app):
        pass
    from app.storage.db import db_session
    from app.services.auth_service import bootstrap_owner, get_setting
    with db_session(settings().db_path, immediate=True) as conn:
        bootstrap_owner(conn, email="owner@example.com", password="owner-password-123", display_name="Owner")

    with TestClient(app) as c:
        c.get("/auth/login")  # sets CSRF cookie
        c.post("/auth/login", data={"email": "owner@example.com", "password": "owner-password-123", "next": "/admin"}, headers=csrf(c), follow_redirects=False)
        r = c.post("/admin/registration", data={"enabled": "1"}, headers=csrf(c), follow_redirects=False)
        assert r.status_code == 303
        with db_session(settings().db_path) as conn:
            assert get_setting(conn, "registration_enabled", "0") == "1"

        out = c.post("/auth/logout", headers=csrf(c), follow_redirects=False)
        assert out.status_code == 303
        assert out.headers["location"] == "/auth/login"
        # session cookie cleared / invalid; protected page redirects
        r2 = c.get("/admin", follow_redirects=False)
        assert r2.status_code == 303
        assert r2.headers["location"].startswith("/auth/login")


def test_tls_proxy_origin_and_secure_cookie(tmp_path: Path, monkeypatch):
    # Behind NGINX with TLS termination and uvicorn --no-proxy-headers:
    # ASGI sees http, browser Origin is https, cookie must be Secure.
    monkeypatch.setenv("NZP_COOKIE_SECURE", "1")
    monkeypatch.setenv("NZP_TRUSTED_HOSTS", "nzp.example.com,nzp.example.com:443")
    monkeypatch.setenv("NZP_REQUIRE_AUTH", "1")
    app, _s = make_client(tmp_path, monkeypatch)
    with TestClient(app):
        pass  # lifespan runs migrations
    from app.storage.db import db_session
    from app.services.auth_service import bootstrap_owner
    with db_session(_s().db_path, immediate=True) as conn:
        bootstrap_owner(conn, email="owner@example.com", password="owner-password-123")
    with TestClient(app, base_url="https://nzp.example.com") as c:
        page = c.get("/auth/login")
        assert page.status_code == 200
        token = c.cookies.get("nzp_csrf", "")
        assert token
        h = {"X-NZP-CSRF": token, "Origin": "https://nzp.example.com"}
        # Wrong password -> 400 auth error (not 403 origin/CSRF rejection).
        bad = c.post("/auth/login", data={"email": "a@example.com", "password": "wrong"}, headers=h)
        assert bad.status_code == 400
        # Forged Origin is still rejected.
        forged = c.post(
            "/auth/login",
            data={"email": "a@example.com", "password": "wrong"},
            headers={"X-NZP-CSRF": token, "Origin": "https://evil.example"},
        )
        assert forged.status_code == 403
        ok = c.post(
            "/auth/login",
            data={"email": "owner@example.com", "password": "owner-password-123", "next": "/"},
            headers=h,
            follow_redirects=False,
        )
        assert ok.status_code == 303
        assert "Secure" in ok.headers.get("set-cookie", "")
        assert c.get("/").status_code == 200
        assert page.headers.get("referrer-policy") == "same-origin"

    # Firefox with no-referrer policy / privacy extensions may send Origin: null
    # on same-origin form POSTs; accept only with a matching Referer + CSRF token.
    with TestClient(app, base_url="https://nzp.example.com") as c3:
        token = c3.cookies.get("nzp_csrf", "") or c3.get("/auth/login").cookies.get("nzp_csrf", "")
        c3.cookies.set("nzp_csrf", token)
        null_ok = c3.post(
            "/auth/login",
            data={"email": "owner@example.com", "password": "wrong"},
            headers={
                "X-NZP-CSRF": token,
                "Origin": "null",
                "Referer": "https://nzp.example.com/auth/login",
            },
        )
        assert null_ok.status_code == 400
        null_no_referer = c3.post(
            "/auth/login",
            data={"email": "owner@example.com", "password": "wrong"},
            headers={"X-NZP-CSRF": token, "Origin": "null"},
        )
        assert null_no_referer.status_code == 403
        null_forged_referer = c3.post(
            "/auth/login",
            data={"email": "owner@example.com", "password": "wrong"},
            headers={
                "X-NZP-CSRF": token,
                "Origin": "null",
                "Referer": "https://evil.example/auth/login",
            },
        )
        assert null_forged_referer.status_code == 403

    # Default-port normalization: browser may omit :443 in Origin/Host.
    with TestClient(app, base_url="https://nzp.example.com") as c2:
        page = c2.get("/auth/login")
        token = c2.cookies.get("nzp_csrf", "")
        r = c2.post(
            "/auth/login",
            data={"email": "owner@example.com", "password": "wrong"},
            headers={"X-NZP-CSRF": token, "Origin": "https://nzp.example.com"},
        )
        assert r.status_code == 400
