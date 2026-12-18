"""Single-instance guard based on an OS advisory file lock (cross-platform).

Running two bot processes against the same database would cause getUpdates
conflicts (409) and duplicate schedulers, so the entry point refuses to start
when another instance already holds the lock.
"""

from __future__ import annotations

import os
from pathlib import Path

_MEMORY_SUFFIXES = (":memory:",)


class InstanceLockError(RuntimeError):
    """Raised when another process already holds the instance lock."""


class InstanceLock:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._fh = None

    @property
    def path(self) -> Path:
        return self._path

    def acquire(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self._path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if fh.read(1) == "":
                    fh.write("0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise InstanceLockError(
                f"another instance is already running (lock file: {self._path})"
            ) from exc
        self._fh = fh
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(str(os.getpid()))
            fh.flush()
        except OSError:
            pass

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass

    def __enter__(self) -> "InstanceLock":
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def default_lock_path(database_url: str) -> Path:
    """Place the lock next to the SQLite file, or under ./data otherwise."""
    if database_url.startswith("sqlite"):
        raw = database_url.split("///", 1)[-1]
        if raw and not raw.startswith(":") and raw not in _MEMORY_SUFFIXES:
            return Path(raw + ".lock")
    return Path("data") / "app.lock"
