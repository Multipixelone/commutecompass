"""Cross-process job, planner, and clarification locks via ``fcntl.flock``.

Locks are nonblocking by default. Daily jobs may wait for a shared planner
lease because exclusive planner leases are held only for short mutations.
"""

from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path
from types import TracebackType
from typing import Self

_logger = logging.getLogger(__name__)


class LockHeld(RuntimeError):
    """Raised when the lock is already held by another process."""


class JobLock:
    """File-based lock; acquire without waiting unless explicitly requested."""

    def __init__(
        self, lock_path: Path | str, *, job_name: str, shared: bool = False, wait: bool = False,
    ) -> None:
        self.lock_path = Path(lock_path)
        self.job_name = job_name
        self.shared = shared
        self.wait = wait
        self._fd: int | None = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            try:
                mode = fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX
                fcntl.flock(fd, mode if self.wait else mode | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LockHeld(
                    f"{self.job_name} lock {self.lock_path} held by another process"
                ) from exc
            # Shared owners cannot meaningfully stamp a single holder PID.
            if not self.shared:
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()}\n".encode())
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        _logger.debug("acquired job lock %s for %s pid=%d", self.lock_path, self.job_name, os.getpid())

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            _logger.warning("Could not unlock job %s: %s", self.job_name, exc)
        finally:
            try:
                os.close(fd)
            except OSError as exc:
                _logger.warning("Could not close job lock for %s: %s", self.job_name, exc)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


def lock_path_for(db_path: Path | str, job_name: str) -> Path:
    """Return the lockfile path used by ``job_name`` next to the database."""
    return Path(db_path).parent / f".{job_name}.lock"


def planning_lock(db_path: Path | str, *, shared: bool, wait: bool = False) -> JobLock:
    """Use one lock per physical database for all planning CLI processes."""
    db = Path(db_path).resolve()
    return JobLock(
        db.with_name(f".{db.name}.planning.lock"), job_name="planning", shared=shared, wait=wait,
    )


def clarification_lock(db_path: Path | str) -> JobLock:
    """Serialize clarification commands and recovery without blocking normal planning."""
    db = Path(db_path).resolve()
    return JobLock(db.with_name(f".{db.name}.clarification.lock"), job_name="clarification")
