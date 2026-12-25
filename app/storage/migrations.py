from __future__ import annotations

from pathlib import Path
import sqlite3

SCHEMA_VERSION = 11

MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        r"""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS profiles (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            display_name TEXT NOT NULL,
            goals TEXT,
            interests TEXT,
            constraints_text TEXT,
            preferred_rhythm TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS directions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS programs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            direction_id INTEGER REFERENCES directions(id) ON DELETE SET NULL,
            title TEXT NOT NULL,
            goal TEXT,
            level TEXT,
            status TEXT NOT NULL DEFAULT 'planned',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS modules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'planned'
        );

        CREATE TABLE IF NOT EXISTS lessons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            lesson_type TEXT NOT NULL DEFAULT 'lesson',
            status TEXT NOT NULL DEFAULT 'planned',
            position INTEGER NOT NULL DEFAULT 0,
            content_path TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            goal TEXT,
            hypothesis TEXT,
            status TEXT NOT NULL DEFAULT 'planned',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS artifacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            relative_path TEXT NOT NULL UNIQUE,
            kind TEXT,
            size_bytes INTEGER,
            sha256 TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS achievements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            fact TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'confirmed',
            achieved_at TEXT,
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            lesson_id INTEGER REFERENCES lessons(id) ON DELETE SET NULL,
            artifact_id INTEGER REFERENCES artifacts(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body_markdown TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL DEFAULT 'manual',
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            lesson_id INTEGER REFERENCES lessons(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS journal_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_date TEXT NOT NULL,
            title TEXT,
            body_markdown TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL UNIQUE,
            mood TEXT,
            energy TEXT,
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            lesson_id INTEGER REFERENCES lessons(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS skills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS profile_skill_levels (
            profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            skill_id INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
            level INTEGER NOT NULL DEFAULT 0,
            evidence_note TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (profile_id, skill_id)
        );

        CREATE TABLE IF NOT EXISTS self_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skill_id INTEGER REFERENCES skills(id) ON DELETE SET NULL,
            lesson_id INTEGER REFERENCES lessons(id) ON DELETE SET NULL,
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            question TEXT NOT NULL,
            answer TEXT,
            result TEXT NOT NULL,
            notes TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS difficulties (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            context_type TEXT NOT NULL,
            context_id INTEGER,
            description TEXT NOT NULL,
            impact TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            resolved_at TEXT
        );

        CREATE TABLE IF NOT EXISTS learning_preferences (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            prefers_small_steps INTEGER NOT NULL DEFAULT 1,
            prefers_practice_first INTEGER NOT NULL DEFAULT 1,
            prefers_theory_first INTEGER NOT NULL DEFAULT 0,
            prefers_visual INTEGER NOT NULL DEFAULT 0,
            prefers_checklists INTEGER NOT NULL DEFAULT 1,
            notes TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE
        );

        CREATE TABLE IF NOT EXISTS note_tags (
            note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
            tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
            PRIMARY KEY (note_id, tag_id)
        );

        CREATE TABLE IF NOT EXISTS journal_tags (
            journal_entry_id INTEGER NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
            tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
            PRIMARY KEY (journal_entry_id, tag_id)
        );

        CREATE INDEX IF NOT EXISTS idx_notes_project ON notes(project_id);
        CREATE INDEX IF NOT EXISTS idx_journal_date ON journal_entries(entry_date);
        CREATE INDEX IF NOT EXISTS idx_self_checks_skill ON self_checks(skill_id);
        CREATE INDEX IF NOT EXISTS idx_difficulties_status ON difficulties(status);

        INSERT OR IGNORE INTO profiles(id, display_name) VALUES (1, 'Пользователь');
        INSERT OR IGNORE INTO learning_preferences(id) VALUES (1);
        """
    ),

    (
        2,
        r"""
        ALTER TABLE notes ADD COLUMN status TEXT NOT NULL DEFAULT 'active';
        ALTER TABLE journal_entries ADD COLUMN status TEXT NOT NULL DEFAULT 'active';
        CREATE INDEX IF NOT EXISTS idx_notes_status ON notes(status);
        CREATE INDEX IF NOT EXISTS idx_journal_status ON journal_entries(status);
        """
    ),
    (
        3,
        r"""
        ALTER TABLE directions ADD COLUMN external_id TEXT;
        ALTER TABLE directions ADD COLUMN slug TEXT;
        ALTER TABLE directions ADD COLUMN source TEXT NOT NULL DEFAULT 'manual';
        ALTER TABLE directions ADD COLUMN summary TEXT;
        ALTER TABLE directions ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE directions ADD COLUMN content_active INTEGER NOT NULL DEFAULT 1;

        ALTER TABLE programs ADD COLUMN external_id TEXT;
        ALTER TABLE programs ADD COLUMN slug TEXT;
        ALTER TABLE programs ADD COLUMN source TEXT NOT NULL DEFAULT 'manual';
        ALTER TABLE programs ADD COLUMN summary TEXT;
        ALTER TABLE programs ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE programs ADD COLUMN content_version TEXT;
        ALTER TABLE programs ADD COLUMN content_hash TEXT;
        ALTER TABLE programs ADD COLUMN content_active INTEGER NOT NULL DEFAULT 1;

        ALTER TABLE modules ADD COLUMN external_id TEXT;
        ALTER TABLE modules ADD COLUMN slug TEXT;
        ALTER TABLE modules ADD COLUMN source TEXT NOT NULL DEFAULT 'manual';
        ALTER TABLE modules ADD COLUMN summary TEXT;
        ALTER TABLE modules ADD COLUMN content_active INTEGER NOT NULL DEFAULT 1;

        ALTER TABLE lessons ADD COLUMN external_id TEXT;
        ALTER TABLE lessons ADD COLUMN slug TEXT;
        ALTER TABLE lessons ADD COLUMN source TEXT NOT NULL DEFAULT 'manual';
        ALTER TABLE lessons ADD COLUMN summary TEXT;
        ALTER TABLE lessons ADD COLUMN content_hash TEXT;
        ALTER TABLE lessons ADD COLUMN content_version TEXT;
        ALTER TABLE lessons ADD COLUMN meta_json TEXT;
        ALTER TABLE lessons ADD COLUMN body_markdown TEXT NOT NULL DEFAULT '';
        ALTER TABLE lessons ADD COLUMN content_active INTEGER NOT NULL DEFAULT 1;

        CREATE UNIQUE INDEX IF NOT EXISTS idx_directions_external_id ON directions(external_id) WHERE external_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_programs_external_id ON programs(external_id) WHERE external_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_modules_external_id ON modules(external_id) WHERE external_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_lessons_external_id ON lessons(external_id) WHERE external_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS lesson_progress (
            lesson_id INTEGER PRIMARY KEY REFERENCES lessons(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'not_started',
            is_known INTEGER NOT NULL DEFAULT 0,
            is_unclear INTEGER NOT NULL DEFAULT 0,
            is_skipped INTEGER NOT NULL DEFAULT 0,
            is_paused INTEGER NOT NULL DEFAULT 0,
            last_viewed_at TEXT,
            completed_at TEXT,
            user_notes TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS content_sync_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            synced_at TEXT NOT NULL DEFAULT (datetime('now')),
            source TEXT NOT NULL,
            status TEXT NOT NULL,
            message TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_lesson_progress_status ON lesson_progress(status);
        """
    ),
    (
        4,
        r"""
        ALTER TABLE programs ADD COLUMN alias TEXT;
        """
    ),
    (
        5,
        r"""
        ALTER TABLE artifacts ADD COLUMN original_name TEXT;
        ALTER TABLE artifacts ADD COLUMN mime_type TEXT;
        ALTER TABLE artifacts ADD COLUMN description TEXT;
        ALTER TABLE artifacts ADD COLUMN status TEXT NOT NULL DEFAULT 'active';
        ALTER TABLE artifacts ADD COLUMN updated_at TEXT NOT NULL DEFAULT (datetime('now'));
        CREATE INDEX IF NOT EXISTS idx_artifacts_status ON artifacts(status);

        CREATE TABLE IF NOT EXISTS entity_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_type TEXT NOT NULL,
            source_id INTEGER NOT NULL,
            target_type TEXT NOT NULL,
            target_id INTEGER NOT NULL,
            relation TEXT NOT NULL DEFAULT 'related',
            note TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(source_type, source_id, target_type, target_id, relation)
        );
        CREATE INDEX IF NOT EXISTS idx_entity_links_source ON entity_links(source_type, source_id);
        CREATE INDEX IF NOT EXISTS idx_entity_links_target ON entity_links(target_type, target_id);

        CREATE TABLE IF NOT EXISTS entity_tags (
            entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
            PRIMARY KEY(entity_type, entity_id, tag_id)
        );
        CREATE INDEX IF NOT EXISTS idx_entity_tags_tag ON entity_tags(tag_id);

        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS import_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mode TEXT NOT NULL,
            manifest_sha256 TEXT,
            summary_json TEXT,
            status TEXT NOT NULL DEFAULT 'ok',
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    ),
    (
        6,
        r"""
        ALTER TABLE notes ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE journal_entries ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;
        UPDATE notes SET revision = 1 WHERE revision = 0;
        UPDATE journal_entries SET revision = 1 WHERE revision = 0;
        """
    ),
    (
        7,
        r"""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            password_algo TEXT NOT NULL DEFAULT 'pbkdf2_sha256',
            password_salt TEXT NOT NULL,
            password_iters INTEGER NOT NULL,
            display_name TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            last_login_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);
        CREATE INDEX IF NOT EXISTS idx_users_active ON users(is_active);

        CREATE TABLE IF NOT EXISTS auth_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            expires_at TEXT NOT NULL,
            revoked_at TEXT,
            last_seen_at TEXT,
            user_agent TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id);
        CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires ON auth_sessions(expires_at);

        INSERT OR IGNORE INTO app_settings(key, value) VALUES ('registration_enabled', '0');
        INSERT OR IGNORE INTO app_settings(key, value) VALUES ('course_access_default', 'all');
        """
    ),
    (
        8,
        r"""
        ALTER TABLE users ADD COLUMN email_verified_at TEXT;
        """
    ),
    (
        9,
        r"""
        -- Per-user ownership foundation. Existing single-user rows remain NULL until owner bootstrap assigns them.
        -- NOTE: profiles/learning_preferences remain singleton rows for now (local/owner compatibility).
        -- Multi-user profile rows will be introduced with the data-isolation migration when per-user routing is complete.
        ALTER TABLE profiles ADD COLUMN user_id INTEGER;
        ALTER TABLE learning_preferences ADD COLUMN user_id INTEGER;
        ALTER TABLE projects ADD COLUMN user_id INTEGER;
        ALTER TABLE notes ADD COLUMN user_id INTEGER;
        ALTER TABLE journal_entries ADD COLUMN user_id INTEGER;
        ALTER TABLE achievements ADD COLUMN user_id INTEGER;
        ALTER TABLE lesson_progress ADD COLUMN user_id INTEGER;
        ALTER TABLE self_checks ADD COLUMN user_id INTEGER;
        ALTER TABLE difficulties ADD COLUMN user_id INTEGER;
        ALTER TABLE artifacts ADD COLUMN user_id INTEGER;
        ALTER TABLE profile_skill_levels ADD COLUMN user_id INTEGER;
        ALTER TABLE entity_links ADD COLUMN user_id INTEGER;
        ALTER TABLE entity_tags ADD COLUMN user_id INTEGER;

        CREATE INDEX IF NOT EXISTS idx_profiles_user ON profiles(user_id);
        CREATE INDEX IF NOT EXISTS idx_learning_preferences_user ON learning_preferences(user_id);
        CREATE INDEX IF NOT EXISTS idx_projects_user ON projects(user_id);
        CREATE INDEX IF NOT EXISTS idx_notes_user ON notes(user_id);
        CREATE INDEX IF NOT EXISTS idx_journal_user ON journal_entries(user_id);
        CREATE INDEX IF NOT EXISTS idx_achievements_user ON achievements(user_id);
        CREATE INDEX IF NOT EXISTS idx_lesson_progress_user ON lesson_progress(user_id);
        CREATE INDEX IF NOT EXISTS idx_artifacts_user ON artifacts(user_id);
        CREATE INDEX IF NOT EXISTS idx_self_checks_user ON self_checks(user_id);
        CREATE INDEX IF NOT EXISTS idx_difficulties_user ON difficulties(user_id);
        CREATE INDEX IF NOT EXISTS idx_entity_links_user ON entity_links(user_id);
        CREATE INDEX IF NOT EXISTS idx_entity_tags_user ON entity_tags(user_id);
        CREATE INDEX IF NOT EXISTS idx_profile_skill_levels_user ON profile_skill_levels(user_id);
        """
    ),
    (
        10,
        r"""
        -- Make profile/preferences per-user (remove singleton CHECK id=1) while preserving row id=1.
        CREATE TABLE profiles_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER UNIQUE,
            display_name TEXT NOT NULL,
            goals TEXT,
            interests TEXT,
            constraints_text TEXT,
            preferred_rhythm TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO profiles_new(id, user_id, display_name, goals, interests, constraints_text, preferred_rhythm, created_at, updated_at)
        SELECT id, user_id, display_name, goals, interests, constraints_text, preferred_rhythm, created_at, updated_at FROM profiles;
        DROP TABLE profiles;
        ALTER TABLE profiles_new RENAME TO profiles;
        CREATE INDEX IF NOT EXISTS idx_profiles_user ON profiles(user_id);

        CREATE TABLE learning_preferences_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER UNIQUE,
            prefers_small_steps INTEGER NOT NULL DEFAULT 1,
            prefers_practice_first INTEGER NOT NULL DEFAULT 1,
            prefers_theory_first INTEGER NOT NULL DEFAULT 0,
            prefers_visual INTEGER NOT NULL DEFAULT 0,
            prefers_checklists INTEGER NOT NULL DEFAULT 1,
            notes TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO learning_preferences_new(id, user_id, prefers_small_steps, prefers_practice_first, prefers_theory_first, prefers_visual, prefers_checklists, notes, updated_at)
        SELECT id, user_id, prefers_small_steps, prefers_practice_first, prefers_theory_first, prefers_visual, prefers_checklists, notes, updated_at FROM learning_preferences;
        DROP TABLE learning_preferences;
        ALTER TABLE learning_preferences_new RENAME TO learning_preferences;
        CREATE INDEX IF NOT EXISTS idx_learning_preferences_user ON learning_preferences(user_id);

        -- Make lesson progress per-user. Legacy rows keep user_id NULL (local/owner-bound later by bootstrap).
        CREATE TABLE lesson_progress_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lesson_id INTEGER NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
            user_id INTEGER,
            status TEXT NOT NULL DEFAULT 'not_started',
            is_known INTEGER NOT NULL DEFAULT 0,
            is_unclear INTEGER NOT NULL DEFAULT 0,
            is_skipped INTEGER NOT NULL DEFAULT 0,
            is_paused INTEGER NOT NULL DEFAULT 0,
            last_viewed_at TEXT,
            completed_at TEXT,
            user_notes TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO lesson_progress_new(lesson_id, user_id, status, is_known, is_unclear, is_skipped, is_paused, last_viewed_at, completed_at, user_notes, updated_at)
        SELECT lesson_id, user_id, status, is_known, is_unclear, is_skipped, is_paused, last_viewed_at, completed_at, user_notes, updated_at FROM lesson_progress;
        DROP TABLE lesson_progress;
        ALTER TABLE lesson_progress_new RENAME TO lesson_progress;
        CREATE INDEX IF NOT EXISTS idx_lesson_progress_status ON lesson_progress(status);
        CREATE INDEX IF NOT EXISTS idx_lesson_progress_user ON lesson_progress(user_id);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_lesson_progress_user_lesson ON lesson_progress(user_id, lesson_id) WHERE user_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_lesson_progress_anon_lesson ON lesson_progress(lesson_id) WHERE user_id IS NULL;

        -- Make profile skill levels per-user.
        CREATE TABLE profile_skill_levels_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            skill_id INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
            user_id INTEGER,
            level INTEGER NOT NULL DEFAULT 0,
            evidence_note TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO profile_skill_levels_new(profile_id, skill_id, user_id, level, evidence_note, updated_at)
        SELECT profile_id, skill_id, user_id, level, evidence_note, updated_at FROM profile_skill_levels;
        DROP TABLE profile_skill_levels;
        ALTER TABLE profile_skill_levels_new RENAME TO profile_skill_levels;
        CREATE INDEX IF NOT EXISTS idx_profile_skill_levels_user ON profile_skill_levels(user_id);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_profile_skill_levels_user_skill ON profile_skill_levels(user_id, profile_id, skill_id) WHERE user_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_profile_skill_levels_anon_skill ON profile_skill_levels(profile_id, skill_id) WHERE user_id IS NULL;
        """
    ),
    (
        11,
        r"""
        -- Per-user links and tags: two users may link/tag the same shared lesson independently.
        CREATE TABLE entity_links_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_type TEXT NOT NULL,
            source_id INTEGER NOT NULL,
            target_type TEXT NOT NULL,
            target_id INTEGER NOT NULL,
            relation TEXT NOT NULL DEFAULT 'related',
            note TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            user_id INTEGER
        );
        INSERT INTO entity_links_new(id, source_type, source_id, target_type, target_id, relation, note, created_at, user_id)
        SELECT id, source_type, source_id, target_type, target_id, relation, note, created_at, user_id FROM entity_links;
        DROP TABLE entity_links;
        ALTER TABLE entity_links_new RENAME TO entity_links;
        CREATE INDEX IF NOT EXISTS idx_entity_links_source ON entity_links(source_type, source_id);
        CREATE INDEX IF NOT EXISTS idx_entity_links_target ON entity_links(target_type, target_id);
        CREATE INDEX IF NOT EXISTS idx_entity_links_user ON entity_links(user_id);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_entity_links_user ON entity_links(user_id, source_type, source_id, target_type, target_id, relation) WHERE user_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_entity_links_anon ON entity_links(source_type, source_id, target_type, target_id, relation) WHERE user_id IS NULL;

        CREATE TABLE entity_tags_new (
            entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
            user_id INTEGER
        );
        INSERT INTO entity_tags_new(entity_type, entity_id, tag_id, user_id)
        SELECT entity_type, entity_id, tag_id, user_id FROM entity_tags;
        DROP TABLE entity_tags;
        ALTER TABLE entity_tags_new RENAME TO entity_tags;
        CREATE INDEX IF NOT EXISTS idx_entity_tags_tag ON entity_tags(tag_id);
        CREATE INDEX IF NOT EXISTS idx_entity_tags_user ON entity_tags(user_id);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_entity_tags_user ON entity_tags(user_id, entity_type, entity_id, tag_id) WHERE user_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_entity_tags_anon ON entity_tags(entity_type, entity_id, tag_id) WHERE user_id IS NULL;
        """
    ),
]


class MigrationError(RuntimeError):
    pass


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    # Manual transaction control for atomic migrations.
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def get_current_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
    except sqlite3.OperationalError:
        return 0
    if row is None:
        return 0
    try:
        value = row["v"]
    except Exception:
        value = row[0] if row else 0
    return int(value or 0)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.OperationalError:
        return set()
    return {str(r[1]) for r in rows}


def _apply_migration(conn: sqlite3.Connection, version: int, sql: str) -> None:
    statements = [st.strip() for st in sql.split(';') if st.strip()]
    for st in statements:
        upper = st.lstrip().upper()
        # Idempotency for legacy/dev DBs where column may already exist.
        if upper.startswith("ALTER TABLE ") and " ADD COLUMN " in upper:
            parts = st.replace('\n', ' ').split()
            try:
                tbl = parts[2].strip('"`[]')
                col_idx = [p.upper() for p in parts].index('COLUMN') + 1
                col = parts[col_idx].strip('"`[],')
            except Exception:
                tbl, col = '', ''
            if tbl and col and col in _table_columns(conn, tbl):
                continue
        conn.execute(st)
    conn.execute("INSERT INTO schema_migrations(version) VALUES (?)", (version,))


def _has_user_data(conn: sqlite3.Connection) -> bool:
    candidates = ['notes', 'journal_entries', 'projects', 'achievements', 'profiles', 'artifacts']
    for t in candidates:
        try:
            row = conn.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone()
        except Exception:
            continue
        if row is not None:
            return True
    return False


def _is_brand_new_db(db_path: Path, conn: sqlite3.Connection, current: int) -> bool:
    if current != 0:
        return False
    return not _has_user_data(conn)


def _ensure_recovery_safe_for_migration(data_dir: Path) -> None:
    from app.storage.recovery import is_recovery_blocked, recovery_root

    blocked = is_recovery_blocked(data_dir)
    if blocked:
        raise MigrationError(
            "Обновление схемы остановлено: обнаружено заблокированное состояние recovery (.nzp-recovery/recovery-blocked.json). "
            "Сначала выполните ручной разбор/восстановление; автоматическое обновление схемы может помешать восстановлению."
        )
    rr = recovery_root(data_dir)
    if rr.exists():
        pending = [p for p in rr.iterdir() if p.is_dir() and p.name != 'quarantine']
        if pending:
            names = ', '.join(p.name for p in pending[:5])
            raise MigrationError(
                "Обновление схемы остановлено: обнаружены незавершённые recovery-операции "
                f"({len(pending)}: {names}). "
                "Сначала завершите/разрешите recovery без изменения схемы, затем повторите запуск."
            )


def _create_pre_migration_backup(*, data_dir: Path, backups_dir: Path, db_path: Path, from_version: int, to_version: int) -> Path:
    from app.storage.files import backup_data_dir
    label = f"pre-migration-v{from_version}-to-v{to_version}"
    return backup_data_dir(data_dir, backups_dir, label=label, db_path=db_path)


def migrate_db(db_path: Path, *, data_dir: Path | None = None, backups_dir: Path | None = None) -> list[int]:
    """Safely migrate DB schema to SCHEMA_VERSION.

    Safety properties:
    - takes storage lock (cross-process) for the data dir
    - refuses when DB version is newer than app supports (no data changes)
    - refuses when unresolved recovery markers/blocked state exist
    - creates verified pre-migration backup for existing/non-empty storage
    - applies each migration in an explicit BEGIN IMMEDIATE transaction
    - records schema version in the same transaction as migration SQL
    - rolls back failed migration transaction; already committed prior versions remain
    - runs integrity_check + foreign_key_check after applying pending migrations
    """
    from app.storage.locks import storage_lock

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    data_dir = Path(data_dir).resolve() if data_dir is not None else db_path.parent.parent.resolve()
    backups_dir = Path(backups_dir).resolve() if backups_dir is not None else (data_dir / 'backups')
    # backups_dir is validated/created by backup_data_dir when needed.

    with storage_lock(data_dir, timeout_seconds=30.0):
        conn = _connect(db_path)
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = FULL;")
            conn.execute("PRAGMA foreign_keys = ON;")

            current = get_current_version(conn)
            if current > SCHEMA_VERSION:
                raise MigrationError(
                    f"Версия схемы БД ({current}) новее поддерживаемой приложением ({SCHEMA_VERSION}). "
                    "Запуск остановлен без изменения данных. Обновите приложение."
                )

            pending = [(v, sql) for v, sql in MIGRATIONS if v > current]
            if not pending:
                return []

            _ensure_recovery_safe_for_migration(data_dir)

            brand_new = _is_brand_new_db(db_path, conn, current)
            if not brand_new:
                try:
                    _create_pre_migration_backup(
                        data_dir=data_dir,
                        backups_dir=backups_dir,
                        db_path=db_path,
                        from_version=current,
                        to_version=SCHEMA_VERSION,
                    )
                except Exception as e:
                    raise MigrationError(
                        "Миграция не начата: не удалось создать проверенную резервную копию перед обновлением схемы. "
                        f"Причина: {e}"
                    ) from e

            applied: list[int] = []
            for version, sql in pending:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    _apply_migration(conn, version, sql)
                    row = conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (version,)).fetchone()
                    if row is None:
                        raise MigrationError(f"Не удалось зафиксировать версию миграции {version}.")
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
                applied.append(version)

            # Post-migration basic integrity check (read-only).
            try:
                row = conn.execute("PRAGMA integrity_check").fetchone()
                if not row or row[0] != 'ok':
                    raise MigrationError(f"После миграции integrity_check вернул: {row[0] if row else None}")
                fk = conn.execute("PRAGMA foreign_key_check").fetchall()
                if fk:
                    raise MigrationError(f"После миграции обнаружены нарушения foreign key: {len(fk)}")
            except MigrationError:
                raise
            except Exception as e:
                raise MigrationError(f"Не удалось выполнить проверку после миграции: {e}") from e

            return applied
        finally:
            conn.close()


def apply_migrations(conn: sqlite3.Connection) -> list[int]:
    """Compatibility wrapper: apply pending migrations on an already-open connection.

    Prefer migrate_db() for normal startup/migration flow (handles backup/safety checks).
    """
    current = get_current_version(conn)
    pending = [(v, sql) for v, sql in MIGRATIONS if v > current]
    applied: list[int] = []
    for version, sql in pending:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _apply_migration(conn, version, sql)
            row = conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (version,)).fetchone()
            if row is None:
                raise MigrationError(f"Не удалось зафиксировать версию миграции {version}.")
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        applied.append(version)
    return applied
