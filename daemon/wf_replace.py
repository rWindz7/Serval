from __future__ import annotations

import os
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from media_pool import MediaPoolIndex, clip_prop
from media_probe import ffprobe_info, mpi_probe_info, probe_mismatches
from resolve_core import ServalError, get_project, iter_tracks, require, require_list, require_object, safe, timeline_fps, track_label


def _video_track_snapshot(tl: Any) -> Dict[str, Dict[str, Any]]:
    snap: Dict[str, Dict[str, Any]] = {}
    for tt, ti, items in iter_tracks(tl, ("video",)):
        for it in items:
            uid = safe(it.GetUniqueId)
            if not uid:
                continue
            props = safe(it.GetProperties) or {}
            snap[str(uid)] = {
                "track": track_label(tt, ti),
                "name": safe(it.GetName),
                "start": safe(it.GetStart),
                "end": safe(it.GetEnd),
                "leftOffset": safe(it.GetLeftOffset),
                "sourceStart": safe(it.GetSourceStartFrame),
                "sourceEnd": safe(it.GetSourceEndFrame),
                "ZoomX": props.get("ZoomX"),
                "ZoomY": props.get("ZoomY"),
                "Pan": props.get("Pan"),
                "Tilt": props.get("Tilt"),
            }
    return snap


def _media_usage(tl: Any) -> Tuple[Dict[str, int], Dict[str, List[Dict[str, Any]]]]:
    usage: Dict[str, int] = {}
    reversed_clips: Dict[str, List[Dict[str, Any]]] = {}
    if tl is None:
        return usage, reversed_clips
    for tt, ti, track_items in iter_tracks(tl, ("video", "audio")):
        for it in track_items:
            m = safe(it.GetMediaPoolItem)
            mid = str(safe(m.GetUniqueId) or "") if m is not None else ""
            if not mid:
                continue
            usage[mid] = usage.get(mid, 0) + 1
            src_s = safe(it.GetSourceStartFrame)
            src_e = safe(it.GetSourceEndFrame)
            if src_s is not None and src_e is not None and src_s > src_e:
                reversed_clips.setdefault(mid, []).append({
                    "id": safe(it.GetUniqueId),
                    "track": track_label(tt, ti),
                    "sourceStart": src_s,
                    "sourceEnd": src_e,
                })
    return usage, reversed_clips


def _snapshot_drifts(before_snap: Dict[str, Dict[str, Any]], after_snap: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    drifts: List[Dict[str, Any]] = []
    for uid, before in before_snap.items():
        after = after_snap.get(uid)
        if after is None:
            drifts.append({"id": uid, "kind": "missing_after"})
            continue
        diffs = {
            k: (before[k], after[k])
            for k in ("start", "end", "leftOffset", "sourceStart", "sourceEnd", "ZoomX", "ZoomY", "Pan", "Tilt")
            if before.get(k) != after.get(k)
        }
        if diffs:
            drifts.append({"id": uid, "name": before.get("name"), "diffs": diffs})
    return drifts


class _Replacement(NamedTuple):
    mpi: Any
    new_path: str
    preserve: bool
    report: Dict[str, Any]


def op_replace_clip_safe(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    cur_tl = safe(proj.GetCurrentTimeline)
    tl_fps = timeline_fps(cur_tl, proj) if cur_tl is not None else 24.0

    replacements = require_list(spec, "replacements", "replace_clip_safe")

    check_ffprobe = bool(spec.get("checkFfprobe", True))
    allow_mismatch = bool(spec.get("allowMismatch", False))
    mp_index = MediaPoolIndex(mp)

    usage_by_mpi_id, reversed_by_mpi_id = _media_usage(cur_tl)

    validated: List[_Replacement] = []
    for idx, r in enumerate(replacements):
        require_object(r, f"Replacement #{idx}")
        raw_new = require(r, "newPath", non_empty_str=True, fix="Provide 'newPath' pointing to an existing media file.")
        new_path = os.path.abspath(os.path.expanduser(raw_new))
        if not os.path.isfile(new_path):
            raise ServalError(f"Replacement file does not exist: {new_path}", code="FILE_NOT_FOUND")

        mpi = mp_index.find(
            media_id=r.get("mediaId"),
            media_name=r.get("mediaName"),
            media_path=r.get("oldPath"),
        )
        mid = str(safe(mpi.GetUniqueId) or "")
        old_path = clip_prop(mpi, "File Path") or ""
        preserve = bool(r.get("preserveSubClip", True))

        warnings: List[str] = []
        probe_cmp = None
        if check_ffprobe:
            old_info = ffprobe_info(old_path) if old_path else None
            if old_info is None:
                old_info = mpi_probe_info(mpi)
            new_info = ffprobe_info(new_path)
            probe_cmp = {"old": old_info, "new": new_info}
            if old_info and new_info:
                warnings.extend(probe_mismatches(old_info, new_info))

        cur_usage = usage_by_mpi_id.get(mid, 0)
        raw_usage = clip_prop(mpi, "Usage")
        global_usage: Optional[int] = None
        if raw_usage is not None and str(raw_usage).strip().isdigit():
            global_usage = int(str(raw_usage).strip())
            if global_usage > cur_usage:
                warnings.append(f"used_in_other_timelines(globalUsage={global_usage},currentTimelineUsage={cur_usage})")

        revs = reversed_by_mpi_id.get(mid, [])
        if revs:
            warnings.append(f"has_{len(revs)}_reversed_clips_verify_head_tail_frames")

        item_report = {
            "mediaId": mid,
            "name": safe(mpi.GetName),
            "oldPath": old_path,
            "newPath": new_path,
            "preserveSubClip": preserve,
            "currentTimelineUsage": cur_usage,
            "globalUsage": global_usage,
            "totalTimelinesInProject": int(safe(proj.GetTimelineCount, 0) or 0),
            "reversedClips": revs,
            "ffprobe": probe_cmp,
            "warnings": warnings,
        }

        if not dry_run:
            blocking = [w for w in warnings if w.startswith(("fps_mismatch", "frame_count_mismatch", "duration_mismatch"))]
            if blocking and not allow_mismatch:
                raise ServalError(
                    f"Blocked replace_clip_safe on {item_report['name']!r}: {blocking} (pass allowMismatch=true to override)",
                    code="REPLACE_MISMATCH_BLOCKED",
                    fix="Verify replacement clip FPS/frame count/duration matches original, or pass allowMismatch=true to override.",
                    details={"mediaId": mid, "name": item_report["name"], "mismatches": blocking},
                )

        validated.append(_Replacement(mpi, new_path, preserve, item_report))

    if dry_run:
        return {
            "dryRun": True,
            "note": "ReplaceClip modifies the MediaPoolItem across ALL timelines referencing it; use add_take_conform to affect only one timeline.",
            "wouldReplace": len(validated),
            "plan": [v.report for v in validated],
        }

    snap_before = _video_track_snapshot(cur_tl) if cur_tl is not None else {}
    results: List[Dict[str, Any]] = []
    for v in validated:
        ok = bool(v.mpi.ReplaceClipPreserveSubClip(v.new_path) if v.preserve else v.mpi.ReplaceClip(v.new_path))
        results.append({**v.report, "ok": ok, "pathAfter": clip_prop(v.mpi, "File Path")})

    snap_after = _video_track_snapshot(cur_tl) if cur_tl is not None else {}
    drifts = _snapshot_drifts(snap_before, snap_after)

    failed = [
        {"mediaId": r["mediaId"], "name": r["name"], "newPath": r["newPath"], "error": "ReplaceClip returned False"}
        for r in results
        if not r["ok"]
    ]
    return {
        "dryRun": False,
        "replaced": len(results) - len(failed),
        "failedCount": len(failed),
        "failed": failed,
        "results": results,
        "videoTrackDrifts": drifts,
    }
