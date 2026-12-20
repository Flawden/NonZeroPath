from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import get_settings
from app.storage.db import db_session
from app.storage.locks import storage_lock
from app.storage.migrations import migrate_db
from app.storage.recovery import recover_pending_operations, RecoveryBlockedError


def _env_for(data_dir: Path, crash_point: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env['PYTHONPATH'] = str(Path.cwd())
    env['NZP_DATA_DIR'] = str(data_dir)
    env['NZP_HOST'] = '127.0.0.1'
    env['NZP_PORT'] = '8000'
    env['NZP_LOG_LEVEL'] = 'WARNING'
    if crash_point:
        env['NZP_CRASH_POINT'] = crash_point
    else:
        env.pop('NZP_CRASH_POINT', None)
    return env


def _run_child(code: str, data_dir: Path, crash_point: str | None = None, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, '-c', code], cwd=str(Path.cwd()), env=_env_for(data_dir, crash_point), capture_output=True, text=True, timeout=timeout)


def _init_app_data(data_dir: Path) -> None:
    (data_dir / 'db').mkdir(parents=True, exist_ok=True)
    (data_dir / 'notes').mkdir(parents=True, exist_ok=True)
    (data_dir / 'journal').mkdir(parents=True, exist_ok=True)
    migrate_db(data_dir / 'db' / 'app.db')


def _make_client(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / 'data'
    monkeypatch.setenv('NZP_DATA_DIR', str(data_dir))
    monkeypatch.setenv('NZP_HOST', '127.0.0.1')
    monkeypatch.setenv('NZP_PORT', '8000')
    monkeypatch.setenv('NZP_LOG_LEVEL', 'WARNING')
    get_settings.cache_clear()
    from app.main import create_app
    return create_app(), data_dir


def _auth(c: TestClient):
    r = c.get('/')
    assert r.status_code == 200
    token = c.cookies.get('nzp_csrf', '')
    assert token
    c.headers.update({'Origin': 'http://testserver', 'X-NZP-CSRF': token})


def _count_recovery_dirs(data_dir: Path) -> int:
    root = data_dir / '.nzp-recovery'
    if not root.exists():
        return 0
    return len([p for p in root.iterdir() if p.is_dir() and p.name != 'quarantine'])


def _recovery_blocked(data_dir: Path) -> bool:
    return (data_dir / '.nzp-recovery' / 'recovery-blocked.json').exists()


def _assert_note_consistent(data_dir: Path, *, note_id: int = 1, expected_body: str, expected_revision: int):
    with sqlite3.connect(data_dir / 'db' / 'app.db') as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT * FROM notes WHERE id=?', (note_id,)).fetchone()
        assert row is not None
        assert row['body_markdown'] == expected_body
        assert int(row['revision']) == expected_revision
        fp = data_dir / row['file_path']
        assert fp.exists()
        assert fp.read_text(encoding='utf-8') == expected_body


def _assert_no_note(data_dir: Path):
    with sqlite3.connect(data_dir / 'db' / 'app.db') as conn:
        row = conn.execute('SELECT COUNT(*) FROM notes').fetchone()
        assert row[0] == 0
    notes = list((data_dir / 'notes').glob('*.md')) if (data_dir / 'notes').exists() else []
    assert notes == []


def _assert_journal_consistent(data_dir: Path, *, entry_id: int = 1, expected_body: str, expected_revision: int):
    with sqlite3.connect(data_dir / 'db' / 'app.db') as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT * FROM journal_entries WHERE id=?', (entry_id,)).fetchone()
        assert row is not None
        assert row['body_markdown'] == expected_body
        assert int(row['revision']) == expected_revision
        fp = data_dir / row['file_path']
        assert fp.exists()
        assert fp.read_text(encoding='utf-8') == expected_body


def _assert_no_journal(data_dir: Path):
    with sqlite3.connect(data_dir / 'db' / 'app.db') as conn:
        row = conn.execute('SELECT COUNT(*) FROM journal_entries').fetchone()
        assert row[0] == 0
    files = list((data_dir / 'journal').glob('*.md')) if (data_dir / 'journal').exists() else []
    assert files == []


def _recover(data_dir: Path) -> None:
    recover_pending_operations(db_path=data_dir / 'db' / 'app.db', data_dir=data_dir)


NOTE_CREATE_CODE = r'''
import os
from pathlib import Path
from app.config import get_settings
from app.services.notes_service import create_note_consistent
data_dir = Path(os.environ['NZP_DATA_DIR'])
get_settings.cache_clear()
create_note_consistent(db_path=data_dir/'db'/'app.db', data_dir=data_dir, notes_dir=data_dir/'notes', title='N', body_markdown='CRASH_BODY', source='manual', project_id=None, lesson_id=None)
print('OK')
'''

NOTE_UPDATE_CODE = r'''
import os
from pathlib import Path
from app.config import get_settings
from app.storage.db import db_session
from app.services.notes_service import update_note_consistent
data_dir = Path(os.environ['NZP_DATA_DIR'])
get_settings.cache_clear()
with db_session(data_dir/'db'/'app.db') as conn:
    rev = conn.execute('SELECT revision FROM notes WHERE id=1').fetchone()['revision']
update_note_consistent(db_path=data_dir/'db'/'app.db', data_dir=data_dir, note_id=1, title='N2', body_markdown='NEW_BODY', expected_revision=rev)
print('OK')
'''

JOURNAL_CREATE_CODE = r'''
import os
from pathlib import Path
from app.config import get_settings
from app.services.journal_service import create_journal_entry
data_dir = Path(os.environ['NZP_DATA_DIR'])
get_settings.cache_clear()
create_journal_entry(db_path=data_dir/'db'/'app.db', data_dir=data_dir, journal_dir=data_dir/'journal', entry_date='2026-12-16', title='J', body_markdown='CRASH_BODY')
print('OK')
'''

JOURNAL_UPDATE_CODE = r'''
import os
from pathlib import Path
from app.config import get_settings
from app.storage.db import db_session
from app.services.journal_service import update_journal_entry
data_dir = Path(os.environ['NZP_DATA_DIR'])
get_settings.cache_clear()
with db_session(data_dir/'db'/'app.db') as conn:
    row = conn.execute('SELECT revision, entry_date, title, mood, energy, project_id FROM journal_entries WHERE id=1').fetchone()
update_journal_entry(db_path=data_dir/'db'/'app.db', data_dir=data_dir, entry_id=1, entry_date=row['entry_date'], title='J2', body_markdown='NEW_BODY', mood=row['mood'] or '', energy=row['energy'] or '', project_id=row['project_id'], expected_revision=row['revision'])
print('OK')
'''


def test_normal_note_create_update_no_recovery_artifacts(tmp_path: Path, monkeypatch):
    app, data_dir = _make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        r = c.post('/lab/projects/save', data={'title': 'P', 'goal': '', 'hypothesis': '', 'status': 'active'}, follow_redirects=False)
        assert r.status_code == 303
        r = c.post('/lab/projects/1/note', data={'title': 'N1', 'body_markdown': 'hello'}, follow_redirects=False)
        assert r.status_code == 303
        with db_session(app.state.settings.db_path) as conn:
            row = conn.execute('SELECT * FROM notes WHERE id=1').fetchone()
        assert row['body_markdown'] == 'hello'
        rev = row['revision']
        r = c.post('/lab/notes/1/save', data={'title': 'N2', 'body_markdown': 'updated', 'expected_revision': str(rev)}, follow_redirects=False)
        assert r.status_code == 303
    with db_session(app.state.settings.db_path) as conn:
        row = conn.execute('SELECT * FROM notes WHERE id=1').fetchone()
    assert row['body_markdown'] == 'updated'
    assert int(row['revision']) == int(rev) + 1
    assert _count_recovery_dirs(data_dir) == 0
    assert not _recovery_blocked(data_dir)


def test_normal_journal_create_update_no_recovery_artifacts(tmp_path: Path, monkeypatch):
    app, data_dir = _make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _auth(c)
        r = c.post('/journal/save', data={'entry_date': '2026-12-16', 'title': 'J1', 'body_markdown': 'hello', 'mood': '', 'energy': '', 'project_id': ''}, follow_redirects=False)
        assert r.status_code == 303
        with db_session(app.state.settings.db_path) as conn:
            row = conn.execute('SELECT * FROM journal_entries WHERE id=1').fetchone()
        rev = row['revision']
        r = c.post('/journal/save', data={'id': '1', 'entry_date': '2026-12-16', 'title': 'J2', 'body_markdown': 'updated', 'mood': '', 'energy': '', 'project_id': '', 'expected_revision': str(rev)}, follow_redirects=False)
        assert r.status_code == 303
    with db_session(app.state.settings.db_path) as conn:
        row = conn.execute('SELECT * FROM journal_entries WHERE id=1').fetchone()
    assert row['body_markdown'] == 'updated'
    assert _count_recovery_dirs(data_dir) == 0


def test_note_create_crash_before_marker_no_change(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    p = _run_child(NOTE_CREATE_CODE, data_dir, crash_point='before_marker')
    assert p.returncode == 99
    _recover(data_dir)
    _assert_no_note(data_dir)
    assert _count_recovery_dirs(data_dir) == 0


def test_note_create_crash_after_marker_before_file_no_change(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    p = _run_child(NOTE_CREATE_CODE, data_dir, crash_point='after_marker')
    assert p.returncode == 99
    _recover(data_dir)
    _assert_no_note(data_dir)
    assert _count_recovery_dirs(data_dir) == 0


def test_note_create_crash_after_file_before_db_recovers_to_no_note(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    p = _run_child(NOTE_CREATE_CODE, data_dir, crash_point='after_file_write')
    assert p.returncode == 99
    _recover(data_dir)
    _assert_no_note(data_dir)
    assert _count_recovery_dirs(data_dir) == 0


def test_note_create_crash_after_db_before_finalize_recovers_to_committed(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    p = _run_child(NOTE_CREATE_CODE, data_dir, crash_point='after_db_commit')
    assert p.returncode == 99
    _recover(data_dir)
    _assert_note_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)
    assert _count_recovery_dirs(data_dir) == 0


def test_note_update_crash_before_marker_no_change(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    assert _run_child(NOTE_CREATE_CODE, data_dir).returncode == 0
    _assert_note_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)
    p = _run_child(NOTE_UPDATE_CODE, data_dir, crash_point='before_marker')
    assert p.returncode == 99
    _recover(data_dir)
    _assert_note_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)


def test_note_update_crash_after_marker_before_file_no_change(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    assert _run_child(NOTE_CREATE_CODE, data_dir).returncode == 0
    p = _run_child(NOTE_UPDATE_CODE, data_dir, crash_point='after_marker')
    assert p.returncode == 99
    _recover(data_dir)
    _assert_note_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)
    assert _count_recovery_dirs(data_dir) == 0


def test_note_update_crash_after_file_before_db_rolls_back_file(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    assert _run_child(NOTE_CREATE_CODE, data_dir).returncode == 0
    p = _run_child(NOTE_UPDATE_CODE, data_dir, crash_point='after_file_write')
    assert p.returncode == 99
    _recover(data_dir)
    _assert_note_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)
    assert _count_recovery_dirs(data_dir) == 0


def test_note_update_crash_after_db_before_finalize_restores_new_content(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    assert _run_child(NOTE_CREATE_CODE, data_dir).returncode == 0
    p = _run_child(NOTE_UPDATE_CODE, data_dir, crash_point='after_db_commit')
    assert p.returncode == 99
    _recover(data_dir)
    _assert_note_consistent(data_dir, expected_body='NEW_BODY', expected_revision=2)
    assert _count_recovery_dirs(data_dir) == 0


def test_journal_create_crash_scenarios(tmp_path: Path):
    data_dir = tmp_path / 'd1'
    _init_app_data(data_dir)
    assert _run_child(JOURNAL_CREATE_CODE, data_dir, crash_point='before_marker').returncode == 99
    _recover(data_dir)
    _assert_no_journal(data_dir)

    data_dir = tmp_path / 'd2'
    _init_app_data(data_dir)
    assert _run_child(JOURNAL_CREATE_CODE, data_dir, crash_point='after_marker').returncode == 99
    _recover(data_dir)
    _assert_no_journal(data_dir)

    data_dir = tmp_path / 'd3'
    _init_app_data(data_dir)
    assert _run_child(JOURNAL_CREATE_CODE, data_dir, crash_point='after_file_write').returncode == 99
    _recover(data_dir)
    _assert_no_journal(data_dir)

    data_dir = tmp_path / 'd4'
    _init_app_data(data_dir)
    assert _run_child(JOURNAL_CREATE_CODE, data_dir, crash_point='after_db_commit').returncode == 99
    _recover(data_dir)
    _assert_journal_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)


def test_journal_update_crash_scenarios(tmp_path: Path):
    data_dir = tmp_path / 'd1'
    _init_app_data(data_dir)
    assert _run_child(JOURNAL_CREATE_CODE, data_dir).returncode == 0
    assert _run_child(JOURNAL_UPDATE_CODE, data_dir, crash_point='before_marker').returncode == 99
    _recover(data_dir)
    _assert_journal_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)

    data_dir = tmp_path / 'd2'
    _init_app_data(data_dir)
    assert _run_child(JOURNAL_CREATE_CODE, data_dir).returncode == 0
    assert _run_child(JOURNAL_UPDATE_CODE, data_dir, crash_point='after_marker').returncode == 99
    _recover(data_dir)
    _assert_journal_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)

    data_dir = tmp_path / 'd3'
    _init_app_data(data_dir)
    assert _run_child(JOURNAL_CREATE_CODE, data_dir).returncode == 0
    assert _run_child(JOURNAL_UPDATE_CODE, data_dir, crash_point='after_file_write').returncode == 99
    _recover(data_dir)
    _assert_journal_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)

    data_dir = tmp_path / 'd4'
    _init_app_data(data_dir)
    assert _run_child(JOURNAL_CREATE_CODE, data_dir).returncode == 0
    assert _run_child(JOURNAL_UPDATE_CODE, data_dir, crash_point='after_db_commit').returncode == 99
    _recover(data_dir)
    _assert_journal_consistent(data_dir, expected_body='NEW_BODY', expected_revision=2)


def test_repeated_recovery_is_idempotent(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    assert _run_child(NOTE_CREATE_CODE, data_dir).returncode == 0
    assert _run_child(NOTE_UPDATE_CODE, data_dir, crash_point='after_db_commit').returncode == 99
    _recover(data_dir)
    _assert_note_consistent(data_dir, expected_body='NEW_BODY', expected_revision=2)
    _recover(data_dir)
    _assert_note_consistent(data_dir, expected_body='NEW_BODY', expected_revision=2)
    assert _count_recovery_dirs(data_dir) == 0


def test_corrupted_marker_blocks_startup_and_mutations(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    op = data_dir / '.nzp-recovery' / 'note-bad'
    op.mkdir(parents=True)
    (op / 'manifest.json').write_text('{broken', encoding='utf-8')

    try:
        _recover(data_dir)
        assert False, 'expected RecoveryBlockedError'
    except RecoveryBlockedError:
        pass
    assert _recovery_blocked(data_dir)

    monkeypatch.setenv('NZP_DATA_DIR', str(data_dir))
    monkeypatch.setenv('NZP_HOST', '127.0.0.1')
    monkeypatch.setenv('NZP_PORT', '8000')
    monkeypatch.setenv('NZP_LOG_LEVEL', 'WARNING')
    get_settings.cache_clear()
    from app.main import create_app
    app = create_app()
    started = True
    try:
        with TestClient(app):
            pass
    except Exception:
        started = False
    assert started is False
    get_settings.cache_clear()


def test_missing_recovery_payload_blocks(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    op = data_dir / '.nzp-recovery' / 'note-missing'
    op.mkdir(parents=True)
    manifest = {
        'version': 1, 'op_id': 'x', 'entity_type': 'note', 'entity_id': 1, 'operation': 'update',
        'target_rel_path': 'notes/x.md', 'expected_revision': 1, 'new_revision': 2,
        'old_sha256': 'a' * 64, 'new_sha256': 'b' * 64, 'state': 'prepared'
    }
    (op / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    (op / 'old.md').write_text('old', encoding='utf-8')
    try:
        _recover(data_dir)
        assert False, 'expected'
    except RecoveryBlockedError:
        pass
    assert _recovery_blocked(data_dir)


def test_checksum_conflict_blocks(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    op = data_dir / '.nzp-recovery' / 'note-badsum'
    op.mkdir(parents=True)
    (op / 'new.md').write_text('new', encoding='utf-8')
    (op / 'old.md').write_text('old', encoding='utf-8')
    manifest = {
        'version': 1, 'op_id': 'x', 'entity_type': 'note', 'entity_id': 1, 'operation': 'update',
        'target_rel_path': 'notes/x.md', 'expected_revision': 1, 'new_revision': 2,
        'old_sha256': '0' * 64, 'new_sha256': '1' * 64, 'state': 'prepared'
    }
    (op / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    try:
        _recover(data_dir)
        assert False, 'expected'
    except RecoveryBlockedError:
        pass
    assert _recovery_blocked(data_dir)


def test_path_escape_in_manifest_blocks(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    op = data_dir / '.nzp-recovery' / 'note-escape'
    op.mkdir(parents=True)
    (op / 'new.md').write_text('new', encoding='utf-8')
    manifest = {
        'version': 1, 'op_id': 'x', 'entity_type': 'note', 'entity_id': 1, 'operation': 'create',
        'target_rel_path': '../evil.md', 'expected_revision': None, 'new_revision': 1,
        'old_sha256': None, 'new_sha256': __import__('hashlib').sha256(b'new').hexdigest(), 'state': 'prepared'
    }
    (op / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    try:
        _recover(data_dir)
        assert False, 'expected'
    except RecoveryBlockedError:
        pass
    assert _recovery_blocked(data_dir)
    assert not (tmp_path / 'evil.md').exists()


def test_lock_released_after_crash_and_recovery_possible(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    assert _run_child(NOTE_CREATE_CODE, data_dir).returncode == 0
    p = _run_child(NOTE_UPDATE_CODE, data_dir, crash_point='after_file_write')
    assert p.returncode == 99
    with storage_lock(data_dir, timeout_seconds=2):
        pass
    _recover(data_dir)
    _assert_note_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)


def test_crash_during_recovery_then_next_recovery_completes(tmp_path: Path):
    data_dir = tmp_path / 'data'
    _init_app_data(data_dir)
    assert _run_child(NOTE_CREATE_CODE, data_dir).returncode == 0
    # Crash after file write but before DB commit: recovery must roll file back to old content.
    # (after_db_commit case can be finalized in a single recovery step before the crash point if file already matches.)
    assert _run_child(NOTE_UPDATE_CODE, data_dir, crash_point='after_file_write').returncode == 99

    env = _env_for(data_dir, crash_point='during_recovery')
    code = (
        "import os\n"
        "from pathlib import Path\n"
        "from app.storage.recovery import recover_pending_operations\n"
        "data_dir = Path(os.environ['NZP_DATA_DIR'])\n"
        "recover_pending_operations(db_path=data_dir/'db'/'app.db', data_dir=data_dir)\n"
        "print('OK')\n"
    )
    p = subprocess.run([sys.executable, '-c', code], cwd=str(Path.cwd()), env=env, capture_output=True, text=True, timeout=30)
    assert p.returncode == 99

    _recover(data_dir)
    _assert_note_consistent(data_dir, expected_body='CRASH_BODY', expected_revision=1)
    assert _count_recovery_dirs(data_dir) == 0
