# Architecture (actual, pre-operational)

## Runtime
- Windows, local-first.
- Python + FastAPI + Uvicorn.
- Binds to 127.0.0.1/localhost only (config guard; run script also refuses non-local host).

## Boundaries
- pp/ — code (domain, services, storage, web routes/templates).
- content/ — neutral learning content (Markdown + assets), no personal data.
- ixtures/ — anonymized test/dev fixtures.
- 	ests/ — automated pytest coverage.
- scripts/ — local run/test and backup/transfer helpers.
- docs/ — architecture, safety, reports, acceptance/security register.
- NZP_DATA_DIR (default ${USERPROFILE}/NonZeroPath-Data, outside repo) — personal data only.

## Main components
- pp/main.py — app creation/startup order: restore-state finalization check, instance lock, storage lock, recovery, migrations (with pre-migration backup), content sync; static/templates mounting; CSRF/security middleware.
- pp/config.py — env settings, local-only host validation, data paths.
- pp/storage/ — DB session/pragmas, schema migrations, filesystem safety/atomic writes, backup/verify/restore/finalize, locks, recovery markers, integrity checks.
- pp/services/ — notes/journal/projects/achievements/content sync/search/links/artifacts/transfer/safe markdown services.
- pp/web/ — routes, templates, CSRF/origin/host security helpers.
- content/ — synced course content (IDs treated as stable; progress-safe sync rules).

## Storage model
- SQLite DB (db/app.db) — structured entities, metadata, links/tags/progress/settings/sync/import state.
- Markdown files — note/journal bodies (human-readable).
- Artifacts/files — stored under data dir; DB stores metadata/links.
- Backups/exports — under data dir or operator-selected safe location (exports must not be treated as backups).

## Safety/consistency mechanisms
- Atomic Markdown writes (temp + fsync + replace; unique temp names).
- DB transactions for metadata writes; revision checks for note/journal edit conflicts.
- Cross-process storage lock for mutating operations; app-instance lock to prevent concurrent instances on same data dir.
- Recovery markers for note/journal create/update; startup recovery/fail-closed on ambiguity.
- Backup/restore: consistent SQLite backup API, manifest+checksums/SHA-256, verify, staged restore, pre-restore backup, restore-state/finalize logic.
- Integrity check: DB/file/path consistency and orphan detection.
- Security: CSRF token + Origin/Host checks for mutating POST routes, safe Markdown sanitization, safe local SVG/content serving, path/base validation.

## Current limits (important)
- Local-first only; no sync/cloud/multi-device merge.
- Backup/restore protects local data but is not a substitute for independent copies.
- Residual risks remain (see docs/security-and-reliability-register.md); no claim of perfect safety.
- Historical docs/stage*-report.md files describe intermediate stages and are not the full current spec.
