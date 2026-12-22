from __future__ import annotations

import math
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from batch_preview import marker, may_appear
from media_pool import MediaPoolIndex, append_infos, clip_frame_count, clip_prop, clip_props, compound_of, is_compound_clip, is_still_clip
from resolve_core import (
    ServalError,
    Unmet,
    as_current_timeline,
    find_folder_by_path,
    flag,
    get_project,
    get_timeline,
    iter_tracks,
    iter_values,
    parse_fps,
    require,
    require_list,
    require_object,
    resolve_target_items,
    safe,
    timeline_fps,
    track_label,
)


_UNKNOWN_LENGTH_FIX = "Set startFrame and endFrame on stills: Resolve picks their length otherwise, so the overlap cannot be ruled out."


def _chunk_size(spec: Dict[str, Any], default: int, most: int) -> int:
    return default if spec.get("chunkSize") is None else max(1, min(require(spec, "chunkSize", int), most))


def _estimate_append_duration_tl(entry: Dict[str, Any], props: Dict[str, Any], tl_fps: float) -> float:
    """Timeline frames the clip will take, or infinity when only Resolve knows."""
    start, end = entry.get("startFrame"), entry.get("endFrame")
    if (start is None or end is None) and is_still_clip(props):
        return math.inf
    clip_fps = parse_fps(props.get("FPS"), tl_fps)
    if end is None:
        end = clip_frame_count(props, clip_fps)
    if end is None:
        return math.inf
    # Clips sit on whole frames. Halves round up, so that a clip that may be a frame longer still counts as a collision.
    return max(1.0, float(math.floor((float(end) - float(start or 0)) * (tl_fps / clip_fps) + 0.5)))


def _known(frame: float) -> Optional[float]:
    return frame if math.isfinite(frame) else None


_Interval = Tuple[float, float, Optional[str]]  # start, end, and the need (see batch_preview) that an earlier op must meet to change them


def _track_occupancy(tl: Any) -> Tuple[Dict[Tuple[str, int], List[_Interval]], Dict[Tuple[str, int], Set[int]]]:
    occupied: Dict[Tuple[str, int], List[_Interval]] = {}
    existing_starts: Dict[Tuple[str, int], Set[int]] = {}
    for tt, ti, track_items in iter_tracks(tl, ("video", "audio")):
        ivals = []
        starts = set()
        for it in track_items:
            s = safe(it.GetStart)
            e = safe(it.GetEnd)
            if s is not None and e is not None:
                ivals.append((float(s), float(e), "slot"))
                starts.add(int(round(float(s))))
        occupied[(tt, ti)] = ivals
        existing_starts[(tt, ti)] = starts
    return occupied, existing_starts


def _is_audio_only(props: Dict[str, Any]) -> bool:
    # Type is localized, so read it only when the language-independent properties are missing.
    if "Resolution" in props and "Video Codec" in props:
        return not props["Resolution"] and not props["Video Codec"]
    return str(props.get("Type") or "").strip().lower() == "audio"


def _append_tracks(media_type: Any, props: Dict[str, Any], ti: int) -> List[Tuple[str, int]]:
    if media_type is not None:
        return [("audio" if media_type == 2 else "video", ti)]
    if _is_audio_only(props):
        return [("audio", ti)]
    if is_still_clip(props) or str(props.get("Audio Ch")).strip() == "0":
        return [("video", ti)]
    # Resolve appends both video and audio when mediaType is unset.
    return [("video", ti), ("audio", ti)]


def _appended_row(it: Any) -> Dict[str, Any]:
    return {
        "id": safe(it.GetUniqueId),
        "name": safe(it.GetName),
        "start": safe(it.GetStart),
        "end": safe(it.GetEnd),
        "duration": safe(it.GetDuration),
    }


def _append(mp: Any, infos: List[Dict[str, Any]], requested: int, done: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows = [_appended_row(it) for it in iter_values(mp.AppendToTimeline(infos)) if it is not None]
    if len(rows) < len(infos):
        done = done + rows
        raise ServalError(
            f"AppendToTimeline placed {len(rows)} of {len(infos)} clip(s)",
            code="WORKFLOW_ERROR",
            fix="The clips in details.items are already on the timeline; leave them out when you retry.",
            details={"requested": requested, "appended": len(done), "items": done[:100]},
        )
    return rows


def _append_chained(mp: Any, resolved_infos: List[Tuple[Dict[str, Any], List[Tuple[str, int]]]], tl_end: float) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    live_cursors: Dict[Tuple[str, int], float] = {}
    for info, tracks in resolved_infos:
        cur_info = dict(info)
        if cur_info.get("recordFrame") is None:
            cur_info["recordFrame"] = max(live_cursors.get(key, tl_end) for key in tracks)
        row = _append(mp, [cur_info], len(resolved_infos), rows)[0]
        if row["end"] is not None:
            live_cursors.update(dict.fromkeys(tracks, float(row["end"])))
        rows.append(row)
    return rows


def op_batch_append(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    infos = append_infos(mp, require_list(spec, "clips", "batch_append"))
    tl = get_timeline(resolve, spec.get("timeline"), proj=proj)
    tl_fps = timeline_fps(tl, proj)

    check_collisions = flag(spec, "checkCollisions", True)
    chain_from_end = flag(spec, "chainFromEnd", False)
    skip_existing_starts = flag(spec, "skipExistingStarts", False)
    chunk_size = _chunk_size(spec, 200, 250)
    occupied, existing_starts = _track_occupancy(tl)

    tl_end_default = float(max(safe(tl.GetEndFrame, 0) or 0, safe(tl.GetStartFrame, 0) or 0))
    plan_cursors: Dict[Tuple[str, int], float] = {}
    plan_end = tl_end_default
    needs: Set[Optional[str]] = set()

    plan: List[Dict[str, Any]] = []
    collisions: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    resolved_infos: List[Tuple[Dict[str, Any], List[Tuple[str, int]]]] = []

    for idx, info in enumerate(infos):
        mpi = info["mediaPoolItem"]
        props = clip_props(mpi)
        tracks = _append_tracks(info.get("mediaType"), props, info.get("trackIndex", 1))
        track = track_label(*tracks[0])
        rec = info.get("recordFrame")
        need = "range" if rec is None else None
        if rec is not None:
            eff_rec = float(rec)
        elif chain_from_end:
            eff_rec = max(plan_cursors.get(key, tl_end_default) for key in tracks)
        else:
            eff_rec = plan_end  # Resolve puts it after everything else.
        start = int(round(eff_rec)) if math.isfinite(eff_rec) else None

        if skip_existing_starts and start in existing_starts.get(tracks[0], set()):
            skipped.append({"index": idx, "track": track, "recordFrame": eff_rec, "reason": "start_already_present"})
            continue

        est_dur = _estimate_append_duration_tl(info, props, tl_fps)
        rec_end = eff_rec + est_dur
        for key in tracks:
            conflicts = [iv for iv in occupied.get(key, []) if eff_rec < iv[1] and rec_end > iv[0]]
            if check_collisions and conflicts:
                collision = {
                    "index": idx,
                    "mediaName": safe(mpi.GetName),
                    "track": track_label(*key),
                    "recordFrame": eff_rec,
                    "estimatedEnd": _known(rec_end),
                    "conflictsWith": [conflicts[0][0], _known(conflicts[0][1])],
                }
                if math.inf in (rec_end, conflicts[0][1]):
                    collision["fix"] = _UNKNOWN_LENGTH_FIX
                collisions.append(collision)
                needs.update(need or iv[2] for iv in conflicts)
        for key in tracks:
            occupied.setdefault(key, []).append((eff_rec if start is not None else tl_end_default, rec_end, need))
            if start is not None:
                existing_starts.setdefault(key, set()).add(start)
            plan_cursors[key] = rec_end
        plan_end = max(plan_end, rec_end)

        resolved_infos.append((info, tracks))
        plan.append({
            "index": idx,
            "mediaName": safe(mpi.GetName),
            "track": track,
            "recordFrame": _known(eff_rec) if chain_from_end else rec,
            "estimatedDuration": _known(round(est_dur, 2)),
            "startFrame": info.get("startFrame"),
            "endFrame": info.get("endFrame"),
            "mediaType": info.get("mediaType"),
        })

    if dry_run:
        pending = bool(needs) and all(n and may_appear(n) for n in needs)
        return {
            "dryRun": True,
            "ok": pending or not collisions,
            **(marker("slot") if pending else {}),
            "timeline": safe(tl.GetName),
            "wouldAppend": len(plan),
            "skippedCount": len(skipped),
            "skipped": skipped,
            "collisions": collisions,
            "plan": plan[:100],
        }

    if check_collisions and collisions:
        raise ServalError(
            f"Aborted batch_append: {len(collisions)} target-track collision(s) detected "
            f"(first: {collisions[0]}). Pass checkCollisions=false to override.",
            code="TRACK_COLLISION",
            fix=next((c["fix"] for c in collisions if "fix" in c), None),
            details={"collisions": collisions[:25]},
        )

    with as_current_timeline(proj, tl):
        if chain_from_end:
            appended_report = _append_chained(mp, resolved_infos, tl_end_default)
        else:
            raw_infos = [info for info, _ in resolved_infos]
            appended_report = []
            for i in range(0, len(raw_infos), chunk_size):
                appended_report += _append(mp, raw_infos[i : i + chunk_size], len(raw_infos), appended_report)

    return {
        "dryRun": False,
        "timeline": safe(tl.GetName),
        "appended": len(appended_report),
        "skippedCount": len(skipped),
        "skipped": skipped,
        "items": appended_report[:100],
    }


class _FolderMove(NamedTuple):
    target_path: str
    create_folder: bool
    folder_exists: bool
    clips: List[Any]
    wanted_ids: Set[str]
    unverifiable: int


def op_batch_move_clips(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    moves = require_list(spec, "moves", "batch_move_clips")

    chunk_size = _chunk_size(spec, 60, 60)
    mp_index = MediaPoolIndex(mp)

    validated: List[_FolderMove] = []
    for idx, m in enumerate(moves):
        require_object(m, f"Move entry #{idx}")
        target_path = require(m, "targetFolder", non_empty_str=True)
        create_folder = flag(m, "createFolder", True)
        clip_objs = []
        for cid in m.get("clipIds") or []:
            clip_objs.append(mp_index.find(media_id=str(cid)))
        for cname in m.get("clipNames") or []:
            clip_objs.append(mp_index.find(media_name=str(cname)))
        if not clip_objs:
            raise ServalError(f"No clips specified for move to {target_path!r}", code="INVALID_PARAMS")

        folder_exists = True
        try:
            find_folder_by_path(mp, target_path, create=False)
        except ServalError as exc:
            if exc.code != "FOLDER_NOT_FOUND":
                raise
            folder_exists = False
            if not create_folder:
                raise Unmet(
                    f"Target MediaPool folder does not exist and createFolder=false: {target_path!r}",
                    code="FOLDER_NOT_FOUND",
                    kind="folder",
                    fix="Set createFolder=true or create the target bin first.",
                )

        uids = [safe(c.GetUniqueId) for c in clip_objs]
        validated.append(
            _FolderMove(target_path, create_folder, folder_exists, clip_objs, {str(u) for u in uids if u}, sum(1 for u in uids if not u))
        )

    if dry_run:
        return {
            "dryRun": True,
            "moves": [
                {
                    "targetFolder": mv.target_path,
                    "folderExists": mv.folder_exists,
                    "wouldCreate": (not mv.folder_exists) and mv.create_folder,
                    "clipCount": len(mv.clips),
                    "chunks": (len(mv.clips) + chunk_size - 1) // chunk_size,
                }
                for mv in validated
            ],
        }

    report = []
    for mv in validated:
        target_folder = find_folder_by_path(mp, mv.target_path, create=mv.create_folder)
        for i in range(0, len(mv.clips), chunk_size):
            mp.MoveClips(mv.clips[i : i + chunk_size], target_folder)

        # MoveClips can silently skip items.
        landed_ids = {str(u) for c in iter_values(safe(target_folder.GetClipList)) if (u := safe(c.GetUniqueId))}
        missing = sorted(mv.wanted_ids - landed_ids)
        row: Dict[str, Any] = {
            "targetFolder": mv.target_path,
            "requested": len(mv.clips),
            "verifiedLanded": len(mv.wanted_ids) - len(missing),
            "missingIds": missing,
            "verified": (len(missing) == 0) and (mv.unverifiable == 0),
        }
        if mv.unverifiable:
            row["unverifiableCount"] = mv.unverifiable
        report.append(row)

    return {"dryRun": False, "ok": all(row["verified"] for row in report), "moves": report}


def op_set_color_space_batch(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    prop = str(spec.get("property", "Input Color Space"))
    if prop not in ("Input Color Space", "IDT"):
        raise ServalError("property must be 'Input Color Space' or 'IDT'", code="INVALID_PARAMS")

    items = require_list(spec, "items", "set_color_space_batch")

    mp_index = MediaPoolIndex(mp)

    validated: List[Tuple[Any, str, Dict[str, Any]]] = []
    for idx, entry in enumerate(items):
        require_object(entry, f"Item #{idx}")
        want = require(entry, "value", str)
        mpi = mp_index.find_entry(entry)
        before = clip_prop(mpi, prop)
        row = {
            "mediaId": safe(mpi.GetUniqueId),
            "name": safe(mpi.GetName),
            "property": prop,
            "before": before,
            "target": want,
        }
        validated.append((mpi, want, row))

    if dry_run:
        return {"dryRun": True, "property": prop, "wouldUpdate": len(validated), "plan": [row for _, _, row in validated]}

    results = []
    mismatches = 0
    for mpi, want, row in validated:
        ok = bool(mpi.SetClipProperty(prop, want))
        after = clip_prop(mpi, prop)
        verified = ok and (after == want)
        if not verified:
            mismatches += 1
        results.append({**row, "ok": ok, "after": after, "verified": verified})

    return {
        "dryRun": False,
        "ok": not mismatches,
        "property": prop,
        "updated": len(results) - mismatches,
        "mismatches": mismatches,
        "results": results,
    }


def op_rename_bin(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    folder_path = require(spec, "path", non_empty_str=True)
    new_name = require(spec, "name", non_empty_str=True).strip()
    if "/" in new_name or "\\" in new_name:
        raise ServalError(
            f"Folder name {new_name!r} must not contain path separators ('/' or '\\\\')",
            code="INVALID_PARAMS",
        )
    parts = [p for p in folder_path.strip("/").split("/") if p]
    if not parts or (len(parts) == 1 and parts[0].lower() == "master"):
        raise ServalError("Cannot rename the root 'Master' MediaPool folder", code="INVALID_PARAMS")

    folder = find_folder_by_path(mp, folder_path, create=False)
    old_name = safe(folder.GetName)
    base: Dict[str, Any] = {"dryRun": dry_run, "path": folder_path, "oldName": old_name, "newName": new_name}
    if dry_run:
        return base
    ok = bool(folder.SetName(new_name))
    after = safe(folder.GetName)
    return {**base, "ok": ok, "after": after, "verified": ok and (after == new_name)}


def op_decompose_compound(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    tl = get_timeline(resolve, spec.get("timeline"))
    raw_items = resolve_target_items(tl, spec.get("target"))
    decompose_linked = flag(spec, "decomposeLinked", False)

    compounds: List[Tuple[Any, Any, Any]] = []
    linked_uids: Set[Any] = set()
    skipped_non_compounds: List[Dict[str, Any]] = []
    for it in raw_items:
        uid = safe(it.GetUniqueId)
        name = safe(it.GetName)
        if compound_of(it) is None:
            mpi = safe(it.GetMediaPoolItem)
            clip_type = clip_prop(mpi, "Type") if mpi is not None else None
            if not is_compound_clip(clip_type):
                skipped_non_compounds.append({
                    "id": uid,
                    "name": name,
                    "type": clip_type or safe(it.GetType),
                    "reason": "not_compound_clip",
                })
                continue
        if uid in linked_uids:
            continue
        if decompose_linked:
            linked_uids.update(u for lk in iter_values(safe(it.GetLinkedItems)) if (u := safe(lk.GetUniqueId)))
        compounds.append((it, uid, name))

    skipped_report: Dict[str, Any] = {}
    if skipped_non_compounds:
        skipped_report = {
            "skippedNonCompounds": skipped_non_compounds,
            "warnings": [f"skipped_{len(skipped_non_compounds)}_non_compound_items"],
        }

    if dry_run:
        return {
            "dryRun": True,
            "timeline": safe(tl.GetName),
            "decomposeLinked": decompose_linked,
            "wouldDecompose": len(compounds),
            "targets": [{"id": uid, "name": name} for _, uid, name in compounds],
            **skipped_report,
        }

    results = [{"id": uid, "name": name, "ok": bool(it.DecomposeInPlace(decompose_linked))} for it, uid, name in compounds]
    failed = [{"id": r["id"], "name": r["name"], "error": "DecomposeInPlace returned False"} for r in results if not r["ok"]]
    return {
        "dryRun": False,
        "ok": not failed,
        "timeline": safe(tl.GetName),
        "decomposed": len(results) - len(failed),
        "failedCount": len(failed),
        "failed": failed,
        "results": results,
        **skipped_report,
    }
