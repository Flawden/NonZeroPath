from __future__ import annotations

import argparse
import getpass
import os
import sys

from app.config import get_settings
from app.services.auth_service import (
    AuthError,
    bootstrap_owner,
    get_user_by_email,
    get_user_by_id,
    revoke_all_user_sessions,
    set_user_password,
)
from app.storage.db import db_session
from app.storage.migrations import migrate_db


def _password_from_args(args: argparse.Namespace) -> str:
    env_name = (getattr(args, "password_env", "") or "").strip()
    if env_name:
        value = os.environ.get(env_name)
        if value is None:
            raise AuthError(f"Переменная окружения {env_name} не задана.")
        return value
    pw1 = getpass.getpass("Новый пароль: ")
    pw2 = getpass.getpass("Повторите пароль: ")
    if pw1 != pw2:
        raise AuthError("Пароли не совпадают.")
    return pw1


def _resolve_user_id(conn, *, email: str | None, user_id: int | None) -> int:
    if user_id is not None:
        row = get_user_by_id(conn, int(user_id))
        if row is None:
            raise AuthError("Пользователь не найден.")
        return int(row["id"])
    if email:
        row = get_user_by_email(conn, email)
        if row is None:
            raise AuthError("Пользователь не найден.")
        return int(row["id"])
    raise AuthError("Нужно указать --email или --user-id.")


def cmd_bootstrap_owner(args: argparse.Namespace) -> int:
    settings = get_settings()
    settings.ensure_data_dirs()
    migrate_db(settings.db_path, data_dir=settings.data_dir, backups_dir=settings.backups_dir)
    password = _password_from_args(args)
    with db_session(settings.db_path, immediate=True) as conn:
        owner_id = bootstrap_owner(conn, email=args.email, password=password, display_name=args.display_name)
    print(f"OWNER_CREATED id={owner_id} email={args.email.strip().lower()}")
    return 0


def cmd_reset_password(args: argparse.Namespace) -> int:
    settings = get_settings()
    settings.ensure_data_dirs()
    migrate_db(settings.db_path, data_dir=settings.data_dir, backups_dir=settings.backups_dir)
    password = _password_from_args(args)
    with db_session(settings.db_path, immediate=True) as conn:
        uid = _resolve_user_id(conn, email=getattr(args, "email", None), user_id=getattr(args, "user_id", None))
        set_user_password(conn, user_id=uid, password=password)
        revoke_all_user_sessions(conn, uid)
    print(f"PASSWORD_RESET user_id={uid} sessions_revoked=all")
    return 0


def cmd_revoke_sessions(args: argparse.Namespace) -> int:
    settings = get_settings()
    settings.ensure_data_dirs()
    migrate_db(settings.db_path, data_dir=settings.data_dir, backups_dir=settings.backups_dir)
    with db_session(settings.db_path, immediate=True) as conn:
        uid = _resolve_user_id(conn, email=getattr(args, "email", None), user_id=getattr(args, "user_id", None))
        revoke_all_user_sessions(conn, uid)
    print(f"SESSIONS_REVOKED user_id={uid}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.manage", description="Операторские команды NonZeroPath (без ручного SQL).")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("bootstrap-owner", help="Создать первого owner (если owner ещё не существует).")
    b.add_argument("--email", required=True)
    b.add_argument("--display-name", default="Owner")
    b.add_argument("--password-env", default="", help="Имя env-переменной с паролем (иначе безопасный prompt).")
    b.set_defaults(func=cmd_bootstrap_owner)

    r = sub.add_parser("reset-password", help="Сбросить пароль пользователя и отозвать все его сессии.")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--email")
    g.add_argument("--user-id", type=int)
    r.add_argument("--password-env", default="", help="Имя env-переменной с паролем (иначе безопасный prompt).")
    r.set_defaults(func=cmd_reset_password)

    rs = sub.add_parser("revoke-sessions", help="Отозвать все активные сессии пользователя.")
    g2 = rs.add_mutually_exclusive_group(required=True)
    g2.add_argument("--email")
    g2.add_argument("--user-id", type=int)
    rs.set_defaults(func=cmd_revoke_sessions)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except AuthError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
