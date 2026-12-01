"""Cross-platform exclusive advisory file locking (POSIX `fcntl` + Windows `msvcrt`)."""

from __future__ import annotations

import contextlib
import errno
import os
import time
from pathlib import Path
from typing import BinaryIO, Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

_LOCK_CONTENTION_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "EAGAIN", None),
        getattr(errno, "EWOULDBLOCK", None),
        getattr(errno, "EACCES", None),
        getattr(errno, "EDEADLK", None),
        getattr(errno, "EDEADLOCK", None),
    )
    if code is not None
)


class FileLockTimeoutError(TimeoutError):
    """Raised when an exclusive file lock cannot be acquired before timeout."""


def _is_lock_contention(exc: OSError) -> bool:
    return isinstance(exc, (BlockingIOError, PermissionError)) or exc.errno in _LOCK_CONTENTION_ERRNOS


def _acquire_nonblocking(fd: int, fh: BinaryIO) -> bool:
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if _is_lock_contention(exc):
                return False
            raise
    if msvcrt is not None:
        fh.seek(0)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if _is_lock_contention(exc):
                return False
            raise
    raise RuntimeError("No supported file locking backend available on this platform")


def _release_lock(fd: int, fh: BinaryIO) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        elif msvcrt is not None:
            fh.seek(0)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


@contextlib.contextmanager
def exclusive_file_lock(
    lock_path: Path,
    timeout_seconds: float | None = None,
) -> Iterator[None]:
    """Acquire an exclusive advisory lock on `lock_path`, polling until `timeout_seconds`."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")
    fd = fh.fileno()
    acquired = False
    try:
        # Windows `msvcrt.locking` locks byte ranges; ensure byte 0 exists.
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\x00")
            fh.flush()
        fh.seek(0)

        if timeout_seconds is None and fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            acquired = True
        else:
            deadline = None if timeout_seconds is None else (time.monotonic() + max(0.0, timeout_seconds))
            while True:
                if _acquire_nonblocking(fd, fh):
                    acquired = True
                    break
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise FileLockTimeoutError(
                            f"Timed out acquiring lock {path} after {timeout_seconds}s"
                        )
                    time.sleep(min(0.05, remaining))
                else:
                    time.sleep(0.05)
        yield
    finally:
        if acquired:
            _release_lock(fd, fh)
        fh.close()
