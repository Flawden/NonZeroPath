from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.storage.db import db_session
from app.storage.files import atomic_write_text, safe_resolve_under, _checked_root
from app.storage.locks import storage_lock
from app.storage.recovery import (
    prepare_note_file_op,
    finalize_recovery_op,
    _maybe_crash,
    assert_not_recovery_blocked,
)
from app.storage.repositories.notes_repo import insert_note, get_note


@dataclass
class CreateNoteResult:
    id: int
    file_path: str


_slug_re = re.compile(r"[^a-zA-Z0-9а-яА-ЯёЁ_\-]+")


def _slugify(text: str, max_len: int = 40) -> str:
    s = _slug_re.sub("-", text.strip().lower()).strip("-")
    return (s[:max_len] or "note").strip("-")


def create_note_consistent(
    *,
    db_path: Path,
    data_dir: Path,
    notes_dir: Path,
    title: str,
    body_markdown: str,
    source: str = "manual",
    project_id: int | None = None,
    lesson_id: int | None = None,
    user_id: int | None = None,
) -> CreateNoteResult:
    """Create a markdown note and its DB metadata with consistency safeguards.

    Recovery-journaled: marker+payloads are persisted before first user-data change.
    """
    data_dir = _checked_root(data_dir)
    notes_dir = safe_resolve_under(data_dir, notes_dir)
    notes_dir.mkdir(parents=True, exist_ok=True)

    token = uuid.uuid4().hex[:12]
    fname = f"{_slugify(title)}-{token}.md"
    file_path = notes_dir / fname
    safe_resolve_under(data_dir / "notes", file_path)
    rel_path = file_path.resolve().relative_to(data_dir).as_posix()

    with storage_lock(data_dir):
        assert_not_recovery_blocked(data_dir)
        _maybe_crash("before_marker")
        op = prepare_note_file_op(
            data_dir=data_dir,
            note_id=None,
            operation="create",
            target_rel_path=rel_path,
            expected_revision=None,
            old_content=None,
            new_content=body_markdown,
        )
        _maybe_crash("after_marker")
        # First user-data change: create target markdown file.
        atomic_write_text(file_path, body_markdown)
        _maybe_crash("after_file_write")
        try:
            with db_session(db_path, immediate=True) as conn:
                cur = conn.execute(
                    """
                    INSERT INTO notes (user_id, title, body_markdown, file_path, source, project_id, lesson_id, revision)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (user_id, title, body_markdown, rel_path, source, project_id, lesson_id),
                )
                note_id = int(cur.lastrowid)
            _maybe_crash("after_db_commit")
        except Exception:
            # Normal exception rollback (not crash): remove file if created and cleanup marker.
            try:
                if file_path.exists():
                    file_path.unlink()
            except OSError:
                pass
            try:
                finalize_recovery_op(op)
            except Exception:
                pass
            raise
        # success
        finalize_recovery_op(op)
        _maybe_crash("after_finalize")

    return CreateNoteResult(id=note_id, file_path=rel_path)


def read_note(*, db_path: Path, note_id: int):
    with db_session(db_path) as conn:
        return get_note(conn, note_id)


class NoteConflictError(RuntimeError):
    def __init__(self, note_id: int, expected_revision: int | None, actual_revision: int | None):
        super().__init__("Note was modified by another operation")
        self.note_id = note_id
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision


def _parse_expected_revision(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if not s:
        return None
    if not s.isdigit():
        return None
    return int(s)


def update_note_consistent(
    *,
    db_path: Path,
    data_dir: Path,
    note_id: int,
    title: str,
    body_markdown: str,
    expected_revision: object = None,
    user_id: int | None = ...,
) -> CreateNoteResult:
    """Safely update an existing markdown note.

    Protected by cross-process storage lock. Version is checked BEFORE any file write.
    Recovery-journaled before first user-data change.
    """
    data_dir = _checked_root(data_dir)
    expected = _parse_expected_revision(expected_revision)
    if expected_revision is not None and str(expected_revision).strip() != "" and expected is None:
        # invalid non-integer revision -> conflict-style rejection (no overwrite)
        expected = -1
    with storage_lock(data_dir):
        assert_not_recovery_blocked(data_dir)
        with db_session(db_path) as conn:
            if user_id is ...:
                row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
            elif user_id is None:
                row = conn.execute("SELECT * FROM notes WHERE id = ? AND user_id IS NULL", (note_id,)).fetchone()
            else:
                row = conn.execute("SELECT * FROM notes WHERE id = ? AND user_id = ?", (note_id, int(user_id))).fetchone()
        if row is None:
            raise KeyError(f"Note {note_id} not found")
        actual_revision = int(row["revision"] or 0) if "revision" in row.keys() else 0
        if expected is None or expected != actual_revision:
            raise NoteConflictError(note_id, expected, actual_revision)

        raw_path = Path(row["file_path"])
        file_path = raw_path if raw_path.is_absolute() else (data_dir / raw_path)
        file_path = safe_resolve_under(data_dir / "notes", file_path)
        if file_path.parent != data_dir / "notes" or file_path.suffix.lower() != ".md":
            raise ValueError("Invalid note file path")
        rel_path = file_path.resolve().relative_to(data_dir).as_posix()

        previous_content = file_path.read_text(encoding="utf-8") if file_path.exists() else (row["body_markdown"] or "")
        _maybe_crash("before_marker")
        op = prepare_note_file_op(
            data_dir=data_dir,
            note_id=note_id,
            operation="update",
            target_rel_path=rel_path,
            expected_revision=expected,
            old_content=previous_content,
            new_content=body_markdown,
        )
        _maybe_crash("after_marker")
        # Only after version check and journal prepared: write file, then DB update guarded by revision.
        atomic_write_text(file_path, body_markdown)
        _maybe_crash("after_file_write")

        try:
            with db_session(db_path, immediate=True) as conn:
                if user_id is ...:
                    cur = conn.execute(
                        """
                        UPDATE notes
                        SET title = ?, body_markdown = ?, updated_at = datetime('now'), revision = revision + 1
                        WHERE id = ? AND revision = ?
                        """,
                        (title, body_markdown, note_id, expected),
                    )
                    fresh = conn.execute("SELECT revision FROM notes WHERE id=?", (note_id,)).fetchone()
                elif user_id is None:
                    cur = conn.execute(
                        """
                        UPDATE notes
                        SET title = ?, body_markdown = ?, updated_at = datetime('now'), revision = revision + 1
                        WHERE id = ? AND revision = ? AND user_id IS NULL
                        """,
                        (title, body_markdown, note_id, expected),
                    )
                    fresh = conn.execute("SELECT revision FROM notes WHERE id=? AND user_id IS NULL", (note_id,)).fetchone()
                else:
                    cur = conn.execute(
                        """
                        UPDATE notes
                        SET title = ?, body_markdown = ?, updated_at = datetime('now'), revision = revision + 1
                        WHERE id = ? AND revision = ? AND user_id = ?
                        """,
                        (title, body_markdown, note_id, expected, int(user_id)),
                    )
                    fresh = conn.execute("SELECT revision FROM notes WHERE id=? AND user_id=?", (note_id, int(user_id))).fetchone()
                if cur.rowcount != 1:
                    raise NoteConflictError(note_id, expected, int(fresh["revision"]) if fresh else None)
            _maybe_crash("after_db_commit")
        except Exception:
            # normal exception path (not crash): restore previous content
            try:
                atomic_write_text(file_path, previous_content)
            except Exception:
                pass
            try:
                finalize_recovery_op(op)
            except Exception:
                pass
            raise
        finalize_recovery_op(op)
        _maybe_crash("after_finalize")

    return CreateNoteResult(id=note_id, file_path=rel_path)
