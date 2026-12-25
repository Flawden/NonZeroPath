from __future__ import annotations

"""Append-only local attachments. Call mutations under the storage lock and DB transaction."""
import hashlib
import os
import re
import stat
import uuid
from pathlib import Path
from typing import BinaryIO

from app.domain import entities
from app.services.links_service import add_link
from app.storage.files import safe_resolve_under, _fsync_directory
from app.storage.recovery import assert_not_recovery_blocked

MAX_BYTES = 10 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_BYTES + 64 * 1024
MANAGED_KIND = 'managed_attachment'
TYPES = {'.png':'image/png', '.jpg':'image/jpeg', '.jpeg':'image/jpeg',
         '.pdf':'application/pdf', '.txt':'text/plain', '.md':'text/markdown', '.csv':'text/csv'}
TARGETS = frozenset(entities.ENTITY_TABLES) - {'artifact', 'tag'}


def clean_filename(name: str) -> tuple[str, str]:
    if not isinstance(name, str) or not name or len(name)>200 or name != name.strip():
        raise ValueError('Недопустимое имя файла')
    if any(ord(c)<32 or ord(c)==127 or c in '/\\:<>"|?*' for c in name) or name.endswith(('.', ' ')):
        raise ValueError('Недопустимое имя файла')
    if re.search(r'%0[ad]',name,re.I):raise ValueError('Недопустимое имя файла')
    if any(ord(c) in range(0x202a,0x202f) or ord(c) in range(0x2066,0x206a) for c in name):
        raise ValueError('Недопустимое имя файла')
    ext=Path(name).suffix.lower()
    if ext not in TYPES:
        raise ValueError('Допустимы PNG, JPEG, PDF, TXT, MD и CSV')
    return name, ext


def validate_content(data: bytes, ext: str) -> None:
    if not data or len(data)>MAX_BYTES:
        raise ValueError('Размер файла должен быть от 1 байта до 10 МиБ')
    if ext=='.png': good=data.startswith(b'\x89PNG\r\n\x1a\n')
    elif ext in {'.jpg','.jpeg'}: good=data.startswith(b'\xff\xd8\xff')
    elif ext=='.pdf': good=data.startswith(b'%PDF-')
    else:
        try: text=data.decode('utf-8-sig');good=not any(ord(c)<32 and c not in '\t\r\n' for c in text)
        except UnicodeDecodeError:good=False
    if not good:raise ValueError('Содержимое не соответствует допустимому формату файла (текст — UTF-8)')


def managed_path(root: Path, rel: str) -> Path:
    if not isinstance(rel,str) or not re.fullmatch(r'artifacts/[0-9a-f]{32}\.(?:png|jpg|jpeg|pdf|txt|md|csv)',rel):
        raise ValueError('Недопустимый путь управляемого вложения')
    return safe_resolve_under(root,Path(rel))


def verified_bytes(root: Path, row) -> bytes:
    if row['kind']!=MANAGED_KIND:raise ValueError('Вложение старого формата: автоматическая выдача недоступна')
    path=managed_path(root,row['relative_path'])
    if not path.is_file() or not stat.S_ISREG(path.lstat().st_mode):raise ValueError('Файл отсутствует или небезопасен')
    name,ext=clean_filename(row['original_name'])
    if path.suffix!=ext or row['mime_type']!=TYPES[ext]:raise ValueError('Метаданные формата не совпадают')
    if type(row['size_bytes']) is not int or not 1<=row['size_bytes']<=MAX_BYTES:raise ValueError('Некорректный размер вложения')
    with path.open('rb') as f:data=f.read(MAX_BYTES+1)
    if len(data)!=row['size_bytes'] or hashlib.sha256(data).hexdigest()!=row['sha256']:
        raise ValueError('Размер или SHA-256 вложения не совпадает')
    validate_content(data,ext)
    return data


def _owned_entity(conn, entity_type: str, entity_id: int, *, user_id: int | None | object = ...):
    if user_id is ...:
        return entities.get_entity(conn, entity_type, entity_id)
    row = entities.get_entity(conn, entity_type, entity_id)
    if not row:
        return None
    if entity_type in entities.PERSONAL_TABLES:
        owner = row.get('user_id')
        if user_id is None:
            return row if owner is None else None
        return row if owner == int(user_id) else None
    return row


def create_attachment(conn, root: Path, stream: BinaryIO, filename: str, description: str='', target_kind: str='', target_id: int=0, *, user_id: int | None | object = ...) -> int:
    assert_not_recovery_blocked(root)
    name, ext=clean_filename(filename)
    if len(description)>1000 or '\x00' in description:raise ValueError('Описание — до 1000 символов')
    if target_kind or target_id:
        if target_kind not in TARGETS or not 1<=target_id<=2**63-1 or not _owned_entity(conn,target_kind,target_id,user_id=user_id):
            raise ValueError('Материал для вложения не найден')
    data=stream.read(MAX_BYTES+1)
    validate_content(data,ext)
    rel=f'artifacts/{uuid.uuid4().hex}{ext}'
    dest=managed_path(root,rel)
    if dest.exists():raise ValueError('Коллизия имени файла; повторите загрузку')
    tmp=safe_resolve_under(root,Path('artifacts')/f'.upload-{uuid.uuid4().hex}.tmp')
    try:
        with tmp.open('xb') as f:
            f.write(data);f.flush();os.fsync(f.fileno())
        # File is durable before DB commit. A crash/rollback may leave an orphan,
        # never a committed row without a published file in the covered process-crash model.
        if dest.exists():raise ValueError('Коллизия имени файла; повторите загрузку')
        os.replace(tmp,dest);_fsync_directory(dest.parent)
    finally:
        tmp.unlink(missing_ok=True)
    # Never remove the published bytes on DB failure: a commit outcome may be ambiguous.
    owner = None if user_id is ... else user_id
    row_id=int(conn.execute('''INSERT INTO artifacts(relative_path,kind,size_bytes,sha256,original_name,mime_type,description,status,user_id)
        VALUES (?,?,?,?,?,?,?,'active',?)''',(rel,MANAGED_KIND,len(data),hashlib.sha256(data).hexdigest(),name,TYPES[ext],description.strip(),owner)).lastrowid)
    if target_kind:
        add_link(conn,target_kind,target_id,'artifact',row_id,'evidence' if target_kind=='achievement' else 'attachment','',user_id=user_id)
    return row_id


def set_archived(conn, root: Path, row_id: int, archived: bool, *, user_id: int | None | object = ...) -> None:
    assert_not_recovery_blocked(root)
    if user_id is ...:
        row = conn.execute('SELECT * FROM artifacts WHERE id=?', (row_id,)).fetchone()
    elif user_id is None:
        row = conn.execute('SELECT * FROM artifacts WHERE id=? AND user_id IS NULL', (row_id,)).fetchone()
    else:
        row = conn.execute('SELECT * FROM artifacts WHERE id=? AND user_id=?', (row_id, int(user_id))).fetchone()
    row = dict(row) if row else None
    if not row or row['kind']!=MANAGED_KIND:raise ValueError('Вложение не найдено или имеет старый формат')
    if not archived:verified_bytes(root,row)
    if user_id is ...:
        conn.execute("UPDATE artifacts SET status=?,updated_at=datetime('now') WHERE id=?",('archived' if archived else 'active',row_id))
    elif user_id is None:
        conn.execute("UPDATE artifacts SET status=?,updated_at=datetime('now') WHERE id=? AND user_id IS NULL",('archived' if archived else 'active',row_id))
    else:
        conn.execute("UPDATE artifacts SET status=?,updated_at=datetime('now') WHERE id=? AND user_id=?",('archived' if archived else 'active',row_id,int(user_id)))


class UploadSizeLimit:
    """Bound the multipart body before Starlette parses/spools it; no chunked uploads."""
    def __init__(self, app): self.app=app
    async def __call__(self, scope, receive, send):
        if scope['type']!='http' or scope['method']!='POST' or scope['path'] not in {'/artifacts/upload','/system/transfer/note'}:
            return await self.app(scope,receive,send)
        from starlette.responses import PlainTextResponse
        lengths=[v for k,v in scope['headers'] if k.lower()==b'content-length']
        if len(lengths)!=1 or not lengths[0].isdigit() or len(lengths[0])>12:
            return await PlainTextResponse('Требуется Content-Length',status_code=411)(scope,receive,send)
        expected=int(lengths[0])
        if expected>MAX_REQUEST_BYTES:
            return await PlainTextResponse('Файл слишком велик',status_code=413)(scope,receive,send)
        body=bytearray()
        while True:
            msg=await receive()
            if msg['type']=='http.disconnect':return
            chunk=msg.get('body',b'')
            if len(body)+len(chunk)>MAX_REQUEST_BYTES or len(body)+len(chunk)>expected:
                return await PlainTextResponse('Файл слишком велик или неверная длина',status_code=413)(scope,receive,send)
            body.extend(chunk)
            if not msg.get('more_body',False):break
        if len(body)!=expected:
            return await PlainTextResponse('Неверная длина запроса',status_code=400)(scope,receive,send)
        replayed=False
        async def replay():
            nonlocal replayed
            if not replayed:
                replayed=True
                return {'type':'http.request','body':bytes(body),'more_body':False}
            return await receive()
        return await self.app(scope,replay,send)
