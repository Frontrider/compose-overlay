"""Process-level locking for stack-changing commands."""

from __future__ import annotations

import errno
import hashlib
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional, TextIO

try:
    import fcntl
except ImportError:  # pragma: no cover - udocker is a POSIX target
    fcntl = None


class LockError(RuntimeError):
    """Raised when the project lock cannot be created or acquired."""


class ProjectLock:
    """An advisory lock shared by compose-overlay processes in one project."""

    def __init__(self, path: Path):
        self.path = path
        self._handle: Optional[TextIO] = None

    @classmethod
    def for_project(cls, directory: Path) -> "ProjectLock":
        uid = getattr(os, "getuid", lambda: "user")()
        digest = hashlib.sha256(
            str(Path(directory).resolve()).encode("utf-8")
        ).hexdigest()[:16]
        lock_dir = (
            Path(tempfile.gettempdir())
            / f"compose-overlay-{uid}"
            / "locks"
        )
        return cls(lock_dir / f"{digest}.lock")

    def acquire(self) -> "ProjectLock":
        if fcntl is None:
            raise LockError(
                "process locking is not supported on this platform"
            )

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self.path.open("a+")
        except OSError as exc:
            raise LockError(
                f"cannot open lock file {self.path}: {exc}"
            ) from exc

        try:
            try:
                fcntl.flock(
                    self._handle.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                print(
                    "compose-overlay: waiting for another process to "
                    "finish...",
                    file=sys.stderr,
                )
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX)
        except OSError as exc:
            self._close()
            raise LockError(
                f"cannot lock {self.path}: {exc}"
            ) from exc

        try:
            self._handle.seek(0)
            self._handle.truncate()
            self._handle.write(f"pid={os.getpid()}\n")
            self._handle.flush()
        except OSError:
            pass
        return self

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self._close()

    def _close(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def __enter__(self) -> "ProjectLock":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
