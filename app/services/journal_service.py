from __future__ import annotations

import uuid
from datetime import date
from dataclasses import dataclass
from pathlib import Path

from app.storage.db import db_session
from app.storage.files import atomic_write_text, safe_resolve_under, _checked_root
from app.storage.locks import storage_lock
from app.storage.recovery import (
    prepare_journal_file_op,
    finalize_recovery_op,
    _maybe_crash,
    assert_not_recovery_blocked,
)


@dataclass
class JournalResult:
    id: int
    file_path: str


def _slugify(text: str, max_len: int = 40) -> str:
    import re
    s = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ_\-]+", "-", (text or "entry").strip().lower()).strip("-")
    return (s[:max_len] or "entry").strip("-")


def create_journal_entry(*, db_path: Path, data_dir: Path, journal_dir: Path, entry_date: str, title: str, body_markdown: str, mood: str = "", energy: str = "", project_id: int | None = None, lesson_id: int | None = None, user_id: int | None = None) -> JournalResult:
    if date.fromisoformat(entry_date).isoformat() != entry_date:
        raise ValueError("Invalid journal date")
    data_dir = _checked_root(data_dir); journal_dir = safe_resolve_under(data_dir, journal_dir); journal_dir.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex[:10]
    fname = f"{entry_date}-{_slugify(title or 'entry')}-{token}.md"
    file_path = journal_dir / fname
    safe_resolve_under(data_dir / "journal", file_path)
    rel = file_path.resolve().relative_to(data_dir).as_posix()
    with storage_lock(data_dir):
        assert_not_recovery_blocked(data_dir)
        _maybe_crash("before_marker")
        op = prepare_journal_file_op(
            data_dir=data_dir,
            entry_id=None,
            operation="create",
            target_rel_path=rel,
            expected_revision=None,
            old_content=None,
            new_content=body_markdown,
        )
        _maybe_crash("after_marker")
        atomic_write_text(file_path, body_markdown)
        _maybe_crash("after_file_write")
        try:
            with db_session(db_path, immediate=True) as conn:
                cur = conn.execute(
                    """INSERT INTO journal_entries(user_id,entry_date,title,body_markdown,file_path,mood,energy,project_id,lesson_id,revision)
                         VALUES (?,?,?,?,?,?,?,?,?,1)""",
                    (user_id, entry_date, title, body_markdown, rel, mood, energy, project_id, lesson_id),
                )
                jid = int(cur.lastrowid)
            _maybe_crash("after_db_commit")
        except Exception:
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
        finalize_recovery_op(op)
        _maybe_crash("after_finalize")
    return JournalResult(id=jid, file_path=rel)


class JournalConflictError(RuntimeError):
    def __init__(self, entry_id: int, expected_revision: int | None, actual_revision: int | None):
        super().__init__("Journal entry was modified by another operation")
        self.entry_id = entry_id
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


def update_journal_entry(*, db_path: Path, data_dir: Path, entry_id: int, entry_date: str, title: str, body_markdown: str, mood: str = "", energy: str = "", project_id: int | None = None, expected_revision: object = None, user_id: int | None = ...) -> JournalResult:
    if date.fromisoformat(entry_date).isoformat() != entry_date:
        raise ValueError("Invalid journal date")
    data_dir = _checked_root(data_dir)
    expected = _parse_expected_revision(expected_revision)
    if expected_revision is not None and str(expected_revision).strip() != "" and expected is None:
        expected = -1
    with storage_lock(data_dir):
        assert_not_recovery_blocked(data_dir)
        with db_session(db_path) as conn:
            if user_id is ...:
                row = conn.execute("SELECT * FROM journal_entries WHERE id=?", (entry_id,)).fetchone()
            elif user_id is None:
                row = conn.execute("SELECT * FROM journal_entries WHERE id=? AND user_id IS NULL", (entry_id,)).fetchone()
            else:
                row = conn.execute("SELECT * FROM journal_entries WHERE id=? AND user_id=?", (entry_id, int(user_id))).fetchone()
        if row is None:
            raise KeyError("Journal entry not found")
        actual_revision = int(row["revision"] or 0) if "revision" in row.keys() else 0
        if expected is None or expected != actual_revision:
            raise JournalConflictError(entry_id, expected, actual_revision)
        raw = Path(row["file_path"])
        file_path = raw if raw.is_absolute() else (data_dir / raw)
        file_path = safe_resolve_under(data_dir / "journal", file_path)
        if file_path.parent != data_dir / "journal" or file_path.suffix.lower() != ".md":
            raise ValueError("Invalid journal file path")
        rel = file_path.resolve().relative_to(data_dir).as_posix()
        previous = file_path.read_text(encoding="utf-8") if file_path.exists() else (row["body_markdown"] or "")
        _maybe_crash("before_marker")
        op = prepare_journal_file_op(
            data_dir=data_dir,
            entry_id=entry_id,
            operation="update",
            target_rel_path=rel,
            expected_revision=expected,
            old_content=previous,
            new_content=body_markdown,
        )
        _maybe_crash("after_marker")
        # Version checked before any file write; marker prepared.
        atomic_write_text(file_path, body_markdown)
        _maybe_crash("after_file_write")
        try:
            with db_session(db_path, immediate=True) as conn:
                if user_id is ...:
                    cur = conn.execute(
                        """UPDATE journal_entries SET entry_date=?, title=?, body_markdown=?, mood=?, energy=?, project_id=?, updated_at=datetime('now'), revision=revision+1 WHERE id=? AND revision=?""",
                        (entry_date, title, body_markdown, mood, energy, project_id, entry_id, expected),
                    )
                    fresh = conn.execute("SELECT revision FROM journal_entries WHERE id=?", (entry_id,)).fetchone()
                elif user_id is None:
                    cur = conn.execute(
                        """UPDATE journal_entries SET entry_date=?, title=?, body_markdown=?, mood=?, energy=?, project_id=?, updated_at=datetime('now'), revision=revision+1 WHERE id=? AND revision=? AND user_id IS NULL""",
                        (entry_date, title, body_markdown, mood, energy, project_id, entry_id, expected),
                    )
                    fresh = conn.execute("SELECT revision FROM journal_entries WHERE id=? AND user_id IS NULL", (entry_id,)).fetchone()
                else:
                    cur = conn.execute(
                        """UPDATE journal_entries SET entry_date=?, title=?, body_markdown=?, mood=?, energy=?, project_id=?, updated_at=datetime('now'), revision=revision+1 WHERE id=? AND revision=? AND user_id=?""",
                        (entry_date, title, body_markdown, mood, energy, project_id, entry_id, expected, int(user_id)),
                    )
                    fresh = conn.execute("SELECT revision FROM journal_entries WHERE id=? AND user_id=?", (entry_id, int(user_id))).fetchone()
                if cur.rowcount != 1:
                    raise JournalConflictError(entry_id, expected, int(fresh["revision"]) if fresh else None)
            _maybe_crash("after_db_commit")
        except Exception:
            try:
                atomic_write_text(file_path, previous)
            except Exception:
                pass
            try:
                finalize_recovery_op(op)
            except Exception:
                pass
            raise
        finalize_recovery_op(op)
        _maybe_crash("after_finalize")
    return JournalResult(id=entry_id, file_path=rel)
