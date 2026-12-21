from __future__ import annotations
from pathlib import Path
from fastapi.testclient import TestClient


def make_client(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("NZP_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NZP_HOST", "127.0.0.1")
    monkeypatch.setenv("NZP_PORT", "8000")
    monkeypatch.setenv("NZP_LOG_LEVEL", "WARNING")
    from app.config import get_settings
    get_settings.cache_clear()
    from app.main import create_app
    app = create_app()
    return app, get_settings


def test_ui_pages_render_and_crud_flow(tmp_path: Path, monkeypatch):
    app, get_settings = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        c.get('/')
        token = c.cookies.get('nzp_csrf', '')
        c.headers.update({'Origin': 'http://testserver', 'X-NZP-CSRF': token})
        # home
        r = c.get('/'); assert r.status_code == 200; assert 'Ненулевой путь' in r.text
        # profile save
        r = c.post('/profile/save', data={'display_name':'Тест','goals':'Цель','interests':'электроника','constraints_text':'мало времени','preferred_rhythm':'15 минут'}, follow_redirects=False)
        assert r.status_code == 303
        r = c.get('/profile'); assert 'Тест' in r.text
        # add skill
        r = c.post('/profile/skills/add', data={'name':'Пайка','description':'базовая','level':'2'}, follow_redirects=False); assert r.status_code == 303
        r = c.get('/profile'); assert 'Пайка' in r.text

        # academy: direction/program/module/lesson. Resolve manual IDs instead
        # of accidentally editing the first Markdown-managed curriculum row.
        from app.storage.db import db_session
        def manual_id(table, title):
            with db_session(get_settings().db_path) as db:
                row = db.execute(f"SELECT id FROM {table} WHERE title=? AND source='manual'", (title,)).fetchone()
                assert row is not None
                return str(row[0])
        r = c.post('/academy/directions/save', data={'title':'Домашняя лаборатория','description':'Практика','status':'active'}, follow_redirects=False); assert r.status_code==303
        r = c.post('/academy/programs/save', data={'direction_id':manual_id('directions','Домашняя лаборатория'),'title':'Температурный стенд','goal':'Собрать безопасно','level':'L0','status':'planned'}, follow_redirects=False); assert r.status_code==303
        r = c.post('/academy/modules/save', data={'program_id':manual_id('programs','Температурный стенд'),'title':'Основы безопасности','position':'1','status':'planned'}, follow_redirects=False); assert r.status_code==303
        r = c.post('/academy/lessons/save', data={'module_id':manual_id('modules','Основы безопасности'),'title':'Проверка питания','lesson_type':'practice','status':'planned','position':'1','content_path':''}, follow_redirects=False); assert r.status_code==303
        r = c.get('/academy'); assert 'Температурный стенд' in r.text; assert 'Проверка питания' in r.text

        # lab project
        r = c.post('/lab/projects/save', data={'title':'Стенд v0','goal':'Собрать макет','hypothesis':'Получится безопасно','status':'active'}, follow_redirects=False); assert r.status_code==303
        r = c.get('/lab'); assert 'Стенд v0' in r.text
        r = c.post('/lab/projects/1/note', data={'title':'Наблюдение','body_markdown':'Проверил разъёмы.'}, follow_redirects=False); assert r.status_code==303
        r = c.get('/lab/projects/1/edit'); assert 'Наблюдение' in r.text

        # journal
        r = c.post('/journal/save', data={'entry_date':'2026-12-15','title':'Первый шаг','body_markdown':'Сделал маленький шаг.','mood':'спокойно','energy':'средне','project_id':'1'}, follow_redirects=False); assert r.status_code==303
        r = c.get('/journal'); assert 'Первый шаг' in r.text
        r = c.get('/journal/1/edit'); assert 'маленький шаг' in r.text

        # achievement
        r = c.post('/achievements/save', data={'title':'Собрал макет','fact':'Собрал макет стенда и проверил питание','status':'confirmed','achieved_at':'2026-12-15','project_id':'1','lesson_id':manual_id('lessons','Проверка питания')}, follow_redirects=False); assert r.status_code==303
        r = c.get('/achievements'); assert 'Собрал макет' in r.text

        # archive
        lid = manual_id('lessons','Проверка питания')
        r = c.post(f'/academy/lessons/{lid}/archive', follow_redirects=False); assert r.status_code==303
        with db_session(get_settings().db_path) as db:
            assert db.execute('SELECT status FROM lessons WHERE id=?',(lid,)).fetchone()[0]=='archived'
        r = c.get('/academy'); assert 'archived' in r.text.lower() or 'архив' in r.text.lower()

        # integrity page
        r = c.get('/system/integrity'); assert r.status_code == 200; assert 'Проверка целостности' in r.text

    get_settings.cache_clear()

def test_academy_program_filters_markup(tmp_path: Path, monkeypatch):
    app, get_settings = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        c.get('/')
        token = c.cookies.get('nzp_csrf', '')
        c.headers.update({'Origin': 'http://testserver', 'X-NZP-CSRF': token})
        r = c.get('/academy?direction=1')
        assert r.status_code == 200
        assert 'id="programFilters"' in r.text
        assert 'data-program-filter="status"' in r.text
        assert 'data-program-filter="steps"' in r.text
        assert 'name="steps_mode"' in r.text
        assert 'value="all" checked' in r.text
        assert 'value="has"' in r.text
        assert 'value="none"' in r.text
        assert 'data-direction-id="1"' in r.text
        assert 'data-direction-title=' in r.text
        assert '/academy/directions/' in r.text
        assert 'Показать в общем каталоге' in r.text
        assert 'data-steps="' in r.text
        assert 'data-status="' in r.text
        assert 'Сбросить фильтры' in r.text
        assert 'Запланировано' in r.text
        assert 'Активно' in r.text
        assert 'Пауза' in r.text
        assert 'Завершено' in r.text
        assert 'В архиве' in r.text
        # internal identifiers remain machine values
        assert 'value="planned"' in r.text
        assert 'value="active"' in r.text
        assert 'value="paused"' in r.text
        assert 'value="done"' in r.text
        assert 'value="archived"' in r.text
        # empty-state text exists in markup (shown by JS when needed)
        assert 'Под выбранные фильтры программ нет.' in r.text
        # unknown direction should not break page rendering
        r2 = c.get('/academy?direction=999999')
        assert r2.status_code == 200
        assert 'id="programFilters"' in r2.text
    get_settings.cache_clear()


def test_academy_direction_page_and_404(tmp_path: Path, monkeypatch):
    app, get_settings = make_client(tmp_path, monkeypatch)
    with TestClient(app) as c:
        c.get('/')
        token = c.cookies.get('nzp_csrf', '')
        c.headers.update({'Origin': 'http://testserver', 'X-NZP-CSRF': token})

        r = c.get('/academy')
        assert r.status_code == 200
        assert '/academy/directions/direction-engineer-inventor' in r.text

        r = c.get('/academy/directions/direction-engineer-inventor')
        assert r.status_code == 200
        assert 'Инженер-изобретатель' in r.text
        assert 'id="programFilters"' in r.text
        assert 'data-program-filter="steps"' in r.text
        assert '← К направлениям' in r.text
        assert 'Открыть в общем каталоге' in r.text
        # only programs from this direction
        assert 'data-direction-id="1"' in r.text
        assert 'data-direction-id="2"' not in r.text

        r = c.get('/academy/directions/1')
        assert r.status_code == 200
        assert 'Инженер-изобретатель' in r.text
        assert 'data-direction-id="2"' not in r.text

        r = c.get('/academy/directions/no-such-direction')
        assert r.status_code == 404
        assert 'Направление не найдено' in r.text
        assert '← В академию' in r.text

        r = c.get('/academy/directions/999999')
        assert r.status_code == 404
        assert 'Направление не найдено' in r.text
    get_settings.cache_clear()
