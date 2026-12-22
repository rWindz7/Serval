from __future__ import annotations

import os
import sys
import time
from typing import Optional

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

LOCK_WAIT_SEC = 10.0


def _try_lock(fd: int) -> None:
    if sys.platform == "win32":
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def acquire_lock(path: str) -> int:
    """The OS releases the lock when the process ends, however it ends."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + LOCK_WAIT_SEC
    try:
        while True:
            try:
                _try_lock(fd)
                return fd
            except (BlockingIOError, PermissionError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{path} is still locked after {LOCK_WAIT_SEC:g} s") from None
            time.sleep(0.01)
    except BaseException:
        os.close(fd)
        raise


def release_lock(fd: Optional[int]) -> None:
    if fd is not None:
        os.close(fd)
