from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

PBKDF2_ALGO = "pbkdf2_sha256"
PBKDF2_ITERS = 600000  # stdlib PBKDF2-HMAC-SHA256; per-user params allow future increases
SALT_BYTES = 16
SESSION_TOKEN_BYTES = 32
DEFAULT_SESSION_DAYS = 30


class AuthError(ValueError):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _dt(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_dt(value: str) -> datetime:
    v = (value or "").strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_email(email: str) -> str:
    value = (email or "").strip().lower()
    if not value or "@" not in value or len(value) > 254 or any(ch.isspace() for ch in value):
        raise AuthError("Некорректный email.")
    local, _, domain = value.partition("@")
    if not local or not domain or "." not in domain:
        raise AuthError("Некорректный email.")
    return value


def normalize_display_name(name: str) -> str:
    value = " ".join((name or "").strip().split())
    if not value:
        raise AuthError("Имя пользователя не может быть пустым.")
    if len(value) > 80:
        raise AuthError("Имя пользователя слишком длинное.")
    return value


def validate_password(password: str) -> str:
    value = password or ""
    if len(value) < 10:
        raise AuthError("Пароль должен содержать минимум 10 символов.")
    if len(value) > 256:
        raise AuthError("Пароль слишком длинный.")
    return value


def hash_password(password: str, *, iterations: int = PBKDF2_ITERS) -> dict[str, str | int]:
    validate_password(password)
    salt = os.urandom(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return {
        "password_hash": base64.b64encode(digest).decode("ascii"),
        "password_salt": base64.b64encode(salt).decode("ascii"),
        "password_algo": PBKDF2_ALGO,
        "password_iters": iterations,
    }


def verify_password(password: str, *, password_hash: str, password_salt: str, password_algo: str, password_iters: int) -> bool:
    if (password_algo or "") != PBKDF2_ALGO:
        return False
    try:
        salt = base64.b64decode(password_salt.encode("ascii"))
        expected = base64.b64decode(password_hash.encode("ascii"))
        iterations = int(password_iters)
    except Exception:
        return False
    if iterations < 100000 or not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


@dataclass(frozen=True)
class User:
    id: int
    email: str
    display_name: str
    role: str
    is_active: bool


def _row_to_user(row: sqlite3.Row | None) -> User | None:
    if row is None:
        return None
    return User(
        id=int(row["id"]),
        email=str(row["email"]),
        display_name=str(row["display_name"]),
        role=str(row["role"]),
        is_active=bool(row["is_active"]),
    )


def get_user_by_email(conn: sqlite3.Connection, email: str) -> sqlite3.Row | None:
    norm = normalize_email(email)
    return conn.execute("SELECT * FROM users WHERE lower(email)=lower(?)", (norm,)).fetchone()


def get_user_by_id(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()


def count_users(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
    return int(row[0]) if row else 0


def has_owner(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM users WHERE role='owner' LIMIT 1").fetchone()
    return row is not None


def create_user(conn: sqlite3.Connection, *, email: str, password: str, display_name: str, role: str = "user", is_active: bool = True) -> int:
    norm_email = normalize_email(email)
    name = normalize_display_name(display_name)
    role_value = role if role in {"user", "owner"} else "user"
    pwd = hash_password(password)
    try:
        cur = conn.execute(
            """
            INSERT INTO users(email, password_hash, password_algo, password_salt, password_iters, display_name, role, is_active)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                norm_email,
                pwd["password_hash"],
                pwd["password_algo"],
                pwd["password_salt"],
                pwd["password_iters"],
                name,
                role_value,
                1 if is_active else 0,
            ),
        )
    except sqlite3.IntegrityError as e:
        raise AuthError("Пользователь с таким email уже существует.") from e
    return int(cur.lastrowid)


def authenticate_user(conn: sqlite3.Connection, *, email: str, password: str) -> User:
    row = get_user_by_email(conn, email)
    if row is None or not bool(row["is_active"]):
        raise AuthError("Неверный email или пароль.")
    ok = verify_password(
        password,
        password_hash=str(row["password_hash"] or ""),
        password_salt=str(row["password_salt"] or ""),
        password_algo=str(row["password_algo"] or ""),
        password_iters=int(row["password_iters"] or 0),
    )
    if not ok:
        raise AuthError("Неверный email или пароль.")
    conn.execute("UPDATE users SET last_login_at=datetime('now'), updated_at=datetime('now') WHERE id=?", (int(row["id"]),))
    user = _row_to_user(row)
    assert user is not None
    return user


def _hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(conn: sqlite3.Connection, *, user_id: int, days: int = DEFAULT_SESSION_DAYS, user_agent: str | None = None) -> str:
    token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
    token_hash = _hash_session_token(token)
    now = utc_now()
    expires = now + timedelta(days=max(1, int(days)))
    conn.execute(
        """
        INSERT INTO auth_sessions(user_id, token_hash, created_at, expires_at, last_seen_at, user_agent)
        VALUES (?,?,?,?,?,?)
        """,
        (int(user_id), token_hash, _dt(now), _dt(expires), _dt(now), (user_agent or "")[:500] or None),
    )
    return token


def get_session_user(conn: sqlite3.Connection, token: str) -> User | None:
    raw = (token or "").strip()
    if not raw:
        return None
    row = conn.execute(
        """
        SELECT s.id AS session_id, s.expires_at, s.revoked_at, u.*
        FROM auth_sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_hash=?
        """,
        (_hash_session_token(raw),),
    ).fetchone()
    if row is None:
        return None
    if row["revoked_at"]:
        return None
    try:
        expires = _parse_dt(str(row["expires_at"]))
    except Exception:
        return None
    if expires <= utc_now():
        return None
    if not bool(row["is_active"]):
        return None
    conn.execute("UPDATE auth_sessions SET last_seen_at=datetime('now') WHERE id=?", (int(row["session_id"]),))
    return User(id=int(row["id"]), email=str(row["email"]), display_name=str(row["display_name"]), role=str(row["role"]), is_active=True)


def revoke_session(conn: sqlite3.Connection, token: str) -> None:
    raw = (token or "").strip()
    if not raw:
        return
    conn.execute(
        "UPDATE auth_sessions SET revoked_at=datetime('now') WHERE token_hash=? AND revoked_at IS NULL",
        (_hash_session_token(raw),),
    )


def revoke_all_user_sessions(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute(
        "UPDATE auth_sessions SET revoked_at=datetime('now') WHERE user_id=? AND revoked_at IS NULL",
        (int(user_id),),
    )


def set_user_password(conn: sqlite3.Connection, *, user_id: int, password: str) -> None:
    row = get_user_by_id(conn, user_id)
    if row is None:
        raise AuthError("Пользователь не найден.")
    pwd = hash_password(password)
    conn.execute(
        """
        UPDATE users
        SET password_hash=?, password_algo=?, password_salt=?, password_iters=?, updated_at=datetime('now')
        WHERE id=?
        """,
        (pwd["password_hash"], pwd["password_algo"], pwd["password_salt"], pwd["password_iters"], int(user_id)),
    )


def registration_enabled(conn: sqlite3.Connection) -> bool:
    return (get_setting(conn, "registration_enabled", "0") or "0") == "1"


def set_registration_enabled(conn: sqlite3.Connection, enabled: bool) -> None:
    set_setting(conn, "registration_enabled", "1" if enabled else "0")


def count_owners(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM users WHERE role='owner'").fetchone()
    return int(row[0]) if row else 0


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    if row is None:
        return default
    return str(row["value"])


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_settings(key, value, updated_at) VALUES (?,?,datetime('now')) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
        (key, str(value)),
    )


def bootstrap_owner(conn: sqlite3.Connection, *, email: str, password: str, display_name: str = "Owner") -> int:
    """Create the initial owner if no owner exists and bind legacy single-user data to them."""
    existing = conn.execute("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1").fetchone()
    if existing is not None:
        raise AuthError("Owner уже существует.")
    user_id = create_user(conn, email=email, password=password, display_name=display_name, role="owner", is_active=True)
    set_setting(conn, "owner_user_id", str(user_id))
    bind_legacy_data_to_owner(conn, user_id)
    return user_id


def bind_legacy_data_to_owner(conn: sqlite3.Connection, owner_user_id: int) -> None:
    """Attach existing single-user rows (user_id IS NULL) to owner. Idempotent."""
    owner_id = int(owner_user_id)
    # Personal tables with direct user ownership.
    for table in (
        "projects",
        "notes",
        "journal_entries",
        "achievements",
        "lesson_progress",
        "self_checks",
        "difficulties",
        "artifacts",
        "entity_links",
    ):
        conn.execute(f"UPDATE {table} SET user_id=? WHERE user_id IS NULL", (owner_id,))

    # Singleton profile/preferences: keep row id=1 as owner profile when present.
    conn.execute("UPDATE profiles SET user_id=? WHERE id=1 AND user_id IS NULL", (owner_id,))
    conn.execute("UPDATE learning_preferences SET user_id=? WHERE id=1 AND user_id IS NULL", (owner_id,))
    conn.execute("UPDATE profile_skill_levels SET user_id=? WHERE profile_id=1 AND user_id IS NULL", (owner_id,))

    # Tags/links from legacy rows: assign ownership for rows still NULL.
    conn.execute("UPDATE entity_tags SET user_id=? WHERE user_id IS NULL", (owner_id,))

    # Safety: if any profile row exists without owner binding (non-id=1 legacy), bind to owner.
    conn.execute("UPDATE profiles SET user_id=? WHERE user_id IS NULL", (owner_id,))
    conn.execute("UPDATE learning_preferences SET user_id=? WHERE user_id IS NULL", (owner_id,))
    conn.execute("UPDATE profile_skill_levels SET user_id=? WHERE user_id IS NULL", (owner_id,))

    # Content-review hints are per-user: move legacy anonymous hints to the owner.
    legacy_reviews = [
        (key, key[len("content.review."):])
        for (key,) in conn.execute("SELECT key FROM app_settings WHERE key LIKE 'content.review.%'")
        if key[len("content.review."):].isdigit()
    ]
    for old_key, lesson_id in legacy_reviews:
        conn.execute(
            "UPDATE app_settings SET key=? WHERE key=?",
            (f"content.review.u{owner_id}.{lesson_id}", old_key),
        )

