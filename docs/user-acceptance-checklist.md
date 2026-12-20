# User acceptance checklist (practical)

Use on local machine only. Do not publish data. Stop if you see data-safety/recovery warnings.

## A. Before launch
- [ ] Confirm .env points to intended NZP_DATA_DIR (default ${USERPROFILE}/NonZeroPath-Data).
- [ ] Confirm a fresh verified backup exists (outside working data dir).
- [ ] Confirm no other NonZeroPath instance is using the same data dir.

## B. Launch
- [ ] Start with .\scripts\run_local.ps1.
- [ ] Open http://127.0.0.1:8000/.
- [ ] /health returns OK.

## C. Main pages (smoke)
- [ ] Home / opens.
- [ ] Profile /profile opens and shows data.
- [ ] Academy /academy opens; lesson/content pages open.
- [ ] Lab /lab opens.
- [ ] Journal /journal opens.
- [ ] Achievements /achievements opens.
- [ ] Artifacts /artifacts opens.
- [ ] Search /search opens.
- [ ] Transfer /system/transfer opens.
- [ ] Integrity /system/integrity opens without errors.

## D. Minimal user scenarios (safe)
- [ ] Create a test note; reload; note persists.
- [ ] Edit the test note; reload; change persists.
- [ ] Create a test journal entry; reload; entry persists.
- [ ] Attach/upload a small test artifact (if used); open/download it.
- [ ] Run search for the test note; result appears.
- [ ] Create/export a small backup/portable export to a safe location; verify it.

## E. Safety checks
- [ ] No external services/personal-data sharing used.
- [ ] App remains local (127.0.0.1).
- [ ] No unexpected errors in UI/logs.
- [ ] If conflict/recovery warning appears: stop, do not force actions, preserve evidence.

## F. Acceptance record
- Date/time:
- Build/commit or patch set:
- Data dir used:
- Backup path (verified):
- Result: pass / pass with notes / fail
- Notes/defects (facts only):
