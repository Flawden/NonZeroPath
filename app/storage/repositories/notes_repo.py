from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Optional


@dataclass
class NoteRecord:
    id: int
    title: str
    body_markdown: str
    file_path: str
    source: str
    project_id: int | None
    lesson_id: int | None


def insert_note(
    conn: sqlite3.Connection,
    *,
    title: str,
    body_markdown: str,
    file_path: str,
    source: str = "manual",
    project_id: Optional[int] = None,
    lesson_id: Optional[int] = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO notes(title, body_markdown, file_path, source, project_id, lesson_id)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (title, body_markdown, file_path, source, project_id, lesson_id),
    )
    return int(cur.lastrowid)


def get_note(conn: sqlite3.Connection, note_id: int) -> NoteRecord | None:
    row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
    if not row:
        return None
    return NoteRecord(
        id=int(row["id"]),
        title=row["title"],
        body_markdown=row["body_markdown"],
        file_path=row["file_path"],
        source=row["source"],
        project_id=row["project_id"],
        lesson_id=row["lesson_id"],
    )


def list_notes(conn: sqlite3.Connection) -> list[NoteRecord]:
    rows = conn.execute("SELECT * FROM notes ORDER BY id").fetchall()
    return [
        NoteRecord(
            id=int(r["id"]),
            title=r["title"],
            body_markdown=r["body_markdown"],
            file_path=r["file_path"],
            source=r["source"],
            project_id=r["project_id"],
            lesson_id=r["lesson_id"],
        )
        for r in rows
    ]
