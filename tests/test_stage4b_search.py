from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app.config import get_settings
from app.main import create_app
from app.storage.db import db_session
from app.services.search_service import search_connection, search, FIELDS
from tests.test_stage3 import configure_env, SOURCE_CONTENT, lesson_id

@pytest.fixture
def app_and_settings(tmp_path,monkeypatch):
    configure_env(tmp_path,monkeypatch,SOURCE_CONTENT)
    yield create_app(),get_settings()
    get_settings.cache_clear()


def post(c,path='/search',**data):
    return c.post(path,data={'csrf_token':c.cookies['nzp_csrf'],**data},headers={'Origin':'http://testserver'},follow_redirects=False)


def seeded(s):
    with db_session(s.db_path,immediate=True) as db:
        lid=lesson_id(s.db_path,'lesson-ts-l0-01')
        pid=db.execute("INSERT INTO projects(title,goal,hypothesis) VALUES (?,?,?)",('Ёлочный проект','Проверить сопротивление','специальный_маркер')).lastrowid
        nid=db.execute("INSERT INTO notes(title,body_markdown,file_path,project_id) VALUES (?,?,?,?)",('Наблюдение','Начало '+('x '*400)+' СОПРОТИВЛЕНИЕ иголка <script>alert(9)</script>','notes/synthetic.md',pid)).lastrowid
        jid=db.execute("INSERT INTO journal_entries(entry_date,title,body_markdown,file_path,status) VALUES (?,?,?,?,?)",('2026-12-17','ёлочный дневник','Сопротивление', 'journal/synthetic.md','archived')).lastrowid
        aid=db.execute("INSERT INTO achievements(title,fact,lesson_id) VALUES (?,?,?)",('Результат','Специальное достижение',lid)).lastrowid
    return pid,nid,jid,aid


def test_navigation_and_empty_search(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        assert 'href="/search"' in c.get('/').text
        p=c.get('/search');assert p.status_code==200 and 'Поиск' in p.text
        r=post(c,q='');assert r.status_code==200 and 'Найдено:' not in r.text


def test_russian_case_and_yo(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search');p,n,j,a=seeded(s)
        r=post(c,q='ЕЛОЧНЫЙ сопротивление',include_archived='1')
        assert r.status_code==200 and f'/search/item/project/{p}' in r.text and f'/search/item/journal/{j}' in r.text
        assert f'/search/item/note/{n}' not in r.text


def test_body_snippet_and_exact_detail(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search');p,n,j,a=seeded(s)
        r=post(c,q='иголка',kind='note');assert r.status_code==200 and f'/search/item/note/{n}' in r.text and 'иголка' in r.text
        assert '<script>alert(9)</script>' not in r.text and '&lt;script&gt;' in r.text
        r=c.get(f'/search/item/note/{n}');assert r.status_code==200 and f'/lab/projects/{p}/edit' in r.text and '&lt;script&gt;' in r.text
        assert c.get('/search/item/note/999999').status_code==404
        assert c.get('/search/item/profiles/1').status_code==404


def test_archive_and_kind_filter(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search');p,n,j,a=seeded(s)
        r=post(c,q='сопротивление',kind='journal',include_archived='0');assert f'/search/item/journal/{j}' not in r.text
        r=post(c,q='сопротивление',kind='journal',include_archived='1');assert f'/search/item/journal/{j}' in r.text and 'архив' in r.text
        assert f'/search/item/project/{p}' not in r.text


def test_search_does_not_read_paths_or_modify_rows(app_and_settings,tmp_path):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search');p,n,j,a=seeded(s);private=tmp_path/'outside.txt';private.write_text('OUTSIDE_SECRET_NEVER_INDEX')
        with db_session(s.db_path,immediate=True) as db:
            db.execute('UPDATE notes SET file_path=? WHERE id=?',(str(private),n));before=[tuple(x) for x in db.execute('SELECT * FROM notes')]
        assert 'Найдено: 0' in post(c,q='OUTSIDE_SECRET_NEVER_INDEX',include_archived='1').text
        assert c.get(f'/search/item/note/{n}').status_code==200
        with db_session(s.db_path) as db:assert [tuple(x) for x in db.execute('SELECT * FROM notes')]==before
        assert private.read_text()=='OUTSIDE_SECRET_NEVER_INDEX'


def test_query_literal_not_sql_and_invalid_inputs(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search');seeded(s)
        assert 'Найдено: 0' in post(c,q="' OR 1=1 --").text
        assert post(c,q='x',kind='notes; DROP TABLE notes').status_code==400
        assert post(c,q='x'*201).status_code==400
        assert post(c,q='x',page=1001).status_code==400
        assert post(c,q='x',page=0).status_code==400
        assert post(c,q='x\x00').status_code==400
        assert post(c,q='специальный_маркер',kind='project').status_code==200


def test_search_pagination_is_stable(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search')
        with db_session(s.db_path,immediate=True) as db:
            db.executemany('INSERT INTO projects(title) VALUES (?)',[(f'уникальный пагинатор {i}',) for i in range(65)])
        with search_connection(s.db_path,s.data_dir) as db:
            pages=[search(db,'уникальный пагинатор','project',page=p) for p in (1,2,3)]
            assert all(x['total']==65 and x['pages']==3 for x in pages)
            ids=[y['id'] for x in pages for y in x['items']];assert len(ids)==len(set(ids))==65
            assert [len(x['items']) for x in pages]==[30,30,5]
            with pytest.raises(Exception):db.execute("INSERT INTO projects(title) VALUES ('write forbidden')")
        r=post(c,q='уникальный пагинатор',kind='project',page=2);assert r.status_code==200 and 'Страница 2 / 3' in r.text


def test_all_registry_types_and_real_curriculum(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search')
        for kind in FIELDS: assert post(c,q='необычный маркер',kind=kind).status_code==200
        r=post(c,q='мультиметр',kind='lesson');assert r.status_code==200 and '/search/item/lesson/' in r.text


def test_tag_lifecycle_and_legacy_tags(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search');p,n,j,a=seeded(s)
        base=f'/search/item/note/{n}/tag'
        assert post(c,base,name='Электроника').status_code==303
        assert post(c,base,name='электроника').status_code==303
        assert post(c,f'/search/item/project/{p}/tag',name='ЭЛЕКТРОНИКА').status_code==303
        with db_session(s.db_path,immediate=True) as db:
            tags=db.execute('SELECT id FROM tags').fetchall();assert len(tags)==1
            db.execute('INSERT INTO note_tags(note_id,tag_id) VALUES (?,?)',(n,tags[0][0]))
        r=post(c,tag='электроника',include_archived='1');assert f'/search/item/note/{n}' in r.text and f'/search/item/project/{p}' in r.text
        assert post(c,base,name='ЭЛЕКТРОНИКА',action='remove').status_code==303
        r=post(c,tag='электроника');assert f'/search/item/note/{n}' not in r.text and f'/search/item/project/{p}' in r.text
        with db_session(s.db_path) as db:assert db.execute('SELECT COUNT(*) FROM tags').fetchone()[0]==1 and db.execute('SELECT COUNT(*) FROM note_tags').fetchone()[0]==0


def test_bidirectional_links_and_remove_scope(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search');p,n,j,a=seeded(s)
        url=f'/search/item/note/{n}/link'
        assert post(c,url,target_kind='project',target_id=p,note='Основание связи').status_code==303
        assert post(c,f'/search/item/project/{p}/link',target_kind='note',target_id=n).status_code==303
        with db_session(s.db_path) as db:rows=db.execute("SELECT id FROM entity_links WHERE source_type='note' AND source_id=?",(n,)).fetchall();assert len(rows)==1;link=rows[0][0]
        assert f'/search/item/project/{p}' in c.get(f'/search/item/note/{n}').text
        assert f'/search/item/note/{n}' in c.get(f'/search/item/project/{p}').text
        assert post(c,f'/search/item/journal/{j}/link/{link}/remove').status_code==404
        assert post(c,f'{url}/{link}/remove').status_code==303
        with db_session(s.db_path) as db:assert db.execute('SELECT COUNT(*) FROM entity_links WHERE id=?',(link,)).fetchone()[0]==0 and db.execute('SELECT COUNT(*) FROM notes WHERE id=?',(n,)).fetchone()[0]==1


def test_bad_link_and_tag_rejected(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search');p,n,j,a=seeded(s)
        assert post(c,f'/search/item/note/{n}/link',target_kind='note',target_id=n).status_code==400
        assert post(c,f'/search/item/note/{n}/link',target_kind='project',target_id=999999).status_code==400
        assert post(c,f'/search/item/note/{n}/tag',name=' ').status_code==400
        assert post(c,f'/search/item/note/{n}/tag',name='x'*101).status_code==400
        assert post(c,f'/search/item/note/999999/tag',name='test').status_code==400


def test_csrf_and_origin_for_new_forms(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search');p,n,j,a=seeded(s)
        for path,data in [('/search',{'q':'test'}),(f'/search/item/note/{n}/tag',{'name':'bad'}),(f'/search/item/note/{n}/link',{'target_kind':'project','target_id':p})]:
            assert c.post(path,data=data,headers={'Origin':'http://testserver'}).status_code==403
            assert c.post(path,data={**data,'csrf_token':c.cookies['nzp_csrf']},headers={'Origin':'http://evil.example'}).status_code==403
        with db_session(s.db_path) as db:assert db.execute('SELECT COUNT(*) FROM tags').fetchone()[0]==0


def test_link_picker_and_large_ids(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search');p,n,j,a=seeded(s)
        assert c.get(f'/search?source_kind=note&source_id={n}').status_code==200
        r=post(c,q='специальный_маркер',kind='project',source_kind='note',source_id=n)
        assert r.status_code==200 and f'action="/search/item/note/{n}/link"' in r.text and 'Связать с исходным материалом' in r.text
        assert c.get('/search?source_kind=note&source_id=999999').status_code==404
        assert c.get('/search/item/note/9223372036854775808').status_code==404
        assert post(c,f'/search/item/note/{n}/link',target_kind='project',target_id=2**63).status_code==400
        assert post(c,f'/search/item/note/{n}/link',target_kind='project',target_id=p).status_code==303
        assert 'Связанные материалы' in c.get(f'/search/item/project/{p}').text


def test_actual_note_and_links_survive_restart(app_and_settings):
    app,s=app_and_settings
    with TestClient(app) as c:
        c.get('/search')
        assert post(c,'/lab/projects/save',title='Эксперимент для проверки поиска',goal='Проверить тест').status_code==303
        with db_session(s.db_path) as db:pid=db.execute('SELECT id FROM projects WHERE title=?',('Эксперимент для проверки поиска',)).fetchone()[0]
        assert post(c,f'/lab/projects/{pid}/note',title='Запись измерения',body_markdown='стойкость УНИКАЛЬНЫЙ ФРАГМЕНТ').status_code==303
        with db_session(s.db_path) as db:
            row=db.execute('SELECT id,file_path FROM notes WHERE project_id=?',(pid,)).fetchone();nid=row['id'];path=s.data_dir/row['file_path']
        before=path.read_bytes()
        assert post(c,f'/search/item/note/{nid}/tag',name='Практика').status_code==303
        assert post(c,f'/search/item/note/{nid}/link',target_kind='project',target_id=pid).status_code==303
    with TestClient(create_app()) as c:
        c.get('/search');r=post(c,q='уникальный фрагмент',tag='ПРАКТИКА',kind='note')
        assert r.status_code==200 and f'/search/item/note/{nid}' in r.text
        assert f'/search/item/project/{pid}' in c.get(f'/search/item/note/{nid}').text
        assert path.read_bytes()==before
