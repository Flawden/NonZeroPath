from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request

from app.storage.db import db_session
from app.storage.files import check_db_file_links

router = APIRouter()


@router.get("/health")
def health(request: Request) -> dict:
    settings = request.app.state.settings
    # Lightweight local diagnostics only; no personal data in response.
    db_ok = False
    schema_version = None
    try:
        with db_session(settings.db_path) as conn:
            row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            schema_version = int(row["v"] or 0)
            db_ok = True
    except Exception:
        db_ok = False

    return {
        "status": "ok" if db_ok else "degraded",
        "app": settings.app_name,
        "host": settings.host,
        "port": settings.port,
        "db_ok": db_ok,
        "schema_version": schema_version,
        "data_dir_exists": Path(settings.data_dir).exists(),
    }


@router.get("/integrity")
def integrity(request: Request) -> dict:
    settings = request.app.state.settings
    with db_session(settings.db_path) as conn:
        issues = check_db_file_links(conn, settings.data_dir)
    return {
        "ok": len(issues) == 0,
        "issue_count": len(issues),
        "issues": [i.__dict__ for i in issues[:200]],
    }
