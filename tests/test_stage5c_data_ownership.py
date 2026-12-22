from __future__ import annotations

import sqlite3
from pathlib import Path

from app.storage.migrations import migrate_db


def _mk_db(tmp_path: Path):
    data = tmp_path / 'data'
    db = data / 'db' / 'app.db'
    (data / 'db').mkdir(parents=True)
    (data / 'backups').mkdir(parents=True)
    (data / 'notes').mkdir(parents=True)
    (data / 'journal').mkdir(parents=True)
    migrate_db(db, data_dir=data, backups_dir=data / 'backups')
    return data, db


def test_bootstrap_binds_legacy_personal_rows_to_owner(tmp_path: Path):
    data, db = _mk_db(tmp_path)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row

    # Legacy/local single-user rows (no users yet, user_id NULL)
    conn.execute("INSERT INTO projects(title,status) VALUES ('P1','active')")
    conn.execute("INSERT INTO notes(title,body_markdown,file_path,source,revision) VALUES ('N1','body','notes/n1.md','manual',1)")
    conn.execute("INSERT INTO journal_entries(entry_date,title,body_markdown,file_path,revision) VALUES ('2026-01-01','J1','body','journal/j1.md',1)")
    conn.execute("INSERT INTO achievements(title,fact,status) VALUES ('A1','fact','confirmed')")
    conn.execute("INSERT INTO difficulties(context_type,description,status) VALUES ('lesson','desc','open')")
    conn.execute("INSERT OR IGNORE INTO profiles(id, display_name) VALUES (1,'Local')")
    conn.execute("INSERT OR IGNORE INTO learning_preferences(id) VALUES (1)")
    conn.commit()

    from app.services.auth_service import bootstrap_owner
    owner_id = bootstrap_owner(conn, email='owner@example.com', password='owner-password-123', display_name='Owner')
    conn.commit()

    for table in ['projects','notes','journal_entries','achievements','difficulties','profiles','learning_preferences']:
        rows = conn.execute(f"SELECT user_id FROM {table}").fetchall()
        assert rows, table
        assert all(int(r['user_id']) == owner_id for r in rows), table

    # settings owner_user_id is set
    row = conn.execute("SELECT value FROM app_settings WHERE key='owner_user_id'").fetchone()
    assert row and row['value'] == str(owner_id)
    conn.close()
