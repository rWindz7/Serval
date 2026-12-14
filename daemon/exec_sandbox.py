from __future__ import annotations

import hashlib
import io
import json
import sys
import threading
import time
import traceback
from typing import Any, Dict, Optional, Tuple

from resolve_core import ServalError, StaleHandleError, expose_ordered_dict_to_bridge, get_project_manager, resolve_answers, safe
from audit_log import append_audit_log
from timed_call import call_with_timeout


class _ThreadLocalStream:
    def __init__(self, fallback: Any) -> None:
        self._fallback = fallback
        self._local = threading.local()

    def set_target(self, target: Any) -> Any:
        prev = getattr(self._local, "target", None)
        self._local.target = target
        return prev

    def _get(self) -> Any:
        t = getattr(self._local, "target", None)
        return t if t is not None else self._fallback

    def write(self, s: str) -> int:
        return self._get().write(s)

    def writelines(self, lines: Any) -> None:
        self._get().writelines(lines)

    def flush(self) -> None:
        self._get().flush()

    def close(self) -> None:
        pass

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get(), name)


_NONE_CALL = "'NoneType' object is not callable"
_NONE_CALL_FIX = (
    "Resolve objects return None for unknown attribute names, so the method is misspelled "
    "or does not exist on that object. Check the name and owner class with `serval api <Name>`."
)

_STREAM_INSTALL_LOCK = threading.Lock()
_STDOUT_PROXY: Optional[_ThreadLocalStream] = None
_STDERR_PROXY: Optional[_ThreadLocalStream] = None


def _ensure_thread_local_streams() -> Tuple[_ThreadLocalStream, _ThreadLocalStream]:
    global _STDOUT_PROXY, _STDERR_PROXY
    with _STREAM_INSTALL_LOCK:
        if _STDOUT_PROXY is None or sys.stdout is not _STDOUT_PROXY:
            _STDOUT_PROXY = _ThreadLocalStream(sys.stdout)
            sys.stdout = _STDOUT_PROXY
        if _STDERR_PROXY is None or sys.stderr is not _STDERR_PROXY:
            _STDERR_PROXY = _ThreadLocalStream(sys.stderr)
            sys.stderr = _STDERR_PROXY
        return _STDOUT_PROXY, _STDERR_PROXY


def cmd_exec(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    code = args.get("code", "")
    if not isinstance(code, str) or not code.strip():
        raise ServalError("Missing required 'code' string", code="INVALID_PARAMS")
    timeout = min(max(float(args.get("timeout", 30.0)), 0.5), 300.0)

    expose_ordered_dict_to_bridge()
    pm = get_project_manager(resolve)
    proj = safe(pm.GetCurrentProject)
    tl = safe(proj.GetCurrentTimeline) if proj else None
    mp = safe(proj.GetMediaPool) if proj else None

    namespace: Dict[str, Any] = {
        "resolve": resolve,
        "pm": pm,
        "project": proj,
        "timeline": tl,
        "mp": mp,
        "fusion": safe(resolve.Fusion),
    }

    stdout_proxy, stderr_proxy = _ensure_thread_local_streams()
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    t0 = time.perf_counter()
    code_bytes = code.encode("utf-8")
    code_hash = hashlib.sha256(code_bytes).hexdigest()[:16]

    def _run() -> Optional[str]:
        prev_out = stdout_proxy.set_target(stdout_buf)
        prev_err = stderr_proxy.set_target(stderr_buf)
        try:
            exec(compile(code, "<serval>", "exec"), namespace)
        except BaseException as exc:
            tb = exc.__traceback__
            while tb and tb.tb_frame.f_code.co_filename != "<serval>":
                tb = tb.tb_next
            return "".join(traceback.format_exception(type(exc), exc, tb))
        finally:
            stdout_proxy.set_target(prev_out)
            stderr_proxy.set_target(prev_err)
        return None

    script = call_with_timeout(_run, timeout)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)

    def audit(ok: bool, timed_out: bool) -> Optional[str]:
        return append_audit_log({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "exec",
            "project": safe(proj.GetName) if proj else None,
            "timeline": safe(tl.GetName) if tl else None,
            "codeHash": code_hash,
            "codeBytes": len(code_bytes),
            "ok": ok,
            "timedOut": timed_out,
            "ms": elapsed_ms,
        })

    if not script.done():
        audit_error = audit(False, True)
        raise ServalError(
            f"Script timed out after {timeout:.1f}s (daemon will recycle on next call)",
            code="TIMEOUT",
            fix="Write state is unknown: run `serval inspect` to verify timeline state before retrying; the daemon recycles automatically on the next call.",
            details={"auditError": audit_error} if audit_error else None,
        )

    output = stdout_buf.getvalue()
    err_output = stderr_buf.getvalue()
    error = script.result()
    if error is not None:
        audit_error = audit(False, False)
        parts = [p for p in (output, err_output, error) if p]
        probe = call_with_timeout(lambda: resolve_answers(resolve), 2.0)
        if probe.done() and (probe.exception() is not None or not probe.result()):
            raise StaleHandleError(
                "DaVinci Resolve stopped answering during the script, so this error may come from a crash, "
                "not from the script. Resolve writes a crash dump at the end of logs/ResolveDebug.txt in its "
                "support folder and moves it to logs/LogArchive/ResolveDebug_C1.txt on the next launch.\n"
                + "\n".join(parts).strip()
            )
        raise ServalError(
            "\n".join(parts).strip(),
            code="EXEC_ERROR",
            fix=_NONE_CALL_FIX if _NONE_CALL in error else None,
            details={"auditError": audit_error} if audit_error else None,
        )

    payload: Dict[str, Any] = {}
    if output:
        payload["output"] = output
    if err_output:
        payload["stderr"] = err_output
    val = namespace.get("result")
    if val is not None:
        try:
            json.dumps(val, allow_nan=False)
            payload["result"] = val
        except (TypeError, ValueError):
            payload["result"] = repr(val)

    audit_error = audit(True, False)
    if audit_error:
        payload["auditError"] = audit_error
    return payload
