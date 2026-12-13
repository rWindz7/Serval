from __future__ import annotations

import contextlib
import hashlib
import itertools
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from media_pool import clip_prop, clip_props, iter_clips, iter_folders
from resolve_core import (
    ALL_TRACK_TYPES,
    ServalError,
    StaleHandleError,
    abs_path,
    get_project,
    get_project_manager,
    get_timeline,
    iter_values,
    live,
    obj_key,
    parse_track_label,
    resolve_target_items,
    safe,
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
    itype: Any,
    start: Any,
    end: Any,
    *,
    rich: bool = False,
    edit: bool = False,
) -> Dict[str, Any]:
    dur = safe(item.GetDuration)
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
        props = safe(item.GetProperties)
        props = props if isinstance(props, dict) else {}
        summary["mpiType"] = clip_prop(mpi, "Type") if mpi is not None else ""
        summary["compositeMode"] = props.get("CompositeMode", False)
        summary["opacity"] = props.get("Opacity", False)
        summary["fusionCount"] = int(safe(lambda: item.GetFusionCompCount(), 0) or 0)
        summary["linkedCount"] = len(iter_values(safe(lambda: item.GetLinkedItems())))
    if edit and itype != "transition":
        summary.update(_edit_fields(item))
    return summary


def _edit_fields(item: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    src = [safe(item.GetSourceStartFrame), safe(item.GetSourceEndFrame)]
    if None not in src:
        out["src"] = src
    speed = safe(item.GetSpeed)
    pct = speed.get("Percentage") if isinstance(speed, dict) else None
    if pct is not None and float(pct) != 100.0:
        out["speed"] = pct
    fades = safe(item.GetFades)
    if isinstance(fades, dict):
        for api_key, key in (("FadeIn", "fadeIn"), ("FadeOut", "fadeOut")):
            if fades.get(api_key):
                out[key] = fades[api_key]
    markers = safe(item.GetMarkers)
    if isinstance(markers, dict) and markers:
        out["markers"] = [
            {"frame": frame, **{k: v for k, v in info.items() if v not in ("", None)}}
            for frame, info in sorted(markers.items(), key=lambda kv: float(kv[0]))
        ]
    flags = iter_values(safe(item.GetFlagList))
    if flags:
        out["flags"] = flags
    return out


def _parse_tracks(raw: Any, tl: Any) -> Optional[Set[Tuple[str, int]]]:
    if raw is None:
        return None
    labels = [p.strip() for p in str(raw).split(",") if p.strip()]
    if not labels:
        raise ServalError("--tracks needs at least one track label such as V1 or A2", code="INVALID_PARAMS")
    wanted: Set[Tuple[str, int]] = set()
    for label in labels:
        track = parse_track_label(label)
        if track is None:
            raise ServalError(f"Invalid track label {label!r}", code="INVALID_PARAMS", fix="Use labels like V1, A2 or S1.")
        if not 0 < track[1] <= track_count(tl, track[0]):
            raise ServalError(f"Track {label.upper()} does not exist on this timeline", code="TARGET_NOT_FOUND")
        wanted.add(track)
    return wanted


def _parse_frame_or_tc(raw: str, fps: float, default: float) -> float:
    raw = raw.strip()
    if not raw:
        return default
    if raw.lstrip("-").isdigit():
        return float(int(raw))
    return float(tc_to_frames(raw, fps))


def _parse_range(raw: Any, fps: float) -> Optional[Tuple[float, float]]:
    if raw is None:
        return None
    lo_raw, sep, hi_raw = str(raw).partition("..")
    if not sep:
        raise ServalError(f"Invalid --range {raw!r}", code="INVALID_PARAMS", fix="Use a..b with frames or timecodes, e.g. 86400..86520 or 01:00:00:00..01:00:05:00.")
    lo = _parse_frame_or_tc(lo_raw, fps, float("-inf"))
    hi = _parse_frame_or_tc(hi_raw, fps, float("inf"))
    if lo > hi:
        raise ServalError(f"--range start {lo_raw.strip()} is after end {hi_raw.strip()}", code="INVALID_PARAMS")
    return lo, hi


def _current_library(pm: Any) -> Any:
    lib = safe(lambda: pm.GetCurrentProjectLibrary())
    if lib is not None:
        return lib
    return safe(lambda: pm.GetCurrentDatabase())


def _live_handles(resolve: Any) -> Tuple[Any, str]:
    pm = get_project_manager(resolve)
    version = resolve.GetVersionString()
    if version is None:
        raise StaleHandleError("Resolve handle returned None for GetVersionString() (stale or disconnected)")
    return pm, version


def cmd_status(resolve: Any, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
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


def _inspect_timeline(
    tl: Any,
    proj: Any,
    *,
    window_seconds: Any,
    max_clips: int,
    rich: bool,
    edit: bool,
    markers: bool,
    tracks: Any,
    frame_range: Any,
) -> Dict[str, Any]:
    fps = timeline_fps(tl, proj)
    wanted = _parse_tracks(tracks, tl)
    span = _parse_range(frame_range, fps)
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
    windowed = win_frames is not None and playhead_f is not None
    filtered = windowed or span is not None

    for tt in ALL_TRACK_TYPES:
        tcount = track_count(tl, tt)
        tracks_info[tt] = tcount
        track_details[tt] = []
        for ti in range(1, tcount + 1):
            if wanted is not None and (tt, ti) not in wanted:
                continue
            items = track_items(tl, tt, ti)
            total_clips += len(items)
            t_trans = 0
            for c_idx, item in enumerate(items):
                itype = safe(item.GetType)
                if itype == "transition":
                    t_trans += 1
                if max_clips > 0 and len(clips) >= max_clips and not filtered:
                    truncated = True
                    continue
                s_f = safe(item.GetStart)
                e_f = safe(item.GetEnd)
                if windowed and s_f is not None and e_f is not None and (
                    e_f < playhead_f - win_frames or s_f > playhead_f + win_frames
                ):
                    continue
                if span is not None and s_f is not None and e_f is not None and (e_f <= span[0] or s_f > span[1]):
                    continue
                if max_clips > 0 and len(clips) >= max_clips:
                    truncated = True
                    continue
                clips.append(_clip_summary(item, tt, ti, c_idx, itype, s_f, e_f, rich=rich, edit=edit))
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


def _media_summary(clip: Any) -> Dict[str, Any]:
    props = clip_props(clip)
    return {
        "name": safe(clip.GetName),
        "id": safe(clip.GetUniqueId),
        "type": props.get("Type"),
        "duration": props.get("Duration"),
        "fps": props.get("FPS"),
    }


def _media_pool_folders(mp: Any) -> List[Dict[str, Any]]:
    folders: List[Dict[str, Any]] = []
    for path, folder in itertools.islice(iter_folders(live(mp.GetRootFolder, "MediaPool.GetRootFolder")), 40):
        fclips = iter_values(live(folder.GetClipList, "Folder.GetClipList"))
        folders.append({
            "path": path,
            "clipCount": len(fclips),
            "clips": [_media_summary(c) for c in fclips[:40]],
        })
    return folders


def cmd_inspect(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    window_seconds = args.get("window")
    all_clips = bool(args.get("all_clips", False))
    max_clips = 0 if all_clips else int(args.get("max_clips", 80))
    timeline_name = args.get("timeline")

    pm, version = _live_handles(resolve)

    proj = live(pm.GetCurrentProject, "ProjectManager.GetCurrentProject")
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

    tl_count = int(live(proj.GetTimelineCount, "Project.GetTimelineCount") or 0)
    timelines = []
    for i in range(1, min(tl_count, 50) + 1):
        t = live(lambda idx=i: proj.GetTimelineByIndex(idx), "Project.GetTimelineByIndex")
        if t is not None:
            timelines.append(safe(t.GetName))

    out["project"] = {
        "name": safe(proj.GetName),
        "timelineCount": tl_count,
        "timelines": timelines,
        "rendering": bool(safe(proj.IsRenderingInProgress, False)),
    }

    tl = get_timeline(resolve, str(timeline_name), proj=proj) if timeline_name else live(proj.GetCurrentTimeline, "Project.GetCurrentTimeline")
    if tl is not None:
        out["timeline"] = _inspect_timeline(
            tl,
            proj,
            window_seconds=window_seconds,
            max_clips=max_clips,
            rich=bool(args.get("rich", False)),
            edit=bool(args.get("edit", False)),
            markers=bool(args.get("markers", False)),
            tracks=args.get("tracks"),
            frame_range=args.get("range"),
        )

    if args.get("media"):
        mp = live(proj.GetMediaPool, "Project.GetMediaPool")
        if mp is not None:
            out["mediaPool"] = _media_pool_folders(mp)

    if args.get("render"):
        out["renderJobs"] = safe(proj.GetRenderJobList) or []

    return out


def _prepare_out_path(raw: Any) -> str:
    out_path = abs_path(raw)
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    return out_path


def _export_opts(out_path: str, args: Dict[str, Any]) -> Dict[str, Any]:
    opts: Dict[str, Any] = {"outputType": "file", "filePath": out_path}
    if args.get("max_dim"):
        opts["maxDimension"] = int(args["max_dim"])
    if args.get("quality"):
        opts["quality"] = int(args["quality"])
    return opts


def _require_export(res: Any, method: str, where: str = "", *, file_path: Optional[str] = None) -> Dict[str, Any]:
    if isinstance(res, dict) and res.get("success") and (file_path is None or os.path.isfile(file_path)):
        return res
    err = res.get("error") if isinstance(res, dict) else f"{method} returned {res!r}"
    raise ServalError(f"{method} failed{where}: {err}")


def _record_frame(tl: Any, proj: Any, args: Dict[str, Any]) -> Optional[int]:
    tc = args.get("tc") or safe(tl.GetCurrentTimecode)
    return tc_to_frames(str(tc), timeline_fps(tl, proj)) if tc else None


def _timeline_offset(tl: Any, proj: Any, args: Dict[str, Any]) -> int:
    if args.get("offset") is not None:
        return int(args["offset"])
    record = _record_frame(tl, proj, args)
    return max(0, record - int(safe(tl.GetStartFrame, 0) or 0)) if record is not None else 0


def _item_offset(item: Any, tl: Any, proj: Any, args: Dict[str, Any]) -> int:
    start = int(safe(item.GetStart, 0) or 0)
    duration = int(safe(item.GetDuration, 0) or 0)
    if args.get("offset") is not None:
        offset = int(args["offset"])
        where = f"--offset {offset}"
    else:
        record = _record_frame(tl, proj, args)
        if record is None:
            raise ServalError("Cannot read the playhead timecode; pass --tc or --offset", code="INVALID_PARAMS")
        offset = record - start
        where = f"timeline frame {record}"
    if not 0 <= offset < duration:
        raise ServalError(
            f"{where} is outside item {safe(item.GetName)!r} (record frames {start}..{start + duration - 1}, item offsets 0..{duration - 1})",
            code="INVALID_PARAMS",
            fix="Move the playhead or --tc inside the item, or pass --offset relative to the item start.",
        )
    return offset


def _find_clip(proj: Any, ref: str) -> Any:
    clips = list(iter_clips(live(proj.GetMediaPool, "Project.GetMediaPool").GetRootFolder()))
    by_id = [c for c in clips if safe(c.GetUniqueId) == ref]
    if by_id:
        return by_id[0]
    by_name = [c for c in clips if safe(c.GetName) == ref]
    if len(by_name) > 1:
        raise ServalError(
            f"{len(by_name)} media pool clips are named {ref!r}",
            code="INVALID_PARAMS",
            fix="Pass the clip id instead.",
            details={"ids": [safe(c.GetUniqueId) for c in by_name[:20]]},
        )
    if not by_name:
        raise ServalError(f"No media pool clip with id or name {ref!r}", code="TARGET_NOT_FOUND")
    return by_name[0]


def _reject_position(args: Dict[str, Any], source: str, keys: Tuple[str, ...]) -> None:
    given = [k for k in keys if args.get(k) is not None]
    if given:
        raise ServalError(f"--source {source} does not take --{', --'.join(given)}", code="INVALID_PARAMS")


_FRAME_SOURCES = ("timeline", "item", "clip", "photo")


def _frame_source(resolve: Any, args: Dict[str, Any]) -> Tuple[Callable[[Dict[str, Any]], Any], Dict[str, Any]]:
    target = args.get("target")
    source = args.get("source") or ("item" if target is not None else "timeline")
    if source not in _FRAME_SOURCES:
        raise ServalError(f"Unknown frame source {source!r}", code="INVALID_PARAMS", fix=f"Use one of {', '.join(_FRAME_SOURCES)}.")
    if source != "item" and target is not None:
        raise ServalError(f"--target selects a timeline item; it cannot be used with --source {source}", code="INVALID_PARAMS")
    if source != "clip" and args.get("clip") is not None:
        raise ServalError("--clip needs --source clip", code="INVALID_PARAMS")
    proj = get_project(resolve)

    if source == "photo":
        _reject_position(args, source, ("offset", "tc"))
        album = safe(proj.GetCurrentPhotoAlbum)
        photo = safe(album.GetCurrentItem) if album is not None else None
        if photo is None:
            raise ServalError("No current photo album item", code="TARGET_NOT_FOUND")
        return photo.ExportFrame, {"source": source, "id": safe(photo.GetUniqueId), "name": safe(photo.GetName)}

    if source == "clip":
        _reject_position(args, source, ("tc",))
        ref = args.get("clip")
        if not isinstance(ref, str) or not ref.strip():
            raise ServalError("--source clip needs --clip <name|id>", code="INVALID_PARAMS")
        clip = _find_clip(proj, ref.strip())
        offset = int(args.get("offset") or 0)
        if offset < 0:
            raise ServalError(f"--offset must not be negative, got {offset}", code="INVALID_PARAMS")
        info = {"source": source, "frameOffset": offset, "id": safe(clip.GetUniqueId), "name": safe(clip.GetName)}
        return lambda opts: clip.ExportFrame(offset, opts), info

    tl = get_timeline(resolve, args.get("timeline"), proj=proj)
    if source == "item":
        item = resolve_target_items(tl, target)[0]
        offset = _item_offset(item, tl, proj, args)
        info = {"source": source, "frameOffset": offset, "id": safe(item.GetUniqueId), "name": safe(item.GetName)}
        return lambda opts: item.ExportFrame(offset, opts), info

    offset = _timeline_offset(tl, proj, args)
    return lambda opts: tl.ExportFrame(offset, opts), {"source": source, "frameOffset": offset}


def cmd_frame(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    out_path = args.get("out")
    if not out_path:
        raise ServalError("Missing required 'out' file path")
    export, info = _frame_source(resolve, args)
    out_path = _prepare_out_path(out_path)

    opts = _export_opts(out_path, args)
    roi = args.get("roi")
    if isinstance(roi, (list, tuple)) and len(roi) == 4:
        for key, val in zip(("roiX", "roiY", "roiWidth", "roiHeight"), roi):
            opts[key] = float(val)

    res = _require_export(export(opts), "ExportFrame")
    return {
        "path": out_path,
        **info,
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
    tl_a = get_timeline(resolve, name_a.strip(), proj=proj)
    name_b = args.get("b")
    if isinstance(name_b, str) and name_b.strip():
        tl_b = get_timeline(resolve, name_b.strip(), proj=proj)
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
        if obj_key(safe(proj.GetCurrentTimeline)) != obj_key(tl_obj) and not proj.SetCurrentTimeline(tl_obj):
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
            _require_export(res, "ExportFrame", f" on {safe(tl_obj.GetName)!r} @ frame {fr}", file_path=fp)
            paths[fr] = fp
        return paths

    if keep_dir:
        keep_path = abs_path(keep_dir)
        os.makedirs(keep_path, exist_ok=True)
        work_ctx: Any = contextlib.nullcontext(keep_path)
    else:
        work_ctx = tempfile.TemporaryDirectory(prefix="serval-diff-")

    with work_ctx as work_dir:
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


MAX_THUMB_COUNT = 48


def _int_arg(args: Dict[str, Any], key: str, default: int) -> int:
    val = default if args.get(key) is None else args[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ServalError(f"Parameter {key!r} must be an integer, got {val!r}", code="INVALID_PARAMS")
    return val


def check_thumbs(op: str, spec: Dict[str, Any]) -> None:
    frames = spec.get("frames")
    if frames is not None and any(spec.get(k) is not None for k in ("count", "start", "end")):
        raise ServalError("Pass either 'frames' or 'count' with optional 'start'/'end', not both", code="INVALID_PARAMS")
    if frames is not None:
        if not isinstance(frames, list) or not frames:
            raise ServalError("'frames' must be a non-empty list", code="INVALID_PARAMS")
        for idx, entry in enumerate(frames):
            if isinstance(entry, bool):
                raise ServalError(f"frames[{idx}] must be an integer frame offset or object, got {entry!r}", code="INVALID_PARAMS")
            if isinstance(entry, int):
                if entry < 0:
                    raise ServalError(f"frames[{idx}] must be >= 0, got {entry!r}", code="INVALID_PARAMS")
            elif isinstance(entry, dict):
                if not entry:
                    raise ServalError(f"frames[{idx}] object must not be empty", code="INVALID_PARAMS")
            else:
                raise ServalError(f"frames[{idx}] must be an integer frame offset or object, got {entry!r}", code="INVALID_PARAMS")
        return
    if spec.get("count") is not None:
        count = _int_arg(spec, "count", 12)
        if not 1 <= count <= MAX_THUMB_COUNT:
            raise ServalError(f"'count' must be 1..{MAX_THUMB_COUNT}, got {count}", code="INVALID_PARAMS")
    start = _int_arg(spec, "start", 0) if spec.get("start") is not None else None
    end = _int_arg(spec, "end", 0) if spec.get("end") is not None else None
    if start is not None and start < 0:
        raise ServalError(f"'start' must be >= 0, got {start}", code="INVALID_PARAMS")
    if end is not None and end < 0:
        raise ServalError(f"'end' must be >= 0, got {end}", code="INVALID_PARAMS")
    if start is not None and end is not None and start > end:
        raise ServalError(f"Sampling range {start}..{end} must have start <= end", code="INVALID_PARAMS")


def sample_frames(tl: Any, args: Dict[str, Any]) -> List[int]:
    count = _int_arg(args, "count", 12)
    if not 1 <= count <= MAX_THUMB_COUNT:
        raise ServalError(f"'count' must be 1..{MAX_THUMB_COUNT}, got {count}", code="INVALID_PARAMS")
    length = int(safe(tl.GetEndFrame, 0) or 0) - int(safe(tl.GetStartFrame, 0) or 0)
    first = _int_arg(args, "start", 0)
    last = _int_arg(args, "end", length - 1)
    if not 0 <= first <= last < max(length, 1):
        raise ServalError(
            f"Sampling range {first}..{last} must lie within timeline offsets 0..{length - 1}",
            code="INVALID_PARAMS",
        )
    if count == 1:
        return [first]
    span = last - first
    return sorted({first + round(i * span / (count - 1)) for i in range(count)})


def cmd_thumbs(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    out_path = args.get("out")
    if not out_path:
        raise ServalError("Missing required 'out' file path")
    check_thumbs("thumbs", args)
    frames = args.get("frames")

    tl = get_timeline(resolve, args.get("timeline"))
    frames = frames if frames is not None else sample_frames(tl, args)
    out_path = _prepare_out_path(out_path)
    res = _require_export(tl.ExportThumbnails(frames, _export_opts(out_path, args)), "ExportThumbnails")

    return {
        "path": out_path,
        "frames": frames,
        "width": res.get("width"),
        "height": res.get("height"),
        "columns": res.get("columns"),
        "rows": res.get("rows"),
        "cellWidth": res.get("cellWidth"),
        "cellHeight": res.get("cellHeight"),
    }
