from __future__ import annotations

import collections
import concurrent.futures
import contextlib
import difflib
import hashlib
import io
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

if sys.platform == "win32":
    import msvcrt
    fcntl = None
else:
    import fcntl
    msvcrt = None

import workflows
from resolve_core import (
    ALL_TRACK_TYPES,
    ServalError,
    StaleHandleError,
    _find_folder_by_path,
    _get_project,
    _get_timeline,
    _iter_values,
    _obj_key,
    _require,
    _resolve_target_items,
    _safe,
    _subfolders,
    _as_current_timeline,
    _tc_to_frames,
    _tc_to_frames_or_none,
    _timeline_fps,
    _timeline_items,
    _track_count,
    _track_items,
    _track_label,
)


AUDIT_ROTATE_BYTES = 10 * 1024 * 1024
AUDIT_KEEP_ARCHIVES = 5
_SNAPSHOT_COUNTER = itertools.count(1)
_SNAPSHOT_LOCK = threading.Lock()


@contextlib.contextmanager
def _page_guard(resolve: Any, required_page: Optional[str]) -> Iterator[bool]:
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
            _safe(lambda: resolve.OpenPage(prev_lc))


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


def _append_audit_log(entry: Dict[str, Any]) -> Optional[str]:
    path = _audit_log_path()
    if not path:
        return None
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
        lock_path = f"{path}.lock"
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        _lock_fd(lock_fd)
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
            _write_all(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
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
    return rotate_error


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
        "track": _track_label(track_type, track_index),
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
        summary["linkedCount"] = len(_iter_values(_safe(item.GetLinkedItems))) if hasattr(item, "GetLinkedItems") else 0
    return summary


def _find_media_pool_items(mp: Any, names: Optional[List[str]] = None, ids: Optional[List[str]] = None) -> List[Any]:
    wanted_names = set(names or [])
    wanted_ids = set(ids or [])
    found: List[Any] = []

    def walk(folder: Any) -> None:
        if folder is None:
            return
        for clip in _iter_values(_safe(folder.GetClipList)):
            cname = _safe(clip.GetName)
            cid = _safe(clip.GetUniqueId)
            if (wanted_names and cname in wanted_names) or (wanted_ids and cid in wanted_ids):
                found.append(clip)
        for sub in _subfolders(folder):
            walk(sub)

    walk(mp.GetRootFolder())
    return found


def _current_library(pm: Any) -> Any:
    lib = _safe(lambda: pm.GetCurrentProjectLibrary())
    if lib is not None:
        return lib
    return _safe(lambda: pm.GetCurrentDatabase())


def _live_handles(resolve: Any) -> Tuple[Any, str]:
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("Resolve handle returned None for GetProjectManager() (stale or disconnected)")
    version = resolve.GetVersionString()
    if version is None:
        raise StaleHandleError("Resolve handle returned None for GetVersionString() (stale or disconnected)")
    return pm, version


def cmd_status(resolve: Any) -> Dict[str, Any]:
    pm, version = _live_handles(resolve)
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
    window_seconds = args.get("window")
    all_clips = bool(args.get("all_clips", False))
    max_clips = 0 if all_clips else int(args.get("max_clips", 80))
    rich = bool(args.get("rich", False))
    include_media = bool(args.get("media", False))
    include_markers = bool(args.get("markers", False))
    include_render = bool(args.get("render", False))
    timeline_name = args.get("timeline")

    pm, version = _live_handles(resolve)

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
        playhead_f = _tc_to_frames_or_none(tc, fps)

        tracks_info: Dict[str, int] = {}
        track_details: Dict[str, List[Dict[str, Any]]] = {}
        clips: List[Dict[str, Any]] = []
        total_clips = 0
        truncated = False
        win_frames = int(float(window_seconds) * fps) if window_seconds is not None else None

        for tt in ALL_TRACK_TYPES:
            tcount = _track_count(tl, tt)
            tracks_info[tt] = tcount
            td_list: List[Dict[str, Any]] = []
            for ti in range(1, tcount + 1):
                items = _track_items(tl, tt, ti)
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
                    "track": _track_label(tt, ti),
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
        sel_items = _iter_values(_safe(tl.GetSelectedClips))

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
                fclips = _iter_values(_safe(folder.GetClipList))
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
    out_path = args.get("out")
    if not out_path:
        raise ServalError("Missing required 'out' file path")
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
        raise ServalError(f"ExportFrame failed: {err}")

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
    name_a = args.get("a")
    if not isinstance(name_a, str) or not name_a.strip():
        raise ServalError("diff requires non-empty timeline name 'a'", code="INVALID_PARAMS")
    frames_raw = args.get("frames")
    if not isinstance(frames_raw, list) or not frames_raw:
        raise ServalError("diff requires non-empty 'frames' list of integer frame offsets", code="INVALID_PARAMS")
    frames: List[int] = []
    for f in frames_raw:
        if isinstance(f, bool) or not isinstance(f, int) or f < 0:
            raise ServalError(f"Invalid frame offset in diff: {f!r}", code="INVALID_PARAMS")
        frames.append(int(f))

    proj = _get_project(resolve)
    orig_tl = _safe(proj.GetCurrentTimeline)
    tl_a = _get_timeline(resolve, name_a.strip())
    name_b = args.get("b")
    if isinstance(name_b, str) and name_b.strip():
        tl_b = _get_timeline(resolve, name_b.strip())
    else:
        if orig_tl is None:
            raise ServalError("No current timeline open for '--b' default", code="NO_TIMELINE")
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
                raise ServalError(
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
                raise ServalError(f"ExportFrame failed on {_safe(tl_obj.GetName)!r} @ frame {fr}: {err}")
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
    out_path = args.get("out")
    frames = args.get("frames")
    if not out_path:
        raise ServalError("Missing required 'out' file path")
    if not isinstance(frames, list) or not frames:
        raise ServalError("Missing required non-empty 'frames' list")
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
        raise ServalError(f"ExportThumbnails failed: {err}")

    return {
        "path": out_path,
        "width": res.get("width"),
        "height": res.get("height"),
        "columns": res.get("columns"),
        "rows": res.get("rows"),
        "cellWidth": res.get("cellWidth"),
        "cellHeight": res.get("cellHeight"),
    }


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


TEXT = "non-empty string"


class Op(NamedTuple):
    run: Callable[..., Any]
    aliases: Tuple[Tuple[str, str], ...] = ()
    required: Tuple[Tuple[str, Any], ...] = ()
    numeric: Dict[str, Callable[[Any], Any]] = {}
    check: Optional[Callable[[str, Dict[str, Any]], None]] = None
    repair: Optional[Callable[[Dict[str, Any], List[str]], None]] = None
    workflow: bool = False


def _repair_op_spec(entry: Optional[Op], raw_spec: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    spec = dict(raw_spec)
    repairs: List[str] = []
    for old, new in (("dry_run", "dryRun"),) + (entry.aliases if entry else ()):
        if new not in spec and old in spec:
            spec[new] = spec.pop(old)
            repairs.append(f"{old}->{new}")
    if entry and entry.repair:
        entry.repair(spec, repairs)
    return spec, repairs


def _repair_cdl(spec: Dict[str, Any], repairs: List[str]) -> None:
    cdl_raw = spec.get("cdl")
    cdl_map: Dict[str, Any] = dict(cdl_raw) if isinstance(cdl_raw, dict) else {}
    if isinstance(cdl_raw, dict):
        for src_k, dst_k in (
            ("slope", "Slope"),
            ("offset", "Offset"),
            ("power", "Power"),
            ("saturation", "Saturation"),
            ("nodeIndex", "NodeIndex"),
            ("node", "NodeIndex"),
        ):
            if src_k in cdl_map and dst_k not in cdl_map:
                cdl_map[dst_k] = cdl_map.pop(src_k)
                repairs.append(f"cdl.{src_k}->cdl.{dst_k}")
    for dst_k in ("Slope", "Offset", "Power", "Saturation"):
        for src_k in (dst_k.lower(), dst_k):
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


def _check_required(op: str, spec: Dict[str, Any], required: Tuple[Tuple[str, Any], ...]) -> None:
    for key, kind in required:
        if kind is TEXT:
            _require(spec, key, non_empty_str=True)
            continue
        val = _require(spec, key, kind)
        if kind in (dict, list) and not val:
            raise ServalError(f"{op} requires non-empty {key!r} {kind.__name__}", code="INVALID_PARAMS")


def _check_numeric(spec: Dict[str, Any], numeric: Dict[str, Callable[[Any], Any]]) -> None:
    for key, kind in numeric.items():
        val = spec.get(key)
        if val is None:
            continue
        try:
            finite = math.isfinite(kind(val))
        except (TypeError, ValueError, OverflowError):
            finite = False
        if not finite:
            raise ServalError(
                f"Parameter {key!r} must be {'an integer' if kind is int else 'a number'}, got {val!r}",
                code="INVALID_PARAMS",
            )


def _check_import_media(op: str, spec: Dict[str, Any]) -> None:
    paths = spec.get("paths")
    if not (paths.strip() if isinstance(paths, str) else isinstance(paths, list) and paths):
        raise ServalError("import_media requires non-empty 'paths'", code="INVALID_PARAMS")


def _check_append_clips(op: str, spec: Dict[str, Any]) -> None:
    clips = spec.get("clips")
    if not isinstance(clips, list) or not clips:
        raise ServalError("append_clips requires non-empty 'clips' list", code="INVALID_PARAMS")


def _check_trim(op: str, spec: Dict[str, Any]) -> None:
    if spec.get("end") is not None and spec.get("duration") is not None:
        raise ServalError(
            "Cannot specify both 'end' and 'duration' in trim",
            code="INVALID_PARAMS",
            fix="Provide either 'end' (absolute frame) or 'duration' (length in frames), not both.",
        )
    if not any(spec.get(k) is not None for k in ("start", "end", "duration", "leftOffset", "rightOffset")):
        raise ServalError(
            "trim requires at least one of 'start', 'end', 'duration', 'leftOffset', or 'rightOffset'",
            code="INVALID_PARAMS",
        )


def _check_move(op: str, spec: Dict[str, Any]) -> None:
    if spec.get("trackIndex") is None and spec.get("startFrame") is None:
        raise ServalError(f"{op} requires 'trackIndex' and/or 'startFrame'", code="INVALID_PARAMS")
    if op == "move_items" and spec.get("target") is None:
        raise ServalError("move_items requires 'target' selector", code="INVALID_PARAMS")


def _check_fades(op: str, spec: Dict[str, Any]) -> None:
    if spec.get("fadeIn") is None and spec.get("fadeOut") is None:
        raise ServalError("set_fades requires 'fadeIn' and/or 'fadeOut'", code="INVALID_PARAMS")


def _check_clip_color(op: str, spec: Dict[str, Any]) -> None:
    mapping = spec.get("mapping")
    if mapping is None:
        _require(spec, "color", non_empty_str=True)
        return
    if not isinstance(mapping, dict) or not mapping:
        raise ServalError("set_clip_color 'mapping' must be a non-empty {clipId: color} object", code="INVALID_PARAMS")
    for k, v in mapping.items():
        if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
            raise ServalError("set_clip_color 'mapping' entries must be non-empty strings", code="INVALID_PARAMS")


_TRACK_ID = (("trackType", TEXT), ("trackIndex", int))


def _check_track_batch(value: Tuple[str, Any]) -> Callable[[str, Dict[str, Any]], None]:
    required = _TRACK_ID + (value,)

    def check(op: str, spec: Dict[str, Any]) -> None:
        batch = spec.get("tracks")
        if batch is None:
            _check_required(op, spec, required)
            return
        if not isinstance(batch, list) or not batch:
            raise ServalError(f"{op} 'tracks' must be a non-empty list", code="INVALID_PARAMS")
        for idx, entry in enumerate(batch):
            if not isinstance(entry, dict):
                raise ServalError(f"{op} tracks[{idx}] must be an object", code="INVALID_PARAMS")
            _check_required(op, entry, required)

    return check


def _exec_single_op(resolve: Any, spec: Dict[str, Any], *, dry_run: bool = False) -> Any:
    op = spec.get("op")
    if not isinstance(op, str) or not op:
        raise ServalError(
            "Each operation must include a non-empty string 'op'",
            code="INVALID_PARAMS",
            fix="Provide an object like {\"op\": \"set_clip_color\", \"target\": \"V1:0\", \"color\": \"Blue\"}.",
        )

    entry = OPS.get(op)
    spec, repairs = _repair_op_spec(entry, spec)
    eff_dry = bool(dry_run or spec.get("dryRun", False) or spec.get("dry_run", False))
    explicit_page = spec.get("requirePage")
    with _page_guard(resolve, explicit_page if not eff_dry else None) as page_switched:
        res = _run_op(resolve, op, entry, spec, eff_dry)
    if isinstance(res, dict):
        if repairs:
            res["repairedParams"] = repairs
        if page_switched:
            res["pageGuarded"] = str(explicit_page).lower()
    return res


def _run_op(resolve: Any, op: str, entry: Optional[Op], spec: Dict[str, Any], dry_run: bool) -> Any:
    if entry is None:
        suggestions = difflib.get_close_matches(op, KNOWN_OPS, n=3, cutoff=0.55)
        hint = f"Did you mean: {', '.join(suggestions)}?" if suggestions else "Check SKILL.md or README.md for supported op names."
        raise ServalError(
            f"Unknown op: {op!r}",
            code="UNKNOWN_OP",
            fix=hint,
            details={"suggestions": suggestions} if suggestions else None,
        )
    if entry.workflow:
        return entry.run(resolve, spec, dry_run=dry_run)

    _check_required(op, spec, entry.required)
    if entry.check:
        entry.check(op, spec)
    _check_numeric(spec, entry.numeric)

    if dry_run:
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

    return entry.run(resolve, spec)


def _op_open_page(resolve: Any, spec: Dict[str, Any]) -> Any:
    return {"changed": bool(resolve.OpenPage(str(spec["page"])))}


def _op_save_project(resolve: Any, spec: Dict[str, Any]) -> Any:
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("ProjectManager unavailable")
    return {"saved": bool(pm.SaveProject())}


def _op_load_project(resolve: Any, spec: Dict[str, Any]) -> Any:
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("ProjectManager unavailable")
    name = spec["name"]
    p = pm.LoadProject(name)
    if p is None:
        raise ServalError(f"Failed to load project {name!r}", code="PROJECT_NOT_FOUND")
    return {"project": _safe(p.GetName)}


def _op_set_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    tl = _get_timeline(resolve, spec["name"])
    return {"ok": bool(proj.SetCurrentTimeline(tl)), "timeline": _safe(tl.GetName)}


def _op_create_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    name = spec["name"]
    tc = spec.get("timecode")
    tl = mp.CreateEmptyTimeline(name, tc) if tc else mp.CreateEmptyTimeline(name)
    if tl is None:
        raise ServalError(f"CreateEmptyTimeline({name!r}) failed (name may already exist)")
    return {"timeline": _safe(tl.GetName)}


def _op_duplicate_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    new_name = spec["name"]
    dup = tl.DuplicateTimeline(new_name)
    if dup is None:
        raise ServalError(f"DuplicateTimeline({new_name!r}) failed")
    return {"timeline": _safe(dup.GetName)}


def _op_set_timecode(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    return {"ok": bool(tl.SetCurrentTimecode(spec["tc"]))}


def _op_import_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    file_path = os.path.abspath(os.path.expanduser(spec["path"]))
    opts = dict(spec.get("options") or {})
    for k in ("timelineName", "importSourceClips", "sourceClipsPath", "interlaceProcessing", "setProjectSettings"):
        if k in spec and spec[k] is not None:
            opts[k] = spec[k]
    if "sourceClipsFolders" in spec and isinstance(spec["sourceClipsFolders"], list):
        opts["sourceClipsFolders"] = [
            _find_folder_by_path(mp, str(fp), create=False)
            for fp in spec["sourceClipsFolders"]
        ]
    tl = mp.ImportTimelineFromFile(file_path, opts) if opts else mp.ImportTimelineFromFile(file_path)
    if tl is None:
        raise ServalError(f"ImportTimelineFromFile({file_path!r}) failed")
    return {"timeline": _safe(tl.GetName)}


def _op_import_media(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    paths = spec.get("paths")
    if isinstance(paths, str):
        paths = [paths]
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
    items = _iter_values(mp.ImportMedia(payload))
    return {"imported": len(items), "names": [_safe(x.GetName) for x in items]}


def _op_create_bin(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    name = spec["name"]
    parent = mp.GetCurrentFolder() if spec.get("under") == "current" else mp.GetRootFolder()
    folder = mp.AddSubFolder(parent, name)
    if folder is None:
        raise ServalError(f"AddSubFolder({name!r}) failed")
    if spec.get("select", True):
        mp.SetCurrentFolder(folder)
    return {"folder": _safe(folder.GetName)}


def _op_append_clips(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    clip_infos = []
    for entry in spec["clips"]:
        if isinstance(entry, str):
            entry = {"name": entry}
        matches = _find_media_pool_items(
            mp,
            names=[entry["name"]] if entry.get("name") else None,
            ids=[entry["id"]] if entry.get("id") else None,
        )
        if not matches:
            raise ServalError(f"MediaPoolItem not found: {entry!r}", code="TARGET_NOT_FOUND")
        info: Dict[str, Any] = {"mediaPoolItem": matches[0]}
        for k in ("startFrame", "endFrame", "mediaType", "trackIndex", "recordFrame"):
            if k in entry and entry[k] is not None:
                info[k] = entry[k]
        clip_infos.append(info)

    target_tl_name = spec.get("timeline")
    if target_tl_name:
        target_tl = _get_timeline(resolve, str(target_tl_name))
        with _as_current_timeline(proj, target_tl):
            added = _iter_values(mp.AppendToTimeline(clip_infos))
    else:
        target_tl = _safe(proj.GetCurrentTimeline)
        added = _iter_values(mp.AppendToTimeline(clip_infos))
    return {
        "timeline": _safe(target_tl.GetName) if target_tl is not None else None,
        "appended": len(added),
        "ids": [_safe(x.GetUniqueId) for x in added],
    }


def _op_add_track(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    tt = str(spec.get("trackType", "video"))
    sub = spec.get("subType")
    ok = tl.AddTrack(tt, sub) if sub else tl.AddTrack(tt)
    return {"ok": bool(ok)}


def _op_delete_track(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    return {"ok": bool(tl.DeleteTrack(spec["trackType"], spec["trackIndex"]))}


def track_op(apply: Callable[[Any, str, int, Dict[str, Any]], Any]) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        tl = _get_timeline(resolve, spec.get("timeline"))
        entries = spec.get("tracks") or [spec]
        updated = 0
        failed_entries: List[Dict[str, Any]] = []
        for entry in entries:
            tt = entry["trackType"]
            ti = entry["trackIndex"]
            if bool(apply(tl, tt, ti, entry)):
                updated += 1
            else:
                failed_entries.append({"trackType": tt, "trackIndex": ti})
        out: Dict[str, Any] = {"ok": len(failed_entries) == 0, "updated": updated, "total": len(entries)}
        if failed_entries:
            out["failed"] = failed_entries
        return out

    return run


def items_op(
    method: str,
    args: Callable[[Dict[str, Any]], Tuple[Any, ...]] = lambda spec: (),
    *,
    node_graph: bool = False,
) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        items = _resolve_target_items(_get_timeline(resolve, spec.get("timeline")), spec.get("target"))
        call_args = args(spec)
        return _apply_to_items(items, lambda obj: getattr(obj, method)(*call_args), require_node_graph=node_graph)

    return run


def _insert(method: str) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        it = getattr(_get_timeline(resolve, spec.get("timeline")), method)(spec["name"])
        return {"ok": it is not None, "id": _safe(it.GetUniqueId) if it else None}

    return run


def _op_delete_clips(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    ripple = bool(spec.get("ripple", False))
    return {"ok": bool(tl.DeleteClips(items, ripple)), "count": len(items)}


def _op_delete_gaps(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    return {"ok": bool(tl.DeleteGaps())}


def _op_trim(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    linked = bool(spec.get("linked", True))
    subframe = bool(spec.get("subframe", False))
    has_start = spec.get("start") is not None
    has_end = spec.get("end") is not None
    has_dur = spec.get("duration") is not None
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
                raise ServalError("Cannot compute SetEnd from duration: GetStart returned None")
            new_e = float(base_s) + float(spec["duration"])

        if new_s is not None and new_e is not None and new_s >= new_e:
            raise ServalError(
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


def _op_move(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    pos: Dict[str, Any] = {}
    if "trackIndex" in spec and spec["trackIndex"] is not None:
        pos["trackIndex"] = int(spec["trackIndex"])
    if "startFrame" in spec and spec["startFrame"] is not None:
        pos["startFrame"] = float(spec["startFrame"])
    linked = bool(spec.get("linked", True))
    subframe = bool(spec.get("subframe", False))
    if len(items) == 1:
        ok = bool(items[0].SetPosition(pos, linked, subframe))
    else:
        ok = bool(tl.MoveItems(items, pos, linked, subframe))
    return {"ok": ok, "count": len(items)}


def _op_move_items(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    raw_items = _resolve_target_items(tl, spec.get("target"))
    items = [it for it in raw_items if _safe(it.GetType) != "transition"]
    if not items:
        raise ServalError("move_items target resolved to no non-transition clips", code="TARGET_NOT_FOUND")
    pos: Dict[str, Any] = {}
    if "trackIndex" in spec and spec["trackIndex"] is not None:
        pos["trackIndex"] = int(spec["trackIndex"])
    if "startFrame" in spec and spec["startFrame"] is not None:
        pos["startFrame"] = float(spec["startFrame"])
    else:
        starts = [float(_safe(it.GetStart)) for it in items if _safe(it.GetStart) is not None]
        if starts:
            pos["startFrame"] = min(starts)
    move_linked_items = bool(spec.get("moveLinkedItems", spec.get("linked", False)))
    subframe = bool(spec.get("subframePrecision", spec.get("subframe", False)))
    ok = bool(tl.MoveItems(items, pos, move_linked_items, subframe))
    return {"ok": ok, "count": len(items), "position": pos, "moveLinkedItems": move_linked_items}


def _op_add_transition(resolve: Any, spec: Dict[str, Any]) -> Any:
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


def _op_add_effect(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    added = 0
    for it in items:
        if it.AddEffect(spec["category"], spec["id"]) is not None:
            added += 1
    return {"added": added, "count": len(items)}


def _op_set_clip_color(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    mapping = spec.get("mapping")
    if isinstance(mapping, dict):
        id_to_item: Dict[str, Any] = {}
        for it in _timeline_items(tl):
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
    color = spec["color"]
    non_gen = [it for it in items if _safe(it.GetType) != "generator"]
    skipped_gen = len(items) - len(non_gen)
    res = _apply_to_items(non_gen, lambda it: it.SetClipColor(color)) if non_gen else {"ok": True, "count": 0, "succeeded": 0}
    if skipped_gen:
        res["skippedGenerators"] = skipped_gen
        res["note"] = "DaVinci Resolve generators (e.g. Solid Color, Text) do not support SetClipColor and were skipped."
    return res


def _op_add_marker(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    frame_id = spec["frame"]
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


def _op_delete_marker(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    frame_id = spec["frame"]
    if "target" in spec and spec["target"] is not None:
        items = _resolve_target_items(tl, spec["target"])
        return _apply_to_items(items, lambda it: it.DeleteMarkerAtFrame(frame_id))
    return {"ok": bool(tl.DeleteMarkerAtFrame(frame_id))}


def _op_normalize_audio(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    opts = spec.get("options")
    ok = bool(tl.NormalizeAudioLevel(items, opts) if opts else tl.NormalizeAudioLevel(items))
    return {"ok": ok, "count": len(items)}


def _op_detect_scene_cuts(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    return {"started": bool(tl.DetectSceneCuts())}


def _op_create_subtitles(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    opts = spec.get("options")
    return {"started": bool(tl.CreateSubtitlesFromAudio(opts) if opts else tl.CreateSubtitlesFromAudio())}


def _speed_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    opts: Dict[str, Any] = {"Percentage": float(spec["percentage"])}
    for k, api_k in (
        ("pitchCorrection", "PitchCorrection"),
        ("stretchKeyframes", "StretchKeyframesToFit"),
        ("ripple", "RippleTimeline"),
    ):
        if k in spec:
            opts[api_k] = bool(spec[k])
    return (opts,)


def _fades_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    fades: Dict[str, int] = {}
    if spec.get("fadeIn") is not None:
        fades["FadeIn"] = int(spec["fadeIn"])
    if spec.get("fadeOut") is not None:
        fades["FadeOut"] = int(spec["fadeOut"])
    return (fades,)


def _cdl_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    cdl = dict(spec["cdl"])
    cdl.setdefault("NodeIndex", int(spec.get("node", 1)))
    if not isinstance(cdl["NodeIndex"], int):
        try:
            cdl["NodeIndex"] = int(cdl["NodeIndex"])
        except (TypeError, ValueError):
            pass
    return (cdl,)


def _op_apply_auto_color(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    auto_guard = bool(spec.get("pageGuard", True))
    with _page_guard(resolve, "color" if auto_guard else None) as switched:
        out_ac = _apply_to_items(items, lambda it: it.ApplyAutoColor())
    if switched:
        out_ac["pageGuarded"] = "color"
    return out_ac


def _op_validate_dctl(resolve: Any, spec: Dict[str, Any]) -> Any:
    err = resolve.ValidateDCTL(spec["source"])
    return {"valid": err is None, "error": err}


def _op_load_render_preset(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    return {"ok": bool(proj.LoadRenderPreset(spec["name"]))}


def _op_set_render_settings(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    return {"ok": bool(proj.SetRenderSettings(dict(spec["settings"])))}


def _op_add_render_job(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    jid = proj.AddRenderJob()
    return {"jobId": jid}


def _op_start_render(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    jids = spec.get("jobIds")
    if isinstance(jids, str):
        jids = [jids]
    ok = bool(proj.StartRendering(jids)) if jids else bool(proj.StartRendering())
    return {"started": ok}


def _op_stop_render(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    proj.StopRendering()
    return {"stopped": True}


def _next_snapshot_name(base_name: Optional[str]) -> str:
    safe_base = base_name if (isinstance(base_name, str) and base_name.strip()) else "timeline"
    with _SNAPSHOT_LOCK:
        seq = next(_SNAPSHOT_COUNTER)
    return f"{safe_base}_serval_snap_{time.strftime('%Y%m%d_%H%M%S')}_{seq}"


def _collect_snapshot_timelines(resolve: Any, ops_list: List[Any]) -> List[Any]:
    explicit_names: List[str] = []
    switch_names = set()
    uses_current = False
    for spec in ops_list:
        if not isinstance(spec, dict):
            continue
        tl_name = spec.get("name") if spec.get("op") == "set_timeline" else spec.get("timeline")
        if isinstance(tl_name, str) and tl_name.strip():
            if tl_name not in explicit_names:
                explicit_names.append(tl_name)
            if spec.get("op") == "set_timeline":
                switch_names.add(tl_name)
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
        try:
            tl = _get_timeline(resolve, name)
        except ServalError as exc:
            if exc.code == "TIMELINE_NOT_FOUND" and name in switch_names:
                continue
            raise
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
        raise ServalError("'ops' must be a non-empty JSON array of operation objects", code="INVALID_PARAMS")

    dry_run = bool(args.get("dry_run", False))
    stop_on_error = bool(args.get("stop_on_error", True))
    snapshot_names: List[str] = []
    t_batch0 = time.perf_counter()
    results: List[Dict[str, Any]] = []
    failed = 0

    def _audit_batch(attempted: List[Any], aborted: Optional[str]) -> Optional[str]:
        if dry_run:
            return None
        pm = _safe(resolve.GetProjectManager)
        proj = _safe(pm.GetCurrentProject) if pm else None
        tl_now = _safe(proj.GetCurrentTimeline) if proj else None
        entry: Dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "do",
            "project": _safe(proj.GetName) if proj else None,
            "timeline": _safe(tl_now.GetName) if tl_now else None,
            "snapshot": snapshot_names[0] if snapshot_names else None,
            "ops": attempted,
            "total": len(ops),
            "executed": len(results),
            "failed": failed,
            "ms": round((time.perf_counter() - t_batch0) * 1000, 2),
        }
        if aborted:
            entry["aborted"] = aborted
        return _append_audit_log(entry)

    if args.get("snapshot"):
        proj = _get_project(resolve)
        orig_cur = _safe(proj.GetCurrentTimeline)
        snap_tls = _collect_snapshot_timelines(resolve, ops)
        created: List[str] = []
        try:
            for tl in snap_tls:
                base = _safe(tl.GetName) or "timeline"
                snap_name = _next_snapshot_name(base)
                if not dry_run:
                    dup = tl.DuplicateTimeline(snap_name)
                    if dup is None:
                        raise ServalError(f"Failed to create pre-batch snapshot {snap_name!r}", code="SNAPSHOT_FAILED")
                    created.append(snap_name)
                snapshot_names.append(snap_name)
            if not dry_run and orig_cur is not None:
                # Resolve's DuplicateTimeline automatically switches the active timeline
                # to the newly created duplicate; restore `orig_cur` so the snapshot stays untouched.
                if not proj.SetCurrentTimeline(orig_cur):
                    raise ServalError(
                        f"Created snapshot {snapshot_names!r} but failed to restore active timeline {_safe(orig_cur.GetName) or 'timeline'!r}",
                        code="TIMELINE_SWITCH_FAILED",
                    )
        except ServalError as exc:
            if created:
                audit_error = _audit_batch([], exc.code)
                if audit_error:
                    exc.details = {**(exc.details or {}), "auditError": audit_error}
            raise

    for idx, spec in enumerate(ops):
        t0 = time.perf_counter()
        try:
            if not isinstance(spec, dict):
                raise ServalError(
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
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code in ("TIMEOUT", "CONNECTION_LOST"):
                exc.details = {**(exc.details or {}), "failedOpIndex": idx, "partialResults": results}
                audit_error = _audit_batch([r.get("op") for r in results] + [spec.get("op")], code)
                if audit_error:
                    exc.details["auditError"] = audit_error
                raise
            failed += 1
            err_entry: Dict[str, Any] = {
                "index": idx,
                "op": spec.get("op") if isinstance(spec, dict) else None,
                "ok": False,
                "ms": round((time.perf_counter() - t0) * 1000, 2),
                "error": str(exc),
                "errorDetail": exc.to_dict() if hasattr(exc, "to_dict") else {
                    "code": "OP_ERROR",
                    "message": f"{type(exc).__name__}: {exc}",
                    "retryable": False,
                },
            }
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

    audit_error = _audit_batch([r.get("op") for r in results], None)
    if audit_error:
        out["auditError"] = audit_error
    return out


def run_in_daemon_thread(fn: Callable[[], Any]) -> "concurrent.futures.Future[Any]":
    future: "concurrent.futures.Future[Any]" = concurrent.futures.Future()

    def _run() -> None:
        try:
            future.set_result(fn())
        except BaseException as exc:
            future.set_exception(exc)

    threading.Thread(target=_run, daemon=True).start()
    return future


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

    script = run_in_daemon_thread(_run)
    concurrent.futures.wait([script], timeout=timeout)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)

    def audit(ok: bool, timed_out: bool) -> Optional[str]:
        return _append_audit_log({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "exec",
            "project": _safe(proj.GetName) if proj else None,
            "timeline": _safe(tl.GetName) if tl else None,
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
        raise ServalError("\n".join(parts).strip(), code="EXEC_ERROR", details={"auditError": audit_error} if audit_error else None)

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

    audit_error = audit(True, False)
    if audit_error:
        payload["auditError"] = audit_error
    return payload


_NAME = (("name", TEXT),)
_PATH = (("path", TEXT),)
_NODE_ALIASES = (("nodeIndex", "node"), ("NodeIndex", "node"))
_FRAME_ALIASES = (("frameId", "frame"),)
_MOVE_NUMERIC = {"trackIndex": int, "startFrame": float}

OPS: Dict[str, Op] = {
    "conform_audit": Op(lambda resolve, spec, dry_run: workflows.op_conform_audit(resolve, spec), workflow=True),
    "add_take_conform": Op(workflows.op_add_take_conform, workflow=True),
    "finalize_takes": Op(workflows.op_finalize_takes, workflow=True),
    "replace_clip_safe": Op(workflows.op_replace_clip_safe, workflow=True),
    "batch_append": Op(workflows.op_batch_append, workflow=True),
    "batch_move_clips": Op(workflows.op_batch_move_clips, workflow=True),
    "export_timeline": Op(workflows.op_export_timeline, workflow=True),
    "batch_render_ranges": Op(workflows.op_batch_render_ranges, workflow=True),
    "set_color_space_batch": Op(workflows.op_set_color_space_batch, workflow=True),
    "rename_bin": Op(workflows.op_rename_bin, aliases=(("folderPath", "path"),), workflow=True),
    "decompose_compound": Op(workflows.op_decompose_compound, workflow=True),
    "open_page": Op(_op_open_page, required=(("page", TEXT),)),
    "save_project": Op(_op_save_project),
    "load_project": Op(_op_load_project, required=_NAME),
    "set_timeline": Op(_op_set_timeline, required=_NAME),
    "create_timeline": Op(_op_create_timeline, required=_NAME),
    "duplicate_timeline": Op(_op_duplicate_timeline, required=_NAME),
    "set_timecode": Op(_op_set_timecode, aliases=(("timecode", "tc"),), required=(("tc", TEXT),)),
    "import_timeline": Op(_op_import_timeline, required=_PATH),
    "import_media": Op(_op_import_media, check=_check_import_media),
    "create_bin": Op(_op_create_bin, required=_NAME),
    "append_clips": Op(_op_append_clips, check=_check_append_clips),
    "add_track": Op(_op_add_track),
    "delete_track": Op(_op_delete_track, required=_TRACK_ID, numeric={"trackIndex": int}),
    "set_track_name": Op(
        track_op(lambda tl, tt, ti, e: tl.SetTrackName(tt, ti, str(e["name"]))),
        check=_check_track_batch(("name", TEXT)),
    ),
    "set_track_enabled": Op(
        track_op(lambda tl, tt, ti, e: tl.SetTrackEnable(tt, ti, bool(e["enabled"]))),
        check=_check_track_batch(("enabled", bool)),
    ),
    "set_track_locked": Op(
        track_op(lambda tl, tt, ti, e: tl.SetTrackLock(tt, ti, bool(e["locked"]))),
        check=_check_track_batch(("locked", bool)),
    ),
    "delete_clips": Op(_op_delete_clips),
    "delete_gaps": Op(_op_delete_gaps),
    "trim": Op(
        _op_trim,
        aliases=(("startFrame", "start"), ("endFrame", "end")),
        check=_check_trim,
        numeric={"start": float, "end": float, "duration": float, "leftOffset": float, "rightOffset": float},
    ),
    "move": Op(_op_move, check=_check_move, numeric=_MOVE_NUMERIC),
    "move_items": Op(_op_move_items, check=_check_move, numeric=_MOVE_NUMERIC),
    "set_speed": Op(items_op("SetSpeed", _speed_args), required=(("percentage", (int, float)),), numeric={"percentage": float}),
    "set_fades": Op(
        items_op("SetFades", _fades_args),
        aliases=(("fade_in", "fadeIn"), ("fade_out", "fadeOut")),
        check=_check_fades,
        numeric={"fadeIn": int, "fadeOut": int},
    ),
    "add_transition": Op(_op_add_transition, aliases=(("transitionType", "type"),), numeric={"duration": int}),
    "add_effect": Op(_op_add_effect, aliases=(("effectId", "id"),), required=(("category", TEXT), ("id", TEXT))),
    "set_properties": Op(items_op("SetProperties", lambda spec: (spec["properties"],)), required=(("properties", dict),)),
    "set_enabled": Op(items_op("SetClipEnabled", lambda spec: (spec["enabled"],)), required=(("enabled", bool),)),
    "set_clip_color": Op(_op_set_clip_color, check=_check_clip_color),
    "rename": Op(items_op("SetName", lambda spec: (spec["name"],)), required=_NAME),
    "add_marker": Op(_op_add_marker, aliases=_FRAME_ALIASES, required=(("frame", int),), numeric={"frame": int, "duration": int}),
    "delete_marker": Op(_op_delete_marker, aliases=_FRAME_ALIASES, required=(("frame", int),), numeric={"frame": int}),
    "ripple_silence": Op(items_op("RippleDeleteSilence", lambda spec: (spec["options"],) if spec.get("options") else ())),
    "normalize_audio": Op(_op_normalize_audio),
    "insert_title": Op(_insert("InsertTitleIntoTimeline"), required=_NAME),
    "insert_fusion_title": Op(_insert("InsertFusionTitleIntoTimeline"), required=_NAME),
    "insert_generator": Op(_insert("InsertGeneratorIntoTimeline"), required=_NAME),
    "detect_scene_cuts": Op(_op_detect_scene_cuts),
    "create_subtitles": Op(_op_create_subtitles),
    "set_lut": Op(
        items_op("SetLUT", lambda spec: (int(spec.get("node", 1)), spec["path"]), node_graph=True),
        aliases=_NODE_ALIASES + (("lutPath", "path"), ("lut", "path")),
        required=_PATH,
        numeric={"node": int},
    ),
    "set_cdl": Op(items_op("SetCDL", _cdl_args), aliases=_NODE_ALIASES, repair=_repair_cdl, required=(("cdl", dict),), numeric={"node": int}),
    "apply_drx": Op(
        items_op(
            "ApplyGradeFromDRX",
            lambda spec: (os.path.abspath(os.path.expanduser(spec["path"])), int(spec.get("gradeMode", 0))),
            node_graph=True,
        ),
        aliases=(("drxPath", "path"),),
        required=_PATH,
        numeric={"gradeMode": int},
    ),
    "apply_auto_color": Op(_op_apply_auto_color),
    "set_node_enabled": Op(
        items_op("SetNodeEnabled", lambda spec: (spec["node"], spec["enabled"]), node_graph=True),
        aliases=_NODE_ALIASES,
        required=(("node", int), ("enabled", bool)),
        numeric={"node": int},
    ),
    "set_node_label": Op(
        items_op("SetNodeLabel", lambda spec: (spec["node"], spec["label"]), node_graph=True),
        aliases=_NODE_ALIASES,
        required=(("node", int), ("label", str)),
        numeric={"node": int},
    ),
    "reset_grades": Op(items_op("ResetAllGrades", node_graph=True)),
    "validate_dctl": Op(_op_validate_dctl, required=(("source", str),)),
    "load_render_preset": Op(_op_load_render_preset, required=_NAME),
    "set_render_settings": Op(_op_set_render_settings, required=(("settings", dict),)),
    "add_render_job": Op(_op_add_render_job),
    "start_render": Op(_op_start_render),
    "stop_render": Op(_op_stop_render),
    "export_frame": Op(cmd_frame, required=(("out", TEXT),), numeric={"offset": int, "max_dim": int, "quality": int}),
    "export_thumbnails": Op(cmd_thumbs, required=(("out", TEXT), ("frames", list)), numeric={"max_dim": int, "quality": int}),
    "exec": Op(cmd_exec, required=(("code", TEXT),), numeric={"timeout": float}),
}
KNOWN_OPS = tuple(OPS)
