from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from app.storage.files import safe_resolve_under, _checked_root, _is_safe_backup_relpath

# Stable, human-readable identifiers. Used as external_id in SQLite so that
# changing titles/files never destroys user progress.
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,79}$")
FRONTMATTER_RE = re.compile(r"\A---\s*\n(?P<fm>.*?)\n---\s*\n?(?P<body>.*)\Z", re.S)

ALLOWED_LESSON_TYPES = {"lesson", "practice", "experiment", "check", "reflection"}
ALLOWED_STATUS = {"active", "planned", "paused", "archived"}
ALLOWED_LINK_KINDS = {"projects", "experiments", "notes", "skills", "achievements"}

# Russian section headings used in lesson Markdown. Aliases keep authoring flexible.
SECTION_ALIASES: dict[str, tuple[str, ...]] = {
    "goal": ("Цель", "Цель урока"),
    "why": ("Зачем это нужно", "Зачем", "Зачем знать"),
    "prerequisites": ("Предварительные знания", "Предварительные требования", "Что нужно знать"),
    "theory": ("Теория простыми словами", "Теория"),
    "technical": ("Как это работает технически", "Техническое объяснение", "Принцип работы"),
    "examples": ("Практические примеры", "Примеры", "Пример из жизни"),
    "task": ("Самостоятельное задание", "Практическое задание", "Задание"),
    "mistakes": ("Типичные ошибки", "Ошибки"),
    "safety": ("Правила безопасности", "Безопасность"),
    "questions": ("Вопросы для самопроверки", "Самопроверка", "Контрольные вопросы"),
    "mastery": ("Критерии реального освоения", "Критерии освоения", "Как понять, что освоил"),
    "next": ("Рекомендуемый следующий шаг", "Следующий шаг", "Что дальше"),
}


class ContentError(ValueError):
    """A single validation problem with a file path for clear error messages."""


class ContentLoadError(ValueError):
    """Aggregated validation problems from a content directory."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("Ошибки загрузки учебного контента:\n- " + "\n- ".join(errors))


@dataclass
class DirectionDef:
    external_id: str
    title: str
    summary: str = ""
    description: str = ""
    sort_order: int = 0
    status: str = "active"
    source_path: str = ""


@dataclass
class ModuleDef:
    external_id: str
    title: str
    position: int = 0
    summary: str = ""
    status: str = "active"
    source_path: str = ""


@dataclass
class LessonDef:
    external_id: str
    module_id: str
    title: str
    lesson_type: str = "lesson"
    position: int = 0
    level: str = ""
    summary: str = ""
    status: str = "active"
    optional: bool = False
    prerequisites: list[str] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)
    difficulty: dict[str, str] = field(default_factory=dict)
    links: dict[str, list[str]] = field(default_factory=dict)
    illustrations: list[str] = field(default_factory=list)
    body: str = ""
    sections: dict[str, str] = field(default_factory=dict)
    content_version: str = "1"
    content_hash: str = ""
    source_path: str = ""


@dataclass
class ProgramDef:
    external_id: str
    title: str
    direction_id: str | None = None
    summary: str = ""
    level: str = ""
    alias: str = ""
    sort_order: int = 0
    status: str = "active"
    modules: list[ModuleDef] = field(default_factory=list)
    lessons: list[LessonDef] = field(default_factory=list)
    body: str = ""
    content_version: str = "1"
    content_hash: str = ""
    source_path: str = ""


@dataclass
class Curriculum:
    directions: list[DirectionDef] = field(default_factory=list)
    programs: list[ProgramDef] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    id_migrations: list[dict[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def raise_if_invalid(self) -> None:
        if self.errors:
            raise ContentLoadError(self.errors)


def content_fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_frontmatter(text: str, path: Path) -> tuple[dict[str, Any], str]:
    match = FRONTMATTER_RE.match(text)
    if not match:
        raise ContentError(f"{path}: нет корректного YAML frontmatter (ожидается блок '---' в начале файла)")
    try:
        meta = yaml.safe_load(match.group("fm")) or {}
    except yaml.YAMLError as exc:
        raise ContentError(f"{path}: не удалось разобрать YAML frontmatter: {exc}") from exc
    if not isinstance(meta, dict):
        raise ContentError(f"{path}: frontmatter должен быть словарем (key: value)")
    return meta, match.group("body").strip()


def _str_field(meta: dict[str, Any], key: str, path: Path, *, required: bool = False, default: str = "") -> str:
    value = meta.get(key, default)
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ContentError(f"{path}: поле '{key}' должно быть строкой")
    value = value.strip()
    if required and not value:
        raise ContentError(f"{path}: обязательное поле '{key}' пустое")
    return value


def _id_field(meta: dict[str, Any], key: str, path: Path, *, required: bool = True) -> str | None:
    value = _str_field(meta, key, path, required=required)
    if not value:
        return None
    if not ID_RE.match(value):
        raise ContentError(
            f"{path}: поле '{key}' содержит недопустимый идентификатор {value!r} "
            "(нужны строчные латинские буквы, цифры и дефисы, 3–80 символов)"
        )
    return value


def _int_field(meta: dict[str, Any], key: str, path: Path, default: int = 0) -> int:
    value = meta.get(key, default)
    try:
        return int(value or 0)
    except (TypeError, ValueError) as exc:
        raise ContentError(f"{path}: поле '{key}' должно быть целым числом") from exc


def _list_field(meta: dict[str, Any], key: str, path: Path) -> list[str]:
    value = meta.get(key, []) or []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ContentError(f"{path}: поле '{key}' должно быть списком строк")
    return [v.strip() for v in value if v.strip()]


def _status_field(meta: dict[str, Any], path: Path, default: str = "active") -> str:
    value = _str_field(meta, "status", path, default=default) or default
    if value not in ALLOWED_STATUS:
        raise ContentError(f"{path}: неизвестный статус {value!r}; допустимо: {', '.join(sorted(ALLOWED_STATUS))}")
    return value


def parse_sections(body: str) -> dict[str, str]:
    """Split lesson Markdown by '## ' headings into a stable section map."""
    sections: dict[str, str] = {}
    current: str | None = None
    buffer: list[str] = []
    for line in body.splitlines():
        if line.startswith("## "):
            if current:
                sections[current] = "\n".join(buffer).strip()
            heading = line[3:].strip().rstrip(":")
            current = _canonical_section(heading) or heading
            buffer = []
        elif current:
            buffer.append(line)
    if current:
        sections[current] = "\n".join(buffer).strip()
    return sections


def _canonical_section(heading: str) -> str | None:
    normalized = heading.strip().lower().rstrip(":")
    for key, aliases in SECTION_ALIASES.items():
        if any(alias.lower() == normalized for alias in aliases):
            return key
    return None


def _read_file(path: Path) -> str:
    try:
        return _checked_root(path).read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise ContentError(f"{path}: не удалось прочитать файл") from exc
    except UnicodeDecodeError as exc:
        raise ContentError(f"{path}: файл должен быть в UTF-8") from exc


def _parse_direction(path: Path) -> DirectionDef:
    text = _read_file(path)
    meta, body = parse_frontmatter(text, path)
    return DirectionDef(
        external_id=_id_field(meta, "id", path) or "",
        title=_str_field(meta, "title", path, required=True),
        summary=_str_field(meta, "summary", path),
        description=body,
        sort_order=_int_field(meta, "sort_order", path),
        status=_status_field(meta, path),
        source_path=path.name,
    )


def _parse_program(path: Path) -> ProgramDef:
    text = _read_file(path)
    meta, body = parse_frontmatter(text, path)
    modules_raw = meta.get("modules", [])
    if not isinstance(modules_raw, list) or not modules_raw:
        raise ContentError(f"{path}: нужен непустой список 'modules' во frontmatter")
    modules: list[ModuleDef] = []
    seen: set[str] = set()
    for index, item in enumerate(modules_raw):
        if not isinstance(item, dict):
            raise ContentError(f"{path}: modules[{index}] должен быть словарем")
        fake_path = Path(f"{path} (modules[{index}])")
        mid = _id_field(item, "id", fake_path) or ""
        if mid in seen:
            raise ContentError(f"{path}: повторяющийся id модуля {mid!r}")
        seen.add(mid)
        modules.append(
            ModuleDef(
                external_id=mid,
                title=_str_field(item, "title", fake_path, required=True),
                position=_int_field(item, "position", fake_path, default=index),
                summary=_str_field(item, "summary", fake_path),
                status=_status_field(item, fake_path),
                source_path=path.name,
            )
        )
    return ProgramDef(
        external_id=_id_field(meta, "id", path) or "",
        title=_str_field(meta, "title", path, required=True),
        direction_id=_id_field(meta, "direction", path, required=False),
        summary=_str_field(meta, "summary", path),
        level=_str_field(meta, "level", path),
        alias=_str_field(meta, "alias", path),
        sort_order=_int_field(meta, "sort_order", path),
        status=_status_field(meta, path),
        modules=modules,
        body=body,
        content_version=_str_field(meta, "content_version", path, default="1") or "1",
        content_hash=content_fingerprint(text),
        source_path=path.name,
    )


def _parse_lesson(path: Path, program_dir: Path) -> LessonDef:
    text = _read_file(path)
    meta, body = parse_frontmatter(text, path)
    lesson_type = _str_field(meta, "type", path, default="lesson") or "lesson"
    if lesson_type not in ALLOWED_LESSON_TYPES:
        raise ContentError(
            f"{path}: неизвестный тип урока {lesson_type!r}; допустимо: {', '.join(sorted(ALLOWED_LESSON_TYPES))}"
        )
    difficulty_raw = meta.get("difficulty", {}) or {}
    if not isinstance(difficulty_raw, dict):
        raise ContentError(f"{path}: поле 'difficulty' должно быть словарем (easier/harder)")
    difficulty: dict[str, str] = {}
    for key, value in difficulty_raw.items():
        if key not in {"easier", "harder"}:
            raise ContentError(f"{path}: неизвестный ключ difficulty '{key}' (разрешены easier/harder)")
        if not isinstance(value, str):
            raise ContentError(f"{path}: difficulty.{key} должно быть строкой")
        difficulty[key] = value.strip()

    links_raw = meta.get("links", {}) or {}
    if not isinstance(links_raw, dict):
        raise ContentError(f"{path}: поле 'links' должно быть словарем")
    links: dict[str, list[str]] = {}
    for kind, values in links_raw.items():
        if kind not in ALLOWED_LINK_KINDS:
            raise ContentError(
                f"{path}: неизвестный вид связи '{kind}'; допустимо: {', '.join(sorted(ALLOWED_LINK_KINDS))}"
            )
        links[kind] = _list_field(links_raw, kind, path)

    illustrations = _list_field(meta, "illustrations", path)
    for rel in illustrations:
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise ContentError(f"{path}: illustrations пути должны быть относительными и внутри папки программы: {rel!r}")
        try:
            if not _is_safe_backup_relpath(rel): raise ValueError("Unsafe asset path")
            target = safe_resolve_under(program_dir, program_dir / rel_path)
        except ValueError as exc:
            raise ContentError(f"{path}: небезопасная иллюстрация: {rel}") from exc
        if not target.exists() or not target.is_file():
            raise ContentError(f"{path}: иллюстрация не найдена: {rel}")
        if target.suffix.lower() != ".svg":
            raise ContentError(f"{path}: пока поддерживаются только локальные SVG-иллюстрации: {rel}")

    sections = parse_sections(body)
    required_sections = ("goal", "why", "theory", "task", "questions", "mastery", "next")
    missing = [SECTION_ALIASES[key][0] for key in required_sections if not sections.get(key)]
    if missing:
        raise ContentError(f"{path}: отсутствуют обязательные разделы: {'; '.join(missing)}")

    optional_raw = meta.get("optional", False)
    if not isinstance(optional_raw, bool):
        raise ContentError(f"{path}: поле 'optional' должно быть true/false")

    return LessonDef(
        external_id=_id_field(meta, "id", path) or "",
        module_id=_id_field(meta, "module", path, required=True) or "",
        title=_str_field(meta, "title", path, required=True),
        lesson_type=lesson_type,
        position=_int_field(meta, "position", path),
        level=_str_field(meta, "level", path),
        summary=_str_field(meta, "summary", path),
        status=_status_field(meta, path),
        optional=bool(optional_raw),
        prerequisites=_list_field(meta, "prerequisites", path),
        next_steps=_list_field(meta, "next_steps", path),
        difficulty=difficulty,
        links=links,
        illustrations=illustrations,
        body=body,
        sections=sections,
        content_version=_str_field(meta, "content_version", path, default="1") or "1",
        content_hash=content_fingerprint(text),
        source_path=str(path.relative_to(program_dir.parent.parent)),
    )


def load_curriculum(content_root: Path) -> Curriculum:
    """Load and validate all neutral learning content from `content_root`.

    Problems are collected instead of raising on the first file: one broken
    lesson must not hide the rest of the program. Call `raise_if_invalid()` or
    inspect `.errors` in the sync layer.
    """
    result = Curriculum()
    try:
        content_root = _checked_root(Path(content_root))
        for child in (content_root / "directions", content_root / "programs", content_root / "id-migrations.json"):
            _checked_root(child)
    except ValueError as exc:
        result.errors.append(str(exc))
        return result
    if not content_root.is_dir():
        result.errors.append(f"Папка учебного контента не найдена: {content_root}")
        return result

    seen_ids: dict[str, str] = {}

    def register(kind: str, external_id: str, path: Path) -> bool:
        if external_id in seen_ids:
            result.errors.append(
                f"{path}: идентификатор {external_id!r} уже используется в {seen_ids[external_id]} "
                f"(idl учебных материалов должны быть уникальными и стабильными)"
            )
            return False
        seen_ids[external_id] = str(path)
        return True

    directions_dir = content_root / "directions"
    if directions_dir.exists():
        for path in sorted(directions_dir.glob("*.md")):
            try:
                item = _parse_direction(path)
                if register("direction", item.external_id, path):
                    result.directions.append(item)
            except ContentError as exc:
                result.errors.append(str(exc))

    programs_dir = content_root / "programs"
    if programs_dir.exists():
        for program_file in sorted(programs_dir.glob("*/program.md")):
            program_dir = program_file.parent
            try:
                program = _parse_program(program_file)
            except ContentError as exc:
                result.errors.append(str(exc))
                continue
            if not register("program", program.external_id, program_file):
                continue

            for module in program.modules:
                register("module", module.external_id, program_file)
            module_ids = {m.external_id for m in program.modules}
            for lesson_file in sorted((program_dir / "lessons").glob("*.md")):
                try:
                    lesson = _parse_lesson(lesson_file, program_dir)
                except ContentError as exc:
                    result.errors.append(str(exc))
                    continue
                if lesson.module_id not in module_ids:
                    result.errors.append(
                        f"{lesson_file}: урок ссылается на неизвестный модуль {lesson.module_id!r} "
                        "(this program)"
                    )
                    continue
                if not register("lesson", lesson.external_id, lesson_file):
                    continue
                program.lessons.append(lesson)
            result.programs.append(program)

    direction_ids = {d.external_id for d in result.directions}
    lesson_ids: set[str] = set()
    for program in result.programs:
        if program.direction_id and program.direction_id not in direction_ids:
            result.warnings.append(
                f"{program.source_path}: направление {program.direction_id!r} не найдено; программа останется без направления"
            )
        for lesson in program.lessons:
            lesson_ids.add(lesson.external_id)
    for program in result.programs:
        for lesson in program.lessons:
            for ref in lesson.prerequisites + lesson.next_steps:
                if ref not in lesson_ids:
                    result.warnings.append(
                        f"{lesson.source_path}: ссылка на урок {ref!r} не найдена (ссылка сохранена как подсказка)"
                    )
    if not result.programs or not result.directions:
        result.errors.append("Неполный каталог учебных материалов: нет направлений или программ. Синхронизация отменена.")
    mapping = content_root / "id-migrations.json"
    if mapping.exists():
        try:
            entries = json.loads(_read_file(mapping))
            if not isinstance(entries, list):
                raise ValueError("ожидается список")
            used = set()
            for entry in entries:
                if not isinstance(entry, dict) or set(entry) != {"table", "old", "new"}:
                    raise ValueError("ожидаются поля table, old, new")
                table, old, new = entry["table"], entry["old"], entry["new"]
                if table not in ("directions", "programs", "modules", "lessons") or any(not isinstance(x, str) or not ID_RE.fullmatch(x) for x in (old, new)):
                    raise ValueError("недопустимый тип или идентификатор")
                if old == new or old in used or new in used:
                    raise ValueError("повторяющиеся идентификаторы или цепочка переименований")
                used.update((old, new))
                result.id_migrations.append(entry)
        except (OSError, ValueError, TypeError) as exc:
            result.errors.append(f"id-migrations.json: {exc}")
    return result
