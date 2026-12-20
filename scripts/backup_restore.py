from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import get_settings
from app.storage.files import backup_data_dir, verify_backup_dir, restore_backup, finalize_interrupted_restore


def _resolve_data_dir(args) -> Path:
    if args.data_dir:
        return Path(args.data_dir).absolute()
    s = get_settings()
    return Path(s.data_dir).absolute()


def cmd_backup(args) -> int:
    s = get_settings()
    data_dir = _resolve_data_dir(args)
    backups_dir = Path(args.backups_dir).absolute() if args.backups_dir else data_dir / "backups"
    db_path = data_dir / 'db' / 'app.db'
    out = backup_data_dir(data_dir, backups_dir, label=args.label or 'manual', db_path=db_path if db_path.exists() else None)
    print(str(out))
    return 0


def cmd_verify(args) -> int:
    backup_dir = Path(args.backup).absolute()
    errors = verify_backup_dir(backup_dir)
    if errors:
        print('INVALID')
        for e in errors:
            print(f'- {e}')
        return 2
    print('OK')
    return 0


def cmd_restore(args) -> int:
    if not args.yes:
        print('Restore is destructive to current live data_dir state. Re-run with --yes --confirm RESTORE.', file=sys.stderr)
        return 3
    if args.confirm != 'RESTORE':
        print('Missing --confirm RESTORE', file=sys.stderr)
        return 3
    s = get_settings()
    data_dir = _resolve_data_dir(args)
    backup_dir = Path(args.backup).absolute()
    pre = Path(args.pre_restore_dir).absolute() if args.pre_restore_dir else (data_dir.parent / 'pre-restore-backups')
    safety = restore_backup(backup_dir, data_dir, pre, timeout_seconds=float(args.timeout))
    print(f'RESTORED_OK safety_backup={safety}')
    return 0


def cmd_finalize(args) -> int:
    data_dir = _resolve_data_dir(args)
    pre = Path(args.pre_restore_dir).absolute() if args.pre_restore_dir else (data_dir.parent / 'pre-restore-backups')
    res = finalize_interrupted_restore(data_dir, pre)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get('status') != 'blocked' else 4


def main() -> int:
    p = argparse.ArgumentParser(description='NonZeroPath local backup/verify/restore tool (local only).')
    sub = p.add_subparsers(dest='cmd', required=True)

    b = sub.add_parser('backup', help='Create verified backup')
    b.add_argument('--data-dir')
    b.add_argument('--backups-dir')
    b.add_argument('--label', default='manual')
    b.set_defaults(func=cmd_backup)

    v = sub.add_parser('verify', help='Verify backup directory')
    v.add_argument('backup')
    v.set_defaults(func=cmd_verify)

    r = sub.add_parser('restore', help='Restore backup (requires explicit confirmation)')
    r.add_argument('backup')
    r.add_argument('--data-dir')
    r.add_argument('--pre-restore-dir')
    r.add_argument('--timeout', default='10')
    r.add_argument('--yes', action='store_true')
    r.add_argument('--confirm')
    r.set_defaults(func=cmd_restore)

    f = sub.add_parser('finalize-interrupted-restore', help='Conservatively finalize interrupted restore state')
    f.add_argument('--data-dir')
    f.add_argument('--pre-restore-dir')
    f.set_defaults(func=cmd_finalize)

    args = p.parse_args()
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
