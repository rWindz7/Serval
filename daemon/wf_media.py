from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

from resolve_core import (
    ServalError,
    _as_current_timeline,
    _find_folder_by_path,
    _get_project,
    _get_timeline,
    _iter_values,
    _parse_fps,
    _require,
    _require_list,
    _require_object,
    _resolve_target_items,
    _safe,
    _timeline_fps,
    _track_label,
    _tracks,
)
from media_pool import (
    _is_still_clip,
    _is_compound_clip,
    _clip_prop,
    MediaPoolIndex,
    _mpi_frames,
    _mpi_duration_frames,
)


def _estimate_append_duration_tl(entry: Dict[str, Any], mpi: Any, tl_fps: float) -> float:
    clip_fps = _parse_fps(_clip_prop(mpi, "FPS"), tl_fps)
    scale = (tl_fps / clip_fps) if clip_fps > 0 else 1.0
    if entry.get("startFrame") is not None and entry.get("endFrame") is not None:
        src_dur = max(1.0, float(entry["endFrame"]) - float(entry["startFrame"]))
        return max(1.0, src_dur * scale)
    frames = _mpi_frames(mpi) or _mpi_duration_frames(mpi, clip_fps)
    return max(1.0, float(frames) * scale) if frames else 1.0


def _track_occupancy(tl: Any) -> Tuple[Dict[Tuple[str, int], List[Tuple[float, float]]], Dict[Tuple[str, int], Set[int]]]:
    occupied: Dict[Tuple[str, int], List[Tuple[float, float]]] = {}
    existing_starts: Dict[Tuple[str, int], Set[int]] = {}
    for tt, ti, track_items in _tracks(tl, ("video", "audio")):
        ivals = []
        starts = set()
        for it in track_items:
            s = _safe(it.GetStart)
            e = _safe(it.GetEnd)
            if s is not None and e is not None:
                ivals.append((float(s), float(e)))
                starts.add(int(round(float(s))))
        occupied[(tt, ti)] = ivals
        existing_starts[(tt, ti)] = starts
    return occupied, existing_starts


def _append_tracks(media_type: Any, mpi: Any, ti: int) -> Tuple[str, List[Tuple[str, int]]]:
    if media_type is not None:
        tt = "audio" if int(media_type) == 2 else "video"
        return tt, [(tt, ti)]
    clip_type = str(_clip_prop(mpi, "Type") or "").strip().lower()
    if clip_type == "audio":
        return "audio", [("audio", ti)]
    if _is_still_clip(clip_type, str(_clip_prop(mpi, "File Path") or ""), _clip_prop(mpi, "Frames")):
        return "video", [("video", ti)]
    # Unset mediaType appends both video and audio in Resolve — check BOTH tracks!
    return "video", [("video", ti), ("audio", ti)]


def _appended_row(it: Any) -> Dict[str, Any]:
    return {
        "id": _safe(it.GetUniqueId),
        "name": _safe(it.GetName),
        "start": _safe(it.GetStart),
        "end": _safe(it.GetEnd),
        "duration": _safe(it.GetDuration),
    }


def _append_chained(mp: Any, resolved_infos: List[Tuple[Dict[str, Any], Tuple[str, int]]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    live_cursors: Dict[Tuple[str, int], float] = {}
    for info, track_key in resolved_infos:
        cur_info = dict(info)
        if cur_info.get("recordFrame") is None and track_key in live_cursors:
            cur_info["recordFrame"] = live_cursors[track_key]
        added = _iter_values(mp.AppendToTimeline([cur_info]))
        if not added:
            raise ServalError("AppendToTimeline returned empty while chaining", code="WORKFLOW_ERROR")
        row = _appended_row(added[0])
        if row["end"] is not None:
            live_cursors[track_key] = float(row["end"])
        rows.append(row)
    return rows


def op_batch_append(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    tl = _get_timeline(resolve, spec.get("timeline"))
    tl_fps = _timeline_fps(tl, proj)
    entries = _require_list(spec, "clips", "batch_append")

    check_collisions = bool(spec.get("checkCollisions", True))
    chain_from_end = bool(spec.get("chainFromEnd", False))
    skip_existing_starts = bool(spec.get("skipExistingStarts", False))
    chunk_size = max(1, min(int(spec.get("chunkSize", 200)), 250))

    mp_index = MediaPoolIndex(mp)

    occupied, existing_starts = _track_occupancy(tl)

    tl_end_default = float(_safe(tl.GetEndFrame, 0) or 0)
    plan_cursors: Dict[Tuple[str, int], float] = {}

    plan: List[Dict[str, Any]] = []
    collisions: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    resolved_infos: List[Tuple[Dict[str, Any], Tuple[str, int]]] = []

    for idx, entry in enumerate(entries):
        if isinstance(entry, str):
            entry = {"mediaName": entry}
        if not isinstance(entry, dict):
            raise ServalError(f"Clip entry #{idx} must be a JSON object or string", code="INVALID_PARAMS")
        mpi = mp_index.find_entry(entry)
        ti = int(entry.get("trackIndex", 1))
        tt, check_tracks = _append_tracks(entry.get("mediaType"), mpi, ti)
        track_key = (tt, ti)
        rec = entry.get("recordFrame")
        if rec is None and chain_from_end:
            eff_rec: Optional[float] = plan_cursors.get(track_key, tl_end_default)
        elif rec is not None:
            eff_rec = float(rec)
        else:
            eff_rec = None

        if skip_existing_starts and eff_rec is not None and int(round(eff_rec)) in existing_starts.get(track_key, set()):
            skipped.append({"index": idx, "track": _track_label(tt, ti), "recordFrame": eff_rec, "reason": "start_already_present"})
            continue

        est_dur = _estimate_append_duration_tl(entry, mpi, tl_fps)
        if eff_rec is not None:
            rec_f = float(eff_rec)
            rec_end = rec_f + est_dur
            if check_collisions:
                for chk_tt, chk_ti in check_tracks:
                    for os_, oe_ in occupied.get((chk_tt, chk_ti), []):
                        if rec_f < oe_ and rec_end > os_:
                            collisions.append({
                                "index": idx,
                                "mediaName": _safe(mpi.GetName),
                                "track": _track_label(chk_tt, chk_ti),
                                "recordFrame": rec_f,
                                "estimatedEnd": rec_end,
                                "conflictsWith": [os_, oe_],
                            })
                            break
            for chk_tt, chk_ti in check_tracks:
                occupied.setdefault((chk_tt, chk_ti), []).append((rec_f, rec_end))
                existing_starts.setdefault((chk_tt, chk_ti), set()).add(int(round(rec_f)))
            plan_cursors[track_key] = rec_end

        info: Dict[str, Any] = {"mediaPoolItem": mpi}
        for k in ("startFrame", "endFrame", "mediaType", "trackIndex", "recordFrame"):
            if k in entry and entry[k] is not None:
                info[k] = entry[k]
        resolved_infos.append((info, track_key))
        plan.append({
            "index": idx,
            "mediaName": _safe(mpi.GetName),
            "track": _track_label(tt, ti),
            "recordFrame": eff_rec if chain_from_end else rec,
            "estimatedDuration": round(est_dur, 2),
            "startFrame": entry.get("startFrame"),
            "endFrame": entry.get("endFrame"),
            "mediaType": entry.get("mediaType"),
        })

    if dry_run:
        return {
            "dryRun": True,
            "timeline": _safe(tl.GetName),
            "wouldAppend": len(plan),
            "skipped": len(skipped),
            "collisions": collisions,
            "plan": plan[:100],
        }

    if check_collisions and collisions:
        raise ServalError(
            f"Aborted batch_append: {len(collisions)} target-track collision(s) detected "
            f"(first: {collisions[0]}). Pass checkCollisions=false to override.",
            code="TRACK_COLLISION",
            details={"collisions": collisions[:25]},
        )

    with _as_current_timeline(proj, tl):
        if chain_from_end:
            appended_report = _append_chained(mp, resolved_infos)
        else:
            raw_infos = [info for info, _ in resolved_infos]
            appended_report = [
                _appended_row(it)
                for i in range(0, len(raw_infos), chunk_size)
                for it in _iter_values(mp.AppendToTimeline(raw_infos[i : i + chunk_size]))
            ]

    return {
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "appended": len(appended_report),
        "skipped": len(skipped),
        "items": appended_report[:100],
    }


def op_batch_move_clips(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    moves = _require_list(spec, "moves", "batch_move_clips")

    chunk_size = max(1, min(int(spec.get("chunkSize", 60)), 60))
    mp_index = MediaPoolIndex(mp)

    validated: List[Tuple[str, bool, bool, List[Any], Set[str], int]] = []
    for idx, m in enumerate(moves):
        _require_object(m, f"Move entry #{idx}")
        target_path = _require(m, "targetFolder", non_empty_str=True, where="")
        create_folder = bool(m.get("createFolder", True))
        clip_objs = []
        for cid in m.get("clipIds") or []:
            clip_objs.append(mp_index.find(media_id=str(cid)))
        for cname in m.get("clipNames") or []:
            clip_objs.append(mp_index.find(media_name=str(cname)))
        if not clip_objs:
            raise ServalError(f"No clips specified for move to {target_path!r}", code="INVALID_PARAMS")

        folder_exists = True
        try:
            _find_folder_by_path(mp, target_path, create=False)
        except ServalError:
            folder_exists = False
            if not create_folder:
                raise ServalError(
                    f"Target MediaPool folder does not exist and createFolder=false: {target_path!r}",
                    code="FOLDER_NOT_FOUND",
                    fix="Set createFolder=true or create the target bin first.",
                )

        wanted_ids: Set[str] = set()
        unverifiable = 0
        for c in clip_objs:
            u = _safe(c.GetUniqueId)
            if u:
                wanted_ids.add(str(u))
            else:
                unverifiable += 1
        validated.append((target_path, create_folder, folder_exists, clip_objs, wanted_ids, unverifiable))

    report = []
    for target_path, create_folder, folder_exists, clip_objs, wanted_ids, unverifiable in validated:
        if dry_run:
            report.append({
                "targetFolder": target_path,
                "folderExists": folder_exists,
                "wouldCreate": (not folder_exists) and create_folder,
                "clipCount": len(clip_objs),
                "chunks": (len(clip_objs) + chunk_size - 1) // chunk_size,
            })
            continue

        target_folder = _find_folder_by_path(mp, target_path, create=create_folder)
        for i in range(0, len(clip_objs), chunk_size):
            batch = clip_objs[i : i + chunk_size]
            mp.MoveClips(batch, target_folder)

        # Independent UUID readback from target folder (MoveClips can silently skip items)
        landed_ids = {
            str(_safe(c.GetUniqueId))
            for c in _iter_values(_safe(target_folder.GetClipList))
            if _safe(c.GetUniqueId)
        }
        missing = sorted(wanted_ids - landed_ids)
        row: Dict[str, Any] = {
            "targetFolder": target_path,
            "requested": len(clip_objs),
            "verifiedLanded": len(wanted_ids) - len(missing),
            "missingIds": missing,
            "verified": (len(missing) == 0) and (unverifiable == 0),
        }
        if unverifiable:
            row["unverifiableCount"] = unverifiable
        report.append(row)

    return {"dryRun": dry_run, "moves": report}


def op_set_color_space_batch(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    prop = str(spec.get("property", "Input Color Space"))
    if prop not in ("Input Color Space", "IDT"):
        raise ServalError("property must be 'Input Color Space' or 'IDT'", code="INVALID_PARAMS")

    items = _require_list(spec, "items", "set_color_space_batch")

    mp_index = MediaPoolIndex(mp)

    validated: List[Tuple[Any, str, Dict[str, Any]]] = []
    for idx, entry in enumerate(items):
        _require_object(entry, f"Item #{idx}")
        want = _require(entry, "value", str, where="")
        mpi = mp_index.find_entry(entry)
        before = _clip_prop(mpi, prop)
        row = {
            "mediaId": _safe(mpi.GetUniqueId),
            "name": _safe(mpi.GetName),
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
        after = _clip_prop(mpi, prop)
        verified = ok and (after == want)
        if not verified:
            mismatches += 1
        results.append({**row, "ok": ok, "after": after, "verified": verified})

    return {
        "dryRun": False,
        "property": prop,
        "updated": len(results) - mismatches,
        "mismatches": mismatches,
        "results": results,
    }


def op_rename_bin(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    folder_path = _require(spec, "path", non_empty_str=True, where="")
    new_name = _require(spec, "name", non_empty_str=True, where="").strip()
    if "/" in new_name or "\\" in new_name:
        raise ServalError(
            f"Folder name {new_name!r} must not contain path separators ('/' or '\\\\')",
            code="INVALID_PARAMS",
        )
    parts = [p for p in folder_path.strip("/").split("/") if p]
    if not parts or (len(parts) == 1 and parts[0].lower() == "master"):
        raise ServalError("Cannot rename the root 'Master' MediaPool folder", code="INVALID_PARAMS")

    folder = _find_folder_by_path(mp, folder_path, create=False)
    old_name = _safe(folder.GetName)
    if dry_run:
        return {"dryRun": True, "path": folder_path, "oldName": old_name, "newName": new_name}
    ok = bool(folder.SetName(new_name))
    after = _safe(folder.GetName)
    return {
        "dryRun": False,
        "path": folder_path,
        "oldName": old_name,
        "newName": new_name,
        "ok": ok,
        "after": after,
        "verified": ok and (after == new_name),
    }


def op_decompose_compound(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    tl = _get_timeline(resolve, spec.get("timeline"))
    raw_items = _resolve_target_items(tl, spec.get("target"))
    decompose_linked = bool(spec.get("decomposeLinked", False))

    compounds: List[Tuple[Any, Any, Any, List[str]]] = []
    skipped_non_compounds: List[Dict[str, Any]] = []
    for it in raw_items:
        uid = _safe(it.GetUniqueId)
        name = _safe(it.GetName)
        mpi = _safe(it.GetMediaPoolItem)
        clip_type = _clip_prop(mpi, "Type") if mpi is not None else None
        if mpi is None or not _is_compound_clip(clip_type):
            skipped_non_compounds.append({
                "id": uid,
                "name": name,
                "type": clip_type or _safe(it.GetType),
                "reason": "not_compound_clip",
            })
            continue
        linked_uids: List[str] = []
        if decompose_linked:
            for lk in _iter_values(_safe(it.GetLinkedItems)):
                luid = _safe(lk.GetUniqueId)
                if luid:
                    linked_uids.append(str(luid))
        compounds.append((it, uid, name, linked_uids))

    skipped_report: Dict[str, Any] = {}
    if skipped_non_compounds:
        skipped_report = {
            "skippedNonCompounds": skipped_non_compounds,
            "warnings": [f"skipped_{len(skipped_non_compounds)}_non_compound_items"],
        }

    if dry_run:
        return {
            "dryRun": True,
            "timeline": _safe(tl.GetName),
            "decomposeLinked": decompose_linked,
            "wouldDecompose": len(compounds),
            "targets": [{"id": uid, "name": name} for _, uid, name, _ in compounds],
            **skipped_report,
        }

    results = []
    already_decomposed: Set[str] = set()
    for it, uid, name, linked_uids in compounds:
        uid_str = str(uid) if uid else None
        if uid_str and uid_str in already_decomposed:
            continue
        ok = bool(it.DecomposeInPlace(decompose_linked))
        if ok:
            if uid_str:
                already_decomposed.add(uid_str)
            if decompose_linked:
                already_decomposed.update(linked_uids)
        results.append({"id": uid, "name": name, "ok": ok})

    return {
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "decomposed": sum(1 for r in results if r["ok"]),
        "failed": sum(1 for r in results if not r["ok"]),
        "results": results,
        **skipped_report,
    }
