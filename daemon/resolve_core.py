from __future__ import annotations

import collections
import contextlib
from contextvars import ContextVar
import math
import os
import sys
from typing import Any, Callable, Collection, Dict, Iterator, List, NamedTuple, Optional, Sequence, Tuple

from timed_call import call_with_timeout

ALL_TRACK_TYPES = ("video", "audio", "subtitle")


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
    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(
            message,
            code="CONNECTION_LOST",
            fix="Verify DaVinci Resolve is running and re-run `serval inspect`.",
            retryable=True,
            details=details,
        )


class Unmet(ServalError):
    """The project lacks something that an earlier op of a batch may provide; `kind` is a key of batch_preview._NEEDS."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        kind: str,
        target: Any = None,
        name: Any = None,
        fix: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message, code=code, fix=fix, details=details)
        self.kind = kind
        self.target = target
        self.name = name


class DependsOnEarlierOp(ServalError):
    """What a previewed op needs exists only after an earlier op of the batch has run."""

    def __init__(self, message: str, *, code: str, **preview: Any) -> None:
        super().__init__(message, code=code)
        self.preview = preview


def resolve_answers(handle: Any) -> bool:
    """Invoke actual Resolve RPCs (never rely on `hasattr` on PyRemoteObject)."""
    pm = handle.GetProjectManager()
    if pm is None:
        return False
    for method_name in (
        "GetCurrentProjectLibrary",
        "GetCurrentDatabase",
        "GetCurrentProject",
        "GetProjectListInCurrentFolder",
    ):
        try:
            res = getattr(pm, method_name)()
        except (AttributeError, TypeError):
            continue
        if res is not None:
            return True
    return False


def stopped_answering(resolve: Any) -> bool:
    probe = call_with_timeout(lambda: resolve_answers(resolve), 2.0)
    return probe.done() and (probe.exception() is not None or not probe.result())


def _resolve_log_dir() -> Optional[str]:
    custom = os.environ.get("SERVAL_RESOLVE_LOG_DIR")
    if custom:
        return custom
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/Blackmagic Design/DaVinci Resolve/logs")
    if sys.platform == "win32":
        return os.path.join(os.environ.get("APPDATA", ""), "Blackmagic Design", "DaVinci Resolve", "Support", "logs")
    return None


def resolve_crash() -> Optional[Dict[str, str]]:
    """Resolve rotates ResolveDebug.txt on launch, so a crash dump in it means the last session crashed."""
    log_dir = _resolve_log_dir()
    if not log_dir:
        return None
    path = os.path.join(log_dir, "ResolveDebug.txt")
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - 65536))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    dump = tail.rfind("[CRASH DUMP]")
    if dump < 0:
        return None
    when = next((line[6:].split(" - ")[0].strip() for line in tail[dump:].splitlines() if line.startswith("#TIME ")), "unknown time")
    return {"crashLog": path, "crashTime": when}


def require(
    spec: Dict[str, Any],
    key: str,
    expected_type: Any = None,
    *,
    non_empty_str: bool = False,
    fix: Optional[str] = None,
) -> Any:
    if key not in spec or spec[key] is None:
        raise ServalError(
            f"Missing required parameter {key!r}",
            code="INVALID_PARAMS",
            fix=fix or f"Provide parameter {key!r}.",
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
        types = expected_type if isinstance(expected_type, tuple) else (expected_type,)
        is_numeric = (int in types or float in types) and bool not in types
        if is_numeric and isinstance(val, bool):
            raise ServalError(f"Parameter {key!r} must be numeric, not bool", code="INVALID_PARAMS", fix=fix)
        if not isinstance(val, expected_type):
            raise ServalError(f"Parameter {key!r} has invalid type {type(val).__name__}", code="INVALID_PARAMS", fix=fix)
        if is_numeric and isinstance(val, (int, float)):
            try:
                finite = math.isfinite(val)
            except OverflowError:
                finite = False
            if not finite:
                raise ServalError(f"Parameter {key!r} must be a finite number, got {val!r}", code="INVALID_PARAMS", fix=fix)
    return val


def whole(val: Any) -> int:
    if isinstance(val, bool) or (isinstance(val, float) and not val.is_integer()):
        raise ValueError(val)
    return int(val)


def flag(spec: Dict[str, Any], key: str, default: bool) -> bool:
    if spec.get(key) is None:
        return default
    return require(spec, key, bool, fix=f"Pass JSON true or false for {key!r}.")


def abs_path(raw: Any) -> str:
    return os.path.abspath(os.path.expanduser(str(raw)))


def require_list(spec: Dict[str, Any], key: str, op: str) -> List[Any]:
    val = spec.get(key)
    if not isinstance(val, list) or not val:
        raise ServalError(f"{op} requires non-empty {key!r} list", code="INVALID_PARAMS")
    return val


def require_object(val: Any, label: str) -> Dict[str, Any]:
    if not isinstance(val, dict):
        raise ServalError(f"{label} must be a JSON object", code="INVALID_PARAMS")
    return val


def expose_ordered_dict_to_bridge() -> None:
    vars(sys.modules["__main__"]).setdefault("OrderedDict", collections.OrderedDict)


def safe(fn: Callable[[], Any], default: Any = None) -> Any:
    try:
        return fn()
    except Exception:
        return default


def live(fn: Callable[[], Any], what: str) -> Any:
    try:
        return fn()
    except Exception as exc:
        raise StaleHandleError(f"{what} raised {type(exc).__name__}: {exc}") from exc


def api_class(obj: Any) -> str:
    head = str(obj).partition(" (")[0]
    return head if head.isidentifier() else type(obj).__name__


def resolve_method(obj: Any, name: str) -> Callable[..., Any]:
    fn = getattr(obj, name, None)
    if fn is None:
        owner = api_class(obj)
        raise ServalError(
            f"{owner}.{name} is not available on this Resolve object",
            code="UNSUPPORTED_API",
            fix=f"Resolve returns None for unknown method names; check the spelling and owner class with `serval api {name}`.",
            details={"class": owner, "method": name},
        )
    return fn


def iter_values(obj: Any) -> List[Any]:
    """Handle Resolve remote API quirk where GetClipList/GetSubFolders can return a dict."""
    if obj is None:
        return []
    if isinstance(obj, dict):
        return list(obj.values())
    return list(obj)


def subfolders(folder: Any) -> List[Any]:
    subs = live(folder.GetSubFolderList, "Folder.GetSubFolderList")
    if subs is None:
        subs = safe(lambda: folder.GetSubFolders())
    return iter_values(subs)


def obj_key(obj: Any) -> Any:
    if obj is None:
        return None
    uid = safe(lambda: obj.GetUniqueId())
    if uid:
        return uid
    name = safe(lambda: obj.GetName())
    if name:
        return name
    return id(obj)


def get_project_manager(resolve: Any) -> Any:
    pm = live(lambda: resolve.GetProjectManager(), "Resolve.GetProjectManager")
    if pm is None:
        raise StaleHandleError("ProjectManager unavailable (Resolve handle may be stale or disconnected)")
    return pm


def get_project(resolve: Any) -> Any:
    proj = get_project_manager(resolve).GetCurrentProject()
    if proj is None:
        raise Unmet("No current project open in DaVinci Resolve", code="NO_PROJECT", kind="project")
    return proj


UNKNOWN_TIMELINE: Any = object()


class PreviewState(NamedTuple):
    """What the ops previewed so far in a dry run would have changed."""

    current: Any = None  # the timeline the batch switched to
    here: Any = None  # the timeline of the op being previewed
    created: Tuple[Any, ...] = ()
    no_timeline: bool = False  # the project had no current timeline when the batch started
    other_project: bool = False
    done: Tuple[Tuple[Dict[str, Any], Any], ...] = ()  # each earlier op and its timeline


_PREVIEW_STATE: ContextVar[PreviewState] = ContextVar("serval_preview_state", default=PreviewState())


@contextlib.contextmanager
def preview_state(state: PreviewState) -> Iterator[None]:
    token = _PREVIEW_STATE.set(state)
    try:
        yield
    finally:
        _PREVIEW_STATE.reset(token)


def earlier_ops(everywhere: Collection[str], here: Collection[str] = ()) -> List[Dict[str, Any]]:
    """The previewed ops named in `everywhere`, and those named in `here` that worked on the timeline of the current op."""
    state = _PREVIEW_STATE.get()
    return [
        spec
        for spec, timeline in state.done
        if spec["op"] in everywhere
        or (spec["op"] in here and (timeline == state.here or UNKNOWN_TIMELINE in (timeline, state.here)))
    ]


def require_known_playhead() -> None:
    if earlier_ops((), {"set_timecode"}):
        raise DependsOnEarlierOp(
            "The playhead position depends on an earlier operation",
            code="TARGET_NOT_FOUND",
            targetDependsOnEarlierOp=True,
        )


def _pending_timeline(name: Any) -> DependsOnEarlierOp:
    name = None if name is UNKNOWN_TIMELINE else name
    return DependsOnEarlierOp(
        f"Timeline {name!r} depends on an earlier operation",
        code="TIMELINE_NOT_FOUND",
        timeline=name,
        timelineDependsOnEarlierOp=True,
    )


def _find_timeline(proj: Any, name: str) -> Any:
    for i in range(1, int(proj.GetTimelineCount() or 0) + 1):
        tl = proj.GetTimelineByIndex(i)
        if tl is not None and safe(tl.GetName) == name:
            return tl
    return None


def require_free_timeline_name(resolve: Any, name: str) -> None:
    if earlier_ops({"exec", "load_project"}):
        return
    if name in _PREVIEW_STATE.get().created or _find_timeline(get_project(resolve), name) is not None:
        raise ServalError(f"A timeline named {name!r} already exists", code="INVALID_PARAMS", fix="Pick another name.")


def get_timeline(resolve: Any, name: Optional[str] = None, *, proj: Any = None) -> Any:
    preview = _PREVIEW_STATE.get()
    name = name or preview.current
    if preview.other_project or name is UNKNOWN_TIMELINE:
        raise _pending_timeline(name)
    proj = get_project(resolve) if proj is None else proj
    if name:
        found = _find_timeline(proj, name)
        if found is not None:
            return found
        if name in preview.created or UNKNOWN_TIMELINE in preview.created:
            raise _pending_timeline(name)
        raise ServalError(f"Timeline not found: {name!r}", code="TIMELINE_NOT_FOUND")
    tl = proj.GetCurrentTimeline()
    if tl is None:
        raise ServalError("No current timeline open in project", code="NO_TIMELINE")
    return tl


def parse_fps(raw: Any, default: float = 24.0) -> float:
    if raw is None:
        return default
    try:
        val = float(str(raw).replace(" DF", "").strip())
        return val if val > 0 else default
    except ValueError:
        return default


def timeline_fps(tl: Any, proj: Any = None) -> float:
    for obj in (tl, proj):
        if obj is None:
            continue
        settings = safe(obj.GetSettings)
        raw = settings.get("timelineFrameRate") if isinstance(settings, dict) else None
        if raw is None:
            raw = safe(lambda o=obj: o.GetSetting("timelineFrameRate"))
        fps = parse_fps(raw, 0.0)
        if fps > 0:
            return fps
    return 24.0


def timeline_drop_frame(tl: Any, proj: Any = None) -> bool:
    for obj in (tl, proj):
        if obj is None:
            continue
        settings = safe(obj.GetSettings)
        raw = settings.get("timelineDropFrameTimecode") if isinstance(settings, dict) else None
        if raw is None:
            raw = safe(lambda o=obj: o.GetSetting("timelineDropFrameTimecode"))
        if raw is not None:
            return str(raw) == "1"
    return False


def is_timecode_syntax(raw: str) -> bool:
    parts = raw.strip().replace(";", ":").split(":")
    return len(parts) == 4 and all(p.isdigit() for p in parts)


def tc_to_frames(tc: str, fps: float, *, drop_frame: Optional[bool] = None) -> int:
    text = tc.strip()
    is_df = (";" in text) if drop_frame is None else bool(drop_frame or (";" in text))
    parts = text.replace(";", ":").split(":")
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        raise ServalError(f"Invalid timecode {tc!r}; expected HH:MM:SS:FF", code="INVALID_PARAMS")
    h, m, s, f = (int(p) for p in parts)
    nominal = int(round(fps)) if fps > 0 else 24
    if m > 59 or s > 59 or f >= nominal:
        raise ServalError(
            f"Timecode {tc!r} is out of range: minutes and seconds go up to 59, and frames up to {nominal - 1} at {nominal} fps",
            code="INVALID_PARAMS",
        )
    total_frames = ((h * 3600 + m * 60 + s) * nominal) + f
    if is_df and nominal in (30, 60):
        drop = 2 if nominal == 30 else 4
        total_minutes = h * 60 + m
        total_frames -= drop * (total_minutes - (total_minutes // 10))
    return total_frames


def tc_to_frames_or_none(tc: Any, fps: float, *, drop_frame: Optional[bool] = None) -> Optional[int]:
    if not tc or not isinstance(tc, str):
        return None
    try:
        return tc_to_frames(tc, fps, drop_frame=drop_frame)
    except ServalError:
        return None


def timeline_tc_to_frame(tl: Any, tc: str, fps: float, proj: Any = None) -> int:
    df = timeline_drop_frame(tl, proj) or (";" in tc)
    target = tc_to_frames(tc, fps, drop_frame=df)
    start_tc = safe(tl.GetStartTimecode)
    start_f = safe(tl.GetStartFrame)
    if isinstance(start_tc, str) and start_tc and start_f is not None:
        start_tc_f = tc_to_frames_or_none(start_tc, fps, drop_frame=df)
        if start_tc_f is not None:
            return int(start_f) + target - start_tc_f
    return target


def timeline_tc_to_offset(tl: Any, tc: str, fps: float, proj: Any = None) -> int:
    start_f = int(safe(tl.GetStartFrame, 0) or 0)
    return timeline_tc_to_frame(tl, tc, fps, proj) - start_f


def find_folder_by_path(mp: Any, folder_path: str, *, create: bool = False) -> Any:
    parts = [p for p in folder_path.strip("/").split("/") if p]
    root = live(mp.GetRootFolder, "MediaPool.GetRootFolder")
    if root is None:
        raise ServalError("Cannot access MediaPool root folder", code="WORKFLOW_ERROR")
    if not parts or (len(parts) == 1 and parts[0].lower() == "master"):
        return root
    if parts[0].lower() == "master":
        parts = parts[1:]

    cur = root
    for seg in parts:
        subs = subfolders(cur)
        match = next((s for s in subs if safe(s.GetName) == seg), None)
        if match is None:
            if not create:
                raise Unmet(f"MediaPool folder not found: {folder_path!r} (missing {seg!r})", code="FOLDER_NOT_FOUND", kind="folder")
            match = mp.AddSubFolder(cur, seg)
            if match is None:
                raise ServalError(f"Failed to create MediaPool folder {seg!r} under {folder_path!r}", code="WORKFLOW_ERROR")
        cur = match
    return cur


def track_label(track_type: str, track_index: int) -> str:
    return f"{track_type[0].upper()}{track_index}"


def item_track_label(item: Any) -> Optional[str]:
    kind = iter_values(safe(item.GetTrackTypeAndIndex))
    return track_label(str(kind[0]), int(kind[1])) if len(kind) == 2 else None


def track_count(tl: Any, track_type: str) -> int:
    return int(live(lambda: tl.GetTrackCount(track_type), "Timeline.GetTrackCount") or 0)


def track_items(tl: Any, track_type: str, track_index: int) -> List[Any]:
    return iter_values(live(lambda: tl.GetItemListInTrack(track_type, track_index), "Timeline.GetItemListInTrack"))


def iter_tracks(tl: Any, track_types: Sequence[str] = ALL_TRACK_TYPES) -> Iterator[Tuple[str, int, List[Any]]]:
    for tt in track_types:
        for ti in range(1, track_count(tl, tt) + 1):
            yield tt, ti, track_items(tl, tt, ti)


def timeline_items(tl: Any, track_types: Sequence[str] = ALL_TRACK_TYPES) -> List[Any]:
    return [it for _, _, items in iter_tracks(tl, track_types) for it in items]


def items_by_id(tl: Any, track_types: Sequence[str] = ALL_TRACK_TYPES) -> Dict[str, Any]:
    return {str(uid): it for it in timeline_items(tl, track_types) if (uid := safe(it.GetUniqueId))}


# Resolve's AppendToTimeline always writes to the CURRENT timeline.
@contextlib.contextmanager
def as_current_timeline(proj: Any, tl: Any) -> Iterator[None]:
    prev = safe(proj.GetCurrentTimeline)
    switched = prev is None or obj_key(tl) != obj_key(prev)
    if switched and not proj.SetCurrentTimeline(tl):
        raise ServalError(
            f"Failed to switch current timeline to {safe(tl.GetName)!r}",
            code="TIMELINE_SWITCH_FAILED",
            retryable=True,
        )
    try:
        yield
    finally:
        if switched and prev is not None:
            safe(lambda: proj.SetCurrentTimeline(prev))


_TRACK_LETTERS = {"V": "video", "A": "audio", "S": "subtitle"}


@contextlib.contextmanager
def page_guard(resolve: Any, required_page: Optional[str]) -> Iterator[bool]:
    if not required_page:
        yield False
        return
    want = str(required_page).strip().lower()
    prev = live(resolve.GetCurrentPage, "Resolve.GetCurrentPage")
    prev_lc = str(prev).strip().lower() if prev else ""
    switched = False
    if want and prev_lc != want:
        switched = bool(live(lambda: resolve.OpenPage(want), "Resolve.OpenPage"))
        if not switched:
            raise ServalError(
                f"Failed to switch Resolve page to {want!r} (current page: {prev_lc or 'unknown'})",
                code="PAGE_SWITCH_FAILED",
                fix="Verify page name (media, cut, edit, fusion, color, fairlight, deliver) and ensure no modal dialog is blocking Resolve.",
                retryable=True,
            )
    try:
        yield switched
    finally:
        if switched and prev_lc:
            safe(lambda: resolve.OpenPage(prev_lc))


def parse_track_label(label: str) -> Optional[Tuple[str, int]]:
    upper = label.upper()
    if len(upper) >= 2 and upper[0] in _TRACK_LETTERS and upper[1:].isdigit():
        return _TRACK_LETTERS[upper[0]], int(upper[1:])
    return None


def _parse_string_selector(selector: str) -> Any:
    track_part, sep, idx_part = selector.partition(":")
    track = parse_track_label(track_part) if sep else None
    if track and idx_part and (idx_part.isdigit() or (idx_part[0] == "-" and idx_part[1:].isdigit())):
        return {"trackType": track[0], "trackIndex": track[1], "index": int(idx_part)}
    return {"name": selector}


def selects_by_name(target: Any) -> bool:
    if isinstance(target, str) and target not in ("playhead", "selected", "all"):
        target = _parse_string_selector(target)
    return isinstance(target, dict) and "name" in target


def _no_clip(message: str, target: Any = None) -> Unmet:
    return Unmet(message, code="TARGET_NOT_FOUND", kind="clip", target=target)


def _pick_index(items: List[Any], index: Any, out_of_range: str) -> List[Any]:
    try:
        idx = whole(index)
    except (TypeError, ValueError, OverflowError):
        raise ServalError(f"Target 'index' must be an integer, got {index!r}", code="INVALID_PARAMS") from None
    if idx < 0:
        idx += len(items)
    if idx < 0 or idx >= len(items):
        raise _no_clip(out_of_range)
    return [items[idx]]


def resolve_target_items(tl: Any, target: Any) -> List[Any]:
    if target is None or target == "playhead":
        require_known_playhead()
        cur = live(tl.GetCurrentVideoItem, "Timeline.GetCurrentVideoItem")
        if cur is None:
            raise _no_clip("No video item at playhead")
        return [cur]

    if target == "selected":
        items = iter_values(live(tl.GetSelectedClips, "Timeline.GetSelectedClips"))
        if not items:
            raise _no_clip("No timeline items selected")
        return items

    if target == "all":
        items = timeline_items(tl)
        if not items:
            raise _no_clip("Timeline has no items")
        return items

    if isinstance(target, str):
        target = _parse_string_selector(target)

    if not isinstance(target, dict):
        raise ServalError(f"Unsupported target selector: {target!r}", code="INVALID_PARAMS")

    track_type = target.get("trackType")
    track_index = target.get("trackIndex")
    track_spec = target.get("track")
    if isinstance(track_spec, str) and track_spec:
        track_type, track_index = parse_track_label(track_spec) or (track_spec.lower(), track_index)
    if track_type and track_type not in ALL_TRACK_TYPES:
        raise ServalError(
            f"Unsupported trackType {track_type!r}",
            code="INVALID_PARAMS",
            fix=f"Use one of {', '.join(ALL_TRACK_TYPES)}.",
        )
    if track_index is not None:
        try:
            track_index = whole(track_index)
        except (TypeError, ValueError, OverflowError):
            track_index = 0
        if not 0 < track_index < 2**31:
            raise ServalError(f"Invalid trackIndex {target.get('trackIndex', track_spec)!r}", code="INVALID_PARAMS", fix="Use a 1-based track number.")

    if track_type and track_index is not None:
        items = track_items(tl, track_type, track_index)
        if target.get("index") is not None:
            return _pick_index(
                items,
                target["index"],
                f"Clip index {target['index']} out of range on {track_type} {track_index} (len={len(items)})",
            )
        if "name" not in target and "id" not in target and "ids" not in target:
            if not items:
                raise _no_clip(f"No items on {track_type} track {track_index}")
            return items
    else:
        items = timeline_items(tl, [track_type] if track_type else ALL_TRACK_TYPES)

    if "id" in target:
        want = str(target["id"])
        matched = [it for it in items if safe(it.GetUniqueId) == want]
        if not matched:
            raise _no_clip(f"No timeline item with id={want!r}", target)
        return matched

    if "ids" in target:
        if not isinstance(target["ids"], list):
            raise ServalError(
                f"Target 'ids' must be a list, got {target['ids']!r}",
                code="INVALID_PARAMS",
                fix='Pass a list, e.g. {"ids": ["v1-0"]}.',
            )
        wants = {str(x) for x in target["ids"]}
        matched = [it for it in items if safe(it.GetUniqueId) in wants]
        missing = wants - {safe(it.GetUniqueId) for it in matched}
        if not matched or missing:
            raise _no_clip(f"No timeline items matched ids={sorted(missing)}", target)
        return matched

    if "name" in target:
        needle = str(target["name"])
        if not needle.strip():
            raise ServalError("Target name must not be blank", code="INVALID_PARAMS", fix='Pass a clip name, e.g. {"name": "A001"}.')
        exact = [it for it in items if safe(it.GetName) == needle]
        matched = exact or [it for it in items if needle.lower() in str(safe(it.GetName, "")).lower()]
        if not matched:
            raise _no_clip(f"No timeline item matching name={needle!r}")
        if target.get("index") is not None:
            return _pick_index(
                matched,
                target["index"],
                f"Matched clip index {target['index']} out of range (len={len(matched)})",
            )
        return matched

    raise ServalError(f"Incomplete target selector: {target!r}", code="INVALID_PARAMS")
