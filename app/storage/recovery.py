from __future__ import annotations

import json
import os
import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from app.storage.files import atomic_write_text, safe_resolve_under, sha256_file, _is_safe_backup_relpath, _checked_root


RECOVERY_DIR_NAME = '.nzp-recovery'
BLOCKED_FILE = 'recovery-blocked.json'


class RecoveryError(RuntimeError):
    pass


class RecoveryBlockedError(RecoveryError):
    pass


def recovery_root(data_dir: Path) -> Path:
    return _checked_root(_checked_root(data_dir) / RECOVERY_DIR_NAME)


def _ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def _fsync_file(path: Path) -> None:
    with path.open('rb') as f:
        os.fsync(f.fileno())


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    with tmp.open('w', encoding='utf-8', newline='\n') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _sha256_text(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    obj = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(obj, dict):
        raise RecoveryError(f'Invalid recovery manifest: {path}')
    return obj


def _safe_rel_path(data_dir: Path, rel: str) -> Path:
    # strict relative path only
    if not isinstance(rel, str) or not rel.strip():
        raise RecoveryError('Recovery manifest has empty path')
    if rel.startswith('/') or rel.startswith('\\'):
        raise RecoveryError('Recovery manifest path must be relative')
    # windows drive / UNC
    if re.match(r'^[a-zA-Z]:', rel) or rel.startswith('\\\\'):
        raise RecoveryError('Recovery manifest path must be relative')
    if not _is_safe_backup_relpath(rel):
        raise RecoveryError("Unsafe recovery path")
    p = Path(rel)
    if p.is_absolute():
        raise RecoveryError('Recovery manifest absolute path is not allowed')
    if any(part in {'..', ''} for part in p.parts):
        # allow simple nested paths but no traversal/empty parts
        if any(part == '..' for part in p.parts):
            raise RecoveryError('Recovery manifest path traversal is not allowed')
    resolved = safe_resolve_under(_checked_root(data_dir), p)
    return resolved


import re


def _maybe_crash(point: str) -> None:
    # Test-only crash hook for real child-process crash/recovery tests.
    # Never enabled in normal operation.
    wanted = os.environ.get('NZP_CRASH_POINT', '').strip()
    if wanted and wanted == point:
        os._exit(99)


@dataclass
class PreparedFileOp:
    op_id: str
    op_dir: Path
    manifest_path: Path
    target_path: Path
    old_path: Path | None
    new_path: Path
    manifest: dict[str, Any]


def prepare_note_file_op(*, data_dir: Path, note_id: int | None, operation: str, target_rel_path: str,
                         expected_revision: int | None, old_content: str | None, new_content: str) -> PreparedFileOp:
    data_dir = Path(data_dir).resolve()
    target_path = _safe_rel_path(data_dir, target_rel_path)
    target_rel = target_path.relative_to(data_dir).as_posix()
    root = recovery_root(data_dir)
    _ensure_dir(root)
    op_id = uuid.uuid4().hex
    op_dir = root / f'note-{op_id}'
    op_dir.mkdir(parents=True, exist_ok=False)
    old_path = None
    if old_content is not None:
        old_path = op_dir / 'old.md'
        atomic_write_text(old_path, old_content)
    new_path = op_dir / 'new.md'
    atomic_write_text(new_path, new_content)
    manifest = {
        'version': 1,
        'op_id': op_id,
        'entity_type': 'note',
        'entity_id': note_id,
        'operation': operation,  # create/update
        'target_rel_path': target_rel,
        'expected_revision': expected_revision,
        'new_revision': (1 if operation == 'create' else (int(expected_revision) + 1 if expected_revision is not None else None)),
        'old_sha256': _sha256_text(old_content) if old_content is not None else None,
        'new_sha256': _sha256_text(new_content),
        'state': 'prepared',
        'created_at': datetime.now().isoformat(timespec='seconds'),
    }
    manifest_path = op_dir / 'manifest.json'
    _atomic_write_json(manifest_path, manifest)
    # fsync directory best-effort
    try:
        fd = os.open(str(op_dir), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass
    return PreparedFileOp(op_id=op_id, op_dir=op_dir, manifest_path=manifest_path, target_path=target_path, old_path=old_path, new_path=new_path, manifest=manifest)


def prepare_journal_file_op(*, data_dir: Path, entry_id: int | None, operation: str, target_rel_path: str,
                            expected_revision: int | None, old_content: str | None, new_content: str) -> PreparedFileOp:
    data_dir = Path(data_dir).resolve()
    target_path = _safe_rel_path(data_dir, target_rel_path)
    target_rel = target_path.relative_to(data_dir).as_posix()
    root = recovery_root(data_dir)
    _ensure_dir(root)
    op_id = uuid.uuid4().hex
    op_dir = root / f'journal-{op_id}'
    op_dir.mkdir(parents=True, exist_ok=False)
    old_path = None
    if old_content is not None:
        old_path = op_dir / 'old.md'
        atomic_write_text(old_path, old_content)
    new_path = op_dir / 'new.md'
    atomic_write_text(new_path, new_content)
    manifest = {
        'version': 1,
        'op_id': op_id,
        'entity_type': 'journal_entry',
        'entity_id': entry_id,
        'operation': operation,
        'target_rel_path': target_rel,
        'expected_revision': expected_revision,
        'new_revision': (1 if operation == 'create' else (int(expected_revision) + 1 if expected_revision is not None else None)),
        'old_sha256': _sha256_text(old_content) if old_content is not None else None,
        'new_sha256': _sha256_text(new_content),
        'state': 'prepared',
        'created_at': datetime.now().isoformat(timespec='seconds'),
    }
    manifest_path = op_dir / 'manifest.json'
    _atomic_write_json(manifest_path, manifest)
    try:
        fd = os.open(str(op_dir), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass
    return PreparedFileOp(op_id=op_id, op_dir=op_dir, manifest_path=manifest_path, target_path=target_path, old_path=old_path, new_path=new_path, manifest=manifest)


def mark_prepared_in_manifest(op: PreparedFileOp, **extra: Any) -> None:
    m = dict(op.manifest)
    m.update(extra)
    _atomic_write_json(op.manifest_path, m)
    op.manifest = m


def finalize_recovery_op(op: PreparedFileOp) -> None:
    # Only after DB/file consistency confirmed.
    try:
        if op.op_dir.exists():
            shutil.rmtree(op.op_dir, ignore_errors=False)
    except Exception:
        # leave for next recovery attempt; do not delete partially
        raise


def _quarantine_dir(data_dir: Path) -> Path:
    p = _checked_root(recovery_root(data_dir) / 'quarantine')
    _ensure_dir(p)
    return p


def _record_blocked(data_dir: Path, payload: dict[str, Any]) -> None:
    p = _checked_root(recovery_root(data_dir) / BLOCKED_FILE)
    existing = {}
    if p.exists():
        try:
            existing = _read_json(p)
        except Exception:
            existing = {'previous': 'unreadable'}
    items = existing.get('items') if isinstance(existing.get('items'), list) else []
    items.append(payload)
    existing['items'] = items
    existing['updated_at'] = datetime.now().isoformat(timespec='seconds')
    _atomic_write_json(p, existing)


def is_recovery_blocked(data_dir: Path) -> dict[str, Any] | None:
    p = _checked_root(recovery_root(data_dir) / BLOCKED_FILE)
    if not p.exists():
        return None
    try:
        return _read_json(p)
    except Exception:
        return {'items': [{'reason': 'unreadable_blocked_marker'}]}


def assert_not_recovery_blocked(data_dir: Path) -> None:
    blocked = is_recovery_blocked(data_dir)
    if blocked is not None:
        raise RecoveryBlockedError('Recovery blocked: ambiguous unfinished operations require manual review; dangerous mutations disabled')


def _file_sha256_or_none(path: Path) -> str | None:
    try:
        if not path.exists() or not path.is_file():
            return None
        return sha256_file(path)
    except Exception:
        return None


def _copy_quarantine(src: Path, name: str, data_dir: Path) -> str | None:
    if not src.exists():
        return None
    q = _quarantine_dir(data_dir) / f'{datetime.now().strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex[:8]}-{name}'
    q.parent.mkdir(parents=True, exist_ok=True)
    src = Path(src)
    # Never follow links while preserving evidence. The original remains in place.
    try:
        _checked_root(src)
        if src.is_dir():
            for parent, dirs, files in os.walk(src, followlinks=False):
                for name in dirs + files:
                    _checked_root(Path(parent) / name)
    except ValueError:
        return None
    if src.is_dir():
        shutil.copytree(src, q, dirs_exist_ok=False)
    else:
        shutil.copy2(src, q)
    return str(q)


def _load_manifest(op_dir: Path) -> dict[str, Any]:
    return _read_json(safe_resolve_under(op_dir, op_dir / 'manifest.json'))


def _validate_manifest(data_dir: Path, manifest: dict[str, Any], op_dir: Path) -> dict[str, Any]:
    required = ['version', 'op_id', 'entity_type', 'operation', 'target_rel_path', 'new_sha256', 'state']
    for k in required:
        if k not in manifest:
            raise RecoveryError(f'Missing manifest field: {k}')
    if manifest.get('version') != 1:
        raise RecoveryError('Unsupported recovery manifest version')
    if manifest.get('entity_type') not in {'note', 'journal_entry'}:
        raise RecoveryError('Unsupported entity_type in recovery manifest')
    if manifest.get('operation') not in {'create', 'update'}:
        raise RecoveryError('Unsupported operation in recovery manifest')
    # validate paths
    target = _safe_rel_path(data_dir, str(manifest['target_rel_path']))
    expected_folder = "notes" if manifest["entity_type"] == "note" else "journal"
    if target.parent != _checked_root(data_dir) / expected_folder or target.suffix.lower() != ".md":
        raise RecoveryError("Recovery target is not an entity Markdown file")
    manifest['_target_path'] = str(target)
    # ensure referenced payloads are inside op_dir
    for name in ('old.md', 'new.md', 'manifest.json'):
        p = op_dir / name
        if p.exists():
            safe_resolve_under(op_dir, p)
    # if old exists, hash must match when present
    old = op_dir / 'old.md'
    if old.exists():
        actual = _file_sha256_or_none(old)
        if manifest.get('old_sha256') and actual != manifest.get('old_sha256'):
            raise RecoveryError('Recovery old payload checksum mismatch')
    new = op_dir / 'new.md'
    if not new.exists():
        raise RecoveryError('Recovery new payload missing')
    actual_new = _file_sha256_or_none(new)
    if actual_new != manifest.get('new_sha256'):
        raise RecoveryError('Recovery new payload checksum mismatch')
    return manifest


def _recover_note_op(conn: sqlite3.Connection, data_dir: Path, op_dir: Path, manifest: dict[str, Any]) -> None:
    target = Path(manifest['_target_path'])
    note_id = manifest.get('entity_id')
    op = manifest['operation']
    expected_revision = manifest.get('expected_revision')
    new_revision = manifest.get('new_revision')
    old_sha = manifest.get('old_sha256')
    new_sha = manifest.get('new_sha256')
    new_payload = (op_dir / 'new.md').read_text(encoding='utf-8')
    old_payload = (op_dir / 'old.md').read_text(encoding='utf-8') if (op_dir / 'old.md').exists() else None

    row = None
    if note_id is not None:
        row = conn.execute('SELECT id, revision, file_path FROM notes WHERE id=?', (int(note_id),)).fetchone()
    # Heuristic for create when entity_id not stored: try by file_path
    if row is None and op == 'create':
        row = conn.execute('SELECT id, revision, file_path FROM notes WHERE file_path=?', (manifest['target_rel_path'],)).fetchone()
        if row is not None:
            note_id = int(row['id'])

    current_sha = _file_sha256_or_none(target)

    def cleanup():
        shutil.rmtree(op_dir, ignore_errors=False)

    def _known_hashes() -> set[str]:
        vals = {v for v in (old_sha, new_sha) if isinstance(v, str)}
        return vals

    def _quarantine_conflict(reason: str, **extra):
        q_cur = _copy_quarantine(target, f'note-{note_id}-current.md', data_dir) if target.exists() else None
        q_old = _copy_quarantine(op_dir / 'old.md', f'note-{note_id}-old.md', data_dir) if (op_dir/'old.md').exists() else None
        q_new = _copy_quarantine(op_dir / 'new.md', f'note-{note_id}-new.md', data_dir)
        payload = {'op_id': manifest['op_id'], 'entity_type': 'note', 'entity_id': note_id, 'reason': reason, 'current': q_cur, 'old': q_old, 'new': q_new, 'target': manifest['target_rel_path']}
        payload.update(extra)
        _record_blocked(data_dir, payload)
        raise RecoveryBlockedError(f'Ambiguous recovery state for note ({reason})')

    if op == 'create':
        committed = row is not None
        if committed:
            # committed create: ensure file has new content
            if current_sha == new_sha:
                cleanup(); return
            # Unexpected third version: do not destroy.
            if current_sha is not None and current_sha not in _known_hashes():
                _quarantine_conflict('conflicting_third_version_create_committed')
            # if file missing/different but DB committed, restore new
            atomic_write_text(target, new_payload)
            _maybe_crash('during_recovery')
            cleanup(); return
        else:
            # not committed: remove target if it matches new payload or is the created file
            if current_sha is None:
                cleanup(); return
            if current_sha == new_sha:
                # created file but DB missing => rollback file
                target.unlink()
                _maybe_crash('during_recovery')
                cleanup(); return
            if old_sha is not None and current_sha == old_sha:
                cleanup(); return
            # ambiguous / third version
            _quarantine_conflict('ambiguous_create_state')

    # update
    if row is None:
        # missing row is ambiguous for update
        _quarantine_conflict('missing_db_row_for_update')

    rev = int(row['revision'] or 0)
    committed = (new_revision is not None and rev == int(new_revision))
    not_committed = (expected_revision is not None and rev == int(expected_revision))

    if committed:
        if current_sha == new_sha:
            cleanup(); return
        if current_sha is not None and current_sha not in _known_hashes():
            _quarantine_conflict('conflicting_third_version_update_committed', revision=rev, expected_revision=expected_revision, new_revision=new_revision)
        # db committed but file not matching new -> restore new
        atomic_write_text(target, new_payload)
        _maybe_crash('during_recovery')
        if _file_sha256_or_none(target) != new_sha:
            raise RecoveryError('Failed to restore committed note content')
        cleanup(); return

    if not_committed:
        if current_sha == old_sha:
            cleanup(); return
        if old_payload is None:
            _quarantine_conflict('missing_old_payload', revision=rev, expected_revision=expected_revision, new_revision=new_revision)
        if current_sha is not None and current_sha not in _known_hashes():
            _quarantine_conflict('conflicting_third_version_update_not_committed', revision=rev, expected_revision=expected_revision, new_revision=new_revision)
        atomic_write_text(target, old_payload)
        _maybe_crash('during_recovery')
        if _file_sha256_or_none(target) != old_sha:
            raise RecoveryError('Failed to restore previous note content')
        cleanup(); return

    # ambiguous: revision neither expected nor new
    _quarantine_conflict('revision_mismatch_ambiguous', revision=rev, expected_revision=expected_revision, new_revision=new_revision)


def _recover_journal_op(conn: sqlite3.Connection, data_dir: Path, op_dir: Path, manifest: dict[str, Any]) -> None:
    target = Path(manifest['_target_path'])
    entry_id = manifest.get('entity_id')
    op = manifest['operation']
    expected_revision = manifest.get('expected_revision')
    new_revision = manifest.get('new_revision')
    old_sha = manifest.get('old_sha256')
    new_sha = manifest.get('new_sha256')
    new_payload = (op_dir / 'new.md').read_text(encoding='utf-8')
    old_payload = (op_dir / 'old.md').read_text(encoding='utf-8') if (op_dir / 'old.md').exists() else None

    row = None
    if entry_id is not None:
        row = conn.execute('SELECT id, revision, file_path FROM journal_entries WHERE id=?', (int(entry_id),)).fetchone()
    if row is None and op == 'create':
        row = conn.execute('SELECT id, revision, file_path FROM journal_entries WHERE file_path=?', (manifest['target_rel_path'],)).fetchone()
        if row is not None:
            entry_id = int(row['id'])

    current_sha = _file_sha256_or_none(target)

    def cleanup():
        shutil.rmtree(op_dir, ignore_errors=False)

    def _known_hashes() -> set[str]:
        return {v for v in (old_sha, new_sha) if isinstance(v, str)}

    def _quarantine_conflict(reason: str, **extra):
        q_cur = _copy_quarantine(target, f'journal-{entry_id}-current.md', data_dir) if target.exists() else None
        q_old = _copy_quarantine(op_dir / 'old.md', f'journal-{entry_id}-old.md', data_dir) if (op_dir/'old.md').exists() else None
        q_new = _copy_quarantine(op_dir / 'new.md', f'journal-{entry_id}-new.md', data_dir)
        payload = {'op_id': manifest['op_id'], 'entity_type': 'journal_entry', 'entity_id': entry_id, 'reason': reason, 'current': q_cur, 'old': q_old, 'new': q_new, 'target': manifest['target_rel_path']}
        payload.update(extra)
        _record_blocked(data_dir, payload)
        raise RecoveryBlockedError(f'Ambiguous recovery state for journal ({reason})')

    if op == 'create':
        committed = row is not None
        if committed:
            if current_sha == new_sha:
                cleanup(); return
            if current_sha is not None and current_sha not in _known_hashes():
                _quarantine_conflict('conflicting_third_version_create_committed')
            atomic_write_text(target, new_payload)
            _maybe_crash('during_recovery')
            cleanup(); return
        else:
            if current_sha is None:
                cleanup(); return
            if current_sha == new_sha:
                target.unlink(); _maybe_crash('during_recovery'); cleanup(); return
            if old_sha is not None and current_sha == old_sha:
                cleanup(); return
            _quarantine_conflict('ambiguous_create_state')

    if row is None:
        _quarantine_conflict('missing_db_row_for_update')

    rev = int(row['revision'] or 0)
    committed = (new_revision is not None and rev == int(new_revision))
    not_committed = (expected_revision is not None and rev == int(expected_revision))

    if committed:
        if current_sha == new_sha:
            cleanup(); return
        if current_sha is not None and current_sha not in _known_hashes():
            _quarantine_conflict('conflicting_third_version_update_committed', revision=rev, expected_revision=expected_revision, new_revision=new_revision)
        atomic_write_text(target, new_payload)
        _maybe_crash('during_recovery')
        if _file_sha256_or_none(target) != new_sha:
            raise RecoveryError('Failed to restore committed journal content')
        cleanup(); return

    if not_committed:
        if current_sha == old_sha:
            cleanup(); return
        if old_payload is None:
            _quarantine_conflict('missing_old_payload', revision=rev, expected_revision=expected_revision, new_revision=new_revision)
        if current_sha is not None and current_sha not in _known_hashes():
            _quarantine_conflict('conflicting_third_version_update_not_committed', revision=rev, expected_revision=expected_revision, new_revision=new_revision)
        atomic_write_text(target, old_payload)
        _maybe_crash('during_recovery')
        if _file_sha256_or_none(target) != old_sha:
            raise RecoveryError('Failed to restore previous journal content')
        cleanup(); return

    _quarantine_conflict('revision_mismatch_ambiguous', revision=rev, expected_revision=expected_revision, new_revision=new_revision)


def recover_pending_operations(*, db_path: Path, data_dir: Path) -> list[dict[str, Any]]:
    """Recover unfinished note/journal file+DB operations.

    Must be called under storage lock before normal mutations.
    """
    data_dir = _checked_root(data_dir)
    root = recovery_root(data_dir)
    root.mkdir(parents=True, exist_ok=True)

    # If previously blocked, fail closed until manual review.
    assert_not_recovery_blocked(data_dir)

    results: list[dict[str, Any]] = []
    entries = [p for p in root.iterdir() if p.name not in {'quarantine', BLOCKED_FILE}]
    for p in entries:
        try:
            _checked_root(p)
            if not p.is_dir(): raise ValueError("Unexpected recovery entry")
        except ValueError as exc:
            _record_blocked(data_dir, {'reason':'unsafe_recovery_entry','op_id':p.name})
            raise RecoveryBlockedError('Unsafe recovery entry; original preserved') from exc
    op_dirs = sorted(entries)
    if not op_dirs:
        return results

    conn = sqlite3.connect(Path(db_path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA busy_timeout = 5000;')
        for op_dir in op_dirs:
            manifest_path = op_dir / 'manifest.json'
            if not manifest_path.exists():
                # corrupted/incomplete marker dir: preserve and block
                q = _copy_quarantine(op_dir, f'corrupt-opdir-{op_dir.name}', data_dir)
                _record_blocked(data_dir, {'op_id': op_dir.name, 'reason': 'missing_manifest', 'quarantine': q})
                raise RecoveryBlockedError('Corrupted recovery marker: missing manifest')
            try:
                manifest = _validate_manifest(data_dir, _load_manifest(op_dir), op_dir)
            except RecoveryBlockedError:
                raise
            except Exception as e:
                q = _copy_quarantine(op_dir, f'corrupt-opdir-{op_dir.name}', data_dir)
                _record_blocked(data_dir, {'op_id': op_dir.name, 'reason': 'invalid_manifest', 'error': str(e), 'quarantine': q})
                raise RecoveryBlockedError(f'Corrupted recovery marker: {e}') from e

            entity_type = manifest['entity_type']
            if entity_type == 'note':
                _recover_note_op(conn, data_dir, op_dir, manifest)
            elif entity_type == 'journal_entry':
                _recover_journal_op(conn, data_dir, op_dir, manifest)
            else:
                raise RecoveryBlockedError('Unsupported recovery entity type')
            results.append({'op_id': manifest.get('op_id'), 'entity_type': entity_type, 'recovered': True})
        return results
    finally:
        conn.close()
