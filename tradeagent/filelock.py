"""Exclusive lock on a file, shared by every tradeagent process and thread (msvcrt on Windows, flock on POSIX).

Each holder opens its own handle, so two threads of one process exclude each other too.
"""

import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

if sys.platform == "win32":
    import msvcrt

    def _try_lock(handle: IO[bytes]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(handle: IO[bytes]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(handle: IO[bytes]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(handle: IO[bytes]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class LockBusy(Exception):
    """Someone else held the lock for the whole timeout."""


def acquire(path: str | Path, timeout: float) -> IO[bytes]:
    """Lock ``path`` (created if missing) and return the open handle; ``release`` it when done.
    ``timeout`` 0 tries once."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    handle = open(lock_path, "a+b")
    while True:
        try:
            _try_lock(handle)
            return handle
        except OSError:
            if time.monotonic() >= deadline:
                handle.close()
                raise LockBusy(str(lock_path)) from None
            time.sleep(0.05)


def release(handle: IO[bytes]) -> None:
    try:
        _unlock(handle)
    finally:
        handle.close()


@contextmanager
def exclusive(path: str | Path, timeout: float = 10.0) -> Iterator[None]:
    handle = acquire(path, timeout)
    try:
        yield
    finally:
        release(handle)
