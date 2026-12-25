"""Portable logical export/import. No executable schema, no overwrite of live storage."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import unicodedata
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from app.domain.entities import ENTITY_TABLES
from app.services.artifact_service import TYPES, MANAGED_KIND, validate_content, verified_bytes
from app.storage.db import SCHEMA_VERSION
from app.storage.files import (_checked_root, _is_safe_backup_relpath, _is_reparse_point,
    _fsync_directory, _preflight_disk_space, _restore_candidates, _restore_state_path,
    safe_resolve_under, sha256_file)
from app.storage.locks import acquire_instance_lock, storage_lock
from app.storage.migrations import apply_migrations
from app.storage.recovery import assert_not_recovery_blocked, recovery_root

FORMAT = 'nonzeropath-portable'
VERSION = 1
MAX_FILE = 10 * 1024 * 1024
MAX_RECORDS = 32 * 1024 * 1024
MAX_MANIFEST = 4 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_ENTRIES = 10000
MAX_ROWS = 100000
MAX_ARCHIVE = MAX_TOTAL + 16 * 1024 * 1024
TABLES = ('schema_migrations', 'profiles', 'directions', 'programs', 'modules', 'lessons',
    'projects', 'artifacts', 'achievements', 'notes', 'journal_entries', 'skills',
    'profile_skill_levels', 'self_checks', 'difficulties', 'learning_preferences', 'tags',
    'note_tags', 'journal_tags', 'lesson_progress', 'content_sync_log', 'entity_links',
    'entity_tags', 'app_settings', 'import_batches')
ROOTS = ('notes', 'journal', 'artifacts')


def _json_bytes(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2).encode('utf-8')


def _pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError('Duplicate JSON key')
        obj[key] = value
    return obj


def _json_load(raw):
    def reject_constant(value):
        raise ValueError('Non-finite JSON number')
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=reject_constant)
    except (UnicodeError, RecursionError, ValueError) as exc:
        raise ValueError('Invalid UTF-8 JSON') from exc


def _fold(path):
    return unicodedata.normalize('NFC', path).casefold()


def _payload_path(path):
    if not _is_safe_backup_relpath(path) or len(path) > 240 or any(ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in path):
        return False
    parts = path.split('/')
    if len(parts) < 2 or parts[0] not in ROOTS or any(p.startswith('.') or len(p) > 200 for p in parts):
        return False
    ext = Path(parts[-1]).suffix.lower()
    return ext == '.md' if parts[0] in ('notes', 'journal') else ext in TYPES


def _entry_limit(name):
    if name == 'manifest.json': return MAX_MANIFEST
    if name == 'records.json': return MAX_RECORDS
    if isinstance(name, str) and name.startswith('files/') and _payload_path(name[6:]): return MAX_FILE
    raise ValueError(f'Unsupported portable entry: {name!r}')


# Local auth/session tables exist in DB but are intentionally excluded from portable transfer.
# They contain credentials/sessions and must not be exported/imported as portable content.
LOCAL_ONLY_TABLES = ('users', 'auth_sessions')

def _schema(conn):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    expected = set(TABLES)
    local = set(LOCAL_ONLY_TABLES)
    if not expected.issubset(names) or not names.issubset(expected | local):
        raise ValueError('Unsupported database tables; export would lose records')
    return {t: list(conn.execute(f'PRAGMA table_info({t})')) for t in TABLES}


def _columns(conn):
    return {t: [c[1] for c in cols] for t, cols in _schema(conn).items()}


def _read_records(conn, *, include_local_auth: bool = False):
    cols = _columns(conn)
    records = {}
    count = 0
    for t in TABLES:
        rows = []
        if (not include_local_auth) and t in LOCAL_ONLY_TABLES:
            records[t] = []
            continue
        for row in conn.execute(f'SELECT * FROM {t}'):
            count += 1
            if count > MAX_ROWS: raise ValueError('Too many records')
            rows.append(dict(zip(cols[t], row)))
        records[t] = rows
    return {'schema_version': SCHEMA_VERSION, 'tables': records}


def _validate_records(conn, data):
    if not isinstance(data, dict) or set(data) != {'schema_version','tables'} or type(data['schema_version']) is not int or data['schema_version'] != SCHEMA_VERSION:
        raise ValueError('Unsupported records schema')
    tables = data['tables']
    if not isinstance(tables, dict) or set(tables) != set(TABLES):
        raise ValueError('Missing or unknown tables')
    schema = _schema(conn)
    count = 0
    for table, columns in schema.items():
        rows = tables[table]
        if not isinstance(rows, list): raise ValueError('Invalid table rows')
        expected = {c[1] for c in columns}
        for row in rows:
            count += 1
            if count > MAX_ROWS or not isinstance(row, dict) or set(row) != expected:
                raise ValueError(f'Invalid columns or record count: {table}')
            for _, name, typ, notnull, _, pk in columns:
                val = row[name]
                if val is None:
                    if notnull or pk: raise ValueError(f'Missing value: {table}.{name}')
                elif typ == 'INTEGER':
                    if type(val) is not int or not -(2**63) <= val < 2**63:
                        raise ValueError(f'Invalid integer: {table}.{name}')
                    if pk and val <= 0: raise ValueError(f'Invalid primary key: {table}.{name}')
                elif typ == 'TEXT':
                    if not isinstance(val, str) or '\x00' in val:
                        raise ValueError(f'Invalid text: {table}.{name}')
                else:
                    raise ValueError('Unsupported column type')
    if sorted(r['version'] for r in tables['schema_migrations']) != list(range(1, SCHEMA_VERSION+1)):
        raise ValueError('Incomplete migration history')
    # Single-user legacy DB has singleton rows; multi-user DB may contain per-user rows.
    if len(tables['profiles']) < 1 or len(tables['learning_preferences']) < 1:
        raise ValueError('Missing profile/preferences')
    # No imported SQL. All identifiers below come only from the built-in schema.
    return tables


def _validate_links_and_files(conn, root):
    seen = set()
    for table, field, prefix in [('notes','file_path','notes/'), ('journal_entries','file_path','journal/'), ('artifacts','relative_path','artifacts/')]:
        for row in conn.execute(f'SELECT * FROM {table}'):
            rel = row[field]
            if not _payload_path(rel) or not rel.startswith(prefix) or _fold(rel) in seen:
                raise ValueError(f'Invalid or repeated record path: {table} #{row["id"]}')
            seen.add(_fold(rel))
            p = safe_resolve_under(root, Path(rel))
            if not p.is_file(): raise ValueError(f'Missing payload: {rel}')
            if table != 'artifacts':
                if row['revision'] < 1: raise ValueError('Invalid record revision')
                text = _file_bytes(p,MAX_FILE).decode('utf-8')
                if text != row['body_markdown']:
                    raise ValueError(f'Markdown/DB conflict: {rel}; both versions retained in source')
            elif row['kind'] == MANAGED_KIND:
                verified_bytes(root, row)
            else:
                # Legacy records cannot bypass path/format or hash validation.
                if row['size_bytes'] is not None and row['size_bytes'] != p.stat().st_size:
                    raise ValueError(f'Legacy attachment size mismatch: {rel}')
                if row['sha256'] is not None and row['sha256'] != sha256_file(p):
                    raise ValueError(f'Legacy attachment checksum mismatch: {rel}')
    # Generic references have no SQL foreign key, so check explicitly.
    ids = {k: {r[0] for r in conn.execute(f'SELECT id FROM {t}')} for k,t in ENTITY_TABLES.items()}
    def ref(kind, ident):
        if kind not in ids or ident not in ids[kind]: raise ValueError('Dangling generic entity reference')
    for r in conn.execute('SELECT source_type,source_id,target_type,target_id FROM entity_links'):
        ref(r[0],r[1]);ref(r[2],r[3])
    for r in conn.execute('SELECT entity_type,entity_id FROM entity_tags'):
        ref(r[0],r[1])
    # Imported metadata must not become an unsafe content path on another OS.
    for r in conn.execute('SELECT content_path,meta_json FROM lessons'):
        if r[0] and not _is_safe_backup_relpath(r[0].replace('\\','/')):
            raise ValueError('Unsafe lesson content path')
        if r[1]:
            meta = _json_load(r[1].encode('utf-8'))
            if not isinstance(meta,dict): raise ValueError('Invalid lesson metadata')
            if set(meta) - {'level','optional','prerequisites','next_steps','difficulty','links','illustrations','source_path','program_slug'}:
                raise ValueError('Unknown lesson metadata field')
            for k in ('prerequisites','next_steps','illustrations'):
                if k in meta and (not isinstance(meta[k],list) or not all(isinstance(v,str) for v in meta[k])):
                    raise ValueError('Invalid lesson metadata list')
            for k in ('level','source_path','program_slug'):
                if k in meta and not isinstance(meta[k],str): raise ValueError('Invalid lesson metadata text')
            if 'optional' in meta and type(meta['optional']) is not bool: raise ValueError('Invalid optional flag')
            if 'difficulty' in meta and (not isinstance(meta['difficulty'],dict) or not all(isinstance(v,str) for v in meta['difficulty'].values())): raise ValueError('Invalid lesson difficulty')
            if 'links' in meta and (not isinstance(meta['links'],dict) or not all(isinstance(v,list) and all(isinstance(x,str) for x in v) for v in meta['links'].values())): raise ValueError('Invalid lesson links')
            for path in meta.get('illustrations',[]):
                if not _is_safe_backup_relpath(path): raise ValueError('Unsafe lesson illustration path')
            folder = meta.get('program_slug')
            if folder and (not _is_safe_backup_relpath(folder) or '/' in folder):
                raise ValueError('Unsafe lesson asset path')
    for r in conn.execute("SELECT value FROM app_settings WHERE key LIKE 'content.id-retired.%'"):
        mapping = _json_load(r[0].encode('utf-8'))
        if not isinstance(mapping,dict) or set(mapping) != {'table','old','new'} or mapping['table'] not in {'directions','programs','modules','lessons'} or not all(isinstance(v,str) for v in mapping.values()):
            raise ValueError('Invalid retired ID mapping')


def _new_db(root, records, manifest_hash):
    db_path = root/'db'/'app.db'
    db_path.parent.mkdir()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        apply_migrations(conn)
        tables = _validate_records(conn,records)
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('PRAGMA defer_foreign_keys=ON')
        # Migrations may seed defaults (profiles/preferences/app_settings). Imported data is authoritative.
        # Local auth/session state is not part of portable format and is cleared on portable import.
        for t in ('profiles', 'learning_preferences', 'app_settings', 'auth_sessions', 'users', 'schema_migrations'):
            conn.execute(f'DELETE FROM {t}')
        cols = _columns(conn)
        for t in TABLES:
            names = cols[t]
            sql = f'INSERT INTO {t}({",".join(names)}) VALUES ({",".join("?" for _ in names)})'
            conn.executemany(sql, ([r[n] for n in names] for r in tables[t]))
        _validate_links_and_files(conn,root)
        if conn.execute('PRAGMA foreign_key_check').fetchall() or [r[0] for r in conn.execute('PRAGMA integrity_check')] != ['ok']:
            raise ValueError('SQLite integrity or foreign key check failed')
        conn.execute('INSERT INTO import_batches(mode,manifest_sha256,summary_json,status) VALUES (?,?,?,?)',
            ('portable-new',manifest_hash,json.dumps({t:len(tables[t]) for t in TABLES}), 'ok'))
        conn.commit()
    except Exception:
        conn.rollback();raise
    finally:
        conn.close()
    return {t:len(tables[t]) for t in TABLES}


def _file_bytes(path, limit):
    if _is_reparse_point(path) or not path.is_file() or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('Unsafe source file')
    with path.open('rb') as f: raw = f.read(limit+1)
    if len(raw) > limit: raise ValueError('Portable file too large')
    return raw


def _validate_payload_bytes(rel, raw):
    if rel.startswith(('notes/','journal/')):
        raw.decode('utf-8')
        if b'\x00' in raw: raise ValueError('NUL in Markdown')
    else:
        validate_content(raw,Path(rel).suffix.lower())


def _load_bundle(archive, root):
    archive = _checked_root(archive)
    if not archive.is_file() or not stat.S_ISREG(archive.lstat().st_mode) or archive.stat().st_size > MAX_ARCHIVE:
        raise ValueError('Archive absent, unsafe or too large')
    root = _checked_root(root)
    if not root.is_dir() or any(root.iterdir()): raise ValueError('Staging directory must be empty')
    with zipfile.ZipFile(archive) as z:
        infos = z.infolist()
        if not 2 <= len(infos) <= MAX_ENTRIES: raise ValueError('Invalid archive entry count')
        by_name = {}; folded = set(); prefixes = set(); total = 0
        for i in infos:
            n = i.filename
            if i.orig_filename != n or i.is_dir() or i.flag_bits & 1 or i.compress_type not in (zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED):
                raise ValueError('Unsupported ZIP entry')
            mode = stat.S_IFMT(i.external_attr >> 16)
            if mode not in (0,stat.S_IFREG) or i.external_attr & 0x400:
                raise ValueError('Non-regular ZIP entry')
            limit = _entry_limit(n); key = _fold(n)
            if key in folded or key in prefixes: raise ValueError('Duplicate/colliding ZIP entry')
            parts = key.split('/')
            for j in range(1,len(parts)):
                pref = '/'.join(parts[:j])
                if pref in folded: raise ValueError('File/directory ZIP collision')
                prefixes.add(pref)
            folded.add(key); by_name[n] = i
            total += i.file_size
            if i.file_size < 0 or i.file_size > limit or total > MAX_TOTAL:
                raise ValueError('Portable archive size limit exceeded')
        if not {'manifest.json','records.json'} <= set(by_name): raise ValueError('Missing portable metadata')
        def read(name):
            with z.open(by_name[name]) as f: raw = f.read(_entry_limit(name)+1)
            if len(raw) != by_name[name].file_size: raise ValueError('ZIP size mismatch')
            return raw
        raw_manifest = read('manifest.json')
        manifest = _json_load(raw_manifest)
        if not isinstance(manifest,dict) or set(manifest) != {'format','version','schema_version','created_at','files'} or manifest['format'] != FORMAT or type(manifest['version']) is not int or manifest['version'] != VERSION or type(manifest['schema_version']) is not int or manifest['schema_version'] != SCHEMA_VERSION or not isinstance(manifest['created_at'],str) or not isinstance(manifest['files'],list):
            raise ValueError('Unsupported portable manifest')
        expected = set(); entries = {}
        for e in manifest['files']:
            if not isinstance(e,dict) or set(e) != {'path','size','sha256'}: raise ValueError('Invalid manifest entry')
            n = e['path']
            if not isinstance(n,str) or n == 'manifest.json' or n in expected or n not in by_name or type(e['size']) is not int or e['size'] != by_name[n].file_size or not isinstance(e['sha256'],str) or not re.fullmatch('[a-f0-9]{64}',e['sha256']):
                raise ValueError('Invalid manifest entry metadata')
            expected.add(n);entries[n]=e
        if expected != set(by_name)-{'manifest.json'}: raise ValueError('Missing/extra archive entry')
        _preflight_disk_space(root,total*2)
        for sub in ROOTS: (root/sub).mkdir()
        records = None
        for n in sorted(expected):
            raw = read(n)
            if hashlib.sha256(raw).hexdigest() != entries[n]['sha256']: raise ValueError('Portable checksum mismatch')
            if n == 'records.json': records = _json_load(raw);continue
            rel = n[6:]; _validate_payload_bytes(rel,raw)
            p = safe_resolve_under(root,Path(rel));p.parent.mkdir(parents=True,exist_ok=True)
            with p.open('xb') as f: f.write(raw);f.flush();os.fsync(f.fileno())
        counts = _new_db(root,records,hashlib.sha256(raw_manifest).hexdigest())
        return {'records':counts,'files':len(expected)-1,'bytes':total,'schema_version':SCHEMA_VERSION}


def verify_portable(archive):
    # Never open an imported SQLite DB or extract executable content.
    with tempfile.TemporaryDirectory(prefix='nzp-portable-verify-') as td:
        return _load_bundle(Path(archive),Path(td))


def _check_source(data):
    if os.path.lexists(_restore_state_path(data)) or _restore_candidates(data):
        raise ValueError('Interrupted restore; portable export blocked')
    assert_not_recovery_blocked(data)
    rr = recovery_root(data)
    if rr.exists() and any(p.name != 'quarantine' for p in rr.iterdir()):
        raise ValueError('Unfinished recovery; portable export blocked')


def export_portable(data_dir, *, allow_multiuser: bool = False):
    root = _checked_root(Path(data_dir))
    with storage_lock(root):
        _check_source(root)
        db = safe_resolve_under(root,Path('db/app.db'))
        if not db.is_file(): raise ValueError('Missing database')
        for suffix in ('-wal','-shm','-journal'): _checked_root(Path(str(db)+suffix))
        dest_dir = safe_resolve_under(root,Path('exports'))
        dest_dir.mkdir(exist_ok=True)
        target = dest_dir / f'portable-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:12]}.zip'
        temp = dest_dir / f'.tmp-{uuid.uuid4().hex}.zip'
        try:
            conn = sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)
            conn.row_factory=sqlite3.Row
            try:
                conn.execute('BEGIN')
                if [r[0] for r in conn.execute('PRAGMA integrity_check')] != ['ok'] or conn.execute('PRAGMA foreign_key_check').fetchall():
                    raise ValueError('Source database integrity check failed')
                users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                if users > 1 and not allow_multiuser:
                    raise ValueError('Portable export for multi-user storage is blocked (cross-user data risk). Use owner-managed per-user migration flow.')
                _validate_links_and_files(conn,root)
                records = _json_bytes(_read_records(conn, include_local_auth=False))
                files=[]; total=0
                with zipfile.ZipFile(temp,'x',compression=zipfile.ZIP_STORED) as z:
                    def add(name,raw):
                        nonlocal total
                        total += len(raw)
                        if len(raw)>_entry_limit(name) or total>MAX_TOTAL-MAX_MANIFEST or len(files)>=MAX_ENTRIES-1:
                            raise ValueError('Portable export limit exceeded')
                        z.writestr(name,raw)
                        files.append({'path':name,'size':len(raw),'sha256':hashlib.sha256(raw).hexdigest()})
                    add('records.json',records)
                    for sub in ROOTS:
                        folder=safe_resolve_under(root,Path(sub))
                        if not folder.exists(): continue
                        if not folder.is_dir(): raise ValueError('Unsafe data folder')
                        def fail(exc): raise exc
                        for current,dirs,names in os.walk(folder,followlinks=False,onerror=fail):
                            for d in dirs:
                                if _is_reparse_point(Path(current)/d): raise ValueError('Unsafe directory in export')
                            for name in sorted(names):
                                path=Path(current)/name;rel=path.relative_to(root).as_posix()
                                if not _payload_path(rel): raise ValueError(f'Unsupported file in data folder: {rel}; retain it separately')
                                raw=_file_bytes(safe_resolve_under(root,Path(rel)),MAX_FILE)
                                _validate_payload_bytes(rel,raw);add('files/'+rel,raw)
                    manifest=_json_bytes({'format':FORMAT,'version':VERSION,'schema_version':SCHEMA_VERSION,'created_at':datetime.now().isoformat(timespec='seconds'),'files':files})
                    if len(manifest)>MAX_MANIFEST:raise ValueError('Manifest too large')
                    z.writestr('manifest.json',manifest)
            finally:conn.close()
            # Reconstruct a fresh database and validate every byte before publishing.
            verify_portable(temp)
            with temp.open('rb+') as f: os.fsync(f.fileno())
            if target.exists(): raise ValueError('Export filename collision')
            os.rename(temp,target);_fsync_directory(dest_dir)
            return target
        finally:temp.unlink(missing_ok=True)


def import_new(archive, target, live_data, content_dir=None):
    """Publish only to a new sibling of live_data. No merge or replacement."""
    live = _checked_root(Path(live_data)); target = _checked_root(Path(target))
    if target.parent != live.parent or _fold(target.name)==_fold(live.name) or not _is_safe_backup_relpath(target.name) or target.name.startswith('.'):
        raise ValueError('Choose a new sibling directory of current storage')
    if content_dir is not None:
        content = _checked_root(Path(content_dir))
        if target == content or content in target.parents or target in content.parents: raise ValueError('Target overlaps learning content')
    if not target.parent.is_dir() or os.path.lexists(target): raise ValueError('Import target must not exist')
    lock=acquire_instance_lock(target,timeout_seconds=0.0)
    try:
        with storage_lock(target):
            if os.path.lexists(target) or os.path.lexists(_restore_state_path(target)) or _restore_candidates(target):
                raise ValueError('Import target already exists or has unfinished restore')
            # Unique private sibling, same filesystem. A crash before publication leaves only staging.
            with tempfile.TemporaryDirectory(prefix='.nzp-import-',dir=target.parent) as td:
                stage=Path(td)/'data';stage.mkdir()
                report=_load_bundle(Path(archive),stage)
                if os.path.lexists(target): raise ValueError('Import target appeared during validation')
                os.rename(stage,target);_fsync_directory(target.parent)
                return report
    finally:lock.close()
