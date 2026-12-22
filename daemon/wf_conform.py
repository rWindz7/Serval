from __future__ import annotations

import functools
import os
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from batch_preview import marker, may_appear, pending_marker
from media_pool import (
    MediaPoolIndex,
    clip_props,
    compound_of,
    is_compound_clip,
    is_still_clip,
    is_virtual_clip,
    media_path_exists,
)
from resolve_core import (
    ServalError,
    flag,
    get_project,
    get_timeline,
    items_by_id,
    iter_tracks,
    iter_values,
    parse_fps,
    require_list,
    resolve_target_items,
    safe,
    StaleHandleError,
    tc_to_frames_or_none,
    timeline_fps,
    timeline_items,
    track_label,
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


def _offline_path(props: Dict[str, Any], clip_type: Any, fpath: Any) -> Any:
    if is_virtual_clip(clip_type):
        return None
    status = str(props.get("Online Status") or "").strip().lower()
    if status in ("offline", "离线", "オフライン"):
        return fpath
    if status in ("online", "在线", "オンライン"):
        return None
    if not fpath:
        return ""
    if isinstance(fpath, str) and not media_path_exists(fpath):
        return fpath
    return None


def _clip_props(mpi: Any, cache: Dict[Any, Dict[str, Any]]) -> Dict[str, Any]:
    uid = safe(mpi.GetUniqueId)
    props = cache.get(uid) if uid is not None else None
    if props is None:
        props = clip_props(mpi)
        if uid is not None:
            cache[uid] = props
    return props


def _retime_pct(it: Any, is_still: bool) -> Any:
    if is_still:
        return None
    spd = safe(it.GetSpeed)
    pct = spd.get("Percentage") if isinstance(spd, dict) else None
    return pct if pct is not None and abs(float(pct) - 100.0) > 1e-3 else None


def _audit_entry(it: Any, track: str, index: int) -> Dict[str, Any]:
    return {
        "id": safe(it.GetUniqueId),
        "name": safe(it.GetName),
        "track": track,
        "index": index,
        "start": safe(it.GetStart),
        "end": safe(it.GetEnd),
    }


def op_conform_audit(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = get_project(resolve)
    tl = get_timeline(resolve, spec.get("timeline"), proj=proj)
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
    props_cache: Dict[Any, Dict[str, Any]] = {}

    for tt, ti, track_items in iter_tracks(tl, ("video", "audio")):
        for idx, it in enumerate(track_items):
            mpi = safe(it.GetMediaPoolItem)
            is_transition = _is_transition_item(it)
            if is_transition or mpi is None:
                transitions += is_transition
                continue
            total_media_clips += 1
            entry = functools.lru_cache(maxsize=None)(functools.partial(_audit_entry, it, track_label(tt, ti), idx))

            props = _clip_props(mpi, props_cache)
            clip_type = props.get("Type")
            fpath = props.get("File Path") or ""
            is_compound = is_compound_clip(clip_type) or (not fpath and compound_of(it) is not None)
            if is_compound:
                compounds.append(entry())

            missing_path = _offline_path(props, clip_type, fpath)
            if missing_path is not None and not is_compound:
                offline.append({**entry(), "filePath": missing_path})

            if tt == "video":
                pct = _retime_pct(it, is_still_clip(props))
                if pct is not None:
                    retimed.append({**entry(), "percentage": pct})

                src_s = safe(it.GetSourceStartFrame)
                src_e = safe(it.GetSourceEndFrame)
                if src_s is not None and src_e is not None and src_s > src_e:
                    reversed_clips.append({**entry(), "sourceStart": src_s, "sourceEnd": src_e})

                c_res = props.get("Resolution")
                if tl_res and c_res and str(c_res) != tl_res:
                    res_mismatch.append({**entry(), "clipRes": c_res, "timelineRes": tl_res})

                c_fps = props.get("FPS")
                if c_fps is not None:
                    cf = parse_fps(c_fps, tl_fps)
                    if abs(cf - tl_fps) > 0.01:
                        fps_mismatch.append({**entry(), "clipFps": cf, "timelineFps": tl_fps})

                takes = int(safe(it.GetTakesCount, 0) or 0)
                if takes > 0:
                    active_takes.append({
                        **entry(),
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


def _take_source(mpi: Any, tl_fps: float, props_cache: Dict[Any, Dict[str, Any]]) -> _TakeSource:
    props = _clip_props(mpi, props_cache)
    return _TakeSource(
        mpi=mpi,
        uid=safe(mpi.GetUniqueId),
        path=props.get("File Path") or "",
        fps=parse_fps(props.get("FPS"), tl_fps),
        start_tc=props.get("Start TC"),
        is_still=is_still_clip(props),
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


def _check_take_entry(index: int, entry: Dict[str, Any]) -> None:
    flag(entry, "useLeftOffset", False)
    for key in ("startFrame", "endFrame"):
        val = entry.get(key)
        if val is not None and type(val) is not int and not (isinstance(val, float) and val.is_integer()):
            raise ServalError(f"Mapping #{index}: {key} must be a whole frame number, got {val!r}", code="INVALID_PARAMS")
    if entry.get("endFrame") is not None and entry.get("startFrame") is None:
        raise ServalError(
            f"Mapping #{index}: endFrame needs startFrame",
            code="INVALID_PARAMS",
            fix="Add startFrame, the first source frame of the take (0 for a still).",
        )


def _already_conformed(cur_mpi: Any, cur_props: Dict[str, Any], src: _TakeSource) -> bool:
    if safe(cur_mpi.GetUniqueId) == src.uid:
        return True
    cur_path = cur_props.get("File Path") or ""
    return bool(src.path and cur_path and os.path.realpath(cur_path) == os.path.realpath(src.path))


def _take_range(
    entry: Dict[str, Any],
    cur_props: Dict[str, Any],
    src: _TakeSource,
    tl_fps: float,
    dur_before: Any,
    left_offset: Any,
) -> Tuple[Any, Any, Optional[int]]:
    sf = entry.get("startFrame")
    ef = entry.get("endFrame")
    if src.is_still:
        # Stills must pass explicit (start, end) or Resolve truncates them to 250 frames.
        if sf is None:
            sf = 0
        if ef is None:
            ef = int(sf) + int(round(dur_before))
        return sf, ef, None
    if sf is not None:
        return sf, ef, None
    cur_fps = parse_fps(cur_props.get("FPS"), tl_fps)
    cur_tc_frames = tc_to_frames_or_none(cur_props.get("Start TC"), cur_fps)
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
    link_objs: List[Any]
    linked_ids: List[str]
    negative_offset: Optional[int]


class _TakeOutcome(NamedTuple):
    ok: bool
    row: Dict[str, Any]
    saved_link_ids: Optional[List[str]]


def _plan_take(
    it: Any,
    cur_props: Dict[str, Any],
    entry: Dict[str, Any],
    src: _TakeSource,
    tl_fps: float,
) -> _TakePlan:
    start_before = safe(it.GetStart)
    end_before = safe(it.GetEnd)
    dur_before = safe(it.GetDuration) or 0
    left_offset = safe(it.GetLeftOffset) or 0

    # AddTake returns False when RetimeProcess != 0 or speed != 100%.
    # Resolve reports Percentage == 0.0 for stills.
    pct = _retime_pct(it, src.is_still)
    warnings: List[str] = []
    if pct is not None:
        warnings.append(f"retimed_clip(percentage={pct}); AddTake may return False")

    sf, ef, negative_offset = _take_range(entry, cur_props, src, tl_fps, dur_before, left_offset)
    if negative_offset is not None:
        warnings.append(f"negative_start_tc_offset(calc_left={negative_offset}); new media starts after proxy in-point")
    elif sf is None:
        warnings.append("no_tc_alignment; the take starts at the first frame of the new media (pass startFrame or useLeftOffset=true)")

    link_objs, linked_ids = _link_group(it)
    row = {
        "id": safe(it.GetUniqueId),
        "name": safe(it.GetName),
        "start": start_before,
        "end": end_before,
        "leftOffset": left_offset,
        "newMediaName": safe(src.mpi.GetName),
        "newMediaId": src.uid,
        "startFrame": sf,
        "endFrame": ef,
        "isStill": src.is_still,
        "linkedGroupSize": len(linked_ids),
        "warnings": warnings,
    }
    return _TakePlan(row, link_objs, linked_ids, negative_offset)


def _apply_take(tl: Any, it: Any, src: _TakeSource, plan: _TakePlan, options: _TakeOptions) -> _TakeOutcome:
    link_objs = plan.link_objs
    # AddTake on a linked item overwrites its linked audio.
    unlinked = False
    if options.unlink_audio and len(link_objs) > 1:
        unlinked = bool(safe(lambda: tl.SetClipsLinked(link_objs, False), False))

    error = "AddTake returned False"
    try:
        added = _add_take(it, src.mpi, plan.row["startFrame"], plan.row["endFrame"], options.allow_tail_fallback)
    except Exception as exc:
        added, error = False, f"AddTake raised {type(exc).__name__}: {exc}"
    if not added:
        if unlinked:
            safe(lambda: tl.SetClipsLinked(link_objs, True))
        return _TakeOutcome(False, {**plan.row, "error": error}, None)

    warnings = list(plan.row["warnings"])
    selected_idx = _select_last_take(it, warnings) if options.select_new else None
    if options.color_after:
        safe(lambda: it.SetClipColor(str(options.color_after)))

    start_before, end_before = plan.row["start"], plan.row["end"]
    start_after = safe(it.GetStart)
    end_after = safe(it.GetEnd)

    # Resolve 21.2.1 clamps 1-frame stills after AddTake/SelectTakeByIndex (e.g. to 1f).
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
        "id": plan.row["id"],
        "nameBefore": plan.row["name"],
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
    tl = get_timeline(resolve, spec.get("timeline"), proj=proj)
    tl_fps = timeline_fps(tl, proj)
    mappings = require_list(spec, "mappings", "add_take_conform")
    skip_if_matched = flag(spec, "skipIfMatched", True)
    options = _TakeOptions(
        unlink_audio=flag(spec, "unlinkAudio", True),
        select_new=flag(spec, "selectNewTake", True),
        allow_tail_fallback=flag(spec, "allowTailFallback", False),
        restore_still_range=flag(spec, "restoreStillRange", True),
        color_after=spec.get("colorAfter"),
    )
    limit = spec.get("limit")
    for m_idx, entry in enumerate(mappings):
        if isinstance(entry, dict):
            _check_take_entry(m_idx, entry)

    mp_index = MediaPoolIndex(mp)
    transitions_before = _count_transitions(tl)
    props_cache: Dict[Any, Dict[str, Any]] = {}

    planned: List[Dict[str, Any]] = []
    succeeded: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    saved_link_groups: List[List[str]] = []

    take_limit = int(limit) if limit is not None else None
    takes_attempted = 0

    def _lookup_failed(exc: Exception, m_idx: int, target: Any) -> None:
        pending = pending_marker(exc)
        row = {"mappingIndex": m_idx, "target": target}
        if pending:
            planned.append({**row, **pending})
        else:
            failed.append({**row, "error": str(exc)})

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
        except StaleHandleError:
            raise
        except Exception as exc:
            _lookup_failed(exc, m_idx, target_sel)
            continue

        # AddTake fails on transitions or corrupts them.
        items = [
            (it, mpi)
            for it in raw_items
            if not _is_transition_item(it) and (mpi := safe(it.GetMediaPoolItem)) is not None
        ]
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
            _lookup_failed(exc, m_idx, target_sel)
            continue
        src = _take_source(new_mpi, tl_fps, props_cache)

        for it, cur_mpi in items:
            if _take_limit_reached():
                break
            cur_props = _clip_props(cur_mpi, props_cache)
            if skip_if_matched and _already_conformed(cur_mpi, cur_props, src):
                skipped.append({"id": safe(it.GetUniqueId), "name": safe(it.GetName), "reason": "already_conformed"})
                continue

            takes_attempted += 1
            plan = _plan_take(it, cur_props, entry, src, tl_fps)
            if plan.negative_offset is not None and not options.allow_tail_fallback:
                if dry_run and may_appear("in_point", target_sel):
                    planned.append({**plan.row, **marker("in_point")})
                    continue
                failed.append({
                    **plan.row,
                    "error": f"Computed negative startFrame ({plan.negative_offset}); new media starts after proxy in-point (pass allowTailFallback=true or explicit startFrame to override)",
                })
                continue
            if dry_run:
                planned.append(plan.row)
                continue

            outcome = _apply_take(tl, it, src, plan, options)
            if not outcome.ok:
                failed.append(outcome.row)
                continue
            if outcome.saved_link_ids is not None:
                saved_link_groups.append(outcome.saved_link_ids)
            succeeded.append(outcome.row)

    base: Dict[str, Any] = {
        "dryRun": dry_run,
        "ok": not failed,
        "timeline": safe(tl.GetName),
        ("wouldConform" if dry_run else "succeededCount"): len(planned if dry_run else succeeded),
        "skippedCount": len(skipped),
        "failedCount": len(failed),
        "transitionsBefore": transitions_before,
    }
    if dry_run:
        return {**base, "plan": planned, "skipped": skipped, "failed": failed}

    transitions_after = _count_transitions(tl)
    return {
        **base,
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
            failed.append({"id": safe(it.GetUniqueId), "name": safe(it.GetName), "error": "FinalizeTake returned False"})

    restored_groups = 0
    if restore_groups:
        id_map = items_by_id(tl, ("video", "audio"))
        for grp in restore_groups:
            objs = [id_map[str(i)] for i in grp if str(i) in id_map]
            if len(objs) >= 2 and bool(safe(lambda g=objs: tl.SetClipsLinked(g, True), False)):
                restored_groups += 1
            else:
                failed.append({"linkGroup": grp, "error": "SetClipsLinked failed, or fewer than two of these clips are on the timeline"})

    return {
        "dryRun": False,
        "ok": not failed,
        "timeline": safe(tl.GetName),
        "finalized": finalized,
        "failedCount": len(failed),
        "failed": failed,
        "restoredLinkGroups": restored_groups,
    }


