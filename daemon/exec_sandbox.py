from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import threading
import time
import traceback
from typing import Any, Dict, FrozenSet, Iterator, Optional

from resolve_core import ServalError, StaleHandleError, expose_ordered_dict_to_bridge, get_project_manager, safe, stopped_answering
from audit_log import append_audit_log
from timed_call import call_with_timeout


_NONE_CALL = "'NoneType' object is not callable"
_NONE_CALL_FIX = (
    "Resolve objects return None for unknown attribute names, so the method is misspelled "
    "or does not exist on that object. Check the name and owner class with `serval api <Name>`."
)

_MIN_TIMEOUT = 0.5
_MAX_TIMEOUT = 300.0
_DEFAULT_TIMEOUT = 30.0
_PARTIAL_OUTPUT_CHARS = 65536
# The CLI rejects replies nested deeper than 128 levels, and a `do` reply wraps a result in up to 7.
_MAX_RESULT_DEPTH = 100


class _Stream:
    """sys.stdout or sys.stderr of a script. One object for all execs, so that a logging handler made in one works in the next."""

    def __init__(self, daemon_stream: Any) -> None:
        self._daemon_stream = daemon_stream
        self._buffer: Optional[io.StringIO] = None
        self._older_threads: FrozenSet[threading.Thread] = frozenset()

    def __getattr__(self, name: str) -> Any:
        buffer = self._buffer
        # A thread left over from an earlier exec must not write into the reply of this one.
        captured = buffer is not None and threading.current_thread() not in self._older_threads
        return getattr(buffer if captured else self._daemon_stream, name)

    def __enter__(self) -> "_Stream":
        return self

    def __exit__(self, *exc: Any) -> None:
        pass

    def close(self) -> None:
        pass

    @contextlib.contextmanager
    def capture(self) -> Iterator[io.StringIO]:
        buffer = io.StringIO()
        # Replacing all attributes also drops those the last script set, such as its own `write`.
        self.__dict__ = {"_daemon_stream": self._daemon_stream, "_buffer": buffer, "_older_threads": frozenset(threading.enumerate())}
        try:
            yield buffer
        finally:
            self._buffer = None


_STDOUT = _Stream(sys.stdout)
_STDERR = _Stream(sys.stderr)


def exec_timeout(spec: Dict[str, Any]) -> float:
    timeout = spec.get("timeout")
    if timeout is None:
        return _DEFAULT_TIMEOUT
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not _MIN_TIMEOUT <= timeout <= _MAX_TIMEOUT:
        raise ServalError(
            f"exec 'timeout' must be a number of seconds from {_MIN_TIMEOUT:g} to {_MAX_TIMEOUT:g}, got {timeout!r}",
            code="INVALID_PARAMS",
        )
    return timeout


def _fits_reply_depth(val: Any) -> bool:
    level = [val]
    for _ in range(_MAX_RESULT_DEPTH):
        nested = [v.values() if isinstance(v, dict) else v for v in level if isinstance(v, (dict, list, tuple))]
        if not nested:
            return True
        level = [child for children in nested for child in children]
    return False


def _json_result(val: Any) -> Any:
    try:
        json.dumps(val, allow_nan=False)
        if _fits_reply_depth(val):
            return val
    except (TypeError, ValueError, RecursionError):
        pass
    return safe(lambda: repr(val), f"<unprintable {type(val).__name__}>")


def cmd_exec(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    code = args.get("code", "")
    if not isinstance(code, str) or not code.strip():
        raise ServalError("Missing required 'code' string", code="INVALID_PARAMS")
    timeout = exec_timeout(args)

    expose_ordered_dict_to_bridge()
    pm = get_project_manager(resolve)
    proj = safe(pm.GetCurrentProject)
    tl = safe(proj.GetCurrentTimeline) if proj else None
    mp = safe(proj.GetMediaPool) if proj else None
    proj_name = safe(proj.GetName) if proj else None
    tl_name = safe(tl.GetName) if tl else None

    namespace: Dict[str, Any] = {
        "resolve": resolve,
        "pm": pm,
        "project": proj,
        "timeline": tl,
        "mp": mp,
        "fusion": safe(resolve.Fusion),
    }

    t0 = time.perf_counter()
    code_bytes = code.encode("utf-8", "replace")
    code_hash = hashlib.sha256(code_bytes).hexdigest()[:16]

    def _run() -> Optional[str]:
        try:
            exec(compile(code, "<serval>", "exec"), namespace)
        except BaseException as exc:
            tb = exc.__traceback__
            while tb and tb.tb_frame.f_code.co_filename != "<serval>":
                tb = tb.tb_next
            return "".join(traceback.format_exception(type(exc), exc, tb))
        return None

    with _STDOUT.capture() as stdout_buf, _STDERR.capture() as stderr_buf, \
            contextlib.redirect_stdout(_STDOUT), contextlib.redirect_stderr(_STDERR):
        script = call_with_timeout(_run, timeout)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)

    def audit(ok: bool, timed_out: bool) -> Optional[str]:
        return append_audit_log({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "exec",
            "project": proj_name,
            "timeline": tl_name,
            "codeHash": code_hash,
            "codeBytes": len(code_bytes),
            "ok": ok,
            "timedOut": timed_out,
            "ms": elapsed_ms,
        })

    captured = {k: v for k, v in (("output", stdout_buf.getvalue()), ("stderr", stderr_buf.getvalue())) if v}
    if not script.done():
        details = {k: v[-_PARTIAL_OUTPUT_CHARS:] for k, v in captured.items()}
        audit_error = audit(False, True)
        if audit_error:
            details["auditError"] = audit_error
        raise ServalError(
            f"Script timed out after {timeout:.1f}s (daemon will recycle on next call)",
            code="TIMEOUT",
            fix="Write state is unknown: run `serval inspect` to verify timeline state before retrying; the daemon recycles automatically on the next call.",
            details=details or None,
        )

    error = script.result()
    if error is not None:
        audit_error = audit(False, False)
        details = {"auditError": audit_error} if audit_error else None
        parts = [*captured.values(), error]
        if stopped_answering(resolve):
            raise StaleHandleError(
                "DaVinci Resolve stopped answering during the script, so this error may come from a crash, "
                "not from the script. Resolve writes a crash dump at the end of logs/ResolveDebug.txt in its "
                "support folder and moves it into logs/LogArchive on the next launch.\n"
                + "\n".join(parts).strip(),
                details=details,
            )
        raise ServalError(
            "\n".join(parts).strip(),
            code="EXEC_ERROR",
            fix=_NONE_CALL_FIX if _NONE_CALL in error else None,
            details=details,
        )

    payload: Dict[str, Any] = dict(captured)
    val = namespace.get("result")
    if val is not None:
        payload["result"] = _json_result(val)

    audit_error = audit(True, False)
    if audit_error:
        payload["auditError"] = audit_error
    return payload
