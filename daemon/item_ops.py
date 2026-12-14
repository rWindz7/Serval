from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from resolve_core import ServalError, get_timeline, items_by_id, page_guard, resolve_method, resolve_target_items, safe

_GENERATOR_COLOR_NOTE = "DaVinci Resolve generators (e.g. Solid Color, Text) do not support SetClipColor and were skipped."


def apply_to_items(
    items: List[Any],
    fn: Callable[[Any], Any],
    *,
    require_node_graph: bool = False,
) -> Dict[str, Any]:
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
            failed_items.append({"id": uid, "name": name, "error": "Resolve call returned False"})
    return {
        "ok": len(failed_items) == 0,
        "count": len(items),
        "applied": applied,
        "failedCount": len(failed_items),
        "failed": failed_items[:50],
    }


def items_op(
    method: str,
    args: Callable[[Dict[str, Any]], Tuple[Any, ...]] = lambda spec: (),
    *,
    node_graph: bool = False,
) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        items = resolve_target_items(get_timeline(resolve, spec.get("timeline")), spec.get("target"))
        call_args = args(spec)
        return apply_to_items(items, lambda obj: resolve_method(obj, method)(*call_args), require_node_graph=node_graph)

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
    new_s = float(spec["start"]) if spec.get("start") is not None else None
    fixed_e = float(spec["end"]) if spec.get("end") is not None else None
    dur = float(spec["duration"]) if spec.get("duration") is not None else None
    left_off = float(spec["leftOffset"]) if spec.get("leftOffset") is not None else None
    right_off = float(spec["rightOffset"]) if spec.get("rightOffset") is not None else None
    results = []
    for it in items:
        r: Dict[str, Any] = {"id": safe(it.GetUniqueId)}
        cur_s = safe(it.GetStart)
        cur_e = safe(it.GetEnd)
        if fixed_e is not None:
            new_e: Optional[float] = fixed_e
        elif dur is not None:
            base_s = new_s if new_s is not None else cur_s
            if base_s is None:
                raise ServalError("Cannot compute SetEnd from duration: GetStart returned None")
            new_e = float(base_s) + dur
        else:
            new_e = None

        if new_s is not None and new_e is not None and new_s >= new_e:
            raise ServalError(
                f"trim target start ({new_s}) must be less than end ({new_e})",
                code="INVALID_PARAMS",
            )

        # Expand-first ordering so moving [100, 200] -> [250, 350] does not fail SetStart >= cur_end.
        expand_first = new_e is not None and cur_e is not None and new_e > float(cur_e)
        if expand_first:
            r["end"] = bool(it.SetEnd(new_e, subframe, linked))
        if new_s is not None:
            r["start"] = bool(it.SetStart(new_s, subframe, linked))
        if new_e is not None and not expand_first:
            r["end"] = bool(it.SetEnd(new_e, subframe, linked))

        if left_off is not None:
            r["left"] = bool(it.SetLeftOffset(left_off, subframe, linked))
        if right_off is not None:
            r["right"] = bool(it.SetRightOffset(right_off, subframe, linked))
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
        starts = [float(s) for it in items if (s := safe(it.GetStart)) is not None]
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
    rejected = []
    for it in items:
        tr = it.AddTransition(opts)
        if tr is None:
            rejected.append(safe(it.GetUniqueId))
        else:
            created.append(safe(tr.GetUniqueId))
    if rejected:
        raise ServalError(
            f"Resolve rejected AddTransition({opts}) on {len(rejected)} of {len(items)} items",
            code="ADD_TRANSITION_FAILED",
            fix=(
                "'type' is Resolve's English API name, not the localized UI label (Resolve has no API to "
                "list them): copy transitionType and transitionCategory from an existing transition in "
                "`serval inspect --all-clips`. Also check that the clip has handle media."
            ),
            details={"rejected": rejected, "created": created},
        )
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
        id_to_item = items_by_id(tl)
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
            "failedCount": len(failed_rows),
            "failed": failed_rows,
        }
        if missing:
            out_col["missing"] = missing
        if skipped_generators:
            out_col["note"] = _GENERATOR_COLOR_NOTE
        return out_col

    items = resolve_target_items(tl, spec.get("target"))
    color = spec["color"]
    non_gen = [it for it in items if safe(it.GetType) != "generator"]
    skipped_gen = len(items) - len(non_gen)
    res = apply_to_items(non_gen, lambda it: it.SetClipColor(color))
    if skipped_gen:
        res["skippedGenerators"] = skipped_gen
        res["note"] = _GENERATOR_COLOR_NOTE
    return res


def op_add_marker(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    marker_args: Tuple[Any, ...] = (
        spec["frame"],
        str(spec.get("color", "Blue")),
        str(spec.get("name", "")),
        str(spec.get("note", "")),
        int(spec.get("duration", 1)),
    )
    if spec.get("customData") is not None:
        marker_args += (spec["customData"],)
    if spec.get("target") is not None:
        return apply_to_items(resolve_target_items(tl, spec["target"]), lambda it: it.AddMarker(*marker_args))
    return {"ok": bool(tl.AddMarker(*marker_args))}


def op_delete_marker(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    frame_id = spec["frame"]
    if spec.get("target") is not None:
        items = resolve_target_items(tl, spec["target"])
        return apply_to_items(items, lambda it: it.DeleteMarkerAtFrame(frame_id))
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
        out_ac = apply_to_items(items, lambda it: it.ApplyAutoColor())
    if switched:
        out_ac["pageGuarded"] = "color"
    return out_ac
