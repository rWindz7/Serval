from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from media_pool import clip_prop
from resolve_core import (
    ALL_TRACK_TYPES,
    ServalError,
    StaleHandleError,
    get_project,
    get_timeline,
    iter_values,
    obj_key,
    resolve_target_items,
    safe,
    subfolders,
    tc_to_frames,
    tc_to_frames_or_none,
    timeline_fps,
    track_count,
    track_items,
    track_label,
)


def _clip_summary(
    item: Any,
    track_type: str,
    track_index: int,
    idx: int,
    *,
    rich: bool = False,
) -> Dict[str, Any]:
    start = safe(item.GetStart)
    end = safe(item.GetEnd)
    dur = safe(item.GetDuration)
    itype = safe(item.GetType)
    summary: Dict[str, Any] = {
        "index": idx,
        "id": safe(item.GetUniqueId),
        "name": safe(item.GetName),
        "type": itype,
        "track": track_label(track_type, track_index),
        "trackType": track_type,
        "trackIndex": track_index,
        "start": start,
        "end": end,
        "duration": dur,
        "enabled": safe(item.GetClipEnabled),
        "color": safe(item.GetClipColor) or "",
    }
    if rich and itype != "transition":
        mpi = safe(item.GetMediaPoolItem)
        summary["mpiType"] = safe(lambda: mpi.GetClipProperty("Type")) if mpi is not None else ""
        summary["compositeMode"] = safe(lambda: item.GetProperty("CompositeMode"))
        summary["opacity"] = safe(lambda: item.GetProperty("Opacity"))
        summary["fusionCount"] = int(safe(item.GetFusionCompCount, 0) or 0) if hasattr(item, "GetFusionCompCount") else 0
        summary["linkedCount"] = len(iter_values(safe(item.GetLinkedItems))) if hasattr(item, "GetLinkedItems") else 0
    return summary


def _current_library(pm: Any) -> Any:
    lib = safe(lambda: pm.GetCurrentProjectLibrary())
    if lib is not None:
        return lib
    return safe(lambda: pm.GetCurrentDatabase())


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
    proj = safe(pm.GetCurrentProject)
    tl = safe(proj.GetCurrentTimeline) if proj else None
    return {
        "connected": True,
        "product": safe(resolve.GetProductName),
        "version": version,
        "page": safe(resolve.GetCurrentPage),
        "library": _current_library(pm),
        "project": safe(proj.GetName) if proj else None,
        "timeline": safe(tl.GetName) if tl else None,
        "timecode": safe(tl.GetCurrentTimecode) if tl else None,
        "rendering": bool(safe(proj.IsRenderingInProgress, False)) if proj else False,
    }


def _track_detail(tl: Any, tt: str, ti: int, clip_count: int, transition_count: int) -> Dict[str, Any]:
    detail: Dict[str, Any] = {
        "index": ti,
        "track": track_label(tt, ti),
        "name": safe(lambda: tl.GetTrackName(tt, ti)),
        "enabled": safe(lambda: tl.GetIsTrackEnabled(tt, ti)),
        "locked": safe(lambda: tl.GetIsTrackLocked(tt, ti)),
        "clips": clip_count,
        "transitions": transition_count,
    }
    if tt == "audio":
        detail["subType"] = safe(lambda: tl.GetTrackSubType("audio", ti))
    return detail


def _inspect_timeline(tl: Any, proj: Any, *, window_seconds: Any, max_clips: int, rich: bool, markers: bool) -> Dict[str, Any]:
    fps = timeline_fps(tl, proj)
    tc = safe(tl.GetCurrentTimecode)
    start_f = safe(tl.GetStartFrame)
    end_f = safe(tl.GetEndFrame)
    playhead_f = tc_to_frames_or_none(tc, fps)

    tracks_info: Dict[str, int] = {}
    track_details: Dict[str, List[Dict[str, Any]]] = {}
    clips: List[Dict[str, Any]] = []
    total_clips = 0
    truncated = False
    win_frames = int(float(window_seconds) * fps) if window_seconds is not None else None

    for tt in ALL_TRACK_TYPES:
        tcount = track_count(tl, tt)
        tracks_info[tt] = tcount
        track_details[tt] = []
        for ti in range(1, tcount + 1):
            items = track_items(tl, tt, ti)
            total_clips += len(items)
            t_trans = 0
            for c_idx, item in enumerate(items):
                if safe(item.GetType) == "transition":
                    t_trans += 1
                s_f = safe(item.GetStart)
                e_f = safe(item.GetEnd)
                if win_frames is not None and playhead_f is not None and s_f is not None and e_f is not None:
                    if e_f < playhead_f - win_frames or s_f > playhead_f + win_frames:
                        continue
                if max_clips > 0 and len(clips) >= max_clips:
                    truncated = True
                    continue
                clips.append(_clip_summary(item, tt, ti, c_idx, rich=rich))
            track_details[tt].append(_track_detail(tl, tt, ti, len(items) - t_trans, t_trans))

    cur_item = safe(tl.GetCurrentVideoItem)
    sel_items = iter_values(safe(tl.GetSelectedClips))
    tl_data: Dict[str, Any] = {
        "name": safe(tl.GetName),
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
        "playheadItem": safe(cur_item.GetName) if cur_item else None,
        "selectedIds": [safe(s.GetUniqueId) for s in sel_items],
    }
    if markers:
        tl_data["markers"] = safe(tl.GetMarkers) or {}
    return tl_data


def _media_pool_folders(mp: Any) -> List[Dict[str, Any]]:
    folders: List[Dict[str, Any]] = []

    def walk(folder: Any, path: str) -> None:
        if folder is None or len(folders) >= 40:
            return
        fclips = iter_values(safe(folder.GetClipList))
        folders.append({
            "path": path,
            "clipCount": len(fclips),
            "clips": [
                {
                    "name": safe(c.GetName),
                    "id": safe(c.GetUniqueId),
                    "type": clip_prop(c, "Type"),
                    "duration": clip_prop(c, "Duration"),
                    "fps": clip_prop(c, "FPS"),
                }
                for c in fclips[:40]
            ],
        })
        for sub in subfolders(folder):
            walk(sub, f"{path}/{safe(sub.GetName, '?')}")

    walk(safe(mp.GetRootFolder), "Master")
    return folders


def cmd_inspect(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    window_seconds = args.get("window")
    all_clips = bool(args.get("all_clips", False))
    max_clips = 0 if all_clips else int(args.get("max_clips", 80))
    timeline_name = args.get("timeline")

    pm, version = _live_handles(resolve)

    proj = safe(pm.GetCurrentProject)
    out: Dict[str, Any] = {
        "product": safe(resolve.GetProductName),
        "version": version,
        "page": safe(resolve.GetCurrentPage),
        "library": _current_library(pm),
        "project": None,
        "timeline": None,
    }
    if proj is None:
        return out

    tl_count = int(safe(proj.GetTimelineCount, 0) or 0)
    timelines = []
    for i in range(1, min(tl_count, 50) + 1):
        t = safe(lambda idx=i: proj.GetTimelineByIndex(idx))
        if t is not None:
            timelines.append(safe(t.GetName))

    out["project"] = {
        "name": safe(proj.GetName),
        "timelineCount": tl_count,
        "timelines": timelines,
        "rendering": bool(safe(proj.IsRenderingInProgress, False)),
    }

    tl = get_timeline(resolve, str(timeline_name)) if timeline_name else safe(proj.GetCurrentTimeline)
    if tl is not None:
        out["timeline"] = _inspect_timeline(
            tl,
            proj,
            window_seconds=window_seconds,
            max_clips=max_clips,
            rich=bool(args.get("rich", False)),
            markers=bool(args.get("markers", False)),
        )

    if args.get("media"):
        mp = safe(proj.GetMediaPool)
        if mp is not None:
            out["mediaPool"] = _media_pool_folders(mp)

    if args.get("render"):
        out["renderJobs"] = safe(proj.GetRenderJobList) or []

    return out


def cmd_frame(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    out_path = args.get("out")
    if not out_path:
        raise ServalError("Missing required 'out' file path")
    out_path = os.path.abspath(os.path.expanduser(str(out_path)))
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    tl = get_timeline(resolve, args.get("timeline"))
    proj = get_project(resolve)
    fps = timeline_fps(tl, proj)

    if args.get("offset") is not None:
        frame_offset = int(args["offset"])
    elif args.get("tc"):
        start_f = int(safe(tl.GetStartFrame, 0) or 0)
        frame_offset = max(0, tc_to_frames(str(args["tc"]), fps) - start_f)
    else:
        start_f = int(safe(tl.GetStartFrame, 0) or 0)
        tc = safe(tl.GetCurrentTimecode)
        frame_offset = max(0, tc_to_frames(tc, fps) - start_f) if tc else 0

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
        item = resolve_target_items(tl, target)[0]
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

    proj = get_project(resolve)
    orig_tl = safe(proj.GetCurrentTimeline)
    tl_a = get_timeline(resolve, name_a.strip())
    name_b = args.get("b")
    if isinstance(name_b, str) and name_b.strip():
        tl_b = get_timeline(resolve, name_b.strip())
    else:
        if orig_tl is None:
            raise ServalError("No current timeline open for '--b' default", code="NO_TIMELINE")
        tl_b = orig_tl

    real_a = safe(tl_a.GetName) or name_a.strip()
    real_b = safe(tl_b.GetName) or (name_b.strip() if isinstance(name_b, str) else "")
    max_dim = int(args.get("max_dim", 640))
    quality = int(args.get("quality", 95))
    keep_dir = args.get("out_dir")
    ffmpeg_bin = shutil.which("ffmpeg")

    def _export_set(tl_obj: Any, tag: str, out_dir: str) -> Dict[int, str]:
        if obj_key(safe(proj.GetCurrentTimeline)) != obj_key(tl_obj):
            if not proj.SetCurrentTimeline(tl_obj):
                raise ServalError(
                    f"Failed to switch to timeline {safe(tl_obj.GetName)!r} for diff export",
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
                raise ServalError(f"ExportFrame failed on {safe(tl_obj.GetName)!r} @ frame {fr}: {err}")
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
            if orig_tl is not None and obj_key(safe(proj.GetCurrentTimeline)) != obj_key(orig_tl):
                safe(lambda: proj.SetCurrentTimeline(orig_tl))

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
    cur_after = safe(proj.GetCurrentTimeline)
    return {
        "timelineA": real_a,
        "timelineB": real_b,
        "restoredTimeline": safe(cur_after.GetName) if cur_after is not None else None,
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

    tl = get_timeline(resolve, args.get("timeline"))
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
