from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from app.storage.files import safe_resolve_under, sha256_file
from app.storage.recovery import recovery_root, is_recovery_blocked


SEVERITY_ORDER = {'critical': 3, 'warning': 2, 'info': 1}


@dataclass
class IntegrityIssue:
    category: str
    severity: str  # critical|warning|info
    message: str
    entity: str | None = None
    identifier: str | int | None = None
    action: str | None = None
    recoverable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _issue(issues: list[IntegrityIssue], **kw):
    issues.append(IntegrityIssue(**kw))


def _safe_rel(data_dir: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(data_dir.resolve()).as_posix()
    except Exception:
        return str(path)


def _check_sqlite(conn: sqlite3.Connection, issues: list[IntegrityIssue], stats: dict[str, Any]) -> tuple[bool, bool]:
    """Returns (checks_executed_ok, findings_ok).

    checks_executed_ok=False means mandatory check could not be completed.
    findings_ok=False means check ran but found problems.
    """
    executed_ok = True
    findings_ok = True
    try:
        row = conn.execute('PRAGMA integrity_check').fetchone()
        res = row[0] if row else None
        stats['sqlite_integrity_check'] = res
        if res != 'ok':
            findings_ok = False
            _issue(issues, category='sqlite_integrity', severity='critical',
                   message=f'SQLite integrity_check reported: {res}',
                   action='Остановить работу с данными, сделать резервную копию вне приложения, выполнить ручную проверку/восстановление.')
    except Exception as e:
        executed_ok = False
        stats['sqlite_integrity_check'] = f'error:{type(e).__name__}'
        _issue(issues, category='sqlite_integrity', severity='critical',
               message=f'Не удалось выполнить PRAGMA integrity_check: {type(e).__name__}',
               action='Проверить файл БД вручную; резервное копирование/восстановление только после анализа.')
    try:
        fk_rows = conn.execute('PRAGMA foreign_key_check').fetchall()
        stats['foreign_key_violations'] = len(fk_rows)
        for r in fk_rows[:50]:
            findings_ok = False
            table = r[0] if len(r) > 0 else None
            rowid = r[1] if len(r) > 1 else None
            parent = r[2] if len(r) > 2 else None
            _issue(issues, category='foreign_key', severity='critical',
                   message=f'Нарушение внешнего ключа: table={table} rowid={rowid} parent={parent}',
                   entity=str(table) if table else None, identifier=rowid,
                   action='Не удалять данные автоматически. Проверить связи вручную и восстановить из проверенной резервной копии при необходимости.')
        if len(fk_rows) > 50:
            _issue(issues, category='foreign_key', severity='critical',
                   message=f'Дополнительно нарушений foreign key: {len(fk_rows)-50} (показаны первые 50).')
    except Exception as e:
        executed_ok = False
        stats['foreign_key_violations'] = f'error:{type(e).__name__}'
        _issue(issues, category='foreign_key', severity='critical',
               message=f'Не удалось выполнить PRAGMA foreign_key_check: {type(e).__name__}',
               action='Проверить БД вручную.')
    return executed_ok, findings_ok


def _check_entity_files(conn: sqlite3.Connection, data_dir: Path, issues: list[IntegrityIssue], stats: dict[str, Any]) -> None:
    referenced: set[str] = set()
    for table, entity in (('notes', 'note'), ('journal_entries', 'journal_entry')):
        rows = conn.execute(f'SELECT id, file_path, revision FROM {table}').fetchall()
        stats[f'{table}_rows'] = len(rows)
        for row in rows:
            raw = row['file_path']
            row_id = int(row['id'])
            if not raw:
                _issue(issues, category='missing_path', severity='critical',
                       message=f'{entity} имеет пустой file_path.', entity=entity, identifier=row_id,
                       action='Восстановить путь/файл из проверенной резервной копии или recovery-копии вручную.')
                continue
            p = Path(raw)
            if not p.is_absolute():
                p = data_dir / p
            try:
                resolved = safe_resolve_under(data_dir, p)
            except Exception as e:
                _issue(issues, category='unsafe_path', severity='critical',
                       message=f'{entity} имеет небезопасный/некорректный путь ({raw}): {type(e).__name__}',
                       entity=entity, identifier=row_id,
                       action='Не использовать этот путь автоматически. Проверить запись и восстановить безопасный путь вручную.')
                continue
            referenced.add(resolved.resolve().as_posix().lower())
            if not resolved.exists():
                _issue(issues, category='missing_file', severity='critical',
                       message=f'Отсутствует Markdown-файл для {entity} id={row_id} ({_safe_rel(data_dir, resolved)}).',
                       entity=entity, identifier=row_id,
                       action='Восстановить файл из резервной копии/recovery quarantine вручную. Не удалять запись БД автоматически.')
            elif not resolved.is_file():
                _issue(issues, category='missing_file', severity='critical',
                       message=f'Путь {entity} id={row_id} не является файлом ({_safe_rel(data_dir, resolved)}).',
                       entity=entity, identifier=row_id,
                       action='Проверить хранилище вручную.')

    # Orphans
    orphan_count = 0
    for sub, entity in (('notes', 'note'), ('journal', 'journal_entry')):
        root = data_dir / sub
        if not root.exists():
            continue
        for f in root.rglob('*'):
            if not f.is_file():
                continue
            if f.name.startswith('.') or f.suffix.lower() in {'.tmp', '.bak'}:
                continue
            try:
                resolved = safe_resolve_under(data_dir, f).resolve()
            except Exception as e:
                _issue(issues, category='unsafe_path', severity='critical',
                       message=f'Обнаружен небезопасный путь файла ({_safe_rel(data_dir, f)}): {type(e).__name__}',
                       entity=entity, identifier=_safe_rel(data_dir, f),
                       action='Проверить файл вручную; автоматическое удаление запрещено.')
                continue
            if resolved.as_posix().lower() not in referenced:
                orphan_count += 1
                _issue(issues, category='orphan_file', severity='warning',
                       message=f'Файл без записи в БД: {_safe_rel(data_dir, resolved)}',
                       entity=entity, identifier=_safe_rel(data_dir, resolved),
                       action='Проверить вручную. Это может быть остаток аварии; не удалять автоматически.', recoverable=True)
    stats['orphan_files'] = orphan_count


def _check_attachments(conn, data_dir, issues, stats):
    from app.services.artifact_service import MANAGED_KIND, managed_path, verified_bytes
    from app.storage.files import _is_reparse_point
    referenced = set()
    count = 0
    for row in conn.execute('SELECT * FROM artifacts'):
        count += 1
        try:
            if row['kind'] == MANAGED_KIND:
                path = managed_path(data_dir, row['relative_path'])
                referenced.add(path)
                verified_bytes(data_dir, row)
            else:
                # Legacy records are not changed; their existence is still checked.
                path = safe_resolve_under(data_dir, Path(row['relative_path']))
                referenced.add(path)
                if not path.is_file(): raise ValueError('Файл старого вложения отсутствует')
                _issue(issues, category='legacy_attachment', severity='info', message='Старое вложение: формат не проверен', entity='artifact', identifier=row['id'])
        except (ValueError, OSError, TypeError) as exc:
            _issue(issues, category='artifact_integrity', severity='critical', message=f'Вложение #{row["id"]}: {exc}', entity='artifact', identifier=row['id'], action='Проверить и восстановить из резервной копии. Не удалять автоматически.')
    stats['artifacts_rows'] = count
    orphan_count = 0
    def scan_error(exc):
        _issue(issues, category='artifact_integrity', severity='critical', message=f'Не удалось проверить каталог вложений: {exc}', entity='artifact')
    try:
        root = safe_resolve_under(data_dir, Path('artifacts'))
        if not root.exists():
            stats['artifact_orphans'] = 0
            return
        for directory, dirs, names in os.walk(root, followlinks=False, onerror=scan_error):
            for name in list(dirs):
                p=Path(directory)/name
                if p.is_symlink() or _is_reparse_point(p):
                    dirs.remove(name);scan_error(ValueError('Небезопасный каталог вложений'))
            for name in names:
                p=Path(directory)/name
                try:
                    path=safe_resolve_under(data_dir,p)
                    if not path.is_file():raise ValueError('Необычный тип файла')
                    if path not in referenced:
                        orphan_count += 1
                        _issue(issues, category='artifact_orphan', severity='warning', message=f'Файл вложения без записи: {path.relative_to(data_dir).as_posix()}', entity='artifact', identifier=path.relative_to(data_dir).as_posix(), action='Сохранить для ручного разбора; автоматическое удаление запрещено.', recoverable=True)
                except (ValueError,OSError) as exc:scan_error(exc)
    except (ValueError,OSError) as exc:scan_error(exc)
    stats['artifact_orphans'] = orphan_count


def _check_content_hash_limitation(issues: list[IntegrityIssue], stats: dict[str, Any]) -> None:
    # Schema currently does not store content hashes for notes/journal markdown.
    stats['content_hash_check'] = 'not_supported'
    _issue(issues, category='checksum_limitation', severity='info',
           message='Проверка контрольных сумм Markdown относительно БД не выполнена: схема не хранит хэши содержимого заметок/дневника.',
           action='Ограничение текущей схемы. Для полной проверки нужны сохранённые контрольные суммы (вне текущего блока).')


def _check_temp_artifacts(data_dir: Path, issues: list[IntegrityIssue], stats: dict[str, Any]) -> None:
    temp_count = 0
    for root, dirs, files in os.walk(data_dir):
        root_path = Path(root)
        # skip recovery quarantine contents from temp warning spam? they are evidence, reported separately
        for name in files:
            p = root_path / name
            lname = name.lower()
            if lname.endswith('.tmp') or lname.startswith('.tmp-') or '.tmp' in lname:
                # ignore internal lock files? they are not temp content
                temp_count += 1
                _issue(issues, category='temp_artifact', severity='warning',
                       message=f'Обнаружен временный/остаточный файл: {_safe_rel(data_dir, p)}',
                       action='Проверить, не относится ли файл к незавершённой операции. Удаление только вручную после проверки.')
        for name in dirs:
            if name.startswith('.tmp-') or name.startswith('.restore-'):
                temp_count += 1
                _issue(issues, category='temp_artifact', severity='warning',
                       message=f'Обнаружен временный каталог: {_safe_rel(data_dir, root_path / name)}',
                       action='Проверить содержимое вручную; не удалять автоматически.')
    stats['temp_artifacts'] = temp_count


def _load_manifest(path: Path) -> dict[str, Any] | None:
    try:
        obj = json.loads(path.read_text(encoding='utf-8'))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _check_recovery(data_dir: Path, issues: list[IntegrityIssue], stats: dict[str, Any]) -> None:
    root = recovery_root(data_dir)
    blocked = is_recovery_blocked(data_dir)
    stats['recovery_blocked'] = bool(blocked)
    stats['recovery_pending_ops'] = 0
    stats['recovery_quarantine_items'] = 0

    if blocked:
        items = blocked.get('items') if isinstance(blocked, dict) and isinstance(blocked.get('items'), list) else []
        _issue(issues, category='recovery_blocked', severity='critical',
               message=f'Хранилище заблокировано после неоднозначного/повреждённого recovery (записей: {len(items)}).',
               action='Требуется ручной разбор quarantine и recovery-blocked.json. Опасные мутации и backup должны быть заблокированы до разрешения.', recoverable=True)
        for item in items[:20]:
            if isinstance(item, dict):
                _issue(issues, category='recovery_blocked_detail', severity='critical',
                       message=f"Recovery blocked detail: op={item.get('op_id')} entity={item.get('entity_type')} reason={item.get('reason')}",
                       entity=str(item.get('entity_type')) if item.get('entity_type') else None,
                       identifier=item.get('entity_id') or item.get('op_id'),
                       action='Проверить quarantine/версии вручную.', recoverable=True)

    if not root.exists():
        return

    quarantine = root / 'quarantine'
    if quarantine.exists():
        qfiles = [p for p in quarantine.rglob('*') if p.is_file()]
        stats['recovery_quarantine_items'] = len(qfiles)
        if qfiles:
            _issue(issues, category='recovery_quarantine', severity='warning',
                   message=f'В карантине recovery обнаружены файлы: {len(qfiles)}.',
                   action='Проверить карантин вручную. Файлы могут содержать доступные для восстановления версии.', recoverable=True)

    for op_dir in sorted([p for p in root.iterdir() if p.is_dir() and p.name != 'quarantine']):
        stats['recovery_pending_ops'] += 1
        manifest_path = op_dir / 'manifest.json'
        if not manifest_path.exists():
            _issue(issues, category='recovery_marker_corrupt', severity='critical',
                   message=f'Незавершённая recovery-операция без manifest: {_safe_rel(data_dir, op_dir)}',
                   action='Не удалять автоматически. Требуется ручной разбор; backup/mutations должны быть заблокированы.', recoverable=True)
            continue
        manifest = _load_manifest(manifest_path)
        if manifest is None:
            _issue(issues, category='recovery_marker_corrupt', severity='critical',
                   message=f'Повреждённый recovery manifest: {_safe_rel(data_dir, manifest_path)}',
                   action='Не удалять автоматически. Требуется ручной разбор.', recoverable=True)
            continue

        # basic path safety
        target_rel = manifest.get('target_rel_path')
        try:
            if not isinstance(target_rel, str) or not target_rel:
                raise ValueError('empty target_rel_path')
            safe_resolve_under(data_dir, data_dir / target_rel)
        except Exception as e:
            _issue(issues, category='unsafe_path', severity='critical',
                   message=f'Recovery manifest содержит небезопасный путь: {_safe_rel(data_dir, manifest_path)} ({type(e).__name__})',
                   action='Не выполнять восстановление/удаление автоматически. Ручной разбор.', recoverable=True)
            continue

        new_path = op_dir / 'new.md'
        old_path = op_dir / 'old.md'
        if not new_path.exists():
            _issue(issues, category='recovery_payload_missing', severity='critical',
                   message=f'Отсутствует recovery payload new.md: {_safe_rel(data_dir, op_dir)}',
                   action='Операция неоднозначна. Нужен ручной разбор; не удалять marker.', recoverable=True)
        else:
            actual = sha256_file(new_path)
            expected = manifest.get('new_sha256')
            if isinstance(expected, str) and actual != expected:
                _issue(issues, category='recovery_checksum_mismatch', severity='critical',
                       message=f'Контрольная сумма new payload не совпадает: {_safe_rel(data_dir, op_dir)}',
                       action='Payload повреждён/подменён. Ручной разбор; автоматическое восстановление небезопасно.', recoverable=True)
        if old_path.exists():
            actual_old = sha256_file(old_path)
            expected_old = manifest.get('old_sha256')
            if isinstance(expected_old, str) and actual_old != expected_old:
                _issue(issues, category='recovery_checksum_mismatch', severity='critical',
                       message=f'Контрольная сумма old payload не совпадает: {_safe_rel(data_dir, op_dir)}',
                       action='Payload повреждён/подменён. Ручной разбор.', recoverable=True)

        # classify unfinished op (without mutating)
        entity_type = manifest.get('entity_type')
        op = manifest.get('operation')
        entity_id = manifest.get('entity_id')
        expected_rev = manifest.get('expected_revision')
        new_rev = manifest.get('new_revision')
        _issue(issues, category='recovery_unfinished', severity='critical',
               message=f'Незавершённая recovery-операция: {entity_type} op={op} id={entity_id} expected_rev={expected_rev} new_rev={new_rev} ({_safe_rel(data_dir, op_dir)})',
               entity=str(entity_type) if entity_type else None,
               identifier=entity_id,
               action='Запустить штатное восстановление при следующем старте/через поддерживаемый recovery flow; до завершения не делать backup и опасные мутации.', recoverable=True)

        # conflicting third version detection (read-only)
        try:
            target = safe_resolve_under(data_dir, data_dir / str(target_rel))
            if target.exists() and target.is_file():
                cur = sha256_file(target)
                known = set()
                if new_path.exists():
                    known.add(sha256_file(new_path))
                if old_path.exists():
                    known.add(sha256_file(old_path))
                if known and cur not in known:
                    _issue(issues, category='conflicting_versions', severity='critical',
                           message=f'Обнаружена третья версия файла, не совпадающая ни с old, ни с new payload: {_safe_rel(data_dir, target)}',
                           entity=str(entity_type) if entity_type else None,
                           identifier=entity_id,
                           action='Не восстанавливать автоматически. Сохранить все версии и выполнить ручное сравнение.', recoverable=True)
        except Exception:
            # unsafe path already reported
            pass

    if stats['recovery_pending_ops'] > 0 and not blocked:
        # pending ops are critical because backup is unsafe and state may be inconsistent
        pass


def run_integrity_check(conn: sqlite3.Connection, data_dir: Path) -> dict[str, Any]:
    data_dir = Path(data_dir).resolve()
    issues: list[IntegrityIssue] = []
    stats: dict[str, Any] = {
        'checked_at': datetime.now().isoformat(timespec='seconds'),
        'data_dir': str(data_dir),
    }
    mandatory_executed = True

    sqlite_exec_ok, _sqlite_findings_ok = _check_sqlite(conn, issues, stats)
    mandatory_executed = mandatory_executed and sqlite_exec_ok
    _check_entity_files(conn, data_dir, issues, stats)
    _check_attachments(conn, data_dir, issues, stats)
    _check_content_hash_limitation(issues, stats)
    _check_recovery(data_dir, issues, stats)
    _check_temp_artifacts(data_dir, issues, stats)

    # If any mandatory check could not run, status cannot be ok.
    if stats.get('sqlite_integrity_check') is None or str(stats.get('sqlite_integrity_check', '')).startswith('error:') or isinstance(stats.get('foreign_key_violations'), str):
        mandatory_executed = False

    has_critical = any(i.severity == 'critical' for i in issues)
    has_warning = any(i.severity == 'warning' for i in issues)
    non_info = [i for i in issues if i.category != 'checksum_limitation']
    if not mandatory_executed:
        status = 'unavailable'
    elif has_critical:
        status = 'critical'
    elif has_warning:
        status = 'warning'
    elif non_info:
        status = 'warning'
    else:
        # If only informational limitations remain (e.g. checksum check not supported), storage can still be OK.
        status = 'ok'

    # Do not show successful result when mandatory check was not executed.
    if status == 'ok' and (stats.get('sqlite_integrity_check') != 'ok'):
        status = 'unavailable'

    stats['status'] = status
    stats['issue_count'] = len([i for i in issues if not (status == 'ok' and i.severity == 'info')])
    stats['critical_count'] = len([i for i in issues if i.severity == 'critical'])
    stats['warning_count'] = len([i for i in issues if i.severity == 'warning'])
    stats['info_count'] = len([i for i in issues if i.severity == 'info'])
    return {
        'status': status,
        'stats': stats,
        'issues': [i.to_dict() for i in issues],
    }
