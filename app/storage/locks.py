from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

# Process-level coordination.
data_lock = threading.RLock()
_storage_guards: dict[str, threading.RLock] = {}
_storage_guards_lock = threading.RLock()
_storage_state = threading.local()


class StorageLockedError(RuntimeError):
    '''Raised when storage lock cannot be acquired within timeout.'''


def _guard_for(key: str) -> threading.RLock:
    with _storage_guards_lock:
        guard = _storage_guards.get(key)
        if guard is None:
            guard = threading.RLock()
            _storage_guards[key] = guard
        return guard


def _lock_path_for(data_dir: Path) -> Path:
    # Keep lock outside data_dir so restore can replace data_dir atomically.
    from app.storage.files import _checked_root
    data_dir = _checked_root(Path(data_dir))
    parent = data_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    return _checked_root(parent / f'.{data_dir.name}.nzp-storage.lock')


def _depths() -> dict[str, int]:
    d = getattr(_storage_state, 'depths', None)
    if d is None:
        d = {}
        _storage_state.depths = d
    return d


def _fds() -> dict[str, int]:
    d = getattr(_storage_state, 'fds', None)
    if d is None:
        d = {}
        _storage_state.fds = d
    return d


@contextmanager
def storage_lock(data_dir: Path, *, timeout_seconds: float = 10.0) -> Iterator[None]:
    '''Cross-process + in-process lock for a single data directory.

    Reentrant within one thread/process. Protects multi-step file+DB mutations.
    Lock file is stored outside data_dir so data_dir can be replaced during restore.
    '''
    data_dir = Path(data_dir)
    lock_path = _lock_path_for(data_dir)
    key = str(lock_path).lower()
    guard = _guard_for(key)

    depths = _depths()
    fds = _fds()
    depth = depths.get(key, 0)
    if depth > 0:
        depths[key] = depth + 1
        try:
            yield
        finally:
            depths[key] = depths.get(key, 1) - 1
        return

    guard_acquired = guard.acquire(timeout=timeout_seconds)
    if not guard_acquired:
        raise StorageLockedError(
            f'Storage is busy (local lock timeout after {timeout_seconds:.1f}s): {lock_path}'
        )
    fd = None
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
        _acquire_file_lock(fd, lock_path, timeout_seconds=timeout_seconds)
        depths[key] = 1
        fds[key] = fd
        try:
            yield
        finally:
            depths.pop(key, None)
            fds.pop(key, None)
            try:
                _release_file_lock(fd)
            finally:
                os.close(fd)
                fd = None
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        raise
    finally:
        guard.release()


class InstanceLock:
    def __init__(self, fd: int, path: Path):
        self.fd = fd
        self.path = path
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            _release_file_lock(self.fd)
        except Exception:
            pass
        try:
            os.close(self.fd)
        except Exception:
            pass


def _instance_lock_path(data_dir: Path) -> Path:
    from app.storage.files import _checked_root
    data_dir = _checked_root(Path(data_dir))
    parent = data_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    return _checked_root(parent / f'.{data_dir.name}.nzp-instance.lock')


def acquire_instance_lock(data_dir: Path, *, timeout_seconds: float = 0.5) -> InstanceLock:
    """Hold for app lifetime to prevent two instances using same data dir."""
    lock_path = _instance_lock_path(data_dir)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
    try:
        _acquire_file_lock(fd, lock_path, timeout_seconds=timeout_seconds)
    except Exception:
        os.close(fd)
        raise
    try:
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("utf-8", "ignore"))
        try:
            os.fsync(fd)
        except OSError:
            pass
    except Exception:
        pass
    return InstanceLock(fd, lock_path)


def ensure_no_active_instance(data_dir: Path, *, timeout_seconds: float = 0.0) -> None:
    """Fail if another app instance holds the instance lock.

    Used by destructive/offline operations (restore) that must not run while
    an app instance may be serving requests.
    """
    lock_path = _instance_lock_path(data_dir)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
    try:
        _acquire_file_lock(fd, lock_path, timeout_seconds=timeout_seconds)
        # No active instance lock holder; release immediately.
        _release_file_lock(fd)
    except StorageLockedError as e:
        raise StorageLockedError(
            f"Active application instance detected for this data directory; stop the app before restore: {lock_path}"
        ) from e
    finally:
        try:
            os.close(fd)
        except Exception:
            pass


def _acquire_file_lock(fd: int, lock_path: Path, *, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds
    if os.name == 'nt':
        import msvcrt

        while True:
            try:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                except OSError:
                    pass
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise StorageLockedError(
                        f'Storage is already in use by another process (timeout after {timeout_seconds:.1f}s): {lock_path}'
                    ) from None
                time.sleep(0.1)
    else:
        import fcntl

        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise StorageLockedError(
                        f'Storage is already in use by another process (timeout after {timeout_seconds:.1f}s): {lock_path}'
                    ) from None
                time.sleep(0.1)


def _release_file_lock(fd: int) -> None:
    if os.name == 'nt':
        import msvcrt

        try:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
            except OSError:
                pass
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
