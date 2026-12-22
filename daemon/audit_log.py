from __future__ import annotations

import contextlib
from contextvars import ContextVar
import json
import os
from typing import Any, Dict, Iterator, Optional

from file_lock import acquire_lock, release_lock
from resolve_core import ServalError


AUDIT_ROTATE_BYTES = 10 * 1024 * 1024
AUDIT_KEEP_ARCHIVES = 5


_AUDIT_LOG: ContextVar[Any] = ContextVar("serval_audit_log", default=None)
NOT_SENT = object()


@contextlib.contextmanager
def audit_log_context(path: Any) -> Iterator[None]:
    if path is not None and path is not NOT_SENT and not (isinstance(path, str) and os.path.isabs(path)):
        raise ServalError("'auditLog' must be an absolute path or null", code="INVALID_PARAMS")
    token = _AUDIT_LOG.set(path)
    try:
        yield
    finally:
        _AUDIT_LOG.reset(token)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        n = os.write(fd, view[written:])
        if n <= 0:
            break
        written += n


def append_audit_log(entry: Dict[str, Any]) -> Optional[str]:
    path = _AUDIT_LOG.get()
    if path is None:
        return None
    if path is NOT_SENT:
        return "not logged: the serval binary is older than its daemon, rebuild it"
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
        lock_fd = acquire_lock(f"{path}.lock")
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
            _write_all(fd, line.encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        release_lock(lock_fd)
    return rotate_error
