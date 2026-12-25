from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app.web.security import ensure_csrf_token, require_csrf
from app.web.auth import require_user, current_user_id, require_owner

from app.domain.curriculum import parse_frontmatter
from app.services.content_service import (
    asset_url,
    last_sync_status,
    review_hash,
    review_key,
    review_lesson_ids,
    lesson_meta,
    program_folder,
    questions_from_markdown,
    render_markdown,
    sync_content,
)
from app.services.notes_service import create_note_consistent, update_note_consistent, NoteConflictError
from app.services.journal_service import create_journal_entry, update_journal_entry, JournalConflictError
from app.storage.db import db_session
from app.storage.files import backup_data_dir, check_db_file_links, safe_resolve_under
from app.storage.locks import storage_lock
from app.storage.repositories.crud import list_rows, get_row, insert_row, update_row, delete_row, count


def _storage_mutation(request: Request, *, timeout: float = 30.0):
    s = request.app.state.settings
    return storage_lock(s.data_dir, timeout_seconds=timeout)


def _db_write(request: Request):
    s = request.app.state.settings
    return db_session(s.db_path, immediate=True)


def _uid(request: Request) -> int | None:
    return current_user_id(request)


def _require_user_dep(request: Request):
    return require_user(request)


router = APIRouter(dependencies=[Depends(require_csrf), Depends(_require_user_dep)])
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates"))

STATUSES = ["planned", "active", "paused", "done", "archived"]
LESSON_TYPES = ["lesson", "practice", "experiment", "check", "reflection"]
RESULTS = ["unknown", "pass", "partial", "fail"]


def _s(v: Any, max_len: int = 5000) -> str:
    s = (v or "").strip()
    return s[:max_len]


def _opt_int(v: Any) -> int | None:
    s = _s(str(v) if v is not None else "")
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _ctx(request: Request, **extra):
    settings = request.app.state.settings
    current_user = getattr(request.state, "current_user", None)
    base = {
        "request": request,
        "app_name": settings.app_name,
        "page_title": extra.pop("page_title", settings.app_name),
        "statuses": STATUSES,
        "lesson_types": LESSON_TYPES,
        "results": RESULTS,
        "today": date.today().isoformat(),
        "csrf_token": ensure_csrf_token(request),
        "current_user": current_user,
    }
    base.update(extra)
    return base


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=303)


PROGRESS_LABELS = {
    "not_started": "ещё не открыт",
    "in_progress": "в процессе",
    "known": "известно",
    "needs_review": "нужно вернуться",
    "return_to_basics": "возврат к основам",
    "practice_easier": "облегчённый вариант",
    "practice_harder": "усложнённый вариант",
    "completed": "завершено",
    "skipped": "пропущено",
    "paused": "на паузе",
    "active": "активно",
    "planned": "запланировано",
    "archived": "в архиве",
}


def _progress_label(status: str | None) -> str:
    return PROGRESS_LABELS.get(status or "", status or "без статуса")


def _progress_map(conn, uid: int | None = None) -> dict[int, dict[str, Any]]:
    if uid is None:
        rows = conn.execute("SELECT * FROM lesson_progress WHERE user_id IS NULL").fetchall()
    else:
        rows = conn.execute("SELECT * FROM lesson_progress WHERE user_id = ?", (uid,)).fetchall()
    return {int(row["lesson_id"]): dict(row) for row in rows}


def _learning_lessons(conn) -> list[Any]:
    return conn.execute(
        """
        SELECT l.id, l.external_id, l.title, l.summary, l.lesson_type, l.position,
               l.content_path, l.meta_json, l.status AS lesson_status,
               m.id AS module_id, m.title AS module_title, m.position AS module_position,
               p.id AS program_id, p.title AS program_title, p.external_id AS program_external_id,
               p.alias AS program_alias, p.sort_order AS program_sort_order,
               p.status AS program_status, d.title AS direction_title
        FROM lessons l
        JOIN modules m ON m.id = l.module_id
        JOIN programs p ON p.id = m.program_id
        LEFT JOIN directions d ON d.id = p.direction_id
        WHERE l.content_active = 1 AND m.content_active = 1 AND p.content_active = 1
        ORDER BY p.sort_order, p.id, m.position, l.position, l.id
        """
    ).fetchall()


def _append_user_note(existing: str | None, addition: str) -> str:
    text = ((existing or "").rstrip() + "\n\n" + addition).strip()
    return text[:4000]


def _program_content_folder(conn, program_row) -> str:
    row = conn.execute(
        "SELECT content_path FROM lessons WHERE module_id IN "
        "(SELECT id FROM modules WHERE program_id = ?) AND content_path LIKE 'programs/%' "
        "ORDER BY id LIMIT 1",
        (program_row["id"],),
    ).fetchone()
    if row and row["content_path"]:
        parts = Path(row["content_path"]).parts
        if len(parts) >= 4 and parts[0] == "programs":
            return parts[1]
    return str(program_row.get("external_id") or "").replace("program-", "", 1)


def _program_body_html(conn, settings, program_row) -> str:
    folder = _program_content_folder(conn, program_row)
    if not folder:
        return ""
    file_path = Path(settings.content_dir) / "programs" / folder / "program.md"
    try:
        file_path = safe_resolve_under(Path(settings.content_dir), file_path)
        text = file_path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""
    _, body = parse_frontmatter(text, file_path)
    return render_markdown(body)


@router.get("/", response_class=HTMLResponse)
def home(request: Request):
    s = request.app.state.settings
    with db_session(s.db_path) as conn:
        uid = _uid(request)
        stats = {
            "directions": count(conn, "directions", "status != 'archived'"),
            "programs": count(conn, "programs", "status != 'archived'"),
            "projects_active": count(conn, "projects", "status = 'active'", user_id=uid),
            "projects_total": count(conn, "projects", "status != 'archived'", user_id=uid),
            "journal": count(conn, "journal_entries", user_id=uid),
            "achievements": count(conn, "achievements", user_id=uid),
            "notes": count(conn, "notes", user_id=uid),
            "open_difficulties": count(conn, "difficulties", "status = 'open'", user_id=uid),
        }
        active_projects = list_rows(conn, "projects", where="status IN ('active','planned')", order="updated_at DESC, id DESC", limit=5, user_id=uid)
        recent_journal = list_rows(conn, "journal_entries", order="entry_date DESC, id DESC", limit=5, user_id=uid)
        recent_achievements = list_rows(conn, "achievements", order="id DESC", limit=5, user_id=uid)
        open_difficulties = list_rows(conn, "difficulties", where="status = 'open'", order="id DESC", limit=5, user_id=uid)
        directions = list_rows(conn, "directions", where="status != 'archived'", order="sort_order, id", limit=6)
        learning_rows = _learning_lessons(conn)
        progress = _progress_map(conn, uid)

    def status_of(lesson) -> str:
        return str(progress.get(int(lesson["id"]), {}).get("status") or "not_started")

    def card(kind: str, title: str, description: str, url: str, label: str) -> dict[str, str]:
        return {"kind": kind, "title": title, "description": description, "url": url, "label": label}

    continuations: list[dict[str, str]] = []
    in_progress = [
        l for l in learning_rows
        if status_of(l) in {"in_progress", "needs_review", "return_to_basics", "practice_easier", "practice_harder"}
    ]
    if in_progress:
        l = in_progress[0]
        continuations.append(card(
            "Продолжить с того места", l["title"],
            f"{l['program_title']} · {_progress_label(status_of(l))}",
            f"/academy/lessons/{l['id']}", _progress_label(status_of(l)),
        ))
    new_lesson = next((l for l in learning_rows if status_of(l) == "not_started"), None)
    if new_lesson:
        continuations.append(card(
            "Изучить новое", new_lesson["title"],
            f"{new_lesson['program_title']} · {new_lesson['module_title']}",
            f"/academy/lessons/{new_lesson['id']}", "новый шаг",
        ))
    practical = next(
        (l for l in learning_rows
         if l["lesson_type"] in {"practice", "experiment"}
         and status_of(l) not in {"completed", "known", "skipped"}),
        None,
    )
    if practical:
        continuations.append(card(
            "Практическое задание", practical["title"],
            "Можно делать по шагам; оборудование не требуется для варианта на готовых данных.",
            f"/academy/lessons/{practical['id']}", practical["lesson_type"],
        ))
    continuations.append(card(
        "Записать мысль или наблюдение", "Дневник наблюдений",
        "Короткая запись без оценки и без ежедневной нормы.",
        "/journal", "запись",
    ))
    continuations.append(card(
        "Открыть программу", "Температурный стенд",
        "Все уровни маршрута, структура и прогресс в одном месте.",
        "/academy", "программы",
    ))

    next_steps = []
    for p in active_projects[:3]:
        next_steps.append({"kind": "Проект", "title": p["title"], "status": p["status"], "url": f"/lab/projects/{p['id']}/edit"})
    return templates.TemplateResponse(request, "home.html", _ctx(
        request, page_title="Главная", stats=stats, active_projects=active_projects,
        recent_journal=recent_journal, recent_achievements=recent_achievements,
        continuations=continuations, next_steps=next_steps[:5],
        directions=directions, open_difficulties=open_difficulties,
    ))


# ---------- PROFILE ----------
@router.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request):
    s = request.app.state.settings
    uid = _uid(request)
    with db_session(s.db_path) as conn:
        if uid is None:
            profile = conn.execute("SELECT * FROM profiles WHERE user_id IS NULL ORDER BY id LIMIT 1").fetchone()
            profile = dict(profile) if profile else {}
            prefs = conn.execute("SELECT * FROM learning_preferences WHERE user_id IS NULL ORDER BY id LIMIT 1").fetchone()
            prefs = dict(prefs) if prefs else {}
            levels = {r["skill_id"]: r for r in conn.execute("SELECT * FROM profile_skill_levels WHERE user_id IS NULL").fetchall()}
        else:
            profile = conn.execute("SELECT * FROM profiles WHERE user_id=? ORDER BY id LIMIT 1", (uid,)).fetchone()
            profile = dict(profile) if profile else {}
            prefs = conn.execute("SELECT * FROM learning_preferences WHERE user_id=? ORDER BY id LIMIT 1", (uid,)).fetchone()
            prefs = dict(prefs) if prefs else {}
            levels = {r["skill_id"]: r for r in conn.execute("SELECT * FROM profile_skill_levels WHERE user_id=?", (uid,)).fetchall()}
        skills = list_rows(conn, "skills", order="name ASC", limit=500)
        difficulties = list_rows(conn, "difficulties", order="id DESC", limit=100, user_id=uid)
    return templates.TemplateResponse(request, "profile.html", _ctx(request, page_title="Профиль", profile=profile, prefs=prefs,
                                                           skills=skills, levels=levels, difficulties=difficulties))


@router.post("/profile/save")
def profile_save(request: Request,
                 display_name: str = Form(""),
                 goals: str = Form(""),
                 interests: str = Form(""),
                 constraints_text: str = Form(""),
                 preferred_rhythm: str = Form("")):
    s = request.app.state.settings
    name = _s(display_name, 120) or "Пользователь"
    uid = _uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        if uid is None:
            row = conn.execute("SELECT id FROM profiles WHERE user_id IS NULL ORDER BY id LIMIT 1").fetchone()
            if row:
                conn.execute("""UPDATE profiles SET display_name=?, goals=?, interests=?, constraints_text=?, preferred_rhythm=?, updated_at=datetime('now') WHERE id=? AND user_id IS NULL""",
                             (name, _s(goals, 4000), _s(interests, 4000), _s(constraints_text, 4000), _s(preferred_rhythm, 500), int(row['id'])))
            else:
                conn.execute("""INSERT INTO profiles(user_id, display_name, goals, interests, constraints_text, preferred_rhythm) VALUES (NULL,?,?,?,?,?)""",
                             (name, _s(goals, 4000), _s(interests, 4000), _s(constraints_text, 4000), _s(preferred_rhythm, 500)))
        else:
            row = conn.execute("SELECT id FROM profiles WHERE user_id=? ORDER BY id LIMIT 1", (uid,)).fetchone()
            if row:
                conn.execute("""UPDATE profiles SET display_name=?, goals=?, interests=?, constraints_text=?, preferred_rhythm=?, updated_at=datetime('now') WHERE id=? AND user_id=?""",
                             (name, _s(goals, 4000), _s(interests, 4000), _s(constraints_text, 4000), _s(preferred_rhythm, 500), int(row['id']), uid))
            else:
                conn.execute("""INSERT INTO profiles(user_id, display_name, goals, interests, constraints_text, preferred_rhythm) VALUES (?,?,?,?,?,?)""",
                             (uid, name, _s(goals, 4000), _s(interests, 4000), _s(constraints_text, 4000), _s(preferred_rhythm, 500)))
    return _redirect("/profile?saved=1")


@router.post("/profile/preferences")
def profile_preferences(request: Request,
                        prefers_small_steps: str = Form("0"),
                        prefers_practice_first: str = Form("0"),
                        prefers_theory_first: str = Form("0"),
                        prefers_visual: str = Form("0"),
                        prefers_checklists: str = Form("0"),
                        notes: str = Form("")):
    s = request.app.state.settings
    def b(v): return 1 if v in ("1","on","true","yes") else 0
    uid = _uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        vals = (b(prefers_small_steps), b(prefers_practice_first), b(prefers_theory_first), b(prefers_visual), b(prefers_checklists), _s(notes, 4000))
        if uid is None:
            row = conn.execute("SELECT id FROM learning_preferences WHERE user_id IS NULL ORDER BY id LIMIT 1").fetchone()
            if row:
                conn.execute("""UPDATE learning_preferences SET prefers_small_steps=?, prefers_practice_first=?, prefers_theory_first=?,
                             prefers_visual=?, prefers_checklists=?, notes=?, updated_at=datetime('now') WHERE id=? AND user_id IS NULL""", (*vals, int(row['id'])))
            else:
                conn.execute("""INSERT INTO learning_preferences(user_id, prefers_small_steps, prefers_practice_first, prefers_theory_first, prefers_visual, prefers_checklists, notes)
                             VALUES (NULL,?,?,?,?,?,?)""", vals)
        else:
            row = conn.execute("SELECT id FROM learning_preferences WHERE user_id=? ORDER BY id LIMIT 1", (uid,)).fetchone()
            if row:
                conn.execute("""UPDATE learning_preferences SET prefers_small_steps=?, prefers_practice_first=?, prefers_theory_first=?,
                             prefers_visual=?, prefers_checklists=?, notes=?, updated_at=datetime('now') WHERE id=? AND user_id=?""", (*vals, int(row['id']), uid))
            else:
                conn.execute("""INSERT INTO learning_preferences(user_id, prefers_small_steps, prefers_practice_first, prefers_theory_first, prefers_visual, prefers_checklists, notes)
                             VALUES (?,?,?,?,?,?,?)""", (uid, *vals))
    return _redirect("/profile?saved=1")


@router.post("/profile/skills/add")
def skill_add(request: Request, name: str = Form(""), description: str = Form(""), level: str = Form("0")):
    s = request.app.state.settings
    name = _s(name, 120)
    if not name:
        return _redirect("/profile?error=skill_name")
    lvl = max(0, min(5, int(_opt_int(level) or 0)))
    uid = _uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        cur = conn.execute("INSERT OR IGNORE INTO skills(name, description) VALUES (?,?)", (name, _s(description, 1000)))
        if cur.lastrowid:
            skill_id = int(cur.lastrowid)
        else:
            row = conn.execute("SELECT id FROM skills WHERE name=?", (name,)).fetchone()
            skill_id = int(row["id"])
        if uid is None:
            prow = conn.execute("SELECT id FROM profiles WHERE user_id IS NULL ORDER BY id LIMIT 1").fetchone()
            if prow:
                profile_id = int(prow['id'])
            else:
                curp = conn.execute("INSERT INTO profiles(user_id, display_name) VALUES (NULL, ?)", ('Личный профиль',))
                profile_id = int(curp.lastrowid)
            row = conn.execute("SELECT id FROM profile_skill_levels WHERE profile_id=? AND skill_id=? AND user_id IS NULL", (profile_id, skill_id)).fetchone()
        else:
            prow = conn.execute("SELECT id FROM profiles WHERE user_id=? ORDER BY id LIMIT 1", (uid,)).fetchone()
            if prow:
                profile_id = int(prow['id'])
            else:
                curp = conn.execute("INSERT INTO profiles(user_id, display_name) VALUES (?,?)", (uid, 'Личный профиль'))
                profile_id = int(curp.lastrowid)
            row = conn.execute("SELECT id FROM profile_skill_levels WHERE profile_id=? AND skill_id=? AND user_id=?", (profile_id, skill_id, uid)).fetchone()
        if row:
            if uid is None:
                conn.execute("UPDATE profile_skill_levels SET level=?, updated_at=datetime('now') WHERE id=? AND user_id IS NULL", (lvl, int(row['id'])))
            else:
                conn.execute("UPDATE profile_skill_levels SET level=?, updated_at=datetime('now') WHERE id=? AND user_id=?", (lvl, int(row['id']), uid))
        else:
            conn.execute("INSERT INTO profile_skill_levels(profile_id, skill_id, level, updated_at, user_id) VALUES (?,?,?,datetime('now'),?)", (profile_id, skill_id, lvl, uid))
    return _redirect("/profile?saved=1")


@router.post("/profile/skills/{skill_id}/level")
def skill_level(request: Request, skill_id: int, level: str = Form("0"), evidence_note: str = Form("")):
    s = request.app.state.settings
    lvl = max(0, min(5, int(_opt_int(level) or 0)))
    uid = _uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        if uid is None:
            prow = conn.execute("SELECT id FROM profiles WHERE user_id IS NULL ORDER BY id LIMIT 1").fetchone()
            if prow:
                profile_id = int(prow['id'])
            else:
                curp = conn.execute("INSERT INTO profiles(user_id, display_name) VALUES (NULL, ?)", ('Личный профиль',))
                profile_id = int(curp.lastrowid)
            row = conn.execute("SELECT id FROM profile_skill_levels WHERE profile_id=? AND skill_id=? AND user_id IS NULL", (profile_id, skill_id)).fetchone()
        else:
            prow = conn.execute("SELECT id FROM profiles WHERE user_id=? ORDER BY id LIMIT 1", (uid,)).fetchone()
            if prow:
                profile_id = int(prow['id'])
            else:
                curp = conn.execute("INSERT INTO profiles(user_id, display_name) VALUES (?,?)", (uid, 'Личный профиль'))
                profile_id = int(curp.lastrowid)
            row = conn.execute("SELECT id FROM profile_skill_levels WHERE profile_id=? AND skill_id=? AND user_id=?", (profile_id, skill_id, uid)).fetchone()
        note = _s(evidence_note, 1000)
        if row:
            if uid is None:
                conn.execute("UPDATE profile_skill_levels SET level=?, evidence_note=?, updated_at=datetime('now') WHERE id=? AND user_id IS NULL", (lvl, note, int(row['id'])))
            else:
                conn.execute("UPDATE profile_skill_levels SET level=?, evidence_note=?, updated_at=datetime('now') WHERE id=? AND user_id=?", (lvl, note, int(row['id']), uid))
        else:
            conn.execute("INSERT INTO profile_skill_levels(profile_id, skill_id, level, evidence_note, updated_at, user_id) VALUES (?,?,?,?,datetime('now'),?)", (profile_id, skill_id, lvl, note, uid))
    return _redirect("/profile?saved=1")


@router.post("/profile/difficulties/add")
def difficulty_add(request: Request, description: str = Form(""), context_type: str = Form("general"), impact: str = Form("")):
    s = request.app.state.settings
    desc = _s(description, 2000)
    if not desc:
        return _redirect("/profile?error=difficulty")
    ctx = _s(context_type, 50) or "general"
    if ctx not in {"general","lesson","project","skill"}: ctx = "general"
    uid = _uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        conn.execute("INSERT INTO difficulties(user_id, context_type, description, impact, status) VALUES (?,?,?,?, 'open')", (uid, ctx, desc, _s(impact, 1000)))
    return _redirect("/profile?saved=1")


@router.post("/profile/difficulties/{row_id}/resolve")
def difficulty_resolve(request: Request, row_id: int):
    s = request.app.state.settings
    uid = _uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        if uid is None:
            conn.execute("UPDATE difficulties SET status='resolved', resolved_at=datetime('now') WHERE id=? AND user_id IS NULL", (row_id,))
        else:
            conn.execute("UPDATE difficulties SET status='resolved', resolved_at=datetime('now') WHERE id=? AND user_id=?", (row_id, uid))
    return _redirect("/profile?saved=1")


# ---------- ACADEMY ----------
@router.get("/academy", response_class=HTMLResponse)
def academy(request: Request):
    s = request.app.state.settings
    uid = _uid(request)
    with db_session(s.db_path) as conn:
        directions = list_rows(conn, "directions", order="sort_order, id", limit=500)
        programs = list_rows(conn, "programs", order="sort_order, id", limit=500)
        modules = list_rows(conn, "modules", order="program_id DESC, position ASC, id DESC", limit=1000)
        lessons = list_rows(conn, "lessons", order="module_id DESC, position ASC, id DESC", limit=1000)
        projects = list_rows(conn, "projects", order="title ASC", limit=500, user_id=uid)
        learning_rows = _learning_lessons(conn)
        progress = _progress_map(conn, uid)
        inactive_lessons = [dict(r) for r in conn.execute("SELECT id,title FROM lessons WHERE source='markdown' AND content_active=0 ORDER BY id")]
        review_lessons = review_lesson_ids(conn, uid)

    prog_by_dir = {}
    for p in programs: prog_by_dir.setdefault(p.get('direction_id'), []).append(p)
    mod_by_prog = {}
    for m in modules: mod_by_prog.setdefault(m.get('program_id'), []).append(m)
    les_by_mod = {}
    for l in lessons: les_by_mod.setdefault(l.get('module_id'), []).append(l)
    dir_map = {d['id']: d['title'] for d in directions}
    prog_map = {p['id']: p['title'] for p in programs}
    mod_map = {m['id']: m['title'] for m in modules}

    learning_programs = _academy_learning_programs(programs, learning_rows, progress, review_lessons)

    sync_status = last_sync_status(s) or {}
    app_sync = getattr(request.app.state, "content_sync", None)
    if app_sync is not None and (not sync_status or not app_sync.ok):
        sync_status = {"status": app_sync.status, "message": app_sync.message, "synced_at": "при запуске"}

    return templates.TemplateResponse(request, "academy.html", _ctx(
        request, page_title="Академия", directions=directions, programs=programs,
        modules=modules, lessons=lessons, projects=projects,
        prog_by_dir=prog_by_dir, mod_by_prog=mod_by_prog, les_by_mod=les_by_mod,
        dir_map=dir_map, prog_map=prog_map, mod_map=mod_map,
        learning_programs=learning_programs, progress_map=progress,
        progress_labels=PROGRESS_LABELS, sync_status=sync_status, inactive_lessons=inactive_lessons,
    ))


def _academy_learning_programs(programs, learning_rows, progress, review_lessons, *, direction_id: int | None = None):
    items: list[dict[str, Any]] = []
    for p in programs:
        if not (p.get("content_active") and p.get("source") == "markdown"):
            continue
        if direction_id is not None and int(p.get("direction_id") or 0) != int(direction_id):
            continue
        p_lessons = [l for l in learning_rows if int(l["program_id"]) == int(p["id"])]
        done_ids = {
            int(l["id"]) for l in p_lessons
            if str(progress.get(int(l["id"]), {}).get("status") or "") in {"completed", "known", "skipped"}
        }
        next_lesson = next((l for l in p_lessons if int(l["id"]) not in done_ids), None)
        items.append({
            "row": p,
            "total": len(p_lessons),
            "done": len(done_ids),
            "next_url": f"/academy/lessons/{next_lesson['id']}" if next_lesson else "",
            "next_title": next_lesson["title"] if next_lesson else "Маршрут пройден — можно вернуться в любой момент",
            "review_count": sum(int(l["id"]) in review_lessons for l in p_lessons),
        })
    return items


@router.get("/academy/directions/{direction_key}", response_class=HTMLResponse)
def academy_direction(request: Request, direction_key: str):
    s = request.app.state.settings
    with db_session(s.db_path) as conn:
        direction = None
        key = str(direction_key).strip()
        if key.isdigit() and 1 <= int(key) <= 2**63 - 1:
            direction = get_row(conn, "directions", int(key))
        if direction is None:
            row = conn.execute(
                "SELECT id FROM directions WHERE external_id=? AND source='markdown' AND content_active=1 LIMIT 1",
                (key,),
            ).fetchone()
            if row:
                direction = get_row(conn, "directions", int(row[0]))
        if not direction or direction.get("source") != "markdown" or not direction.get("content_active"):
            return templates.TemplateResponse(request, "error.html", _ctx(
                request, page_title="Направление не найдено",
                status_code=404,
                message="Направление не найдено или недоступно.",
                back_url="/academy",
                back_label="← В академию",
            ), status_code=404)

        programs = list_rows(conn, "programs", order="sort_order, id", limit=500)
        uid = _uid(request)
        learning_rows = _learning_lessons(conn)
        progress = _progress_map(conn, uid)
        review_lessons = review_lesson_ids(conn, uid)

    learning_programs = _academy_learning_programs(programs, learning_rows, progress, review_lessons, direction_id=int(direction["id"]))
    return templates.TemplateResponse(request, "academy_direction.html", _ctx(
        request, page_title=str(direction.get("title") or "Направление"),
        direction=direction,
        learning_programs=learning_programs,
        progress_labels=PROGRESS_LABELS,
    ))


def _require_manual_content(conn, table, row_id):
    row = get_row(conn, table, row_id)
    if row and row.get("source") == "markdown":
        raise HTTPException(409, "Материал управляется Markdown. Измените исходный файл и обновите академию.")


@router.post("/academy/directions/save")
def direction_save(request: Request, id: str = Form(""), title: str = Form(""), description: str = Form(""), status: str = Form("active")):
    s = request.app.state.settings
    title=_s(title,200); 
    if not title: return _redirect("/academy?error=direction")
    status = status if status in STATUSES else "active"
    data={"title":title, "description":_s(description,4000), "status":status}
    with _storage_mutation(request), _db_write(request) as conn:
        if _s(id):
            _require_manual_content(conn, "directions", int(id))
            update_row(conn, "directions", int(id), data)
        else: insert_row(conn, "directions", data)
    return _redirect("/academy?saved=1")


@router.post("/academy/directions/{row_id}/archive")
def direction_archive(request: Request, row_id:int):
    s=request.app.state.settings
    with _storage_mutation(request), _db_write(request) as conn:
        _require_manual_content(conn, "directions", row_id)
        conn.execute("UPDATE directions SET status=\'archived\', updated_at=datetime('now') WHERE id=?", (row_id,))
    return _redirect("/academy?saved=1")


@router.post("/academy/programs/save")
def program_save(request: Request, id: str = Form(""), direction_id: str = Form(""), title: str = Form(""), goal: str = Form(""), level: str = Form(""), status: str = Form("planned")):
    s=request.app.state.settings; title=_s(title,200)
    if not title: return _redirect("/academy?error=program")
    data={"direction_id":_opt_int(direction_id), "title":title, "goal":_s(goal,4000), "level":_s(level,100), "status": status if status in STATUSES else "planned"}
    with _storage_mutation(request), _db_write(request) as conn:
        if _s(id):
            _require_manual_content(conn, "programs", int(id))
            update_row(conn, "programs", int(id), data)
        else: insert_row(conn, "programs", data)
    return _redirect("/academy?saved=1")


@router.post("/academy/programs/{row_id}/archive")
def program_archive(request: Request, row_id:int):
    s=request.app.state.settings
    with _storage_mutation(request), _db_write(request) as conn:
        _require_manual_content(conn, "programs", row_id)
        conn.execute("UPDATE programs SET status=\'archived\', updated_at=datetime('now') WHERE id=?", (row_id,))
    return _redirect("/academy?saved=1")


@router.post("/academy/modules/save")
def module_save(request: Request, id:str=Form(""), program_id:str=Form(""), title:str=Form(""), position:str=Form("0"), status:str=Form("planned")):
    s=request.app.state.settings; title=_s(title,200); pid=_opt_int(program_id)
    if not title or not pid: return _redirect("/academy?error=module")
    data={"program_id":pid, "title":title, "position":int(_opt_int(position) or 0), "status": status if status in STATUSES else "planned"}
    with _storage_mutation(request), _db_write(request) as conn:
        if _s(id):
            _require_manual_content(conn, "modules", int(id))
            update_row(conn, "modules", int(id), data)
        else: insert_row(conn, "modules", data)
    return _redirect("/academy?saved=1")


@router.post("/academy/modules/{row_id}/archive")
def module_archive(request: Request, row_id:int):
    s=request.app.state.settings
    with _storage_mutation(request), _db_write(request) as conn:
        _require_manual_content(conn, "modules", row_id)
        conn.execute("UPDATE modules SET status=\'archived\' WHERE id=?", (row_id,))
    return _redirect("/academy?saved=1")


@router.post("/academy/lessons/save")
def lesson_save(request: Request, id:str=Form(""), module_id:str=Form(""), title:str=Form(""), lesson_type:str=Form("lesson"), status:str=Form("planned"), position:str=Form("0"), content_path:str=Form("")):
    s=request.app.state.settings; title=_s(title,200); mid=_opt_int(module_id)
    if not title or not mid: return _redirect("/academy?error=lesson")
    data={"module_id":mid, "title":title, "lesson_type": lesson_type if lesson_type in LESSON_TYPES else "lesson", "status": status if status in STATUSES else "planned", "position":int(_opt_int(position) or 0), "content_path":_s(content_path,500)}
    with _storage_mutation(request), _db_write(request) as conn:
        if _s(id):
            _require_manual_content(conn, "lessons", int(id))
            update_row(conn, "lessons", int(id), data)
        else: insert_row(conn, "lessons", data)
    return _redirect("/academy?saved=1")


@router.post("/academy/lessons/{row_id}/archive")
def lesson_archive(request: Request, row_id:int):
    s=request.app.state.settings
    with _storage_mutation(request), _db_write(request) as conn:
        _require_manual_content(conn, "lessons", row_id)
        conn.execute("UPDATE lessons SET status=\'archived\', updated_at=datetime('now') WHERE id=?", (row_id,))
    return _redirect("/academy?saved=1")


@router.get("/academy/lessons/{row_id}/edit", response_class=HTMLResponse)
def lesson_edit(request: Request, row_id:int):
    s=request.app.state.settings
    uid=_uid(request)
    with db_session(s.db_path) as conn:
        lesson=get_row(conn, "lessons", row_id)
        modules=list_rows(conn, "modules", order="id DESC", limit=1000)
        checks=list_rows(conn, "self_checks", where="lesson_id=?", params=(row_id,), order="id DESC", limit=100, user_id=uid)
        skills=list_rows(conn, "skills", order="name ASC", limit=500)
    if not lesson: return _redirect("/academy?error=not_found")
    if lesson.get("source") == "markdown": return _redirect(f"/academy/lessons/{row_id}")
    return templates.TemplateResponse(request, "lesson_edit.html", _ctx(request, page_title="Учебный шаг", lesson=lesson, modules=modules, checks=checks, skills=skills))


@router.post("/academy/lessons/{row_id}/self-check")
def lesson_self_check(request: Request, row_id:int, question:str=Form(""), answer:str=Form(""), result:str=Form("unknown"), notes:str=Form(""), skill_id:str=Form("")):
    s=request.app.state.settings
    uid=_uid(request)
    q=_s(question,2000)
    if not q: return _redirect(f"/academy/lessons/{row_id}?error=check")
    res = result if result in RESULTS else "unknown"
    with _storage_mutation(request), _db_write(request) as conn:
        conn.execute("INSERT INTO self_checks(user_id, skill_id, lesson_id, question, answer, result, notes) VALUES (?,?,?,?,?,?,?)",
                     (uid, _opt_int(skill_id), row_id, q, _s(answer,4000), res, _s(notes,4000)))
    return _redirect(f"/academy/lessons/{row_id}?saved=1")



@router.post("/academy/sync")
def academy_sync_post(request: Request):
    # Mutating operation: POST + CSRF only.
    result = sync_content(request.app.state.settings)
    request.app.state.content_sync = result
    if result.ok:
        return _redirect("/academy?sync=ok")
    return _redirect("/academy?error=content_sync")


@router.get("/academy/programs/{external_id}", response_class=HTMLResponse)
def program_page(request: Request, external_id: str):
    s = request.app.state.settings
    with _storage_mutation(request), _db_write(request) as conn:
        row = conn.execute(
            "SELECT * FROM programs WHERE external_id = ? AND content_active = 1",
            (external_id,),
        ).fetchone()
        if row is None:
            return _redirect("/academy?error=not_found")
        program = dict(row)
        direction = get_row(conn, "directions", int(program["direction_id"])) if program.get("direction_id") else None
        modules = list_rows(conn, "modules", where="program_id=? AND content_active=1", params=(program["id"],), order="position, id", limit=200)
        module_ids = [int(m["id"]) for m in modules]
        lessons: list[dict[str, Any]] = []
        if module_ids:
            placeholders = ",".join("?" for _ in module_ids)
            lessons = list_rows(
                conn, "lessons",
                where=f"module_id IN ({placeholders}) AND content_active=1",
                params=tuple(module_ids), order="position, id", limit=1000,
            )
        uid = _uid(request)
        progress = _progress_map(conn, uid)
        body_html = _program_body_html(conn, s, program)
        review_ids = review_lesson_ids(conn, uid)

    by_module: dict[int, list[dict[str, Any]]] = {}
    for lesson in lessons:
        by_module.setdefault(int(lesson["module_id"]), []).append(lesson)
    done = sum(
        1 for lesson in lessons
        if str(progress.get(int(lesson["id"]), {}).get("status") or "") in {"completed", "known", "skipped"}
    )
    next_lesson = next(
        (l for l in lessons if str(progress.get(int(l["id"]), {}).get("status") or "not_started") == "not_started"),
        None,
    )
    return templates.TemplateResponse(request, "program.html", _ctx(
        request, page_title=program["title"], program=program, direction=direction,
        modules=modules, lessons=lessons, by_module=by_module, progress_map=progress,
        progress_labels=PROGRESS_LABELS, body_html=body_html, done=done, review_ids=review_ids,
        total=len(lessons),
        next_url=f"/academy/lessons/{next_lesson['id']}" if next_lesson else "",
    ))


@router.get("/academy/experiments", response_class=HTMLResponse)
def experiments_page(request: Request):
    s = request.app.state.settings
    uid = _uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        rows = _learning_lessons(conn)
        progress = _progress_map(conn, uid)
    items = [r for r in rows if r["lesson_type"] in {"practice", "experiment"}]
    focus = _s(request.query_params.get("focus"), 120)
    return templates.TemplateResponse(request, "experiments.html", _ctx(
        request, page_title="Практика и эксперименты", items=items,
        progress_map=progress, progress_labels=PROGRESS_LABELS, focus=focus,
    ))


@router.get("/content/{folder}/{asset_path:path}")
def content_asset(request: Request, folder: str, asset_path: str):
    root = Path(request.app.state.settings.content_dir) / "programs"
    try:
        # folder is a single directory name from a fixed content root.
        if folder in {".", ".."} or any(c in folder for c in "/\\%") or "%" in asset_path:
            raise ValueError("Unsafe asset path")
        folder_dir = safe_resolve_under(root, root / folder)
        target = safe_resolve_under(folder_dir, folder_dir / asset_path)
    except ValueError:
        raise HTTPException(status_code=404, detail="Ресурс не найден")
    if not target.is_file() or target.suffix.lower() != ".svg":
        raise HTTPException(status_code=404, detail="Доступны только локальные SVG-иллюстрации")
    from app.services.safe_markdown import looks_like_unsafe_svg
    try:
        content = target.read_bytes()
    except OSError:
        raise HTTPException(status_code=404, detail="Ресурс не найден")
    reason = looks_like_unsafe_svg(content)
    if reason:
        raise HTTPException(status_code=400, detail="SVG отклонён политикой безопасности")
    # Serve as attachment-like safe response; no inline script execution context needed.
    return Response(content=content, media_type="image/svg+xml", headers={
        "Content-Security-Policy": "default-src 'none'; img-src 'self' data:; style-src 'none'; sandbox",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    })


@router.get("/academy/lessons/{row_id}", response_class=HTMLResponse)
def lesson_page(request: Request, row_id: int):
    s = request.app.state.settings
    uid = _uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        row = conn.execute(
            """
            SELECT l.*, m.title AS module_title, m.position AS module_position,
                   p.id AS program_id, p.title AS program_title, p.external_id AS program_external_id,
                   p.alias AS program_alias
            FROM lessons l
            JOIN modules m ON m.id = l.module_id
            JOIN programs p ON p.id = m.program_id
            WHERE l.id = ?
            """,
            (row_id,),
        ).fetchone()
        if row is None:
            return _redirect("/academy?error=not_found")
        lesson = dict(row)
        if uid is None:
            conn.execute("INSERT OR IGNORE INTO lesson_progress(lesson_id, user_id, status) VALUES (?, NULL, 'not_started')", (row_id,))
            conn.execute("UPDATE lesson_progress SET last_viewed_at = datetime('now') WHERE lesson_id = ? AND user_id IS NULL", (row_id,))
            progress_row = conn.execute("SELECT * FROM lesson_progress WHERE lesson_id = ? AND user_id IS NULL", (row_id,)).fetchone()
        else:
            existing = conn.execute("SELECT lesson_id FROM lesson_progress WHERE lesson_id=? AND user_id=?", (row_id, uid)).fetchone()
            if not existing:
                conn.execute("INSERT INTO lesson_progress(lesson_id, user_id, status) VALUES (?, ?, 'not_started')", (row_id, uid))
            conn.execute("UPDATE lesson_progress SET last_viewed_at = datetime('now') WHERE lesson_id = ? AND user_id = ?", (row_id, uid))
            progress_row = conn.execute("SELECT * FROM lesson_progress WHERE lesson_id = ? AND user_id = ?", (row_id, uid)).fetchone()
        progress = dict(progress_row) if progress_row else {}

        pending_review = review_hash(conn, row_id, user_id=uid)
        meta = lesson_meta(lesson)
        links = meta.get("links") if isinstance(meta.get("links"), dict) else {}
        difficulty = meta.get("difficulty") if isinstance(meta.get("difficulty"), dict) else {}

        def resolve_refs(values: Any) -> list[dict[str, Any]]:
            result: list[dict[str, Any]] = []
            if not isinstance(values, list):
                return result
            for external_id in values:
                ref = conn.execute(
                    "SELECT id, title FROM lessons WHERE external_id = ?",
                    (external_id,),
                ).fetchone()
                result.append({
                    "external_id": external_id,
                    "id": int(ref["id"]) if ref else None,
                    "title": ref["title"] if ref else str(external_id),
                })
            return result

        prerequisites = resolve_refs(meta.get("prerequisites"))
        next_steps = resolve_refs(meta.get("next_steps"))
        notes = list_rows(conn, "notes", where="lesson_id=?", params=(row_id,), order="updated_at DESC, id DESC", limit=100, user_id=uid)
        checks = list_rows(conn, "self_checks", where="lesson_id=?", params=(row_id,), order="id DESC", limit=100, user_id=uid)
        achievements = list_rows(conn, "achievements", where="lesson_id=?", params=(row_id,), order="id DESC", limit=100, user_id=uid)
        projects = list_rows(conn, "projects", where="status!='archived'", order="title ASC", limit=300, user_id=uid)
        skills = list_rows(conn, "skills", order="name ASC", limit=300)

    body = lesson.get("body_markdown") or ""
    illustrations = [
        {"url": asset_url(lesson, str(path)), "path": str(path)}
        for path in (meta.get("illustrations") or []) if isinstance(path, str)
    ]
    return templates.TemplateResponse(request, "lesson.html", _ctx(
        request, page_title=lesson["title"], lesson=lesson, progress=progress,
        progress_label=_progress_label(progress.get("status")), pending_review=pending_review,
        progress_labels=PROGRESS_LABELS, body_html=render_markdown(body, lesson),
        questions=questions_from_markdown(body), meta=meta, links=links,
        difficulty=difficulty, prerequisites=prerequisites, next_steps=next_steps,
        illustrations=illustrations, notes=notes, checks=checks,
        achievements=achievements, projects=projects, skills=skills, results=RESULTS,
    ))


@router.post("/academy/lessons/{row_id}/acknowledge-update")
def acknowledge_lesson_update(request: Request, row_id: int, content_hash: str = Form("")):
    from app.storage.recovery import assert_not_recovery_blocked
    with _storage_mutation(request), _db_write(request) as conn:
        assert_not_recovery_blocked(request.app.state.settings.data_dir)
        lesson = get_row(conn, "lessons", row_id)
        uid = _uid(request)
        current = review_hash(conn, row_id, user_id=uid)
        if not lesson or not current or content_hash != current or lesson.get("content_hash") != current:
            raise HTTPException(409, "Материал изменился. Откройте актуальную версию.")
        conn.execute("DELETE FROM app_settings WHERE key=?", (review_key(row_id, uid),))
    return _redirect(f"/academy/lessons/{row_id}?saved=1")


@router.post("/academy/lessons/{row_id}/progress")
def lesson_progress_action(
    request: Request,
    row_id: int,
    action: str = Form(""),
):
    s = request.app.state.settings
    allowed = {
        "start", "known", "unclear", "return_basics", "easier", "harder",
        "skip", "pause", "resume", "complete",
    }
    if action not in allowed:
        return _redirect(f"/academy/lessons/{row_id}?error=action")
    now = datetime.now().isoformat(timespec="seconds")
    uid = _uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        lesson = get_row(conn, "lessons", row_id)
        if lesson is None:
            return _redirect("/academy?error=not_found")
        meta = lesson_meta(lesson)
        if uid is None:
            conn.execute("INSERT OR IGNORE INTO lesson_progress(lesson_id, user_id, status) VALUES (?, NULL, 'not_started')", (row_id,))
            current = conn.execute("SELECT * FROM lesson_progress WHERE lesson_id=? AND user_id IS NULL", (row_id,)).fetchone()
        else:
            existing = conn.execute("SELECT lesson_id FROM lesson_progress WHERE lesson_id=? AND user_id=?", (row_id, uid)).fetchone()
            if not existing:
                conn.execute("INSERT INTO lesson_progress(lesson_id, user_id, status) VALUES (?, ?, 'not_started')", (row_id, uid))
            current = conn.execute("SELECT * FROM lesson_progress WHERE lesson_id=? AND user_id=?", (row_id, uid)).fetchone()
        values: dict[str, Any] = {"updated_at": now, "last_viewed_at": now}
        addition = ""

        if action == "start":
            if current["status"] == "not_started":
                values["status"] = "in_progress"
            else:
                values["status"] = current["status"]
        elif action == "known":
            values.update(status="known", is_known=1, is_unclear=0, completed_at=now)
            addition = "Отмечено: материал считается известным."
        elif action == "unclear":
            values.update(status="needs_review", is_unclear=1, is_known=0, completed_at=None)
            addition = "Отмечено: нужно вернуться и посмотреть ещё раз."
        elif action == "return_basics":
            values.update(status="return_to_basics", is_unclear=1, is_known=0)
            addition = "Выбран возврат к основам — это нормальный путь, а не откат назад."
        elif action in {"easier", "harder"}:
            difficulty = meta.get("difficulty") if isinstance(meta.get("difficulty"), dict) else {}
            text = str(difficulty.get("easier" if action == "easier" else "harder") or "").strip()
            values["status"] = "practice_easier" if action == "easier" else "practice_harder"
            addition = ("Выбран облегчённый вариант: " if action == "easier" else "Выбран усложнённый вариант: ") + (text or "без уточнения")
        elif action == "skip":
            if not meta.get("optional"):
                return _redirect(f"/academy/lessons/{row_id}?error=not_optional")
            values.update(status="skipped", is_skipped=1)
            addition = "Необязательный материал пропущен — без штрафа и без потери прогресса."
        elif action == "pause":
            values.update(status="paused", is_paused=1)
            addition = "Обучение поставлено на паузу на неопределённый срок."
        elif action == "resume":
            values.update(status="in_progress", is_paused=0)
            addition = "Обучение продолжено с сохранённого места."
        elif action == "complete":
            values.update(status="completed", completed_at=now)
            addition = "Шаг отмечен как завершённый."

        if addition:
            values["user_notes"] = _append_user_note(current["user_notes"], f"{now}: {addition}")
        assignments = ", ".join(f"{key} = ?" for key in values)
        if uid is None:
            conn.execute(f"UPDATE lesson_progress SET {assignments} WHERE lesson_id = ? AND user_id IS NULL", [*values.values(), row_id])
        else:
            conn.execute(f"UPDATE lesson_progress SET {assignments} WHERE lesson_id = ? AND user_id = ?", [*values.values(), row_id, uid])
    return _redirect(f"/academy/lessons/{row_id}?saved=1")


@router.post("/academy/lessons/{row_id}/task-result")
def lesson_task_result(
    request: Request,
    row_id: int,
    result: str = Form("unknown"),
    response_text: str = Form(""),
    notes: str = Form(""),
):
    s = request.app.state.settings
    uid = _uid(request)
    res = result if result in RESULTS else "unknown"
    answer = _s(response_text, 4000)
    note = _s(notes, 2000)
    now = datetime.now().isoformat(timespec="seconds")
    with _storage_mutation(request), _db_write(request) as conn:
        lesson = get_row(conn, "lessons", row_id)
        if lesson is None:
            return _redirect("/academy?error=not_found")
        conn.execute(
            """INSERT INTO self_checks(user_id, skill_id, lesson_id, question, answer, result, notes)
               VALUES (?, NULL, ?, ?, ?, ?, ?)""",
            (uid, row_id, "Результат практического задания", answer, res, note),
        )
        if uid is None:
            conn.execute("INSERT OR IGNORE INTO lesson_progress(lesson_id, user_id, status) VALUES (?, NULL, 'not_started')", (row_id,))
            current = conn.execute("SELECT * FROM lesson_progress WHERE lesson_id=? AND user_id IS NULL", (row_id,)).fetchone()
        else:
            existing = conn.execute("SELECT lesson_id FROM lesson_progress WHERE lesson_id=? AND user_id=?", (row_id, uid)).fetchone()
            if not existing:
                conn.execute("INSERT INTO lesson_progress(lesson_id, user_id, status) VALUES (?, ?, 'not_started')", (row_id, uid))
            current = conn.execute("SELECT * FROM lesson_progress WHERE lesson_id=? AND user_id=?", (row_id, uid)).fetchone()
        status = "completed" if res == "pass" else "needs_review"
        user_notes = _append_user_note(current["user_notes"] if current else "", f"{now}: результат задания - {res}")
        if uid is None:
            conn.execute(
                """UPDATE lesson_progress SET status=?, completed_at=?, updated_at=datetime('now'), user_notes=?
                   WHERE lesson_id=? AND user_id IS NULL""",
                (status, now if res == "pass" else None, user_notes, row_id),
            )
        else:
            conn.execute(
                """UPDATE lesson_progress SET status=?, completed_at=?, updated_at=datetime('now'), user_notes=?
                   WHERE lesson_id=? AND user_id=?""",
                (status, now if res == "pass" else None, user_notes, row_id, uid),
            )
    return _redirect(f"/academy/lessons/{row_id}?saved=1")


@router.post("/academy/lessons/{row_id}/note")
def lesson_note(request: Request, row_id: int, title: str = Form(""), body_markdown: str = Form(""), project_id: str = Form("")):
    s = request.app.state.settings
    uid = _uid(request)
    title = _s(title, 200) or "Заметка по уроку"
    body = _s(body_markdown, 50000)
    if not body:
        return _redirect(f"/academy/lessons/{row_id}?error=note")
    pid = _opt_int(project_id)
    if pid is not None:
        with db_session(s.db_path) as conn:
            if not get_row(conn, "projects", pid, user_id=uid):
                return _redirect(f"/academy/lessons/{row_id}?error=project_not_found")
    with storage_lock(s.data_dir):
        create_note_consistent(
            db_path=s.db_path, data_dir=s.data_dir, notes_dir=s.notes_dir,
            title=title, body_markdown=body, source="lesson",
            lesson_id=row_id, project_id=pid, user_id=uid,
        )
    return _redirect(f"/academy/lessons/{row_id}?saved=1")

@router.post("/academy/lessons/{row_id}/achievement")
def lesson_achievement(
    request: Request,
    row_id: int,
    title: str = Form(""),
    fact: str = Form(""),
    project_id: str = Form(""),
):
    s = request.app.state.settings
    uid = _uid(request)
    title = _s(title, 200)
    fact = _s(fact, 4000)
    if not title or not fact:
        return _redirect(f"/academy/lessons/{row_id}?error=achievement")
    pid = _opt_int(project_id)
    with _storage_mutation(request), _db_write(request) as conn:
        lesson = get_row(conn, "lessons", row_id)
        if lesson is None:
            return _redirect("/academy?error=not_found")
        if pid is not None and not get_row(conn, "projects", pid, user_id=uid):
            return _redirect(f"/academy/lessons/{row_id}?error=project_not_found")
        conn.execute(
            """INSERT INTO achievements(user_id, title, fact, status, achieved_at, project_id, lesson_id)
               VALUES (?, ?, ?, 'confirmed', date('now'), ?, ?)""",
            (uid, title, fact, pid, row_id),
        )
    return _redirect(f"/academy/lessons/{row_id}?saved=1")


@router.post("/academy/lessons/{row_id}/project")
def lesson_project(request: Request, row_id: int, title: str = Form(""), goal: str = Form("")):
    s = request.app.state.settings
    uid = _uid(request)
    title = _s(title, 200)
    if not title:
        return _redirect(f"/academy/lessons/{row_id}?error=project")
    with _storage_mutation(request), _db_write(request) as conn:
        lesson = get_row(conn, "lessons", row_id)
        if lesson is None:
            raise HTTPException(status_code=404, detail="Урок не найден")
        insert_row(conn, "projects", {
            "title": title,
            "goal": _s(goal, 4000),
            "hypothesis": "",
            "status": "active",
        }, user_id=uid)
    return _redirect(f"/academy/lessons/{row_id}?saved=1")


# ---------- LAB ----------
@router.get("/lab", response_class=HTMLResponse)
def lab(request: Request):
    s=request.app.state.settings
    uid=_uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        projects=list_rows(conn, "projects", order="updated_at DESC, id DESC", limit=500, user_id=uid)
        notes=list_rows(conn, "notes", order="updated_at DESC, id DESC", limit=100, user_id=uid)
        lessons=list_rows(conn, "lessons", order="id DESC", limit=500)
    return templates.TemplateResponse(request, "lab.html", _ctx(request, page_title="Лаборатория", projects=projects, notes=notes, lessons=lessons))


@router.post("/lab/projects/save")
def project_save(request: Request, id:str=Form(""), title:str=Form(""), goal:str=Form(""), hypothesis:str=Form(""), status:str=Form("planned")):
    s=request.app.state.settings; uid=_uid(request); title=_s(title,200)
    if not title: return _redirect("/lab?error=project")
    data={"title":title, "goal":_s(goal,4000), "hypothesis":_s(hypothesis,4000), "status": status if status in STATUSES else "planned"}
    with _storage_mutation(request), _db_write(request) as conn:
        if _s(id):
            if not get_row(conn, "projects", int(id), user_id=uid):
                return _redirect("/lab?error=not_found")
            update_row(conn, "projects", int(id), data, user_id=uid)
        else:
            insert_row(conn, "projects", data, user_id=uid)
    return _redirect("/lab?saved=1")


@router.post("/lab/projects/{row_id}/archive")
def project_archive(request: Request, row_id:int):
    s=request.app.state.settings
    uid=_uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        if uid is None:
            res = conn.execute("UPDATE projects SET status='archived', updated_at=datetime('now') WHERE id=? AND user_id IS NULL", (row_id,))
        else:
            res = conn.execute("UPDATE projects SET status='archived', updated_at=datetime('now') WHERE id=? AND user_id=?", (row_id, uid))
        if res.rowcount == 0:
            return _redirect("/lab?error=not_found")
    return _redirect("/lab?saved=1")


@router.get("/lab/projects/{row_id}/edit", response_class=HTMLResponse)
def project_edit(request: Request, row_id:int):
    s=request.app.state.settings
    uid=_uid(request)
    with db_session(s.db_path) as conn:
        project=get_row(conn,"projects",row_id, user_id=uid)
        if not project: return _redirect("/lab?error=not_found")
        notes=list_rows(conn,"notes", where="project_id=?", params=(row_id,), order="updated_at DESC, id DESC", limit=200, user_id=uid)
        achievements=list_rows(conn,"achievements", where="project_id=?", params=(row_id,), order="id DESC", limit=200, user_id=uid)
        checks=list_rows(conn,"self_checks", where="project_id=?", params=(row_id,), order="id DESC", limit=100, user_id=uid)
        skills=list_rows(conn,"skills", order="name ASC", limit=500)
    return templates.TemplateResponse(request, "project_edit.html", _ctx(request, page_title="Проект", project=project, notes=notes, achievements=achievements, checks=checks, skills=skills))


@router.post("/lab/projects/{row_id}/note")
def project_note(request: Request, row_id:int, title:str=Form(""), body_markdown:str=Form("")):
    s=request.app.state.settings
    uid=_uid(request)
    title=_s(title,200) or "Заметка по проекту"; body=_s(body_markdown,20000)
    if not body and not title: return _redirect(f"/lab/projects/{row_id}/edit?error=note")
    with db_session(s.db_path) as conn:
        if not get_row(conn, "projects", row_id, user_id=uid):
            return _redirect("/lab?error=not_found")
    create_note_consistent(db_path=s.db_path, data_dir=s.data_dir, notes_dir=s.notes_dir, title=title, body_markdown=body, source="project", project_id=row_id, user_id=uid)
    return _redirect(f"/lab/projects/{row_id}/edit?saved=1")


def _safe_back_url(url: str, fallback: str) -> str:
    u = (url or '').strip()
    if u.startswith("/") and not u.startswith("//") and "\\" not in u and "%" not in u and not any(ord(c)<32 or ord(c)==127 for c in u):
        return u[:300]
    return fallback


def _note_conflict_response(request: Request, *, note_row, submitted_title: str, submitted_body: str, expected_revision, back_url: str):
    s=request.app.state.settings
    uid=_uid(request)
    with db_session(s.db_path) as conn:
        current = get_row(conn, "notes", int(note_row["id"]), user_id=uid)
    if not current:
        return _redirect("/lab?error=not_found")
    safe_back = _safe_back_url(back_url, f"/lab/projects/{int(current['project_id'])}/edit" if current['project_id'] else "/lab")
    return templates.TemplateResponse(request, "note_conflict.html", _ctx(
        request,
        page_title="Конфликт сохранения заметки",
        note=dict(current),
        submitted_title=submitted_title,
        submitted_body=submitted_body,
        expected_revision=expected_revision,
        back_url=safe_back,
    ), status_code=409)


@router.get("/lab/notes/{row_id}/edit", response_class=HTMLResponse)
def note_edit(request: Request, row_id: int):
    s=request.app.state.settings
    uid=_uid(request)
    with db_session(s.db_path) as conn:
        note=get_row(conn,"notes",row_id, user_id=uid)
    if not note: raise HTTPException(404, 'Заметка не найдена')
    return templates.TemplateResponse(request, "note_edit.html", _ctx(request,page_title="Заметка",note=note))
    s=request.app.state.settings
@router.post("/lab/notes/{row_id}/save")
def note_save(request: Request, row_id:int, title:str=Form(""), body_markdown:str=Form(""), expected_revision:str=Form(""), back_url:str=Form("")):
    s=request.app.state.settings
    uid=_uid(request)
    title=_s(title,200) or "Заметка"; body=_s(body_markdown,50000)
    back_url = _s(back_url, 300) or ""
    with db_session(s.db_path) as conn:
        note_row = get_row(conn, "notes", row_id, user_id=uid)
    if not note_row:
        return _redirect("/lab?error=not_found")
    fallback = f"/lab/projects/{int(note_row['project_id'])}/edit" if note_row["project_id"] else "/lab"
    back_url = _safe_back_url(back_url, fallback)
    try:
        update_note_consistent(db_path=s.db_path, data_dir=s.data_dir, note_id=row_id, title=title, body_markdown=body, expected_revision=expected_revision, user_id=uid)
    except NoteConflictError:
        with db_session(s.db_path) as conn:
            note_row = get_row(conn, "notes", row_id, user_id=uid) or note_row
        return _note_conflict_response(request, note_row=note_row, submitted_title=title, submitted_body=body, expected_revision=expected_revision, back_url=back_url)
    with db_session(s.db_path) as conn:
        row = get_row(conn, "notes", row_id, user_id=uid)
    if back_url == f"/lab/notes/{row_id}/edit":
        return _redirect(back_url+"?saved=1")
    if row and row["project_id"]:
        return _redirect(f"/lab/projects/{int(row['project_id'])}/edit?saved=1")
    return _redirect("/lab?saved=1")
    if back_url == f"/lab/notes/{row_id}/edit":
        return _redirect(back_url+"?saved=1")
    if row and row["project_id"]:
        return _redirect(f"/lab/projects/{int(row['project_id'])}/edit?saved=1")
    return _redirect("/lab?saved=1")


@router.post("/lab/notes/{row_id}/archive")
def note_archive(request: Request, row_id:int):
    s=request.app.state.settings
    uid=_uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        row = get_row(conn, "notes", row_id, user_id=uid)
        if not row:
            return _redirect("/lab?error=not_found")
        new_status = 'active' if row['status'] == 'archived' else 'archived'
        update_row(conn, "notes", row_id, {"status": new_status}, user_id=uid)
        pid=row["project_id"]
    if pid: return _redirect(f"/lab/projects/{int(pid)}/edit?saved=1")
    return _redirect("/lab?saved=1")


# ---------- JOURNAL ----------
@router.get("/journal", response_class=HTMLResponse)
def journal(request: Request):
    s=request.app.state.settings
    uid = _uid(request)
    with db_session(s.db_path) as conn:
        entries=list_rows(conn, "journal_entries", order="entry_date DESC, id DESC", limit=200, user_id=uid)
        projects=list_rows(conn, "projects", where="status!='archived'", order="title ASC", limit=500, user_id=uid)
    return templates.TemplateResponse(request, "journal.html", _ctx(request, page_title="Дневник", entries=entries, projects=projects))


def _journal_conflict_response(request: Request, *, entry_row, submitted: dict, expected_revision):
    s=request.app.state.settings
    uid=_uid(request)
    with db_session(s.db_path) as conn:
        current = get_row(conn, "journal_entries", int(entry_row["id"]), user_id=uid)
        projects=list_rows(conn, "projects", where="status!='archived'", order="title ASC", limit=500, user_id=uid)
    if not current:
        return _redirect("/journal?error=not_found")
    return templates.TemplateResponse(request, "journal_conflict.html", _ctx(
        request,
        page_title="Конфликт сохранения дневника",
        entry=dict(current),
        submitted=submitted,
        expected_revision=expected_revision,
        projects=projects,
    ), status_code=409)


@router.post("/journal/save")
def journal_save(request: Request, id:str=Form(""), entry_date:str=Form(""), title:str=Form(""), body_markdown:str=Form(""), mood:str=Form(""), energy:str=Form(""), project_id:str=Form(""), expected_revision:str=Form("")):
    s=request.app.state.settings
    uid=_uid(request)
    entry_date=_s(entry_date,20) or date.today().isoformat()
    try:
        if date.fromisoformat(entry_date).isoformat() != entry_date: raise ValueError()
    except ValueError:
        return _redirect("/journal?error=invalid_date")
    title=_s(title,200)
    body=_s(body_markdown,50000)
    if not body and not title:
        return _redirect("/journal?error=empty")
    mood=_s(mood,80); energy=_s(energy,80); pid=_opt_int(project_id)
    if pid is not None:
        with db_session(s.db_path) as conn:
            if not get_row(conn, "projects", pid, user_id=uid):
                return _redirect("/journal?error=project_not_found")
    if _s(id):
        entry_id = int(id)
        with _storage_mutation(request), _db_write(request) as conn:
            row = get_row(conn, "journal_entries", entry_id, user_id=uid)
        if not row:
            return _redirect("/journal?error=not_found")
        try:
            update_journal_entry(db_path=s.db_path, data_dir=s.data_dir, entry_id=entry_id, entry_date=entry_date, title=title, body_markdown=body, mood=mood, energy=energy, project_id=pid, expected_revision=expected_revision, user_id=uid)
        except JournalConflictError:
            return _journal_conflict_response(request, entry_row=row, submitted={
                "id": entry_id, "entry_date": entry_date, "title": title, "body_markdown": body,
                "mood": mood, "energy": energy, "project_id": pid,
            }, expected_revision=expected_revision)
    else:
        create_journal_entry(db_path=s.db_path, data_dir=s.data_dir, journal_dir=s.journal_dir, entry_date=entry_date, title=title, body_markdown=body, mood=mood, energy=energy, project_id=pid, user_id=uid)
    return _redirect("/journal?saved=1")


@router.get("/journal/{row_id}/edit", response_class=HTMLResponse)
def journal_edit(request: Request, row_id:int):
    s=request.app.state.settings
    uid=_uid(request)
    with db_session(s.db_path) as conn:
        entry=get_row(conn,"journal_entries",row_id, user_id=uid)
        projects=list_rows(conn, "projects", where="status!='archived'", order="title ASC", limit=500, user_id=uid)
    if not entry: return _redirect("/journal?error=not_found")
    return templates.TemplateResponse(request, "journal_edit.html", _ctx(request, page_title="Редактирование записи", entry=entry, projects=projects))


# ---------- ACHIEVEMENTS ----------
@router.get("/achievements", response_class=HTMLResponse)
def achievements(request: Request):
    s=request.app.state.settings
    uid=_uid(request)
    with db_session(s.db_path) as conn:
        items=list_rows(conn, "achievements", order="achieved_at DESC, id DESC", limit=500, user_id=uid)
        projects=list_rows(conn, "projects", where="status!='archived'", order="title ASC", limit=500, user_id=uid)
        lessons=list_rows(conn, "lessons", order="id DESC", limit=500)
    return templates.TemplateResponse(request, "achievements.html", _ctx(request, page_title="Достижения", items=items, projects=projects, lessons=lessons))


@router.post("/achievements/save")
def achievement_save(request: Request, id:str=Form(""), title:str=Form(""), fact:str=Form(""), status:str=Form("confirmed"), achieved_at:str=Form(""), project_id:str=Form(""), lesson_id:str=Form("")):
    s=request.app.state.settings
    title=_s(title,200); fact=_s(fact,4000)
    if not title or not fact: return _redirect("/achievements?error=required")
    status = status if status in ("draft","confirmed") else "confirmed"
    data={"title":title, "fact":fact, "status":status, "achieved_at":_s(achieved_at,20) or None, "project_id":_opt_int(project_id), "lesson_id":_opt_int(lesson_id)}
    uid=_uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        pid=_opt_int(project_id)
        if pid is not None and not get_row(conn, "projects", pid, user_id=uid):
            return _redirect("/achievements?error=project_not_found")
        data["project_id"] = pid
        if _s(id):
            if not get_row(conn, "achievements", int(id), user_id=uid):
                return _redirect("/achievements?error=not_found")
            update_row(conn, "achievements", int(id), data, user_id=uid)
        else:
            insert_row(conn, "achievements", data, user_id=uid)
    return _redirect("/achievements?saved=1")


# ---------- BACKUP / INTEGRITY ----------
@router.post("/system/backup")
def system_backup(request: Request):
    require_owner(request)
    s=request.app.state.settings
    s.ensure_data_dirs()
    with storage_lock(s.data_dir):
        backup_data_dir(s.data_dir, s.backups_dir, label="manual", db_path=s.db_path)
    return _redirect("/?backup=1")


@router.get("/system/integrity", response_class=HTMLResponse)
def system_integrity(request: Request):
    require_owner(request)
    s = request.app.state.settings
    from app.storage.integrity import run_integrity_check
    from app.storage.locks import storage_lock

    # Read-only check, but must run on a consistent state (no concurrent mutation).
    with storage_lock(s.data_dir, timeout_seconds=10.0):
        with db_session(s.db_path) as conn:
            report = run_integrity_check(conn, s.data_dir)
    return templates.TemplateResponse(request, "integrity.html", _ctx(request, page_title="Проверка целостности", report=report))

# ---------- STAGE 4B: LOCAL SEARCH ----------
def _search_owner_clause(user_id: int | None):
    if user_id is None:
        return "user_id IS NULL", []
    return "user_id = ?", [int(user_id)]


def _search_item_visible(conn, kind: str, row_id: int, user_id: int | None) -> bool:
    from app.services.search_service import _owner_clause, _visible_tag_ids
    from app.domain import entities
    owner_sql, owner_params = _owner_clause(kind, user_id)
    if not owner_sql:
        if kind == 'tag':
            return row_id in _visible_tag_ids(conn, user_id)
        row = entities.get_entity(conn, kind, row_id)
        return row is not None
    row = conn.execute(f"SELECT id FROM {entities.ENTITY_TABLES[kind]} WHERE id=? AND {owner_sql}", (row_id, *owner_params)).fetchone()
    return row is not None


def _search_source(request: Request, kind: str, row_id: int):
    from app.services.search_service import FIELDS, valid_id, search_connection
    from app.domain import entities
    from app.domain.entities import get_entity, entity_title
    if not kind and row_id==0: return None
    if kind not in FIELDS or not valid_id(row_id):raise HTTPException(400,'Недопустимый исходный материал')
    s=request.app.state.settings
    from app.services.search_service import _owner_clause, _visible_tag_ids
    owner_sql, owner_params = _owner_clause(kind, _uid(request))
    with search_connection(s.db_path,s.data_dir) as conn:
        if owner_sql:
            row=conn.execute(f"SELECT * FROM {entities.ENTITY_TABLES[kind]} WHERE id=? AND {owner_sql}", (row_id, *owner_params)).fetchone()
        elif kind == 'tag' and row_id not in _visible_tag_ids(conn, _uid(request)):
            row = None
        else:
            row=get_entity(conn,kind,row_id)
    if row is None:raise HTTPException(404,'Исходный материал не найден')
    return {'kind':kind,'id':row_id,'title':entity_title(kind,dict(row))}


@router.get('/search', response_class=HTMLResponse)
def search_page(request: Request, source_kind: str='', source_id: int=0):
    from app.services.search_service import LABELS
    source=_search_source(request,source_kind,source_id)
    return templates.TemplateResponse(request, 'search.html', _ctx(request, page_title='Поиск',
        labels=LABELS, q='', kind='all', tag='', include_archived=True, result=None, error='',source=source))


@router.post('/search', response_class=HTMLResponse)
def search_results(request: Request, q: str=Form(''), kind: str=Form('all'),
                   tag: str=Form(''), include_archived: str=Form('1'), source_kind: str=Form(''), source_id: int=Form(0), page: str=Form('1')):
    from app.services.search_service import search, search_connection, LABELS
    s = request.app.state.settings
    uid=_uid(request)
    source=_search_source(request,source_kind,source_id)
    try:
        page_num=int(page or request.query_params.get('page','1'))
    except ValueError:
        page_num=1
    result=None; error=None; status=200
    try:
        with search_connection(s.db_path,s.data_dir) as conn:
            result = search(conn,q,kind,tag,include_archived=='1',page_num,user_id=uid)
    except ValueError as exc:
        error=str(exc); status=400
    return templates.TemplateResponse(request,'search.html',_ctx(request,page_title='Поиск',
        labels=LABELS,q=q[:200],kind=kind,tag=tag[:100],include_archived=include_archived=='1',
        result=result,error=error,source=source),status_code=status)


@router.get('/search/item/{kind}/{row_id}', response_class=HTMLResponse)
def search_item(request: Request, kind: str, row_id: int):
    from app.services.search_service import detail, search_connection, related_items, LABELS, _owner_clause
    from app.domain import entities
    s=request.app.state.settings
    uid=_uid(request)
    with search_connection(s.db_path,s.data_dir) as conn:
        item=detail(conn,kind,row_id,user_id=uid)
        if item:
            item["related"]=related_items(conn,kind,row_id,user_id=uid)
            if kind=='artifact':
                owner_sql, owner_params = _owner_clause('artifact', uid)
                if owner_sql:
                    row = conn.execute(f"SELECT * FROM artifacts WHERE id=? AND {owner_sql}", (row_id, *owner_params)).fetchone()
                    item['artifact']=dict(row) if row else None
                else:
                    item['artifact']=get_row(conn,'artifacts',row_id)
    if item is None: raise HTTPException(404,'Объект не найден')
    return templates.TemplateResponse(request,'search_item.html',_ctx(request,page_title=item['title'],item=item,labels=LABELS))


@router.post('/search/item/{kind}/{row_id}/tag')
def search_tag(request: Request, kind: str, row_id: int, name: str=Form(''), action: str=Form('add')):
    from app.services.search_service import add_tag, detach_tag, FIELDS, valid_id
    if kind not in FIELDS or not valid_id(row_id): raise HTTPException(400,'Некорректный запрос')
    uid=_uid(request)
    try:
        with _storage_mutation(request), _db_write(request) as conn:
            if not _search_item_visible(conn, kind, row_id, uid):
                raise HTTPException(400, 'Объект не найден или не поддерживает теги')
            (detach_tag if action=='remove' else add_tag)(conn,kind,row_id,name,user_id=uid)
    except HTTPException:
        raise
    except ValueError as exc: raise HTTPException(400,str(exc)) from exc
    return _redirect(f'/search/item/{kind}/{row_id}?saved=1')


@router.post('/search/item/{kind}/{row_id}/link')
def search_link(request: Request, kind: str, row_id: int, target_kind: str=Form(''), target_id: int=Form(...), note: str=Form('')):
    from app.services.search_service import FIELDS, valid_id
    from app.services.links_service import add_link, validate_endpoint
    if kind not in FIELDS or target_kind not in FIELDS or kind==target_kind and row_id==target_id or not valid_id(row_id) or not valid_id(target_id):
        raise HTTPException(400,'Некорректная связь')
    s=request.app.state.settings
    uid=_uid(request)
    try:
        with _storage_mutation(request), _db_write(request) as conn:
            if not _search_item_visible(conn,kind,row_id,uid) or not _search_item_visible(conn,target_kind,target_id,uid):
                raise ValueError('Объект не найден')
            if not validate_endpoint(conn,kind,row_id,user_id=uid) or not validate_endpoint(conn,target_kind,target_id,user_id=uid):
                raise ValueError('Объект не найден')
            owner_sql, owner_params = _search_owner_clause(uid)
            owner_part = (' AND ' + owner_sql) if owner_sql else ''
            q = ("SELECT id FROM entity_links WHERE relation='related' AND "
                 "((source_type=? AND source_id=? AND target_type=? AND target_id=?) OR "
                 "(target_type=? AND target_id=? AND source_type=? AND source_id=?))" + owner_part)
            existing=conn.execute(q,(kind,row_id,target_kind,target_id,kind,row_id,target_kind,target_id,*owner_params)).fetchone()
            if not existing:add_link(conn,kind,row_id,target_kind,target_id,'related',note, user_id=uid)
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc
    return _redirect(f'/search/item/{kind}/{row_id}?saved=1')


@router.post('/search/item/{kind}/{row_id}/link/{link_id}/remove')
def search_link_remove(request: Request, kind: str, row_id: int, link_id: int):
    from app.services.search_service import FIELDS, valid_id
    from app.services.links_service import remove_link
    if kind not in FIELDS or not valid_id(row_id) or not valid_id(link_id):raise HTTPException(400,'Некорректный запрос')
    uid=_uid(request)
    with _storage_mutation(request), _db_write(request) as conn:
        if not _search_item_visible(conn,kind,row_id,uid):
            raise HTTPException(404,'Объект не найден')
        owner_sql, owner_params = _search_owner_clause(uid)
        owner_part = (' AND ' + owner_sql) if owner_sql else ''
        q = """SELECT id FROM entity_links WHERE id=? AND relation='related' AND
            ((source_type=? AND source_id=?) OR (target_type=? AND target_id=?))""" + owner_part
        row=conn.execute(q,(link_id,kind,row_id,kind,row_id,*owner_params)).fetchone()
        if row is None:raise HTTPException(404,'Связь не найдена')
        remove_link(conn,link_id, user_id=uid)
    return _redirect(f'/search/item/{kind}/{row_id}?saved=1')

# ---------- STAGE 4B: LOCAL ATTACHMENTS ----------
@router.get('/artifacts', response_class=HTMLResponse)
def artifacts(request: Request, page: int=1):
    from app.services.search_service import search_connection, _owner_clause
    if not 1<=page<=100000: raise HTTPException(400,'Некорректная страница')
    s=request.app.state.settings
    uid=_uid(request)
    with search_connection(s.db_path,s.data_dir) as conn:
        owner_sql, owner_params = _owner_clause('artifact', uid)
        where = f'WHERE {owner_sql}' if owner_sql else ''
        items=[dict(r) for r in conn.execute(f'SELECT * FROM artifacts {where} ORDER BY id DESC LIMIT 51 OFFSET ?', (*owner_params, (page-1)*50))]
    return templates.TemplateResponse(request,'artifacts.html',_ctx(request,page_title='Вложения',items=items[:50],page=page,more=len(items)>50))


@router.get('/artifacts/{row_id}')
def artifact_card(request: Request,row_id: int):
    from app.services.search_service import valid_id
    if not valid_id(row_id):raise HTTPException(404,'Вложение не найдено')
    return _redirect(f'/search/item/artifact/{row_id}')


@router.post('/artifacts/upload')
def artifact_upload(request: Request,file: UploadFile=File(...),description: str=Form(''),target_kind: str=Form(''),target_id: int=Form(0)):
    from app.services.artifact_service import create_attachment
    s=request.app.state.settings
    uid=_uid(request)
    try:
        with _storage_mutation(request),_db_write(request) as conn:
            row_id=create_attachment(conn,s.data_dir,file.file,file.filename or '',description,target_kind,target_id,user_id=uid)
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc
    except OSError as exc:raise HTTPException(503,'Не удалось сохранить файл. Проверьте целостность хранилища.') from exc
    if target_kind:return _redirect(f'/search/item/{target_kind}/{target_id}?saved=1')
    return _redirect(f'/search/item/artifact/{row_id}?saved=1')


@router.get('/artifacts/{row_id}/download')
def artifact_download(request: Request,row_id: int):
    from urllib.parse import quote
    from app.services.artifact_service import verified_bytes
    from app.services.search_service import valid_id,search_connection, _owner_clause
    s=request.app.state.settings
    uid=_uid(request)
    if not valid_id(row_id):raise HTTPException(404,'Вложение не найдено')
    with _storage_mutation(request),search_connection(s.db_path,s.data_dir) as conn:
        owner_sql, owner_params = _owner_clause('artifact', uid)
        if owner_sql:
            row=conn.execute(f'SELECT * FROM artifacts WHERE id=? AND {owner_sql}', (row_id, *owner_params)).fetchone()
            row=dict(row) if row else None
        else:
            row=get_row(conn,'artifacts',row_id)
        if not row:raise HTTPException(404,'Вложение не найдено')
        try:data=verified_bytes(s.data_dir,row)
        except (ValueError,OSError) as exc:raise HTTPException(409,'Файл не прошёл проверку целостности или недоступен') from exc
    # Serve exactly the verified bytes, never active content inline.
    return Response(data,media_type='application/octet-stream',headers={'Content-Disposition':"attachment; filename*=UTF-8''"+quote(row['original_name'],safe=''),'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


@router.post('/artifacts/{row_id}/status')
def artifact_status(request: Request,row_id: int,action: str=Form(...)):
    from app.services.artifact_service import set_archived
    from app.services.search_service import valid_id
    if action not in {'archive','restore'} or not valid_id(row_id):raise HTTPException(400,'Некорректное действие')
    uid=_uid(request)
    try:
        with _storage_mutation(request),_db_write(request) as conn:
            set_archived(conn,request.app.state.settings.data_dir,row_id,action=='archive', user_id=uid)
    except (ValueError,OSError) as exc:raise HTTPException(409,str(exc)) from exc
    return _redirect(f'/search/item/artifact/{row_id}?saved=1')


@router.post('/search/item/{kind}/{row_id}/attachment/{link_id}/detach')
def attachment_detach(request: Request,kind: str,row_id: int,link_id: int):
    from app.services.search_service import FIELDS,valid_id
    from app.storage.recovery import assert_not_recovery_blocked
    if kind not in FIELDS or not valid_id(row_id) or not valid_id(link_id):raise HTTPException(400,'Некорректный запрос')
    uid=_uid(request)
    with _storage_mutation(request),_db_write(request) as conn:
        assert_not_recovery_blocked(request.app.state.settings.data_dir)
        if not _search_item_visible(conn,kind,row_id,uid):
            raise HTTPException(404,'Объект не найден')
        owner_sql, owner_params = _search_owner_clause(uid)
        owner_part = (' AND ' + owner_sql) if owner_sql else ''
        q = """SELECT id FROM entity_links WHERE id=? AND relation IN ('attachment','evidence') AND target_type='artifact'
            AND ((source_type=? AND source_id=?) OR (target_type=? AND target_id=?))""" + owner_part
        row=conn.execute(q,(link_id,kind,row_id,kind,row_id,*owner_params)).fetchone()
        if not row:raise HTTPException(404,'Связь не найдена')
        conn.execute('DELETE FROM entity_links WHERE id=?' + owner_part,(link_id,*owner_params))
    return _redirect(f'/search/item/{kind}/{row_id}?saved=1')


@router.get('/system/transfer', response_class=HTMLResponse)
def transfer_page(request: Request):
    require_owner(request)
    return templates.TemplateResponse(request, 'transfer.html', _ctx(request, page_title='Перенос данных'))


@router.post('/system/transfer/export')
def transfer_export(request: Request):
    from app.services.transfer_service import export_portable
    import sqlite3, zipfile
    require_owner(request)
    s = request.app.state.settings
    # Transfer is owner-only and blocked for multi-user DB by default to avoid cross-user data leakage.
    try:
        path = export_portable(s.data_dir, allow_multiuser=False)
    except (ValueError, OSError, RuntimeError, sqlite3.Error, zipfile.BadZipFile) as exc:
        raise HTTPException(400, detail='Экспорт остановлен: ' + str(exc)) from exc
    return FileResponse(path, filename=path.name, media_type='application/zip', headers={'Cache-Control':'no-store'})


@router.post('/system/transfer/note')
def transfer_note(request: Request, file: UploadFile=File(...), title: str=Form('')):
    from app.services.artifact_service import clean_filename
    s = request.app.state.settings
    uid=_uid(request)
    try:
        name, ext = clean_filename(file.filename or '')
        if ext != '.md': raise ValueError('Выберите Markdown (.md)')
        raw = file.file.read(200001)
        if not raw or len(raw)>200000: raise ValueError('Размер Markdown: от 1 до 200 000 байт')
        body = raw.decode('utf-8-sig')
        if not body.strip() or len(body)>50000 or any(ord(c)<32 and c not in '\r\n\t' for c in body):
            raise ValueError('Markdown должен быть обычным текстом UTF-8 до 50 000 символов')
        label = title.strip() or Path(name).stem
        if not label or len(label)>200 or any(ord(c)<32 for c in label): raise ValueError('Некорректное название')
        result = create_note_consistent(db_path=s.db_path,data_dir=s.data_dir,notes_dir=s.notes_dir,title=label,body_markdown=body,source='import', user_id=uid)
    except (ValueError, OSError) as exc:
        raise HTTPException(400,detail='Импорт заметки остановлен: '+str(exc)) from exc
    return _redirect(f'/lab/notes/{result.id}/edit?saved=1')

