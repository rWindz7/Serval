import contextlib
import os

from errors import ServalError, bad
from resolve_core import abs_path, call, safe
from serval_files import RESOLVE_FOLDER

_DCTL_EXTS = (".dctl", ".dctle")
_KINDS = dict.fromkeys((".cube", ".3dl", ".lut", ".dat", ".olut", ".ilut", ".mga", ".vlt"), "lut") | dict.fromkeys(_DCTL_EXTS, "dctl")
_WRITABLE_EXTS = (".cube", ".3dl", ".lut", ".dat", ".olut", ".dctl")
_OWN_FOLDER = "Serval"


def _root(s):
    return abs_path(s["lutDir"]) if s.get("lutDir") else os.path.join(RESOLVE_FOLDER, "LUT")


def _relative(root, path):
    return os.path.relpath(path, root).replace(os.sep, "/")


def _within(parent, child):
    parent = os.path.realpath(parent)
    return safe(lambda: os.path.commonpath([parent, os.path.realpath(child)]) == parent, False)


def _locate(s, raw, exts, folder=""):
    parts, root = raw.replace("\\", "/").split("/"), _root(s)
    base = os.path.join(root, folder)
    path = os.path.join(base, *parts)
    if any(part in ("", ".", "..") or ":" in part or "\0" in part for part in parts):  # An absolute path has an empty part or a colon.
        raise bad(f"Path {raw!r} must be relative, without '..' or empty segments", "Use a path like 'show/look.cube'.")
    if not (os.path.splitext(path)[1].lower() in exts and _within(root, base) and _within(base, path)):
        raise bad(f"Path {raw!r} must name a {', '.join(exts)} file inside {base}")
    return root, path, _relative(root, path)


@contextlib.contextmanager
def _file_errors(action, path):
    try:
        yield
    except OSError as exc:
        code = "PERMISSION_DENIED" if isinstance(exc, PermissionError) else "OP_ERROR"
        fix = f"Make sure that the user running Resolve may {action} files in {os.path.dirname(path)}."
        raise ServalError(f"Cannot {action} {path}: {exc.strerror or exc}", code, fix) from exc


def _preview(s, root, path, name):
    return {"dryRun": True, "op": s["op"], "root": root, "path": name, "exists": os.path.isfile(path)}


def luts(s):
    if "read" in s:
        if "kind" in s:
            raise bad("--read cannot be combined with --kind")
        return _read(*_locate(s, s["read"], _DCTL_EXTS))
    wanted = s.get("kind", "all")
    if wanted not in ("lut", "dctl", "all"):
        raise bad(f"Unknown LUT kind {wanted!r}", "Use lut, dctl or all.")
    root = _root(s)
    if not os.path.isdir(root):
        raise ServalError(f"LUT folder not found: {root}", "FILE_NOT_FOUND", "Set SERVAL_LUT_DIR to Resolve's LUT folder.")
    files = []
    for folder, folders, names in os.walk(root):
        folders.sort()
        for name in sorted(names):
            kind = _KINDS.get(os.path.splitext(name)[1].lower())
            if kind and wanted in (kind, "all"):
                files.append({"path": _relative(root, os.path.join(folder, name)), "kind": kind})
    return {"root": root, "count": len(files), "files": files}


def _read(root, path, name):
    if not os.path.isfile(path):
        raise ServalError(f"No DCTL file at {path}", "FILE_NOT_FOUND")
    with _file_errors("read", path), open(path, encoding="utf-8", errors="replace") as fh:
        return {"root": root, "path": name, "content": fh.read()}


def read_dctl(s):
    found = _locate(s, s["path"], _DCTL_EXTS)
    return _preview(s, *found) if s.dry else _read(*found)


def write_lut_file(s):
    root, path, name = _locate(s, s["name"], _WRITABLE_EXTS, _OWN_FOLDER)
    error = call(s.resolve, "ValidateDCTL", s["content"]) if path.lower().endswith(".dctl") else None
    if error is not None:
        raise bad(f"DCTL does not compile: {error}", details={"error": error})
    if s.dry:
        return _preview(s, root, path, name)
    replaced = os.path.isfile(path)
    with _file_errors("write", path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(s["content"])
    return {"ok": True, "path": name, "replaced": replaced, "refreshed": _refresh(s)}


def delete_lut_file(s):
    root, path, name = _locate(s, s["name"], _WRITABLE_EXTS, _OWN_FOLDER)
    if s.dry:
        return _preview(s, root, path, name)
    if not os.path.isfile(path):
        raise ServalError(f"No LUT file at {path}", "FILE_NOT_FOUND")
    with _file_errors("delete", path):
        os.remove(path)
    return {"ok": True, "path": name, "refreshed": _refresh(s)}


def _refresh(s):
    return bool(safe(lambda: s.project.RefreshLUTList(), False))
