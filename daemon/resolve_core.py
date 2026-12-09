from __future__ import annotations

import contextlib
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

ALL_TRACK_TYPES = ("video", "audio", "subtitle")
UNKNOWN_WRITE_STATE_FIX = "Write state is unknown: run `serval inspect` to verify timeline state before retrying; the daemon recycles automatically on the next call."


class ServalError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "OP_ERROR",
        fix: Optional[str] = None,
        retryable: bool = False,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix
        self.retryable = retryable
        self.details = details

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "code": self.code,
            "message": str(self),
            "retryable": self.retryable,
        }
        if self.fix:
            out["fix"] = self.fix
        if self.details:
            out["details"] = self.details
        return out


class StaleHandleError(ServalError):
    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            code="CONNECTION_LOST",
            fix="Verify DaVinci Resolve is running and re-run `serval inspect`.",
            retryable=True,
        )


class ExecTimeoutError(ServalError):
    def __init__(self, message: str, *, audit_error: Optional[str]) -> None:
        super().__init__(message, code="TIMEOUT", fix=UNKNOWN_WRITE_STATE_FIX, retryable=False)
        self.audit_error = audit_error

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"code": self.code, "message": str(self), "fix": self.fix, "retryable": self.retryable}
        if self.audit_error:
            out["details"] = {"auditError": self.audit_error}
        return out


def _require(
    spec: Dict[str, Any],
    key: str,
    expected_type: Any = None,
    *,
    non_empty_str: bool = False,
    fix: Optional[str] = None,
    where: str = " in the operation object",
) -> Any:
    if key not in spec or spec[key] is None:
        raise ServalError(
            f"Missing required parameter {key!r}",
            code="INVALID_PARAMS",
            fix=fix or f"Provide parameter {key!r}{where}.",
        )
    val = spec[key]
    if non_empty_str:
        if not isinstance(val, str) or not val.strip():
            raise ServalError(
                f"Parameter {key!r} must be a non-empty string",
                code="INVALID_PARAMS",
                fix=fix or f"Provide a non-empty string for {key!r}.",
            )
        return val
    if expected_type is not None:
        if expected_type is int or (isinstance(expected_type, tuple) and int in expected_type and bool not in expected_type):
            if isinstance(val, bool):
                raise ServalError(f"Parameter {key!r} must be numeric, not bool", code="INVALID_PARAMS", fix=fix)
        if not isinstance(val, expected_type):
            raise ServalError(f"Parameter {key!r} has invalid type {type(val).__name__}", code="INVALID_PARAMS", fix=fix)
    return val


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    try:
        return fn()
    except Exception:
        return default


def _iter_values(obj: Any) -> List[Any]:
    """Handle Resolve remote API quirk where GetClipList/GetSubFolders can return a dict."""
    if obj is None:
        return []
    if isinstance(obj, dict):
        return list(obj.values())
    return list(obj)


def _subfolders(folder: Any) -> List[Any]:
    subs = _safe(lambda: folder.GetSubFolderList())
    if subs is None:
        subs = _safe(lambda: folder.GetSubFolders())
    return _iter_values(subs)


def _obj_key(obj: Any) -> Any:
    if obj is None:
        return None
    uid = _safe(lambda: obj.GetUniqueId())
    if uid:
        return uid
    name = _safe(lambda: obj.GetName())
    if name:
        return name
    return id(obj)


def _get_project(resolve: Any) -> Any:
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("ProjectManager unavailable (Resolve handle may be stale or disconnected)")
    proj = pm.GetCurrentProject()
    if proj is None:
        raise ServalError("No current project open in DaVinci Resolve", code="NO_PROJECT")
    return proj


def _get_timeline(resolve: Any, name: Optional[str] = None) -> Any:
    proj = _get_project(resolve)
    if name:
        count = int(proj.GetTimelineCount() or 0)
        for i in range(1, count + 1):
            tl = proj.GetTimelineByIndex(i)
            if tl is not None and _safe(tl.GetName) == name:
                return tl
        raise ServalError(f"Timeline not found: {name!r}", code="TIMELINE_NOT_FOUND")
    tl = proj.GetCurrentTimeline()
    if tl is None:
        raise ServalError("No current timeline open in project", code="NO_TIMELINE")
    return tl


def _parse_fps(raw: Any, default: float = 24.0) -> float:
    if raw is None:
        return default
    try:
        val = float(str(raw).replace(" DF", "").strip())
        return val if val > 0 else default
    except ValueError:
        return default


def _timeline_fps(tl: Any, proj: Any = None) -> float:
    for obj in (tl, proj):
        if obj is None:
            continue
        raw = _safe(lambda o=obj: o.GetSetting("timelineFrameRate"))
        if raw is None:
            settings = _safe(obj.GetSettings)
            if isinstance(settings, dict):
                raw = settings.get("timelineFrameRate")
        fps = _parse_fps(raw, 0.0)
        if fps > 0:
            return fps
    return 24.0


def _tc_to_frames(tc: str, fps: float) -> int:
    is_df = ";" in tc
    parts = tc.replace(";", ":").split(":")
    if len(parts) != 4:
        raise ServalError(f"Invalid timecode {tc!r}; expected HH:MM:SS:FF", code="INVALID_PARAMS")
    try:
        h, m, s, f = (int(p) for p in parts)
    except ValueError as exc:
        raise ServalError(f"Invalid timecode {tc!r}; expected numeric HH:MM:SS:FF", code="INVALID_PARAMS") from exc
    nominal = int(round(fps)) if fps > 0 else 24
    total_frames = ((h * 3600 + m * 60 + s) * nominal) + f
    if is_df and nominal in (30, 60):
        drop = 2 if nominal == 30 else 4
        total_minutes = h * 60 + m
        total_frames -= drop * (total_minutes - (total_minutes // 10))
    return total_frames


def _tc_to_frames_or_none(tc: Any, fps: float) -> Optional[int]:
    if not tc or not isinstance(tc, str):
        return None
    try:
        return _tc_to_frames(tc, fps)
    except ServalError:
        return None


def _find_folder_by_path(mp: Any, folder_path: str, *, create: bool = False) -> Any:
    parts = [p for p in folder_path.strip("/").split("/") if p]
    root = _safe(mp.GetRootFolder)
    if root is None:
        raise ServalError("Cannot access MediaPool root folder", code="WORKFLOW_ERROR")
    if not parts or (len(parts) == 1 and parts[0].lower() == "master"):
        return root
    if parts[0].lower() == "master":
        parts = parts[1:]

    cur = root
    for seg in parts:
        subs = _subfolders(cur)
        match = next((s for s in subs if _safe(s.GetName) == seg), None)
        if match is None:
            if not create:
                raise ServalError(
                    f"MediaPool folder not found: {folder_path!r} (missing {seg!r})",
                    code="FOLDER_NOT_FOUND",
                )
            match = mp.AddSubFolder(cur, seg)
            if match is None:
                raise ServalError(f"Failed to create MediaPool folder {seg!r} under {folder_path!r}", code="WORKFLOW_ERROR")
        cur = match
    return cur


def _track_label(track_type: str, track_index: int) -> str:
    return f"{track_type[0].upper()}{track_index}"


def _track_count(tl: Any, track_type: str) -> int:
    return int(_safe(lambda: tl.GetTrackCount(track_type), 0) or 0)


def _track_items(tl: Any, track_type: str, track_index: int) -> List[Any]:
    return _iter_values(_safe(lambda: tl.GetItemListInTrack(track_type, track_index)))


def _tracks(tl: Any, track_types: Sequence[str] = ALL_TRACK_TYPES) -> Iterator[Tuple[str, int, List[Any]]]:
    for tt in track_types:
        for ti in range(1, _track_count(tl, tt) + 1):
            yield tt, ti, _track_items(tl, tt, ti)


def _timeline_items(tl: Any, track_types: Sequence[str] = ALL_TRACK_TYPES) -> List[Any]:
    return [it for _, _, items in _tracks(tl, track_types) for it in items]


# Resolve's AppendToTimeline always writes to the CURRENT timeline.
@contextlib.contextmanager
def _as_current_timeline(proj: Any, tl: Any) -> Iterator[None]:
    prev = _safe(proj.GetCurrentTimeline)
    switched = prev is None or _obj_key(tl) != _obj_key(prev)
    if switched and not proj.SetCurrentTimeline(tl):
        raise ServalError(
            f"Failed to switch current timeline to {_safe(tl.GetName)!r} before AppendToTimeline",
            code="TIMELINE_SWITCH_FAILED",
            retryable=True,
        )
    try:
        yield
    finally:
        if switched and prev is not None:
            _safe(lambda: proj.SetCurrentTimeline(prev))


def _parse_string_selector(selector: str) -> Dict[str, Any]:
    track_part, sep, idx_part = selector.partition(":")
    if (
        sep
        and len(track_part) >= 2
        and track_part[0].upper() in ("V", "A", "S")
        and track_part[1:].isdigit()
        and idx_part
        and (idx_part.isdigit() or (idx_part[0] == "-" and idx_part[1:].isdigit()))
    ):
        return {"track": track_part, "index": int(idx_part)}
    return {"name": selector}


def _pick_index(items: List[Any], index: Any, out_of_range: str) -> List[Any]:
    idx = int(index)
    if idx < 0:
        idx += len(items)
    if idx < 0 or idx >= len(items):
        raise ServalError(out_of_range, code="TARGET_NOT_FOUND")
    return [items[idx]]


def _resolve_target_items(tl: Any, target: Any) -> List[Any]:
    if target is None or target == "playhead":
        cur = _safe(tl.GetCurrentVideoItem)
        if cur is None:
            raise ServalError("No video item at playhead", code="TARGET_NOT_FOUND")
        return [cur]

    if target == "selected":
        items = _iter_values(_safe(tl.GetSelectedClips))
        if not items:
            raise ServalError("No timeline items selected", code="TARGET_NOT_FOUND")
        return items

    if target == "all":
        items = _timeline_items(tl)
        if not items:
            raise ServalError("Timeline has no items", code="TARGET_NOT_FOUND")
        return items

    if isinstance(target, str):
        target = _parse_string_selector(target)

    if not isinstance(target, dict):
        raise ServalError(f"Unsupported target selector: {target!r}", code="INVALID_PARAMS")

    track_type = target.get("trackType")
    track_index = target.get("trackIndex")
    track_spec = target.get("track")
    if isinstance(track_spec, str) and track_spec:
        upper = track_spec.upper()
        if upper[0] in ("V", "A", "S") and upper[1:].isdigit():
            track_type = {"V": "video", "A": "audio", "S": "subtitle"}[upper[0]]
            track_index = int(upper[1:])
        else:
            track_type = track_spec.lower()

    if track_type and track_index is not None:
        items = _iter_values(_safe(lambda: tl.GetItemListInTrack(track_type, int(track_index))))
        if "index" in target and target["index"] is not None:
            return _pick_index(
                items,
                target["index"],
                f"Clip index {target['index']} out of range on {track_type} {track_index} (len={len(items)})",
            )
        if "name" not in target and "id" not in target and "ids" not in target:
            if not items:
                raise ServalError(f"No items on {track_type} track {track_index}", code="TARGET_NOT_FOUND")
            return items
    else:
        items = _timeline_items(tl, [track_type] if track_type else ALL_TRACK_TYPES)

    if "id" in target:
        want = str(target["id"])
        matched = [it for it in items if _safe(it.GetUniqueId) == want]
        if not matched:
            raise ServalError(f"No timeline item with id={want!r}", code="TARGET_NOT_FOUND")
        return matched

    if "ids" in target:
        wants = {str(x) for x in target["ids"]}
        matched = [it for it in items if _safe(it.GetUniqueId) in wants]
        missing = wants - {_safe(it.GetUniqueId) for it in matched}
        if not matched or missing:
            raise ServalError(f"No timeline items matched ids={sorted(missing)}", code="TARGET_NOT_FOUND")
        return matched

    if "name" in target:
        needle = str(target["name"])
        exact = [it for it in items if _safe(it.GetName) == needle]
        matched = exact or [it for it in items if needle.lower() in str(_safe(it.GetName, "")).lower()]
        if not matched:
            raise ServalError(f"No timeline item matching name={needle!r}", code="TARGET_NOT_FOUND")
        if "index" in target and target["index"] is not None:
            return _pick_index(
                matched,
                target["index"],
                f"Matched clip index {target['index']} out of range (len={len(matched)})",
            )
        return matched

    raise ServalError(f"Incomplete target selector: {target!r}", code="INVALID_PARAMS")
