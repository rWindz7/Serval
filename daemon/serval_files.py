import os
import sys
import time

RESOLVE_FOLDER = {
    "darwin": "/Library/Application Support/Blackmagic Design/DaVinci Resolve",
    "win32": os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "Blackmagic Design", "DaVinci Resolve", "Support"),
}.get(sys.platform, "/opt/resolve")
LOCK_WAIT_SEC = 10.0


def load(module):
    """Imports a file of the daemon. ResolvePython writes no bytecode by itself, so it would compile them at every start."""
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, bool(os.environ.get("PYTHONDONTWRITEBYTECODE"))
    try:
        return __import__(module)
    finally:
        sys.dont_write_bytecode = keep


def open_private(path, mode="ab"):
    return open(path, mode, opener=lambda name, flags: os.open(name, flags, 0o600))


def acquire_lock(path):
    """The file that holds the lock until it is closed. The OS closes it when the process ends, however it ends."""
    lock, deadline = open_private(path), time.monotonic() + LOCK_WAIT_SEC
    while True:
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except (BlockingIOError, PermissionError):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{path} is still locked after {LOCK_WAIT_SEC:g} s") from None
            time.sleep(0.01)
