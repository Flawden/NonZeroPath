from __future__ import annotations

import sqlite3
from pathlib import Path

from app.storage.migrations import migrate_db, get_current_version, SCHEMA_VERSION
from app.storage.db import db_session
from app.services.auth_service import (
    AuthError,
    authenticate_user,
    bootstrap_owner,
    create_session,
    create_user,
    get_session_user,
    hash_password,
    normalize_email,
    revoke_all_user_sessions,
    revoke_session,
    verify_password,
)


def _db(tmp_path: Path) -> Path:
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    (data / 'backups').mkdir(parents=True)
    migrate_db(db, data_dir=data, backups_dir=data / 'backups')
    return db


def test_migration_v7_creates_auth_tables_and_settings(tmp_path: Path):
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert get_current_version(conn) == SCHEMA_VERSION
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'users', 'auth_sessions', 'app_settings'} <= tables
    settings = {r['key']: r['value'] for r in conn.execute("SELECT key,value FROM app_settings WHERE key IN ('registration_enabled','course_access_default')")}
    assert settings['registration_enabled'] == '0'
    assert settings['course_access_default'] == 'all'
    user_cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    assert 'email_verified_at' in user_cols  # reserved for future email verification (not enforced in MVP)
    for table in ['projects','notes','journal_entries','achievements','lesson_progress','profiles','learning_preferences','entity_links','entity_tags','artifacts']:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        assert 'user_id' in cols, table
    conn.close()


def test_password_hash_and_verify():
    payload = hash_password('correct horse battery staple')
    assert payload['password_algo'] == 'pbkdf2_sha256'
    assert payload['password_hash'] != 'correct horse battery staple'
    assert verify_password('correct horse battery staple', **payload)
    assert not verify_password('wrong-password', **payload)


def test_bootstrap_owner_and_session_lifecycle(tmp_path: Path):
    db = _db(tmp_path)
    with db_session(db) as conn:
        owner_id = bootstrap_owner(conn, email='Owner@Example.com', password='owner-password-123', display_name='Владелец')
        assert owner_id > 0
        row = conn.execute('SELECT email, role, is_active FROM users WHERE id=?', (owner_id,)).fetchone()
        assert row['email'] == 'owner@example.com'
        assert row['role'] == 'owner'
        assert row['is_active'] == 1
        user = authenticate_user(conn, email='owner@example.com', password='owner-password-123')
        assert user.id == owner_id
        token = create_session(conn, user_id=owner_id)
        session_user = get_session_user(conn, token)
        assert session_user is not None
        assert session_user.email == 'owner@example.com'
        revoke_session(conn, token)
        assert get_session_user(conn, token) is None

    # second bootstrap fails
    with db_session(db) as conn:
        try:
            bootstrap_owner(conn, email='other@example.com', password='owner-password-123')
        except AuthError:
            pass
        else:
            raise AssertionError('second bootstrap must fail')


def test_create_user_duplicate_email_and_revoke_all_sessions(tmp_path: Path):
    db = _db(tmp_path)
    with db_session(db) as conn:
        uid = create_user(conn, email='user@example.com', password='password-12345', display_name='User')
        t1 = create_session(conn, user_id=uid)
        t2 = create_session(conn, user_id=uid)
        assert get_session_user(conn, t1) is not None
        assert get_session_user(conn, t2) is not None
        revoke_all_user_sessions(conn, uid)
        assert get_session_user(conn, t1) is None
        assert get_session_user(conn, t2) is None
        try:
            create_user(conn, email='USER@example.com', password='password-12345', display_name='User2')
        except AuthError:
            pass
        else:
            raise AssertionError('duplicate email must fail')


def test_manage_cli_bootstrap_and_password_reset(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / 'data'
    monkeypatch.setenv('NZP_DATA_DIR', str(data_dir))
    monkeypatch.setenv('NZP_HOST', '127.0.0.1')
    monkeypatch.setenv('NZP_PORT', '8000')
    monkeypatch.setenv('NZP_LOG_LEVEL', 'WARNING')
    from app.config import get_settings
    get_settings.cache_clear()
    from app.manage import main

    monkeypatch.setenv('NZP_OWNER_PW', 'owner-password-123')
    rc = main(['bootstrap-owner', '--email', 'owner@example.com', '--display-name', 'Owner', '--password-env', 'NZP_OWNER_PW'])
    assert rc == 0

    settings = get_settings()
    db = settings.db_path
    assert db.exists()
    with db_session(db) as conn:
        row = conn.execute("SELECT id, email, role FROM users WHERE role='owner'").fetchone()
        assert row['email'] == 'owner@example.com'
        owner_id = int(row['id'])
        from app.services.auth_service import create_session, get_session_user
        token = create_session(conn, user_id=owner_id)
        assert get_session_user(conn, token) is not None

    monkeypatch.setenv('NZP_OWNER_PW2', 'new-owner-password-456')
    rc = main(['reset-password', '--email', 'owner@example.com', '--password-env', 'NZP_OWNER_PW2'])
    assert rc == 0

    with db_session(db) as conn:
        from app.services.auth_service import authenticate_user, get_session_user
        assert authenticate_user(conn, email='owner@example.com', password='new-owner-password-456').id == owner_id
        # old session revoked
        assert get_session_user(conn, token) is None
        # wrong password fails
        try:
            authenticate_user(conn, email='owner@example.com', password='owner-password-123')
        except AuthError:
            pass
        else:
            raise AssertionError('old password must fail')
