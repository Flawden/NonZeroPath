from __future__ import annotations

import sqlite3
from typing import Any

# Generic entity registry used by search, links, export and navigation.
# Keys are stable machine names; labels are Russian and shown in the UI.
ENTITY_TABLES: dict[str, str] = {
    "direction": "directions",
    "program": "programs",
    "module": "modules",
    "lesson": "lessons",
    "project": "projects",
    "note": "notes",
    "journal": "journal_entries",
    "achievement": "achievements",
    "skill": "skills",
    "artifact": "artifacts",
    "tag": "tags",
    "self_check": "self_checks",
    "difficulty": "difficulties",
}

ENTITY_LABELS: dict[str, str] = {
    "direction": "Направление",
    "program": "Программа",
    "module": "Модуль",
    "lesson": "Урок",
    "project": "Проект",
    "note": "Мысль или заметка",
    "journal": "Запись дневника",
    "achievement": "Достижение",
    "skill": "Навык",
    "artifact": "Вложение",
    "tag": "Тег",
    "self_check": "Самопроверка",
    "difficulty": "Трудность",
}

# Text fields indexed by local search, in priority order.
ENTITY_TEXT_FIELDS: dict[str, tuple[str, ...]] = {
    "direction": ("title", "summary", "description"),
    "program": ("title", "summary", "goal", "alias"),
    "module": ("title", "summary"),
    "lesson": ("title", "summary", "body_markdown", "meta_json"),
    "project": ("title", "goal", "hypothesis"),
    "note": ("title", "body_markdown"),
    "journal": ("title", "body_markdown", "mood", "energy", "entry_date"),
    "achievement": ("title", "fact"),
    "skill": ("name", "description"),
    "artifact": ("original_name", "description", "mime_type", "sha256", "relative_path"),
    "tag": ("name",),
    "self_check": ("question", "answer", "notes"),
    "difficulty": ("description", "impact"),
}

DATE_FIELDS: dict[str, str] = {
    "journal": "entry_date",
    "achievement": "achieved_at",
    "note": "updated_at",
    "project": "updated_at",
    "lesson": "updated_at",
    "artifact": "created_at",
    "self_check": "created_at",
    "difficulty": "created_at",
}

STATUS_FIELDS: dict[str, str] = {
    "direction": "status",
    "program": "status",
    "module": "status",
    "lesson": "status",
    "project": "status",
    "note": "status",
    "journal": "status",
    "achievement": "status",
    "artifact": "status",
    "difficulty": "status",
}

# Entity types whose rows are user-owned personal data.
PERSONAL_ENTITY_TYPES: set[str] = {
    "project",
    "note",
    "journal",
    "achievement",
    "artifact",
    "self_check",
    "difficulty",
}
# Backward-compatible alias used by ownership-scoping helpers.
PERSONAL_TABLES = PERSONAL_ENTITY_TYPES


def known_type(entity_type: str) -> bool:
    return entity_type in ENTITY_TABLES


def entity_label(entity_type: str) -> str:
    return ENTITY_LABELS.get(entity_type, entity_type)


def get_entity(conn: sqlite3.Connection, entity_type: str, row_id: int) -> dict[str, Any] | None:
    table = ENTITY_TABLES.get(entity_type)
    if table is None:
        return None
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
    return dict(row) if row else None


def list_entities(conn: sqlite3.Connection, entity_type: str, limit: int = 500) -> list[dict[str, Any]]:
    table = ENTITY_TABLES.get(entity_type)
    if table is None:
        return []
    order = "title, id" if entity_type in {"direction", "program", "module", "lesson", "project", "skill", "achievement"} else "id DESC"
    rows = conn.execute(f"SELECT * FROM {table} ORDER BY {order} LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def entity_title(entity_type: str, row: dict[str, Any]) -> str:
    for key in ("title", "name", "question", "original_name", "description"):
        value = row.get(key)
        if value:
            return str(value)[:180]
    return f"{entity_label(entity_type)} #{row.get('id', '?')}"


def entity_url(entity_type: str, row: dict[str, Any]) -> str:
    row_id = row.get("id")
    if entity_type == "direction":
        return f"/academy#direction-{row_id}"
    if entity_type == "program":
        external_id = row.get("external_id")
        return f"/academy/programs/{external_id}" if external_id else f"/academy#program-{row_id}"
    if entity_type == "module":
        return f"/academy#module-{row_id}"
    if entity_type == "lesson":
        return f"/academy/lessons/{row_id}"
    if entity_type == "project":
        return f"/lab/projects/{row_id}/edit"
    if entity_type == "note":
        return f"/lab/notes/{row_id}/edit"
    if entity_type == "journal":
        return f"/journal/{row_id}/edit"
    if entity_type == "achievement":
        return f"/achievements#achievement-{row_id}"
    if entity_type == "skill":
        return f"/profile#skill-{row_id}"
    if entity_type == "artifact":
        return f"/artifacts/{row_id}"
    if entity_type == "tag":
        return f"/search?tag={row.get('name', '')}"
    if entity_type == "self_check":
        return f"/academy/lessons/{row.get('lesson_id')}#self-checks" if row.get("lesson_id") else "/search"
    if entity_type == "difficulty":
        return f"/profile#difficulty-{row_id}"
    return "/search"


def direction_id_for(
    conn: sqlite3.Connection,
    entity_type: str,
    row: dict[str, Any],
    _seen: set[tuple[str, int]] | None = None,
) -> int | None:
    """Best-effort direction resolution for global filtering."""
    row_id = row.get("id")
    if row_id is None:
        return None
    seen = _seen or set()
    key = (entity_type, int(row_id))
    if key in seen:
        return None
    seen.add(key)

    if entity_type == "direction":
        return int(row_id)
    if row.get("direction_id"):
        return int(row["direction_id"])
    if entity_type == "lesson":
        found = conn.execute(
            """SELECT p.direction_id FROM modules m
               JOIN programs p ON p.id = m.program_id
               WHERE m.id = ?""",
            (row["module_id"],),
        ).fetchone()
        return int(found["direction_id"]) if found and found["direction_id"] else None
    if entity_type == "module":
        found = conn.execute("SELECT direction_id FROM programs WHERE id = ?", (row["program_id"],)).fetchone()
        return int(found["direction_id"]) if found and found["direction_id"] else None

    for linked_type, linked_id in (("lesson", row.get("lesson_id")), ("project", row.get("project_id"))):
        if linked_id:
            linked = get_entity(conn, linked_type, int(linked_id))
            if linked:
                resolved = direction_id_for(conn, linked_type, linked, seen)
                if resolved:
                    return resolved

    found = conn.execute(
        """SELECT target_id FROM entity_links
           WHERE source_type = ? AND source_id = ? AND target_type = 'direction'
           LIMIT 1""",
        (entity_type, row_id),
    ).fetchone()
    if found:
        return int(found["target_id"])
    found = conn.execute(
        """SELECT source_id FROM entity_links
           WHERE target_type = ? AND target_id = ? AND source_type = 'direction'
           LIMIT 1""",
        (entity_type, row_id),
    ).fetchone()
    return int(found["source_id"]) if found else None
