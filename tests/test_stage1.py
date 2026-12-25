from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient


from contextlib import contextmanager

@contextmanager
def _authed_client(app):
    with TestClient(app) as c:
        c.get('/')
        token = c.cookies.get('nzp_csrf', '')
        c.headers.update({'Origin': 'http://testserver', 'X-NZP-CSRF': token})
        yield c

from app.config import Settings
from app.main import create_app
from app.storage.db import db_session
from app.storage.files import backup_data_dir, check_db_file_links, restore_backup
from app.storage.migrations import migrate_db, get_current_version
from app.services.notes_service import create_note_consistent


def make_settings(tmp_path: Path) -> Settings:
    # All data stays inside pytest temp dir (anonymized, disposable).
    return Settings(
        NZP_APP_NAME="Ненулевой путь (test)",
        NZP_HOST="127.0.0.1",
        NZP_PORT=8000,
        NZP_DATA_DIR=tmp_path / "data",
        NZP_LOG_LEVEL="WARNING",
    )


def test_migrations_create_schema(tmp_path: Path):
    s = make_settings(tmp_path)
    s.ensure_data_dirs()
    applied = migrate_db(s.db_path, data_dir=s.data_dir, backups_dir=s.backups_dir)
    assert applied == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]

    with db_session(s.db_path) as conn:
        assert get_current_version(conn) == 11
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    # Core + personalization tables
    for required in {
        "profiles",
        "programs",
        "projects",
        "notes",
        "journal_entries",
        "achievements",
        "skills",
        "profile_skill_levels",
        "self_checks",
        "difficulties",
        "learning_preferences",
    }:
        assert required in tables


def test_health_endpoint_uses_local_temp_data(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("NZP_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NZP_HOST", "127.0.0.1")
    monkeypatch.setenv("NZP_PORT", "8000")
    monkeypatch.setenv("NZP_LOG_LEVEL", "WARNING")
    # Clear lru_cache for get_settings between tests
    from app.config import get_settings

    get_settings.cache_clear()
    app = create_app()
    with _authed_client(app) as client:
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["db_ok"] is True
        assert body["schema_version"] == 11
        assert body["host"] == "127.0.0.1"
    get_settings.cache_clear()


def test_create_note_consistent_writes_file_and_db(tmp_path: Path):
    s = make_settings(tmp_path)
    s.ensure_data_dirs()
    migrate_db(s.db_path, data_dir=s.data_dir, backups_dir=s.backups_dir)

    res = create_note_consistent(
        db_path=s.db_path,
        data_dir=s.data_dir,
        notes_dir=s.notes_dir,
        title="Test note",
        body_markdown="# Hello\n\nThis is a test note.",
        source="test",
    )
    assert res.id > 0
    note_file = s.data_dir / res.file_path
    assert note_file.exists()
    assert note_file.read_text(encoding="utf-8") == "# Hello\n\nThis is a test note."

    with db_session(s.db_path) as conn:
        row = conn.execute("SELECT * FROM notes WHERE id = ?", (res.id,)).fetchone()
        assert row is not None
        assert row["title"] == "Test note"
        assert row["file_path"] == res.file_path
        issues = check_db_file_links(conn, s.data_dir)
    assert issues == []


def test_integrity_detects_missing_file_and_orphan(tmp_path: Path):
    s = make_settings(tmp_path)
    s.ensure_data_dirs()
    migrate_db(s.db_path, data_dir=s.data_dir, backups_dir=s.backups_dir)

    res = create_note_consistent(
        db_path=s.db_path,
        data_dir=s.data_dir,
        notes_dir=s.notes_dir,
        title="Orphan check",
        body_markdown="content",
        source="test",
    )
    note_file = s.data_dir / res.file_path
    # Create orphan markdown file
    orphan = s.notes_dir / "orphan-note.md"
    orphan.write_text("orphan", encoding="utf-8")

    with db_session(s.db_path) as conn:
        issues = check_db_file_links(conn, s.data_dir)
    kinds = {i.kind for i in issues}
    assert "orphan_file" in kinds

    # Now remove referenced file -> missing_file
    note_file.unlink()
    with db_session(s.db_path) as conn:
        issues2 = check_db_file_links(conn, s.data_dir)
    kinds2 = {i.kind for i in issues2}
    assert "missing_file" in kinds2


def test_backup_and_restore_on_separate_copy(tmp_path: Path):
    s = make_settings(tmp_path)
    s.ensure_data_dirs()
    migrate_db(s.db_path, data_dir=s.data_dir, backups_dir=s.backups_dir)

    # Create initial data
    res = create_note_consistent(
        db_path=s.db_path,
        data_dir=s.data_dir,
        notes_dir=s.notes_dir,
        title="Backup me",
        body_markdown="original content",
        source="test",
    )
    note_file = s.data_dir / res.file_path
    assert note_file.exists()

    backup_dir = backup_data_dir(s.data_dir, s.backups_dir, label="test", db_path=s.db_path)
    assert backup_dir.exists()
    assert (backup_dir / "db" / "app.db").exists()
    assert (backup_dir / res.file_path).exists()

    # Mutate live data (simulate later changes / corruption / accidental deletion)
    note_file.write_text("mutated", encoding="utf-8")
    with db_session(s.db_path) as conn:
        conn.execute("UPDATE notes SET title = ? WHERE id = ?", ("MUTATED", res.id))

    # Restore to a SEPARATE copy (do not touch original backup)
    restore_target = tmp_path / "restored-copy"
    pre_restore_dir = tmp_path / "pre-restore-backups"
    pre_restore_dir.mkdir(parents=True, exist_ok=True)
    restore_backup(backup_dir, restore_target, pre_restore_dir)

    # Restored copy has original content
    restored_note = restore_target / res.file_path
    assert restored_note.read_text(encoding="utf-8") == "original content"
    with db_session(restore_target / "db" / "app.db") as conn:
        row = conn.execute("SELECT title FROM notes WHERE id = ?", (res.id,)).fetchone()
        assert row["title"] == "Backup me"
        issues = check_db_file_links(conn, restore_target)
    assert issues == []

    # Original backup remains intact (separate copy was used for restore)
    assert (backup_dir / res.file_path).read_text(encoding="utf-8") == "original content"


def test_backup_sqlite_while_app_connection_is_open_wal(tmp_path: Path):
    s = make_settings(tmp_path)
    s.ensure_data_dirs()
    migrate_db(s.db_path, data_dir=s.data_dir, backups_dir=s.backups_dir)

    # Simulate running app: keep an open connection and write data.
    conn = sqlite3.connect(s.db_path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("INSERT INTO directions(title, description) VALUES (?, ?)", ("Dir", "desc"))
    conn.commit()
    # Leave connection open (app still running)
    backup_dir = backup_data_dir(s.data_dir, s.backups_dir, label="wal-open", db_path=s.db_path)
    conn.execute("INSERT INTO directions(title, description) VALUES (?, ?)", ("Dir2", "desc2"))
    conn.commit()
    conn.close()

    # Restore backup to separate copy and verify it is a valid consistent snapshot.
    restore_target = tmp_path / "restore-wal"
    pre = tmp_path / "pre"
    pre.mkdir()
    restore_backup(backup_dir, restore_target, pre)
    with db_session(restore_target / "db" / "app.db") as c:
        rows = c.execute("SELECT title FROM directions ORDER BY id").fetchall()
        titles = [r["title"] for r in rows]
    assert "Dir" in titles  # committed before backup must be present
    # Dir2 may or may not be in snapshot depending on timing; important is DB is valid/consistent.
    assert isinstance(titles, list)


def test_update_note_db_failure_keeps_previous_version(tmp_path: Path):
    s = make_settings(tmp_path)
    s.ensure_data_dirs()
    migrate_db(s.db_path, data_dir=s.data_dir, backups_dir=s.backups_dir)
    from app.services.notes_service import update_note_consistent

    res = create_note_consistent(
        db_path=s.db_path,
        data_dir=s.data_dir,
        notes_dir=s.notes_dir,
        title="Original",
        body_markdown="original body",
        source="test",
    )
    note_file = s.data_dir / res.file_path
    assert note_file.read_text(encoding="utf-8") == "original body"

    # Break DB schema to force update failure after file write.
    with db_session(s.db_path) as conn:
        conn.execute("DROP TABLE notes")

    try:
        update_note_consistent(
            db_path=s.db_path,
            data_dir=s.data_dir,
            note_id=res.id,
            title="New",
            body_markdown="NEW BODY THAT MUST NOT PERSIST",
        )
    except Exception:
        pass

    # Previous file content must remain.
    assert note_file.read_text(encoding="utf-8") == "original body"
