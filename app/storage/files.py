from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat as statmod
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


@dataclass
class IntegrityIssue:
    kind: str
    message: str
    entity: str | None = None
    identifier: str | int | None = None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    path = _checked_root(Path(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("x", encoding=encoding, newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _fsync_directory(path.parent)
    except Exception:
        # Leave temp file for forensic/recovery if replace/fsync failed after write.
        raise


def _is_reparse_point(path: Path) -> bool:
    """Detect Windows reparse points/junctions/symlinks before trusting a path."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    # Windows: FILE_ATTRIBUTE_REPARSE_POINT = 0x400; POSIX: symlink.
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & 0x400) or os.path.islink(path)


def _reject_reparse_points(base: Path, candidate: Path) -> None:
    base_r = base.resolve()
    cand_r = Path(candidate)
    # Walk existing prefix and also the full candidate itself.
    probe = cand_r
    to_check = []
    while True:
        to_check.append(probe)
        if probe == base_r or probe.parent == probe:
            break
        probe = probe.parent
    for p in reversed(to_check):
        try:
            exists = p.exists() or p.is_symlink()
        except OSError:
            exists = False
        if exists and _is_reparse_point(p):
            raise ValueError(f"Refusing reparse point/junction in path: {p}")


def safe_resolve_under(base: Path, candidate: Path, *, allow_base: bool = False) -> Path:
    base_r = _checked_root(Path(base))
    candidate = Path(candidate)
    raw = candidate if candidate.is_absolute() else (base_r / candidate)
    if ".." in raw.parts:
        raise ValueError("Path traversal is forbidden")
    try:
        relative = raw.relative_to(base_r)
    except ValueError:
        raise ValueError("Path escapes allowed base") from None
    if relative.parts and not _is_safe_backup_relpath(relative.as_posix()):
        raise ValueError("Unsafe path component")
    _reject_reparse_points(base_r, raw)
    cand_r = raw.resolve()
    # Re-check resolved path components (covers existing targets).
    _reject_reparse_points(base_r, cand_r)
    if cand_r == base_r:
        if allow_base:
            return cand_r
        raise ValueError(f"Path resolves to base directory: {candidate}")
    if base_r in cand_r.parents:
        return cand_r
    raise ValueError(f"Path escapes allowed base: {candidate}")


def relative_to_base(base: Path, candidate: Path) -> str:
    return safe_resolve_under(base, candidate).relative_to(base.resolve()).as_posix()


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        # Windows does not support opening directories for fsync the same way.
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def check_db_file_links(conn: sqlite3.Connection, data_dir: Path) -> list[IntegrityIssue]:
    issues: list[IntegrityIssue] = []
    data_dir = data_dir.resolve()

    def _check_row(entity: str, row_id: int, raw_path: str | None, base: Path) -> None:
        if not raw_path:
            issues.append(IntegrityIssue("missing_path", f"{entity} has empty file_path", entity, row_id))
            return
        p = Path(raw_path)
        if not p.is_absolute():
            p = (base / p)
        try:
            p = safe_resolve_under(data_dir, p)
        except Exception as e:
            issues.append(IntegrityIssue("unsafe_path", f"{entity} path invalid: {e}", entity, row_id))
            return
        if not p.exists():
            issues.append(IntegrityIssue("missing_file", f"{entity} file missing: {raw_path}", entity, row_id))

    # Notes
    for row in conn.execute("SELECT id, file_path FROM notes").fetchall():
        _check_row("note", int(row["id"]), row["file_path"], data_dir)

    # Journal entries
    for row in conn.execute("SELECT id, file_path FROM journal_entries").fetchall():
        _check_row("journal_entry", int(row["id"]), row["file_path"], data_dir)

    # Orphan scan: files on disk not referenced in DB.
    referenced: set[str] = set()
    for table in ("notes", "journal_entries"):
        for row in conn.execute(f"SELECT file_path FROM {table} WHERE file_path IS NOT NULL AND file_path != ''").fetchall():
            raw = row["file_path"]
            p = Path(raw)
            if not p.is_absolute():
                p = (data_dir / p)
            try:
                p = safe_resolve_under(data_dir, p)
                referenced.add(p.resolve().as_posix().lower())
            except Exception:
                continue

    for sub, entity in (("notes", "note"), ("journal", "journal_entry")):
        root = data_dir / sub
        if not root.exists():
            continue
        for f in root.rglob("*"):
            if not f.is_file():
                continue
            # Skip temp/hidden/system files.
            if f.name.startswith(".") or f.suffix.lower() in {".tmp", ".bak"}:
                continue
            try:
                resolved = safe_resolve_under(data_dir, f).resolve().as_posix().lower()
            except Exception:
                continue
            if resolved not in referenced:
                issues.append(IntegrityIssue("orphan_file", f"Unreferenced {entity} file: {f.relative_to(data_dir).as_posix()}", entity, str(f.relative_to(data_dir).as_posix())))

    return issues


BACKUP_MANIFEST = "backup_manifest.json"
BACKUP_COMPLETE = ".backup_complete"
BACKUP_FORMAT = "nzp-backup-v1"
BACKUP_MANIFEST_VERSION = 1
RESTORE_STATE_FILE = ".nzp-restore-state.json"


def _backup_excluded(rel_posix: str, name: str, *, backups_root: Path, data_dir: Path, src_path: Path) -> bool:
    p = rel_posix.replace("\\", "/")
    base = name
    if base == BACKUP_MANIFEST or base == BACKUP_COMPLETE:
        return True
    if base.endswith(".tmp") or base.startswith(".tmp-") or ".tmp-" in base:
        return True
    if p == "backups" or p.startswith("backups/") or "/backups/" in p:
        return True
    try:
        rp = src_path.resolve()
        backups_resolved = backups_root.resolve()
        if rp == backups_resolved or backups_resolved in rp.parents:
            return True
    except Exception:
        pass
    # Exclude lock/temp metadata files that should not be restored as data.
    if base in {".nzp-storage.lock", ".nzp-instance.lock"}:
        return True
    if p.startswith(".restore-") or "/.restore-" in p:
        return True
    # Internal recovery markers/payloads are runtime consistency artifacts; they must not be restored as user data.
    if p == ".nzp-recovery" or p.startswith(".nzp-recovery/") or "/.nzp-recovery/" in p:
        return True
    # WAL/SHM are runtime files; DB backups use sqlite backup API for consistency.
    if base.endswith(('-wal', '-shm', '-journal')):
        return True
    return False


def backup_sqlite_db(db_path: Path, dest_path: Path) -> None:
    """Create a consistent SQLite snapshot using the online backup API."""
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
    try:
        src.execute("PRAGMA busy_timeout = 5000;")
        dst = sqlite3.connect(str(dest_path))
        try:
            deadline = time.monotonic() + 60
            def check_deadline(status, remaining, total):
                if time.monotonic() > deadline:
                    raise TimeoutError("SQLite backup did not finish in time")
            src.backup(dst, pages=128, progress=check_deadline, sleep=0.05)
            dst.commit()
            dst.execute("PRAGMA journal_mode=DELETE").fetchone()
            if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("SQLite backup integrity check failed")
        finally:
            dst.close()
    finally:
        src.close()


def _sha256_bytes(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_file_atomic(src: Path, dst: Path) -> None:
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with Path(src).open("rb") as rf, tmp.open("wb") as wf:
            for chunk in iter(lambda: rf.read(1024 * 1024), b""):
                wf.write(chunk)
            wf.flush()
            os.fsync(wf.fileno())
        os.replace(tmp, dst)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        raise


def _detect_schema_version_in_db_file(db_file: Path) -> int | None:
    try:
        con = sqlite3.connect(str(db_file))
        try:
            row = con.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            if not row:
                return 0
            v = row[0]
            return int(v or 0)
        finally:
            con.close()
    except Exception:
        return None


def _manifest_schema_version(manifest: dict) -> int | None:
    for key in ("schema_version", "db_schema_version"):
        v = manifest.get(key)
        if isinstance(v, int):
            return v
        if isinstance(v, str) and v.strip().isdigit():
            return int(v.strip())
    return None


def _is_safe_backup_relpath(rel: str) -> bool:
    if not isinstance(rel, str) or not rel or rel.strip() == "":
        return False
    # POSIX-style in manifest; reject obvious traversal/absolute forms.
    if rel.startswith("/") or rel.startswith("\\") or rel.startswith("../") or rel == "..":
        return False
    if re.match(r"^[A-Za-z]:[\\/]", rel):
        return False
    if any(ch in rel for ch in '\\:<>"|?*'):
        return False
    parts = rel.split("/")
    if any(p in {"", ".", ".."} or p.rstrip(" .") != p or re.fullmatch(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", p, re.I) for p in parts):
        return False
    # No control chars
    if any(ord(ch) < 32 for ch in rel):
        return False
    return True


def _write_backup_manifest(staging_dir: Path, *, label: str, data_dir: Path, db_path: Path | None) -> dict:
    files: list[dict] = []
    for root, _, names in os.walk(staging_dir, onerror=_walk_error):
        root_path = Path(root)
        for name in names:
            p = root_path / name
            rel = p.relative_to(staging_dir).as_posix()
            if rel in {BACKUP_MANIFEST, BACKUP_COMPLETE}:
                continue
            files.append({
                "path": rel,
                "size": p.stat().st_size,
                "sha256": _sha256_bytes(p),
            })
    files.sort(key=lambda x: x["path"])
    manifest = {
        "format": BACKUP_FORMAT,
        "manifest_version": BACKUP_MANIFEST_VERSION,
        "label": label,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "source_data_dir": str(data_dir),
        "db_file": None,
        "schema_version": None,
        "files": files,
    }
    if db_path is not None:
        try:
            db_rel = Path(db_path).resolve().relative_to(data_dir.resolve()).as_posix()
            manifest["db_file"] = db_rel
        except Exception:
            manifest["db_file"] = Path(db_path).name
        staged_db = staging_dir / str(manifest["db_file"])
        if staged_db.exists():
            manifest["schema_version"] = _detect_schema_version_in_db_file(staged_db)
    atomic_write_text(staging_dir / BACKUP_MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
    atomic_write_text(staging_dir / BACKUP_COMPLETE, "ok\n")
    return manifest


def _read_manifest(backup_dir: Path) -> dict | None:
    p = Path(backup_dir) / BACKUP_MANIFEST
    if not p.exists():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _verify_tree_copy(src: Path, dst: Path) -> None:
    for root, _, names in os.walk(src):
        rp = Path(root)
        rel = rp.relative_to(src)
        for name in names:
            s = rp / name
            t = dst / rel / name
            if not t.exists():
                raise IOError(f"Missing copied file: {t}")
            if s.stat().st_size != t.stat().st_size:
                raise IOError(f"Size mismatch after copy: {s} -> {t}")


def _is_reparse_point(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except Exception:
        return False
    # symlink
    if statmod.S_ISLNK(st.st_mode):
        return True
    # Windows reparse point/junction detection
    attrs = getattr(st, 'st_file_attributes', 0)
    FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def _walk_error(exc: OSError) -> None:
    raise exc


def _collect_backup_fs_entries(backup_dir: Path) -> tuple[list[str], list[str], list[str]]:
    files: list[str] = []
    dirs: list[str] = []
    unsafe: list[str] = []
    for root, dirnames, filenames in os.walk(backup_dir, followlinks=False, onerror=_walk_error):
        rp = Path(root)
        # inspect dirs (including symlinks/junctions)
        for d in list(dirnames):
            p = rp / d
            rel = p.relative_to(backup_dir).as_posix()
            dirs.append(rel)
            if _is_reparse_point(p) or p.is_symlink():
                unsafe.append(rel)
                # do not descend into reparse points
                dirnames.remove(d)
        for name in filenames:
            p = rp / name
            rel = p.relative_to(backup_dir).as_posix()
            files.append(rel)
            if _is_reparse_point(p) or p.is_symlink() or not statmod.S_ISREG(p.lstat().st_mode):
                unsafe.append(rel)
    files.sort(); dirs.sort(); unsafe.sort()
    return files, dirs, unsafe


def _checked_root(path: Path) -> Path:
    raw = Path(os.path.abspath(path))
    for component in (raw, *raw.parents):
        if _is_reparse_point(component):
            raise ValueError(f"unsafe reparse/symlink root: {component}")
    return raw


def _db_errors(root: Path, expected: int | None, declared: int | None) -> list[str]:
    from app.storage.db import SCHEMA_VERSION
    errors = []
    try:
        db = safe_resolve_under(root, Path("db/app.db"))
        if not db.is_file():
            return ["missing SQLite database"]
        # Closed standalone snapshots: do not create WAL/SHM during verification.
        con = sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            con.row_factory = sqlite3.Row
            if [tuple(r) for r in con.execute("PRAGMA integrity_check")] != [("ok",)]:
                errors.append("sqlite integrity_check failed")
            if con.execute("PRAGMA foreign_key_check").fetchall():
                errors.append("sqlite foreign_key_check failed")
            versions = [r[0] for r in con.execute("SELECT version FROM schema_migrations ORDER BY version")]
            actual = versions[-1] if versions else None
            if type(actual) is not int or not 1 <= actual <= SCHEMA_VERSION or versions != list(range(1, actual + 1)):
                errors.append("unsupported or incomplete SQLite schema version")
            if declared is not None and declared != actual:
                errors.append(f"schema version mismatch: manifest={declared} db={actual}")
            if expected is not None and expected != actual:
                errors.append(f"unsupported schema version: {actual} (expected {expected})")
            # Stable columns are present in v1-v6 (revision only in v6).
            for table, field in (("notes", "file_path"), ("journal_entries", "file_path"), ("artifacts", "relative_path")):
                for row in con.execute(f"SELECT id, {field} FROM {table}"):
                    rel = row[field]
                    if not _is_safe_backup_relpath(rel):
                        errors.append(f"unsafe db-file link: {table} id={row['id']}")
                        continue
                    target = safe_resolve_under(root, Path(rel))
                    if not target.is_file():
                        errors.append(f"missing file for db-file link: {table} id={row['id']}")
            # Managed attachments carry authoritative byte hashes in SQLite.
            # Keep historical v1-v6 legacy artifacts readable by the backup verifier.
            from app.services.artifact_service import MANAGED_KIND, verified_bytes
            for row in con.execute("SELECT * FROM artifacts WHERE kind=?", (MANAGED_KIND,)):
                try:
                    verified_bytes(root, row)
                except (ValueError, OSError) as exc:
                    errors.append(f"managed attachment id={row['id']} integrity failure: {exc}")
        finally:
            con.close()
    except Exception as exc:
        errors.append(f"sqlite verification error: {type(exc).__name__}: {exc}")
    return errors


def _verify_payload(root: Path, manifest: dict, expected: int | None = None) -> list[str]:
    errors = []
    if manifest.get("format") != BACKUP_FORMAT or type(manifest.get("manifest_version", 1)) is not int or manifest.get("manifest_version", 1) != BACKUP_MANIFEST_VERSION:
        return ["unsupported backup manifest format/version"]
    entries = manifest.get("files")
    if not isinstance(entries, list):
        return ["invalid manifest files list"]
    files, dirs, unsafe = _collect_backup_fs_entries(root)
    if unsafe:
        return [f"unsafe reparse/symlink entry: {p}" for p in unsafe]
    seen = set()
    folded = set()
    for entry in entries:
        if not isinstance(entry, dict):
            errors.append("invalid manifest entry"); continue
        rel = entry.get("path")
        if not _is_safe_backup_relpath(rel) or rel in {BACKUP_MANIFEST, BACKUP_COMPLETE}:
            errors.append(f"unsafe path in manifest: {rel!r}"); continue
        if rel.casefold() in folded:
            errors.append(f"duplicate manifest path: {rel}"); continue
        seen.add(rel); folded.add(rel.casefold())
        if rel.endswith(("-wal", "-shm", "-journal")) or rel.split("/")[0] in {".nzp-recovery", "backups"}:
            errors.append(f"runtime file in backup: {rel}"); continue
        target = safe_resolve_under(root, Path(rel))
        if not target.is_file() or not statmod.S_ISREG(target.lstat().st_mode):
            errors.append(f"missing file: {rel}"); continue
        if type(entry.get("size")) is not int or target.stat().st_size != entry["size"]:
            errors.append(f"size mismatch: {rel}")
        if entry.get("sha256") != sha256_file(target):
            errors.append(f"checksum mismatch: {rel}")
    for rel in set(files) - seen - {BACKUP_MANIFEST, BACKUP_COMPLETE}:
        errors.append(f"unexpected file: {rel}")
    for rel in dirs:
        if not _is_safe_backup_relpath(rel) or rel.split("/")[0] in {".nzp-recovery", "backups"}:
            errors.append(f"unsafe directory: {rel}")
    db_name = manifest.get("db_file")
    if not db_name and "manifest_version" not in manifest:
        db_name = "db/app.db"
    if db_name != "db/app.db" or db_name not in seen:
        errors.append("missing or unsupported SQLite database path (db/app.db required)")
        return errors
    declared = manifest.get("schema_version")
    if "manifest_version" in manifest and (type(declared) is not int or declared < 1):
        errors.append("missing or invalid manifest schema version")
    errors.extend(_db_errors(root, expected, declared if type(declared) is int else None))
    return errors


def verify_backup_dir(backup_dir: Path, *, expected_schema_version: int | None = None) -> list[str]:
    try:
        root = _checked_root(backup_dir)
        if not root.is_dir():
            return ["backup directory does not exist"]
        for name in (BACKUP_MANIFEST, BACKUP_COMPLETE):
            path = root / name
            if _is_reparse_point(path) or not path.is_file():
                return [f"missing or unsafe backup metadata: {name}"]
        manifest = _read_manifest(root)
        if manifest is None:
            return ["missing or invalid backup_manifest.json"]
        if (root / BACKUP_COMPLETE).read_text(encoding="utf-8").strip() != "ok":
            return ["invalid .backup_complete marker"]
        return _verify_payload(root, manifest, expected_schema_version)
    except Exception as exc:
        return [f"backup verification error: {type(exc).__name__}: {exc}"]


def _preflight_disk_space(target_dir: Path, required_bytes: int) -> None:
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(str(target_dir))
    # keep a small safety margin
    if usage.free < required_bytes + 5 * 1024 * 1024:
        raise OSError(f"Not enough disk space for backup/restore: need~{required_bytes} bytes, free={usage.free}")


def _estimate_tree_bytes(path: Path) -> int:
    total = 0
    p = Path(path)
    if not p.exists():
        return 0
    for root, _, names in os.walk(p):
        rp = Path(root)
        for name in names:
            try:
                total += (rp / name).stat().st_size
            except OSError:
                pass
    return total


def backup_data_dir(data_dir: Path, backups_dir: Path, label: str = "manual", db_path: Path | None = None) -> Path:
    from app.storage.locks import storage_lock
    from app.storage.recovery import assert_not_recovery_blocked, recovery_root

    data_dir = _checked_root(data_dir)
    backups_dir = _checked_root(backups_dir)
    if backups_dir == data_dir:
        raise ValueError("backup destination cannot be data root")
    with storage_lock(data_dir):
        if _read_restore_state(_restore_state_path(data_dir)) is not None or _restore_candidates(data_dir):
            raise RuntimeError("Backup blocked: interrupted restore needs resolution")
        if not data_dir.is_dir():
            raise ValueError("Missing data directory")
        db_path = _checked_root(db_path or data_dir / 'db' / 'app.db')
        if db_path != data_dir / 'db' / 'app.db' or not db_path.is_file():
            raise ValueError("Missing canonical SQLite database")
        backups_dir.mkdir(parents=True, exist_ok=True)
        # Do not create a "successful" backup of inconsistent/blocked storage.
        assert_not_recovery_blocked(data_dir)
        rr = recovery_root(data_dir)
        if rr.exists():
            pending = [p for p in rr.iterdir() if p.name != 'quarantine']
            if pending:
                raise RuntimeError('Backup blocked: unfinished recovery operations are present; storage may be inconsistent')
        # Preflight space (rough estimate: data size + db snapshot).
        estimated = _estimate_tree_bytes(data_dir)
        _preflight_disk_space(backups_dir, estimated + 1024 * 1024)

        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        safe_label = "".join(ch for ch in label if ch.isalnum() or ch in {"-", "_"}).strip("-_") or "backup"
        base = backups_dir / f"{ts}-{safe_label}"
        dest_final = base
        suffix = 1
        while dest_final.exists() or (backups_dir / f".tmp-{dest_final.name}").exists():
            dest_final = backups_dir / f"{base.name}-{suffix}"
            suffix += 1
        staging = backups_dir / f".tmp-{dest_final.name}"
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=False)

        db_path_resolved = Path(db_path).resolve() if db_path else None
        try:
            for root, dirs, files in os.walk(data_dir, followlinks=False, onerror=_walk_error):
                root_path = Path(root)
                # Do not recurse into backups dir when nested under data_dir.
                if root_path.resolve() == data_dir.resolve():
                    dirs[:] = [d for d in dirs if (root_path / d).resolve() != backups_dir]
                # Skip unsafe reparse dirs and temp dirs.
                safe_dirs = []
                for d in dirs:
                    dp = root_path / d
                    rel_dir = ((root_path.resolve().relative_to(data_dir)) / d).as_posix()
                    if _backup_excluded(rel_dir, d, backups_root=backups_dir, data_dir=data_dir, src_path=dp) or d == 'backups':
                        continue
                    if _is_reparse_point(dp) or dp.is_symlink():
                        raise RuntimeError(f"Unsafe symlink/junction in data dir: {rel_dir}")
                    if not _is_safe_backup_relpath(rel_dir):
                        raise RuntimeError(f"Unsafe directory in data dir: {rel_dir}")
                    safe_dirs.append(d)
                dirs[:] = safe_dirs
                rel_root = root_path.resolve().relative_to(data_dir)
                target_root = staging / rel_root
                target_root.mkdir(parents=True, exist_ok=True)
                for name in files:
                    src_file = root_path / name
                    rel_file = (rel_root / name).as_posix() if str(rel_root) != '.' else name
                    if _backup_excluded(rel_file, name, backups_root=backups_dir, data_dir=data_dir, src_path=src_file):
                        continue
                    if _is_reparse_point(src_file) or src_file.is_symlink() or not statmod.S_ISREG(src_file.lstat().st_mode):
                        # Do not copy symlink/junction file payloads.
                        raise RuntimeError(f"Unsafe symlink/junction in data dir: {rel_file}")
                    if not _is_safe_backup_relpath(rel_file):
                        raise RuntimeError(f"Unsafe file path in data dir: {rel_file}")
                    dest_file = target_root / name
                    if db_path_resolved and src_file.resolve() == db_path_resolved:
                        backup_sqlite_db(src_file, dest_file)
                    elif src_file.suffix.lower() == ".db" and db_path_resolved is None:
                        backup_sqlite_db(src_file, dest_file)
                    else:
                        dest_file.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_file, dest_file)

            _write_backup_manifest(staging, label=safe_label, data_dir=data_dir, db_path=db_path_resolved)
            _restore_crash_point('backup_after_copy_before_verify')
            errors = verify_backup_dir(staging)
            if errors:
                raise RuntimeError("Backup verification failed: " + "; ".join(errors[:10]))
            _restore_crash_point('backup_after_verify_before_publish')
            os.replace(staging, dest_final)
            return dest_final
        except Exception:
            # Never touch live data. Remove partial unverified staging.
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise


def _copy_tree_verified(src: Path, dst: Path) -> None:
    src = Path(src)
    dst = Path(dst)
    for root, dirs, files in os.walk(src, followlinks=False, onerror=_walk_error):
        root_path = Path(root)
        rel = root_path.relative_to(src)
        target_root = dst / rel
        target_root.mkdir(parents=True, exist_ok=True)
        # reject reparse/symlinks
        for d in list(dirs):
            p = root_path / d
            if _is_reparse_point(p) or p.is_symlink():
                raise ValueError(f"unsafe symlink/junction in backup: {(rel / d).as_posix()}")
        for name in files:
            sfile = root_path / name
            relf = (rel / name).as_posix()
            if _is_reparse_point(sfile) or sfile.is_symlink():
                raise ValueError(f"unsafe symlink/junction in backup: {relf}")
            if not _is_safe_backup_relpath(relf) and relf not in {BACKUP_MANIFEST, BACKUP_COMPLETE}:
                # manifest/complete are excluded by caller; other names must be safe
                raise ValueError(f"unsafe path in backup payload: {relf}")
            t = target_root / name
            t.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sfile, t)
            # basic size verification
            if sfile.stat().st_size != t.stat().st_size:
                raise IOError(f"Copy verification failed for {sfile}")


def _restore_state_path(data_dir: Path) -> Path:
    # Keep outside data_dir so it survives directory swap.
    data_dir = Path(data_dir).resolve()
    return data_dir.parent / f".{data_dir.name}{RESTORE_STATE_FILE}"


def _write_restore_state(path: Path, state: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(state)
    payload['updated_at'] = datetime.now().isoformat(timespec='seconds')
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def _read_restore_state(path: Path) -> dict | None:
    path = Path(path)
    if _is_reparse_point(path):
        return {'_corrupt': True}
    if not path.exists():
        return None
    try:
        obj = json.loads(path.read_text(encoding='utf-8'))
        return obj if isinstance(obj, dict) else {'_corrupt': True}
    except Exception:
        return {'_corrupt': True, 'path': str(path)}


def _clear_restore_state(path: Path) -> None:
    path.unlink(missing_ok=True)
    _fsync_directory(path.parent)


def _restore_crash_point(name: str) -> None:
    if os.environ.get('NZP_RESTORE_CRASH_POINT', '').strip() == name:
        os._exit(97)


def restore_state_file_for_data_dir(data_dir: Path) -> Path:
    return _restore_state_path(data_dir)


def _restore_candidates(data: Path) -> list[Path]:
    return sorted(p for p in data.parent.iterdir() if p.name.startswith((f'.restore-staging-{data.name}-', f'.restore-rollback-{data.name}-'))) if data.parent.exists() else []


def _tree_fingerprint(root: Path) -> str:
    root = _checked_root(root)
    if not root.is_dir():
        raise ValueError('missing storage candidate')
    files, dirs, unsafe = _collect_backup_fs_entries(root)
    if unsafe:
        raise ValueError('unsafe storage candidate')
    h = hashlib.sha256()
    for rel in dirs:
        h.update(json.dumps(['dir', rel], ensure_ascii=True).encode())
    for rel in files:
        p = root / rel
        if not statmod.S_ISREG(p.lstat().st_mode):
            raise ValueError('not a regular file')
        h.update(json.dumps(['file', rel, sha256_file(p)], ensure_ascii=True).encode())
    return h.hexdigest()


def _preserved(path: Path) -> Path:
    return path.with_name('.nzp-preserved-' + path.name.removeprefix('.restore-'))


def _preserve(path: Path) -> None:
    if path.exists():
        dest = _preserved(path)
        if dest.exists() or _is_reparse_point(dest):
            raise RuntimeError('preservation destination already exists')
        os.replace(path, dest)
        _fsync_directory(path.parent)


def _candidate_path(data: Path, raw: Any, role: str) -> Path:
    if not isinstance(raw, str):
        raise ValueError('invalid state path')
    p = Path(raw)
    if p.parent != data.parent or not re.fullmatch(re.escape(f'.restore-{role}-{data.name}-') + r'[0-9a-f]{32}', p.name):
        raise ValueError('invalid restore candidate path')
    return _checked_root(p)


def _finalize_locked(data: Path) -> dict:
    from app.storage.db import SCHEMA_VERSION
    state_path = _restore_state_path(data)
    state = _read_restore_state(state_path)
    candidates = _restore_candidates(data)
    if state is None and not candidates:
        return {'status': 'no_state'}
    try:
        if not isinstance(state, dict) or state.get('version') != 2 or state.get('data_dir') != str(data):
            raise ValueError('missing/corrupt/legacy restore state; manual review required')
        staging = _candidate_path(data, state.get('staging'), 'staging')
        rollback = _candidate_path(data, state.get('rollback'), 'rollback')
        if set(candidates) - {staging, rollback}:
            raise ValueError('multiple unrecognized restore candidates')
        for path in (data, staging, rollback, _preserved(staging), _preserved(rollback)):
            _checked_root(path)
        manifest = state.get('manifest')
        if not isinstance(manifest, dict) or 'original_fingerprint' not in state:
            raise ValueError('incomplete restore state')
        original = state['original_fingerprint']
        if original is not None and (not isinstance(original, str) or not re.fullmatch(r'[0-9a-f]{64}', original)):
            raise ValueError('invalid original fingerprint')
        def is_original(path: Path) -> bool:
            return original is not None and path.is_dir() and _tree_fingerprint(path) == original
        def is_restored(path: Path) -> bool:
            return path.is_dir() and not _verify_payload(path, manifest, SCHEMA_VERSION)
        if data.exists():
            if is_original(data) and not rollback.exists():
                action = 'kept_original'
            elif is_restored(data) and (original is None or is_original(rollback) or is_original(_preserved(rollback))):
                action = 'kept_verified_restore'
                for name in (BACKUP_MANIFEST, BACKUP_COMPLETE):
                    (data / name).unlink(missing_ok=True)
            else:
                raise ValueError('current data cannot be identified; preserving all versions')
        elif is_original(rollback):
            os.replace(rollback, data)
            _fsync_directory(data.parent)
            _restore_crash_point('during_finalize_after_rollback')
            action = 'restored_rollback'
        elif original is None and not rollback.exists() and is_restored(staging):
            os.replace(staging, data)
            _fsync_directory(data.parent)
            _restore_crash_point('during_finalize_after_promote')
            for name in (BACKUP_MANIFEST, BACKUP_COMPLETE):
                (data / name).unlink(missing_ok=True)
            action = 'promoted_verified_staging'
        else:
            raise ValueError('no positively verified candidate; preserving all versions')
        _preserve(staging)
        _preserve(rollback)
        _restore_crash_point('during_finalize_before_cleanup')
        _clear_restore_state(state_path)
        return {'status': 'resolved', 'action': action}
    except Exception as exc:
        return {'status': 'blocked', 'action': 'manual_review_required', 'reason': str(exc), 'state_path': str(state_path)}


def finalize_interrupted_restore(data_dir: Path, pre_restore_backup_dir: Path | None = None) -> dict[str, Any]:
    from app.storage.locks import acquire_instance_lock, storage_lock
    data = _checked_root(data_dir)
    lock = acquire_instance_lock(data, timeout_seconds=0.0)
    try:
        with storage_lock(data):
            return _finalize_locked(data)
    finally:
        lock.close()


def restore_backup(backup_dir: Path, data_dir: Path, pre_restore_backup_dir: Path, *, timeout_seconds: float = 10.0) -> Path:
    from app.storage.db import SCHEMA_VERSION
    from app.storage.locks import storage_lock, acquire_instance_lock
    from app.storage.recovery import assert_not_recovery_blocked, recovery_root
    backup = _checked_root(backup_dir)
    data = _checked_root(data_dir)
    pre = _checked_root(pre_restore_backup_dir)
    if backup.name.startswith(".tmp-"):
        raise ValueError("unpublished backup staging cannot be restored")
    if backup == data or backup in data.parents or pre == data or data in pre.parents or pre == backup or backup in pre.parents:
        raise ValueError('unsafe overlapping restore paths')
    lock = acquire_instance_lock(data, timeout_seconds=timeout_seconds)
    try:
        with storage_lock(data, timeout_seconds=timeout_seconds):
            result = _finalize_locked(data)
            if result['status'] == 'blocked':
                raise RuntimeError(str(result))
            if data.exists():
                assert_not_recovery_blocked(data)
                rr = recovery_root(data)
                if rr.exists() and any(p.name != 'quarantine' for p in rr.iterdir()):
                    raise RuntimeError('Restore blocked: unfinished recovery operations')
            errors = verify_backup_dir(backup, expected_schema_version=SCHEMA_VERSION)
            if errors:
                raise ValueError('Backup is not safe to restore: ' + '; '.join(errors[:10]))
            manifest = _read_manifest(backup)
            pre.mkdir(parents=True, exist_ok=True)
            _preflight_disk_space(data.parent, _estimate_tree_bytes(backup) + 10 * 1024 * 1024)
            _preflight_disk_space(pre, _estimate_tree_bytes(data) + 10 * 1024 * 1024)
            # Safety snapshot before creating any restore state. No live rename yet.
            safety = pre
            original = None
            if data.exists():
                _restore_crash_point('before_safety_backup')
                safety = backup_data_dir(data, pre, label='pre-restore', db_path=data / 'db' / 'app.db')
                if verify_backup_dir(safety, expected_schema_version=SCHEMA_VERSION):
                    raise RuntimeError('Pre-restore safety backup failed verification')
                original = _tree_fingerprint(data)
            _restore_crash_point('after_safety_backup')
            staging = data.parent / f'.restore-staging-{data.name}-{uuid.uuid4().hex}'
            rollback = data.parent / f'.restore-rollback-{data.name}-{uuid.uuid4().hex}'
            state_path = _restore_state_path(data)
            state = {'version': 2, 'data_dir': str(data), 'staging': str(staging), 'rollback': str(rollback), 'manifest': manifest, 'original_fingerprint': original, 'safety_backup': str(safety)}
            _write_restore_state(state_path, state)
            try:
                staging.mkdir()
                _copy_tree_verified(backup, staging)
                _restore_crash_point('after_staging_copy')
                if _verify_payload(staging, manifest, SCHEMA_VERSION):
                    raise ValueError('Staging verification failed')
                if original is not None:
                    if _tree_fingerprint(data) != original:
                        raise RuntimeError('Live data changed since safety backup')
                    os.replace(data, rollback)
                    _fsync_directory(data.parent)
                    _restore_crash_point('after_move_data_to_rollback')
                os.replace(staging, data)
                _fsync_directory(data.parent)
                _restore_crash_point('after_promote_staging')
                if _verify_payload(data, manifest, SCHEMA_VERSION):
                    raise RuntimeError('Post-restore verification failed; all copies preserved')
                _restore_crash_point('after_completed_before_cleanup')
                result = _finalize_locked(data)
                if result['status'] != 'resolved':
                    raise RuntimeError(str(result))
                return safety
            except Exception as exc:
                # Normal failures should recover immediately when possible. A hard
                # process exit bypasses this; startup runs the same state machine.
                result = _finalize_locked(data)
                exc.add_note(f"Restore finalization: {result}")
                raise
    finally:
        lock.close()
