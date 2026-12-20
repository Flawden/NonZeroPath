"""Independent 4A.3 safety checks; every operation uses tmp_path."""
from pathlib import Path
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import uuid
import pytest
from app.storage import files as f
from app.storage.db import SCHEMA_VERSION
from app.storage.migrations import migrate_db
from app.storage.locks import acquire_instance_lock, StorageLockedError


def make(root, text):
    db = root / 'db/app.db'
    migrate_db(db, data_dir=root, backups_dir=root.parent / 'backups')
    (root/'notes').mkdir(exist_ok=True)
    (root/'notes/n.md').write_text(text, encoding='utf-8')
    (root/'artifacts').mkdir(exist_ok=True)
    (root/'artifacts/a.bin').write_bytes(text.encode())
    with sqlite3.connect(db) as con:
        con.execute("INSERT INTO notes(title,body_markdown,file_path,source,revision) VALUES (?,?,'notes/n.md','test',1)",(text,text))
        con.execute("INSERT INTO artifacts(relative_path,kind,size_bytes,sha256) VALUES ('artifacts/a.bin','file',?,?)",(len(text.encode()),hashlib.sha256(text.encode()).hexdigest()))
    con.close()
    return db


def fixture(tmp_path):
    root = tmp_path/'data'
    make(root,'original')
    backup = f.backup_data_dir(root,tmp_path/'backups')
    (root/'notes/n.md').write_text('current',encoding='utf-8')
    (root/'artifacts/a.bin').write_bytes(b'current')
    with sqlite3.connect(root/'db/app.db') as c:
        c.execute("UPDATE notes SET title='current',body_markdown='current',revision=2")
    c.close()
    return root,backup,tmp_path/'pre'


def child(code, point, root, backup, pre):
    env = os.environ.copy(); env['NZP_RESTORE_CRASH_POINT']=point
    return subprocess.run([sys.executable,'-c','from pathlib import Path\nfrom app.storage.files import *\nimport sys\nr,b,p=map(Path,sys.argv[1:])\n'+code,str(root),str(backup),str(pre)], env=env, timeout=30, capture_output=True,text=True)


@pytest.mark.parametrize('point,expected',[('before_safety_backup','current'),('after_safety_backup','current'),('after_staging_copy','current'),('after_move_data_to_rollback','current'),('after_promote_staging','original'),('after_completed_before_cleanup','original')])
def test_process_crash_restore(tmp_path,point,expected):
    root,backup,pre=fixture(tmp_path)
    proc=child('restore_backup(b,r,p)',point,root,backup,pre)
    assert proc.returncode==97,proc.stderr
    result=f.finalize_interrupted_restore(root,pre)
    assert result['status'] in {'resolved','no_state'},result
    assert (root/'notes/n.md').read_text(encoding='utf-8')==expected
    assert (root/'artifacts/a.bin').read_bytes()==expected.encode()
    con=sqlite3.connect(root/'db/app.db'); assert con.execute('SELECT title FROM notes').fetchone()[0]==expected;con.close()
    assert f.finalize_interrupted_restore(root,pre)['status']=='no_state'
    assert f.verify_backup_dir(backup)==[]


def test_second_crash_during_rollback(tmp_path):
    root,backup,pre=fixture(tmp_path)
    assert child('restore_backup(b,r,p)','after_move_data_to_rollback',root,backup,pre).returncode==97
    assert child('finalize_interrupted_restore(r,p)','during_finalize_after_rollback',root,backup,pre).returncode==97
    assert f.finalize_interrupted_restore(root,pre)['status']=='resolved'
    assert (root/'notes/n.md').read_text()=='current'
    assert f.finalize_interrupted_restore(root,pre)['status']=='no_state'


@pytest.mark.parametrize('point',['backup_after_copy_before_verify','backup_after_verify_before_publish'])
def test_process_crash_backup(tmp_path,point):
    root,backup,pre=fixture(tmp_path)
    before=set(backup.parent.iterdir())
    assert child('backup_data_dir(r,b.parent)',point,root,backup,pre).returncode==97
    extra=set(backup.parent.iterdir())-before
    assert extra and all(p.name.startswith('.tmp-') for p in extra)
    assert f.verify_backup_dir(backup)==[]
    assert (root/'notes/n.md').read_text()=='current'
    assert f.verify_backup_dir(f.backup_data_dir(root,backup.parent))==[]


def test_missing_database_and_artifact(tmp_path):
    root,backup,pre=fixture(tmp_path)
    m=json.loads((backup/f.BACKUP_MANIFEST).read_text())
    (backup/'db/app.db').unlink();m['files']=[x for x in m['files'] if x['path']!='db/app.db'];m['db_file']=None
    (backup/f.BACKUP_MANIFEST).write_text(json.dumps(m))
    assert f.verify_backup_dir(backup,expected_schema_version=SCHEMA_VERSION)
    (root/'artifacts/a.bin').unlink()
    with pytest.raises(RuntimeError,match='missing file'):
        f.backup_data_dir(root,tmp_path/'more')


def test_incomplete_candidate_and_invalid_state_preserved(tmp_path):
    root=tmp_path/'data';stage=tmp_path/f'.restore-staging-data-{uuid.uuid4().hex}';stage.mkdir()
    (stage/'evidence.txt').write_text('keep')
    state=f.restore_state_file_for_data_dir(root)
    for payload in ('[]','{broken',json.dumps({'version':2,'data_dir':str(root),'staging':str(tmp_path/'outside'),'rollback':str(stage)})):
        state.write_text(payload)
        assert f.finalize_interrupted_restore(root)['status']=='blocked'
        assert not root.exists() and (stage/'evidence.txt').read_text()=='keep'
    state.unlink()
    assert f.finalize_interrupted_restore(root)['status']=='blocked'


def test_finalize_requires_instance_lock(tmp_path):
    root=tmp_path/'data';lock=acquire_instance_lock(root)
    try:
        with pytest.raises(StorageLockedError): f.finalize_interrupted_restore(root)
    finally: lock.close()


@pytest.mark.parametrize('fault',['disk','permission','safety','swap_first','swap_second'])
def test_restore_fault_preserves_live(tmp_path,monkeypatch,fault):
    root,backup,pre=fixture(tmp_path)
    def fail(*a,**kw): raise OSError('injected '+fault)
    if fault=='disk': monkeypatch.setattr(f,'_preflight_disk_space',fail)
    elif fault=='permission': monkeypatch.setattr(f,'_copy_tree_verified',fail)
    elif fault=='safety': monkeypatch.setattr(f,'backup_data_dir',fail)
    else:
        replace=f.os.replace
        def swap(a,b):
            if (fault=='swap_first' and Path(a)==root) or (fault=='swap_second' and Path(b)==root and Path(a).name.startswith('.restore-staging-')): fail()
            return replace(a,b)
        monkeypatch.setattr(f.os,'replace',swap)
    with pytest.raises(OSError,match='injected'):
        f.restore_backup(backup,root,pre)
    monkeypatch.undo()
    assert f.finalize_interrupted_restore(root,pre)['status'] in {'resolved','no_state'}
    assert (root/'notes/n.md').read_text()=='current'
    assert f.verify_backup_dir(backup)==[]


def test_startup_does_not_create_directory_before_finalize(tmp_path,monkeypatch):
    from app.config import get_settings
    from app.main import create_app
    root=tmp_path/'data';monkeypatch.setenv('NZP_DATA_DIR',str(root));get_settings.cache_clear()
    stage=tmp_path/'.restore-staging-data-unknown';stage.mkdir()
    try:
        from fastapi.testclient import TestClient
        app=create_app();assert not root.exists()
        with pytest.raises(RuntimeError):
            with TestClient(app): pass
        assert not root.exists()
    finally: get_settings.cache_clear()
