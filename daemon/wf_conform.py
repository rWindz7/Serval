from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from resolve_core import (
    ServalError,
    get_project,
    get_timeline,
    iter_values,
    parse_fps,
    require,
    require_list,
    require_object,
    resolve_target_items,
    safe,
    tc_to_frames_or_none,
    timeline_fps,
    timeline_items,
    track_label,
    iter_tracks,
)
from media_pool import (
    is_image_sequence_path,
    image_sequence_exists,
    is_still_clip,
    is_compound_clip,
    is_virtual_clip,
    clip_prop,
    MediaPoolIndex,
    mpi_frames,
    mpi_duration_frames,
)


def _is_transition_item(it: Any) -> bool:
    itype = safe(it.GetType)
    if itype is not None:
        return str(itype).strip().lower() == "transition"
    return safe(it.GetMediaPoolItem) is None


def _count_transitions(tl: Any) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for tt, ti, items in iter_tracks(tl, ("video", "audio")):
        tr = sum(1 for it in items if _is_transition_item(it))
        if tr:
            counts[track_label(tt, ti)] = tr
    return counts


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


def _parse_ratio_fps(rate_str: Any) -> Optional[float]:
    if not rate_str:
        return None
    s = str(rate_str).strip()
    if "/" in s:
        num_s, den_s = s.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
            if den != 0 and num > 0:
                return round(num / den, 4)
        except ValueError:
            return None
    try:
        v = float(s)
        return round(v, 4) if v > 0 else None
    except ValueError:
        return None


def _ffprobe_info(path: str) -> Optional[Dict[str, Any]]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not os.path.isfile(path):
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,avg_frame_rate,r_frame_rate,nb_frames,duration:format=duration",
                "-of",
                "json",
                path,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "{}")
        streams = data.get("streams") or []
        if not streams:
            return None
        st = streams[0]
        fmt = data.get("format") or {}
        # Prefer avg_frame_rate over r_frame_rate (r_frame_rate can be 90000/1 on VFR media)
        fps = _parse_ratio_fps(st.get("avg_frame_rate")) or _parse_ratio_fps(st.get("r_frame_rate"))
        raw_dur = st.get("duration")
        if raw_dur in (None, "", "N/A"):
            raw_dur = fmt.get("duration")
        duration = None
        if raw_dur not in (None, "", "N/A"):
            try:
                duration = float(raw_dur)
            except ValueError:
                duration = None
        return {
            "width": st.get("width"),
            "height": st.get("height"),
            "fps": fps,
            "nbFrames": int(st["nb_frames"]) if str(st.get("nb_frames", "")).isdigit() else None,
            "duration": duration,
        }
    except Exception:
        return None


def _offline_path(mpi: Any, clip_type: Any, fpath: Any) -> Any:
    if is_virtual_clip(clip_type):
        return None
    status = str(clip_prop(mpi, "Online Status") or "").strip().lower()
    if status in ("offline", "离线", "オフライン"):
        return fpath
    if status in ("online", "在线", "オンライン"):
        return None
    if not fpath:
        return ""
    if isinstance(fpath, str):
        exists = image_sequence_exists(fpath) if is_image_sequence_path(fpath) else os.path.exists(fpath)
        if not exists:
            return fpath
    return None


def op_conform_audit(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = get_project(resolve)
    tl = get_timeline(resolve, spec.get("timeline"))
    tl_fps = timeline_fps(tl, proj)
    settings = safe(tl.GetSettings) or safe(proj.GetSettings) or {}
    tl_w = str(settings.get("timelineResolutionWidth", ""))
    tl_h = str(settings.get("timelineResolutionHeight", ""))
    tl_res = f"{tl_w}x{tl_h}" if tl_w and tl_h else None

    offline: List[Dict[str, Any]] = []
    retimed: List[Dict[str, Any]] = []
    reversed_clips: List[Dict[str, Any]] = []
    res_mismatch: List[Dict[str, Any]] = []
    fps_mismatch: List[Dict[str, Any]] = []
    active_takes: List[Dict[str, Any]] = []
    compounds: List[Dict[str, Any]] = []
    transitions = 0
    total_media_clips = 0

    for tt, ti, track_items in iter_tracks(tl, ("video", "audio")):
        for idx, it in enumerate(track_items):
            mpi = safe(it.GetMediaPoolItem)
            is_transition = _is_transition_item(it)
            if is_transition or mpi is None:
                transitions += is_transition
                continue
            total_media_clips += 1
            entry = {
                "id": safe(it.GetUniqueId),
                "name": safe(it.GetName),
                "track": track_label(tt, ti),
                "index": idx,
                "start": safe(it.GetStart),
                "end": safe(it.GetEnd),
            }

            clip_type = clip_prop(mpi, "Type")
            if is_compound_clip(clip_type):
                compounds.append(entry)

            fpath = clip_prop(mpi, "File Path") or ""
            missing_path = _offline_path(mpi, clip_type, fpath)
            if missing_path is not None:
                offline.append({**entry, "filePath": missing_path})

            if tt == "video":
                clip_frames = clip_prop(mpi, "Frames")
                is_still_item = is_still_clip(clip_type, fpath if isinstance(fpath, str) else "", clip_frames)
                spd = safe(it.GetSpeed)
                pct = spd.get("Percentage") if isinstance(spd, dict) else None
                if not is_still_item and pct is not None and abs(float(pct) - 100.0) > 1e-3:
                    retimed.append({**entry, "percentage": pct})

                src_s = safe(it.GetSourceStartFrame)
                src_e = safe(it.GetSourceEndFrame)
                if src_s is not None and src_e is not None and src_s > src_e:
                    reversed_clips.append({**entry, "sourceStart": src_s, "sourceEnd": src_e})

                c_res = clip_prop(mpi, "Resolution")
                if tl_res and c_res and str(c_res) != tl_res:
                    res_mismatch.append({**entry, "clipRes": c_res, "timelineRes": tl_res})

                c_fps = clip_prop(mpi, "FPS")
                if c_fps is not None:
                    cf = parse_fps(c_fps, tl_fps)
                    if abs(cf - tl_fps) > 0.05:
                        fps_mismatch.append({**entry, "clipFps": cf, "timelineFps": tl_fps})

                takes = int(safe(it.GetTakesCount, 0) or 0)
                if takes > 0:
                    active_takes.append({
                        **entry,
                        "takesCount": takes,
                        "selectedTake": safe(it.GetSelectedTakeIndex),
                    })

    return {
        "timeline": safe(tl.GetName),
        "fps": tl_fps,
        "resolution": tl_res,
        "totalMediaClips": total_media_clips,
        "transitions": transitions,
        "summary": {
            "offline": len(offline),
            "retimed": len(retimed),
            "reversed": len(reversed_clips),
            "resolutionMismatch": len(res_mismatch),
            "fpsMismatch": len(fps_mismatch),
            "activeTakes": len(active_takes),
            "compounds": len(compounds),
        },
        "offline": offline[:100],
        "retimed": retimed[:100],
        "reversed": reversed_clips[:100],
        "resolutionMismatch": res_mismatch[:100],
        "fpsMismatch": fps_mismatch[:100],
        "activeTakes": active_takes[:100],
        "compounds": compounds[:50],
    }


class _TakeSource(NamedTuple):
    mpi: Any
    uid: Any
    path: str
    fps: float
    start_tc: Any
    is_still: bool


def _take_source(mpi: Any, tl_fps: float) -> _TakeSource:
    path = clip_prop(mpi, "File Path") or ""
    clip_type = clip_prop(mpi, "Type") or ""
    return _TakeSource(
        mpi=mpi,
        uid=safe(mpi.GetUniqueId),
        path=path,
        fps=parse_fps(clip_prop(mpi, "FPS"), tl_fps),
        start_tc=clip_prop(mpi, "Start TC"),
        is_still=is_still_clip(clip_type, path, clip_prop(mpi, "Frames")),
    )


class _TakeOptions(NamedTuple):
    unlink_audio: bool
    select_new: bool
    allow_tail_fallback: bool
    restore_still_range: bool
    color_after: Any


def _mapping_target(entry: Dict[str, Any]) -> Any:
    if entry.get("target") is not None:
        return entry["target"]
    if entry.get("clipId"):
        return {"id": entry["clipId"]}
    if entry.get("clipName"):
        return {"name": entry["clipName"], "track": entry.get("track", "video")}
    return None


def _already_conformed(cur_mpi: Any, src: _TakeSource) -> bool:
    if (safe(cur_mpi.GetUniqueId) if cur_mpi else None) == src.uid:
        return True
    cur_path = clip_prop(cur_mpi, "File Path") or ""
    return bool(src.path and cur_path and os.path.realpath(cur_path) == os.path.realpath(src.path))


def _take_range(
    entry: Dict[str, Any],
    cur_mpi: Any,
    src: _TakeSource,
    tl_fps: float,
    dur_before: Any,
    left_offset: Any,
) -> Tuple[Any, Any, Optional[int]]:
    sf = entry.get("startFrame")
    ef = entry.get("endFrame")
    if src.is_still:
        # Stills must pass explicit (start, end) or Resolve truncates them to 250 frames
        # (including when caller provided startFrame without endFrame).
        if sf is None:
            sf = 0
        if ef is None:
            ef = int(sf) + int(round(dur_before))
        return sf, ef, None
    if sf is not None or ef is not None:
        return sf, ef, None
    cur_start_tc = clip_prop(cur_mpi, "Start TC")
    cur_fps = parse_fps(clip_prop(cur_mpi, "FPS"), tl_fps)
    cur_tc_frames = tc_to_frames_or_none(cur_start_tc, cur_fps)
    new_tc_frames = tc_to_frames_or_none(src.start_tc, src.fps)
    if cur_tc_frames is not None and new_tc_frames is not None and abs(cur_fps - src.fps) < 0.05:
        sf = int(round(cur_tc_frames + float(left_offset) * (cur_fps / tl_fps) - new_tc_frames))
        if sf < 0:
            return None, None, sf
    elif entry.get("useLeftOffset"):
        sf = int(round(float(left_offset) * (src.fps / tl_fps)))
    else:
        return None, None, None
    return sf, sf + int(round(dur_before * (src.fps / tl_fps))), None


def _link_group(it: Any) -> Tuple[List[Any], List[str]]:
    seen: Set[str] = set()
    objs: List[Any] = []
    ids: List[str] = []
    for obj in [it] + iter_values(safe(it.GetLinkedItems)):
        uid = safe(obj.GetUniqueId)
        key = str(uid) if uid else f"obj:{id(obj)}"
        if key in seen:
            continue
        seen.add(key)
        objs.append(obj)
        if uid:
            ids.append(str(uid))
    return objs, ids


def _add_take(it: Any, mpi: Any, sf: Any, ef: Any, allow_tail_fallback: bool) -> bool:
    if sf is None:
        return bool(it.AddTake(mpi))
    if ef is None:
        return bool(it.AddTake(mpi, int(sf)))
    if bool(it.AddTake(mpi, int(sf), int(ef))):
        return True
    return allow_tail_fallback and bool(it.AddTake(mpi, int(sf)))


def _select_last_take(it: Any, warnings: List[str]) -> Optional[int]:
    tcount = int(safe(it.GetTakesCount, 0) or 0)
    if tcount <= 0:
        return None
    if bool(safe(lambda: it.SelectTakeByIndex(tcount), False)):
        return tcount
    warnings.append(f"SelectTakeByIndex({tcount}) returned False")
    return None


def _restore_still_range(it: Any, start_before: Any, end_before: Any, start_after: Any, end_after: Any) -> bool:
    calls_ok = True
    if end_before > end_after:
        calls_ok = bool(safe(lambda: it.SetEnd(float(end_before), False, False), False)) and calls_ok
    if start_before != start_after:
        calls_ok = bool(safe(lambda: it.SetStart(float(start_before), False, False), False)) and calls_ok
    if end_before < end_after:
        calls_ok = bool(safe(lambda: it.SetEnd(float(end_before), False, False), False)) and calls_ok
    return calls_ok


class _TakePlan(NamedTuple):
    row: Dict[str, Any]
    item_id: Any
    name: Any
    start: Any
    end: Any
    start_frame: Any
    end_frame: Any
    warnings: Tuple[str, ...]
    link_objs: List[Any]
    linked_ids: List[str]
    negative_offset: Optional[int]


class _TakeOutcome(NamedTuple):
    ok: bool
    row: Dict[str, Any]
    saved_link_ids: Optional[List[str]]


def _plan_take(
    it: Any,
    cur_mpi: Any,
    entry: Dict[str, Any],
    src: _TakeSource,
    tl_fps: float,
) -> _TakePlan:
    start_before = safe(it.GetStart)
    end_before = safe(it.GetEnd)
    dur_before = safe(it.GetDuration) or 0
    left_offset = safe(it.GetLeftOffset) or 0

    # Warn on retimed clips (AddTake returns False when RetimeProcess != 0 or speed != 100%)
    # Note: Resolve reports Percentage == 0.0 for stills; do not false-warn on stills,
    # but DO warn on 0% freeze frames and <0% reversed non-still clips.
    spd = safe(it.GetSpeed)
    pct = spd.get("Percentage") if isinstance(spd, dict) else None
    warnings: List[str] = []
    if not src.is_still and pct is not None and abs(float(pct) - 100.0) > 1e-3:
        warnings.append(f"retimed_clip(percentage={pct}); AddTake may return False")

    sf, ef, negative_offset = _take_range(entry, cur_mpi, src, tl_fps, dur_before, left_offset)
    if negative_offset is not None:
        warnings.append(f"negative_start_tc_offset(calc_left={negative_offset}); new media starts after proxy in-point")

    link_objs, linked_ids = _link_group(it)
    item_id = safe(it.GetUniqueId)
    name = safe(it.GetName)
    row = {
        "id": item_id,
        "name": name,
        "start": start_before,
        "end": end_before,
        "leftOffset": left_offset,
        "newMediaName": safe(src.mpi.GetName),
        "newMediaId": src.uid,
        "startFrame": sf,
        "endFrame": ef,
        "isStill": src.is_still,
        "linkedGroupSize": len(linked_ids),
        "warnings": list(warnings),
    }
    return _TakePlan(row, item_id, name, start_before, end_before, sf, ef, tuple(warnings), link_objs, linked_ids, negative_offset)


def _apply_take(tl: Any, it: Any, src: _TakeSource, plan: _TakePlan, options: _TakeOptions) -> _TakeOutcome:
    link_objs = plan.link_objs
    # Unlink the full audio link group before AddTake so linked audio is not overwritten
    unlinked = False
    if options.unlink_audio and len(link_objs) > 1:
        unlinked = bool(safe(lambda: tl.SetClipsLinked(link_objs, False), False))

    if not _add_take(it, src.mpi, plan.start_frame, plan.end_frame, options.allow_tail_fallback):
        if unlinked:
            safe(lambda: tl.SetClipsLinked(link_objs, True))
        return _TakeOutcome(False, {**plan.row, "error": "AddTake returned False"}, None)

    warnings = list(plan.warnings)
    selected_idx = _select_last_take(it, warnings) if options.select_new else None
    if options.color_after:
        safe(lambda: it.SetClipColor(str(options.color_after)))

    start_before, end_before = plan.start, plan.end
    start_after = safe(it.GetStart)
    end_after = safe(it.GetEnd)

    # Resolve 21.2.1 clamps 1-frame stills after AddTake/SelectTakeByIndex (e.g. to 1f);
    # auto-restore original [start_before, end_before] via 21.2.1 SetStart/SetEnd
    # using expand-first ordering so the interval never collapses to 0 length.
    still_range_restored = False
    if (
        src.is_still
        and options.restore_still_range
        and None not in (start_before, end_before, start_after, end_after)
        and (start_after != start_before or end_after != end_before)
    ):
        calls_ok = _restore_still_range(it, start_before, end_before, start_after, end_after)
        start_after = safe(it.GetStart)
        end_after = safe(it.GetEnd)
        if start_after == start_before and end_after == end_before:
            still_range_restored = True
        else:
            warnings.append(
                f"still_range_restore_failed(wanted=[{start_before},{end_before}], got=[{start_after},{end_after}], apiOk={calls_ok})"
            )

    left_after = safe(it.GetLeftOffset)
    drift = []
    if start_after != start_before:
        drift.append(f"start:{start_before}->{start_after}")
    if end_after != end_before:
        drift.append(f"end:{end_before}->{end_after}")

    row: Dict[str, Any] = {
        "id": plan.item_id,
        "nameBefore": plan.name,
        "nameAfter": safe(it.GetName),
        "selectedTake": selected_idx,
        "unlinkedAudio": unlinked,
        "start": start_after,
        "end": end_after,
        "leftOffset": left_after,
        "drift": drift,
        "warnings": warnings,
    }
    if still_range_restored:
        row["stillRangeRestored"] = True
    return _TakeOutcome(True, row, plan.linked_ids if unlinked else None)


def _transitions_delta(before: Dict[str, int], after: Dict[str, int]) -> Dict[str, int]:
    return {
        k: after.get(k, 0) - before.get(k, 0)
        for k in set(before) | set(after)
        if after.get(k, 0) != before.get(k, 0)
    }


def op_add_take_conform(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    tl = get_timeline(resolve, spec.get("timeline"))
    tl_fps = timeline_fps(tl, proj)
    mappings = require_list(spec, "mappings", "add_take_conform")
    skip_if_matched = bool(spec.get("skipIfMatched", True))
    options = _TakeOptions(
        unlink_audio=bool(spec.get("unlinkAudio", True)),
        select_new=bool(spec.get("selectNewTake", True)),
        allow_tail_fallback=bool(spec.get("allowTailFallback", False)),
        restore_still_range=bool(spec.get("restoreStillRange", True)),
        color_after=spec.get("colorAfter"),
    )
    limit = spec.get("limit")

    mp_index = MediaPoolIndex(mp)
    transitions_before = _count_transitions(tl)

    planned: List[Dict[str, Any]] = []
    succeeded: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    saved_link_groups: List[List[str]] = []

    take_limit = int(limit) if limit is not None else None
    takes_attempted = 0

    def _take_limit_reached() -> bool:
        return take_limit is not None and takes_attempted >= take_limit

    for m_idx, entry in enumerate(mappings):
        if _take_limit_reached():
            break
        if not isinstance(entry, dict):
            failed.append({"mappingIndex": m_idx, "error": "Mapping entry must be an object"})
            continue
        target_sel = _mapping_target(entry)
        if target_sel is None:
            failed.append({"mappingIndex": m_idx, "error": "Missing target / clipId / clipName"})
            continue
        try:
            raw_items = resolve_target_items(tl, target_sel)
        except Exception as exc:
            failed.append({"mappingIndex": m_idx, "target": target_sel, "error": str(exc)})
            continue

        # Filter out transitions / items without MediaPoolItem (AddTake fails or corrupts transitions)
        items = [it for it in raw_items if not _is_transition_item(it) and safe(it.GetMediaPoolItem) is not None]
        if not items:
            skipped.append({"mappingIndex": m_idx, "target": target_sel, "reason": "no_media_items_after_filtering_transitions"})
            continue

        try:
            new_mpi = mp_index.find(
                media_id=entry.get("newMediaId"),
                media_name=entry.get("newMediaName"),
                media_path=entry.get("newMediaPath"),
            )
        except Exception as exc:
            failed.append({"mappingIndex": m_idx, "target": target_sel, "error": str(exc)})
            continue
        src = _take_source(new_mpi, tl_fps)

        for it in items:
            if _take_limit_reached():
                break
            cur_mpi = safe(it.GetMediaPoolItem)
            if skip_if_matched and _already_conformed(cur_mpi, src):
                skipped.append({"id": safe(it.GetUniqueId), "name": safe(it.GetName), "reason": "already_conformed"})
                continue

            takes_attempted += 1
            plan = _plan_take(it, cur_mpi, entry, src, tl_fps)
            if dry_run:
                planned.append(plan.row)
                continue
            if plan.negative_offset is not None and not options.allow_tail_fallback:
                failed.append({
                    **plan.row,
                    "error": f"Computed negative startFrame ({plan.negative_offset}); new media starts after proxy in-point (pass allowTailFallback=true or explicit startFrame to override)",
                })
                continue

            outcome = _apply_take(tl, it, src, plan, options)
            if not outcome.ok:
                failed.append(outcome.row)
                continue
            if outcome.saved_link_ids is not None:
                saved_link_groups.append(outcome.saved_link_ids)
            succeeded.append(outcome.row)

    if dry_run:
        return {
            "dryRun": True,
            "timeline": safe(tl.GetName),
            "wouldConform": len(planned),
            "skipped": len(skipped),
            "errors": len(failed),
            "transitionsBefore": transitions_before,
            "plan": planned,
            "skippedItems": skipped,
            "errorItems": failed,
        }

    transitions_after = _count_transitions(tl)
    return {
        "dryRun": False,
        "timeline": safe(tl.GetName),
        "succeededCount": len(succeeded),
        "skippedCount": len(skipped),
        "failedCount": len(failed),
        "transitionsBefore": transitions_before,
        "transitionsAfter": transitions_after,
        "transitionsDelta": _transitions_delta(transitions_before, transitions_after),
        "savedLinkGroups": saved_link_groups,
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
    }


def op_finalize_takes(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    tl = get_timeline(resolve, spec.get("timeline"))
    target_sel = spec.get("target")
    if target_sel is not None:
        candidates = resolve_target_items(tl, target_sel)
    else:
        candidates = timeline_items(tl, ("video", "audio"))

    with_takes = [it for it in candidates if int(safe(it.GetTakesCount, 0) or 0) > 0]
    color_after = spec.get("colorAfter")
    restore_groups = spec.get("restoreLinkGroups") or []

    if dry_run:
        return {
            "dryRun": True,
            "timeline": safe(tl.GetName),
            "wouldFinalize": len(with_takes),
            "wouldRestoreLinkGroups": len(restore_groups),
            "items": [
                {
                    "id": safe(it.GetUniqueId),
                    "name": safe(it.GetName),
                    "takesCount": safe(it.GetTakesCount),
                    "selectedTake": safe(it.GetSelectedTakeIndex),
                }
                for it in with_takes
            ],
        }

    finalized = 0
    failed = []
    for it in with_takes:
        if bool(safe(it.FinalizeTake, False)):
            finalized += 1
            if color_after:
                safe(lambda x=it: x.SetClipColor(str(color_after)))
        else:
            failed.append({"id": safe(it.GetUniqueId), "name": safe(it.GetName)})

    restored_groups = 0
    if restore_groups:
        id_map: Dict[str, Any] = {}
        for it in timeline_items(tl, ("video", "audio")):
            u = safe(it.GetUniqueId)
            if u:
                id_map[str(u)] = it
        for grp in restore_groups:
            objs = [id_map[str(i)] for i in grp if str(i) in id_map]
            if len(objs) >= 2 and bool(safe(lambda g=objs: tl.SetClipsLinked(g, True), False)):
                restored_groups += 1

    return {
        "dryRun": False,
        "timeline": safe(tl.GetName),
        "finalized": finalized,
        "failed": failed,
        "restoredLinkGroups": restored_groups,
    }


def _resolve_mpi_probe_fallback(mpi: Any) -> Optional[Dict[str, Any]]:
    raw_fps = clip_prop(mpi, "FPS")
    raw_res = clip_prop(mpi, "Resolution")
    fps = parse_fps(raw_fps, 0.0) if raw_fps not in (None, "") else None
    if fps == 0.0:
        fps = None
    nb_frames = mpi_frames(mpi)
    if nb_frames is None and fps:
        nb_frames = mpi_duration_frames(mpi, fps)
    width = height = None
    if isinstance(raw_res, str) and "x" in raw_res:
        parts = raw_res.lower().split("x", 1)
        if parts[0].strip().isdigit() and parts[1].strip().isdigit():
            width, height = int(parts[0].strip()), int(parts[1].strip())
    duration = round(nb_frames / fps, 4) if (nb_frames and fps and fps > 0) else None
    if fps is None and nb_frames is None and duration is None:
        return None
    return {
        "source": "resolve_metadata",
        "width": width,
        "height": height,
        "fps": round(fps, 4) if fps else None,
        "nbFrames": nb_frames,
        "duration": duration,
    }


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


def _probe_mismatches(old: Dict[str, Any], new: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    if old.get("fps") and new.get("fps") and abs(old["fps"] - new["fps"]) > 0.05:
        out.append(f"fps_mismatch:{old['fps']}->{new['fps']}")
    if old.get("nbFrames") and new.get("nbFrames") and old["nbFrames"] != new["nbFrames"]:
        out.append(f"frame_count_mismatch:{old['nbFrames']}->{new['nbFrames']}")
    elif old.get("duration") is not None and new.get("duration") is not None and abs(float(old["duration"]) - float(new["duration"])) > 0.1:
        out.append(f"duration_mismatch:{round(float(old['duration']), 3)}s->{round(float(new['duration']), 3)}s")
    return out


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
            old_info = _ffprobe_info(old_path) if old_path else None
            if old_info is None:
                old_info = _resolve_mpi_probe_fallback(mpi)
            new_info = _ffprobe_info(new_path)
            probe_cmp = {"old": old_info, "new": new_info}
            if old_info and new_info:
                warnings.extend(_probe_mismatches(old_info, new_info))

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

    return {
        "dryRun": False,
        "replaced": sum(1 for r in results if r["ok"]),
        "failed": sum(1 for r in results if not r["ok"]),
        "results": results,
        "videoTrackDrifts": drifts,
    }
