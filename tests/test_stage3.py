from __future__ import annotations

import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


from contextlib import contextmanager

@contextmanager
def _authed_client(app):
    with TestClient(app) as c:
        c.get('/')
        token = c.cookies.get('nzp_csrf', '')
        c.headers.update({'Origin': 'http://testserver', 'X-NZP-CSRF': token})
        yield c

from app.config import Settings, get_settings
from app.main import create_app
from app.services.content_service import last_sync_status, sync_content
from app.services.journal_service import create_journal_entry
from app.services.notes_service import create_note_consistent
from app.storage import files
from app.storage.db import db_session
from app.storage.files import backup_data_dir, check_db_file_links
from app.storage.locks import data_lock
from app.storage.migrations import migrate_db

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_CONTENT = PROJECT_ROOT / "content"

LESSON_HEADINGS = [
    "Цель",
    "Зачем это нужно",
    "Предварительные знания",
    "Теория простыми словами",
    "Как это работает технически",
    "Практические примеры",
    "Самостоятельное задание",
    "Типичные ошибки",
    "Правила безопасности",
    "Вопросы для самопроверки",
    "Критерии реального освоения",
    "Рекомендуемый следующий шаг",
]


def make_settings(tmp_path: Path, content_root: Path | None = None) -> Settings:
    return Settings(
        NZP_DATA_DIR=tmp_path / "data",
        NZP_CONTENT_DIR=content_root or SOURCE_CONTENT,
        NZP_HOST="127.0.0.1",
        NZP_PORT="8000",
        NZP_LOG_LEVEL="WARNING",
    )


def configure_env(tmp_path: Path, monkeypatch, content_root: Path | None = None) -> Path:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("NZP_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NZP_CONTENT_DIR", str(content_root or SOURCE_CONTENT))
    monkeypatch.setenv("NZP_HOST", "127.0.0.1")
    monkeypatch.setenv("NZP_PORT", "8000")
    monkeypatch.setenv("NZP_LOG_LEVEL", "WARNING")
    get_settings.cache_clear()
    return data_dir


def lesson_id(db_path: Path, external_id: str) -> int:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT id FROM lessons WHERE external_id = ?", (external_id,)).fetchone()
    assert row is not None
    return int(row["id"])


def test_full_learning_scenario_survives_restart(tmp_path: Path, monkeypatch):
    data_dir = configure_env(tmp_path, monkeypatch)
    app = create_app()
    with _authed_client(app) as c:
        # 1. Open program and lesson.
        r = c.get("/academy")
        assert r.status_code == 200
        assert "Температурный стенд: от первой электрической цепи" in r.text
        assert "Где, блядь, дует?" in r.text
        r = c.get("/academy/programs/program-temperature-stand")
        assert r.status_code == 200
        assert "L0 — Задача, инструменты и безопасность" in r.text

        lid = lesson_id(data_dir / "db" / "app.db", "lesson-ts-l0-01")
        r = c.get(f"/academy/lessons/{lid}")
        assert r.status_code == 200
        for heading in LESSON_HEADINGS:
            assert f"<h2>{heading}</h2>" in r.text
        assert "\ufffd" not in r.text
        assert "Различайте три вещи" in r.text
        assert "наблюдение" in r.text.lower()

        # 2. Study actions: start, known, self-check, task result.
        assert c.post(f"/academy/lessons/{lid}/progress", data={"action": "start"}, follow_redirects=False).status_code == 303
        assert c.post(
            f"/academy/lessons/{lid}/self-check",
            data={"question": "Чем наблюдение отличается от предположения?", "answer": "Наблюдение проверяем измерением", "result": "pass"},
            follow_redirects=False,
        ).status_code == 303
        assert c.post(
            f"/academy/lessons/{lid}/task-result",
            data={"result": "partial", "response_text": "Записал три наблюдения", "notes": "Проверю вечером"},
            follow_redirects=False,
        ).status_code == 303

        # 3. Thought, experiment link, achievement.
        assert c.post(
            f"/academy/lessons/{lid}/note",
            data={"title": "Наблюдение у окна", "body_markdown": "У окна прохладнее, чем в центре."},
            follow_redirects=False,
        ).status_code == 303
        assert c.post(
            f"/academy/lessons/{lid}/achievement",
            data={"title": "Первое наблюдение", "fact": "Записано три наблюдения и проверяемый вопрос"},
            follow_redirects=False,
        ).status_code == 303
        r = c.get(f"/academy/experiments?focus=lesson-ts-l0-01")
        assert r.status_code == 200
        assert "Практика и эксперименты" in r.text
        assert "Мультиметр и простая цепь" in r.text

        # 4. Home offers several continuations, including resume.
        r = c.get("/")
        assert r.status_code == 200
        assert "Несколько продолжений на выбор" in r.text
        assert "Продолжить с того места" in r.text
        assert "Практическое задание" in r.text
        assert "Дневник наблюдений" in r.text

    # 5. Restart the app against the same data directory.
    get_settings.cache_clear()
    restarted = create_app()
    with _authed_client(restarted) as c:
        r = c.get(f"/academy/lessons/{lid}")
        assert r.status_code == 200
        assert "Наблюдение у окна" in r.text
        assert "Первое наблюдение" in r.text
        assert "Записал три наблюдения" in r.text
    with db_session(data_dir / "db" / "app.db") as conn:
        progress = conn.execute("SELECT status FROM lesson_progress WHERE lesson_id=?", (lid,)).fetchone()
        assert progress["status"] == "needs_review"
        assert conn.execute("SELECT COUNT(*) AS c FROM notes WHERE lesson_id=?", (lid,)).fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) AS c FROM achievements WHERE lesson_id=?", (lid,)).fetchone()["c"] == 1
    get_settings.cache_clear()


def test_content_update_and_new_lesson_preserve_progress(tmp_path: Path, monkeypatch):
    content_root = tmp_path / "content"
    shutil.copytree(SOURCE_CONTENT, content_root)
    configure_env(tmp_path, monkeypatch, content_root)
    with _authed_client(create_app()) as c:
        lid = lesson_id(get_settings().db_path, "lesson-ts-l0-01")
        assert c.post(f"/academy/lessons/{lid}/progress", data={"action": "known"}, follow_redirects=False).status_code == 303
        assert c.post(
            f"/academy/lessons/{lid}/note",
            data={"title": "До обновления", "body_markdown": "Личная заметка"},
            follow_redirects=False,
        ).status_code == 303

        lesson_file = content_root / "programs" / "temperature-stand" / "lessons" / "lesson-ts-l0-01.md"
        original = lesson_file.read_text(encoding="utf-8")
        updated = original.replace(
            'title: "Задача вместо абстрактного курса: где именно дует?"',
            'title: "Задача и наблюдение: где именно дует?"',
        ).replace("Различайте три вещи:", "Обновлённая теория. Различайте три вещи:")
        lesson_file.write_text(updated, encoding="utf-8", newline="\n")

        new_lesson = content_root / "programs" / "temperature-stand" / "lessons" / "lesson-ts-l2-04.md"
        new_lesson.write_text(
            original
            .replace("lesson-ts-l0-01", "lesson-ts-l2-04")
            .replace("module-ts-l0", "module-ts-l2")
            .replace('title: "Задача вместо абстрактного курса: где именно дует?"', 'title: "Дополнительный материал"'),
            encoding="utf-8", newline="\n",
        )

        r = c.post("/academy/sync", follow_redirects=False)
        assert r.status_code == 303
        r = c.get(f"/academy/lessons/{lid}")
        assert r.status_code == 200
        assert "Задача и наблюдение: где именно дует?" in r.text
        assert "Обновлённая теория." in r.text
        assert "До обновления" in r.text

    with db_session(get_settings().db_path) as conn:
        row = conn.execute("SELECT * FROM lesson_progress WHERE lesson_id=?", (lid,)).fetchone()
        assert row["status"] == "known"
        assert row["is_known"] == 1
        assert conn.execute("SELECT COUNT(*) AS c FROM notes WHERE lesson_id=?", (lid,)).fetchone()["c"] == 1
        new_row = conn.execute("SELECT id FROM lessons WHERE external_id='lesson-ts-l2-04'").fetchone()
        assert new_row is not None
        assert new_row["id"] != lid

    # Removing a content file deactivates it but keeps the progress row intact.
    new_lesson.unlink()
    with _authed_client(create_app()) as c:
        assert c.post("/academy/sync", follow_redirects=False).status_code == 303
    with db_session(get_settings().db_path) as conn:
        row = conn.execute("SELECT content_active FROM lessons WHERE external_id='lesson-ts-l2-04'").fetchone()
        assert row["content_active"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM lesson_progress WHERE lesson_id=?", (new_row["id"],)).fetchone()["c"] == 1
    get_settings.cache_clear()


def test_invalid_content_is_reported_without_partial_sync(tmp_path: Path):
    content_root = tmp_path / "content"
    shutil.copytree(SOURCE_CONTENT, content_root)
    settings = make_settings(tmp_path, content_root)
    settings.ensure_data_dirs()
    migrate_db(settings.db_path)

    broken = next((content_root / "programs").glob("*/lessons/*.md"))
    text = broken.read_text(encoding="utf-8")
    broken.write_text(text.replace("## Цель", "## Неизвестный раздел"), encoding="utf-8", newline="\n")

    result = sync_content(settings)
    assert not result.ok
    assert result.errors
    assert any("обязательные разделы" in e or "разделы" in e for e in result.errors)
    with db_session(settings.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM lessons").fetchone()["c"] == 0
        log = last_sync_status(settings)
    assert log is not None and log["status"] == "error"


def test_atomic_write_does_not_damage_previous_content(tmp_path: Path, monkeypatch):
    target = tmp_path / "note.md"
    target.write_text("старый текст", encoding="utf-8")
    with monkeypatch.context() as patch:
        def crash(_fd):
            raise OSError("simulated abrupt interruption")
        patch.setattr(files.os, "fsync", crash)
        with pytest.raises(OSError):
            files.atomic_write_text(target, "новый текст")
    assert target.read_text(encoding="utf-8") == "старый текст"
    files.atomic_write_text(target, "новый текст")
    assert target.read_text(encoding="utf-8") == "новый текст"


def test_backup_stays_consistent_during_concurrent_writes(tmp_path: Path):
    settings = make_settings(tmp_path)
    settings.ensure_data_dirs()
    migrate_db(settings.db_path)
    errors: list[Exception] = []

    def write(kind: str, index: int) -> None:
        try:
            for n in range(4):
                with data_lock:
                    if kind == "note":
                        create_note_consistent(
                            db_path=settings.db_path, data_dir=settings.data_dir,
                            notes_dir=settings.notes_dir,
                            title=f"Заметка {index}-{n}", body_markdown=f"текст {index}-{n}",
                            source="test",
                        )
                    else:
                        create_journal_entry(
                            db_path=settings.db_path, data_dir=settings.data_dir,
                            journal_dir=settings.journal_dir, entry_date="2026-12-15",
                            title=f"Запись {index}-{n}", body_markdown=f"наблюдение {index}-{n}",
                        )
        except Exception as exc:  # collected for assertion, not hidden
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(write, "note" if i % 2 == 0 else "journal", i) for i in range(4)]
        for _ in range(5):
            with data_lock:
                backup_dir = backup_data_dir(settings.data_dir, settings.backups_dir, label="concurrent", db_path=settings.db_path)
            backup_db = backup_dir / "db" / "app.db"
            conn = sqlite3.connect(backup_db)
            try:
                assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            finally:
                conn.close()
        for future in futures:
            future.result()

    assert errors == []
    with db_session(settings.db_path) as conn:
        issues = check_db_file_links(conn, settings.data_dir)
        assert issues == []


def test_personalization_actions_and_optional_skip(tmp_path: Path, monkeypatch):
    data_dir = configure_env(tmp_path, monkeypatch)
    with _authed_client(create_app()) as c:
        regular = lesson_id(data_dir / "db" / "app.db", "lesson-ts-l0-01")
        optional = lesson_id(data_dir / "db" / "app.db", "lesson-ts-l2-03")

        # Optional material can be skipped; required material cannot.
        r = c.post(f"/academy/lessons/{regular}/progress", data={"action": "skip"}, follow_redirects=False)
        assert r.status_code == 303 and "error=not_optional" in r.headers["location"]
        r = c.post(f"/academy/lessons/{optional}/progress", data={"action": "skip"}, follow_redirects=False)
        assert r.status_code == 303 and "error=" not in r.headers["location"]

        # Known / unclear / back to basics are all legitimate states.
        for action, expected in [
            ("known", "known"),
            ("unclear", "needs_review"),
            ("return_basics", "return_to_basics"),
            ("easier", "practice_easier"),
            ("harder", "practice_harder"),
        ]:
            r = c.post(f"/academy/lessons/{regular}/progress", data={"action": action}, follow_redirects=False)
            assert r.status_code == 303
            with db_session(data_dir / "db" / "app.db") as conn:
                row = conn.execute("SELECT * FROM lesson_progress WHERE lesson_id=?", (regular,)).fetchone()
                assert row["status"] == expected
                assert row["user_notes"], action

        # Pause is indefinite; resume returns to the same lesson without loss.
        assert c.post(f"/academy/lessons/{regular}/progress", data={"action": "pause"}, follow_redirects=False).status_code == 303
        with db_session(data_dir / "db" / "app.db") as conn:
            row = conn.execute("SELECT status, is_paused FROM lesson_progress WHERE lesson_id=?", (regular,)).fetchone()
            assert row["status"] == "paused" and row["is_paused"] == 1
        assert c.post(f"/academy/lessons/{regular}/progress", data={"action": "resume"}, follow_redirects=False).status_code == 303
        with db_session(data_dir / "db" / "app.db") as conn:
            row = conn.execute("SELECT status, is_paused FROM lesson_progress WHERE lesson_id=?", (regular,)).fetchone()
            assert row["status"] == "in_progress" and row["is_paused"] == 0

        with db_session(data_dir / "db" / "app.db") as conn:
            skipped = conn.execute("SELECT status, is_skipped FROM lesson_progress WHERE lesson_id=?", (optional,)).fetchone()
            assert skipped["status"] == "skipped" and skipped["is_skipped"] == 1
    get_settings.cache_clear()


def test_health_russian_text_is_exact_codepoints(tmp_path: Path, monkeypatch):
    configure_env(tmp_path, monkeypatch)
    with _authed_client(create_app()) as c:
        body = c.get("/health").json()
    expected = "Ненулевой путь"
    assert body["app"] == expected
    assert [ord(ch) for ch in body["app"]] == [ord(ch) for ch in expected]
    assert "\ufffd" not in body["app"]
    get_settings.cache_clear()
