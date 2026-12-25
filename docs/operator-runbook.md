# Operator runbook (short)

## Purpose
Safe local startup/checks for NonZeroPath (Windows, local-first). No cloud, no destructive actions on working storage.

## Normal startup (working storage)
1. Confirm .env exists and contains NZP_DATA_DIR=${USERPROFILE}/NonZeroPath-Data (or an intentionally selected local data dir).
2. Confirm no other NonZeroPath/Uvicorn process is using the same data dir/port.
3. Start:
   `powershell
   cd "$HOME\NonZeroPath"
   .\scripts\run_local.ps1
   `
4. Open http://127.0.0.1:8000/.
5. Quick checks: /health, /profile, /academy, /lab, /journal, /achievements, /artifacts, /search, /system/transfer, /system/integrity.

## Before risky operations
- Create a verified backup before restore/import experiments.
- Do not run destructive tests against working NZP_DATA_DIR.
- Do not manually edit DB/files inside data dir while app is running.

## Backup / verify / restore (CLI)
From project root (venv active):
`powershell
.\.venv\Scripts\python.exe scripts\backup_restore.py backup
.\.venv\Scripts\python.exe scripts\backup_restore.py verify C:\path\to\backup
`
Restore only with explicit confirmation and a separate pre-restore safety dir (see docs/backup-restore-4a3.md). Do not restore into the active working dir while app is running.

## Isolated smoke/startup (mandatory rule after 2026-12-18 incident)
Run in a **separate process** and set NZP_DATA_DIR explicitly to an isolated copy. Before create_app()/startup, print and confirm effective data dir/DB path; if mismatch, stop immediately. Do not rely on in-process monkeypatching of imported config symbols.

## If something looks wrong
- Stop app.
- Do not overwrite data.
- Check /system/integrity (after safe restart) and latest logs.
- Preserve backup/restore evidence.
- If recovery is blocked, follow recovery/backup docs; do not force-delete markers blindly.

## Server deployment (NGINX + HTTPS + GitHub Actions → SSH `lab`)
See `docs/server-deploy.md` and templates in `deploy/`. Auto-deploy runs on push to
`main` only after green CI, publishes `git archive` of the tested SHA to
`/srv/nzp/releases/<sha>`, switches `/srv/nzp/current`, and rolls back on failed health
check. `NZP_DATA_DIR`, `/etc/nzp/nzp.env` and `app_settings` are never touched.
Public multi-user mode stays blocked (`multiuser_data_isolation_ready=0`, owner
registration toggle off) until the full two-user isolation proof and server hardening
checks are accepted.
