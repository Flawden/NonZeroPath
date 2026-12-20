from __future__ import annotations
import sqlite3
from typing import Any

ALLOWED_TABLES = {
    "profiles","directions","programs","modules","lessons","projects",
    "achievements","notes","journal_entries","skills","profile_skill_levels",
    "self_checks","difficulties","learning_preferences","tags","artifacts",
    "lesson_progress","content_sync_log","note_tags","journal_tags",
    "entity_links","entity_tags","app_settings","import_batches",
}

def _check_table(table: str) -> str:
    if table not in ALLOWED_TABLES:
        raise ValueError(f"Unsupported table: {table}")
    return table

def list_rows(conn: sqlite3.Connection, table: str, *, where: str = "", params: tuple = (), order: str = "id DESC", limit: int = 500) -> list[dict[str, Any]]:
    t = _check_table(table)
    sql = f"SELECT * FROM {t}"
    if where:
        sql += f" WHERE {where}"
    if order:
        sql += f" ORDER BY {order}"
    sql += " LIMIT ?"
    return [dict(r) for r in conn.execute(sql, (*params, limit)).fetchall()]

def get_row(conn: sqlite3.Connection, table: str, row_id: int) -> dict[str, Any] | None:
    t = _check_table(table)
    r = conn.execute(f"SELECT * FROM {t} WHERE id = ?", (row_id,)).fetchone()
    return dict(r) if r else None

def insert_row(conn: sqlite3.Connection, table: str, data: dict[str, Any]) -> int:
    t = _check_table(table)
    cols = list(data.keys())
    if not cols:
        raise ValueError("No data")
    placeholders = ",".join(["?"] * len(cols))
    col_sql = ",".join(cols)
    cur = conn.execute(f"INSERT INTO {t} ({col_sql}) VALUES ({placeholders})", tuple(data[c] for c in cols))
    return int(cur.lastrowid)

def update_row(conn: sqlite3.Connection, table: str, row_id: int, data: dict[str, Any]) -> None:
    t = _check_table(table)
    cols = list(data.keys())
    if not cols:
        return
    set_sql = ",".join([f"{c} = ?" for c in cols])
    conn.execute(f"UPDATE {t} SET {set_sql}, updated_at = datetime('now') WHERE id = ?" if _has_updated_at(t) else f"UPDATE {t} SET {set_sql} WHERE id = ?", (*[data[c] for c in cols], row_id))

def _has_updated_at(table: str) -> bool:
    # tables with updated_at
    return table in {"profiles","directions","programs","lessons","projects","notes","journal_entries","learning_preferences","profile_skill_levels","artifacts"}

def delete_row(conn: sqlite3.Connection, table: str, row_id: int) -> None:
    t = _check_table(table)
    conn.execute(f"DELETE FROM {t} WHERE id = ?", (row_id,))

def count(conn: sqlite3.Connection, table: str, where: str = "", params: tuple = ()) -> int:
    t = _check_table(table)
    sql = f"SELECT COUNT(*) AS c FROM {t}"
    if where:
        sql += f" WHERE {where}"
    row = conn.execute(sql, params).fetchone()
    return int(row["c"] if row else 0)
