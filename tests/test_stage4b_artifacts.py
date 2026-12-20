import hashlib
import io
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from app.config import get_settings
from app.main import create_app
from app.services import artifact_service as svc
from app.storage.db import db_session
from app.storage.files import backup_data_dir,verify_backup_dir
from app.storage.integrity import run_integrity_check
from app.storage.locks import storage_lock
from tests.test_stage3 import configure_env,SOURCE_CONTENT

@pytest.fixture
def setup(tmp_path,monkeypatch):
    configure_env(tmp_path,monkeypatch,SOURCE_CONTENT)
    yield create_app(),get_settings()
    get_settings.cache_clear()

def upload(c,name='замер.txt',payload=b'measurement 42',**fields):
    return c.post('/artifacts/upload',files={'file':(name,payload,'application/octet-stream')},data={'csrf_token':c.cookies['nzp_csrf'],**fields},headers={'Origin':'http://testserver'},follow_redirects=False)

def action(c,url,**fields):
    return c.post(url,data={'csrf_token':c.cookies['nzp_csrf'],**fields},headers={'Origin':'http://testserver'},follow_redirects=False)

def rows(s):
    with db_session(s.db_path) as db:return [dict(r) for r in db.execute('SELECT * FROM artifacts ORDER BY id')]

def achievement(s):
    with db_session(s.db_path,immediate=True) as db:return db.execute("INSERT INTO achievements(title,fact,status) VALUES ('Тестовое достижение','замер','draft')").lastrowid

def test_upload_download_restart(setup):
    app,s=setup
    with TestClient(app) as c:
        assert 'href="/artifacts"' in c.get('/').text
        assert 'multipart/form-data' in c.get('/artifacts').text
        r=upload(c,description='Тестовый замер');assert r.status_code==303,r.text
        a=rows(s)[0];assert a['sha256']==hashlib.sha256(b'measurement 42').hexdigest() and a['size_bytes']==14
        assert a['relative_path'].startswith('artifacts/') and 'замер' not in a['relative_path']
        assert 'Тестовый замер' in c.get('/artifacts').text
        assert 'Скачать файл' in c.get(r.headers['location']).text
    with TestClient(create_app()) as c:
        r=c.get(f'/artifacts/{a["id"]}/download');assert r.content==b'measurement 42'
        assert r.headers['content-type']=='application/octet-stream'
        assert r.headers['content-disposition'].startswith("attachment; filename*=UTF-8''")
        assert r.headers['cache-control']=='no-store' and r.headers['x-content-type-options']=='nosniff'
        assert c.get('/artifacts/999999/download').status_code==404

def test_evidence_keeps_status_and_links(setup):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');aid=achievement(s)
        card=f'/search/item/achievement/{aid}'
        assert 'Подтверждения и связи' in c.get('/achievements').text
        assert 'Подтверждения достижения' in c.get(card).text
        for i in range(2):assert upload(c,f'факт{i}.txt',target_kind='achievement',target_id=aid).status_code==303
        a,b=rows(s)
        with db_session(s.db_path) as db:
            links=list(db.execute('SELECT * FROM entity_links WHERE source_type=\'achievement\' AND source_id=?',(aid,)))
            assert len(links)==2 and all(r['relation']=='evidence' for r in links)
            assert db.execute('SELECT status,artifact_id FROM achievements WHERE id=?',(aid,)).fetchone()[:]==('draft',None)
        assert 'факт0.txt' in c.get(card).text and 'Тестовое достижение' in c.get(f'/search/item/artifact/{a["id"]}').text
        lid=links[0]['id'];assert action(c,f'/search/item/achievement/{aid+99}/attachment/{lid}/detach').status_code==404
        assert action(c,f'{card}/attachment/{lid}/detach').status_code==303
        assert len(rows(s))==2 and (s.data_dir/a['relative_path']).is_file()

def test_archive_restore_and_search(setup):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');upload(c);a=rows(s)[0];i=a['id'];p=s.data_dir/a['relative_path']
        assert action(c,f'/artifacts/{i}/status',action='archive').status_code==303
        assert rows(s)[0]['status']=='archived' and p.is_file()
        assert c.get(f'/artifacts/{i}/download').content==b'measurement 42'
        r=action(c,'/search',q='замер',kind='artifact',include_archived='0');assert 'Найдено: 0' in r.text
        assert action(c,f'/artifacts/{i}/status',action='restore').status_code==303
        assert rows(s)[0]['status']=='active'
        assert action(c,f'/artifacts/{i}/status',action='delete').status_code==400

@pytest.mark.parametrize('name,payload',[('../escape.txt',b'x'),('evil.svg',b'<svg/>'),('evil.exe',b'MZ'),('fake.png',b'not png'),('bad.txt',b'\xff'),('empty.txt',b''),('a\r\nb.txt',b'x')])
def test_invalid_upload(setup,name,payload):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');r=upload(c,name,payload);assert r.status_code in (400,422),r.text
        assert not rows(s) and not list(s.artifacts_dir.iterdir())

def test_size_and_length_limits(setup):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');assert upload(c,payload=b'a'*(svc.MAX_BYTES+1)).status_code==400
        assert upload(c,payload=b'a'*(svc.MAX_REQUEST_BYTES+1)).status_code==413
        r=c.post('/artifacts/upload',content=b'a'*100,headers={'Origin':'http://testserver','Content-Length':'2'});assert r.status_code==413
        assert not rows(s)

def test_csrf_origin_and_target(setup):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');f={'file':('a.txt',b'a')}
        assert c.post('/artifacts/upload',files=f,headers={'Origin':'http://testserver'}).status_code==403
        assert c.post('/artifacts/upload',files=f,data={'csrf_token':c.cookies['nzp_csrf']},headers={'Origin':'https://example.com'}).status_code==403
        assert upload(c,target_kind='achievement',target_id=999999).status_code==400
        assert upload(c,target_kind='artifacts',target_id=1).status_code==400
        assert not rows(s) and not list(s.artifacts_dir.iterdir())

def test_tamper_detected_download_integrity_backup(setup):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');upload(c);a=rows(s)[0];p=s.data_dir/a['relative_path'];p.write_bytes(b'changed bytes!')
        assert c.get(f'/artifacts/{a["id"]}/download').status_code==409
        with db_session(s.db_path) as db:report=run_integrity_check(db,s.data_dir)
        assert report['status']=='critical' and any(x['category']=='artifact_integrity' for x in report['issues'])
        with pytest.raises((ValueError,RuntimeError)):backup_data_dir(s.data_dir,s.backups_dir,db_path=s.db_path)
        assert p.read_bytes()==b'changed bytes!'

def test_safe_backup_and_missing_file(setup):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');upload(c);a=rows(s)[0];p=s.data_dir/a['relative_path']
        backup=backup_data_dir(s.data_dir,s.backups_dir,db_path=s.db_path)
        assert (backup/a['relative_path']).read_bytes()==p.read_bytes()
        p.unlink();assert c.get(f'/artifacts/{a["id"]}/download').status_code==409
        with db_session(s.db_path) as db:report=run_integrity_check(db,s.data_dir)
        assert report['status']=='critical'

def test_external_path_rejected(setup,tmp_path):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');upload(c);a=rows(s)[0];outside=tmp_path/'private.txt';outside.write_bytes(b'measurement 42')
        with db_session(s.db_path,immediate=True) as db:db.execute('UPDATE artifacts SET relative_path=? WHERE id=?',(str(outside),a['id']))
        assert c.get(f'/artifacts/{a["id"]}/download').status_code==409 and outside.read_bytes()==b'measurement 42'

def test_transaction_failure_preserves_orphan(setup,monkeypatch):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');aid=achievement(s)
        def fail(*args,**kwargs):raise ValueError('injected failure')
        monkeypatch.setattr(svc,'add_link',fail)
        assert upload(c,target_kind='achievement',target_id=aid).status_code==400
        assert not rows(s)
        files=list(s.artifacts_dir.iterdir());assert len(files)==1 and files[0].read_bytes()==b'measurement 42'
        with db_session(s.db_path) as db:report=run_integrity_check(db,s.data_dir)
        assert report['status']=='warning' and any(x['category']=='artifact_orphan' for x in report['issues'])
        backup=backup_data_dir(s.data_dir,s.backups_dir,db_path=s.db_path)
        assert (backup/'artifacts'/files[0].name).read_bytes()==b'measurement 42'

def test_real_process_exit_before_commit(setup):
    app,s=setup
    with TestClient(app) as c:c.get('/')
    script='''import io,os,sys
from pathlib import Path
from app.services.artifact_service import create_attachment
from app.storage.db import db_session
from app.storage.locks import storage_lock
root=Path(sys.argv[1])
with storage_lock(root),db_session(root/'db/app.db',immediate=True) as db:
    create_attachment(db,root,io.BytesIO(b'crash evidence'),'test.txt')
    os._exit(73)
'''
    result=subprocess.run([sys.executable,'-c',script,str(s.data_dir)],cwd=Path(__file__).resolve().parents[1],timeout=30)
    assert result.returncode==73
    with TestClient(create_app()) as c:
        c.get('/')
        assert not rows(s)
        assert len(list(s.artifacts_dir.iterdir()))==1
        with db_session(s.db_path) as db:report=run_integrity_check(db,s.data_dir)
        assert any(x['category']=='artifact_orphan' for x in report['issues'])
        assert upload(c).status_code==303


def test_windows_filename_normalization(setup):
    app,s=setup
    with pytest.raises(ValueError):svc.clean_filename(r'C:\escape.txt')
    with TestClient(app) as c:
        c.get('/')
        # Starlette's multipart parser may normalize a legacy full Windows path.
        r=upload(c,r'C:\escape.txt',b'x')
        if r.status_code==303:
            a=rows(s)[0]
            assert a['original_name']=='escape.txt' and (s.data_dir/a['relative_path']).read_bytes()==b'x'
        else:assert r.status_code==400 and not rows(s)


def test_signature_allowlist_and_no_inline(setup):
    app,s=setup
    with TestClient(app) as c:
        c.get('/')
        for name,data in [('схема.png',b'\x89PNG\r\n\x1a\nexample'),('документ.pdf',b'%PDF-1.4 example'),('кадр.jpg',b'\xff\xd8\xffexample'),('таблица.csv',b'a,b\n1,2')]:
            assert upload(c,name,data).status_code==303
            a=rows(s)[-1];r=c.get(f'/artifacts/{a["id"]}/download')
            assert r.content==data and r.headers['content-type']=='application/octet-stream'


def test_file_link_refused(setup,tmp_path):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');upload(c);a=rows(s)[0];p=s.data_dir/a['relative_path'];p.unlink()
        outside=tmp_path/'outside.txt';outside.write_bytes(b'measurement 42')
        try:p.symlink_to(outside)
        except OSError:
            # Windows may prohibit symlinks; directory junctions tested in 4A.5.
            if os.name!='nt':raise
            # Exercise path validation on Windows regardless of symlink privilege.
            with db_session(s.db_path,immediate=True) as db:db.execute('UPDATE artifacts SET relative_path=? WHERE id=?',('../outside.txt',a['id']))
        assert c.get(f'/artifacts/{a["id"]}/download').status_code==409
        assert outside.read_bytes()==b'measurement 42'
