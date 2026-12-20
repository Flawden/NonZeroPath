from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import get_settings
from app.storage.db import db_session
from app.storage.files import backup_data_dir
from app.storage.locks import acquire_instance_lock
from app.storage.migrations import migrate_db


def make_client(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("NZP_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NZP_HOST", "127.0.0.1")
    monkeypatch.setenv("NZP_PORT", "8000")
    monkeypatch.setenv("NZP_LOG_LEVEL", "WARNING")
    get_settings.cache_clear()
    from app.main import create_app
    return create_app()


def _auth(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    token = client.cookies.get("nzp_csrf", "")
    assert token
    client.headers.update({"Origin": "http://testserver", "X-NZP-CSRF": token})


def _create_project_and_note(client: TestClient) -> tuple[int, int]:
    r = client.post("/lab/projects/save", data={"title": "P", "goal": "g", "hypothesis": "", "status": "active"}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/lab/projects/1/note", data={"title": "N1", "body_markdown": "start"}, follow_redirects=False)
    assert r.status_code == 303
    return 1, 1


def _create_journal(client: TestClient) -> int:
    r = client.post("/journal/save", data={"entry_date": "2026-12-16", "title": "J1", "body_markdown": "start", "mood": "", "energy": "", "project_id": ""}, follow_redirects=False)
    assert r.status_code == 303
    return 1


def _note_row(app):
    s = app.state.settings
    with db_session(s.db_path) as conn:
        return conn.execute("SELECT * FROM notes WHERE id=1").fetchone()


def _journal_row(app):
    s = app.state.settings
    with db_session(s.db_path) as conn:
        return conn.execute("SELECT * FROM journal_entries WHERE id=1").fetchone()


# --- Notes ---

def test_note_normal_edit_updates_file_and_db(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_project_and_note(c)
        rev = _note_row(app)["revision"]
        r = c.post("/lab/notes/1/save", data={"title": "N2", "body_markdown": "updated", "expected_revision": str(rev)}, follow_redirects=False)
        assert r.status_code == 303
    row = _note_row(app)
    s = app.state.settings
    assert row["title"] == "N2"
    assert row["body_markdown"] == "updated"
    assert int(row["revision"]) == int(rev) + 1
    disk = (s.data_dir / row["file_path"]).read_text(encoding="utf-8")
    assert disk == "updated"


def test_note_stale_revision_conflict_does_not_change_db_or_file(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_project_and_note(c)
        rev1 = _note_row(app)["revision"]
        # tab A saves
        r = c.post("/lab/notes/1/save", data={"title": "A", "body_markdown": "A-body", "expected_revision": str(rev1)}, follow_redirects=False)
        assert r.status_code == 303
        row_after_a = _note_row(app)
        file_before = (app.state.settings.data_dir / row_after_a["file_path"]).read_text(encoding="utf-8")
        # tab B submits stale revision
        r = c.post("/lab/notes/1/save", data={"title": "B", "body_markdown": "B-body", "expected_revision": str(rev1)}, follow_redirects=False)
        assert r.status_code == 409
        assert "Конфликт сохранения заметки" in r.text
        assert "B-body" in r.text  # user text preserved on conflict page
        assert "A-body" in r.text  # current saved version shown
    row = _note_row(app)
    assert row["title"] == "A"
    assert row["body_markdown"] == "A-body"
    assert row["revision"] == row_after_a["revision"]
    assert (app.state.settings.data_dir / row["file_path"]).read_text(encoding="utf-8") == file_before


def test_note_missing_or_invalid_revision_rejected(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_project_and_note(c)
        before = _note_row(app)
        for bad in ["", "abc", "-1", "999"]:
            r = c.post("/lab/notes/1/save", data={"title": "X", "body_markdown": "X-body", "expected_revision": bad}, follow_redirects=False)
            assert r.status_code == 409
    after = _note_row(app)
    assert after["title"] == before["title"]
    assert after["body_markdown"] == before["body_markdown"]
    assert after["revision"] == before["revision"]
    assert (app.state.settings.data_dir / after["file_path"]).read_text(encoding="utf-8") == before["body_markdown"]


def test_note_conflict_then_resolve_with_current_revision(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_project_and_note(c)
        rev1 = _note_row(app)["revision"]
        c.post("/lab/notes/1/save", data={"title": "A", "body_markdown": "A-body", "expected_revision": str(rev1)}, follow_redirects=False)
        stale = c.post("/lab/notes/1/save", data={"title": "B", "body_markdown": "B-body", "expected_revision": str(rev1)}, follow_redirects=False)
        assert stale.status_code == 409
        cur = _note_row(app)
        # conscious overwrite with current revision
        ok = c.post("/lab/notes/1/save", data={"title": "B2", "body_markdown": "B-body2", "expected_revision": str(cur["revision"])}, follow_redirects=False)
        assert ok.status_code == 303
    row = _note_row(app)
    assert row["body_markdown"] == "B-body2"
    assert row["revision"] == int(cur["revision"]) + 1


def test_note_repeated_conflict_after_resolution_attempt(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_project_and_note(c)
        rev1 = _note_row(app)["revision"]
        c.post("/lab/notes/1/save", data={"title": "A", "body_markdown": "A-body", "expected_revision": str(rev1)}, follow_redirects=False)
        cur = _note_row(app)
        # user prepares to resolve conflict using cur revision, but another save happens first
        c.post("/lab/notes/1/save", data={"title": "C", "body_markdown": "C-body", "expected_revision": str(cur["revision"])}, follow_redirects=False)
        again = c.post("/lab/notes/1/save", data={"title": "B", "body_markdown": "B-body", "expected_revision": str(cur["revision"])}, follow_redirects=False)
        assert again.status_code == 409
        assert "B-body" in again.text
        assert "C-body" in again.text
    row = _note_row(app)
    assert row["body_markdown"] == "C-body"


def test_note_several_fast_sequential_changes(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_project_and_note(c)
        for i in range(5):
            row = _note_row(app)
            r = c.post("/lab/notes/1/save", data={"title": f"N{i}", "body_markdown": f"body-{i}", "expected_revision": str(row["revision"])}, follow_redirects=False)
            assert r.status_code == 303
    row = _note_row(app)
    assert row["body_markdown"] == "body-4"
    assert int(row["revision"]) >= 6  # initial 1 + 5 saves
    assert (app.state.settings.data_dir / row["file_path"]).read_text(encoding="utf-8") == "body-4"


def test_note_conflict_page_escapes_user_text_no_xss(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    payload = '<script>alert(1)</script><img src=x onerror=alert(2)>'
    with TestClient(app) as c:
        _auth(c)
        _create_project_and_note(c)
        rev1 = _note_row(app)["revision"]
        c.post("/lab/notes/1/save", data={"title": "A", "body_markdown": "safe", "expected_revision": str(rev1)}, follow_redirects=False)
        r = c.post("/lab/notes/1/save", data={"title": "T", "body_markdown": payload, "expected_revision": str(rev1)}, follow_redirects=False)
        assert r.status_code == 409
        assert payload not in r.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text


# --- Journal ---

def test_journal_normal_edit_updates_file_and_db(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_journal(c)
        rev = _journal_row(app)["revision"]
        r = c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"J2","body_markdown":"updated","mood":"ok","energy":"mid","project_id":"","expected_revision":str(rev)}, follow_redirects=False)
        assert r.status_code == 303
    row = _journal_row(app)
    s = app.state.settings
    assert row["title"] == "J2"
    assert row["body_markdown"] == "updated"
    assert int(row["revision"]) == int(rev) + 1
    assert (s.data_dir / row["file_path"]).read_text(encoding="utf-8") == "updated"


def test_journal_stale_revision_conflict_does_not_change_db_or_file(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_journal(c)
        rev1 = _journal_row(app)["revision"]
        r = c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"A","body_markdown":"A-body","mood":"","energy":"","project_id":"","expected_revision":str(rev1)}, follow_redirects=False)
        assert r.status_code == 303
        row_after_a = _journal_row(app)
        file_before = (app.state.settings.data_dir / row_after_a["file_path"]).read_text(encoding="utf-8")
        r = c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"B","body_markdown":"B-body","mood":"","energy":"","project_id":"","expected_revision":str(rev1)}, follow_redirects=False)
        assert r.status_code == 409
        assert "Конфликт сохранения дневника" in r.text
        assert "B-body" in r.text
        assert "A-body" in r.text
    row = _journal_row(app)
    assert row["body_markdown"] == "A-body"
    assert (app.state.settings.data_dir / row["file_path"]).read_text(encoding="utf-8") == file_before


def test_journal_missing_or_invalid_revision_rejected(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_journal(c)
        before = _journal_row(app)
        for bad in ["", "nope", "1.5"]:
            r = c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"X","body_markdown":"X-body","mood":"","energy":"","project_id":"","expected_revision":bad}, follow_redirects=False)
            assert r.status_code == 409
    after = _journal_row(app)
    assert after["body_markdown"] == before["body_markdown"]
    assert after["revision"] == before["revision"]


def test_journal_conflict_then_resolve_with_current_revision(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_journal(c)
        rev1 = _journal_row(app)["revision"]
        c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"A","body_markdown":"A-body","mood":"","energy":"","project_id":"","expected_revision":str(rev1)}, follow_redirects=False)
        stale = c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"B","body_markdown":"B-body","mood":"","energy":"","project_id":"","expected_revision":str(rev1)}, follow_redirects=False)
        assert stale.status_code == 409
        cur = _journal_row(app)
        ok = c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"B2","body_markdown":"B-body2","mood":"","energy":"","project_id":"","expected_revision":str(cur["revision"])}, follow_redirects=False)
        assert ok.status_code == 303
    row = _journal_row(app)
    assert row["body_markdown"] == "B-body2"


def test_journal_repeated_conflict_after_resolution_attempt(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_journal(c)
        rev1 = _journal_row(app)["revision"]
        c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"A","body_markdown":"A-body","mood":"","energy":"","project_id":"","expected_revision":str(rev1)}, follow_redirects=False)
        cur = _journal_row(app)
        c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"C","body_markdown":"C-body","mood":"","energy":"","project_id":"","expected_revision":str(cur["revision"])}, follow_redirects=False)
        again = c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"B","body_markdown":"B-body","mood":"","energy":"","project_id":"","expected_revision":str(cur["revision"])}, follow_redirects=False)
        assert again.status_code == 409
    row = _journal_row(app)
    assert row["body_markdown"] == "C-body"


def test_journal_several_fast_sequential_changes(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        _create_journal(c)
        for i in range(5):
            row = _journal_row(app)
            r = c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":f"J{i}","body_markdown":f"body-{i}","mood":"","energy":"","project_id":"","expected_revision":str(row["revision"])}, follow_redirects=False)
            assert r.status_code == 303
    row = _journal_row(app)
    assert row["body_markdown"] == "body-4"
    assert int(row["revision"]) >= 6


def test_journal_conflict_page_escapes_user_text_no_xss(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    payload = "<script>alert('x')</script>"
    with TestClient(app) as c:
        _auth(c)
        _create_journal(c)
        rev1 = _journal_row(app)["revision"]
        c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"A","body_markdown":"safe","mood":"","energy":"","project_id":"","expected_revision":str(rev1)}, follow_redirects=False)
        r = c.post("/journal/save", data={"id":"1","entry_date":"2026-12-16","title":"T","body_markdown":payload,"mood":"","energy":"","project_id":"","expected_revision":str(rev1)}, follow_redirects=False)
        assert r.status_code == 409
        assert payload not in r.text
        assert "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;" in r.text or "&lt;script&gt;" in r.text


# --- Required 4A.1 regressions ---

def test_get_academy_sync_does_not_mutate_data(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        before = c.get("/academy").text
        # create a content change marker? just ensure GET /academy/sync is not a mutating route
        r = c.get("/academy/sync", follow_redirects=False)
        assert r.status_code in (404, 405)
        after = c.get("/academy").text
        # no sync side effect endpoint on GET; page still renders
        assert "Синхронизация" in after or "Академия" in after


def test_post_academy_sync_requires_csrf(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        r = c.get("/")
        assert r.status_code == 200
        # missing csrf header/token
        r = c.post("/academy/sync", data={}, follow_redirects=False)
        assert r.status_code == 403


def test_app_startup_fails_during_critical_restore(tmp_path: Path, monkeypatch):
    # Simulate active restore holding instance lock: app startup must fail.
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("NZP_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NZP_HOST", "127.0.0.1")
    monkeypatch.setenv("NZP_PORT", "8000")
    monkeypatch.setenv("NZP_LOG_LEVEL", "WARNING")
    get_settings.cache_clear()
    from app.main import create_app

    lock = acquire_instance_lock(data_dir, timeout_seconds=1)
    try:
        try:
            app = create_app()
            with TestClient(app):
                pass
            started = True
        except Exception:
            started = False
        assert started is False
    finally:
        lock.close()
    get_settings.cache_clear()


def test_wal_backup_is_verified_and_restorable(tmp_path: Path):
    data_dir = tmp_path / "data"
    backups = tmp_path / "backups"
    restore_target = tmp_path / "restore"
    pre = tmp_path / "pre"
    (data_dir / "db").mkdir(parents=True)
    (data_dir / "notes").mkdir(parents=True)
    db = data_dir / "db" / "app.db"
    migrate_db(db)

    # create WAL mode data
    con = sqlite3.connect(db)
    try:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("INSERT INTO notes(id,title,body_markdown,file_path,source,status,revision) VALUES (1,'t','body','notes/t.md','manual','active',1)")
        con.commit()
    finally:
        con.close()
    (data_dir / "notes" / "t.md").write_text("body", encoding="utf-8")

    backup = backup_data_dir(data_dir, backups, label="wal", db_path=db)
    # backup must not include wal/shm as required files and must verify
    assert not (backup / "db" / "app.db-wal").exists()
    assert not (backup / "db" / "app.db-shm").exists()
    con2 = sqlite3.connect(backup / "db" / "app.db")
    try:
        assert con2.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con2.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 1
    finally:
        con2.close()

    # restore should work
    from app.storage.files import restore_backup
    restore_backup(backup, restore_target, pre)
    con3 = sqlite3.connect(restore_target / "db" / "app.db")
    try:
        assert con3.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con3.execute("SELECT body_markdown FROM notes WHERE id=1").fetchone()[0] == "body"
    finally:
        con3.close()
