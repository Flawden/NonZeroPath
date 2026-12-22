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

PERSONAL_TABLES = {
    "profiles","projects","achievements","notes","journal_entries",
    "profile_skill_levels","self_checks","difficulties","learning_preferences",
    "artifacts","lesson_progress","entity_links","entity_tags","import_batches",
}

def _check_table(table: str) -> str:
    if table not in ALLOWED_TABLES:
        raise ValueError(f"Unsupported table: {table}")
    return table

def _owner_clause(table: str, user_id: int | None | object = ..., *, alias: str = "") -> tuple[str, list[Any]]:
    """Return SQL clause and params for user ownership.

    user_id=... (Ellipsis) means "do not scope" (shared/content tables or explicit bypass).
    user_id=None means local anonymous mode (legacy rows with user_id IS NULL).
    user_id=int means authenticated user.
    """
    if user_id is ...:
        return "", []
    t = _check_table(table)
    if t not in PERSONAL_TABLES:
        return "", []
    col = f"{alias}.user_id" if alias else "user_id"
    if user_id is None:
        return f"{col} IS NULL", []
    return f"{col} = ?", [int(user_id)]

def _combine_where(where: str, owner_sql: str) -> str:
    where = (where or "").strip()
    if where and owner_sql:
        return f"({where}) AND ({owner_sql})"
    return where or owner_sql

def list_rows(
    conn: sqlite3.Connection,
    table: str,
    *,
    where: str = "",
    params: tuple = (),
    order: str = "id DESC",
    limit: int = 500,
    user_id: int | None | object = ...,
) -> list[dict[str, Any]]:
    t = _check_table(table)
    owner_sql, owner_params = _owner_clause(t, user_id)
    where2 = _combine_where(where, owner_sql)
    sql = f"SELECT * FROM {t}"
    if where2:
        sql += f" WHERE {where2}"
    if order:
        sql += f" ORDER BY {order}"
    sql += " LIMIT ?"
    return [dict(r) for r in conn.execute(sql, (*params, *owner_params, limit)).fetchall()]

def get_row(conn: sqlite3.Connection, table: str, row_id: int, *, user_id: int | None | object = ...) -> dict[str, Any] | None:
    t = _check_table(table)
    owner_sql, owner_params = _owner_clause(t, user_id)
    if owner_sql:
        r = conn.execute(f"SELECT * FROM {t} WHERE id = ? AND {owner_sql}", (row_id, *owner_params)).fetchone()
    else:
        r = conn.execute(f"SELECT * FROM {t} WHERE id = ?", (row_id,)).fetchone()
    return dict(r) if r else None

def insert_row(conn: sqlite3.Connection, table: str, data: dict[str, Any], *, user_id: int | None | object = ...) -> int:
    t = _check_table(table)
    payload = dict(data)
    if user_id is not ... and t in PERSONAL_TABLES and "user_id" not in payload:
        payload["user_id"] = user_id
    cols = list(payload.keys())
    if not cols:
        raise ValueError("No data")
    placeholders = ",".join(["?"] * len(cols))
    col_sql = ",".join(cols)
    cur = conn.execute(f"INSERT INTO {t} ({col_sql}) VALUES ({placeholders})", tuple(payload[c] for c in cols))
    return int(cur.lastrowid)

def update_row(conn: sqlite3.Connection, table: str, row_id: int, data: dict[str, Any], *, user_id: int | None | object = ...) -> None:
    t = _check_table(table)
    cols = list(data.keys())
    if not cols:
        return
    owner_sql, owner_params = _owner_clause(t, user_id)
    set_sql = ",".join([f"{c} = ?" for c in cols])
    base = f"UPDATE {t} SET {set_sql}, updated_at = datetime('now')" if _has_updated_at(t) else f"UPDATE {t} SET {set_sql}"
    if owner_sql:
        conn.execute(base + f" WHERE id = ? AND {owner_sql}", (*[data[c] for c in cols], row_id, *owner_params))
    else:
        conn.execute(base + " WHERE id = ?", (*[data[c] for c in cols], row_id))

def _has_updated_at(table: str) -> bool:
    # tables with updated_at
    return table in {"profiles","directions","programs","lessons","projects","notes","journal_entries","learning_preferences","profile_skill_levels","artifacts"}

def delete_row(conn: sqlite3.Connection, table: str, row_id: int, *, user_id: int | None | object = ...) -> None:
    t = _check_table(table)
    owner_sql, owner_params = _owner_clause(t, user_id)
    if owner_sql:
        conn.execute(f"DELETE FROM {t} WHERE id = ? AND {owner_sql}", (row_id, *owner_params))
    else:
        conn.execute(f"DELETE FROM {t} WHERE id = ?", (row_id,))

def count(conn: sqlite3.Connection, table: str, where: str = "", params: tuple = (), *, user_id: int | None | object = ...) -> int:
    t = _check_table(table)
    owner_sql, owner_params = _owner_clause(t, user_id)
    where2 = _combine_where(where, owner_sql)
    sql = f"SELECT COUNT(*) AS c FROM {t}"
    if where2:
        sql += f" WHERE {where2}"
    row = conn.execute(sql, (*params, *owner_params)).fetchone()
    return int(row["c"] if row else 0)
