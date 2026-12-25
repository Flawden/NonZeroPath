from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 11


def connect(db_path: Path) -> sqlite3.Connection:
    from app.storage.files import _checked_root
    db_path = _checked_root(db_path)
    for suffix in ("-wal", "-shm", "-journal"):
        _checked_root(Path(str(db_path) + suffix))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    # FULL gives stronger durability for local personal data across power loss.
    conn.execute("PRAGMA synchronous = FULL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


@contextmanager
def db_session(db_path: Path, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
