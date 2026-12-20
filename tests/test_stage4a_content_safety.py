from pathlib import Path
import json
import shutil
import pytest
from app.config import get_settings
from app.main import create_app
from app.services.content_service import sync_content, last_sync_status, review_hash
from app.storage.db import db_session
from app.storage.recovery import recovery_root
from tests.test_stage3 import configure_env, _authed_client, lesson_id, SOURCE_CONTENT

OLD='lesson-ts-l0-01'
NEW='lesson-ts-l0-renamed'

@pytest.fixture
def setup(tmp_path, monkeypatch):
    root=tmp_path/'content'
    shutil.copytree(SOURCE_CONTENT,root)
    configure_env(tmp_path,monkeypatch,root)
    yield root,get_settings()
    get_settings.cache_clear()

def lesson_file(root):
    return root/'programs'/'temperature-stand'/'lessons'/f'{OLD}.md'

def state(settings,lid):
    with db_session(settings.db_path) as c:
        return {t:[tuple(r) for r in c.execute(f'SELECT * FROM {t} WHERE lesson_id=?',(lid,))] for t in ('lesson_progress','notes','self_checks','achievements')}

def study(c,lid):
    for suffix,data in [('progress',{'action':'known'}),('note',{'title':'test note','body_markdown':'synthetic text'}),('self-check',{'question':'test question','answer':'test answer'}),('achievement',{'title':'test achievement','fact':'test fact'})]:
        assert c.post(f'/academy/lessons/{lid}/{suffix}',data=data,follow_redirects=False).status_code==303

def rename(root):
    f=lesson_file(root)
    f.write_text(f.read_text(encoding='utf-8').replace(OLD,NEW),encoding='utf-8')
    for file in root.glob('programs/*/lessons/*.md'):
        text=file.read_text(encoding='utf-8')
        if OLD in text:file.write_text(text.replace(OLD,NEW),encoding='utf-8')

def mapping(root,old=OLD,new=NEW):
    (root/'id-migrations.json').write_text(json.dumps([{'table':'lessons','old':old,'new':new}]),encoding='utf-8')

def test_rename_keeps_all_personal_rows_and_is_idempotent(setup):
    root,s=setup
    with _authed_client(create_app()) as c:
        lid=lesson_id(s.db_path,OLD);study(c,lid);before=state(s,lid)
        rename(root);mapping(root)
        result=sync_content(s);assert result.ok,result.errors
        assert lesson_id(s.db_path,NEW)==lid
        assert state(s,lid)==before
        assert any(x['kind']=='rename' for x in result.changes)
        assert sync_content(s).changes==[]
        assert state(s,lid)==before
        assert 'test note' in c.get(f'/academy/lessons/{lid}').text

def test_unmapped_id_change_is_rejected(setup):
    root,s=setup
    with _authed_client(create_app()) as c:
        lid=lesson_id(s.db_path,OLD);study(c,lid);before=state(s,lid)
        rename(root);result=sync_content(s)
        assert not result.ok
        assert lesson_id(s.db_path,OLD)==lid and state(s,lid)==before

def test_removed_and_reactivated_history(setup):
    root,s=setup
    with _authed_client(create_app()) as c:
        lid=lesson_id(s.db_path,OLD);study(c,lid);before=state(s,lid)
        f=lesson_file(root);text=f.read_bytes();f.unlink()
        result=sync_content(s);assert result.ok
        assert any(x['kind']=='removed' and x['id']==lid and x['table']=='lessons' for x in result.changes)
        assert state(s,lid)==before
        assert 'Снятые с программы уроки' in c.get('/academy').text
        assert 'Урок снят с текущей программы' in c.get(f'/academy/lessons/{lid}').text
        f.write_bytes(text);assert sync_content(s).ok
        assert lesson_id(s.db_path,OLD)==lid
        assert state(s,lid)['notes']==before['notes']

def test_review_stale_ack_and_no_progress_reset(setup):
    root,s=setup
    with _authed_client(create_app()) as c:
        lid=lesson_id(s.db_path,OLD);study(c,lid);before=state(s,lid)
        f=lesson_file(root);text=f.read_text(encoding='utf-8')
        f.write_text(text+'\nПервое обновление.\n',encoding='utf-8');assert sync_content(s).ok
        with db_session(s.db_path) as db:h1=review_hash(db,lid)
        assert h1 and state(s,lid)==before
        assert "Обновлено изученных материалов" in c.get("/academy").text
        assert "материал обновлён" in c.get("/academy/programs/program-temperature-stand").text
        f.write_text(text+'\nВторое обновление.\n',encoding='utf-8');assert sync_content(s).ok
        with db_session(s.db_path) as db:h2=review_hash(db,lid)
        assert h2 and h2!=h1
        assert c.post(f'/academy/lessons/{lid}/acknowledge-update',data={'content_hash':h1}).status_code==409
        assert state(s,lid)==before
        assert 'Материал обновлён' in c.get(f'/academy/lessons/{lid}').text
        before_ack=state(s,lid)
        assert c.post(f'/academy/lessons/{lid}/acknowledge-update',data={'content_hash':h2},follow_redirects=False).status_code==303
        assert state(s,lid)==before_ack
        assert sync_content(s).ok
        with db_session(s.db_path) as db:assert review_hash(db,lid) is None

def test_duplicate_module_id_fails_before_mutation(setup):
    root,s=setup
    with _authed_client(create_app()):
        program=root/'programs'/'temperature-stand'/'program.md'
        d=root/'programs'/'duplicate';d.mkdir()
        text=program.read_text(encoding='utf-8').replace('program-temperature-stand','program-duplicate')
        (d/'program.md').write_text(text,encoding='utf-8')
        result=sync_content(s);assert not result.ok
        assert any('module-ts-' in e for e in result.errors)

def test_mapping_collision_rolls_back(setup):
    root,s=setup
    with _authed_client(create_app()):
        lid=lesson_id(s.db_path,OLD)
        rename(root);mapping(root)
        with db_session(s.db_path) as db:
            mid=db.execute('SELECT module_id FROM lessons WHERE id=?',(lid,)).fetchone()[0]
            db.execute("INSERT INTO lessons(module_id,title,external_id,source) VALUES(?,?,?,'manual')",(mid,'manual',NEW))
        assert not sync_content(s).ok
        assert lesson_id(s.db_path,OLD)==lid

def test_manual_routes_do_not_edit_markdown(setup):
    root,s=setup
    with _authed_client(create_app()) as c:
        with db_session(s.db_path) as db:
            ids={t:db.execute(f"SELECT id FROM {t} WHERE source='markdown' LIMIT 1").fetchone()[0] for t in ('directions','programs','modules','lessons')}
        for t,i in ids.items():
            assert c.post(f'/academy/{t}/{i}/archive').status_code==409
            assert c.post(f'/academy/{t}/save',data={'id':i,'title':'bad','program_id':ids['programs'],'module_id':ids['modules']}).status_code==409
        assert c.post('/academy/directions/save',data={'title':'manual'},follow_redirects=False).status_code==303
        assert sync_content(s).ok
        with db_session(s.db_path) as db:assert db.execute("SELECT 1 FROM directions WHERE title='manual' AND source='manual'").fetchone()

def test_empty_or_pending_sync_does_not_deactivate(setup):
    root,s=setup
    with _authed_client(create_app()):
        lid=lesson_id(s.db_path,OLD)
        shutil.rmtree(root/'programs')
        assert not sync_content(s).ok
        with db_session(s.db_path) as db:assert db.execute('SELECT content_active FROM lessons WHERE id=?',(lid,)).fetchone()[0]==1
        marker=recovery_root(s.data_dir)/'pending-test';marker.mkdir(parents=True)
        result=sync_content(s);assert not result.ok and 'восстановления' in result.message
        assert marker.exists()

def test_structured_report_and_no_change_on_repeated_sync(setup):
    root,s=setup
    with _authed_client(create_app()) as c:
        assert sync_content(s).changes==[]
        status=last_sync_status(s);assert status['report']['changes']==[]
        assert 'Последняя синхронизация' in c.get('/academy').text
        with db_session(s.db_path) as db:
            db.execute("INSERT INTO content_sync_log(source,status,message) VALUES('markdown','ok','legacy')")
        assert last_sync_status(s)['message']=='legacy'

def test_mapping_rollback_if_later_sync_write_fails(setup,monkeypatch):
    root,s=setup
    with _authed_client(create_app()) as c:
        lid=lesson_id(s.db_path,OLD);study(c,lid);before=state(s,lid)
        rename(root);mapping(root)
        from app.services import content_service
        def fail(*args,**kwargs):raise RuntimeError('synthetic write failure')
        with monkeypatch.context() as m:
            m.setattr(content_service,'_sync_program',fail)
            assert not sync_content(s).ok
        assert lesson_id(s.db_path,OLD)==lid and state(s,lid)==before
        with db_session(s.db_path) as db:
            assert not db.execute("SELECT 1 FROM app_settings WHERE key=?",(f'content.id-retired.{OLD}',)).fetchone()
        assert sync_content(s).ok and lesson_id(s.db_path,NEW)==lid

def test_retired_id_cannot_be_reused(setup):
    root,s=setup
    with _authed_client(create_app()):
        lid=lesson_id(s.db_path,OLD)
        rename(root);mapping(root);assert sync_content(s).ok
        (root/'id-migrations.json').unlink()
        f=lesson_file(root)
        old=f.with_name('old-reused.md');old.write_text(f.read_text(encoding='utf-8').replace(NEW,OLD),encoding='utf-8')
        assert not sync_content(s).ok
        assert lesson_id(s.db_path,NEW)==lid

def test_file_move_with_same_id_preserves_progress(setup):
    root,s=setup
    with _authed_client(create_app()) as c:
        lid=lesson_id(s.db_path,OLD);study(c,lid);before=state(s,lid)
        f=lesson_file(root);f.rename(f.with_name('new-filename.md'))
        assert sync_content(s).ok and lesson_id(s.db_path,OLD)==lid
        assert state(s,lid)==before
