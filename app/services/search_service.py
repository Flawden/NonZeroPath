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


def _tags(conn, kind: str, row_id: int) -> list[str]:
    tags = {r[0] for r in conn.execute('''SELECT t.name FROM entity_tags et
        JOIN tags t ON t.id=et.tag_id WHERE et.entity_type=? AND et.entity_id=?''', (kind,row_id))}
    if kind == 'note':
        tags.update(r[0] for r in conn.execute('SELECT t.name FROM note_tags nt JOIN tags t ON t.id=nt.tag_id WHERE nt.note_id=?',(row_id,)))
    if kind == 'journal':
        tags.update(r[0] for r in conn.execute('SELECT t.name FROM journal_tags jt JOIN tags t ON t.id=jt.tag_id WHERE jt.journal_entry_id=?',(row_id,)))
    return sorted(tags, key=normalize)


def _tagged_ids(conn, kind: str, tag: str) -> set[int]:
    matching = {int(r['id']) for r in conn.execute('SELECT id,name FROM tags') if normalize(r['name'])==normalize(tag)}
    if not matching: return set()
    ids = {int(r['entity_id']) for r in conn.execute('SELECT entity_id,tag_id FROM entity_tags WHERE entity_type=?',(kind,)) if r['tag_id'] in matching}
    if kind == 'note': ids.update(int(r['note_id']) for r in conn.execute('SELECT note_id,tag_id FROM note_tags') if r['tag_id'] in matching)
    if kind == 'journal': ids.update(int(r['journal_entry_id']) for r in conn.execute('SELECT journal_entry_id,tag_id FROM journal_tags') if r['tag_id'] in matching)
    return ids


def search(conn, query: str, kind: str = 'all', tag: str = '', include_archived: bool = True, page: int = 1) -> dict:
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
    for k in FIELDS if kind=='all' else [kind]:
        tag_ids = _tagged_ids(conn,k,tag) if tag else None
        if tag_ids is not None and not tag_ids: continue
        for raw in conn.execute(f'SELECT * FROM {entities.ENTITY_TABLES[k]}'):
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


def detail(conn, kind: str, row_id: int) -> dict | None:
    if kind not in FIELDS or not valid_id(row_id): return None
    row=entities.get_entity(conn,kind,row_id)
    if row is None:return None
    field_labels={'title':'Название','name':'Название','summary':'Краткое описание',
      'description':'Описание','goal':'Цель','alias':'Внутреннее название','body_markdown':'Текст',
      'hypothesis':'Гипотеза','mood':'Настроение','energy':'Энергия','entry_date':'Дата',
      'fact':'Подтверждённый факт','original_name':'Имя файла','mime_type':'Тип файла','sha256':'SHA-256',
      'question':'Вопрос','answer':'Ответ','notes':'Наблюдения','impact':'Влияние'}
    return {'kind':kind,'label':LABELS[kind],'id':row_id,'title':entities.entity_title(kind,row),
            'archived':_archived(row),'source_url':_source_url(kind,row),'tags':_tags(conn,kind,row_id),
            'fields':[(field_labels.get(f,f),str(row[f])) for f in FIELDS[kind] if row.get(f)]}


def related_items(conn, kind: str, row_id: int) -> list[dict]:
    from app.services.links_service import links_for
    # Link destinations must be exact registered cards, not legacy placeholder URLs.
    links=links_for(conn,kind,row_id)
    return [{**link, 'url':f'/search/item/{link["entity_type"]}/{int(link["entity_id"])}'} for link in links]


def add_tag(conn, kind: str, row_id: int, name: str) -> None:
    if kind=='tag' or not entities.get_entity(conn,kind,row_id):
        raise ValueError('Материал не найден или не поддерживает теги')
    name=' '.join(name.split())
    if not name or len(name)>100 or '\x00' in name:
        raise ValueError('Введите тег длиной от 1 до 100 символов')
    # Use an existing spelling, including Russian case variants.
    matching=[r for r in conn.execute('SELECT id,name FROM tags ORDER BY id') if normalize(r['name'])==normalize(name)]
    tag_id=int(matching[0]['id']) if matching else int(conn.execute('INSERT INTO tags(name) VALUES (?)',(name,)).lastrowid)
    conn.execute('INSERT OR IGNORE INTO entity_tags(entity_type,entity_id,tag_id) VALUES (?,?,?)',(kind,row_id,tag_id))


def detach_tag(conn, kind: str, row_id: int, name: str) -> None:
    if kind=='tag' or not entities.get_entity(conn,kind,row_id):
        raise ValueError('Материал не найден или не поддерживает теги')
    matching=[int(r['id']) for r in conn.execute('SELECT id,name FROM tags') if normalize(r['name'])==normalize(name)]
    for tag_id in matching:
        conn.execute('DELETE FROM entity_tags WHERE entity_type=? AND entity_id=? AND tag_id=?',(kind,row_id,tag_id))
        if kind=='note':conn.execute('DELETE FROM note_tags WHERE note_id=? AND tag_id=?',(row_id,tag_id))
        if kind=='journal':conn.execute('DELETE FROM journal_tags WHERE journal_entry_id=? AND tag_id=?',(row_id,tag_id))
    # Never delete the shared tag or any actual material.
