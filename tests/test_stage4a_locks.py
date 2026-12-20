from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import get_settings
from app.storage.db import db_session
from app.storage.files import backup_data_dir
from app.storage.locks import StorageLockedError, storage_lock
from app.storage.migrations import migrate_db
from app.storage.files import backup_data_dir, restore_backup


def make_client(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("NZP_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NZP_HOST", "127.0.0.1")
    monkeypatch.setenv("NZP_PORT", "8000")
    monkeypatch.setenv("NZP_LOG_LEVEL", "WARNING")
    get_settings.cache_clear()
    from app.main import create_app
    app = create_app()
    return app


def _auth(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    token = client.cookies.get("nzp_csrf", "")
    assert token
    client.headers.update({"Origin": "http://testserver", "X-NZP-CSRF": token})


def test_concurrent_note_creation_no_db_corruption(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    errors: list[Exception] = []
    statuses: list[int] = []

    with TestClient(app) as c:
        _auth(c)
        # warm up / ensure DB ready
        assert c.get("/lab").status_code == 200

        def worker(i: int):
            try:
                r = c.post(
                    "/lab/projects/save",
                    data={"title": f"P{i}", "goal": "g", "hypothesis": "", "status": "active"},
                    follow_redirects=False,
                )
                statuses.append(r.status_code)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads: t.start()
        for t in threads: t.join(timeout=30)
        assert not any(t.is_alive() for t in threads)

    assert not errors
    assert all(code in (200, 303) for code in statuses)
    s = app.state.settings
    with db_session(s.db_path) as conn:
        n = conn.execute("SELECT COUNT(*) AS c FROM projects").fetchone()["c"]
    assert n >= 6


def test_concurrent_edits_same_note_no_500_and_file_consistent(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        r = c.post("/lab/projects/save", data={"title": "P", "goal": "g", "hypothesis": "", "status": "active"}, follow_redirects=False)
        assert r.status_code == 303
        r = c.post("/lab/projects/1/note", data={"title": "N", "body_markdown": "start"}, follow_redirects=False)
        assert r.status_code == 303

        errors: list[Exception] = []
        statuses: list[int] = []

        def worker(i: int):
            try:
                # read current revision to simulate real edit form; some may still race and get 409
                with db_session(app.state.settings.db_path) as conn:
                    rev = conn.execute("SELECT revision FROM notes WHERE id=1").fetchone()["revision"]
                r = c.post("/lab/notes/1/save", data={"title": f"N{i}", "body_markdown": f"body-{i}", "expected_revision": str(rev)}, follow_redirects=False)
                statuses.append(r.status_code)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
        for t in threads: t.start()
        for t in threads: t.join(timeout=30)
        assert not any(t.is_alive() for t in threads)
        assert not errors
        assert statuses
        # With optimistic concurrency, stale ones may be rejected as 409 conflict; no 500/corruption.
        assert all(code in (200, 303, 409) for code in statuses)
        assert any(code in (200, 303) for code in statuses)

    s = app.state.settings
    with db_session(s.db_path) as conn:
        row = conn.execute("SELECT title, body_markdown, file_path FROM notes WHERE id=1").fetchone()
        assert row is not None
        db_body = row["body_markdown"]
        title = row["title"]
        file_path = row["file_path"]
    disk = (s.data_dir / file_path).read_text(encoding="utf-8")
    assert disk == db_body
    assert title.startswith("N")
    assert db_body.startswith("body-")


def test_backup_during_write_has_valid_sqlite_snapshot(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    s = app.state.settings
    stop = threading.Event()
    errors: list[Exception] = []

    def writer():
        i = 0
        while not stop.is_set() and i < 40:
            try:
                with TestClient(app) as c:
                    _auth(c)
                    c.post("/journal/save", data={"entry_date": "2026-12-16", "title": f"J{i}", "body_markdown": f"body {i}", "mood": "", "energy": "", "project_id": ""}, follow_redirects=False)
                i += 1
            except Exception as e:
                errors.append(e)
                return

    t = threading.Thread(target=writer)
    t.start()
    time.sleep(0.1)
    backup = backup_data_dir(s.data_dir, s.backups_dir, label="during-write", db_path=s.db_path)
    stop.set()
    t.join(timeout=30)
    assert not t.is_alive()
    assert not errors

    db = backup / "db" / "app.db"
    con = sqlite3.connect(db)
    try:
        row = con.execute("PRAGMA integrity_check").fetchone()
        assert row[0] == "ok"
        cnt = con.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0]
        assert cnt >= 0
    finally:
        con.close()


def test_nested_storage_lock_reentrant(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with storage_lock(data_dir, timeout_seconds=2):
        with storage_lock(data_dir, timeout_seconds=2):
            (data_dir / "ok.txt").write_text("ok", encoding="utf-8")
    assert (data_dir / "ok.txt").exists()


def test_second_process_cannot_acquire_storage_lock(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    # hold lock in subprocess
    code = (
        "import time, sys\n"
        "from pathlib import Path\n"
        "from app.storage.locks import storage_lock\n"
        "p=Path(sys.argv[1])\n"
        "with storage_lock(p, timeout_seconds=5):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(3)\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path.cwd())
    proc = subprocess.Popen([sys.executable, "-c", code, str(data_dir)], cwd=str(Path.cwd()), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = proc.stdout.readline().strip()
        assert line == "LOCKED", f"stdout={line!r} stderr={proc.stderr.read()!r}"
        t0 = time.time()
        try:
            with storage_lock(data_dir, timeout_seconds=0.5):
                pass
            raised = False
        except StorageLockedError:
            raised = True
        elapsed = time.time() - t0
        assert raised is True
        assert elapsed < 3
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
            proc.wait(timeout=10)


def test_lock_released_after_process_crash(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from app.storage.locks import storage_lock\n"
        "p=Path(sys.argv[1])\n"
        "lock=storage_lock(p, timeout_seconds=5)\n"
        "lock.__enter__()\n"
        "print('LOCKED', flush=True)\n"
        "sys.stdout.flush()\n"
        "os._exit(42)\n"
    )
    env = os.environ.copy(); env["PYTHONPATH"] = str(Path.cwd())
    proc = subprocess.Popen([sys.executable, "-c", code, str(data_dir)], cwd=str(Path.cwd()), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline().strip()
    assert line == "LOCKED", f"stdout={line!r} stderr={proc.stderr.read()!r}"
    proc.wait(timeout=10)
    # should be acquirable now
    with storage_lock(data_dir, timeout_seconds=2):
        pass


def test_restore_fails_when_app_instance_active(tmp_path: Path):
    data_dir = tmp_path / "data"
    backups = tmp_path / "backups"
    pre = tmp_path / "pre"
    data_dir.mkdir(); backups.mkdir(); pre.mkdir()
    (data_dir / "db").mkdir()
    db = data_dir / "db" / "app.db"
    migrate_db(db)
    backup = backup_data_dir(data_dir, backups, label="t", db_path=db)

    from app.storage.locks import acquire_instance_lock
    inst = acquire_instance_lock(data_dir, timeout_seconds=1)
    try:
        from app.storage.files import restore_backup
        try:
            restore_backup(backup, data_dir, pre, timeout_seconds=0.5)
            ok = True
        except StorageLockedError:
            ok = False
        assert ok is False
    finally:
        inst.close()


def test_restore_fails_when_storage_locked(tmp_path: Path):
    data_dir = tmp_path / "data"
    backups = tmp_path / "backups"
    pre = tmp_path / "pre"
    data_dir.mkdir(); backups.mkdir(); pre.mkdir()
    (data_dir / "db").mkdir()
    db = data_dir / "db" / "app.db"
    migrate_db(db)
    backup = backup_data_dir(data_dir, backups, label="t", db_path=db)

    code = (
        "import time, sys\n"
        "from pathlib import Path\n"
        "from app.storage.locks import storage_lock\n"
        "p=Path(sys.argv[1])\n"
        "with storage_lock(p, timeout_seconds=5):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(3)\n"
    )
    env = os.environ.copy(); env["PYTHONPATH"] = str(Path.cwd())
    proc = subprocess.Popen([sys.executable, "-c", code, str(data_dir)], cwd=str(Path.cwd()), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = proc.stdout.readline().strip()
        assert line == "LOCKED", f"stdout={line!r} stderr={proc.stderr.read()!r}"
        from app.storage.files import restore_backup
        try:
            restore_backup(backup, data_dir, pre, timeout_seconds=0.5)
            ok = True
        except StorageLockedError:
            ok = False
        assert ok is False
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
            proc.wait(timeout=10)


def test_csrf_positive_and_negative_still_work(tmp_path: Path, monkeypatch):
    app = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        ok = c.post("/profile/save", data={"display_name": "A", "goals": "", "interests": "", "constraints_text": "", "preferred_rhythm": ""}, follow_redirects=False)
        assert ok.status_code == 303
        bad = c.post("/profile/save", data={"display_name": "B"}, headers={"X-NZP-CSRF": "bad"}, follow_redirects=False)
        assert bad.status_code == 403
        # bad origin
        bad2 = c.post("/profile/save", data={"display_name": "C"}, headers={"Origin": "http://evil.example"}, follow_redirects=False)
        assert bad2.status_code == 403
