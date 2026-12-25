from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services.auth_service import bootstrap_owner, create_user, set_setting
from app.services.content_service import review_hash
from app.storage.db import db_session
from tests.test_stage3 import configure_env, lesson_id, SOURCE_CONTENT

OLD_LESSON = "lesson-ts-l0-01"
SECRET_A = "ALPHA_SECRET_TOKEN_9481"
SECRET_TAG_A = "ALPHA-TEG-9481"


def _bootstrap_two_users(tmp_path: Path, monkeypatch, content_root: Path | None = None):
    configure_env(tmp_path, monkeypatch, content_root)
    from app.config import get_settings
    from app.main import create_app

    settings = get_settings()
    app = create_app()
    with TestClient(app):
        pass
    with db_session(settings.db_path, immediate=True) as conn:
        owner_id = bootstrap_owner(
            conn, email="owner@example.com", password="owner-password-123", display_name="Owner"
        )
        user_b_id = create_user(
            conn, email="userb@example.com", password="userb-password-123", display_name="User B"
        )
    return app, settings, owner_id, user_b_id


@pytest.fixture
def two_users(tmp_path: Path, monkeypatch):
    return _bootstrap_two_users(tmp_path, monkeypatch)


def _login(app, email: str, password: str) -> TestClient:
    c = TestClient(app)
    c.get("/auth/login")
    token = c.cookies.get("nzp_csrf", "")
    r = c.post(
        "/auth/login",
        data={"email": email, "password": password, "next": "/"},
        headers={"X-NZP-CSRF": token, "Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    assert c.cookies.get("nzp_session")
    return c


def _hdr(c: TestClient) -> dict[str, str]:
    return {"X-NZP-CSRF": c.cookies.get("nzp_csrf", ""), "Origin": "http://testserver"}


def _create_owner_personal_data(c: TestClient, settings, lid: int) -> dict[str, int]:
    h = _hdr(c)

    def post(path: str, data: dict):
        r = c.post(path, data=data, headers=h, follow_redirects=False)
        assert r.status_code == 303, (path, r.status_code, r.text[:400])
        return r

    post("/profile/save", {"display_name": "Owner Profile", "goals": SECRET_A + " profile"})
    post("/profile/preferences", {"prefers_visual": "1", "notes": SECRET_A + " preferences"})
    post("/profile/skills/add", {"name": "AlphaSkill", "level": "3"})
    post("/profile/difficulties/add", {"description": SECRET_A + " difficulty", "context_type": "general"})

    post("/lab/projects/save", {"title": "AlphaProject", "goal": SECRET_A + " project", "status": "active"})
    with db_session(settings.db_path) as conn:
        project_id = int(conn.execute("SELECT id FROM projects WHERE title='AlphaProject'").fetchone()[0])
        diff_id = int(conn.execute("SELECT id FROM difficulties WHERE description LIKE ?", (f"%{SECRET_A}%",)).fetchone()[0])

    post("/lab/projects/" + str(project_id) + "/note", {"title": "AlphaNote", "body_markdown": SECRET_A + " note"})
    with db_session(settings.db_path) as conn:
        note_id = int(conn.execute("SELECT id FROM notes WHERE title='AlphaNote'").fetchone()[0])

    post(
        "/journal/save",
        {"entry_date": "2026-01-15", "title": "AlphaJournal", "body_markdown": SECRET_A + " journal"},
    )
    with db_session(settings.db_path) as conn:
        journal_id = int(conn.execute("SELECT id FROM journal_entries WHERE title='AlphaJournal'").fetchone()[0])

    post("/achievements/save", {"title": "AlphaAchievement", "fact": SECRET_A + " achievement"})
    with db_session(settings.db_path) as conn:
        achievement_id = int(conn.execute("SELECT id FROM achievements WHERE title='AlphaAchievement'").fetchone()[0])

    post(f"/academy/lessons/{lid}/progress", {"action": "known"})
    post(f"/academy/lessons/{lid}/task-result", {"result": "pass", "response_text": SECRET_A + " task"})
    post(f"/academy/lessons/{lid}/note", {"title": "AlphaLessonNote", "body_markdown": SECRET_A + " lesson note"})
    post(f"/academy/lessons/{lid}/achievement", {"title": "AlphaLessonAch", "fact": SECRET_A + " lesson fact"})
    post(f"/academy/lessons/{lid}/self-check", {"question": "Q?", "answer": SECRET_A + " selfcheck"})

    post(f"/search/item/lesson/{lid}/tag", {"name": SECRET_TAG_A, "action": "add"})
    post(f"/search/item/lesson/{lid}/link", {"target_kind": "note", "target_id": str(note_id), "note": SECRET_A + " link"})

    up = c.post(
        "/artifacts/upload",
        data={"description": SECRET_A + " attachment", "target_kind": "note", "target_id": str(note_id)},
        files={"file": ("alpha.txt", (SECRET_A + " attachment bytes").encode("utf-8"), "text/plain")},
        headers=h,
        follow_redirects=False,
    )
    assert up.status_code == 303, up.text[:400]
    with db_session(settings.db_path) as conn:
        artifact_id = int(conn.execute("SELECT id FROM artifacts ORDER BY id DESC LIMIT 1").fetchone()[0])
        link_id = int(
            conn.execute(
                "SELECT id FROM entity_links WHERE relation='attachment' AND target_id=?", (artifact_id,)
            ).fetchone()[0]
        )

    return {
        "project": project_id,
        "note": note_id,
        "journal": journal_id,
        "achievement": achievement_id,
        "difficulty": diff_id,
        "artifact": artifact_id,
        "link": link_id,
    }


def test_two_users_have_full_personal_data_isolation(two_users):
    app, settings, owner_id, user_b_id = two_users
    lid = lesson_id(settings.db_path, OLD_LESSON)

    a = _login(app, "owner@example.com", "owner-password-123")
    ids = _create_owner_personal_data(a, settings, lid)
    with db_session(settings.db_path) as conn:
        assert all(
            conn.execute(f"SELECT user_id FROM {table} WHERE id=?", (ident,)).fetchone()[0] == owner_id
            for table, ident in [
                ("projects", ids["project"]),
                ("notes", ids["note"]),
                ("journal_entries", ids["journal"]),
                ("achievements", ids["achievement"]),
                ("difficulties", ids["difficulty"]),
                ("artifacts", ids["artifact"]),
            ]
        )

    b = _login(app, "userb@example.com", "userb-password-123")
    hb = _hdr(b)

    # Personal pages and details must not reveal owner's data.
    for path in (
        "/",
        "/profile",
        "/lab",
        "/journal",
        "/achievements",
        "/artifacts",
        "/academy",
        f"/academy/lessons/{lid}",
    ):
        r = b.get(path, follow_redirects=False)
        assert r.status_code == 200, (path, r.status_code)
        assert SECRET_A not in r.text, f"Leak of owner personal data on {path}"

    # Personal edit pages redirect on cross-user access instead of rendering data.
    for path in (
        f"/lab/projects/{ids['project']}/edit",
        f"/lab/notes/{ids['note']}/edit",
        f"/journal/{ids['journal']}/edit",
    ):
        r = b.get(path, follow_redirects=False)
        assert r.status_code in (303, 404), (path, r.status_code)
        assert SECRET_A not in r.text

    # Artifact download and search queries must not cross owner boundary.
    assert b.get(f"/artifacts/{ids['artifact']}/download").status_code == 404
    assert "Найдено: 0" in b.post("/search", data={"q": SECRET_A, "kind": "all"}, headers=hb).text
    assert "Найдено: 0" in b.post("/search", data={"q": "", "tag": SECRET_TAG_A, "kind": "all"}, headers=hb).text
    assert "Найдено: 0" in b.post("/search", data={"q": SECRET_TAG_A, "kind": "tag"}, headers=hb).text

    # Cross-user detail access is denied.
    for kind, ident in (
        ("project", ids["project"]),
        ("note", ids["note"]),
        ("journal", ids["journal"]),
        ("achievement", ids["achievement"]),
        ("artifact", ids["artifact"]),
        ("difficulty", ids["difficulty"]),
    ):
        assert b.get(f"/search/item/{kind}/{ident}").status_code == 404, (kind, ident)

    # Cross-user writes (IDOR) must not mutate owner's rows.
    assert b.post(
        "/lab/projects/save",
        data={"id": str(ids["project"]), "title": "HACKED", "status": "active"},
        headers=hb,
        follow_redirects=False,
    ).headers["location"].startswith("/lab?error=not_found")
    assert b.post(
        f"/lab/projects/{ids['project']}/archive", data={}, headers=hb, follow_redirects=False
    ).headers["location"].startswith("/lab?error=not_found")
    assert b.post(
        f"/lab/notes/{ids['note']}/save",
        data={"title": "HACKED", "body_markdown": "HACKED", "expected_revision": "1"},
        headers=hb,
        follow_redirects=False,
    ).headers["location"].startswith("/lab?error=not_found")
    assert b.post(
        f"/lab/notes/{ids['note']}/archive", data={}, headers=hb, follow_redirects=False
    ).status_code in (303, 404)
    assert b.post(
        f"/profile/difficulties/{ids['difficulty']}/resolve", data={}, headers=hb, follow_redirects=False
    ).status_code == 303
    assert b.post(
        f"/artifacts/{ids['artifact']}/status", data={"action": "archive"}, headers=hb
    ).status_code == 409
    assert b.post(
        f"/search/item/lesson/{lid}/link/{ids['link']}/remove", data={}, headers=hb
    ).status_code == 404
    assert b.post(
        f"/search/item/lesson/{lid}/attachment/{ids['link']}/detach", data={}, headers=hb
    ).status_code == 404
    assert b.post(
        f"/search/item/note/{ids['note']}/tag", data={"name": "HACK", "action": "add"}, headers=hb
    ).status_code == 400
    assert b.post(
        f"/academy/lessons/{lid}/acknowledge-update", data={"content_hash": "x"}, headers=hb
    ).status_code == 409

    with db_session(settings.db_path) as conn:
        assert conn.execute("SELECT title FROM projects WHERE id=?", (ids["project"],)).fetchone()[0] == "AlphaProject"
        assert conn.execute("SELECT title FROM notes WHERE id=?", (ids["note"],)).fetchone()[0] == "AlphaNote"
        assert conn.execute("SELECT status FROM difficulties WHERE id=?", (ids["difficulty"],)).fetchone()[0] == "open"
        assert conn.execute("SELECT status FROM artifacts WHERE id=?", (ids["artifact"],)).fetchone()[0] == "active"
        assert conn.execute("SELECT COUNT(*) FROM entity_links WHERE user_id=?", (user_b_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM entity_tags WHERE user_id=?", (user_b_id,)).fetchone()[0] == 0

    # Owner-only system routes.
    for path in ("/system/integrity", "/system/transfer", "/admin"):
        r = b.get(path, follow_redirects=False)
        assert r.status_code in (303, 403), (path, r.status_code)

    # Portable export is blocked for multi-user DB.
    from app.services.transfer_service import export_portable
    with pytest.raises(ValueError, match="multi-user"):
        export_portable(settings.data_dir)


def test_content_review_flags_are_per_user(tmp_path, monkeypatch):
    from shutil import copytree
    from app.services.content_service import sync_content

    root = tmp_path / "content"
    copytree(SOURCE_CONTENT, root)
    app, settings, _owner_id, _user_b_id = _bootstrap_two_users(tmp_path, monkeypatch, root)
    lid = lesson_id(settings.db_path, OLD_LESSON)

    a = _login(app, "owner@example.com", "owner-password-123")
    b = _login(app, "userb@example.com", "userb-password-123")
    ha, hb = _hdr(a), _hdr(b)
    assert a.post(f"/academy/lessons/{lid}/progress", data={"action": "known"}, headers=ha, follow_redirects=False).status_code == 303
    assert b.post(f"/academy/lessons/{lid}/progress", data={"action": "known"}, headers=hb, follow_redirects=False).status_code == 303

    lesson_file = root / "programs" / "temperature-stand" / "lessons" / f"{OLD_LESSON}.md"
    text = lesson_file.read_text(encoding="utf-8")
    lesson_file.write_text(text + "\nОбновление контента для проверки.\n", encoding="utf-8")
    assert sync_content(settings).ok

    with db_session(settings.db_path) as conn:
        hash_a = review_hash(conn, lid, user_id=_owner_id)
        hash_b = review_hash(conn, lid, user_id=_user_b_id)
        assert hash_a == hash_b and hash_a is not None

    assert "Материал обновлён" in a.get(f"/academy/lessons/{lid}").text
    assert "Материал обновлён" in b.get(f"/academy/lessons/{lid}").text
    assert a.post(
        f"/academy/lessons/{lid}/acknowledge-update", data={"content_hash": hash_a}, headers=ha,
        follow_redirects=False,
    ).status_code == 303
    assert "Материал обновлён" not in a.get(f"/academy/lessons/{lid}").text
    assert "Материал обновлён" in b.get(f"/academy/lessons/{lid}").text
    with db_session(settings.db_path) as conn:
        assert review_hash(conn, lid, user_id=_owner_id) is None
        assert review_hash(conn, lid, user_id=_user_b_id) == hash_b
