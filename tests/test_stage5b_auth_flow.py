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
