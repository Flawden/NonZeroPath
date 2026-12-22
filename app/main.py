from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.services.content_service import sync_content
from app.storage.migrations import migrate_db
from app.storage.locks import storage_lock, StorageLockedError
from app.web.routes.health import router as health_router
from app.web.routes.ui import router as ui_router
from app.web.routes.auth import router as auth_router
from fastapi.staticfiles import StaticFiles


def create_app() -> FastAPI:
    settings = get_settings()
    settings.validate_local_only()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Avoid logging personal payloads; keep logs technical.

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from app.storage.locks import acquire_instance_lock
        from app.storage.recovery import recover_pending_operations
        from app.storage.files import _finalize_locked, _checked_root

        # Do NOT create/initialize data dirs before interrupted-restore finalization.
        # Lock files live outside data_dir; parent dir creation is safe.
        instance_lock = acquire_instance_lock(_checked_root(settings.data_dir))
        try:
            with storage_lock(settings.data_dir, timeout_seconds=30.0):
                # Conservative finalization for interrupted restore. Never deletes ambiguous data.
                restore_state = _finalize_locked(_checked_root(settings.data_dir))
                if restore_state.get('status') == 'blocked':
                    raise RuntimeError('Обнаружено неоднозначное состояние прерванного восстановления. Данные сохранены, требуется ручной разбор: ' + str(restore_state))
                app.state.restore_state = restore_state
                # Only after restore state is resolved may we create/prepare working dirs.
                settings.ensure_data_dirs()
                # migrate_db refuses to run when unresolved recovery exists (blocked or pending markers)
                # to avoid destroying evidence needed for recovery.
                applied = migrate_db(settings.db_path, data_dir=settings.data_dir, backups_dir=settings.backups_dir)
                app.state.migrations_applied = applied
                app.state.settings = settings
                # Recover unfinished note/journal file+DB operations before normal work.
                # Fail closed on ambiguity/corruption (RecoveryBlockedError propagates).
                recover_pending_operations(db_path=settings.db_path, data_dir=settings.data_dir)
                # Local Markdown is the source of truth for neutral learning material.
                # Sync never changes personal progress, notes, projects or achievements.
                app.state.content_sync = sync_content(settings)
            yield
        finally:
            instance_lock.close()

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    # Expose settings for non-lifespan contexts (tests/tools); lifespan remains source of migration truth.
    app.state.settings = settings
    app.state.migrations_applied = None
    app.state.content_sync = None

    from app.services.artifact_service import UploadSizeLimit
    app.add_middleware(UploadSizeLimit)

    @app.middleware("http")
    async def security_headers_and_csrf_cookie(request: Request, call_next):
        # Enforce host/origin for state-changing requests early.
        from fastapi.responses import PlainTextResponse, RedirectResponse
        from starlette.exceptions import HTTPException as StarletteHTTPException
        from app.web.security import validate_request_security, ensure_csrf_token, CSRF_COOKIE
        from app.web.auth import get_current_user, _LoginRedirect
        try:
            validate_request_security(request)
        except StarletteHTTPException as exc:
            return PlainTextResponse(str(exc.detail), status_code=exc.status_code)
        ensure_csrf_token(request)
        # Best-effort load of current user for templates/guards.
        try:
            get_current_user(request)
        except Exception:
            request.state.current_user = None
            request.state._current_user_loaded = True
        try:
            response = await call_next(request)
        except _LoginRedirect as exc:
            from urllib.parse import quote
            url = '/auth/login?next=' + quote(exc.next_url, safe='/?=&%')
            return RedirectResponse(url=url, status_code=303)
        except StorageLockedError as exc:
            return PlainTextResponse(str(exc), status_code=503)
        token = getattr(request.state, "new_csrf_token", None) or request.cookies.get(CSRF_COOKIE)
        if token and request.cookies.get(CSRF_COOKIE) != token:
            response.set_cookie(
                CSRF_COOKIE,
                token,
                httponly=True,
                samesite="strict",
                secure=bool(settings.cookie_secure),
                path="/",
            )

        if "text/html" in response.headers.get("content-type", ""):
            response.headers["Cache-Control"] = "no-store"

        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Content-Security-Policy", "default-src 'self'; img-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
        return response

    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "web" / "static")), name="static")
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(ui_router)
    return app


app = create_app()
