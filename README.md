# NonZeroPath (Ненулевой путь) — локальное приложение (local-first)

Local-first personal learning/development system for Windows. Рабочее функциональное ядро реализовано (4A/4B): профиль/академия/лаборатория/журнал/достижения/артефакты/поиск/связи/перенос данных, с локальными механизмами безопасности и сохранности.

## Что реализовано (фактически)
- Local-only FastAPI + Uvicorn (127.0.0.1 по умолчанию), без телеметрии/облака/платных/нейросервисов.
- SQLite + Markdown/файлы в NZP_DATA_DIR вне репозитория (по умолчанию ${USERPROFILE}/NonZeroPath-Data).
- Миграции схемы БД (текущая кодовая версия: v6) + pre-migration backup.
- Атомарные записи Markdown + транзакции SQLite для пользовательских заметок/журнала.
- Recovery/journal для create/update заметок и журнала; блокировка при неоднозначном состоянии.
- Backup/verify/restore со staging/manifest/checksum/SHA-256 и безопасной процедурой восстановления (без удаления live-данных до подтверждённой замены).
- Проверки целостности (/system/integrity).
- Безопасность: локальный Host/Origin/CSRF-контур для mutating POST, safe Markdown/HTML sanitization, безопасная отдача локальных SVG/content assets, защита от небезопасных путей.
- Поиск/теги/связи, артефакты/вложения, экспорт/импорт/portable transfer/импорт Markdown-заметок.
- Автотесты pytest; доказательства приёмки/прогонов см. docs/security-and-reliability-register.md и logs/.

## Безопасность данных
- Персональные данные хранятся вне репозитория (NZP_DATA_DIR). Репозиторий не содержит личных данных.
- Сервер должен слушать только 127.0.0.1/localhost/::1.
- Не использовать внешние сервисы персональных данных и не публиковать данные.

## Быстрый штатный запуск (Windows, PowerShell)
`powershell
cd "$HOME\NonZeroPath"
# .venv и зависимости должны быть уже подготовлены локально
Copy-Item .env.example .env  # только если .env отсутствует; проверь NZP_DATA_DIR
.\scripts\run_local.ps1
`
Открыть: http://127.0.0.1:8000/ (health: /health).

Подробно: docs/operator-runbook.md. Практическая приёмка: docs/user-acceptance-checklist.md.

## Тесты (изолированно, без рабочего хранилища)
`powershell
cd "$HOME\NonZeroPath"
.\.venv\Scripts\Activate.ps1
python -m pytest -q
`
Для smoke/startup проверок использовать отдельный процесс с явно заданным NZP_DATA_DIR на изолированную копию и проверкой фактического пути до create_app().

## Конфигурация
См. .env.example:
- NZP_DATA_DIR — каталог данных (по умолчанию вне репо)
- NZP_HOST — должен оставаться 127.0.0.1
- NZP_PORT — локальный порт
- NZP_LOG_LEVEL — уровень логов

## Ограничения
- Проект local-first; не расширять в облако/публикацию без отдельного решения.
- Автотесты не равны отсутствию дефектов; остаточные риски см. в docs/security-and-reliability-register.md.
- Исторические stage-отчёты в docs/stage*-report.md оставлены как история и могут описывать промежуточные этапы.
