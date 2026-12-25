from __future__ import annotations

"""Сервис связей между сущностями (entity_links).

Связи используются для локальной навигации, поиска контекста и экспорта.
Сервис не знает про UI и не формирует HTML.
"""

import sqlite3
from typing import Any

from app.domain import entities


def _clean_text(value: str | None, *, limit: int, default: str = "") -> str:
    """Нормализует текст: обрезает пробелы и ограничивает длину."""
    text = (value or "").replace("\x00", "").strip()
    if not text:
        return default
    return text[:limit]


def _normalize_relation(relation: str | None) -> str:
    rel = _clean_text(relation, limit=60, default="related")
    # relation хранится как короткий машинно-читаемый/человекочитаемый ключ.
    return rel or "related"


def _normalize_note(note: str | None) -> str:
    return _clean_text(note, limit=1000, default="")


def _require_known_type(entity_type: str) -> str:
    etype = (entity_type or "").strip()
    if not entities.known_type(etype):
        raise ValueError(f"Неизвестный тип сущности: {entity_type!r}")
    return etype


def _owner_clause(entity_type: str, user_id: int | None | object = ...):
    if user_id is ...:
        return "", []
    etype = _require_known_type(entity_type)
    if etype not in entities.PERSONAL_TABLES:
        return "", []
    if user_id is None:
        return "user_id IS NULL", []
    return "user_id = ?", [int(user_id)]


def _get_owned_entity(conn: sqlite3.Connection, entity_type: str, entity_id: int, *, user_id: int | None | object = ...):
    etype = _require_known_type(entity_type)
    owner_sql, owner_params = _owner_clause(etype, user_id)
    if owner_sql:
        row = conn.execute(
            f"SELECT * FROM {entities.ENTITY_TABLES[etype]} WHERE id=? AND {owner_sql}",
            (entity_id, *owner_params),
        ).fetchone()
        return dict(row) if row else None
    return entities.get_entity(conn, etype, entity_id)


def validate_endpoint(conn: sqlite3.Connection, entity_type: str, entity_id: int, *, user_id: int | None | object = ...) -> bool:
    """Проверяет, что тип сущности известен и запись существует (с учётом владельца при необходимости)."""
    etype = (entity_type or "").strip()
    if not entities.known_type(etype):
        return False
    if not isinstance(entity_id, int) or entity_id <= 0:
        return False
    return _get_owned_entity(conn, etype, entity_id, user_id=user_id) is not None


def _require_endpoint(conn: sqlite3.Connection, entity_type: str, entity_id: int, *, user_id: int | None | object = ...) -> str:
    etype = _require_known_type(entity_type)
    if not isinstance(entity_id, int) or entity_id <= 0:
        raise ValueError("Идентификатор сущности должен быть положительным целым числом")
    if _get_owned_entity(conn, etype, entity_id, user_id=user_id) is None:
        label = entities.entity_label(etype)
        raise ValueError(f"Сущность не найдена: {label} #{entity_id}")
    return etype


def add_link(
    conn: sqlite3.Connection,
    source_type: str,
    source_id: int,
    target_type: str,
    target_id: int,
    relation: str = "related",
    note: str = "",
    *,
    user_id: int | None | object = ...,
) -> int:
    """Создаёт связь между двумя сущностями.

    Если такая связь уже существует (с учётом relation), возвращает её id.
    Возвращает id существующей или новой записи.
    """
    source_type = _require_endpoint(conn, source_type, source_id, user_id=user_id)
    target_type = _require_endpoint(conn, target_type, target_id, user_id=user_id)
    relation = _normalize_relation(relation)
    note = _normalize_note(note)
    owner = None if user_id is ... else user_id

    if user_id is ...:
        owner_sql, owner_params = "", []
    elif user_id is None:
        owner_sql, owner_params = "user_id IS NULL", []
    else:
        owner_sql, owner_params = "user_id = ?", [int(user_id)]
    owner_part = f" AND {owner_sql}" if owner_sql else ""
    existing = conn.execute(
        f"""
        SELECT id FROM entity_links
        WHERE source_type = ? AND source_id = ?
          AND target_type = ? AND target_id = ?
          AND relation = ?{owner_part}
        """,
        (source_type, source_id, target_type, target_id, relation, *owner_params),
    ).fetchone()
    if existing:
        return int(existing["id"])

    try:
        cur = conn.execute(
            """
            INSERT INTO entity_links(source_type, source_id, target_type, target_id, relation, note, user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (source_type, source_id, target_type, target_id, relation, note, owner),
        )
        return int(cur.lastrowid)
    except sqlite3.IntegrityError:
        # Гонка/дубликат: возвращаем существующий id.
        row = conn.execute(
            f"""
            SELECT id FROM entity_links
            WHERE source_type = ? AND source_id = ?
              AND target_type = ? AND target_id = ?
              AND relation = ?{owner_part}
            """,
            (source_type, source_id, target_type, target_id, relation, *owner_params),
        ).fetchone()
        if row is None:
            raise
        return int(row["id"])


def remove_link(conn: sqlite3.Connection, link_id: int, *, user_id: int | None | object = ...) -> None:
    """Удаляет связь по id. Отсутствующая связь не считается ошибкой."""
    if not isinstance(link_id, int) or link_id <= 0:
        raise ValueError("Идентификатор связи должен быть положительным целым числом")
    # entity_links is personal data for every user.
    if user_id is ...:
        conn.execute("DELETE FROM entity_links WHERE id = ?", (link_id,))
    elif user_id is None:
        conn.execute("DELETE FROM entity_links WHERE id = ? AND user_id IS NULL", (link_id,))
    else:
        conn.execute("DELETE FROM entity_links WHERE id = ? AND user_id = ?", (link_id, int(user_id)))


def _link_item(
    conn: sqlite3.Connection,
    *,
    link_row: sqlite3.Row | dict[str, Any],
    entity_type: str,
    entity_id: int,
    direction: str,
    user_id: int | None | object = ...,
) -> dict[str, Any] | None:
    row = _get_owned_entity(conn, entity_type, entity_id, user_id=user_id)
    if row is None:
        # Битая или чужая ссылка не должна ломать страницу; пропускаем.
        return None
    return {
        "id": int(link_row["id"]),
        "relation": str(link_row["relation"] or "related"),
        "note": str(link_row["note"] or ""),
        "entity_type": entity_type,
        "entity_id": int(entity_id),
        "title": entities.entity_title(entity_type, row),
        "url": entities.entity_url(entity_type, row),
        "label": entities.entity_label(entity_type),
        "direction": direction,
    }


def links_for(
    conn: sqlite3.Connection,
    entity_type: str,
    entity_id: int,
    direction: str = "both",
    *,
    user_id: int | None | object = ...,
) -> list[dict[str, Any]]:
    """Возвращает связи сущности.

    direction: 'out' (исходящие), 'in' (входящие), 'both' (оба направления).
    Каждый элемент содержит: id, relation, note, entity_type, entity_id, title, url, label, direction.
    """
    entity_type = _require_known_type(entity_type)
    if not isinstance(entity_id, int) or entity_id <= 0:
        raise ValueError("Идентификатор сущности должен быть положительным целым числом")
    if direction not in {"out", "in", "both"}:
        raise ValueError("direction должен быть одним из: 'out', 'in', 'both'")

    items: list[dict[str, Any]] = []

    if direction in {"out", "both"}:
        owner_sql, owner_params = ("user_id IS NULL", []) if user_id is None else (("user_id = ?", [int(user_id)]) if user_id is not ... else ("", []))
        owner_part = f" AND {owner_sql}" if owner_sql else ""
        rows = conn.execute(
            f"""
            SELECT id, source_type, source_id, target_type, target_id, relation, note, created_at
            FROM entity_links
            WHERE source_type = ? AND source_id = ?{owner_part}
            ORDER BY created_at DESC, id DESC
            """,
            (entity_type, entity_id, *owner_params),
        ).fetchall()
        for r in rows:
            item = _link_item(
                conn,
                link_row=r,
                entity_type=str(r["target_type"]),
                entity_id=int(r["target_id"]),
                direction="out",
                user_id=user_id,
            )
            if item is not None:
                items.append(item)

    if direction in {"in", "both"}:
        owner_sql, owner_params = ("user_id IS NULL", []) if user_id is None else (("user_id = ?", [int(user_id)]) if user_id is not ... else ("", []))
        owner_part = f" AND {owner_sql}" if owner_sql else ""
        rows = conn.execute(
            f"""
            SELECT id, source_type, source_id, target_type, target_id, relation, note, created_at
            FROM entity_links
            WHERE target_type = ? AND target_id = ?{owner_part}
            ORDER BY created_at DESC, id DESC
            """,
            (entity_type, entity_id, *owner_params),
        ).fetchall()
        for r in rows:
            item = _link_item(
                conn,
                link_row=r,
                entity_type=str(r["source_type"]),
                entity_id=int(r["source_id"]),
                direction="in",
                user_id=user_id,
            )
            if item is not None:
                items.append(item)

    # Для both сохраняем детерминированный порядок: out уже по дате, in по дате; затем стабильная сортировка.
    items.sort(key=lambda x: (0 if x["direction"] == "out" else 1, -int(x["id"])))
    return items


def related_for(
    conn: sqlite3.Connection,
    entity_type: str,
    entity_id: int,
    limit: int = 200,
    *,
    user_id: int | None | object = ...,
) -> list[dict[str, Any]]:
    """Возвращает связанные сущности в обоих направлениях (удобный алиас для UI/контекста)."""
    if not isinstance(limit, int) or limit <= 0:
        return []
    items = links_for(conn, entity_type, entity_id, direction="both", user_id=user_id)
    return items[:limit]
