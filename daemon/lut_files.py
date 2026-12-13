from __future__ import annotations

import contextlib
from contextvars import ContextVar
import os
import sys
from typing import Any, Dict, Iterator, List, Tuple

from resolve_core import ServalError, abs_path, get_project, resolve_method, safe

LUT_EXTS = (".cube", ".3dl", ".lut", ".dat", ".olut", ".ilut", ".mga", ".vlt")
DCTL_EXTS = (".dctl", ".dctle")
WRITABLE_EXTS = (".cube", ".3dl", ".lut", ".dat", ".olut", ".dctl")
SERVAL_FOLDER = "Serval"
_KINDS = {"lut": LUT_EXTS, "dctl": DCTL_EXTS, "all": LUT_EXTS + DCTL_EXTS}
_UNSET: Any = object()
_LUT_DIR_OVERRIDE: ContextVar[Any] = ContextVar("serval_lut_dir_override", default=_UNSET)


@contextlib.contextmanager
def lut_dir_context(override: Any) -> Iterator[None]:
    if override is not None and not isinstance(override, str):
        raise ServalError("'lutDir' must be a string or null", code="INVALID_PARAMS")
    if isinstance(override, str):
        override = override.strip() or None
    token = _LUT_DIR_OVERRIDE.set(override)
    try:
        yield
    finally:
        _LUT_DIR_OVERRIDE.reset(token)


def lut_root() -> str:
    override = _LUT_DIR_OVERRIDE.get()
    if override is _UNSET:
        override = os.environ.get("SERVAL_LUT_DIR")
        if isinstance(override, str):
            override = override.strip() or None
    if override:
        return abs_path(override)
    if sys.platform == "win32":
        base = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
        return os.path.join(base, "Blackmagic Design", "DaVinci Resolve", "Support", "LUT")
    if sys.platform == "darwin":
        return "/Library/Application Support/Blackmagic Design/DaVinci Resolve/LUT"
    return "/opt/resolve/LUT"


def _rel(root: str, path: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


def cmd_luts(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    with lut_dir_context(args["lutDir"]) if "lutDir" in args else contextlib.nullcontext():
        if args.get("read") is not None:
            if args.get("kind") is not None:
                raise ServalError("--read cannot be combined with --kind", code="INVALID_PARAMS")
            return _read_dctl_content(args["read"])
        kind = args.get("kind") or "all"
        if kind not in _KINDS:
            raise ServalError(f"Unknown LUT kind {kind!r}", code="INVALID_PARAMS", fix="Use lut, dctl or all.")
        exts = _KINDS[kind]
        root = lut_root()
        if not os.path.isdir(root):
            raise ServalError(f"LUT folder not found: {root}", code="FILE_NOT_FOUND", fix="Set SERVAL_LUT_DIR to Resolve's LUT folder.")
        files: List[Dict[str, Any]] = []
        for folder, dirs, names in os.walk(root):
            dirs.sort()
            for name in sorted(names):
                ext = os.path.splitext(name)[1].lower()
                if ext in exts:
                    files.append({"path": _rel(root, os.path.join(folder, name)), "kind": "dctl" if ext in DCTL_EXTS else "lut"})
        return {"root": root, "count": len(files), "files": files}


def _within(parent: str, child: str) -> bool:
    real_parent = os.path.realpath(parent)
    try:
        return os.path.commonpath([real_parent, os.path.realpath(child)]) == real_parent
    except ValueError:
        return False


def _split_rel_path(raw: Any, *, field: str, exts: Tuple[str, ...], scope: str, fix: str) -> List[str]:
    if not isinstance(raw, str) or not raw.strip():
        raise ServalError(f"{field!r} must be a non-empty string", code="INVALID_PARAMS")
    parts = raw.replace("\\", "/").split("/")
    if (
        "\x00" in raw
        or os.path.isabs(raw)
        or os.path.splitdrive(raw)[0]
        or any(p in ("", ".", "..") or ":" in p for p in parts)
    ):
        raise ServalError(
            f"Path {raw!r} must be a plain relative path inside {scope}",
            code="INVALID_PARAMS",
            fix=fix,
        )
    if os.path.splitext(parts[-1])[1].lower() not in exts:
        raise ServalError(
            f"Path {raw!r} must end in one of {', '.join(exts)}",
            code="INVALID_PARAMS",
        )
    return parts


def _serval_lut_path(name: Any) -> Tuple[str, str]:
    parts = _split_rel_path(
        name,
        field="name",
        exts=WRITABLE_EXTS,
        scope=f"{SERVAL_FOLDER}/",
        fix="Use a name like 'show/look.cube' with no '..', empty segments or absolute prefix.",
    )
    root = lut_root()
    folder = os.path.join(root, SERVAL_FOLDER)
    path = os.path.join(folder, *parts)
    if not (_within(folder, path) and _within(root, folder)):
        raise ServalError(f"LUT name {name!r} resolves outside {folder}", code="INVALID_PARAMS")
    return path, _rel(root, path)


def _read_dctl_path(rel_path: Any) -> Tuple[str, str, str]:
    parts = _split_rel_path(
        rel_path,
        field="path",
        exts=DCTL_EXTS,
        scope="Resolve's LUT folder",
        fix="Use a relative path like 'Film/look.dctl' with no '..', empty segments or absolute prefix.",
    )
    root = lut_root()
    path = os.path.join(root, *parts)
    if not _within(root, path):
        raise ServalError(f"DCTL path {rel_path!r} resolves outside {root}", code="INVALID_PARAMS")
    return root, path, _rel(root, path)


def _permission_error(action: str, path: str, exc: OSError) -> ServalError:
    fix = (
        f"Ensure {path} is readable by the user running Resolve."
        if action == "read"
        else f"Make {os.path.dirname(path)} writable by the user running Resolve."
    )
    return ServalError(
        f"Cannot {action} {path}: {exc.strerror or exc}",
        code="PERMISSION_DENIED" if isinstance(exc, PermissionError) else "OP_ERROR",
        fix=fix,
    )


def _read_dctl_content(rel_path: Any) -> Dict[str, Any]:
    root, path, rel = _read_dctl_path(rel_path)
    if not os.path.isfile(path):
        raise ServalError(f"No DCTL file at {path}", code="FILE_NOT_FOUND")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read()
    except OSError as exc:
        raise _permission_error("read", path, exc) from exc
    return {"root": root, "path": rel, "content": content}


def preview_read_dctl(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    root, path, rel = _read_dctl_path(spec["path"])
    return {"dryRun": True, "op": spec["op"], "root": root, "path": rel, "exists": os.path.isfile(path)}


def op_read_dctl(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    return _read_dctl_content(spec["path"])


def _validate_dctl(resolve: Any, path: str, content: str) -> None:
    if not path.lower().endswith(".dctl"):
        return
    err = resolve_method(resolve, "ValidateDCTL")(content)
    if err is not None:
        raise ServalError(f"DCTL does not compile: {err}", code="INVALID_PARAMS", details={"error": err})


def _refreshed(resolve: Any) -> bool:
    return bool(safe(lambda: get_project(resolve).RefreshLUTList(), False))


def preview_lut_file(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    path, rel = _serval_lut_path(spec["name"])
    preview = {"dryRun": True, "op": spec["op"], "root": lut_root(), "path": rel, "exists": os.path.isfile(path)}
    if spec["op"] == "write_lut_file":
        _validate_dctl(resolve, path, spec["content"])
    return preview


def op_write_lut_file(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    path, rel = _serval_lut_path(spec["name"])
    content = spec["content"]
    _validate_dctl(resolve, path, content)
    replaced = os.path.isfile(path)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
    except OSError as exc:
        raise _permission_error("write", path, exc) from exc
    return {"ok": True, "path": rel, "replaced": replaced, "refreshed": _refreshed(resolve)}


def op_delete_lut_file(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    path, rel = _serval_lut_path(spec["name"])
    if not os.path.isfile(path):
        raise ServalError(f"No LUT file at {path}", code="FILE_NOT_FOUND")
    try:
        os.remove(path)
    except OSError as exc:
        raise _permission_error("delete", path, exc) from exc
    return {"ok": True, "path": rel, "refreshed": _refreshed(resolve)}


def op_refresh_luts(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": bool(resolve_method(get_project(resolve), "RefreshLUTList")())}
