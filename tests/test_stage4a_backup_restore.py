from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import create_app
from app.storage.db import db_session
from app.storage.files import (
    backup_data_dir,
    verify_backup_dir,
    restore_backup,
    finalize_interrupted_restore,
    restore_state_file_for_data_dir,
)
from app.storage.locks import acquire_instance_lock, StorageLockedError
from app.storage.migrations import migrate_db, get_current_version, SCHEMA_VERSION
from app.storage.recovery import RecoveryBlockedError


def _make_settings(tmp_path: Path):
    data = tmp_path / 'data'
    return type('S', (), {
        'data_dir': data,
        'backups_dir': tmp_path / 'backups',
        'db_path': data / 'db' / 'app.db',
        'notes_dir': data / 'notes',
        'journal_dir': data / 'journal',
        'ensure_data_dirs': lambda self=None: (data/'db').mkdir(parents=True, exist_ok=True) or (data/'notes').mkdir(parents=True, exist_ok=True) or (data/'journal').mkdir(parents=True, exist_ok=True) or (tmp_path/'backups').mkdir(parents=True, exist_ok=True),
    })()


def _auth(c: TestClient):
    r = c.get('/')
    assert r.status_code == 200
    token = c.cookies.get('nzp_csrf', '')
    c.headers.update({'Origin': 'http://testserver', 'X-NZP-CSRF': token})


def _seed_storage(data_dir: Path, db_path: Path) -> dict:
    from app.services.notes_service import create_note_consistent
    from app.services.journal_service import create_journal_entry as create_journal_entry_consistent
    # settings-like object
    settings = type('S', (), {'db_path': db_path, 'data_dir': data_dir, 'notes_dir': data_dir/'notes', 'journal_dir': data_dir/'journal'})()
    with db_session(db_path) as conn:
        conn.execute("INSERT INTO projects(title, goal, status) VALUES ('P1','G','active')")
        conn.execute("INSERT INTO achievements(title, fact, status, project_id) VALUES ('A1','fact','confirmed',1)")
        conn.execute("UPDATE profiles SET display_name='Tester', goals='g', interests='i' WHERE id=1")
        conn.commit()
    n = create_note_consistent(db_path=db_path, data_dir=data_dir, notes_dir=data_dir/'notes', title='Note 1', body_markdown='note body', project_id=1, source='test')
    j = create_journal_entry_consistent(db_path=db_path, data_dir=data_dir, journal_dir=data_dir/'journal', entry_date='2026-12-16', title='J1', body_markdown='journal body', mood='ok', energy='2', project_id=1)
    # attachment
    (data_dir/'attachments').mkdir(parents=True, exist_ok=True)
    (data_dir/'attachments'/'a.txt').write_text('attachment', encoding='utf-8')
    with db_session(db_path) as conn:
        conn.execute("INSERT INTO artifacts(relative_path, kind, size_bytes, sha256, original_name, mime_type, description, status) VALUES ('attachments/a.txt','file',10,'x','a.txt','text/plain','d','active')")
        conn.commit()
    return {'note': n, 'journal': j}


def _snapshot(data_dir: Path, db_path: Path) -> dict:
    with db_session(db_path) as conn:
        snap = {
            'notes': [dict(r) for r in conn.execute('SELECT * FROM notes ORDER BY id').fetchall()],
            'journal': [dict(r) for r in conn.execute('SELECT * FROM journal_entries ORDER BY id').fetchall()],
            'projects': [dict(r) for r in conn.execute('SELECT * FROM projects ORDER BY id').fetchall()],
            'achievements': [dict(r) for r in conn.execute('SELECT * FROM achievements ORDER BY id').fetchall()],
            'profiles': [dict(r) for r in conn.execute('SELECT * FROM profiles ORDER BY id').fetchall()],
            'artifacts': [dict(r) for r in conn.execute('SELECT * FROM artifacts ORDER BY id').fetchall()],
        }
    # include file contents
    for t, key in [('notes','note_files'), ('journal','journal_files')]:
        snap[key] = {}
        base = data_dir / ('notes' if t=='notes' else 'journal')
        if base.exists():
            for p in sorted(base.rglob('*.md')):
                snap[key][p.relative_to(data_dir).as_posix()] = p.read_text(encoding='utf-8')
    att = data_dir/'attachments'/'a.txt'
    snap['attachment'] = att.read_text(encoding='utf-8') if att.exists() else None
    return snap


def _configure_runtime(monkeypatch, tmp_path: Path):
    data = tmp_path / 'data'
    monkeypatch.setenv('NZP_DATA_DIR', str(data))
    monkeypatch.setenv('NZP_HOST', '127.0.0.1')
    monkeypatch.setenv('NZP_PORT', '8000')
    monkeypatch.setenv('NZP_LOG_LEVEL', 'WARNING')
    get_settings.cache_clear()
    return data


def test_backup_verify_restore_full_cycle_preserves_user_data(tmp_path: Path):
    data = tmp_path / 'data'
    backups = tmp_path / 'backups'
    pre = tmp_path / 'pre'
    (data/'db').mkdir(parents=True)
    migrate_db(data/'db'/'app.db', data_dir=data, backups_dir=backups)
    seeded = _seed_storage(data, data/'db'/'app.db')
    before = _snapshot(data, data/'db'/'app.db')

    backup = backup_data_dir(data, backups, label='manual', db_path=data/'db'/'app.db')
    assert verify_backup_dir(backup) == []

    # mutate
    (data/'notes').joinpath(Path(before['notes'][0]['file_path']).name).write_text('mutated', encoding='utf-8')
    with db_session(data/'db'/'app.db') as conn:
        conn.execute("UPDATE notes SET title='MUTATED', body_markdown='mutated' WHERE id=1")
        conn.execute("DELETE FROM achievements")
        conn.commit()
    (data/'attachments'/'a.txt').write_text('gone', encoding='utf-8')

    restore_backup(backup, data, pre)
    after = _snapshot(data, data/'db'/'app.db')
    assert after['notes'][0]['title'] == before['notes'][0]['title']
    assert after['notes'][0]['body_markdown'] == before['notes'][0]['body_markdown']
    assert after['journal'][0]['title'] == before['journal'][0]['title']
    assert after['projects'] == before['projects']
    assert len(after['achievements']) == 1
    assert after['profiles'][0]['display_name'] == 'Tester'
    assert after['attachment'] == 'attachment'
    assert after['note_files'] == before['note_files']


def test_backup_during_concurrent_writes_is_consistent(tmp_path: Path):
    data = tmp_path / 'data'
    backups = tmp_path / 'backups'
    (data/'db').mkdir(parents=True)
    migrate_db(data/'db'/'app.db', data_dir=data, backups_dir=backups)
    _seed_storage(data, data/'db'/'app.db')
    stop = threading.Event()
    errors = []
    def writer():
        i = 0
        while not stop.is_set():
            try:
                with db_session(data/'db'/'app.db') as conn:
                    conn.execute("INSERT INTO projects(title,goal,status) VALUES (?,?,?)", (f'P{i}','g','active'))
                    conn.commit()
                i += 1
            except Exception as e:
                errors.append(e)
                break
    t = threading.Thread(target=writer)
    t.start()
    time.sleep(0.1)
    backup = backup_data_dir(data, backups, label='concurrent', db_path=data/'db'/'app.db')
    stop.set(); t.join(timeout=10)
    assert not errors
    assert verify_backup_dir(backup) == []
    # restored copy is valid sqlite
    dbp = backup/'db'/'app.db'
    con = sqlite3.connect(dbp)
    row = con.execute('PRAGMA integrity_check').fetchone(); assert row[0]=='ok'
    con.close()


def test_verify_detects_corrupted_manifest_missing_file_and_checksum_mismatch(tmp_path: Path):
    data = tmp_path/'data'; backups=tmp_path/'backups'
    (data/'db').mkdir(parents=True)
    migrate_db(data/'db'/'app.db', data_dir=data, backups_dir=backups)
    _seed_storage(data, data/'db'/'app.db')
    backup = backup_data_dir(data, backups, label='t', db_path=data/'db'/'app.db')
    assert verify_backup_dir(backup) == []

    # missing file
    b1 = tmp_path/'b1'; 
    import shutil as _s; _s.copytree(backup, b1)
    any_md = next((b1/'notes').rglob('*.md'))
    any_md.unlink()
    errs = verify_backup_dir(b1)
    assert any('missing file' in e for e in errs)

    # checksum mismatch
    b2 = tmp_path/'b2'; _s.copytree(backup, b2)
    any_md2 = next((b2/'notes').rglob('*.md'))
    any_md2.write_text('tampered', encoding='utf-8')
    errs = verify_backup_dir(b2)
    assert any('checksum mismatch' in e or 'size mismatch' in e for e in errs)

    # corrupt manifest
    b3 = tmp_path/'b3'; _s.copytree(backup, b3)
    (b3/'backup_manifest.json').write_text('{broken', encoding='utf-8')
    errs = verify_backup_dir(b3)
    assert any('manifest' in e.lower() for e in errs)


def test_verify_detects_bad_sqlite_and_unsupported_schema(tmp_path: Path):
    data = tmp_path/'data'; backups=tmp_path/'backups'
    (data/'db').mkdir(parents=True)
    migrate_db(data/'db'/'app.db', data_dir=data, backups_dir=backups)
    _seed_storage(data, data/'db'/'app.db')
    backup = backup_data_dir(data, backups, label='t', db_path=data/'db'/'app.db')
    import shutil as _s
    b1 = tmp_path/'b1'; _s.copytree(backup,b1)
    (b1/'db'/'app.db').write_bytes(b'not sqlite')
    errs = verify_backup_dir(b1)
    assert any('sqlite' in e.lower() or 'integrity' in e.lower() or 'verification' in e.lower() for e in errs)

    # unsupported schema
    b2 = tmp_path/'b2'; _s.copytree(backup,b2)
    manifest = json.loads((b2/'backup_manifest.json').read_text(encoding='utf-8'))
    manifest['schema_version'] = 999
    (b2/'backup_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    # verify itself should report mismatch vs db
    errs = verify_backup_dir(b2)
    assert any('schema version mismatch' in e.lower() or 'unsupported' in e.lower() for e in errs)
    # restore must refuse
    data2 = tmp_path/'data2'; (data2/'db').mkdir(parents=True)
    migrate_db(data2/'db'/'app.db', data_dir=data2, backups_dir=tmp_path/'backups2')
    with pytest.raises(Exception):
        restore_backup(b2, data2, tmp_path/'pre')


def test_verify_detects_path_traversal_and_unsafe_paths(tmp_path: Path):
    data = tmp_path/'data'; backups=tmp_path/'backups'
    (data/'db').mkdir(parents=True)
    migrate_db(data/'db'/'app.db', data_dir=data, backups_dir=backups)
    backup = backup_data_dir(data, backups, label='t', db_path=data/'db'/'app.db')
    import shutil as _s
    b = tmp_path/'b'; _s.copytree(backup,b)
    manifest = json.loads((b/'backup_manifest.json').read_text(encoding='utf-8'))
    manifest['files'].append({'path':'../evil.txt','size':1,'sha256':'0'*64})
    (b/'backup_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    errs = verify_backup_dir(b)
    assert any('unsafe path' in e.lower() or 'path' in e.lower() for e in errs)


def test_restore_refuses_damaged_backup_and_keeps_original(tmp_path: Path):
    data = tmp_path/'data'; backups=tmp_path/'backups'; pre=tmp_path/'pre'
    (data/'db').mkdir(parents=True)
    migrate_db(data/'db'/'app.db', data_dir=data, backups_dir=backups)
    _seed_storage(data, data/'db'/'app.db')
    before = _snapshot(data, data/'db'/'app.db')
    backup = backup_data_dir(data, backups, label='t', db_path=data/'db'/'app.db')
    import shutil as _s
    bad = tmp_path/'bad'; _s.copytree(backup,bad)
    next((bad/'notes').rglob('*.md')).unlink()
    with pytest.raises(Exception):
        restore_backup(bad, data, pre)
    after = _snapshot(data, data/'db'/'app.db')
    assert after == before


def test_restore_refuses_when_app_instance_active(tmp_path: Path):
    data = tmp_path/'data'; backups=tmp_path/'backups'; pre=tmp_path/'pre'
    (data/'db').mkdir(parents=True)
    migrate_db(data/'db'/'app.db', data_dir=data, backups_dir=backups)
    backup = backup_data_dir(data, backups, label='t', db_path=data/'db'/'app.db')
    lock = acquire_instance_lock(data, timeout_seconds=1)
    try:
        with pytest.raises(StorageLockedError):
            restore_backup(backup, data, pre, timeout_seconds=0.2)
    finally:
        lock.close()


def test_restore_dry_run_not_supported_but_verify_works_without_restore(tmp_path: Path):
    data = tmp_path/'data'; backups=tmp_path/'backups'
    (data/'db').mkdir(parents=True)
    migrate_db(data/'db'/'app.db', data_dir=data, backups_dir=backups)
    backup = backup_data_dir(data, backups, label='t', db_path=data/'db'/'app.db')
    # verify is standalone
    assert verify_backup_dir(backup) == []
    # no restore performed; data unchanged
    assert (data/'db'/'app.db').exists()
