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
