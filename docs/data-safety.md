# Data Safety & Privacy (operational)

## Core rules
- Personal data lives outside the code repository (NZP_DATA_DIR, default ${USERPROFILE}/NonZeroPath-Data).
- No telemetry, no external API calls, no cloud sync, no paid/neural services.
- Server binds to 127.0.0.1/localhost only.
- Logs must not contain note/journal bodies or personal payloads.

## Git / repository hygiene
.gitignore excludes local data/env/log/backup/export/venv/cache artifacts. Before any future commit (only if explicitly requested), verify no personal data is tracked.

## Runtime safety mechanisms (implemented)
- **Atomic file writes** for Markdown notes/journal bodies.
- **SQLite transactions + WAL/FULL sync settings** as implemented in storage layer.
- **Optimistic concurrency** (
evision) for note/journal edits; stale edits return conflict (no silent overwrite).
- **Recovery journal** for note/journal create/update; ambiguous states fail closed and require manual review.
- **Storage lock + app-instance lock** to reduce concurrent-write/multi-instance corruption risk.
- **Backup/verify/restore** with manifest + SHA-256 checksums, staging, and pre-restore safety backup.
- **Integrity check** (/system/integrity) for DB↔file/path issues and orphan detection.
- **Safe content handling**: sanitized Markdown/HTML, safe local SVG/content rules, CSRF+Host/Origin checks for mutating POST routes.

## Backup / restore (operator guidance)
- Use project backup mechanism (scripts/backup_restore.py or UI backup action) for real backups.
- Verify backups (erify) before trusting restore.
- Restore is a sensitive operation: stop app, keep pre-restore safety backup, restore to/from verified backup, do not delete live data before verified replacement.
- Keep at least one known-good backup outside the active working data dir (separate path/disk).
- Backups/exports can contain personal data; store them as carefully as the data dir.

## Development/test data policy
- Use temp dirs / ixtures/ for tests.
- No real personal notes, diary entries, photos, IDs, or secrets in tests/docs/logs.
- Do not run destructive tests against ${USERPROFILE}/NonZeroPath-Data.

## Evidence and logs
- Test/run evidence is stored under logs/ when generated in-repo (technical only).
- External installer/test logs may exist outside logs/; absence inside logs/ is not itself a defect.
- See docs/security-and-reliability-register.md for risk/evidence status.
