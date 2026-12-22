"""The write log: one JSON line per `do` or `exec`, in the file that the client names in each request."""
import json
import os

from errors import ServalError
from serval_files import acquire_lock, open_private

AUDIT_ROTATE_BYTES = 10 * 1024 * 1024
AUDIT_KEEP_ARCHIVES = 5


def append_audit_log(s, entry):
    """Returns what went wrong, if anything did. The client sends null when the log is switched off."""
    path = s.get("auditLog")
    if path is None:
        return None if "auditLog" in s.nulls else "not logged: the serval binary is older than its daemon, rebuild it"
    rotate_error = None
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with acquire_lock(f"{path}.lock"):
            try:
                _rotate(path)
            except OSError as exc:
                rotate_error = f"audit rotation failed: {type(exc).__name__}: {exc}"
            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
            with open_private(path) as fh:
                fh.write(line.encode("utf-8", "replace"))
    except (OSError, TypeError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return rotate_error


def _rotate(path):
    rotating = f"{path}.rotating"
    if not os.path.exists(rotating):  # It exists when an earlier rotation was interrupted.
        if not os.path.isfile(path) or os.path.getsize(path) < AUDIT_ROTATE_BYTES:
            return
        os.replace(path, rotating)
    gap = next((n for n in range(1, AUDIT_KEEP_ARCHIVES) if not os.path.exists(f"{path}.{n}")), AUDIT_KEEP_ARCHIVES)
    for n in range(gap - 1, 0, -1):
        os.replace(f"{path}.{n}", f"{path}.{n + 1}")
    os.replace(rotating, f"{path}.1")


def history(s):
    """The last `limit` entries of the log and its archives, oldest first."""
    path, limit = s.get("auditLog"), s.get("limit", 20)
    if path is None:
        return {"enabled": False, "count": 0, "entries": []}
    entries, malformed = [], 0
    for suffix in ("", ".rotating", *(f".{n}" for n in range(1, AUDIT_KEEP_ARCHIVES + 1))):
        try:
            older, broken = _tail(path + suffix, limit - len(entries))
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ServalError(f"Failed to read the audit log: {exc}", "CLI_ERROR") from exc
        entries, malformed = older + entries, malformed + broken
        if len(entries) >= limit:
            break
    entries = entries[max(0, len(entries) - limit):]
    skipped = {"skippedMalformed": malformed} if malformed else {}
    return {"enabled": True, "path": path, "count": len(entries), **skipped, "entries": entries}


def _tail(path, wanted, window=256 * 1024):
    with open(path, "rb") as fh:
        start = fh.seek(max(0, fh.seek(0, os.SEEK_END) - window))
        lines = fh.read().split(b"\n")[1 if start else 0:]  # The first one may have lost its beginning.
    entries, malformed = [], 0
    for line in filter(bytes.strip, lines):
        try:
            entries.append(parse_object(line, "replace"))
        except ServalError:
            malformed += 1
    return _tail(path, wanted, window * 4) if start and len(entries) < wanted else (entries, malformed)


def parse_object(line, on_bad_bytes="strict"):
    def refuse(name):
        raise ValueError(f"{name} is not a JSON number")

    try:
        obj = json.loads(line.decode("utf-8", on_bad_bytes), parse_constant=refuse)
        if isinstance(obj, dict):
            return obj
        raise ValueError(f"a JSON object was expected, got {type(obj).__name__}")
    except (ValueError, RecursionError) as exc:
        raise ServalError(f"Invalid JSON: {exc}", "INVALID_JSON") from None
