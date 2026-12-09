from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from resolve_core import ServalError, get_timeline, page_guard, resolve_target_items, safe, timeline_items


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
        uid = safe(it.GetUniqueId)
        name = safe(it.GetName)
        if require_node_graph:
            graph = safe(it.GetNodeGraph)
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


def items_op(
    method: str,
    args: Callable[[Dict[str, Any]], Tuple[Any, ...]] = lambda spec: (),
    *,
    node_graph: bool = False,
) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        items = resolve_target_items(get_timeline(resolve, spec.get("timeline")), spec.get("target"))
        call_args = args(spec)
        return _apply_to_items(items, lambda obj: getattr(obj, method)(*call_args), require_node_graph=node_graph)

    return run


def op_delete_clips(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    ripple = bool(spec.get("ripple", False))
    return {"ok": bool(tl.DeleteClips(items, ripple)), "count": len(items)}


def op_trim(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    linked = bool(spec.get("linked", True))
    subframe = bool(spec.get("subframe", False))
    has_start = spec.get("start") is not None
    has_end = spec.get("end") is not None
    has_dur = spec.get("duration") is not None
    results = []
    for it in items:
        r: Dict[str, Any] = {"id": safe(it.GetUniqueId)}
        cur_s = safe(it.GetStart)
        cur_e = safe(it.GetEnd)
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
        r["startAfter"] = safe(it.GetStart)
        r["endAfter"] = safe(it.GetEnd)
        results.append(r)
    return {"results": results}


def _move_position(spec: Dict[str, Any]) -> Dict[str, Any]:
    pos: Dict[str, Any] = {}
    if spec.get("trackIndex") is not None:
        pos["trackIndex"] = int(spec["trackIndex"])
    if spec.get("startFrame") is not None:
        pos["startFrame"] = float(spec["startFrame"])
    return pos


def op_move(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    pos = _move_position(spec)
    linked = bool(spec.get("linked", True))
    subframe = bool(spec.get("subframe", False))
    if len(items) == 1:
        ok = bool(items[0].SetPosition(pos, linked, subframe))
    else:
        ok = bool(tl.MoveItems(items, pos, linked, subframe))
    return {"ok": ok, "count": len(items)}


def op_move_items(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    raw_items = resolve_target_items(tl, spec.get("target"))
    items = [it for it in raw_items if safe(it.GetType) != "transition"]
    if not items:
        raise ServalError("move_items target resolved to no non-transition clips", code="TARGET_NOT_FOUND")
    pos = _move_position(spec)
    if "startFrame" not in pos:
        starts = [float(safe(it.GetStart)) for it in items if safe(it.GetStart) is not None]
        if starts:
            pos["startFrame"] = min(starts)
    move_linked_items = bool(spec.get("moveLinkedItems", spec.get("linked", False)))
    subframe = bool(spec.get("subframePrecision", spec.get("subframe", False)))
    ok = bool(tl.MoveItems(items, pos, move_linked_items, subframe))
    return {"ok": ok, "count": len(items), "position": pos, "moveLinkedItems": move_linked_items}


def op_add_transition(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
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
            created.append(safe(tr.GetUniqueId))
    return {"added": len(created), "ids": created}


def op_add_effect(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    added = 0
    for it in items:
        if it.AddEffect(spec["category"], spec["id"]) is not None:
            added += 1
    return {"added": added, "count": len(items)}


def op_set_clip_color(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    mapping = spec.get("mapping")
    if isinstance(mapping, dict):
        id_to_item: Dict[str, Any] = {}
        for it in timeline_items(tl):
            uid = safe(it.GetUniqueId)
            if uid:
                id_to_item[str(uid)] = it
        updated = 0
        skipped_generators = 0
        missing: List[str] = []
        failed_rows: List[Dict[str, Any]] = []
        for cid, color in mapping.items():
            it = id_to_item.get(str(cid))
            if it is None:
                missing.append(str(cid))
                continue
            if safe(it.GetType) == "generator":
                skipped_generators += 1
                continue
            if bool(it.SetClipColor(str(color))):
                updated += 1
            else:
                failed_rows.append({"id": str(cid), "error": "SetClipColor returned False"})
        out_col: Dict[str, Any] = {
            "ok": not missing and not failed_rows,
            "updated": updated,
            "total": len(mapping),
            "skippedGenerators": skipped_generators,
        }
        if missing:
            out_col["missing"] = missing
        if failed_rows:
            out_col["failedCount"] = len(failed_rows)
            out_col["failed"] = failed_rows
        if skipped_generators:
            out_col["note"] = "DaVinci Resolve generators (e.g. Solid Color, Text) do not support SetClipColor and were skipped."
        return out_col

    items = resolve_target_items(tl, spec.get("target"))
    color = spec["color"]
    non_gen = [it for it in items if safe(it.GetType) != "generator"]
    skipped_gen = len(items) - len(non_gen)
    res = _apply_to_items(non_gen, lambda it: it.SetClipColor(color))
    if skipped_gen:
        res["skippedGenerators"] = skipped_gen
        res["note"] = "DaVinci Resolve generators (e.g. Solid Color, Text) do not support SetClipColor and were skipped."
    return res


def op_add_marker(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    frame_id = spec["frame"]
    color = str(spec.get("color", "Blue"))
    name = str(spec.get("name", ""))
    note = str(spec.get("note", ""))
    dur = int(spec.get("duration", 1))
    custom = spec.get("customData")
    if "target" in spec and spec["target"] is not None:
        items = resolve_target_items(tl, spec["target"])
        return _apply_to_items(
            items,
            lambda it: it.AddMarker(frame_id, color, name, note, dur, custom)
            if custom is not None
            else it.AddMarker(frame_id, color, name, note, dur),
        )
    ok = bool(tl.AddMarker(frame_id, color, name, note, dur, custom) if custom is not None else tl.AddMarker(frame_id, color, name, note, dur))
    return {"ok": ok}


def op_delete_marker(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    frame_id = spec["frame"]
    if "target" in spec and spec["target"] is not None:
        items = resolve_target_items(tl, spec["target"])
        return _apply_to_items(items, lambda it: it.DeleteMarkerAtFrame(frame_id))
    return {"ok": bool(tl.DeleteMarkerAtFrame(frame_id))}


def op_normalize_audio(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    opts = spec.get("options")
    ok = bool(tl.NormalizeAudioLevel(items, opts) if opts else tl.NormalizeAudioLevel(items))
    return {"ok": ok, "count": len(items)}


def speed_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    opts: Dict[str, Any] = {"Percentage": float(spec["percentage"])}
    for k, api_k in (
        ("pitchCorrection", "PitchCorrection"),
        ("stretchKeyframes", "StretchKeyframesToFit"),
        ("ripple", "RippleTimeline"),
    ):
        if k in spec:
            opts[api_k] = bool(spec[k])
    return (opts,)


def fades_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    fades: Dict[str, int] = {}
    if spec.get("fadeIn") is not None:
        fades["FadeIn"] = int(spec["fadeIn"])
    if spec.get("fadeOut") is not None:
        fades["FadeOut"] = int(spec["fadeOut"])
    return (fades,)


def cdl_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    cdl = dict(spec["cdl"])
    cdl.setdefault("NodeIndex", int(spec.get("node", 1)))
    if not isinstance(cdl["NodeIndex"], int):
        try:
            cdl["NodeIndex"] = int(cdl["NodeIndex"])
        except (TypeError, ValueError):
            pass
    return (cdl,)


def op_apply_auto_color(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    auto_guard = bool(spec.get("pageGuard", True))
    with page_guard(resolve, "color" if auto_guard else None) as switched:
        out_ac = _apply_to_items(items, lambda it: it.ApplyAutoColor())
    if switched:
        out_ac["pageGuarded"] = "color"
    return out_ac
