from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Optional

if sys.platform == "win32":
    import msvcrt
    fcntl = None
else:
    import fcntl
    msvcrt = None


AUDIT_ROTATE_BYTES = 10 * 1024 * 1024
AUDIT_KEEP_ARCHIVES = 5


def _audit_log_path() -> Optional[str]:
    override = os.environ.get("SERVAL_AUDIT_LOG")
    if override is not None:
        v = override.strip()
        if not v or v.lower() in ("off", "none", "0", "false"):
            return None
        return os.path.abspath(os.path.expanduser(v))
    if sys.platform == "win32":
        state_home = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(state_home, "serval", "audit.jsonl")
    state_home = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state_home, "serval", "audit.jsonl")


def _lock_fd(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
    elif msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)


def _unlock_fd(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    elif msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        n = os.write(fd, view[written:])
        if n <= 0:
            break
        written += n


def _append_audit_log(entry: Dict[str, Any]) -> Optional[str]:
    path = _audit_log_path()
    if not path:
        return None
    lock_fd: Optional[int] = None
    rotate_error: Optional[str] = None
    try:
        parent = os.path.dirname(path)
        if parent:
            existed = os.path.isdir(parent)
            os.makedirs(parent, mode=0o700, exist_ok=True)
            if not existed:
                try:
                    os.chmod(parent, 0o700)
                except OSError:
                    pass
        lock_path = f"{path}.lock"
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        _lock_fd(lock_fd)
        rotating = f"{path}.rotating"
        try:
            if os.path.exists(rotating) or (os.path.isfile(path) and os.path.getsize(path) >= AUDIT_ROTATE_BYTES):
                if not os.path.exists(rotating):
                    os.replace(path, rotating)
                gap = next((n for n in range(1, AUDIT_KEEP_ARCHIVES) if not os.path.exists(f"{path}.{n}")), AUDIT_KEEP_ARCHIVES)
                for n in range(gap - 1, 0, -1):
                    os.replace(f"{path}.{n}", f"{path}.{n + 1}")
                os.replace(rotating, f"{path}.1")
        except OSError as exc:
            rotate_error = f"audit rotation failed: {type(exc).__name__}: {exc}"
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            _write_all(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        if lock_fd is not None:
            try:
                _unlock_fd(lock_fd)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass
    return rotate_error
