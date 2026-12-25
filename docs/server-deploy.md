# Серверное развёртывание (NGINX + HTTPS + CI/CD)

Статус: **подготовка к заезду на сервер**. Публичный многопользовательский запуск
**заблокирован** до полной проверки изоляции и включения gating-флагов (см. §1).

Приложение остаётся приватным сервером владельца, а не публичным SaaS.
Horizon II в этот трек не входит.

## 1. Ворота перед публичным запуском (НЕ включать раньше времени)

| Проверка | Текущее состояние | Комментарий |
| --- | --- | --- |
| `multiuser_data_isolation_ready` в `app_settings` | `0` | Регистрация через веб заблокирована даже при включённом owner-toggle |
| owner-toggle регистрации в `/admin` | `off` | Включается только владельцем после приёмки изоляции |
| `NZP_REQUIRE_AUTH=1` | готово к включению на сервере | Без него доступен локальный анонимный режим |
| `NZP_COOKIE_SECURE=1` + `NZP_PUBLIC_SCHEME=https` | готово к включению на сервере | Только при работающем HTTPS |
| NGINX + HTTPS | шаблон в `deploy/` | Прямой публичный порт uvicorn запрещён |
| Полная изоляция личных данных | proofs: `tests/test_stage5d_two_user_isolation.py` | См. §7 |

Ни в коем случае не включать `multiuser_data_isolation_ready=1` «на всякий случай»:
это проходит только после ревью изоляции на сервере и приёмки всех сценариев из §7.
CI/CD **никогда** не меняет эти флаги и не трогает БД-настройки.

## 2. Архитектура сервера

```
GitHub Actions (CI зелёный) --SSH(lab)--> /srv/nzp/releases/<sha>  (код релиза)
                                              |
                                              +--> /srv/nzp/current -> симлинк на активный релиз
                                              +--> /srv/nzp/venv    (общий venv, вне релизов)

Интернет --(443/TLS)--> NGINX --(127.0.0.1:8000, plain HTTP)--> uvicorn (1 worker)
                                                                  |
                                                                  +--> /var/lib/nzp/data (SQLite + файлы)
                                                                  +--> /etc/nzp/nzp.env (флаги, не в git)
```

- SSH-доступ: пользователь `lab`, ключ ED25519, `StrictHostKeyChecking=yes`
  с заранее занесённым `NZP_SSH_KNOWN_HOSTS`. `lab` имеет право через `sudo -n`
  только на `systemctl start/restart/status/is-active nzp` и `journalctl -u nzp`
  (см. sudoers drop-in в `deploy/setup-server.sh`).
- Uvicorn слушает **только `127.0.0.1`** и запускается с `--no-proxy-headers`.
  Приложение **не доверяет** `X-Forwarded-Proto/For/Host` и не вычисляет схему из
  заголовков прокси: публичная схема задаётся явно через `NZP_PUBLIC_SCHEME=https`.
  Это закрывает подмену Origin/CSRF даже если прокси передаёт клиентские заголовки.
- `NZP_TRUSTED_HOSTS` — точный список hostname[:port], с которых разрешены запросы
  (включая `Origin`/`Referer`). Укажите реальный домен; wildcard не поддерживается.
- Один процесс (`--workers 1`): в приложении есть instance lock на `NZP_DATA_DIR`
  и in-process защита от подбора пароля. Несколько воркеров/инстансов на один
  `NZP_DATA_DIR` не поддерживаются.
- `NZP_DATA_DIR=/var/lib/nzp/data` (БД, заметки, дневник, вложения, бэкапы) хранится
  **вне каталога релизов и репозитория**, не отдаётся NGINX и не попадает в git.
  CI/CD его не читает, не копирует и не удаляет.

## 3. Одноразовая подготовка сервера

Выполнить на сервере под `lab` (код репозитория уже доступен локально для запуска
скрипта, либо скопировать `deploy/` на сервер):

```bash
bash deploy/setup-server.sh
```

Скрипт идемпотентен и:
- создаёт `/srv/nzp/releases`, `/srv/nzp/venv`, `/var/lib/nzp/data` (0700), `/etc/nzp`;
- создаёт `/etc/nzp/nzp.env` из `deploy/nzp.env.example` **только если файла нет**;
- ставит common venv в `/srv/nzp/venv`;
- устанавливает `/etc/systemd/system/nzp.service` (из `deploy/nzp.service.example`)
  с `WorkingDirectory=/srv/nzp/current`;
- ставит минимальный sudoers drop-in `/etc/sudoers.d/nzp-deploy`.

Затем вручную:
1. Отредактировать `/etc/nzp/nzp.env`: заменить `nzp.example.com` на реальный домен
   в `NZP_TRUSTED_HOSTS`, убедиться, что `NZP_REQUIRE_AUTH=1`,
   `NZP_COOKIE_SECURE=1`, `NZP_PUBLIC_SCHEME=https`. Файл: `chmod 0600`, `root:flawden`.
   **Пароли и секреты в этот файл не писать.**
2. Скопировать `deploy/nginx-nzp.conf.example` в `/etc/nginx/sites-available/nzp`,
   заменить домен и пути сертификатов, включить сайт, получить сертификат
   (Let's Encrypt / certbot), `nginx -t && systemctl reload nginx`.
   **Не открывать 80/443 наружу до работающего HTTPS.**
3. Настроить GitHub Secrets/Variables (§5) и сделать push в `main` — первый релиз
   развернётся автоматически.

## 4. Bootstrap владельца (только CLI, вручную)

Веб-регистрация первого пользователя намеренно запрещена. **После первого успешного
деплоя** выполнить на сервере от имени пользователя деплоя (`flawden`, SSH-алиас `lab`).

**Важно:** CLI не читает `EnvironmentFile` systemd. Перед любой командой
`app.manage` нужно загрузить `/etc/nzp/nzp.env`, иначе `NZP_DATA_DIR` примет
значение по умолчанию (`~/NonZeroPath-Data`) и команда затронет не ту БД:

```bash
set -a; . /etc/nzp/nzp.env; set +a
cd /srv/nzp/current
/srv/nzp/venv/bin/python -m app.manage bootstrap-owner --email owner@example.com
```

Проверить, что SQLite открывается по рабочему пути:
`echo "$NZP_DATA_DIR"` должно вывести `/var/lib/nzp/data`.

Пароль запрашивается дважды через `getpass` (не попадает в историю команд/логи).
Альтернатива для автоматизации: `--password-env NZP_BOOTSTRAP_PASSWORD` с
одноразовой переменной окружения (не хранить её в `.env`/systemd unit/секретах CI).

`bootstrap_owner`:
- создаёт пользователя с `role='owner'`;
- привязывает все существующие legacy-строки с `user_id IS NULL` к owner
  (включая ключи `content.review.*`);
- не создаёт сессию — после bootstrap нужно один раз войти через `/auth/login`.

Другие операторские команды (без ручного SQL, тоже с загруженным env):
```bash
set -a; . /etc/nzp/nzp.env; set +a
cd /srv/nzp/current
/srv/nzp/venv/bin/python -m app.manage reset-password --email user@example.com  # отзывает ВСЕ сессии
/srv/nzp/venv/bin/python -m app.manage revoke-sessions --email user@example.com
```

## 5. GitHub Actions → сервер (CI/CD)

Workflow: `.github/workflows/deploy.yml`.

**Триггер:** `workflow_run` по успешному `ci` для `push` в `main` (авто-деплой),
плюс `workflow_dispatch` с вводом `DEPLOY` для ручного повторного деплоя `main`
(ручной запуск тоже проверяет, что для этого SHA есть зелёный `ci`).
`concurrency` запрещает параллельные деплои.

**Безопасность деплоя:**
- публикуется только `git archive` точного протестированного SHA — в архив
  физически не могут попасть `.env`, `NZP_DATA_DIR`, бэкапы, логи или неотслеженные файлы;
- дополнительная проверка tracked-дерева на запрещённые пути перед архивацией;
- SSH с `StrictHostKeyChecking=yes` и `known_hosts` из секрета;
- серверный скрипт `deploy/deploy_server.sh` распаковывает релиз в
  `/srv/nzp/releases/<sha>`, атомарно переключает симлинк `/srv/nzp/current`,
  при изменении `requirements.txt` обновляет venv, перезапускает `nzp`,
  проверяет `/health` (`db_ok: true`, `schema_version >= 11`);
- при сбое health-check **автоматически откатывает** симлинк на предыдущий релиз
  и перезапускает сервис; хранятся последние 5 релизов;
- данные (`/var/lib/nzp/data`), `/etc/nzp/nzp.env`, NGINX/TLS и `app_settings` не трогаются.

### Настройка GitHub Repository Settings

Secrets (`Settings → Secrets and variables → Actions → Secrets`):

| Имя | Что положить |
| --- | --- |
| `NZP_SSH_KEY` | Приватный ключ ED25519 `lab` (без пароля, `-----BEGIN OPENSSH PRIVATE KEY-----`) |
| `NZP_SSH_KNOWN_HOSTS` | Вывод `ssh-keyscan -t ed25519 <host>` (одна строка с отпечатком хоста) |

Variables (`Variables`):

| Имя | Значение | По умолчанию |
| --- | --- | --- |
| `NZP_SSH_HOST` | Хост/IP сервера | обязательно |
| `NZP_SSH_USER` | `lab` | `lab` |
| `NZP_SSH_PORT` | `22` | `22` |
| `NZP_DEPLOY_ROOT` | `/srv/nzp` | `/srv/nzp` |
| `NZP_SERVICE_NAME` | `nzp` | `nzp` |
| `NZP_HEALTH_URL` | `http://127.0.0.1:8000/health` | `http://127.0.0.1:8000/health` |
| `NZP_PUBLIC_URL` | `https://<ваш-домен>` (необязательно) | пусто |

Рекомендуется создать GitHub Environment `server` с обязательным ревью/ограничением
веток перед включением авто-деплоя, если доступ к `main` имеют несколько человек.

**Генерация ключа (на машине оператора):**
```bash
ssh-keygen -t ed25519 -C "nzp-github-actions" -f ~/.ssh/nzp_deploy
ssh-copy-id -i ~/.ssh/nzp_deploy.pub lab@<host>
ssh-keyscan -t ed25519 <host>   # -> NZP_SSH_KNOWN_HOSTS
# приватный ~/.ssh/nzp_deploy   -> NZP_SSH_KEY
```

## 6. Резервное копирование и восстановление

Бэкапы лежат внутри `NZP_DATA_DIR/backups` и **не должны** публиковаться или
копироваться в репозиторий. Для сервера желательна дополнительная копия вне
`NZP_DATA_DIR` (отдельный каталог/хранилище с доступом только у оператора).

```bash
cd /srv/nzp/current
# приложение можно оставить запущенным для backup:
/srv/nzp/venv/bin/python scripts/backup_restore.py backup --label daily
/srv/nzp/venv/bin/python scripts/backup_restore.py verify <путь-к-бэкапу>

# восстановление — ТОЛЬКО при остановленном приложении и с явным подтверждением:
sudo systemctl stop nzp
/srv/nzp/venv/bin/python scripts/backup_restore.py restore <путь-к-бэкапу> --yes --confirm RESTORE
sudo systemctl start nzp
```

Перед восстановлением делается safety-копия в родительском каталоге `NZP_DATA_DIR`.
При неоднозначном прерванном восстановлении приложение отказывается стартовать
и требует ручного разбора — **не удалять маркеры вслепую**. Подробнее:
`docs/backup-restore-4a3.md`, `docs/data-safety.md`.

**Миграция существующего однопользовательского хранилища:** перед первым запуском
новой версии на сервере сделайте полную проверенную копию `NZP_DATA_DIR`, затем
запустите `python -m app.manage bootstrap-owner` с загруженным `/etc/nzp/nzp.env`
(см. §4; он же выполнит миграции).

## 7. Проверка изоляции перед открытием регистрации

Все проверки выполнять на **изолированном temp `NZP_DATA_DIR`**, никогда не на
рабочих данных:

```bash
pytest -q
```

Обязательные сценарии (покрыты `tests/test_stage5d_two_user_isolation.py`):
- Два пользователя: A и B; все личные таблицы имеют `user_id` владельца.
- A не видит данные B на `/`, `/profile`, `/lab`, `/journal`, `/achievements`,
  `/artifacts`, `/academy`, `/academy/lessons/{id}`, `/search`, `/search/item/*`.
- Прямые чужие ID в edit/save/archive/resolve/download/detach/remove/status/tag
  не читают и не изменяют данные B (404/303/403/409 без утечки).
- Теги, связи, поиск и `content.review.*` — per-user.
- `/system/*` и `/admin` — только owner; перенос (`/system/transfer`) заблокирован
  для многопользовательской БД (`allow_multiuser=False`), чтобы не допустить
  утечки чужих данных при экспорте/импорте.
- Анонимный доступ при `NZP_REQUIRE_AUTH=1` → редирект на `/auth/login`.

Только после зелёного прогона, ревью diff и проверки на тестовом домене владелец
решает, следует ли включать `multiuser_data_isolation_ready=1` и toggle регистрации
в `/admin`. **В текущей поставке оба флага остаются выключенными.**

## 8. Эксплуатация и откат вручную

- Логи: только технические (`NZP_LOG_LEVEL=WARNING`), без паролей, токенов и
  персонального содержимого. `sudo journalctl -u nzp -n 100 --no-pager`.
- История деплоев: `/srv/nzp/deploy.log` (SHA, время, предыдущий релиз).
- Откат на конкретный релиз (без перезаписи истории git):
  ```bash
  cd /srv/nzp
  ln -s /srv/nzp/releases/<previous-sha> /srv/nzp/.current.new
  mv -Tf /srv/nzp/.current.new /srv/nzp/current
  sudo systemctl restart nzp
  curl -fsS http://127.0.0.1:8000/health
  ```
- Сессии: долгие (30 дней), в БД хранятся только SHA-256 хеши токенов;
  cookie `HttpOnly`, `SameSite=Lax` (`CSRF cookie`: `Strict`), `Secure=1`.
  Выход и сброс пароля отзывают сессии в БД.
- Пароли: PBKDF2-HMAC-SHA256 с уникальной солью (см. `app/services/auth_service.py`).
- Обновление кода: только через CI/CD (push в `main`); для срочного отката —
  переключение симлинка, затем повторный деплой исправленного SHA.
- HTTPS обязателен: при включённом `NZP_COOKIE_SECURE=1` вход по http не работает.
