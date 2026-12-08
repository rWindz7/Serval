"""Pre-built DaVinci Resolve 21.2+ batch operations for Serval daemon.

Designed for low-roundtrip Agent execution:
  - `inspect`: one-shot compact snapshot of project, timeline, tracks, clips, playhead.
  - `run_batch`: executes an ordered list of declarative 21.2 native ops in one IPC turn.
  - `export_frame` / `export_thumbnails`: Resolve 21.2 native ExportFrame / ExportThumbnails.
  - `exec_script`: zero-cold-start persistent Python escape hatch.
"""

from __future__ import annotations

import collections
import contextlib
import difflib
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

import workflows


AUDIT_ROTATE_BYTES = 10 * 1024 * 1024  # 10 MiB
_SNAPSHOT_COUNTER = itertools.count(1)
_SNAPSHOT_LOCK = threading.Lock()


class OpError(RuntimeError):
    """Structured operation failure with diagnostic code, fix hint, and retryable flag."""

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


class StaleHandleError(OpError):
    """Raised when the cached DaVinci Resolve proxy is dead or disconnected."""

    def __init__(self, message: str, *, fix: Optional[str] = None) -> None:
        super().__init__(
            message,
            code="CONNECTION_LOST",
            fix=fix or "Verify DaVinci Resolve is running and re-run `serval inspect`.",
            retryable=True,
        )


class ExecTimeoutError(OpError):
    """Raised when an embedded `exec` operation times out and requires daemon recycle."""

    def __init__(
        self,
        message: str,
        *,
        fix: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(
            message,
            code="TIMEOUT",
            fix=fix or "Daemon will recycle automatically on next call; check Resolve for modal dialogs.",
            retryable=True,
            details=details,
        )


KNOWN_OPS: Tuple[str, ...] = (
    # Workflows
    "conform_audit", "add_take_conform", "finalize_takes", "replace_clip_safe",
    "batch_append", "batch_move_clips", "export_timeline", "batch_render_ranges",
    "set_color_space_batch", "rename_bin", "decompose_compound",
    # App / Project / Timeline
    "open_page", "save_project", "load_project", "set_timeline", "create_timeline",
    "duplicate_timeline", "set_timecode", "import_timeline",
    # Media Pool
    "import_media", "create_bin", "append_clips",
    # Edit
    "add_track", "delete_track", "set_track_name", "set_track_enabled",
    "set_track_locked", "delete_clips", "delete_gaps", "trim", "move",
    "move_items", "set_speed", "set_fades", "add_transition", "add_effect",
    "set_properties", "set_enabled", "set_clip_color", "rename", "add_marker",
    "delete_marker", "ripple_silence", "normalize_audio", "insert_title",
    "insert_fusion_title", "insert_generator", "detect_scene_cuts",
    "create_subtitles",
    # Color
    "set_lut", "set_cdl", "apply_drx", "apply_auto_color", "set_node_enabled",
    "set_node_label", "reset_grades", "validate_dctl",
    # Deliver & Escape
    "load_render_preset", "set_render_settings", "add_render_job",
    "start_render", "stop_render", "export_frame", "export_thumbnails", "exec",
)
_KNOWN_OPS_SET = frozenset(KNOWN_OPS)


def _require(
    spec: Dict[str, Any],
    key: str,
    expected_type: Any = None,
    *,
    non_empty_str: bool = False,
    fix: Optional[str] = None,
) -> Any:
    """Validate that `spec[key]` exists, is not None, and matches `expected_type`."""
    if key not in spec or spec[key] is None:
        raise OpError(
            f"Missing required parameter {key!r}",
            code="INVALID_PARAMS",
            fix=fix or f"Provide parameter {key!r} in the operation object.",
        )
    val = spec[key]
    if non_empty_str:
        if not isinstance(val, str) or not val.strip():
            raise OpError(
                f"Parameter {key!r} must be a non-empty string",
                code="INVALID_PARAMS",
                fix=fix or f"Provide a non-empty string for {key!r}.",
            )
        return val
    if expected_type is not None:
        # Guard against Python's bool being a subclass of int
        if expected_type is int or (isinstance(expected_type, tuple) and int in expected_type and bool not in expected_type):
            if isinstance(val, bool):
                raise OpError(
                    f"Parameter {key!r} must be numeric, not bool",
                    code="INVALID_PARAMS",
                    fix=fix,
                )
        if not isinstance(val, expected_type):
            raise OpError(
                f"Parameter {key!r} has invalid type {type(val).__name__}",
                code="INVALID_PARAMS",
                fix=fix,
            )
    return val


@contextlib.contextmanager
def _page_guard(resolve: Any, required_page: Optional[str]) -> Iterator[bool]:
    """Switch Resolve to `required_page` if needed and restore the previous page afterwards."""
    if not required_page:
        yield False
        return
    want = str(required_page).strip().lower()
    prev = _safe(resolve.GetCurrentPage)
    prev_lc = str(prev).strip().lower() if prev else ""
    switched = False
    if want and prev_lc != want:
        switched = bool(_safe(lambda: resolve.OpenPage(want), False))
        if not switched:
            raise OpError(
                f"Failed to switch Resolve page to {want!r} (current page: {prev_lc or 'unknown'})",
                code="PAGE_SWITCH_FAILED",
                fix="Verify page name (media, cut, edit, fusion, color, fairlight, deliver) and ensure no modal dialog is blocking Resolve.",
                retryable=True,
            )
    try:
        yield switched
    finally:
        if switched and prev_lc:
            _safe(lambda: resolve.OpenPage(prev_lc))


def _repair_op_spec(op: str, raw_spec: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Repair common near-miss parameter aliases and report each rewrite."""
    spec = dict(raw_spec)
    repairs: List[str] = []

    if "dryRun" not in spec and "dry_run" in spec:
        spec["dryRun"] = spec.pop("dry_run")
        repairs.append("dry_run->dryRun")

    if op in ("set_lut", "set_cdl", "set_node_enabled", "set_node_label"):
        if "node" not in spec and "nodeIndex" in spec:
            spec["node"] = spec.pop("nodeIndex")
            repairs.append("nodeIndex->node")
        if "node" not in spec and "NodeIndex" in spec:
            spec["node"] = spec.pop("NodeIndex")
            repairs.append("NodeIndex->node")

    if op == "set_cdl":
        cdl_raw = spec.get("cdl")
        cdl_map: Dict[str, Any] = dict(cdl_raw) if isinstance(cdl_raw, dict) else {}
        cdl_key_aliases = (
            ("slope", "Slope"),
            ("offset", "Offset"),
            ("power", "Power"),
            ("saturation", "Saturation"),
            ("nodeIndex", "NodeIndex"),
            ("node", "NodeIndex"),
        )
        # Normalize inner lowercase keys inside an existing `cdl` dict
        if isinstance(cdl_raw, dict):
            for src_k, dst_k in cdl_key_aliases:
                if src_k in cdl_map and dst_k not in cdl_map:
                    cdl_map[dst_k] = cdl_map.pop(src_k)
                    repairs.append(f"cdl.{src_k}->cdl.{dst_k}")
        # Hoist top-level CDL keys into `cdl` dict
        for src_k, dst_k in (
            ("slope", "Slope"),
            ("Slope", "Slope"),
            ("offset", "Offset"),
            ("Offset", "Offset"),
            ("power", "Power"),
            ("Power", "Power"),
            ("saturation", "Saturation"),
            ("Saturation", "Saturation"),
        ):
            if src_k in spec:
                if dst_k not in cdl_map:
                    cdl_map[dst_k] = spec.pop(src_k)
                else:
                    spec.pop(src_k)
                repairs.append(f"{src_k}->cdl.{dst_k}")
        if cdl_map:
            # Resolve 21.2.1 types CDL.Saturation as float
            if "Saturation" in cdl_map and not isinstance(cdl_map["Saturation"], (float, bool)):
                try:
                    cdl_map["Saturation"] = float(cdl_map["Saturation"])
                    repairs.append("cdl.Saturation->float")
                except (TypeError, ValueError):
                    pass
            spec["cdl"] = cdl_map

    if op == "set_lut":
        if "path" not in spec and "lutPath" in spec:
            spec["path"] = spec.pop("lutPath")
            repairs.append("lutPath->path")
        elif "path" not in spec and "lut" in spec:
            spec["path"] = spec.pop("lut")
            repairs.append("lut->path")

    if op == "apply_drx" and "path" not in spec and "drxPath" in spec:
        spec["path"] = spec.pop("drxPath")
        repairs.append("drxPath->path")

    if op == "trim":
        if "start" not in spec and "startFrame" in spec:
            spec["start"] = spec.pop("startFrame")
            repairs.append("startFrame->start")
        if "end" not in spec and "endFrame" in spec:
            spec["end"] = spec.pop("endFrame")
            repairs.append("endFrame->end")

    if op == "set_timecode" and "tc" not in spec and "timecode" in spec:
        spec["tc"] = spec.pop("timecode")
        repairs.append("timecode->tc")

    if op in ("add_marker", "delete_marker") and "frame" not in spec and "frameId" in spec:
        spec["frame"] = spec.pop("frameId")
        repairs.append("frameId->frame")

    if op == "rename_bin" and "path" not in spec and "folderPath" in spec:
        spec["path"] = spec.pop("folderPath")
        repairs.append("folderPath->path")

    if op == "add_effect" and "id" not in spec and "effectId" in spec:
        spec["id"] = spec.pop("effectId")
        repairs.append("effectId->id")

    if op == "set_fades":
        if "fadeIn" not in spec and "fade_in" in spec:
            spec["fadeIn"] = spec.pop("fade_in")
            repairs.append("fade_in->fadeIn")
        if "fadeOut" not in spec and "fade_out" in spec:
            spec["fadeOut"] = spec.pop("fade_out")
            repairs.append("fade_out->fadeOut")

    if op == "add_transition" and "type" not in spec and "transitionType" in spec:
        spec["type"] = spec.pop("transitionType")
        repairs.append("transitionType->type")

    return spec, repairs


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


def _append_audit_log(entry: Dict[str, Any]) -> None:
    path = _audit_log_path()
    if not path:
        return
    lock_fd: Optional[int] = None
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
        try:
            if os.path.isfile(path) and os.path.getsize(path) >= AUDIT_ROTATE_BYTES:
                os.replace(path, f"{path}.1")
        except OSError:
            pass
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            _write_all(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError):
        pass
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


# ── Helpers ──────────────────────────────────────────────────────────────────


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    try:
        return fn()
    except Exception:
        return default


def _subfolders(folder: Any) -> List[Any]:
    subs = _safe(lambda: folder.GetSubFolderList())
    if subs is None:
        subs = _safe(lambda: folder.GetSubFolders())
    return workflows._iter_values(subs)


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
        raise OpError("No current project open in DaVinci Resolve", code="NO_PROJECT")
    return proj


def _get_timeline(resolve: Any, name: Optional[str] = None) -> Any:
    proj = _get_project(resolve)
    if name:
        count = int(proj.GetTimelineCount() or 0)
        for i in range(1, count + 1):
            tl = proj.GetTimelineByIndex(i)
            if tl is not None and _safe(tl.GetName) == name:
                return tl
        raise OpError(f"Timeline not found: {name!r}", code="TIMELINE_NOT_FOUND")
    tl = proj.GetCurrentTimeline()
    if tl is None:
        raise OpError("No current timeline open in project", code="NO_TIMELINE")
    return tl


def _timeline_fps(tl: Any, proj: Any = None) -> float:
    for obj in (tl, proj):
        if obj is None:
            continue
        raw = _safe(lambda o=obj: o.GetSetting("timelineFrameRate"))
        if raw is None:
            settings = _safe(obj.GetSettings)
            if isinstance(settings, dict):
                raw = settings.get("timelineFrameRate")
        if raw is not None:
            try:
                val = float(str(raw).replace(" DF", "").strip())
                if val > 0:
                    return val
            except ValueError:
                pass
    return 24.0


def _tc_to_frames(tc: str, fps: float) -> int:
    is_df = ";" in tc
    parts = tc.replace(";", ":").split(":")
    if len(parts) != 4:
        raise OpError(f"Invalid timecode {tc!r}; expected HH:MM:SS:FF", code="INVALID_PARAMS")
    try:
        h, m, s, f = (int(p) for p in parts)
    except ValueError as exc:
        raise OpError(f"Invalid timecode {tc!r}; expected numeric HH:MM:SS:FF", code="INVALID_PARAMS") from exc
    nominal = int(round(fps)) if fps > 0 else 24
    total_frames = ((h * 3600 + m * 60 + s) * nominal) + f
    if is_df and nominal in (30, 60):
        drop = 2 if nominal == 30 else 4
        total_minutes = h * 60 + m
        total_frames -= drop * (total_minutes - (total_minutes // 10))
    return total_frames


def _clip_summary(
    item: Any,
    track_type: str,
    track_index: int,
    idx: int,
    *,
    rich: bool = False,
) -> Dict[str, Any]:
    start = _safe(item.GetStart)
    end = _safe(item.GetEnd)
    dur = _safe(item.GetDuration)
    itype = _safe(item.GetType)
    summary: Dict[str, Any] = {
        "index": idx,
        "id": _safe(item.GetUniqueId),
        "name": _safe(item.GetName),
        "type": itype,
        "track": f"{track_type[0].upper()}{track_index}",
        "trackType": track_type,
        "trackIndex": track_index,
        "start": start,
        "end": end,
        "duration": dur,
        "enabled": _safe(item.GetClipEnabled),
        "color": _safe(item.GetClipColor) or "",
    }
    if rich and itype != "transition":
        mpi = _safe(item.GetMediaPoolItem)
        summary["mpiType"] = _safe(lambda: mpi.GetClipProperty("Type")) if mpi is not None else ""
        summary["compositeMode"] = _safe(lambda: item.GetProperty("CompositeMode"))
        summary["opacity"] = _safe(lambda: item.GetProperty("Opacity"))
        summary["fusionCount"] = int(_safe(item.GetFusionCompCount, 0) or 0) if hasattr(item, "GetFusionCompCount") else 0
        summary["linkedCount"] = len(workflows._iter_values(_safe(item.GetLinkedItems))) if hasattr(item, "GetLinkedItems") else 0
    return summary


def _find_media_pool_items(mp: Any, names: Optional[List[str]] = None, ids: Optional[List[str]] = None) -> List[Any]:
    wanted_names = set(names or [])
    wanted_ids = set(ids or [])
    found: List[Any] = []

    def walk(folder: Any) -> None:
        if folder is None:
            return
        for clip in workflows._iter_values(_safe(folder.GetClipList)):
            cname = _safe(clip.GetName)
            cid = _safe(clip.GetUniqueId)
            if (wanted_names and cname in wanted_names) or (wanted_ids and cid in wanted_ids):
                found.append(clip)
        for sub in _subfolders(folder):
            walk(sub)

    walk(mp.GetRootFolder())
    return found


def _resolve_target_items(tl: Any, target: Any) -> List[Any]:
    """Resolve a target selector into one or more TimelineItem handles.

    Supported selectors:
      - None / "playhead": item under playhead (`GetCurrentVideoItem`)
      - "selected": currently selected timeline items (`GetSelectedClips`)
      - "all": all video + audio items on timeline
      - {"track": "video"|"audio"|"subtitle", "trackIndex": 1, "index": 0}
      - {"track": "V1"|"A1", "index": 0} (omit index for all items on that track)
      - {"id": "<uniqueId>"} or {"ids": [...]}
      - {"name": "<exact or substring>", "track": ...}
    """
    if target is None or target == "playhead":
        cur = _safe(tl.GetCurrentVideoItem)
        if cur is None:
            raise OpError("No video item at playhead", code="TARGET_NOT_FOUND")
        return [cur]

    if target == "selected":
        items = workflows._iter_values(_safe(tl.GetSelectedClips))
        if not items:
            raise OpError("No timeline items selected", code="TARGET_NOT_FOUND")
        return items

    if target == "all":
        out: List[Any] = []
        for tt in ("video", "audio", "subtitle"):
            for ti in range(1, int(_safe(lambda t=tt: tl.GetTrackCount(t), 0) or 0) + 1):
                out.extend(workflows._iter_values(_safe(lambda t=tt, i=ti: tl.GetItemListInTrack(t, i))))
        if not out:
            raise OpError("Timeline has no items", code="TARGET_NOT_FOUND")
        return out

    if isinstance(target, str):
        # Shorthand "V1:0" or "V1:-1" vs clip names containing ":" (e.g. "VFX: Shot 01")
        if ":" in target:
            track_part, idx_part = target.split(":", 1)
            if (
                len(track_part) >= 2
                and track_part[0].upper() in ("V", "A", "S")
                and track_part[1:].isdigit()
                and idx_part
                and (idx_part.isdigit() or (idx_part[0] == "-" and idx_part[1:].isdigit()))
            ):
                target = {"track": track_part, "index": int(idx_part)}
            else:
                target = {"name": target}
        else:
            target = {"name": target}

    if not isinstance(target, dict):
        raise OpError(f"Unsupported target selector: {target!r}", code="INVALID_PARAMS")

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
        items = workflows._iter_values(_safe(lambda: tl.GetItemListInTrack(track_type, int(track_index))))
        if "index" in target and target["index"] is not None:
            idx = int(target["index"])
            if idx < 0:
                idx += len(items)
            if idx < 0 or idx >= len(items):
                raise OpError(
                    f"Clip index {target['index']} out of range on {track_type} {track_index} (len={len(items)})",
                    code="TARGET_NOT_FOUND",
                )
            return [items[idx]]
        if "name" not in target and "id" not in target and "ids" not in target:
            if not items:
                raise OpError(f"No items on {track_type} track {track_index}", code="TARGET_NOT_FOUND")
            return items
    else:
        track_types = [track_type] if track_type else ["video", "audio", "subtitle"]
        items = []
        for tt in track_types:
            count = int(_safe(lambda t=tt: tl.GetTrackCount(t), 0) or 0)
            for ti in range(1, count + 1):
                items.extend(workflows._iter_values(_safe(lambda t=tt, i=ti: tl.GetItemListInTrack(t, i))))

    if "id" in target:
        want = str(target["id"])
        matched = [it for it in items if _safe(it.GetUniqueId) == want]
        if not matched:
            raise OpError(f"No timeline item with id={want!r}", code="TARGET_NOT_FOUND")
        return matched

    if "ids" in target:
        wants = {str(x) for x in target["ids"]}
        matched = [it for it in items if _safe(it.GetUniqueId) in wants]
        if not matched:
            raise OpError(f"No timeline items matched ids={sorted(wants)}", code="TARGET_NOT_FOUND")
        return matched

    if "name" in target:
        needle = str(target["name"])
        exact = [it for it in items if _safe(it.GetName) == needle]
        matched = exact or [it for it in items if needle.lower() in str(_safe(it.GetName, "")).lower()]
        if not matched:
            raise OpError(f"No timeline item matching name={needle!r}", code="TARGET_NOT_FOUND")
        if "index" in target and target["index"] is not None:
            idx = int(target["index"])
            if idx < 0:
                idx += len(matched)
            if idx < 0 or idx >= len(matched):
                raise OpError(
                    f"Matched clip index {target['index']} out of range (len={len(matched)})",
                    code="TARGET_NOT_FOUND",
                )
            return [matched[idx]]
        return matched

    raise OpError(f"Incomplete target selector: {target!r}", code="INVALID_PARAMS")


# ── Top-level commands ───────────────────────────────────────────────────────


def _current_library(pm: Any) -> Any:
    if pm is None:
        return None
    lib = _safe(lambda: pm.GetCurrentProjectLibrary())
    if lib is not None:
        return lib
    return _safe(lambda: pm.GetCurrentDatabase())


def cmd_status(resolve: Any) -> Dict[str, Any]:
    # Probe core RPCs directly (without `_safe`) so stale/dead Resolve handles trigger reconnect.
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("Resolve handle returned None for GetProjectManager() (stale or disconnected)")
    version = resolve.GetVersionString()
    if version is None:
        raise StaleHandleError("Resolve handle returned None for GetVersionString() (stale or disconnected)")
    proj = _safe(pm.GetCurrentProject)
    tl = _safe(proj.GetCurrentTimeline) if proj else None
    return {
        "connected": True,
        "product": _safe(resolve.GetProductName),
        "version": version,
        "page": _safe(resolve.GetCurrentPage),
        "library": _current_library(pm),
        "project": _safe(proj.GetName) if proj else None,
        "timeline": _safe(tl.GetName) if tl else None,
        "timecode": _safe(tl.GetCurrentTimecode) if tl else None,
        "rendering": bool(_safe(proj.IsRenderingInProgress, False)) if proj else False,
    }


def cmd_inspect(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    """One-shot compact workspace summary (replaces 6-10 sequential MCP calls)."""
    window = args.get("window")  # seconds around playhead; None = all (capped by max_clips)
    all_clips = bool(args.get("all_clips", False))
    max_clips = 0 if all_clips else int(args.get("max_clips", 80))
    rich = bool(args.get("rich", False))
    include_media = bool(args.get("media", False))
    include_markers = bool(args.get("markers", False))
    include_render = bool(args.get("render", False))
    timeline_name = args.get("timeline")

    # Probe core RPCs directly (without `_safe`) so stale/dead Resolve handles trigger reconnect.
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("Resolve handle returned None for GetProjectManager() (stale or disconnected)")
    version = resolve.GetVersionString()
    if version is None:
        raise StaleHandleError("Resolve handle returned None for GetVersionString() (stale or disconnected)")

    proj = _safe(pm.GetCurrentProject)
    out: Dict[str, Any] = {
        "product": _safe(resolve.GetProductName),
        "version": version,
        "page": _safe(resolve.GetCurrentPage),
        "library": _current_library(pm),
        "project": None,
        "timeline": None,
    }
    if proj is None:
        return out

    tl_count = int(_safe(proj.GetTimelineCount, 0) or 0)
    timelines = []
    for i in range(1, min(tl_count, 50) + 1):
        t = _safe(lambda idx=i: proj.GetTimelineByIndex(idx))
        if t is not None:
            timelines.append(_safe(t.GetName))

    out["project"] = {
        "name": _safe(proj.GetName),
        "timelineCount": tl_count,
        "timelines": timelines,
        "rendering": bool(_safe(proj.IsRenderingInProgress, False)),
    }

    tl = _get_timeline(resolve, str(timeline_name)) if timeline_name else _safe(proj.GetCurrentTimeline)
    if tl is not None:
        fps = _timeline_fps(tl, proj)
        tc = _safe(tl.GetCurrentTimecode)
        start_f = _safe(tl.GetStartFrame)
        end_f = _safe(tl.GetEndFrame)
        playhead_f = _safe(lambda: _tc_to_frames(tc, fps)) if tc else None

        tracks_info: Dict[str, int] = {}
        track_details: Dict[str, List[Dict[str, Any]]] = {}
        clips: List[Dict[str, Any]] = []
        total_clips = 0
        truncated = False
        win_frames = int(float(window) * fps) if window is not None else None

        for tt in ("video", "audio", "subtitle"):
            tcount = int(_safe(lambda t=tt: tl.GetTrackCount(t), 0) or 0)
            tracks_info[tt] = tcount
            td_list: List[Dict[str, Any]] = []
            for ti in range(1, tcount + 1):
                items = workflows._iter_values(_safe(lambda t=tt, idx=ti: tl.GetItemListInTrack(t, idx)))
                total_clips += len(items)
                t_trans = 0
                t_clips = 0
                for c_idx, item in enumerate(items):
                    if _safe(item.GetType) == "transition":
                        t_trans += 1
                    else:
                        t_clips += 1
                    s_f = _safe(item.GetStart)
                    e_f = _safe(item.GetEnd)
                    if win_frames is not None and playhead_f is not None and s_f is not None and e_f is not None:
                        if e_f < playhead_f - win_frames or s_f > playhead_f + win_frames:
                            continue
                    if max_clips > 0 and len(clips) >= max_clips:
                        truncated = True
                        continue
                    clips.append(_clip_summary(item, tt, ti, c_idx, rich=rich))
                td_entry: Dict[str, Any] = {
                    "index": ti,
                    "track": f"{tt[0].upper()}{ti}",
                    "name": _safe(lambda t=tt, idx=ti: tl.GetTrackName(t, idx)),
                    "enabled": _safe(lambda t=tt, idx=ti: tl.GetIsTrackEnabled(t, idx)),
                    "locked": _safe(lambda t=tt, idx=ti: tl.GetIsTrackLocked(t, idx)),
                    "clips": t_clips,
                    "transitions": t_trans,
                }
                if tt == "audio":
                    td_entry["subType"] = _safe(lambda idx=ti: tl.GetTrackSubType("audio", idx))
                td_list.append(td_entry)
            track_details[tt] = td_list

        cur_item = _safe(tl.GetCurrentVideoItem)
        sel_items = workflows._iter_values(_safe(tl.GetSelectedClips))

        tl_data: Dict[str, Any] = {
            "name": _safe(tl.GetName),
            "fps": fps,
            "startFrame": start_f,
            "endFrame": end_f,
            "timecode": tc,
            "playheadFrame": playhead_f,
            "tracks": tracks_info,
            "trackDetails": track_details,
            "totalClips": total_clips,
            "clips": clips,
            "clipsTruncated": truncated,
            "playheadItem": _safe(cur_item.GetName) if cur_item else None,
            "selectedIds": [_safe(s.GetUniqueId) for s in sel_items],
        }
        if include_markers:
            tl_data["markers"] = _safe(tl.GetMarkers) or {}
        out["timeline"] = tl_data

    if include_media:
        mp = _safe(proj.GetMediaPool)
        if mp is not None:
            folders: List[Dict[str, Any]] = []

            def walk(folder: Any, path: str) -> None:
                if folder is None or len(folders) >= 40:
                    return
                fclips = workflows._iter_values(_safe(folder.GetClipList))
                folders.append({
                    "path": path,
                    "clipCount": len(fclips),
                    "clips": [
                        {
                            "name": _safe(c.GetName),
                            "id": _safe(c.GetUniqueId),
                            "type": _safe(lambda x=c: x.GetClipProperty("Type")),
                            "duration": _safe(lambda x=c: x.GetClipProperty("Duration")),
                            "fps": _safe(lambda x=c: x.GetClipProperty("FPS")),
                        }
                        for c in fclips[:40]
                    ],
                })
                for sub in _subfolders(folder):
                    walk(sub, f"{path}/{_safe(sub.GetName, '?')}")

            walk(_safe(mp.GetRootFolder), "Master")
            out["mediaPool"] = folders

    if include_render:
        out["renderJobs"] = _safe(proj.GetRenderJobList) or []

    return out


def cmd_frame(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    """Export a single frame via Resolve 21.2 native ExportFrame (works on any page)."""
    out_path = args.get("out")
    if not out_path:
        raise OpError("Missing required 'out' file path")
    out_path = os.path.abspath(os.path.expanduser(str(out_path)))
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    tl = _get_timeline(resolve, args.get("timeline"))
    proj = _get_project(resolve)
    fps = _timeline_fps(tl, proj)

    if args.get("offset") is not None:
        frame_offset = int(args["offset"])
    elif args.get("tc"):
        start_f = int(_safe(tl.GetStartFrame, 0) or 0)
        frame_offset = max(0, _tc_to_frames(str(args["tc"]), fps) - start_f)
    else:
        start_f = int(_safe(tl.GetStartFrame, 0) or 0)
        tc = _safe(tl.GetCurrentTimecode)
        frame_offset = max(0, _tc_to_frames(tc, fps) - start_f) if tc else 0

    opts: Dict[str, Any] = {
        "outputType": "file",
        "filePath": out_path,
    }
    if args.get("max_dim"):
        opts["maxDimension"] = int(args["max_dim"])
    if args.get("quality"):
        opts["quality"] = int(args["quality"])
    roi = args.get("roi")
    if isinstance(roi, (list, tuple)) and len(roi) == 4:
        opts["roiX"] = float(roi[0])
        opts["roiY"] = float(roi[1])
        opts["roiWidth"] = float(roi[2])
        opts["roiHeight"] = float(roi[3])

    target = args.get("target")
    if target is not None:
        item = _resolve_target_items(tl, target)[0]
        res = item.ExportFrame(frame_offset, opts)
    else:
        res = tl.ExportFrame(frame_offset, opts)

    if not isinstance(res, dict) or not res.get("success"):
        err = res.get("error") if isinstance(res, dict) else f"ExportFrame returned {res!r}"
        raise OpError(f"ExportFrame failed: {err}")

    return {
        "path": out_path,
        "frameOffset": frame_offset,
        "width": res.get("width"),
        "height": res.get("height"),
    }


def _parse_psnr_value(raw: str) -> Any:
    s = raw.strip().lower()
    if s == "inf":
        return "inf"
    try:
        return round(float(s), 2)
    except ValueError:
        return raw


def _compare_frame_files(path_a: str, path_b: str, ffmpeg_bin: Optional[str]) -> Dict[str, Any]:
    with open(path_a, "rb") as fa:
        bytes_a = fa.read()
    with open(path_b, "rb") as fb:
        bytes_b = fb.read()
    if bytes_a == bytes_b:
        return {
            "bitExact": True,
            "identical": True,
            "method": "sha256",
            "psnrAvg": "inf",
            "psnrY": "inf",
            "psnrU": "inf",
            "psnrV": "inf",
        }
    if ffmpeg_bin:
        try:
            proc = subprocess.run(
                [ffmpeg_bin, "-hide_banner", "-i", path_a, "-i", path_b, "-lavfi", "psnr", "-f", "null", "-"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            m = re.search(
                r"PSNR\s+y:(\S+)\s+u:(\S+)\s+v:(\S+)\s+average:(\S+)",
                proc.stderr,
            )
            if m:
                py, pu, pv, pavg = (_parse_psnr_value(g) for g in m.groups())
                identical = pavg == "inf" or (isinstance(pavg, (int, float)) and pavg >= 50.0)
                return {
                    "bitExact": pavg == "inf",
                    "identical": identical,
                    "method": "ffmpeg_psnr",
                    "psnrAvg": pavg,
                    "psnrY": py,
                    "psnrU": pu,
                    "psnrV": pv,
                }
        except (OSError, subprocess.SubprocessError):
            pass
    return {
        "bitExact": False,
        "identical": False,
        "method": "sha256",
        "sha256A": hashlib.sha256(bytes_a).hexdigest()[:16],
        "sha256B": hashlib.sha256(bytes_b).hexdigest()[:16],
    }


def cmd_diff(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    """Compare two timelines frame-by-frame via ExportFrame + PSNR, restoring active timeline."""
    name_a = args.get("a")
    if not isinstance(name_a, str) or not name_a.strip():
        raise OpError("diff requires non-empty timeline name 'a'", code="INVALID_PARAMS")
    frames_raw = args.get("frames")
    if not isinstance(frames_raw, list) or not frames_raw:
        raise OpError("diff requires non-empty 'frames' list of integer frame offsets", code="INVALID_PARAMS")
    frames: List[int] = []
    for f in frames_raw:
        if isinstance(f, bool) or not isinstance(f, int) or f < 0:
            raise OpError(f"Invalid frame offset in diff: {f!r}", code="INVALID_PARAMS")
        frames.append(int(f))

    proj = _get_project(resolve)
    orig_tl = _safe(proj.GetCurrentTimeline)
    tl_a = _get_timeline(resolve, name_a.strip())
    name_b = args.get("b")
    if isinstance(name_b, str) and name_b.strip():
        tl_b = _get_timeline(resolve, name_b.strip())
    else:
        if orig_tl is None:
            raise OpError("No current timeline open for '--b' default", code="NO_TIMELINE")
        tl_b = orig_tl

    real_a = _safe(tl_a.GetName) or name_a.strip()
    real_b = _safe(tl_b.GetName) or (name_b.strip() if isinstance(name_b, str) else "")
    max_dim = int(args.get("max_dim", 640))
    quality = int(args.get("quality", 95))
    keep_dir = args.get("out_dir")
    ffmpeg_bin = shutil.which("ffmpeg")

    def _export_set(tl_obj: Any, tag: str, out_dir: str) -> Dict[int, str]:
        if _obj_key(_safe(proj.GetCurrentTimeline)) != _obj_key(tl_obj):
            if not proj.SetCurrentTimeline(tl_obj):
                raise OpError(
                    f"Failed to switch to timeline {_safe(tl_obj.GetName)!r} for diff export",
                    code="TIMELINE_SWITCH_FAILED",
                    retryable=True,
                )
        paths: Dict[int, str] = {}
        for fr in frames:
            fp = os.path.join(out_dir, f"{tag}_{fr}.jpg")
            res = tl_obj.ExportFrame(
                fr,
                {"outputType": "file", "filePath": fp, "maxDimension": max_dim, "quality": quality},
            )
            if not isinstance(res, dict) or not res.get("success") or not os.path.isfile(fp):
                err = res.get("error") if isinstance(res, dict) else f"ExportFrame returned {res!r}"
                raise OpError(f"ExportFrame failed on {_safe(tl_obj.GetName)!r} @ frame {fr}: {err}")
            paths[fr] = fp
        return paths

    tmp_ctx = None
    if keep_dir:
        work_dir = os.path.abspath(os.path.expanduser(str(keep_dir)))
        os.makedirs(work_dir, exist_ok=True)
    else:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="serval-diff-")
        work_dir = tmp_ctx.name

    try:
        try:
            paths_a = _export_set(tl_a, "a", work_dir)
            paths_b = _export_set(tl_b, "b", work_dir)
        finally:
            if orig_tl is not None and _obj_key(_safe(proj.GetCurrentTimeline)) != _obj_key(orig_tl):
                _safe(lambda: proj.SetCurrentTimeline(orig_tl))

        frame_results: List[Dict[str, Any]] = []
        numeric_psnrs: List[float] = []
        for fr in frames:
            cmp_res = _compare_frame_files(paths_a[fr], paths_b[fr], ffmpeg_bin)
            entry: Dict[str, Any] = {"frame": fr, **cmp_res}
            if keep_dir:
                entry["pathA"] = paths_a[fr]
                entry["pathB"] = paths_b[fr]
            if isinstance(cmp_res.get("psnrAvg"), (int, float)):
                numeric_psnrs.append(float(cmp_res["psnrAvg"]))
            frame_results.append(entry)
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    all_identical = all(bool(r.get("identical")) for r in frame_results)
    all_bit_exact = all(bool(r.get("bitExact")) for r in frame_results)
    min_psnr: Any = "inf" if (all_bit_exact and not numeric_psnrs) else (round(min(numeric_psnrs), 2) if numeric_psnrs else None)
    cur_after = _safe(proj.GetCurrentTimeline)
    return {
        "timelineA": real_a,
        "timelineB": real_b,
        "restoredTimeline": _safe(cur_after.GetName) if cur_after is not None else None,
        "allIdentical": all_identical,
        "allBitExact": all_bit_exact,
        "minPsnrDb": min_psnr,
        "frames": frame_results,
    }


def cmd_thumbs(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    """Export a labelled thumbnail grid via Resolve 21.2 native ExportThumbnails."""
    out_path = args.get("out")
    frames = args.get("frames")
    if not out_path:
        raise OpError("Missing required 'out' file path")
    if not isinstance(frames, list) or not frames:
        raise OpError("Missing required non-empty 'frames' list")
    out_path = os.path.abspath(os.path.expanduser(str(out_path)))
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    tl = _get_timeline(resolve, args.get("timeline"))
    opts: Dict[str, Any] = {
        "outputType": "file",
        "filePath": out_path,
    }
    if args.get("max_dim"):
        opts["maxDimension"] = int(args["max_dim"])
    if args.get("quality"):
        opts["quality"] = int(args["quality"])

    res = tl.ExportThumbnails(frames, opts)
    if not isinstance(res, dict) or not res.get("success"):
        err = res.get("error") if isinstance(res, dict) else f"ExportThumbnails returned {res!r}"
        raise OpError(f"ExportThumbnails failed: {err}")

    return {
        "path": out_path,
        "width": res.get("width"),
        "height": res.get("height"),
        "columns": res.get("columns"),
        "rows": res.get("rows"),
        "cellWidth": res.get("cellWidth"),
        "cellHeight": res.get("cellHeight"),
    }


# ── Batch `do` Operations ────────────────────────────────────────────────────


def _apply_to_items(
    items: List[Any],
    fn: Callable[[Any], Any],
    *,
    require_node_graph: bool = False,
) -> Dict[str, Any]:
    """Eagerly apply an operation to every item (never short-circuiting like `all(...)`).

    Guards `GetNodeGraph() is None` (e.g. transitions, audio, generators) and reports
    accurate `applied` and `failed` counts plus details on failed items.
    """
    applied = 0
    failed_items: List[Dict[str, Any]] = []
    for it in items:
        uid = _safe(it.GetUniqueId)
        name = _safe(it.GetName)
        if require_node_graph:
            graph = _safe(it.GetNodeGraph)
            if graph is None:
                failed_items.append({"id": uid, "name": name, "reason": "no_node_graph"})
                continue
            ok = bool(fn(graph))
        else:
            ok = bool(fn(it))
        if ok:
            applied += 1
        else:
            failed_items.append({"id": uid, "name": name})
    out: Dict[str, Any] = {
        "ok": len(failed_items) == 0,
        "count": len(items),
        "applied": applied,
        "failed": len(failed_items),
    }
    if failed_items:
        out["failedItems"] = failed_items[:50]
    return out


def _validate_standard_op_params(op: str, spec: Dict[str, Any]) -> None:
    """Validate required params for standard (non-workflow) ops BEFORE dry-run short-circuit."""
    if op == "open_page":
        _require(spec, "page", non_empty_str=True)
    elif op in ("load_project", "set_timeline", "create_timeline", "duplicate_timeline", "create_bin",
                "rename", "insert_title", "insert_fusion_title", "insert_generator", "load_render_preset"):
        _require(spec, "name", non_empty_str=True)
    elif op == "set_timecode":
        _require(spec, "tc", non_empty_str=True)
    elif op in ("import_timeline", "set_lut", "apply_drx"):
        _require(spec, "path", non_empty_str=True)
    elif op == "import_media":
        paths = spec.get("paths")
        if isinstance(paths, str):
            if not paths.strip():
                raise OpError("import_media requires non-empty 'paths'", code="INVALID_PARAMS")
        elif not isinstance(paths, list) or not paths:
            raise OpError("import_media requires non-empty 'paths'", code="INVALID_PARAMS")
    elif op == "append_clips":
        clips = spec.get("clips")
        if not isinstance(clips, list) or not clips:
            raise OpError("append_clips requires non-empty 'clips' list", code="INVALID_PARAMS")
    elif op == "delete_track":
        _require(spec, "trackType", non_empty_str=True)
        _require(spec, "trackIndex", int)
    elif op in ("set_track_name", "set_track_enabled", "set_track_locked"):
        val_key = {"set_track_name": "name", "set_track_enabled": "enabled", "set_track_locked": "locked"}[op]
        val_type = str if val_key == "name" else bool
        tracks_batch = spec.get("tracks")
        if tracks_batch is not None:
            if not isinstance(tracks_batch, list) or not tracks_batch:
                raise OpError(f"{op} 'tracks' must be a non-empty list", code="INVALID_PARAMS")
            for idx, entry in enumerate(tracks_batch):
                if not isinstance(entry, dict):
                    raise OpError(f"{op} tracks[{idx}] must be an object", code="INVALID_PARAMS")
                _require(entry, "trackType", non_empty_str=True)
                _require(entry, "trackIndex", int)
                _require(entry, val_key, val_type, non_empty_str=(val_key == "name"))
        else:
            _require(spec, "trackType", non_empty_str=True)
            _require(spec, "trackIndex", int)
            _require(spec, val_key, val_type, non_empty_str=(val_key == "name"))
    elif op == "trim":
        if spec.get("end") is not None and spec.get("duration") is not None:
            raise OpError(
                "Cannot specify both 'end' and 'duration' in trim",
                code="INVALID_PARAMS",
                fix="Provide either 'end' (absolute frame) or 'duration' (length in frames), not both.",
            )
        if not any(spec.get(k) is not None for k in ("start", "end", "duration", "leftOffset", "rightOffset")):
            raise OpError(
                "trim requires at least one of 'start', 'end', 'duration', 'leftOffset', or 'rightOffset'",
                code="INVALID_PARAMS",
            )
    elif op in ("move", "move_items"):
        if spec.get("trackIndex") is None and spec.get("startFrame") is None:
            raise OpError(f"{op} requires 'trackIndex' and/or 'startFrame'", code="INVALID_PARAMS")
        if op == "move_items" and spec.get("target") is None:
            raise OpError("move_items requires 'target' selector", code="INVALID_PARAMS")
    elif op == "set_speed":
        _require(spec, "percentage", (int, float))
    elif op == "set_fades":
        if spec.get("fadeIn") is None and spec.get("fadeOut") is None:
            raise OpError("set_fades requires 'fadeIn' and/or 'fadeOut'", code="INVALID_PARAMS")
    elif op == "add_effect":
        _require(spec, "category", non_empty_str=True)
        _require(spec, "id", non_empty_str=True)
    elif op == "set_properties":
        props = _require(spec, "properties", dict)
        if not props:
            raise OpError("set_properties requires non-empty 'properties' dict", code="INVALID_PARAMS")
    elif op == "set_enabled":
        _require(spec, "enabled", bool)
    elif op == "set_clip_color":
        mapping = spec.get("mapping")
        if mapping is not None:
            if not isinstance(mapping, dict) or not mapping:
                raise OpError("set_clip_color 'mapping' must be a non-empty {clipId: color} object", code="INVALID_PARAMS")
            for k, v in mapping.items():
                if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
                    raise OpError("set_clip_color 'mapping' entries must be non-empty strings", code="INVALID_PARAMS")
        else:
            _require(spec, "color", non_empty_str=True)
    elif op in ("add_marker", "delete_marker"):
        _require(spec, "frame", int)
    elif op == "set_cdl":
        cdl = _require(spec, "cdl", dict)
        if not cdl:
            raise OpError("set_cdl requires non-empty 'cdl' dict", code="INVALID_PARAMS")
    elif op == "set_node_enabled":
        _require(spec, "node", int)
        _require(spec, "enabled", bool)
    elif op == "set_node_label":
        _require(spec, "node", int)
        _require(spec, "label", str)
    elif op == "validate_dctl":
        _require(spec, "source", str)
    elif op == "set_render_settings":
        settings = _require(spec, "settings", dict)
        if not settings:
            raise OpError("set_render_settings requires non-empty 'settings' dict", code="INVALID_PARAMS")
    elif op == "export_frame":
        _require(spec, "out", non_empty_str=True)
    elif op == "export_thumbnails":
        _require(spec, "out", non_empty_str=True)
        frames = _require(spec, "frames", list)
        if not frames:
            raise OpError("export_thumbnails requires non-empty 'frames' list", code="INVALID_PARAMS")
    elif op == "exec":
        _require(spec, "code", non_empty_str=True)


def _exec_single_op(resolve: Any, spec: Dict[str, Any], *, dry_run: bool = False) -> Any:
    op = spec.get("op")
    if not isinstance(op, str) or not op:
        raise OpError(
            "Each operation must include a non-empty string 'op'",
            code="INVALID_PARAMS",
            fix="Provide an object like {\"op\": \"set_clip_color\", \"target\": \"V1:0\", \"color\": \"Blue\"}.",
        )

    spec, repairs = _repair_op_spec(op, spec)
    eff_dry = bool(dry_run or spec.get("dryRun", False) or spec.get("dry_run", False))
    explicit_page = spec.get("requirePage")
    with _page_guard(resolve, explicit_page if not eff_dry else None) as page_switched:
        res = _exec_single_op_inner(resolve, op, spec, eff_dry=eff_dry)
    if isinstance(res, dict):
        if repairs:
            res["repairedParams"] = repairs
        if page_switched:
            res["pageGuarded"] = str(explicit_page).lower()
    return res


def _exec_single_op_inner(resolve: Any, op: str, spec: Dict[str, Any], *, eff_dry: bool) -> Any:
    # Validate op name BEFORE dry-run short-circuit so typos never pass dry-run silently!
    if op not in _KNOWN_OPS_SET:
        suggestions = difflib.get_close_matches(op, KNOWN_OPS, n=3, cutoff=0.55)
        hint = f"Did you mean: {', '.join(suggestions)}?" if suggestions else "Check SKILL.md or README.md for supported op names."
        raise OpError(
            f"Unknown op: {op!r}",
            code="UNKNOWN_OP",
            fix=hint,
            details={"suggestions": suggestions} if suggestions else None,
        )

    # ── Production Conform / Replace / Batch / Roundtrip Workflows ──
    if op == "conform_audit":
        return workflows.op_conform_audit(resolve, spec)
    if op == "add_take_conform":
        return workflows.op_add_take_conform(resolve, spec, dry_run=eff_dry, resolve_target_fn=_resolve_target_items)
    if op == "finalize_takes":
        return workflows.op_finalize_takes(resolve, spec, dry_run=eff_dry, resolve_target_fn=_resolve_target_items)
    if op == "replace_clip_safe":
        return workflows.op_replace_clip_safe(resolve, spec, dry_run=eff_dry)
    if op == "batch_append":
        return workflows.op_batch_append(resolve, spec, dry_run=eff_dry)
    if op == "batch_move_clips":
        return workflows.op_batch_move_clips(resolve, spec, dry_run=eff_dry)
    if op == "export_timeline":
        return workflows.op_export_timeline(resolve, spec, dry_run=eff_dry)
    if op == "batch_render_ranges":
        return workflows.op_batch_render_ranges(resolve, spec, dry_run=eff_dry)
    if op == "set_color_space_batch":
        return workflows.op_set_color_space_batch(resolve, spec, dry_run=eff_dry)
    if op == "rename_bin":
        return workflows.op_rename_bin(resolve, spec, dry_run=eff_dry)
    if op == "decompose_compound":
        return workflows.op_decompose_compound(resolve, spec, dry_run=eff_dry, resolve_target_fn=_resolve_target_items)

    # Validate required parameters BEFORE dry-run short-circuit.
    _validate_standard_op_params(op, spec)

    # Hard dry-run guardrail for all standard mutating ops: validate target/args without mutating Resolve.
    if eff_dry:
        if op == "validate_dctl":
            err = resolve.ValidateDCTL(str(spec["source"]))
            return {"dryRun": True, "valid": err is None, "error": err}
        preview: Dict[str, Any] = {"dryRun": True, "op": op, "wouldExecute": True}
        if "target" in spec and spec["target"] is not None:
            tl = _get_timeline(resolve, spec.get("timeline"))
            items = _resolve_target_items(tl, spec["target"])
            preview["wouldAffectCount"] = len(items)
            preview["targets"] = [{"id": _safe(it.GetUniqueId), "name": _safe(it.GetName)} for it in items[:25]]
        return preview

    # ── App / Project / Timeline navigation ──
    if op == "open_page":
        return {"changed": bool(resolve.OpenPage(str(spec["page"])))}

    if op == "save_project":
        pm = resolve.GetProjectManager()
        if pm is None:
            raise StaleHandleError("ProjectManager unavailable")
        return {"saved": bool(pm.SaveProject())}

    if op == "load_project":
        pm = resolve.GetProjectManager()
        if pm is None:
            raise StaleHandleError("ProjectManager unavailable")
        name = _require(spec, "name", non_empty_str=True)
        p = pm.LoadProject(name)
        if p is None:
            raise OpError(f"Failed to load project {name!r}", code="PROJECT_NOT_FOUND")
        return {"project": _safe(p.GetName)}

    if op == "set_timeline":
        proj = _get_project(resolve)
        tl = _get_timeline(resolve, _require(spec, "name", non_empty_str=True))
        return {"ok": bool(proj.SetCurrentTimeline(tl)), "timeline": _safe(tl.GetName)}

    if op == "create_timeline":
        proj = _get_project(resolve)
        mp = proj.GetMediaPool()
        name = _require(spec, "name", non_empty_str=True)
        tc = spec.get("timecode")
        tl = mp.CreateEmptyTimeline(name, tc) if tc else mp.CreateEmptyTimeline(name)
        if tl is None:
            raise OpError(f"CreateEmptyTimeline({name!r}) failed (name may already exist)")
        return {"timeline": _safe(tl.GetName)}

    if op == "duplicate_timeline":
        tl = _get_timeline(resolve, spec.get("timeline"))
        new_name = _require(spec, "name", non_empty_str=True)
        dup = tl.DuplicateTimeline(new_name)
        if dup is None:
            raise OpError(f"DuplicateTimeline({new_name!r}) failed")
        return {"timeline": _safe(dup.GetName)}

    if op == "set_timecode":
        tl = _get_timeline(resolve, spec.get("timeline"))
        return {"ok": bool(tl.SetCurrentTimecode(_require(spec, "tc", non_empty_str=True)))}

    if op == "import_timeline":
        proj = _get_project(resolve)
        mp = proj.GetMediaPool()
        file_path = os.path.abspath(os.path.expanduser(_require(spec, "path", non_empty_str=True)))
        opts = dict(spec.get("options") or {})
        for k in ("timelineName", "importSourceClips", "sourceClipsPath", "interlaceProcessing", "setProjectSettings"):
            if k in spec and spec[k] is not None:
                opts[k] = spec[k]
        if "sourceClipsFolders" in spec and isinstance(spec["sourceClipsFolders"], list):
            opts["sourceClipsFolders"] = [
                workflows._find_folder_by_path(mp, str(fp), create=False)
                for fp in spec["sourceClipsFolders"]
            ]
        tl = mp.ImportTimelineFromFile(file_path, opts) if opts else mp.ImportTimelineFromFile(file_path)
        if tl is None:
            raise OpError(f"ImportTimelineFromFile({file_path!r}) failed")
        return {"timeline": _safe(tl.GetName)}

    # ── Media Pool ──
    if op == "import_media":
        proj = _get_project(resolve)
        mp = proj.GetMediaPool()
        paths = spec.get("paths")
        if isinstance(paths, str):
            paths = [paths]
        if not isinstance(paths, list) or not paths:
            raise OpError("import_media requires non-empty 'paths'", code="INVALID_PARAMS")
        # Regular files must be passed as string paths (Resolve 21.2.1 silently returns [] for
        # dict entries like {"FilePath": p} without StartIndex/EndIndex sequence keys).
        if all(isinstance(p, dict) for p in paths):
            payload: List[Any] = [
                {**p, "FilePath": os.path.abspath(os.path.expanduser(str(p["FilePath"])))}
                if "FilePath" in p else dict(p)
                for p in paths
            ]
        else:
            payload = [os.path.abspath(os.path.expanduser(str(p))) for p in paths]
        items = workflows._iter_values(mp.ImportMedia(payload))
        return {"imported": len(items), "names": [_safe(x.GetName) for x in items]}

    if op == "create_bin":
        proj = _get_project(resolve)
        mp = proj.GetMediaPool()
        name = _require(spec, "name", non_empty_str=True)
        parent = mp.GetCurrentFolder() if spec.get("under") == "current" else mp.GetRootFolder()
        folder = mp.AddSubFolder(parent, name)
        if folder is None:
            raise OpError(f"AddSubFolder({name!r}) failed")
        if spec.get("select", True):
            mp.SetCurrentFolder(folder)
        return {"folder": _safe(folder.GetName)}

    if op == "append_clips":
        proj = _get_project(resolve)
        mp = proj.GetMediaPool()
        entries = spec.get("clips")
        if not isinstance(entries, list) or not entries:
            raise OpError("append_clips requires non-empty 'clips' list", code="INVALID_PARAMS")
        clip_infos = []
        for entry in entries:
            if isinstance(entry, str):
                entry = {"name": entry}
            matches = _find_media_pool_items(
                mp,
                names=[entry["name"]] if entry.get("name") else None,
                ids=[entry["id"]] if entry.get("id") else None,
            )
            if not matches:
                raise OpError(f"MediaPoolItem not found: {entry!r}", code="TARGET_NOT_FOUND")
            info: Dict[str, Any] = {"mediaPoolItem": matches[0]}
            for k in ("startFrame", "endFrame", "mediaType", "trackIndex", "recordFrame"):
                if k in entry and entry[k] is not None:
                    info[k] = entry[k]
            clip_infos.append(info)

        # Resolve's AppendToTimeline always writes to the CURRENT timeline.
        # When `timeline` is specified and differs from current, switch and restore in finally.
        target_tl_name = spec.get("timeline")
        prev_tl = _safe(proj.GetCurrentTimeline)
        switched_tl = False
        target_tl = prev_tl
        if target_tl_name:
            target_tl = _get_timeline(resolve, str(target_tl_name))
            tl_key = _obj_key(target_tl)
            prev_key = _obj_key(prev_tl)
            if prev_tl is None or tl_key != prev_key:
                if not proj.SetCurrentTimeline(target_tl):
                    raise OpError(
                        f"Failed to switch current timeline to {_safe(target_tl.GetName)!r} before AppendToTimeline",
                        code="TIMELINE_SWITCH_FAILED",
                        retryable=True,
                    )
                switched_tl = True
        try:
            added = workflows._iter_values(mp.AppendToTimeline(clip_infos))
        finally:
            if switched_tl and prev_tl is not None:
                _safe(lambda: proj.SetCurrentTimeline(prev_tl))
        return {
            "timeline": _safe(target_tl.GetName) if target_tl is not None else None,
            "appended": len(added),
            "ids": [_safe(x.GetUniqueId) for x in added],
        }

    # ── Timeline & Edit (Resolve 21.2 Native) ──
    if op == "add_track":
        tl = _get_timeline(resolve, spec.get("timeline"))
        tt = str(spec.get("trackType", "video"))
        sub = spec.get("subType")
        ok = tl.AddTrack(tt, sub) if sub else tl.AddTrack(tt)
        return {"ok": bool(ok)}

    if op == "delete_track":
        tl = _get_timeline(resolve, spec.get("timeline"))
        tt = _require(spec, "trackType", non_empty_str=True)
        ti = int(_require(spec, "trackIndex", int))
        return {"ok": bool(tl.DeleteTrack(tt, ti))}

    if op in ("set_track_name", "set_track_enabled", "set_track_locked"):
        tl = _get_timeline(resolve, spec.get("timeline"))
        entries = spec.get("tracks") if isinstance(spec.get("tracks"), list) else [spec]
        updated = 0
        failed_entries: List[Dict[str, Any]] = []
        for entry in entries:
            tt = str(entry["trackType"])
            ti = int(entry["trackIndex"])
            if op == "set_track_name":
                ok = bool(tl.SetTrackName(tt, ti, str(entry["name"])))
            elif op == "set_track_enabled":
                ok = bool(tl.SetTrackEnable(tt, ti, bool(entry["enabled"])))
            else:
                ok = bool(tl.SetTrackLock(tt, ti, bool(entry["locked"])))
            if ok:
                updated += 1
            else:
                failed_entries.append({"trackType": tt, "trackIndex": ti})
        out_tr: Dict[str, Any] = {"ok": len(failed_entries) == 0, "updated": updated, "total": len(entries)}
        if failed_entries:
            out_tr["failed"] = failed_entries
        return out_tr

    if op == "delete_clips":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        ripple = bool(spec.get("ripple", False))
        return {"ok": bool(tl.DeleteClips(items, ripple)), "count": len(items)}

    if op == "delete_gaps":
        tl = _get_timeline(resolve, spec.get("timeline"))
        return {"ok": bool(tl.DeleteGaps())}

    if op == "trim":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        linked = bool(spec.get("linked", True))
        subframe = bool(spec.get("subframe", False))
        has_start = spec.get("start") is not None
        has_end = spec.get("end") is not None
        has_dur = spec.get("duration") is not None
        if has_end and has_dur:
            raise OpError(
                "Cannot specify both 'end' and 'duration' in trim",
                code="INVALID_PARAMS",
            )
        results = []
        for it in items:
            r: Dict[str, Any] = {"id": _safe(it.GetUniqueId)}
            cur_s = _safe(it.GetStart)
            cur_e = _safe(it.GetEnd)
            new_s = float(spec["start"]) if has_start else None
            new_e: Optional[float] = None
            if has_end:
                new_e = float(spec["end"])
            elif has_dur:
                base_s = new_s if new_s is not None else cur_s
                if base_s is None:
                    raise OpError("Cannot compute SetEnd from duration: GetStart returned None")
                new_e = float(base_s) + float(spec["duration"])

            if new_s is not None and new_e is not None and new_s >= new_e:
                raise OpError(
                    f"trim target start ({new_s}) must be less than end ({new_e})",
                    code="INVALID_PARAMS",
                )

            # Expand-first ordering so moving [100, 200] -> [250, 350] does not fail SetStart >= cur_end.
            if new_s is not None and new_e is not None:
                if cur_e is not None and new_e > float(cur_e):
                    r["end"] = bool(it.SetEnd(new_e, subframe, linked))
                    r["start"] = bool(it.SetStart(new_s, subframe, linked))
                else:
                    r["start"] = bool(it.SetStart(new_s, subframe, linked))
                    r["end"] = bool(it.SetEnd(new_e, subframe, linked))
            elif new_s is not None:
                r["start"] = bool(it.SetStart(new_s, subframe, linked))
            elif new_e is not None:
                r["end"] = bool(it.SetEnd(new_e, subframe, linked))

            if spec.get("leftOffset") is not None:
                r["left"] = bool(it.SetLeftOffset(float(spec["leftOffset"]), subframe, linked))
            if spec.get("rightOffset") is not None:
                r["right"] = bool(it.SetRightOffset(float(spec["rightOffset"]), subframe, linked))
            r["startAfter"] = _safe(it.GetStart)
            r["endAfter"] = _safe(it.GetEnd)
            results.append(r)
        return {"results": results}

    if op == "move":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        pos: Dict[str, Any] = {}
        if "trackIndex" in spec and spec["trackIndex"] is not None:
            pos["trackIndex"] = int(spec["trackIndex"])
        if "startFrame" in spec and spec["startFrame"] is not None:
            pos["startFrame"] = float(spec["startFrame"])
        if not pos:
            raise OpError("move requires 'trackIndex' and/or 'startFrame'", code="INVALID_PARAMS")
        linked = bool(spec.get("linked", True))
        subframe = bool(spec.get("subframe", False))
        if len(items) == 1:
            ok = bool(items[0].SetPosition(pos, linked, subframe))
        else:
            ok = bool(tl.MoveItems(items, pos, linked, subframe))
        return {"ok": ok, "count": len(items)}

    if op == "move_items":
        tl = _get_timeline(resolve, spec.get("timeline"))
        raw_items = _resolve_target_items(tl, spec.get("target"))
        items = [it for it in raw_items if _safe(it.GetType) != "transition"]
        if not items:
            raise OpError("move_items target resolved to no non-transition clips", code="TARGET_NOT_FOUND")
        pos: Dict[str, Any] = {}
        if "trackIndex" in spec and spec["trackIndex"] is not None:
            pos["trackIndex"] = int(spec["trackIndex"])
        if "startFrame" in spec and spec["startFrame"] is not None:
            pos["startFrame"] = float(spec["startFrame"])
        else:
            starts = [float(_safe(it.GetStart)) for it in items if _safe(it.GetStart) is not None]
            if starts:
                pos["startFrame"] = min(starts)
        if not pos:
            raise OpError("move_items requires 'trackIndex' and/or 'startFrame'", code="INVALID_PARAMS")
        # Default moveLinkedItems=False so cross-track video/audio reorganization doesn't drag linked tracks unexpectedly.
        linked = bool(spec.get("moveLinkedItems", spec.get("linked", False)))
        subframe = bool(spec.get("subframePrecision", spec.get("subframe", False)))
        ok = bool(tl.MoveItems(items, pos, linked, subframe))
        return {"ok": ok, "count": len(items), "position": pos, "moveLinkedItems": linked}

    if op == "set_speed":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        opts: Dict[str, Any] = {"Percentage": float(_require(spec, "percentage", (int, float)))}
        for k, api_k in (
            ("pitchCorrection", "PitchCorrection"),
            ("stretchKeyframes", "StretchKeyframesToFit"),
            ("ripple", "RippleTimeline"),
        ):
            if k in spec:
                opts[api_k] = bool(spec[k])
        return _apply_to_items(items, lambda it: it.SetSpeed(opts))

    if op == "set_fades":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        fades: Dict[str, int] = {}
        if spec.get("fadeIn") is not None:
            fades["FadeIn"] = int(spec["fadeIn"])
        if spec.get("fadeOut") is not None:
            fades["FadeOut"] = int(spec["fadeOut"])
        if not fades:
            raise OpError("set_fades requires 'fadeIn' and/or 'fadeOut'", code="INVALID_PARAMS")
        return _apply_to_items(items, lambda it: it.SetFades(fades))

    if op == "add_transition":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        opts: Dict[str, Any] = {
            "type": str(spec.get("type", "Cross Dissolve")),
            "category": str(spec.get("category", "simple")),
            "position": str(spec.get("position", "end")),
            "alignment": str(spec.get("alignment", "center")),
        }
        if spec.get("duration") is not None:
            opts["duration"] = int(spec["duration"])
        created = []
        for it in items:
            tr = it.AddTransition(opts)
            if tr is not None:
                created.append(_safe(tr.GetUniqueId))
        return {"added": len(created), "ids": created}

    if op == "add_effect":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        cat = _require(spec, "category", non_empty_str=True)
        eff_id = _require(spec, "id", non_empty_str=True)
        added = 0
        for it in items:
            if it.AddEffect(cat, eff_id) is not None:
                added += 1
        return {"added": added, "count": len(items)}

    if op == "set_properties":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        props = _require(spec, "properties", dict)
        if not props:
            raise OpError("set_properties requires non-empty 'properties' dict", code="INVALID_PARAMS")
        return _apply_to_items(items, lambda it: it.SetProperties(props))

    if op == "set_enabled":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        val = bool(_require(spec, "enabled", bool))
        return _apply_to_items(items, lambda it: it.SetClipEnabled(val))

    if op == "set_clip_color":
        tl = _get_timeline(resolve, spec.get("timeline"))
        mapping = spec.get("mapping")
        if isinstance(mapping, dict):
            id_to_item: Dict[str, Any] = {}
            for tt in ("video", "audio", "subtitle"):
                for ti in range(1, int(_safe(lambda t=tt: tl.GetTrackCount(t), 0) or 0) + 1):
                    for it in workflows._iter_values(_safe(lambda t=tt, idx=ti: tl.GetItemListInTrack(t, idx))):
                        uid = _safe(it.GetUniqueId)
                        if uid:
                            id_to_item[str(uid)] = it
            updated = 0
            skipped_generators = 0
            missing: List[str] = []
            failed_ids: List[str] = []
            for cid, color in mapping.items():
                it = id_to_item.get(str(cid))
                if it is None:
                    missing.append(str(cid))
                    continue
                if _safe(it.GetType) == "generator":
                    skipped_generators += 1
                    continue
                if bool(it.SetClipColor(str(color))):
                    updated += 1
                else:
                    failed_ids.append(str(cid))
            out_col: Dict[str, Any] = {
                "ok": not missing and not failed_ids,
                "updated": updated,
                "total": len(mapping),
                "skippedGenerators": skipped_generators,
            }
            if missing:
                out_col["missing"] = missing
            if failed_ids:
                out_col["failed"] = failed_ids
            if skipped_generators:
                out_col["note"] = "DaVinci Resolve generators (e.g. Solid Color, Text) do not support SetClipColor and were skipped."
            return out_col

        items = _resolve_target_items(tl, spec.get("target"))
        color = _require(spec, "color", non_empty_str=True)
        non_gen = [it for it in items if _safe(it.GetType) != "generator"]
        skipped_gen = len(items) - len(non_gen)
        res = _apply_to_items(non_gen, lambda it: it.SetClipColor(color)) if non_gen else {"ok": True, "count": 0, "succeeded": 0}
        if skipped_gen:
            res["skippedGenerators"] = skipped_gen
            res["note"] = "DaVinci Resolve generators (e.g. Solid Color, Text) do not support SetClipColor and were skipped."
        return res

    if op == "rename":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        name = _require(spec, "name", non_empty_str=True)
        return _apply_to_items(items, lambda it: it.SetName(name))

    if op == "add_marker":
        tl = _get_timeline(resolve, spec.get("timeline"))
        frame_id = int(_require(spec, "frame", int))
        color = str(spec.get("color", "Blue"))
        name = str(spec.get("name", ""))
        note = str(spec.get("note", ""))
        dur = int(spec.get("duration", 1))
        custom = spec.get("customData")
        if "target" in spec and spec["target"] is not None:
            items = _resolve_target_items(tl, spec["target"])
            return _apply_to_items(
                items,
                lambda it: it.AddMarker(frame_id, color, name, note, dur, custom)
                if custom is not None
                else it.AddMarker(frame_id, color, name, note, dur),
            )
        ok = bool(tl.AddMarker(frame_id, color, name, note, dur, custom) if custom is not None else tl.AddMarker(frame_id, color, name, note, dur))
        return {"ok": ok}

    if op == "delete_marker":
        tl = _get_timeline(resolve, spec.get("timeline"))
        frame_id = int(_require(spec, "frame", int))
        if "target" in spec and spec["target"] is not None:
            items = _resolve_target_items(tl, spec["target"])
            return _apply_to_items(items, lambda it: it.DeleteMarkerAtFrame(frame_id))
        return {"ok": bool(tl.DeleteMarkerAtFrame(frame_id))}

    if op == "ripple_silence":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        opts = spec.get("options")
        return _apply_to_items(items, lambda it: it.RippleDeleteSilence(opts) if opts else it.RippleDeleteSilence())

    if op == "normalize_audio":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        opts = spec.get("options")
        ok = bool(tl.NormalizeAudioLevel(items, opts) if opts else tl.NormalizeAudioLevel(items))
        return {"ok": ok, "count": len(items)}

    if op == "insert_title":
        tl = _get_timeline(resolve, spec.get("timeline"))
        it = tl.InsertTitleIntoTimeline(_require(spec, "name", non_empty_str=True))
        return {"ok": it is not None, "id": _safe(it.GetUniqueId) if it else None}

    if op == "insert_fusion_title":
        tl = _get_timeline(resolve, spec.get("timeline"))
        it = tl.InsertFusionTitleIntoTimeline(_require(spec, "name", non_empty_str=True))
        return {"ok": it is not None, "id": _safe(it.GetUniqueId) if it else None}

    if op == "insert_generator":
        tl = _get_timeline(resolve, spec.get("timeline"))
        it = tl.InsertGeneratorIntoTimeline(_require(spec, "name", non_empty_str=True))
        return {"ok": it is not None, "id": _safe(it.GetUniqueId) if it else None}

    if op == "detect_scene_cuts":
        tl = _get_timeline(resolve, spec.get("timeline"))
        return {"started": bool(tl.DetectSceneCuts())}

    if op == "create_subtitles":
        tl = _get_timeline(resolve, spec.get("timeline"))
        opts = spec.get("options")
        return {"started": bool(tl.CreateSubtitlesFromAudio(opts) if opts else tl.CreateSubtitlesFromAudio())}

    # ── Color ──
    if op == "set_lut":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        node_idx = int(spec.get("node", 1))
        lut_path = _require(spec, "path", non_empty_str=True)
        return _apply_to_items(items, lambda g: g.SetLUT(node_idx, lut_path), require_node_graph=True)

    if op == "set_cdl":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        cdl = dict(_require(spec, "cdl", dict))
        cdl.setdefault("NodeIndex", int(spec.get("node", 1)))
        if "NodeIndex" in cdl and not isinstance(cdl["NodeIndex"], int):
            try:
                cdl["NodeIndex"] = int(cdl["NodeIndex"])
            except (TypeError, ValueError):
                pass
        return _apply_to_items(items, lambda it: it.SetCDL(cdl))

    if op == "apply_drx":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        path = os.path.abspath(os.path.expanduser(_require(spec, "path", non_empty_str=True)))
        mode = int(spec.get("gradeMode", 0))
        return _apply_to_items(items, lambda g: g.ApplyGradeFromDRX(path, mode), require_node_graph=True)

    if op == "apply_auto_color":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        auto_guard = bool(spec.get("pageGuard", True))
        with _page_guard(resolve, "color" if auto_guard else None) as switched:
            out_ac = _apply_to_items(items, lambda it: it.ApplyAutoColor())
        if switched:
            out_ac["pageGuarded"] = "color"
        return out_ac

    if op == "set_node_enabled":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        node_idx = int(_require(spec, "node", int))
        enabled = bool(_require(spec, "enabled", bool))
        return _apply_to_items(items, lambda g: g.SetNodeEnabled(node_idx, enabled), require_node_graph=True)

    if op == "set_node_label":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        node_idx = int(_require(spec, "node", int))
        label = _require(spec, "label", str)
        return _apply_to_items(items, lambda g: g.SetNodeLabel(node_idx, label), require_node_graph=True)

    if op == "reset_grades":
        tl = _get_timeline(resolve, spec.get("timeline"))
        items = _resolve_target_items(tl, spec.get("target"))
        return _apply_to_items(items, lambda g: g.ResetAllGrades(), require_node_graph=True)

    if op == "validate_dctl":
        err = resolve.ValidateDCTL(_require(spec, "source", str))
        return {"valid": err is None, "error": err}

    # ── Deliver ──
    if op == "load_render_preset":
        proj = _get_project(resolve)
        return {"ok": bool(proj.LoadRenderPreset(_require(spec, "name", non_empty_str=True)))}

    if op == "set_render_settings":
        proj = _get_project(resolve)
        return {"ok": bool(proj.SetRenderSettings(dict(_require(spec, "settings", dict))))}

    if op == "add_render_job":
        proj = _get_project(resolve)
        jid = proj.AddRenderJob()
        return {"jobId": jid}

    if op == "start_render":
        proj = _get_project(resolve)
        jids = spec.get("jobIds")
        if isinstance(jids, str):
            jids = [jids]
        ok = bool(proj.StartRendering(jids)) if jids else bool(proj.StartRendering())
        return {"started": ok}

    if op == "stop_render":
        proj = _get_project(resolve)
        proj.StopRendering()
        return {"stopped": True}

    # ── Visual & Escape inside a batch ──
    if op == "export_frame":
        return cmd_frame(resolve, spec)

    if op == "export_thumbnails":
        return cmd_thumbs(resolve, spec)

    if op == "exec":
        res, timed_out = cmd_exec(resolve, {"code": _require(spec, "code", non_empty_str=True), "timeout": spec.get("timeout", 30)})
        if timed_out:
            raise ExecTimeoutError(
                res.get("error", "Script timed out"),
                fix="Daemon will recycle automatically on next call; check Resolve for modal dialogs.",
            )
        return res

    # Unreachable because _KNOWN_OPS_SET is checked at the top of _exec_single_op_inner
    raise OpError(f"Unknown op: {op!r}", code="UNKNOWN_OP")


def _next_snapshot_name(base_name: Optional[str]) -> str:
    safe_base = base_name if (isinstance(base_name, str) and base_name.strip()) else "timeline"
    with _SNAPSHOT_LOCK:
        seq = next(_SNAPSHOT_COUNTER)
    return f"{safe_base}_serval_snap_{time.strftime('%Y%m%d_%H%M%S')}_{seq}"


def _collect_snapshot_timelines(resolve: Any, ops_list: List[Any]) -> List[Any]:
    """Identify distinct timeline(s) targeted by a batch for `--snapshot`."""
    explicit_names: List[str] = []
    uses_current = False
    for spec in ops_list:
        if not isinstance(spec, dict):
            continue
        tl_name = spec.get("timeline")
        if isinstance(tl_name, str) and tl_name.strip():
            if tl_name not in explicit_names:
                explicit_names.append(tl_name)
        else:
            uses_current = True

    targets: List[Any] = []
    seen_keys = set()
    if uses_current or not explicit_names:
        cur = _get_timeline(resolve)
        k = _obj_key(cur)
        seen_keys.add(k)
        targets.append(cur)
    for name in explicit_names:
        tl = _get_timeline(resolve, name)
        k = _obj_key(tl)
        if k not in seen_keys:
            seen_keys.add(k)
            targets.append(tl)
    return targets


def cmd_do(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    ops = args.get("ops")
    if isinstance(ops, dict):
        ops = [ops]
    if not isinstance(ops, list) or not ops:
        raise OpError("'ops' must be a non-empty JSON array of operation objects", code="INVALID_PARAMS")

    dry_run = bool(args.get("dry_run", False))
    stop_on_error = bool(args.get("stop_on_error", True))
    snapshot_names: List[str] = []
    if args.get("snapshot"):
        proj = _get_project(resolve)
        orig_cur = _safe(proj.GetCurrentTimeline)
        snap_tls = _collect_snapshot_timelines(resolve, ops)
        for tl in snap_tls:
            base = _safe(tl.GetName) or "timeline"
            snap_name = _next_snapshot_name(base)
            snapshot_names.append(snap_name)
            if not dry_run:
                dup = tl.DuplicateTimeline(snap_name)
                if dup is None:
                    raise OpError(f"Failed to create pre-batch snapshot {snap_name!r}", code="SNAPSHOT_FAILED")
        if not dry_run and orig_cur is not None:
            # Resolve's DuplicateTimeline automatically switches the active timeline
            # to the newly created duplicate; restore `orig_cur` so the snapshot stays untouched.
            if not proj.SetCurrentTimeline(orig_cur):
                raise OpError(
                    f"Created snapshot {snapshot_names!r} but failed to restore active timeline {_safe(orig_cur.GetName) or 'timeline'!r}",
                    code="TIMELINE_SWITCH_FAILED",
                )

    t_batch0 = time.perf_counter()
    results: List[Dict[str, Any]] = []
    failed = 0
    for idx, spec in enumerate(ops):
        t0 = time.perf_counter()
        try:
            if not isinstance(spec, dict):
                raise OpError(
                    f"Operation #{idx} must be a JSON object",
                    code="INVALID_PARAMS",
                )
            res = _exec_single_op(resolve, spec, dry_run=dry_run)
            results.append({
                "index": idx,
                "op": spec.get("op"),
                "ok": True,
                "ms": round((time.perf_counter() - t0) * 1000, 2),
                "result": res,
            })
        except ExecTimeoutError as exc:
            # Abort entire batch immediately and propagate to daemon so it recycles!
            exc.details = {**(exc.details or {}), "failedOpIndex": idx, "partialResults": results}
            raise
        except (StaleHandleError, workflows.StaleHandleError):
            raise
        except Exception as exc:
            if getattr(exc, "code", None) == "CONNECTION_LOST":
                raise
            failed += 1
            err_entry: Dict[str, Any] = {
                "index": idx,
                "op": spec.get("op") if isinstance(spec, dict) else None,
                "ok": False,
                "ms": round((time.perf_counter() - t0) * 1000, 2),
                "error": str(exc),
            }
            if hasattr(exc, "to_dict"):
                err_entry["errorDetail"] = exc.to_dict()
            results.append(err_entry)
            if stop_on_error:
                break

    out: Dict[str, Any] = {
        "dryRun": dry_run,
        "total": len(ops),
        "executed": len(results),
        "failed": failed,
        "results": results,
    }
    if snapshot_names:
        out["snapshot"] = snapshot_names[0] if not dry_run else f"(dry-run: would create {snapshot_names[0]})"
        if len(snapshot_names) > 1:
            out["snapshots"] = snapshot_names if not dry_run else [f"(dry-run: would create {n})" for n in snapshot_names]

    if not dry_run:
        pm = _safe(resolve.GetProjectManager)
        proj = _safe(pm.GetCurrentProject) if pm else None
        tl_now = _safe(proj.GetCurrentTimeline) if proj else None
        _append_audit_log({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "do",
            "project": _safe(proj.GetName) if proj else None,
            "timeline": _safe(tl_now.GetName) if tl_now else None,
            "snapshot": snapshot_names[0] if snapshot_names else None,
            "ops": [r.get("op") for r in results],
            "total": len(ops),
            "executed": len(results),
            "failed": failed,
            "ms": round((time.perf_counter() - t_batch0) * 1000, 2),
        })
    return out


# ── Persistent Zero-Cold-Start Python Escape Hatch ───────────────────────────


class _ThreadLocalStream:
    """Thread-local proxy for sys.stdout/sys.stderr so timed-out exec threads never corrupt globals."""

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

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get(), name)


_STREAM_INSTALL_LOCK = threading.Lock()
_STDOUT_PROXY: Optional[_ThreadLocalStream] = None
_STDERR_PROXY: Optional[_ThreadLocalStream] = None


def _ensure_thread_local_streams() -> Tuple[_ThreadLocalStream, _ThreadLocalStream]:
    global _STDOUT_PROXY, _STDERR_PROXY
    with _STREAM_INSTALL_LOCK:
        if _STDOUT_PROXY is None or sys.stdout is not _STDOUT_PROXY:
            _STDOUT_PROXY = _ThreadLocalStream(sys.stdout)
            sys.stdout = _STDOUT_PROXY  # type: ignore[assignment]
        if _STDERR_PROXY is None or sys.stderr is not _STDERR_PROXY:
            _STDERR_PROXY = _ThreadLocalStream(sys.stderr)
            sys.stderr = _STDERR_PROXY  # type: ignore[assignment]
        return _STDOUT_PROXY, _STDERR_PROXY


def cmd_exec(resolve: Any, args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Run arbitrary Python inside the resident ResolvePython process.

    Returns (payload, timed_out). If `timed_out` is True, the daemon should
    schedule a clean self-exit after replying so a wedged Resolve call does not
    poison future requests.
    """
    code = args.get("code", "")
    if not isinstance(code, str) or not code.strip():
        raise OpError("Missing required 'code' string", code="INVALID_PARAMS")
    timeout = min(max(float(args.get("timeout", 30.0)), 0.5), 300.0)

    vars(sys.modules["__main__"]).setdefault("OrderedDict", collections.OrderedDict)
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("Resolve handle returned None for GetProjectManager() (stale or disconnected)")
    proj = _safe(pm.GetCurrentProject)
    tl = _safe(proj.GetCurrentTimeline) if proj else None
    mp = _safe(proj.GetMediaPool) if proj else None

    namespace: Dict[str, Any] = {
        "resolve": resolve,
        "pm": pm,
        "project": proj,
        "timeline": tl,
        "mp": mp,
        "fusion": _safe(resolve.Fusion),
    }

    stdout_proxy, stderr_proxy = _ensure_thread_local_streams()
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    outcome: Dict[str, Any] = {}
    t0 = time.perf_counter()
    code_bytes = code.encode("utf-8")
    code_hash = hashlib.sha256(code_bytes).hexdigest()[:16]

    def _run() -> None:
        prev_out = stdout_proxy.set_target(stdout_buf)
        prev_err = stderr_proxy.set_target(stderr_buf)
        try:
            exec(compile(code, "<serval>", "exec"), namespace)
        except BaseException as exc:  # noqa: BLE001 — catches SystemExit too so scripts cannot kill the daemon
            tb = exc.__traceback__
            while tb and tb.tb_frame.f_code.co_filename != "<serval>":
                tb = tb.tb_next
            outcome["error"] = "".join(traceback.format_exception(type(exc), exc, tb))
        finally:
            stdout_proxy.set_target(prev_out)
            stderr_proxy.set_target(prev_err)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)

    if thread.is_alive():
        _append_audit_log({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "exec",
            "project": _safe(proj.GetName) if proj else None,
            "timeline": _safe(tl.GetName) if tl else None,
            "codeHash": code_hash,
            "codeBytes": len(code_bytes),
            "ok": False,
            "timedOut": True,
            "ms": elapsed_ms,
        })
        return (
            {"error": f"Script timed out after {timeout:.1f}s (daemon will recycle on next call)"},
            True,
        )

    output = stdout_buf.getvalue()
    err_output = stderr_buf.getvalue()
    if "error" in outcome:
        _append_audit_log({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "exec",
            "project": _safe(proj.GetName) if proj else None,
            "timeline": _safe(tl.GetName) if tl else None,
            "codeHash": code_hash,
            "codeBytes": len(code_bytes),
            "ok": False,
            "timedOut": False,
            "ms": elapsed_ms,
        })
        parts = [p for p in (output, err_output, outcome["error"]) if p]
        raise OpError("\n".join(parts).strip(), code="EXEC_ERROR")

    payload: Dict[str, Any] = {}
    if output:
        payload["output"] = output
    if err_output:
        payload["stderr"] = err_output
    if "result" in namespace and namespace["result"] is not None:
        val = namespace["result"]
        try:
            json.dumps(val, allow_nan=False)
            payload["result"] = val
        except (TypeError, ValueError):
            payload["result"] = repr(val)

    _append_audit_log({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "cmd": "exec",
        "project": _safe(proj.GetName) if proj else None,
        "timeline": _safe(tl.GetName) if tl else None,
        "codeHash": code_hash,
        "codeBytes": len(code_bytes),
        "ok": True,
        "timedOut": False,
        "ms": elapsed_ms,
    })
    return payload, False
