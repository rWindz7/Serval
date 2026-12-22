import contextlib
import io
import json
import sys
import threading
import time

from audit_log import append_audit_log
from errors import ServalError, bad, lost
from resolve_core import TimedCall, expose_ordered_dict_to_bridge, get_project_manager, safe, stopped_answering
from step import read_params

_NONE_CALL_FIX = "Resolve returns None for a method that is misspelled or of another class. Check it with `serval api <Name>`."
_TIMEOUT_FIX = "The script may have changed something: run `serval inspect` before you retry. The daemon restarts by itself."
_CRASHED = ("DaVinci Resolve stopped answering during the script, so this error may come from a crash, not from the script. The crash "
            "dump is at the end of logs/ResolveDebug.txt in its support folder, or in logs/LogArchive after the next launch.\n")
_PARTIAL_OUTPUT_CHARS = 65536
_MAX_RESULT_DEPTH = 100  # The CLI rejects replies nested deeper than 128 levels, and a `do` reply wraps a result in up to 7.


class _Stream:
    """sys.stdout or sys.stderr of a script. One object for all execs, so that a logging handler made in one works in the next."""

    def __init__(self, daemon_stream, buffer=None):
        self._daemon_stream, self._buffer, self._older_threads = daemon_stream, buffer, threading.enumerate()

    def __getattr__(self, name):
        # A thread left over from an earlier exec must not write into the reply of this one.
        captured = self._buffer is not None and threading.current_thread() not in self._older_threads
        return getattr(self._buffer if captured else self._daemon_stream, name)

    def __enter__(self):
        return self

    def close(self, *_):
        """Scripts cannot close it, neither directly nor with a `with` block."""

    __exit__ = close


_STREAMS = _Stream(sys.stdout), _Stream(sys.stderr)


def _json_result(val):
    try:
        json.dumps(val, allow_nan=False)
        level = [val]
        for _ in range(_MAX_RESULT_DEPTH):
            nested = [v.values() if isinstance(v, dict) else v for v in level if isinstance(v, (dict, list, tuple))]
            if not nested:
                return val
            level = [child for children in nested for child in children]
    except (TypeError, ValueError, RecursionError):
        pass
    return safe(lambda: repr(val), f"<unprintable {type(val).__name__}>")


def _run(code, names):
    try:
        exec(compile(code, "<serval>", "exec"), names)
    except BaseException as exc:
        import traceback
        tb = exc.__traceback__
        while tb and tb.tb_frame.f_code.co_filename != "<serval>":
            tb = tb.tb_next
        return "".join(traceback.format_exception(type(exc), exc, tb))


def _run_captured(code, names, timeout):
    buffers = {"output": io.StringIO(), "stderr": io.StringIO()}
    for stream, buffer in zip(_STREAMS, buffers.values()):
        # Replacing all attributes also drops those the last script set, such as its own `write`.
        stream.__dict__ = vars(_Stream(stream._daemon_stream, buffer))
    with contextlib.redirect_stdout(_STREAMS[0]), contextlib.redirect_stderr(_STREAMS[1]):
        script = TimedCall(lambda: _run(code, names), timeout)
    for stream in _STREAMS:
        stream._buffer = None
    return script, {key: text for key, buffer in buffers.items() if (text := buffer.getvalue())}


def run_exec(s):
    read_params("exec", s, "code:text timeout?any=30")
    code, timeout = s["code"], s["timeout"]
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0.5 <= timeout <= 300:
        raise bad(f"exec 'timeout' must be a number of seconds from 0.5 to 300, got {timeout!r}")
    if s.dry:
        return s.planned()
    import hashlib
    expose_ordered_dict_to_bridge()
    pm = get_project_manager(s.resolve)
    project = safe(pm.GetCurrentProject)
    timeline = safe(lambda: project.GetCurrentTimeline())
    names = {"resolve": s.resolve, "pm": pm, "project": project, "timeline": timeline, "fusion": safe(s.resolve.Fusion),
             "mp": safe(lambda: project.GetMediaPool())}
    source = code.encode("utf-8", "replace")
    about = {"project": safe(lambda: project.GetName()), "timeline": safe(lambda: timeline.GetName()),
             "codeHash": hashlib.sha256(source).hexdigest()[:16], "codeBytes": len(source)}

    started = time.perf_counter()
    script, printed = _run_captured(code, names, timeout)
    done, error, ms = not script.is_alive(), script.value, round((time.perf_counter() - started) * 1000, 2)
    entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cmd": "exec", **about}
    audit_error = append_audit_log(s, entry | {"ok": done and error is None, "timedOut": not done, "ms": ms})
    audit = {"auditError": audit_error} if audit_error else {}
    if not done:
        details = {key: text[-_PARTIAL_OUTPUT_CHARS:] for key, text in printed.items()} | audit
        raise ServalError(f"Script timed out after {timeout:.1f}s", "TIMEOUT", _TIMEOUT_FIX, details=details)
    if error is not None:
        message = "\n".join([*printed.values(), error]).strip()
        if stopped_answering(s.resolve):
            raise lost(_CRASHED + message, audit)
        fix = _NONE_CALL_FIX if "'NoneType' object is not callable" in error else None
        raise ServalError(message, "EXEC_ERROR", fix, details=audit)
    result = names.get("result")
    return printed | ({} if result is None else {"result": _json_result(result)}) | audit
