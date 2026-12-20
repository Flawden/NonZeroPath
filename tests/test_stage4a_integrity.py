from __future__ import annotations

import json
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
from app.storage.locks import storage_lock
from app.storage.migrations import migrate_db
from app.storage.recovery import RecoveryBlockedError, recover_pending_operations


def _init_data_dir(data_dir: Path) -> Path:
    (data_dir / 'db').mkdir(parents=True, exist_ok=True)
    (data_dir / 'notes').mkdir(parents=True, exist_ok=True)
    (data_dir / 'journal').mkdir(parents=True, exist_ok=True)
    db_path = data_dir / 'db' / 'app.db'
    migrate_db(db_path)
    return db_path


def _make_client(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / 'data'
    monkeypatch.setenv('NZP_DATA_DIR', str(data_dir))
    monkeypatch.setenv('NZP_HOST', '127.0.0.1')
    monkeypatch.setenv('NZP_PORT', '8000')
    monkeypatch.setenv('NZP_LOG_LEVEL', 'WARNING')
    get_settings.cache_clear()
    from app.main import create_app
    app = create_app()
    return app, data_dir


def _auth(c: TestClient):
    r = c.get('/')
    assert r.status_code == 200
    token = c.cookies.get('nzp_csrf', '')
    assert token
    c.headers.update({'Origin': 'http://testserver', 'X-NZP-CSRF': token})


def _note_create(data_dir: Path, body='hello', title='N'):
    env = os.environ.copy(); env['PYTHONPATH']=str(Path.cwd()); env['NZP_DATA_DIR']=str(data_dir)
    code = (
        "import os\nfrom pathlib import Path\nfrom app.config import get_settings\nfrom app.services.notes_service import create_note_consistent\n"
        "data_dir=Path(os.environ['NZP_DATA_DIR'])\nget_settings.cache_clear()\n"
        f"create_note_consistent(db_path=data_dir/'db'/'app.db', data_dir=data_dir, notes_dir=data_dir/'notes', title={title!r}, body_markdown={body!r}, source='manual', project_id=None, lesson_id=None)\n"
        "print('OK')\n"
    )
    p = subprocess.run([sys.executable,'-c',code], cwd=str(Path.cwd()), env=env, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stdout + p.stderr


def _note_update_crash(data_dir: Path, crash_point: str, body='NEW_BODY'):
    env = os.environ.copy(); env['PYTHONPATH']=str(Path.cwd()); env['NZP_DATA_DIR']=str(data_dir); env['NZP_CRASH_POINT']=crash_point
    code = (
        "import os\nfrom pathlib import Path\nfrom app.config import get_settings\nfrom app.storage.db import db_session\nfrom app.services.notes_service import update_note_consistent\n"
        "data_dir=Path(os.environ['NZP_DATA_DIR'])\nget_settings.cache_clear()\n"
        "with db_session(data_dir/'db'/'app.db') as conn:\n    rev = conn.execute('SELECT revision FROM notes WHERE id=1').fetchone()['revision']\n"
        f"update_note_consistent(db_path=data_dir/'db'/'app.db', data_dir=data_dir, note_id=1, title='N2', body_markdown={body!r}, expected_revision=rev)\n"
        "print('OK')\n"
    )
    return subprocess.run([sys.executable,'-c',code], cwd=str(Path.cwd()), env=env, capture_output=True, text=True, timeout=30)


def test_integrity_ok_storage(tmp_path: Path, monkeypatch):
    app, data_dir = _make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        r = c.post('/lab/projects/save', data={'title':'P','goal':'','hypothesis':'','status':'active'}, follow_redirects=False)
        assert r.status_code == 303
        r = c.post('/lab/projects/1/note', data={'title':'N1','body_markdown':'hello'}, follow_redirects=False)
        assert r.status_code == 303
        r = c.post('/journal/save', data={'entry_date':'2026-12-16','title':'J1','body_markdown':'SECRET_JOURNAL_BODY','mood':'','energy':'','project_id':''}, follow_redirects=False)
        assert r.status_code == 303
        r = c.get('/system/integrity')
        assert r.status_code == 200
        assert 'Состояние: исправно' in r.text
        assert 'Проверка целостности' in r.text
        # no personal content leaked
        assert 'hello' not in r.text
        assert 'SECRET_JOURNAL_BODY' not in r.text


def test_integrity_missing_markdown_file(tmp_path: Path, monkeypatch):
    app, data_dir = _make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        c.post('/lab/projects/save', data={'title':'P','goal':'','hypothesis':'','status':'active'}, follow_redirects=False)
        c.post('/lab/projects/1/note', data={'title':'N1','body_markdown':'hello'}, follow_redirects=False)
        with db_session(app.state.settings.db_path) as conn:
            row = conn.execute('SELECT file_path FROM notes WHERE id=1').fetchone()
        (data_dir / row['file_path']).unlink()
        r = c.get('/system/integrity')
        assert r.status_code == 200
        assert 'критическая ошибка' in r.text.lower()
        assert 'missing_file' in r.text
        assert 'hello' not in r.text


def test_integrity_orphan_file(tmp_path: Path, monkeypatch):
    app, data_dir = _make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        (data_dir / 'notes').mkdir(parents=True, exist_ok=True)
        (data_dir / 'notes' / 'orphan.md').write_text('orphan', encoding='utf-8')
        r = c.get('/system/integrity')
        assert r.status_code == 200
        assert 'предупреждение' in r.text.lower()
        assert 'orphan_file' in r.text
        # file not deleted
        assert (data_dir / 'notes' / 'orphan.md').exists()


def test_integrity_hash_limitation_reported_not_faked(tmp_path: Path, monkeypatch):
    app, data_dir = _make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        r = c.get('/system/integrity')
        assert r.status_code == 200
        assert 'not_supported' in r.text
        assert 'checksum_limitation' in r.text


def test_integrity_fk_violation(tmp_path: Path, monkeypatch):
    app, data_dir = _make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        # Create a real FK violation by disabling FK checks during delete (no app-level cascade for notes.project_id).
        with sqlite3.connect(app.state.settings.db_path) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute("INSERT INTO projects(id,title,goal,status,created_at,updated_at) VALUES(500,'P','g','active',datetime('now'),datetime('now'))")
            conn.execute("INSERT INTO notes(id,title,body_markdown,file_path,source,project_id,lesson_id,revision,created_at,updated_at) VALUES(99,'t','b','notes/missing.md','manual',500,NULL,1,datetime('now'),datetime('now'))")
            conn.commit()
            conn.execute('PRAGMA foreign_keys=OFF')
            conn.execute('DELETE FROM projects WHERE id=500')
            conn.commit()
        r = c.get('/system/integrity')
        assert r.status_code == 200
        assert 'foreign_key' in r.text
        assert 'Состояние: критическая ошибка' in r.text


def test_integrity_unfinished_recovery_operation(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / 'data'
    _init_data_dir(data_dir)
    _note_create(data_dir, body='ORIGINAL')
    p = _note_update_crash(data_dir, 'after_file_write', body='NEW')
    assert p.returncode == 99
    monkeypatch.setenv('NZP_DATA_DIR', str(data_dir))
    monkeypatch.setenv('NZP_HOST', '127.0.0.1')
    monkeypatch.setenv('NZP_PORT', '8000')
    monkeypatch.setenv('NZP_LOG_LEVEL', 'WARNING')
    get_settings.cache_clear()
    # do not start app lifespan (it would recover); call integrity directly on consistent lock
    from app.storage.integrity import run_integrity_check
    with storage_lock(data_dir):
        with sqlite3.connect(data_dir/'db'/'app.db') as conn:
            conn.row_factory = sqlite3.Row
            report = run_integrity_check(conn, data_dir)
    assert report['status'] == 'critical'
    cats = {i['category'] for i in report['issues']}
    assert 'recovery_unfinished' in cats


def test_integrity_corrupted_manifest_and_missing_payload(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_data_dir(data_dir)
    op = data_dir / '.nzp-recovery' / 'note-bad1'
    op.mkdir(parents=True)
    (op / 'manifest.json').write_text('{broken', encoding='utf-8')
    op2 = data_dir / '.nzp-recovery' / 'note-bad2'
    op2.mkdir(parents=True)
    manifest = {'version':1,'op_id':'x','entity_type':'note','entity_id':1,'operation':'update','target_rel_path':'notes/x.md','expected_revision':1,'new_revision':2,'old_sha256':'a'*64,'new_sha256':'b'*64,'state':'prepared'}
    (op2 / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    (op2 / 'old.md').write_text('old', encoding='utf-8')
    # missing new.md
    from app.storage.integrity import run_integrity_check
    with storage_lock(data_dir):
        with sqlite3.connect(data_dir/'db'/'app.db') as conn:
            conn.row_factory = sqlite3.Row
            report = run_integrity_check(conn, data_dir)
    cats = {i['category'] for i in report['issues']}
    assert 'recovery_marker_corrupt' in cats
    assert 'recovery_payload_missing' in cats
    assert report['status'] == 'critical'


def test_integrity_conflicting_third_version_detected(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_data_dir(data_dir)
    _note_create(data_dir, body='OLD')
    # craft an unfinished update marker where target has unexpected third content
    with sqlite3.connect(data_dir/'db'/'app.db') as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT * FROM notes WHERE id=1').fetchone()
        rel = row['file_path']
        rev = row['revision']
    op = data_dir / '.nzp-recovery' / 'note-op1'
    op.mkdir(parents=True)
    (op / 'old.md').write_text('OLD', encoding='utf-8')
    (op / 'new.md').write_text('NEW', encoding='utf-8')
    import hashlib
    manifest = {'version':1,'op_id':'op1','entity_type':'note','entity_id':1,'operation':'update','target_rel_path':rel,'expected_revision':rev,'new_revision':rev+1,'old_sha256':hashlib.sha256(b'OLD').hexdigest(),'new_sha256':hashlib.sha256(b'NEW').hexdigest(),'state':'prepared'}
    (op / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    # write third version to target
    (data_dir / rel).write_text('THIRD', encoding='utf-8')
    from app.storage.integrity import run_integrity_check
    with storage_lock(data_dir):
        with sqlite3.connect(data_dir/'db'/'app.db') as conn:
            conn.row_factory = sqlite3.Row
            report = run_integrity_check(conn, data_dir)
    cats = {i['category'] for i in report['issues']}
    assert 'conflicting_versions' in cats
    # target untouched
    assert (data_dir / rel).read_text(encoding='utf-8') == 'THIRD'


def test_integrity_reports_blocked_state(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_data_dir(data_dir)
    root = data_dir / '.nzp-recovery'
    root.mkdir(parents=True, exist_ok=True)
    (root / 'recovery-blocked.json').write_text(json.dumps({'items':[{'reason':'ambiguous','op_id':'x'}]}), encoding='utf-8')
    from app.storage.integrity import run_integrity_check
    with storage_lock(data_dir):
        with sqlite3.connect(data_dir/'db'/'app.db') as conn:
            conn.row_factory = sqlite3.Row
            report = run_integrity_check(conn, data_dir)
    assert report['status'] == 'critical'
    assert any(i['category'] == 'recovery_blocked' for i in report['issues'])


def test_backup_blocked_when_unfinished_recovery_exists(tmp_path: Path):
    data_dir = tmp_path / 'data'
    backups = tmp_path / 'backups'
    _init_data_dir(data_dir)
    _note_create(data_dir, body='ORIGINAL')
    p = _note_update_crash(data_dir, 'after_file_write', body='NEW')
    assert p.returncode == 99
    # pending op exists
    try:
        backup_data_dir(data_dir, backups, label='manual', db_path=data_dir/'db'/'app.db')
        assert False, 'expected failure'
    except Exception as e:
        msg = str(e)
        assert 'blocked' in msg.lower() or 'recovery' in msg.lower()
    # no successful backup created
    assert not any(backups.glob('*-manual*'))


def test_backup_blocked_when_recovery_blocked_marker_exists(tmp_path: Path):
    data_dir = tmp_path / 'data'
    backups = tmp_path / 'backups'
    _init_data_dir(data_dir)
    root = data_dir / '.nzp-recovery'
    root.mkdir(parents=True, exist_ok=True)
    (root / 'recovery-blocked.json').write_text(json.dumps({'items':[{'reason':'ambiguous','op_id':'x'}]}), encoding='utf-8')
    try:
        backup_data_dir(data_dir, backups, label='manual', db_path=data_dir/'db'/'app.db')
        assert False, 'expected failure'
    except (RecoveryBlockedError, RuntimeError) as e:
        assert 'recovery' in str(e).lower() or 'blocked' in str(e).lower()
    assert not any(backups.glob('*-manual*'))


def test_integrity_is_read_only_does_not_change_user_data(tmp_path: Path):
    data_dir = tmp_path / 'data'
    db_path = _init_data_dir(data_dir)
    _note_create(data_dir, body='ORIGINAL')
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        before = dict(conn.execute('SELECT * FROM notes WHERE id=1').fetchone())
    before_fp = data_dir / before['file_path']
    before_bytes = before_fp.read_bytes()
    before_mtime = before_fp.stat().st_mtime_ns
    from app.storage.integrity import run_integrity_check
    with storage_lock(data_dir):
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            report = run_integrity_check(conn, data_dir)
    assert report['status'] == 'ok'
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        after = dict(conn.execute('SELECT * FROM notes WHERE id=1').fetchone())
    after_fp = data_dir / after['file_path']
    assert before_bytes == after_fp.read_bytes()
    assert before_mtime == after_fp.stat().st_mtime_ns
    assert before == after
    # no recovery markers created by integrity check
    assert not (data_dir / '.nzp-recovery').exists() or not any((data_dir / '.nzp-recovery').iterdir())


def test_integrity_during_concurrent_write_reports_consistent_state(tmp_path: Path, monkeypatch):
    app, data_dir = _make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        c.post('/lab/projects/save', data={'title':'P','goal':'','hypothesis':'','status':'active'}, follow_redirects=False)
        c.post('/lab/projects/1/note', data={'title':'N1','body_markdown':'v1'}, follow_redirects=False)
        # hold storage lock to simulate concurrent write; integrity endpoint should wait and still return valid response
        results = {}
        def run_integrity():
            try:
                r = c.get('/system/integrity')
                results['status'] = r.status_code
                results['text'] = r.text
            except Exception as e:
                results['err'] = str(e)
        with storage_lock(data_dir, timeout_seconds=5):
            t = threading.Thread(target=run_integrity)
            t.start()
            time.sleep(0.3)
            assert t.is_alive()  # blocked by lock
        t.join(timeout=10)
        assert not t.is_alive()
        assert results.get('status') == 200
        # after write completed (none happened) state should be ok
        assert 'Состояние:' in results['text']


def test_integrity_html_escapes_untrusted_paths(tmp_path: Path, monkeypatch):
    app, data_dir = _make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        evil = "<script>alert('x')</script>.md"
        with db_session(app.state.settings.db_path) as conn:
            conn.execute("INSERT INTO notes(id,title,body_markdown,file_path,source,revision,created_at,updated_at) VALUES(77,'t','b',?,'manual',1,datetime('now'),datetime('now'))", (f"notes/{evil}",))
            conn.commit()
        r = c.get('/system/integrity')
        assert r.status_code == 200
        assert "<script>alert('x')</script>" not in r.text
        assert "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;" in r.text or "&lt;script&gt;" in r.text


def test_recovery_blocks_third_version_on_not_committed_update(tmp_path: Path):
    # verify 4A.2.2 fix: unexpected third version must not be destroyed
    data_dir = tmp_path / 'data'
    _init_data_dir(data_dir)
    _note_create(data_dir, body='OLD')
    with sqlite3.connect(data_dir/'db'/'app.db') as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT * FROM notes WHERE id=1').fetchone()
        rel = row['file_path']
        rev = row['revision']
    op = data_dir / '.nzp-recovery' / 'note-op1'
    op.mkdir(parents=True)
    (op / 'old.md').write_text('OLD', encoding='utf-8')
    (op / 'new.md').write_text('NEW', encoding='utf-8')
    import hashlib
    manifest = {'version':1,'op_id':'op1','entity_type':'note','entity_id':1,'operation':'update','target_rel_path':rel,'expected_revision':rev,'new_revision':rev+1,'old_sha256':hashlib.sha256(b'OLD').hexdigest(),'new_sha256':hashlib.sha256(b'NEW').hexdigest(),'state':'prepared'}
    (op / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    # simulate unexpected third version while DB not committed
    (data_dir / rel).write_text('THIRD', encoding='utf-8')
    try:
        recover_pending_operations(db_path=data_dir/'db'/'app.db', data_dir=data_dir)
        assert False, 'expected blocked'
    except RecoveryBlockedError:
        pass
    # third version preserved
    assert (data_dir / rel).read_text(encoding='utf-8') == 'THIRD'
    # quarantine has evidence
    q = data_dir / '.nzp-recovery' / 'quarantine'
    assert q.exists()
    assert any(q.rglob('*current*.md'))
