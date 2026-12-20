from pathlib import Path
from html.parser import HTMLParser
import os
import shutil
import subprocess
import json
import pytest
from fastapi.testclient import TestClient
from app.config import get_settings
from app.main import create_app
from app.services.safe_markdown import render_markdown_safe, render_user_markdown, looks_like_unsafe_svg
from app.domain.curriculum import load_curriculum
from app.storage.files import safe_resolve_under, atomic_write_text
from app.storage.locks import acquire_instance_lock
from app.storage.recovery import recover_pending_operations, RecoveryBlockedError
from app.storage.db import db_session
from app.web.routes.ui import _safe_back_url

CONTENT = Path(__file__).resolve().parents[1] / 'content'

class Forms(HTMLParser):
    def __init__(self):
        super().__init__(); self.forms=[]; self.current=None
    def handle_starttag(self, tag, attrs):
        a=dict(attrs)
        if tag=='form':
            self.current={'action':a.get('action'), 'method':a.get('method','get').lower(), 'tokens':[]};self.forms.append(self.current)
        if tag=='input' and self.current is not None and a.get('name')=='csrf_token': self.current['tokens'].append(a.get('value'))
    def handle_endtag(self, tag):
        if tag=='form':self.current=None

@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv('NZP_DATA_DIR',str(tmp_path/'data'));monkeypatch.setenv('NZP_CONTENT_DIR',str(CONTENT));monkeypatch.setenv('NZP_HOST','127.0.0.1');monkeypatch.setenv('NZP_PORT','8000')
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()

def test_first_browser_form_submission_without_header(app):
    with TestClient(app) as c:
        page=c.get('/profile'); parser=Forms();parser.feed(page.text)
        token=c.cookies['nzp_csrf']; assert token and 'HttpOnly' in page.headers['set-cookie']
        posts=[f for f in parser.forms if f['method']=='post'];assert posts
        assert all(f['tokens']==[token] for f in posts)
        assert page.headers['cache-control']=='no-store'
        r=c.post('/profile/save',data={'display_name':'Browser form','csrf_token':token},headers={'Origin':'http://testserver'},follow_redirects=False)
        assert r.status_code==303
        assert 'Browser form' in c.get('/profile').text

def test_every_rendered_post_form_uses_cookie_token(app):
    with TestClient(app) as c:
        c.get('/');token=c.cookies['nzp_csrf']
        with db_session(app.state.settings.db_path) as db: lid=db.execute('SELECT id FROM lessons LIMIT 1').fetchone()[0]
        count=0
        for path in ('/','/profile','/academy','/lab','/journal','/achievements',f'/academy/lessons/{lid}','/academy/programs/program-temperature-stand'):
            page=c.get(path); assert page.status_code==200
            parser=Forms();parser.feed(page.text)
            for f in parser.forms:
                if f['method']=='post':
                    count+=1;assert f['tokens']==[token],(path,f)
        assert count>=12

def test_wrong_origin_even_other_loopback_rejected(app):
    with TestClient(app) as c:
        c.get('/');token=c.cookies['nzp_csrf']
        for origin in ['http://localhost:8000','http://127.0.0.1:8000','https://testserver','http://testserver/path','null','http://[bad','http://evil.example']:
            r=c.post('/profile/save',headers={'Origin':origin},data={'display_name':'forbidden','csrf_token':token},follow_redirects=False)
            assert r.status_code==403,origin
        assert 'forbidden' not in c.get('/profile').text

def test_csrf_negative_and_referer(app):
    with TestClient(app) as c:
        c.get('/');token=c.cookies['nzp_csrf']
        for headers,data in [({}, {'csrf_token':token}),({'Origin':'http://testserver'},{}),({'Origin':'http://testserver'},{'csrf_token':'не токен'}),({'Origin':'http://testserver','X-NZP-CSRF':'bad'},{'csrf_token':token})]:
            assert c.post('/profile/save',headers=headers,data=data,follow_redirects=False).status_code==403
        assert c.get('/',headers={'Host':'evil.example'}).status_code==400
        assert c.post('/profile/save',headers={'Referer':'http://testserver/profile'},data={'csrf_token':token,'display_name':'Referer'},follow_redirects=False).status_code==303

def test_markdown_attributes_sanitized_after_render():
    p='/content/temperature-stand/'
    raw='''<img src="https://evil.example/track" onerror="alert(1)"><a href="javascript:alert(1)">x</a><script>alert(1)</script>

![ref][outside]

[outside]: https://evil.example/a.svg

<img src="/content/temperature-stand/%2e%2e/private.svg"><img src="/content/other/a.svg"><img src="/content/temperature-stand/%252e%252e/a.svg">

![ok](assets/test.svg)

[website](https://example.com)
'''
    result=render_markdown_safe(raw,trusted_local_prefix=p)
    assert 'src="https:' not in result and 'onerror=' not in result and '<script' not in result and 'href="javascript:' not in result
    assert '%2e' not in result and 'src="/content/other' not in result and '%252e' not in result
    assert 'src="'+p+'assets/test.svg"' in result and 'href="https://example.com"' in result
    assert 'src=' not in render_user_markdown('<img src="/content/temperature-stand/a.svg">')

def test_all_shipped_svgs_pass_passive_policy(app):
    paths=list(CONTENT.glob('programs/**/*.svg'));assert paths
    with TestClient(app) as c:
        for p in paths:
            assert looks_like_unsafe_svg(p.read_bytes()) is None,p
            url='/content/'+p.relative_to(CONTENT/'programs').as_posix()
            r=c.get(url);assert r.status_code==200; assert 'sandbox' in r.headers['content-security-policy']

@pytest.mark.parametrize('bad',[b'<script/>',b'<foreignObject/>',b'<rect onload="x"/>',b'<rect fill="url(https://example.com/x)"/>',b'<image href="https://example.com/a"/>',b'<rect style="fill:red"/>',b'<animate/>',b'<use href="#x"/>'])
def test_svg_rejects_active_elements(bad):
    assert looks_like_unsafe_svg(b'<svg xmlns="http://www.w3.org/2000/svg">'+bad+b'</svg>')

def test_svg_rejects_dtd_and_non_utf8():
    assert looks_like_unsafe_svg(b'<!DOCTYPE svg [<!ENTITY x "a">]><svg xmlns="http://www.w3.org/2000/svg"/>')
    assert looks_like_unsafe_svg('<svg xmlns="http://www.w3.org/2000/svg"/>'.encode('utf-16'))

@pytest.mark.parametrize('rel',['../outside.md','notes/../db/app.db','notes/CON.md','notes/LPT1.txt','notes/a:stream','notes/evil.','notes/a?b','notes/COM¹.txt'])
def test_unsafe_relative_paths(tmp_path,rel):
    with pytest.raises(ValueError):safe_resolve_under(tmp_path,Path(rel))

def test_local_redirect_no_backslash_or_encoded_escape():
    for value in ('//evil.example','/\\evil.example','/%2f/evil.example','https://evil.example','/a\nb'):
        assert _safe_back_url(value,'/lab')=='/lab'
    assert _safe_back_url('/lab/projects/1/edit','/lab')=='/lab/projects/1/edit'

def test_bad_journal_date_rejected(app):
    with TestClient(app) as c:
        c.get('/');token=c.cookies['nzp_csrf']
        r=c.post('/journal/save',data={'entry_date':'../notes/escape','title':'x','body_markdown':'y','csrf_token':token},headers={'Origin':'http://testserver'},follow_redirects=False)
        assert r.status_code==303 and 'invalid_date' in r.headers['location']
        with db_session(app.state.settings.db_path) as db:assert db.execute('SELECT count(*) FROM journal_entries').fetchone()[0]==0

def make_dir_link(link,target):
    if os.name=='nt':
        # Junction creation does not require developer mode or administrator.
        result=subprocess.run(['cmd','/d','/c','mklink','/J',str(link),str(target)],capture_output=True)
        assert result.returncode==0, result.stderr
    else:link.symlink_to(target,target_is_directory=True)

def test_real_directory_junction_or_symlink(tmp_path):
    outside=tmp_path/'outside';outside.mkdir();(outside/'secret.md').write_text('outside');base=tmp_path/'base';base.mkdir();link=base/'link';make_dir_link(link,outside)
    try:
        for parent, target in [(base,link/'secret.md'),(link,link/'secret.md'),(base,link/'new.md')]:
            with pytest.raises(ValueError):safe_resolve_under(parent,target)
        with pytest.raises(ValueError):atomic_write_text(link/'secret.md','changed')
        assert (outside/'secret.md').read_text()=='outside'
    finally:
        if os.name=='nt':link.rmdir()
        else:link.unlink()

def test_curriculum_rejects_directory_junction(tmp_path):
    root=tmp_path/'content';root.mkdir();link=root/'programs';make_dir_link(link,CONTENT/'programs')
    try:assert not load_curriculum(root).ok
    finally:
        if os.name=='nt':link.rmdir()
        else:link.unlink()

def test_recovery_refuses_non_markdown_target(app):
    with TestClient(app): pass
    root=app.state.settings.data_dir;op=root/'.nzp-recovery'/'bad';op.mkdir(parents=True)
    target=root/'db'/'app.db';before=target.read_bytes()
    import hashlib
    payload=b'wrong';(op/'new.md').write_bytes(payload)
    (op/'manifest.json').write_text(json.dumps({'version':1,'op_id':'bad','entity_type':'note','operation':'create','target_rel_path':'db/app.db','new_sha256':hashlib.sha256(payload).hexdigest(),'state':'prepared'}))
    with pytest.raises(RecoveryBlockedError):recover_pending_operations(db_path=target,data_dir=root)
    assert target.read_bytes()==before and (root/'.nzp-recovery'/'recovery-blocked.json').is_file()

def test_recovery_junction_preserved_and_blocked(app,tmp_path):
    with TestClient(app):pass
    root=app.state.settings.data_dir;outside=tmp_path/'outside';outside.mkdir();(outside/'private.txt').write_text('keep');link=root/'.nzp-recovery'/'linked';make_dir_link(link,outside)
    try:
        with pytest.raises(RecoveryBlockedError):recover_pending_operations(db_path=app.state.settings.db_path,data_dir=root)
        assert (outside/'private.txt').read_text()=='keep'
        assert (root/'.nzp-recovery'/'recovery-blocked.json').is_file()
    finally:
        if os.name=='nt':link.rmdir()
        else:link.unlink()
