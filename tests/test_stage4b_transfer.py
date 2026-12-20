import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from app.config import get_settings
from app.main import create_app
from app.services import transfer_service as svc
from app.storage.db import db_session
from app.storage.locks import acquire_instance_lock
from tests.test_stage3 import configure_env, SOURCE_CONTENT


@pytest.fixture
def setup(tmp_path,monkeypatch):
    configure_env(tmp_path,monkeypatch,SOURCE_CONTENT)
    yield create_app(),get_settings()
    get_settings.cache_clear()


def action(c,url,**data):
    return c.post(url,data={'csrf_token':c.cookies['nzp_csrf'],**data},headers={'Origin':'http://testserver'},follow_redirects=False)


def markdown(c, name='Мультиметр.md', body=b'# Test\n\n42', **data):
    return c.post('/system/transfer/note',files={'file':(name,body,'text/markdown')},data={'csrf_token':c.cookies['nzp_csrf'],**data},headers={'Origin':'http://testserver'},follow_redirects=False)


def make_archive(setup):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');assert markdown(c).status_code==303
        assert c.post('/artifacts/upload',files={'file':('замер.txt',b'42','text/plain')},data={'csrf_token':c.cookies['nzp_csrf']},headers={'Origin':'http://testserver'},follow_redirects=False).status_code==303
        with db_session(s.db_path,immediate=True) as db:
            lid=db.execute('SELECT id FROM lessons LIMIT 1').fetchone()[0]
            db.execute("UPDATE lesson_progress SET status='completed',user_notes='проверка' WHERE lesson_id=?",(lid,))
            nid=db.execute('SELECT id FROM notes').fetchone()[0];aid=db.execute('SELECT id FROM artifacts').fetchone()[0]
            db.execute("INSERT INTO entity_links(source_type,source_id,target_type,target_id) VALUES ('note',?,'artifact',?)",(nid,aid))
        p=svc.export_portable(s.data_dir)
    return s,p


def rewrite(p, edit_records=None, extra=None, edit_manifest=None, mutate=None):
    with zipfile.ZipFile(p) as z: content={n:z.read(n) for n in z.namelist()}
    manifest=json.loads(content['manifest.json']);records=json.loads(content['records.json'])
    if edit_records:
        edit_records(records['tables']);content['records.json']=json.dumps(records,ensure_ascii=False).encode()
        for e in manifest['files']:
            if e['path']=='records.json': e.update(size=len(content['records.json']),sha256=hashlib.sha256(content['records.json']).hexdigest())
    if edit_manifest:edit_manifest(manifest)
    content['manifest.json']=json.dumps(manifest,ensure_ascii=False).encode()
    if mutate:mutate(content)
    out=p.with_name('modified-'+p.name)
    with zipfile.ZipFile(out,'w') as z:
        for n,b in content.items():z.writestr(n,b)
        if extra:z.writestr(*extra)
    return out


def test_full_roundtrip_and_restart(setup,monkeypatch):
    s,p=make_archive(setup);target=s.data_dir.with_name('imported')
    with zipfile.ZipFile(p) as z:
        assert 'records.json' in z.namelist() and 'manifest.json' in z.namelist()
        assert not any(n.endswith('.db') for n in z.namelist())
        assert any(n.startswith('files/notes/') for n in z.namelist())
        assert any(n.startswith('files/artifacts/') for n in z.namelist())
    summary=svc.verify_portable(p);assert summary['records']['notes']==1 and summary['files']==2
    before=svc.sha256_file(s.db_path)
    assert svc.import_new(p,target,s.data_dir,s.content_dir)==summary
    assert svc.sha256_file(s.db_path)==before
    with db_session(target/'db/app.db') as db,db_session(s.db_path) as source:
        for t in svc.TABLES:
            if t=='import_batches':continue
            assert [tuple(x) for x in db.execute(f'SELECT * FROM {t}')]==[tuple(x) for x in source.execute(f'SELECT * FROM {t}')],t
        assert db.execute('SELECT mode FROM import_batches ORDER BY id DESC').fetchone()[0]=='portable-new'
        aid=db.execute('SELECT id FROM artifacts').fetchone()[0]
    monkeypatch.setenv('NZP_DATA_DIR',str(target));get_settings.cache_clear()
    with TestClient(create_app()) as c:
        assert c.get(f'/artifacts/{aid}/download').content==b'42'
        assert c.get('/lab').status_code==200
        assert c.get('/system/integrity').status_code==200
    with db_session(target/'db/app.db') as db:
        assert db.execute("SELECT user_notes FROM lesson_progress WHERE status='completed'").fetchone()[0]=='проверка'


def test_export_ui_and_nonrecursive(setup):
    app,s=setup
    with TestClient(app) as c:
        assert '/system/transfer' in c.get('/').text
        assert 'Создать и скачать ZIP' in c.get('/system/transfer').text
        assert c.post('/system/transfer/export').status_code==403
        for _ in range(2):
            r=action(c,'/system/transfer/export');assert r.status_code==200,r.text
            assert r.headers['content-type']=='application/zip' and r.headers['cache-control']=='no-store'
        files=list(s.exports_dir.glob('*.zip'));assert len(files)==2
        for p in files:
            with zipfile.ZipFile(p) as z:assert not any('exports/' in n or 'backups/' in n for n in z.namelist())


def test_markdown_new_only_and_sanitized(setup):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');raw='<script>alert(1)</script>\n\nТекст'.encode('utf-8')
        r=markdown(c,body=raw);assert r.status_code==303,r.text
        assert markdown(c,body=raw).status_code==303
        with db_session(s.db_path) as db:
            rows=db.execute('SELECT * FROM notes ORDER BY id').fetchall()
            assert len(rows)==2 and rows[0]['file_path']!=rows[1]['file_path'] and rows[0]['body_markdown']==raw.decode()
        from app.services.safe_markdown import render_user_markdown
        assert '<script>' not in render_user_markdown(rows[0]['body_markdown'])
        assert c.get(r.headers['location']).status_code==200


@pytest.mark.parametrize('name,body',[('bad.exe',b'MZ'),('bad.md',b'\xff'),('bad.md',b''),('bad.md',b'a'*50001),('bad.md',b'\x00')],ids=['bad-extension','invalid-utf8','empty','oversize','nul-byte'])
def test_reject_note(setup,name,body):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');assert markdown(c,name,body).status_code==400
        with db_session(s.db_path) as db:assert db.execute('SELECT COUNT(*) FROM notes').fetchone()[0]==0


@pytest.mark.parametrize('name',['../escape.txt','files/notes/../escape.md','files/notes/CON.md','files/notes/AUX.md','files/notes/a.md:stream','files/artifacts/a.exe','C:/escape.md','files\\notes\\a.md'])
def test_reject_unsafe_zip(setup,name):
    s,p=make_archive(setup);bad=rewrite(p,extra=(name,b'x'));target=s.data_dir.with_name('rejected')
    with pytest.raises(ValueError):svc.import_new(bad,target,s.data_dir,s.content_dir)
    assert not target.exists()


def test_reject_symlink_and_duplicate(setup):
    s,p=make_archive(setup)
    i=zipfile.ZipInfo('files/notes/symlink.md');i.create_system=3;i.external_attr=(stat.S_IFLNK|0o777)<<16
    bad=rewrite(p,extra=(i,b'outside'))
    with pytest.raises(ValueError):svc.verify_portable(bad)
    with zipfile.ZipFile(p) as z: name=next(n for n in z.namelist() if n.startswith('files/notes/'))
    bad=rewrite(p,extra=(name.upper().replace('FILES/NOTES/','files/notes/'),b'x'))
    with pytest.raises(ValueError):svc.verify_portable(bad)


def test_checksum_and_unknown_entry(setup):
    s,p=make_archive(setup)
    bad=rewrite(p,mutate=lambda c:c.update({'records.json':c['records.json'].replace(b'42',b'43',1)}))
    with pytest.raises(ValueError):svc.verify_portable(bad)
    bad=rewrite(p,edit_manifest=lambda m:m['files'].pop())
    with pytest.raises(ValueError):svc.verify_portable(bad)


@pytest.mark.parametrize('edit',[lambda t:t['notes'][0].update(file_path='../x.md'),lambda t:t['notes'][0].update(body_markdown='different'),lambda t:t['notes'][0].update(extra_sql='DROP TABLE notes'),lambda t:t['notes'][0].update(id=True),lambda t:t['notes'][0].update(project_id=999999),lambda t:t['entity_links'][0].update(target_id=999999),lambda t:t['artifacts'][0].update(sha256='0'*64)])
def test_strict_records_with_valid_hashes(setup,edit):
    s,p=make_archive(setup);bad=rewrite(p,edit_records=edit);target=s.data_dir.with_name('rejected')
    with pytest.raises((ValueError,sqlite3.IntegrityError)):svc.import_new(bad,target,s.data_dir,s.content_dir)
    assert not target.exists() and s.db_path.is_file()


def test_reject_existing_or_nested_target(setup):
    s,p=make_archive(setup);other=s.data_dir.with_name('existing');other.mkdir();(other/'sentinel').write_text('keep')
    for t in (s.data_dir,other,s.data_dir/'nested'):
        with pytest.raises(ValueError):svc.import_new(p,t,s.data_dir,s.content_dir)
    assert (other/'sentinel').read_text()=='keep'


def test_target_locked(setup):
    from app.storage.locks import StorageLockedError
    s,p=make_archive(setup);target=s.data_dir.with_name('new')
    lock=acquire_instance_lock(target)
    try:
        with pytest.raises(StorageLockedError):svc.import_new(p,target,s.data_dir,s.content_dir)
    finally:lock.close()
    assert not target.exists()


def test_export_conflict_and_recovery_block(setup):
    s,p=make_archive(setup)
    with db_session(s.db_path) as db:rel=db.execute('SELECT file_path FROM notes').fetchone()[0]
    note=s.data_dir/rel;note.write_text('third version',encoding='utf-8')
    with pytest.raises(ValueError,match='conflict'):svc.export_portable(s.data_dir)
    assert note.read_text()=='third version'
    assert len(list(s.exports_dir.glob('*.zip')))==1 and not list(s.exports_dir.glob('.tmp*'))


def test_cli_confirmation_and_new_target(setup,capsys):
    from scripts.portable_transfer import main
    s,p=make_archive(setup);target=s.data_dir.with_name('cli-import')
    assert main(['verify',str(p)])==0
    assert main(['import-new',str(p),'--target',str(target),'--confirm','NO'])==1 and not target.exists()
    assert main(['import-new',str(p),'--target',str(target),'--confirm','IMPORT-NEW'])==0 and (target/'db/app.db').is_file()


def test_edit_imported_note_and_revision(setup):
    app,s=setup
    with TestClient(app) as c:
        c.get('/');r=markdown(c);url=r.headers['location'].split('?')[0]
        assert 'Мультиметр' in c.get(url).text and url in c.get('/lab').text
        with db_session(s.db_path) as db:nid=db.execute('SELECT id FROM notes').fetchone()[0]
        assert url in c.get(f'/search/item/note/{nid}').text
        r=action(c,f'/lab/notes/{nid}/save',title='Изменено',body_markdown='new body',expected_revision='1',back_url=url)
        assert r.status_code==303 and r.headers['location']==url+'?saved=1'
        assert action(c,f'/lab/notes/{nid}/save',title='stale',body_markdown='old body',expected_revision='1',back_url=url).status_code==409
        with db_session(s.db_path) as db:
            row=db.execute('SELECT * FROM notes').fetchone();assert row['body_markdown']=='new body' and row['revision']==2
        assert (s.data_dir/row['file_path']).read_text()=='new body'


def test_size_limit_and_missing_manifest(setup,monkeypatch):
    s,p=make_archive(setup)
    monkeypatch.setattr(svc,'MAX_TOTAL',100)
    with pytest.raises(ValueError):svc.verify_portable(p)
    target=s.data_dir.with_name('rejected')
    with pytest.raises(ValueError):svc.import_new(p,target,s.data_dir,s.content_dir)
    assert not target.exists()


def test_missing_note_and_blocked_export(setup):
    s,p=make_archive(setup)
    from app.storage.recovery import recovery_root
    rr=recovery_root(s.data_dir);rr.mkdir(exist_ok=True);(rr/'unfinished').mkdir()
    with pytest.raises(ValueError,match='Unfinished recovery'):svc.export_portable(s.data_dir)
    (rr/'unfinished').rmdir()
    with db_session(s.db_path) as db:rel=db.execute('SELECT file_path FROM notes').fetchone()[0]
    (s.data_dir/rel).unlink()
    with pytest.raises(ValueError,match='Missing payload'):svc.export_portable(s.data_dir)
    assert p.is_file()


def test_valid_hash_malformed_metadata(setup):
    s,p=make_archive(setup)
    bad=rewrite(p,edit_records=lambda t:t['lessons'][0].update(meta_json='{"illustrations":123}'))
    with pytest.raises(ValueError):svc.verify_portable(bad)


def test_import_process_crash_before_publish(setup):
    s,p=make_archive(setup);target=s.data_dir.with_name('crash-target')
    # Kill child after all validation/SQLite commit, immediately before publish.
    code='''import os,sys
from pathlib import Path
from app.services import transfer_service as svc
original=svc.os.rename
def crash(src,dst):
    if Path(dst)==Path(sys.argv[2]): os._exit(79)
    return original(src,dst)
svc.os.rename=crash
svc.import_new(Path(sys.argv[1]),Path(sys.argv[2]),Path(sys.argv[3]))
'''
    result=subprocess.run([sys.executable,'-c',code,str(p),str(target),str(s.data_dir)],cwd=Path(__file__).resolve().parents[1],timeout=30)
    assert result.returncode==79 and not target.exists() and p.is_file()
    assert svc.import_new(p,target,s.data_dir)['files']==2
    assert (target/'db/app.db').is_file() and s.db_path.is_file()
