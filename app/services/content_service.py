from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import markdown

from app.config import Settings
from app.domain.curriculum import (
    ContentLoadError,
    Curriculum,
    DirectionDef,
    LessonDef,
    ModuleDef,
    ProgramDef,
    load_curriculum,
)
from app.storage.db import db_session
from app.storage.locks import storage_lock

SOURCE = "markdown"

TABLES: tuple[str, ...] = ("directions", "programs", "modules", "lessons")
TABLES_WITH_TIMESTAMP = {"directions", "programs", "lessons"}


@dataclass
class SyncResult:
    status: str
    directions: int = 0
    programs: int = 0
    modules: int = 0
    lessons: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    changes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def message(self) -> str:
        if self.ok:
            return (
                f"Загружено: направлений — {self.directions}, программ — {self.programs}, "
                f"модулей — {self.modules}, уроков — {self.lessons}. Изменений: {len(self.changes)}."
            )
        return "Учебный контент не загружен: " + "; ".join(self.errors)


def _upsert(
    conn,
    table: str,
    external_id: str,
    values: dict[str, Any],
) -> int:
    """Insert or update a content row by its stable external_id.

    Only content-owned columns are written. User-owned tables (progress, notes,
    self-checks, achievements, projects) are never touched here.
    """
    if table not in TABLES:
        raise ValueError(f"Unexpected content table: {table}")
    row = conn.execute(
        f"SELECT * FROM {table} WHERE external_id = ?",
        (external_id,),
    ).fetchone()

    columns = list(values)
    assignments = ", ".join(f"{name} = ?" for name in columns)
    params: list[Any] = [values[name] for name in columns]

    if row is None:
        insert_columns = ["external_id", "slug", "source", "content_active", *columns]
        placeholders = ", ".join("?" for _ in insert_columns)
        insert_values: list[Any] = [external_id, external_id, SOURCE, 1]
        insert_values.extend(params)
        cur = conn.execute(
            f"INSERT INTO {table} ({', '.join(insert_columns)}) VALUES ({placeholders})",
            insert_values,
        )
        return int(cur.lastrowid)

    if row["source"] != SOURCE:
        raise ValueError(f"Конфликт с ручной записью: {external_id}")
    row_id = int(row["id"])
    if row["content_active"] and all(row[name] == value for name, value in values.items()):
        return row_id
    if table in TABLES_WITH_TIMESTAMP:
        conn.execute(
            f"UPDATE {table} SET {assignments}, updated_at = datetime('now') WHERE id = ?",
            [*params, row_id],
        )
    else:
        conn.execute(
            f"UPDATE {table} SET {assignments} WHERE id = ?",
            [*params, row_id],
        )
    # Re-activate a previously deactivated file without deleting its history.
    conn.execute(f"UPDATE {table} SET content_active = 1 WHERE id = ?", (row_id,))
    return row_id


def _sync_direction(conn, item: DirectionDef) -> int:
    return _upsert(
        conn,
        "directions",
        item.external_id,
        {
            "title": item.title,
            "description": item.description,
            "summary": item.summary,
            "sort_order": item.sort_order,
            "status": item.status,
        },
    )


def _sync_program(conn, item: ProgramDef, direction_ids: dict[str, int]) -> int:
    values: dict[str, Any] = {
        "title": item.title,
        "goal": item.summary or item.title,
        "summary": item.summary,
        "alias": item.alias,
        "level": item.level,
        "status": item.status,
        "sort_order": item.sort_order,
        "content_version": item.content_version,
        "content_hash": item.content_hash,
    }
    values["direction_id"] = direction_ids.get(item.direction_id or "")
    return _upsert(conn, "programs", item.external_id, values)


def _sync_module(conn, item: ModuleDef, program_id: int) -> int:
    return _upsert(
        conn,
        "modules",
        item.external_id,
        {
            "program_id": program_id,
            "title": item.title,
            "position": item.position,
            "summary": item.summary,
            "status": item.status,
        },
    )


def _program_slug(source_path: str) -> str:
    parts = Path(source_path).parts
    # source_path looks like "programs/<folder>/lessons/<file>.md".
    return parts[1] if len(parts) >= 4 and parts[0] == "programs" else ""


def _lesson_meta(item: LessonDef, program_slug: str) -> str:
    return json.dumps(
        {
            "level": item.level,
            "optional": item.optional,
            "prerequisites": item.prerequisites,
            "next_steps": item.next_steps,
            "difficulty": item.difficulty,
            "links": item.links,
            "illustrations": item.illustrations,
            "source_path": item.source_path,
            "program_slug": program_slug,
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def _sync_lesson(conn, item: LessonDef, module_id: int) -> int:
    program_slug = _program_slug(item.source_path)
    previous = conn.execute("SELECT id, content_hash, body_markdown, lesson_type, meta_json FROM lessons WHERE external_id=?", (item.external_id,)).fetchone()
    lesson_id = _upsert(
        conn,
        "lessons",
        item.external_id,
        {
            "module_id": module_id,
            "title": item.title,
            "lesson_type": item.lesson_type,
            "status": item.status,
            "position": item.position,
            "summary": item.summary,
            "content_path": item.source_path,
            "content_hash": item.content_hash,
            "content_version": item.content_version,
            "meta_json": _lesson_meta(item, program_slug),
            "body_markdown": item.body,
        },
    )
    # Create empty progress for new lessons. Existing progress is never modified.
    conn.execute(
        "INSERT OR IGNORE INTO lesson_progress(lesson_id, user_id, status) VALUES (?, NULL, 'not_started')",
        (lesson_id,),
    )
    if previous and previous["content_hash"] and previous["content_hash"] != item.content_hash:
        # Conservative review hint: even metadata-only edits may warrant review.
        # Review flags are per-user personal state: changing shared content must never
        # mark or clear another user's review queue.
        active_users = {None}
        for row in conn.execute(
            """
            SELECT DISTINCT user_id FROM lesson_progress
            WHERE lesson_id=? AND (status != 'not_started' OR last_viewed_at IS NOT NULL
                OR user_notes IS NOT NULL OR completed_at IS NOT NULL
                OR is_known=1 OR is_unclear=1 OR is_skipped=1 OR is_paused=1)
            """,
            (lesson_id,),
        ):
            active_users.add(row["user_id"])
        for table in ("notes", "self_checks", "achievements"):
            for row in conn.execute(f"SELECT DISTINCT user_id FROM {table} WHERE lesson_id=?", (lesson_id,)):
                active_users.add(row["user_id"])
        for uid in active_users:
            _put_setting(conn, review_key(lesson_id, uid), item.content_hash)
    return lesson_id


def _deactivate_missing(conn, seen: dict[str, set[str]]) -> int:
    changed = 0
    for table, external_ids in seen.items():
        rows = conn.execute(
            f"SELECT id, external_id FROM {table} WHERE source = ? AND content_active = 1",
            (SOURCE,),
        ).fetchall()
        for row in rows:
            if row["external_id"] not in external_ids:
                conn.execute(
                    f"UPDATE {table} SET content_active = 0 WHERE id = ?",
                    (row["id"],),
                )
                changed += 1
    return changed


def _put_setting(conn, key, value):
    conn.execute("INSERT INTO app_settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')", (key, value))


def review_key(lesson_id: int, user_id: int | None | object = ...) -> str:
    """Per-user content review key. Legacy key is kept for local anonymous mode."""
    if user_id is ... or user_id is None:
        return f"content.review.{int(lesson_id)}"
    return f"content.review.u{int(user_id)}.{int(lesson_id)}"


def review_hash(conn, lesson_id, *, user_id: int | None | object = ...):
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (review_key(lesson_id, user_id),)).fetchone()
    return row[0] if row else None


def review_lesson_ids(conn, user_id: int | None | object = ...) -> set[int]:
    if user_id is ... or user_id is None:
        pattern, prefix = "content.review.%", "content.review."
    else:
        prefix = f"content.review.u{int(user_id)}."
        pattern = prefix + "%"
    return {
        int(key[len(prefix):])
        for (key,) in conn.execute("SELECT key FROM app_settings WHERE key LIKE ?", (pattern,))
        if key[len(prefix):].isdigit()
    }


def _content_index(curriculum):
    return {
        "directions": {d.external_id for d in curriculum.directions},
        "programs": {p.external_id for p in curriculum.programs},
        "modules": {m.external_id for p in curriculum.programs for m in p.modules},
        "lessons": {l.external_id for p in curriculum.programs for l in p.lessons},
    }


def _apply_id_migrations(conn, curriculum, seen):
    incoming = set().union(*seen.values())
    changes = []
    retired = {row[0].removeprefix("content.id-retired."): json.loads(row[1]) for row in conn.execute("SELECT key,value FROM app_settings WHERE key LIKE 'content.id-retired.%'")}
    if incoming.intersection(retired):
        raise ValueError("Повторное использование выведенного идентификатора запрещено")
    for mapping in curriculum.id_migrations:
        table, old, new = (mapping[k] for k in ("table", "old", "new"))
        if old in incoming or new not in seen[table]:
            raise ValueError(f"Неверное сопоставление {old} → {new}: старый ID должен отсутствовать, новый присутствовать")
        if old in retired:
            if retired[old] != mapping:
                raise ValueError(f"Сопоставление {old} уже зафиксировано иначе")
            continue
        old_row = conn.execute(f"SELECT id,source FROM {table} WHERE external_id=?", (old,)).fetchone()
        if not old_row or old_row["source"] != SOURCE:
            raise ValueError(f"Исходный ID {old} не найден среди Markdown-записей")
        for other in TABLES:
            if conn.execute(f"SELECT 1 FROM {other} WHERE external_id=?", (new,)).fetchone():
                raise ValueError(f"Новый ID {new} уже занят")
        conn.execute(f"UPDATE {table} SET external_id=?,slug=? WHERE id=?", (new,new,old_row["id"]))
        _put_setting(conn, f"content.id-retired.{old}", json.dumps(mapping, sort_keys=True))
        changes.append({"kind":"rename", **mapping, "id":old_row["id"]})
    return changes


def _snapshot(conn):
    return {table: {row["id"]: dict(row) for row in conn.execute(f"SELECT * FROM {table} WHERE source=?", (SOURCE,))} for table in TABLES}


def sync_curriculum(conn, curriculum: Curriculum) -> SyncResult:
    """Apply validated file content to SQLite without touching user progress."""
    curriculum.raise_if_invalid()
    if not conn.in_transaction:
        raise ValueError("Синхронизация требует активной транзакции")
    before = _snapshot(conn)
    seen = _content_index(curriculum)
    changes = _apply_id_migrations(conn, curriculum, seen)
    for table in TABLES:
        for other in TABLES:
            if other != table and any(row[0] in seen[table] for row in conn.execute(f"SELECT external_id FROM {other} WHERE external_id IS NOT NULL")):
                raise ValueError("ID уже принадлежит материалу другого типа")
    # Detect an accidental ID replacement in the same lesson file. No guessing
    # based on title/similarity, and no transfer to an unrelated new lesson.
    existing_paths = conn.execute("SELECT external_id,content_path FROM lessons WHERE source=? AND content_active=1 AND content_path IS NOT NULL", (SOURCE,)).fetchall()
    for program in curriculum.programs:
        for lesson in program.lessons:
            for row in existing_paths:
                if row["content_path"].replace("\\", "/") == lesson.source_path.replace("\\", "/") and row["external_id"] != lesson.external_id and row["external_id"] not in seen["lessons"]:
                    raise ValueError(f"ID урока изменён без сопоставления: {row['external_id']} → {lesson.external_id}")

    direction_ids: dict[str, int] = {}
    for item in curriculum.directions:
        direction_ids[item.external_id] = _sync_direction(conn, item)

    program_ids: dict[str, int] = {}
    for item in curriculum.programs:
        program_ids[item.external_id] = _sync_program(conn, item, direction_ids)

    module_ids: dict[str, int] = {}
    for program in curriculum.programs:
        program_id = program_ids[program.external_id]
        for item in program.modules:
            module_ids[item.external_id] = _sync_module(conn, item, program_id)

    for program in curriculum.programs:
        for item in program.lessons:
            _sync_lesson(conn, item, module_ids[item.module_id])

    _deactivate_missing(
        conn,
        {
            "directions": {d.external_id for d in curriculum.directions},
            "programs": {p.external_id for p in curriculum.programs},
            "modules": {m.external_id for p in curriculum.programs for m in p.modules},
            "lessons": {l.external_id for p in curriculum.programs for l in p.lessons},
        },
    )

    after = _snapshot(conn)
    warnings = list(curriculum.warnings)
    for table in TABLES:
        for row_id, row in after[table].items():
            old = before[table].get(row_id)
            if old == row:
                continue
            kind = "added" if old is None else "removed" if old["content_active"] and not row["content_active"] else "reactivated" if not old["content_active"] and row["content_active"] else "updated"
            changes.append({"kind":kind,"table":table,"external_id":row["external_id"],"id":row_id,"old_hash":old.get("content_hash") if old else None,"new_hash":row.get("content_hash"),"old_version":old.get("content_version") if old else None,"new_version":row.get("content_version")})
            if kind == "removed":
                warnings.append(f"Материал {row['external_id']} снят с программы; история сохранена. При смене ID используйте явное сопоставление.")
    return SyncResult(
        status="ok",
        directions=len(curriculum.directions),
        programs=len(curriculum.programs),
        modules=sum(len(p.modules) for p in curriculum.programs),
        lessons=sum(len(p.lessons) for p in curriculum.programs),
        warnings=warnings,
        changes=changes,
    )


def _record_sync(conn, result):
    report = {"message":result.message, "changes":result.changes,"warnings":result.warnings}
    conn.execute("INSERT INTO content_sync_log(source,status,message) VALUES (?,?,?)", (SOURCE,result.status,json.dumps(report, ensure_ascii=False)))


def sync_content(settings: Settings) -> SyncResult:
    """Validate and apply one curriculum snapshot under the storage lock."""
    from app.storage.recovery import assert_not_recovery_blocked, recovery_root
    from app.storage.files import restore_state_file_for_data_dir
    try:
        with storage_lock(settings.data_dir):
            assert_not_recovery_blocked(settings.data_dir)
            if restore_state_file_for_data_dir(settings.data_dir).exists():
                raise ValueError("Восстановление хранилища не завершено")
            root = recovery_root(settings.data_dir)
            if root.exists() and any(p.name != "quarantine" for p in root.iterdir()):
                raise ValueError("Есть незавершённые операции восстановления")
            curriculum = load_curriculum(Path(settings.content_dir))
            if not curriculum.ok:
                result = SyncResult(status="error", errors=list(curriculum.errors), warnings=list(curriculum.warnings))
                with db_session(settings.db_path, immediate=True) as conn:
                    _record_sync(conn, result)
                return result
            try:
                with db_session(settings.db_path, immediate=True) as conn:
                    result = sync_curriculum(conn, curriculum)
                    _record_sync(conn, result)
                return result
            except Exception as exc:
                result = SyncResult(status="error", errors=[f"Не удалось применить учебный контент: {exc}"])
                with db_session(settings.db_path, immediate=True) as conn:
                    _record_sync(conn, result)
                return result
    except Exception as exc:
        return SyncResult(status="error", errors=[f"Синхронизация остановлена: {exc}"])


def last_sync_status(settings: Settings) -> dict[str, Any] | None:
    try:
        with db_session(settings.db_path) as conn:
            row = conn.execute(
                "SELECT synced_at, status, message FROM content_sync_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        status = dict(row)
        try:
            detail = json.loads(status["message"])
            if isinstance(detail, dict) and "message" in detail:
                status["message"] = detail["message"]
                status["report"] = detail
        except (TypeError, ValueError):
            pass  # Legacy plain-text log.
        return status
    except Exception:
        return None


def lesson_meta(lesson_row: Any) -> dict[str, Any]:
    raw = lesson_row["meta_json"] if "meta_json" in lesson_row.keys() else None
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def program_folder(lesson_row: Any) -> str:
    meta = lesson_meta(lesson_row)
    if meta.get("program_slug"):
        from app.storage.files import _is_safe_backup_relpath
        folder = str(meta["program_slug"])
        return folder if _is_safe_backup_relpath(folder) and "/" not in folder else ""
    raw = lesson_row["content_path"] if "content_path" in lesson_row.keys() else ""
    if not raw:
        return ""
    parts = Path(raw).parts
    return parts[1] if len(parts) >= 4 and parts[0] == "programs" else ""


def asset_url(lesson_row: Any, relative_path: str) -> str:
    folder = program_folder(lesson_row)
    if not folder:
        return ""
    from app.storage.files import _is_safe_backup_relpath
    if not _is_safe_backup_relpath(folder) or "/" in folder or not _is_safe_backup_relpath(relative_path):
        return ""
    clean = relative_path
    # Reject traversal segments defensively.
    parts = [p for p in clean.split("/") if p not in {"", "."}]
    if any(p == ".." for p in parts):
        return ""
    from urllib.parse import quote
    safe = "/".join(quote(p, safe="._-() ") for p in parts)
    return f"/content/{folder}/{safe}"


def render_markdown(text: str, lesson_row: Any | None = None) -> str:
    """Render trusted local lesson Markdown and sanitize the resulting HTML."""
    if not text:
        return ""
    from app.services.safe_markdown import render_markdown_safe

    prefix = ""
    if lesson_row is not None:
        folder = program_folder(lesson_row)
        if folder:
            prefix = f"/content/{folder}/"
    return render_markdown_safe(text, trusted_local_prefix=prefix)


def questions_from_markdown(body: str) -> list[str]:
    from app.domain.curriculum import parse_sections

    section = parse_sections(body).get("questions", "")
    questions: list[str] = []
    for line in section.splitlines():
        cleaned = re.sub(r"^\s*\d+[\.\)]\s*", "", line).strip()
        if cleaned:
            questions.append(cleaned)
    return questions
