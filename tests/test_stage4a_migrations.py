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
from app.storage.migrations import SCHEMA_VERSION, apply_migrations, get_current_version, migrate_db, MigrationError
from app.storage.locks import storage_lock


def _make_v1_db(db_path: Path) -> None:
    # Minimal v1 schema equivalent (from migration 1) to simulate real previous DB.
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(r"""
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE profiles (id INTEGER PRIMARY KEY CHECK (id = 1), display_name TEXT NOT NULL, goals TEXT, interests TEXT, constraints_text TEXT, preferred_rhythm TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE directions (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT, status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE programs (id INTEGER PRIMARY KEY AUTOINCREMENT, direction_id INTEGER REFERENCES directions(id) ON DELETE SET NULL, title TEXT NOT NULL, goal TEXT, level TEXT, status TEXT NOT NULL DEFAULT 'planned', created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE modules (id INTEGER PRIMARY KEY AUTOINCREMENT, program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE, title TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'planned');
        CREATE TABLE lessons (id INTEGER PRIMARY KEY AUTOINCREMENT, module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE, title TEXT NOT NULL, lesson_type TEXT NOT NULL DEFAULT 'lesson', status TEXT NOT NULL DEFAULT 'planned', position INTEGER NOT NULL DEFAULT 0, content_path TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE projects (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, goal TEXT, hypothesis TEXT, status TEXT NOT NULL DEFAULT 'planned', created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE artifacts (id INTEGER PRIMARY KEY AUTOINCREMENT, relative_path TEXT NOT NULL UNIQUE, kind TEXT, size_bytes INTEGER, sha256 TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE achievements (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, fact TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'confirmed', achieved_at TEXT, project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL, lesson_id INTEGER REFERENCES lessons(id) ON DELETE SET NULL, artifact_id INTEGER REFERENCES artifacts(id) ON DELETE SET NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, body_markdown TEXT NOT NULL DEFAULT '', file_path TEXT NOT NULL UNIQUE, source TEXT NOT NULL DEFAULT 'manual', project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL, lesson_id INTEGER REFERENCES lessons(id) ON DELETE SET NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE journal_entries (id INTEGER PRIMARY KEY AUTOINCREMENT, entry_date TEXT NOT NULL, title TEXT, body_markdown TEXT NOT NULL DEFAULT '', file_path TEXT NOT NULL UNIQUE, mood TEXT, energy TEXT, project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL, lesson_id INTEGER REFERENCES lessons(id) ON DELETE SET NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE skills (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, description TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE profile_skill_levels (profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE, skill_id INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE, level INTEGER NOT NULL DEFAULT 0, evidence_note TEXT, updated_at TEXT NOT NULL DEFAULT (datetime('now')), PRIMARY KEY (profile_id, skill_id));
        CREATE TABLE self_checks (id INTEGER PRIMARY KEY AUTOINCREMENT, skill_id INTEGER REFERENCES skills(id) ON DELETE SET NULL, lesson_id INTEGER REFERENCES lessons(id) ON DELETE SET NULL, project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL, question TEXT NOT NULL, answer TEXT, result TEXT NOT NULL, notes TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE difficulties (id INTEGER PRIMARY KEY AUTOINCREMENT, context_type TEXT NOT NULL, context_id INTEGER, description TEXT NOT NULL, impact TEXT, status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL DEFAULT (datetime('now')), resolved_at TEXT);
        CREATE TABLE learning_preferences (id INTEGER PRIMARY KEY CHECK (id = 1), prefers_small_steps INTEGER NOT NULL DEFAULT 1, prefers_practice_first INTEGER NOT NULL DEFAULT 1, prefers_theory_first INTEGER NOT NULL DEFAULT 0, prefers_visual INTEGER NOT NULL DEFAULT 0, prefers_checklists INTEGER NOT NULL DEFAULT 1, notes TEXT, updated_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE tags (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE);
        CREATE TABLE note_tags (note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE, tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE, PRIMARY KEY (note_id, tag_id));
        CREATE TABLE journal_tags (journal_entry_id INTEGER NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE, tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE, PRIMARY KEY (journal_entry_id, tag_id));
        INSERT INTO schema_migrations(version) VALUES (1);
        INSERT OR IGNORE INTO profiles(id, display_name) VALUES (1, 'Пользователь');
        INSERT OR IGNORE INTO learning_preferences(id) VALUES (1);
    """)
    conn.commit()
    conn.close()


def _seed_user_data_v1(db_path: Path) -> dict:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("INSERT INTO projects(title,goal,status) VALUES ('P1','G1','active')")
    conn.execute("INSERT INTO notes(title,body_markdown,file_path,source,project_id,lesson_id) VALUES ('N1','# body','notes/n1.md','manual',1,NULL)")
    conn.execute("INSERT INTO journal_entries(entry_date,title,body_markdown,file_path,mood,energy,project_id) VALUES ('2026-12-16','J1','journal body','journal/j1.md','ok','mid',1)")
    conn.execute("INSERT INTO achievements(title,fact,status,project_id) VALUES ('A1','fact','confirmed',1)")
    conn.commit()
    conn.close()
    for rel, body in [('notes/n1.md', '# body'), ('journal/j1.md', 'journal body')]:
        target = db_path.parent.parent / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding='utf-8')
    return {'note': 'N1', 'journal': 'J1', 'project': 'P1'}


def _snapshot_user_data(db_path: Path) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    snap = {}
    for t in ['projects','notes','journal_entries','achievements','profiles']:
        rows = [dict(r) for r in conn.execute(f'SELECT * FROM {t} ORDER BY id').fetchall()]
        snap[t] = rows
    conn.close()
    return snap


def test_new_db_migration(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    applied = migrate_db(db, data_dir=data, backups_dir=data/'backups')
    assert applied == [1,2,3,4,5,6,7,8,9,10,11]
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert get_current_version(conn) == SCHEMA_VERSION
    # idempotent rerun
    conn.close()
    applied2 = migrate_db(db, data_dir=data, backups_dir=data/'backups')
    assert applied2 == []


def test_upgrade_from_v1_preserves_user_data_and_creates_backup(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    (data / 'backups').mkdir(parents=True)
    _make_v1_db(db)
    _seed_user_data_v1(db)
    before = _snapshot_user_data(db)

    applied = migrate_db(db, data_dir=data, backups_dir=data/'backups')
    assert applied == [2,3,4,5,6,7,8,9,10,11]

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert get_current_version(conn) == 11
    # revision/backfill preserved and set
    n = conn.execute('SELECT * FROM notes WHERE id=1').fetchone()
    j = conn.execute('SELECT * FROM journal_entries WHERE id=1').fetchone()
    assert n['title'] == before['notes'][0]['title']
    assert n['body_markdown'] == before['notes'][0]['body_markdown']
    assert n['file_path'] == before['notes'][0]['file_path']
    assert n['project_id'] == before['notes'][0]['project_id']
    assert int(n['revision']) == 1
    assert j['title'] == before['journal_entries'][0]['title']
    assert j['body_markdown'] == before['journal_entries'][0]['body_markdown']
    assert int(j['revision']) == 1
    assert conn.execute('SELECT COUNT(*) FROM projects').fetchone()[0] == 1
    assert conn.execute('SELECT COUNT(*) FROM achievements').fetchone()[0] == 1
    conn.close()

    # pre-migration backup created
    backups = list((data/'backups').glob('*pre-migration-v1-to-v11*'))
    assert len(backups) == 1
    manifest = json.loads((backups[0] / 'backup_manifest.json').read_text(encoding='utf-8'))
    assert manifest['label'] == 'pre-migration-v1-to-v11'


def test_migration_idempotent_rerun(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    _make_v1_db(db)
    _seed_user_data_v1(db)
    migrate_db(db, data_dir=data, backups_dir=data/'backups')
    snap1 = _snapshot_user_data(db)
    migrate_db(db, data_dir=data, backups_dir=data/'backups')
    snap2 = _snapshot_user_data(db)
    # compare user tables (timestamps/rows same)
    for t in ['projects','notes','journal_entries','achievements','profiles']:
        assert snap1[t] == snap2[t]


def test_migration_failure_rolls_back_version_and_changes(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    (data / 'backups').mkdir(parents=True)
    _make_v1_db(db)
    _seed_user_data_v1(db)
    # create a conflicting state so migration 2 fails mid-way: pre-create index name conflict by making status column missing but index exists? Easier: make notes table lack expected structure by dropping it? No, need to preserve user data check. We'll make migration fail by creating a table that conflicts with migration 5.
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE entity_links(id INTEGER PRIMARY KEY)")  # conflicts with migration 5
    conn.commit(); conn.close()

    try:
        migrate_db(db, data_dir=data, backups_dir=data/'backups')
        assert False, 'expected failure'
    except Exception:
        pass

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    # migration 2-4 should have committed? No: each migration is separate tx; 2,3,4 apply then 5 fails and rolls back 5 only.
    ver = get_current_version(conn)
    # versions 2-4 may be applied; 5 must not be recorded; 6 must not be recorded
    assert ver < 5
    assert conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='entity_links'").fetchone() is not None
    # ensure no partial v5 side-effect table like import_batches? depends where it failed; but v5 should not be recorded
    assert conn.execute("SELECT 1 FROM schema_migrations WHERE version=5").fetchone() is None
    # user data preserved
    assert conn.execute('SELECT COUNT(*) FROM notes').fetchone()[0] == 1
    assert conn.execute('SELECT COUNT(*) FROM projects').fetchone()[0] == 1
    conn.close()


def test_newer_db_version_refuses_to_start(tmp_path: Path, monkeypatch):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    migrate_db(db, data_dir=data, backups_dir=data/'backups')
    # bump schema to future
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO schema_migrations(version) VALUES (999)")
    conn.commit(); conn.close()

    monkeypatch.setenv('NZP_DATA_DIR', str(data))
    monkeypatch.setenv('NZP_HOST', '127.0.0.1')
    monkeypatch.setenv('NZP_PORT', '8000')
    monkeypatch.setenv('NZP_LOG_LEVEL', 'WARNING')
    get_settings.cache_clear()
    from app.main import create_app
    app = create_app()
    started = True
    err = None
    try:
        with TestClient(app):
            pass
    except Exception as e:
        started = False
        err = str(e)
    assert started is False
    # DB not downgraded/changed
    conn = sqlite3.connect(db)
    assert conn.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0] == 999
    conn.close()


def test_migration_refuses_when_backup_cannot_be_created(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    _make_v1_db(db)
    _seed_user_data_v1(db)
    before = _snapshot_user_data(db)
    # make backups path a file so backup creation fails
    bad_backups = data / 'backups'
    bad_backups.write_text('not a dir', encoding='utf-8')

    try:
        migrate_db(db, data_dir=data, backups_dir=bad_backups)
        assert False, 'expected'
    except MigrationError as e:
        assert 'резервную копию' in str(e).lower() or 'backup' in str(e).lower()

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert get_current_version(conn) == 1
    conn.close()
    assert _snapshot_user_data(db) == before


def test_migration_refuses_when_unfinished_recovery_exists(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    _make_v1_db(db)
    _seed_user_data_v1(db)
    before = _snapshot_user_data(db)
    # create fake pending recovery marker
    op = data / '.nzp-recovery' / 'note-op'
    op.mkdir(parents=True)
    (op / 'manifest.json').write_text('{}', encoding='utf-8')
    (op / 'new.md').write_text('x', encoding='utf-8')
    try:
        migrate_db(db, data_dir=data, backups_dir=data/'backups')
        assert False, 'expected'
    except MigrationError as e:
        assert 'recovery' in str(e).lower()
    conn = sqlite3.connect(db)
    assert get_current_version(conn) == 1
    conn.close()
    assert _snapshot_user_data(db) == before
    # marker still exists (not destroyed)
    assert (op / 'manifest.json').exists()


def test_migration_refuses_when_recovery_blocked(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    _make_v1_db(db)
    before = _seed_user_data_v1(db)
    root = data / '.nzp-recovery'
    root.mkdir(parents=True)
    (root / 'recovery-blocked.json').write_text('{"items":[{"reason":"x"}]}', encoding='utf-8')
    try:
        migrate_db(db, data_dir=data, backups_dir=data/'backups')
        assert False, 'expected'
    except MigrationError:
        pass
    conn = sqlite3.connect(db)
    assert get_current_version(conn) == 1
    conn.close()


def test_crash_during_migration_before_version_commit_is_recoverable(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    (data / 'backups').mkdir(parents=True)
    _make_v1_db(db)
    _seed_user_data_v1(db)
    before = _snapshot_user_data(db)

    # Child process: monkeypatch _apply_migration to crash after SQL but before commit by raising SystemExit after execute? Easier: run a script that opens DB, begins, applies migration 2 manually partially, then os._exit.
    code = r"""
import os, sqlite3
from pathlib import Path
db = Path(os.environ['DB'])
conn = sqlite3.connect(db)
conn.isolation_level = None
conn.execute('PRAGMA foreign_keys=ON')
conn.execute('BEGIN IMMEDIATE')
# simulate migration 2 started but not committed
try:
    conn.execute("ALTER TABLE notes ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
except Exception:
    pass
# no commit, crash hard
os._exit(99)
"""
    env = os.environ.copy(); env['DB'] = str(db)
    p = subprocess.run([sys.executable,'-c',code], env=env, capture_output=True, text=True, timeout=20)
    assert p.returncode == 99

    # DB should still be at v1, no status column committed
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert get_current_version(conn) == 1
    cols = [r[1] for r in conn.execute("PRAGMA table_info(notes)").fetchall()]
    assert 'status' not in cols
    conn.close()

    # rerun migration should succeed
    applied = migrate_db(db, data_dir=data, backups_dir=data/'backups')
    assert 2 in applied
    conn = sqlite3.connect(db)
    assert get_current_version(conn) == 11
    conn.close()
    after = _snapshot_user_data(db)
    assert after['notes'][0]['title'] == before['notes'][0]['title']
    assert after['notes'][0]['body_markdown'] == before['notes'][0]['body_markdown']


def test_crash_between_migrations_leaves_last_committed_version(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    (data / 'backups').mkdir(parents=True)
    _make_v1_db(db)
    _seed_user_data_v1(db)

    # apply only migrations 2 and 3 by calling apply_migrations on a controlled connection after faking SCHEMA? simpler: run child that migrates but exits after v3.
    code = r"""
import os, sqlite3
from pathlib import Path
db = Path(os.environ['DB'])
# use project's migrate logic partially
from app.storage.migrations import MIGRATIONS, _apply_migration, get_current_version
conn = sqlite3.connect(db)
conn.isolation_level = None
conn.row_factory = sqlite3.Row
conn.execute('PRAGMA foreign_keys=ON')
current = get_current_version(conn)
for version, sql in MIGRATIONS:
    if version <= current: continue
    conn.execute('BEGIN IMMEDIATE')
    _apply_migration(conn, version, sql)
    conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (version,))
    conn.commit()
    if version == 3:
        os._exit(99)
conn.close()
"""
    env = os.environ.copy(); env['DB'] = str(db); env['PYTHONPATH']=str(Path.cwd())
    p = subprocess.run([sys.executable,'-c',code], env=env, cwd=str(Path.cwd()), capture_output=True, text=True, timeout=30)
    assert p.returncode == 99

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert get_current_version(conn) == 3
    conn.close()

    # restart migration completes remaining
    applied = migrate_db(db, data_dir=data, backups_dir=data/'backups')
    assert applied == [4,5,6,7,8,9,10,11]
    conn = sqlite3.connect(db)
    assert get_current_version(conn) == 11
    conn.close()
def _make_db_at_version(db_path: Path, version: int) -> None:
    # Build schema progressively by applying migrations up to target version on empty DB.
    conn = sqlite3.connect(db_path)
    conn.isolation_level = None
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    from app.storage.migrations import MIGRATIONS, _apply_migration
    for v, sql in MIGRATIONS:
        if v > version:
            break
        conn.execute("BEGIN IMMEDIATE")
        _apply_migration(conn, v, sql)
        conn.commit()
    conn.close()


def _seed_min_user_data(db_path: Path, version: int) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("INSERT OR IGNORE INTO profiles(id, display_name) VALUES (1,'P')")
    conn.execute("INSERT INTO projects(title,goal,status) VALUES ('Proj','Goal','active')")
    if version >= 6:
        conn.execute("INSERT INTO notes(title,body_markdown,file_path,source,project_id,lesson_id,revision) VALUES ('N1','body','notes/n1.md','manual',1,NULL,1)")
        conn.execute("INSERT INTO journal_entries(entry_date,title,body_markdown,file_path,mood,energy,project_id,revision) VALUES ('2026-12-16','J1','jbody','journal/j1.md','','',1,1)")
    else:
        conn.execute("INSERT INTO notes(title,body_markdown,file_path,source,project_id,lesson_id) VALUES ('N1','body','notes/n1.md','manual',1,NULL)")
        conn.execute("INSERT INTO journal_entries(entry_date,title,body_markdown,file_path,mood,energy,project_id) VALUES ('2026-12-16','J1','jbody','journal/j1.md','','',1)")
    conn.commit()
    conn.close()
    for rel, body in [('notes/n1.md', 'body'), ('journal/j1.md', 'jbody')]:
        target = db_path.parent.parent / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding='utf-8')


def test_upgrade_from_all_supported_versions_preserves_data(tmp_path: Path):
    for v in range(1, SCHEMA_VERSION):
        data = tmp_path / f'data-v{v}'
        db = data / 'db' / 'app.db'
        (data / 'db').mkdir(parents=True)
        (data / 'backups').mkdir(parents=True)
        _make_db_at_version(db, v)
        _seed_min_user_data(db, v)
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        before_notes = [dict(r) for r in conn.execute('SELECT * FROM notes ORDER BY id').fetchall()]
        before_j = [dict(r) for r in conn.execute('SELECT * FROM journal_entries ORDER BY id').fetchall()]
        before_p = [dict(r) for r in conn.execute('SELECT * FROM projects ORDER BY id').fetchall()]
        conn.close()

        applied = migrate_db(db, data_dir=data, backups_dir=data/'backups')
        assert applied == list(range(v+1, SCHEMA_VERSION+1))

        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        assert get_current_version(conn) == SCHEMA_VERSION
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        after_notes = [dict(r) for r in conn.execute('SELECT * FROM notes ORDER BY id').fetchall()]
        after_j = [dict(r) for r in conn.execute('SELECT * FROM journal_entries ORDER BY id').fetchall()]
        after_p = [dict(r) for r in conn.execute('SELECT * FROM projects ORDER BY id').fetchall()]
        conn.close()

        assert len(after_notes) == 1 and len(after_j) == 1 and len(after_p) == 1
        assert after_notes[0]['title'] == before_notes[0]['title']
        assert after_notes[0]['body_markdown'] == before_notes[0]['body_markdown']
        assert after_notes[0]['file_path'] == before_notes[0]['file_path']
        assert after_notes[0]['project_id'] == before_notes[0]['project_id']
        expected_revision = int(before_notes[0].get('revision') or 0) or 1
        assert int(after_notes[0]['revision']) == expected_revision
        assert after_j[0]['title'] == before_j[0]['title']
        assert after_j[0]['body_markdown'] == before_j[0]['body_markdown']
        expected_j_revision = int(before_j[0].get('revision') or 0) or 1
        assert int(after_j[0]['revision']) == expected_j_revision
        assert after_p[0]['title'] == before_p[0]['title']


def test_migration_waits_for_storage_lock_no_concurrent_schema_change(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    _make_db_at_version(db, 1)
    _seed_min_user_data(db, 1)

    results = {}
    def run_migrate():
        try:
            results['applied'] = migrate_db(db, data_dir=data, backups_dir=data/'backups')
        except Exception as e:
            results['err'] = e

    with storage_lock(data, timeout_seconds=5):
        t = threading.Thread(target=run_migrate)
        t.start()
        time.sleep(0.3)
        assert t.is_alive(), 'migration should wait for storage lock'
        conn = sqlite3.connect(db)
        assert get_current_version(conn) == 1
        conn.close()
    t.join(timeout=30)
    assert not t.is_alive()
    assert 'err' not in results
    assert results['applied'] == [2,3,4,5,6,7,8,9,10,11]
    conn = sqlite3.connect(db)
    assert get_current_version(conn) == SCHEMA_VERSION
    conn.close()
