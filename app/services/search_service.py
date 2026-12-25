from __future__ import annotations

"""Local search over the SQLite snapshot only. No indexing of external files."""
from contextlib import contextmanager
import sqlite3
import unicodedata
from pathlib import Path
from urllib.parse import quote

from app.domain import entities
from app.storage.files import _checked_root, safe_resolve_under

# Fixed schema registry, never identifiers supplied by a request.
FIELDS = {**entities.ENTITY_TEXT_FIELDS,
          'artifact': ('original_name', 'description', 'mime_type', 'sha256'),
          'lesson': ('title', 'summary', 'body_markdown')}
LABELS = entities.ENTITY_LABELS
PAGE_SIZE = 30
MAX_ID = 2**63 - 1

def valid_id(value: int) -> bool:
    return isinstance(value,int) and 1 <= value <= MAX_ID


def normalize(text: str) -> str:
    return unicodedata.normalize('NFKC', text).casefold().replace('ё', 'е')


@contextmanager
def search_connection(db_path: Path, data_dir: Path):
    path = safe_resolve_under(data_dir, Path(db_path).absolute())
    for suffix in ('-wal', '-shm', '-journal'):
        _checked_root(Path(str(path) + suffix))
    if not path.is_file():
        raise ValueError('База данных недоступна')
    # Do not use immutable=1: the live WAL must be visible.
    conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('PRAGMA busy_timeout=5000')
        conn.execute('BEGIN')
        yield conn
    finally:
        conn.close()


def _archived(row: dict) -> bool:
    return row.get('status') == 'archived' or row.get('content_active') == 0


def _strings(kind: str, row: dict) -> list[str]:
    return [str(row.get(f) or '') for f in FIELDS[kind]]


def _source_url(kind: str, row: dict) -> str | None:
    i = int(row['id'])
    if kind == 'lesson': return f'/academy/lessons/{i}'
    if kind == 'program' and row.get('external_id'):
        ext = str(row['external_id'])
        # Only known local route segments; unusual legacy IDs still have an exact search card.
        if ext.isascii() and all(c.isalnum() or c in '-_' for c in ext):
            return '/academy/programs/' + quote(ext, safe='')
    if kind == 'project': return f'/lab/projects/{i}/edit'
    if kind == 'journal': return f'/journal/{i}/edit'
    if kind == 'note' and not row.get('lesson_id') and not row.get('project_id'): return f'/lab/notes/{i}/edit'
    if kind in {'note','self_check','achievement'}:
        if row.get('lesson_id'): return f'/academy/lessons/{int(row["lesson_id"])}'
        if row.get('project_id'): return f'/lab/projects/{int(row["project_id"])}/edit'
    return {'direction':'/academy','program':'/academy','module':'/academy',
            'skill':'/profile','achievement':'/achievements','difficulty':'/profile'}.get(kind)


def _snippet(fields: list[str], terms: list[str]) -> str:
    # Prefer the field with the most matching terms, then show nearby context.
    best = max(fields, key=lambda s: (sum(t in normalize(s) for t in terms), bool(s)), default='')
    plain = ' '.join(best.split())
    normalized = normalize(plain)
    positions = [normalized.find(t) for t in terms if t in normalized]
    start = max(0, min(positions, default=0) - 70)
    # Unicode casefold can expand characters; clamp approximate snippet position.
    start = min(start, max(0, len(plain)-1))
    return ('…' if start else '') + plain[start:start+240] + ('…' if start+240 < len(plain) else '')


def _owner_clause(kind: str, user_id: int | None | object = ...):
    table = entities.ENTITY_TABLES.get(kind)
    if user_id is ... or table is None or kind not in entities.PERSONAL_TABLES:
        return "", []
    if user_id is None:
        return "user_id IS NULL", []
    return "user_id = ?", [int(user_id)]


def _visible_tag_ids(conn, user_id: int | None | object = ...) -> set[int]:
    """Tag names are shared vocabulary; only tags actually used by this user are visible."""
    if user_id is ...:
        return {int(r[0]) for r in conn.execute('SELECT id FROM tags')}
    owner_sql, owner_params = _tag_owner_clause(user_id)
    part = f' AND {owner_sql}' if owner_sql else ''
    ids = {int(r[0]) for r in conn.execute(f'SELECT DISTINCT tag_id FROM entity_tags WHERE 1=1{part}', owner_params)}
    note_sql, note_params = _owner_clause('note', user_id)
    exists = f' AND EXISTS (SELECT 1 FROM notes n WHERE n.id=nt.note_id AND {note_sql})' if note_sql else ''
    ids.update(int(r[0]) for r in conn.execute(f'SELECT DISTINCT nt.tag_id FROM note_tags nt WHERE 1=1{exists}', note_params))
    journal_sql, journal_params = _owner_clause('journal', user_id)
    exists = f' AND EXISTS (SELECT 1 FROM journal_entries j WHERE j.id=jt.journal_entry_id AND {journal_sql})' if journal_sql else ''
    ids.update(int(r[0]) for r in conn.execute(f'SELECT DISTINCT jt.tag_id FROM journal_tags jt WHERE 1=1{exists}', journal_params))
    return ids


def _tag_owner_clause(user_id: int | None | object = ...):
    """Tags/links are personal data even when attached to shared curriculum entities."""
    if user_id is ...:
        return "", []
    if user_id is None:
        return "user_id IS NULL", []
    return "user_id = ?", [int(user_id)]


def _tags(conn, kind: str, row_id: int, *, user_id: int | None | object = ...) -> list[str]:
    owner_sql, owner_params = _tag_owner_clause(user_id)
    part = f" AND {owner_sql}" if owner_sql else ""
    tags = {r[0] for r in conn.execute(f'''SELECT t.name FROM entity_tags et
        JOIN tags t ON t.id=et.tag_id WHERE et.entity_type=? AND et.entity_id=?{part}''', (kind,row_id,*owner_params))}
    if kind == 'note':
        note_sql, note_params = _owner_clause('note', user_id)
        exists = f" AND EXISTS (SELECT 1 FROM notes n WHERE n.id=nt.note_id AND {note_sql})" if note_sql else ""
        tags.update(r[0] for r in conn.execute(f'SELECT t.name FROM note_tags nt JOIN tags t ON t.id=nt.tag_id WHERE nt.note_id=?{exists}',(row_id,*note_params)))
    if kind == 'journal':
        journal_sql, journal_params = _owner_clause('journal', user_id)
        exists = f" AND EXISTS (SELECT 1 FROM journal_entries j WHERE j.id=jt.journal_entry_id AND {journal_sql})" if journal_sql else ""
        tags.update(r[0] for r in conn.execute(f'SELECT t.name FROM journal_tags jt JOIN tags t ON t.id=jt.tag_id WHERE jt.journal_entry_id=?{exists}',(row_id,*journal_params)))
    return sorted(tags, key=normalize)


def _tagged_ids(conn, kind: str, tag: str, *, user_id: int | None | object = ...) -> set[int]:
    matching = {int(r['id']) for r in conn.execute('SELECT id,name FROM tags') if normalize(r['name'])==normalize(tag)}
    if not matching: return set()
    placeholders = ','.join('?' for _ in matching)
    owner_sql, owner_params = _tag_owner_clause(user_id)
    part = f" AND {owner_sql}" if owner_sql else ""
    ids = {int(r[0]) for r in conn.execute(
        f'SELECT entity_id FROM entity_tags WHERE entity_type=? AND tag_id IN ({placeholders}){part}',
        (kind, *sorted(matching), *owner_params))}
    if kind == 'note':
        note_sql, note_params = _owner_clause('note', user_id)
        exists = f" AND EXISTS (SELECT 1 FROM notes n WHERE n.id=nt.note_id AND {note_sql})" if note_sql else ""
        ids.update(int(r[0]) for r in conn.execute(
            f'SELECT note_id FROM note_tags nt WHERE tag_id IN ({placeholders}){exists}',
            (*sorted(matching), *note_params)))
    if kind == 'journal':
        journal_sql, journal_params = _owner_clause('journal', user_id)
        exists = f" AND EXISTS (SELECT 1 FROM journal_entries j WHERE j.id=jt.journal_entry_id AND {journal_sql})" if journal_sql else ""
        ids.update(int(r[0]) for r in conn.execute(
            f'SELECT journal_entry_id FROM journal_tags jt WHERE tag_id IN ({placeholders}){exists}',
            (*sorted(matching), *journal_params)))
    return ids


def search(conn, query: str, kind: str = 'all', tag: str = '', include_archived: bool = True, page: int = 1, *, user_id: int | None | object = ...) -> dict:
    query = query.strip(); tag = tag.strip()
    if len(query)>200 or len(tag)>100 or len(query.split())>12:
        raise ValueError('Запрос: не более 200 символов и 12 слов; тег — до 100 символов')
    if '\x00' in query or '\x00' in tag:
        raise ValueError('Недопустимый символ в запросе')
    if kind != 'all' and kind not in FIELDS:
        raise ValueError('Неизвестный тип материала')
    if not 1 <= page <= 1000:
        raise ValueError('Недопустимый номер страницы')
    terms = list(dict.fromkeys(normalize(query).split()))
    if not terms and not tag:
        return {'items': [], 'total': 0, 'page': page, 'pages': 0, 'searched': False}
    # Constant table/column names from registry, user text is never SQL.
    # Scan bounded result pages, not an unbounded in-memory result list.
    import heapq
    wanted = page * PAGE_SIZE
    heap = []
    total = 0
    visible_tags = _visible_tag_ids(conn, user_id) if kind in ('all', 'tag') else None
    for k in FIELDS if kind=='all' else [kind]:
        if k == 'tag' and visible_tags is not None and not visible_tags:
            continue
        tag_ids = _tagged_ids(conn,k,tag,user_id=user_id) if tag else None
        if tag_ids is not None and not tag_ids: continue
        owner_sql, owner_params = _owner_clause(k, user_id)
        sql = f'SELECT * FROM {entities.ENTITY_TABLES[k]}'
        clauses = []
        params = list(owner_params)
        if owner_sql:
            clauses.append(owner_sql)
        if k == 'tag' and visible_tags is not None:
            clauses.append(f'id IN ({",".join("?" for _ in visible_tags)})')
            params.extend(sorted(visible_tags))
        if clauses:
            sql += ' WHERE ' + ' AND '.join(clauses)
        for raw in conn.execute(sql, params):
            row=dict(raw); i=int(row['id'])
            if tag_ids is not None and i not in tag_ids: continue
            archived=_archived(row)
            if archived and not include_archived: continue
            fields=_strings(k,row)
            joined=normalize(' '.join(fields))
            if not all(t in joined for t in terms): continue
            title=entities.entity_title(k,row)
            title_norm=normalize(title)
            score=sum(2 if t in title_norm else 0 for t in terms)
            if terms and normalize(query) in title_norm: score+=3
            # Exact, deterministic ordering: title hit, active first, then stable kind/id.
            key=(score, not archived, k, i)
            total+=1
            if len(heap)<wanted or key>heap[0][0]:
                item={'kind':k,'label':LABELS[k],'id':i,'title':title,'archived':archived,
                      'snippet':_snippet(fields,terms),'url':f'/search/item/{k}/{i}'}
                if len(heap)<wanted: heapq.heappush(heap,(key,item))
                else: heapq.heapreplace(heap,(key,item))
    items=[x[1] for x in sorted(heap,key=lambda x:x[0],reverse=True)][(page-1)*PAGE_SIZE:]
    return {'items':items,'total':total,'page':page,'pages':min(1000,(total+PAGE_SIZE-1)//PAGE_SIZE),'searched':True}


def detail(conn, kind: str, row_id: int, *, user_id: int | None | object = ...) -> dict | None:
    if kind not in FIELDS or not valid_id(row_id): return None
    owner_sql, owner_params = _owner_clause(kind, user_id)
    if owner_sql:
        row = conn.execute(f"SELECT * FROM {entities.ENTITY_TABLES[kind]} WHERE id=? AND {owner_sql}", (row_id, *owner_params)).fetchone()
        row = dict(row) if row else None
    elif kind == 'tag':
        if row_id not in _visible_tag_ids(conn, user_id):
            return None
        row = entities.get_entity(conn, kind, row_id)
    else:
        row=entities.get_entity(conn,kind,row_id)
    if row is None:return None
    field_labels={'title':'Название','name':'Название','summary':'Краткое описание',
      'description':'Описание','goal':'Цель','alias':'Внутреннее название','body_markdown':'Текст',
      'hypothesis':'Гипотеза','mood':'Настроение','energy':'Энергия','entry_date':'Дата',
      'fact':'Подтверждённый факт','original_name':'Имя файла','mime_type':'Тип файла','sha256':'SHA-256',
      'question':'Вопрос','answer':'Ответ','notes':'Наблюдения','impact':'Влияние'}
    return {'kind':kind,'label':LABELS[kind],'id':row_id,'title':entities.entity_title(kind,row),
            'archived':_archived(row),'source_url':_source_url(kind,row),'tags':_tags(conn,kind,row_id,user_id=user_id),
            'fields':[(field_labels.get(f,f),str(row[f])) for f in FIELDS[kind] if row.get(f)]}


def related_items(conn, kind: str, row_id: int, *, user_id: int | None | object = ...) -> list[dict]:
    from app.services.links_service import links_for
    # Link destinations must be exact registered cards, not legacy placeholder URLs.
    links=links_for(conn,kind,row_id,user_id=user_id)
    # Hide links that point to rows not visible in current ownership scope.
    visible=[]
    for link in links:
        k=link["entity_type"]; i=int(link["entity_id"])
        owner_sql, owner_params = _owner_clause(k, user_id)
        if owner_sql:
            row=conn.execute(f"SELECT id FROM {entities.ENTITY_TABLES[k]} WHERE id=? AND {owner_sql}", (i, *owner_params)).fetchone()
            if not row:
                continue
        visible.append({**link, 'url':f'/search/item/{k}/{i}'})
    return visible


def add_tag(conn, kind: str, row_id: int, name: str, *, user_id: int | None | object = ...) -> None:
    owner_sql, owner_params = _owner_clause(kind, user_id)
    if kind=='tag':
        raise ValueError('Объект не найден или не поддерживает теги')
    if owner_sql:
        row=conn.execute(f"SELECT id FROM {entities.ENTITY_TABLES[kind]} WHERE id=? AND {owner_sql}", (row_id, *owner_params)).fetchone()
        if not row:
            raise ValueError('Объект не найден или не поддерживает теги')
    elif not entities.get_entity(conn,kind,row_id):
        raise ValueError('Объект не найден или не поддерживает теги')
    name=' '.join(name.split())
    if not name or len(name)>100 or '\x00' in name:
        raise ValueError('Название тега должно быть от 1 до 100 символов')
    # Use an existing spelling, including Russian case variants.
    matching=[r for r in conn.execute('SELECT id,name FROM tags ORDER BY id') if normalize(r['name'])==normalize(name)]
    tag_id=int(matching[0]['id']) if matching else int(conn.execute('INSERT INTO tags(name) VALUES (?)',(name,)).lastrowid)
    owner = None if user_id is ... else user_id
    conn.execute('INSERT OR IGNORE INTO entity_tags(entity_type,entity_id,tag_id,user_id) VALUES (?,?,?,?)',(kind,row_id,tag_id,owner))


def detach_tag(conn, kind: str, row_id: int, name: str, *, user_id: int | None | object = ...) -> None:
    owner_sql, owner_params = _owner_clause(kind, user_id)
    if kind=='tag':
        raise ValueError('Объект не найден или не поддерживает теги')
    if owner_sql:
        row=conn.execute(f"SELECT id FROM {entities.ENTITY_TABLES[kind]} WHERE id=? AND {owner_sql}", (row_id, *owner_params)).fetchone()
        if not row:
            raise ValueError('Объект не найден или не поддерживает теги')
    elif not entities.get_entity(conn,kind,row_id):
        raise ValueError('Объект не найден или не поддерживает теги')
    matching=[int(r['id']) for r in conn.execute('SELECT id,name FROM tags') if normalize(r['name'])==normalize(name)]
    for tag_id in matching:
        if user_id is ...:
            conn.execute('DELETE FROM entity_tags WHERE entity_type=? AND entity_id=? AND tag_id=?',(kind,row_id,tag_id))
        elif user_id is None:
            conn.execute('DELETE FROM entity_tags WHERE entity_type=? AND entity_id=? AND tag_id=? AND user_id IS NULL',(kind,row_id,tag_id))
        else:
            conn.execute('DELETE FROM entity_tags WHERE entity_type=? AND entity_id=? AND tag_id=? AND user_id=?',(kind,row_id,tag_id,int(user_id)))
        if kind=='note':
            if user_id is ...:
                conn.execute('DELETE FROM note_tags WHERE note_id=? AND tag_id=?',(row_id,tag_id))
            elif user_id is None:
                conn.execute('DELETE FROM note_tags WHERE note_id=? AND tag_id=? AND EXISTS (SELECT 1 FROM notes n WHERE n.id=note_tags.note_id AND n.user_id IS NULL)',(row_id,tag_id))
            else:
                conn.execute('DELETE FROM note_tags WHERE note_id=? AND tag_id=? AND EXISTS (SELECT 1 FROM notes n WHERE n.id=note_tags.note_id AND n.user_id=?)',(row_id,tag_id,int(user_id)))
        if kind=='journal':
            if user_id is ...:
                conn.execute('DELETE FROM journal_tags WHERE journal_entry_id=? AND tag_id=?',(row_id,tag_id))
            elif user_id is None:
                conn.execute('DELETE FROM journal_tags WHERE journal_entry_id=? AND tag_id=? AND EXISTS (SELECT 1 FROM journal_entries j WHERE j.id=journal_tags.journal_entry_id AND j.user_id IS NULL)',(row_id,tag_id))
            else:
                conn.execute('DELETE FROM journal_tags WHERE journal_entry_id=? AND tag_id=? AND EXISTS (SELECT 1 FROM journal_entries j WHERE j.id=journal_tags.journal_entry_id AND j.user_id=?)',(row_id,tag_id,int(user_id)))
    # Never delete the shared tag or any actual material.
