from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from resolve_core import ServalError, get_timeline, items_by_id, page_guard, resolve_method, resolve_target_items, safe

_GENERATOR_COLOR_NOTE = "DaVinci Resolve generators (e.g. Solid Color, Text) do not support SetClipColor and were skipped."


def optional(spec: Dict[str, Any], key: str, default: Any) -> Any:
    val = spec.get(key)
    return default if val is None else val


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
    return {"ok": bool(resolve_method(tl, "DeleteClips")(items, optional(spec, "ripple", False))), "count": len(items)}


def op_trim(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    linked = optional(spec, "linked", True)
    subframe = optional(spec, "subframe", False)
    new_s = float(spec["start"]) if spec.get("start") is not None else None
    fixed_e = float(spec["end"]) if spec.get("end") is not None else None
    dur = float(spec["duration"]) if spec.get("duration") is not None else None
    left_off = float(spec["leftOffset"]) if spec.get("leftOffset") is not None else None
    right_off = float(spec["rightOffset"]) if spec.get("rightOffset") is not None else None
    results = []
    failed: List[Dict[str, Any]] = []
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

        edits = [("start", "SetStart", new_s), ("end", "SetEnd", new_e), ("left", "SetLeftOffset", left_off), ("right", "SetRightOffset", right_off)]
        # Expand-first ordering so moving [100, 200] -> [250, 350] does not fail SetStart >= cur_end.
        if new_e is not None and cur_e is not None and new_e > float(cur_e):
            edits[0], edits[1] = edits[1], edits[0]
        refused = []
        for key, method, val in edits:
            if val is None:
                continue
            r[key] = bool(resolve_method(it, method)(val, subframe, linked))
            if not r[key]:
                refused.append(method)
        if refused:
            failed.append({"id": r["id"], "name": safe(it.GetName), "error": f"{', '.join(refused)} returned False"})
        r["startAfter"] = safe(it.GetStart)
        r["endAfter"] = safe(it.GetEnd)
        results.append(r)
    return {"ok": not failed, "results": results, "failedCount": len(failed), "failed": failed[:50]}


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
    linked = optional(spec, "linked", True)
    subframe = optional(spec, "subframe", False)
    if len(items) == 1:
        ok = bool(resolve_method(items[0], "SetPosition")(pos, linked, subframe))
    else:
        ok = bool(resolve_method(tl, "MoveItems")(items, pos, linked, subframe))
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
    move_linked_items = optional(spec, "moveLinkedItems", optional(spec, "linked", False))
    subframe = optional(spec, "subframePrecision", optional(spec, "subframe", False))
    ok = bool(resolve_method(tl, "MoveItems")(items, pos, move_linked_items, subframe))
    return {"ok": ok, "count": len(items), "position": pos, "moveLinkedItems": move_linked_items}


def op_add_transition(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    opts: Dict[str, Any] = {
        "type": str(optional(spec, "type", "Cross Dissolve")),
        "category": str(optional(spec, "category", "simple")),
        "position": str(optional(spec, "position", "end")),
        "alignment": str(optional(spec, "alignment", "center")),
    }
    if spec.get("duration") is not None:
        opts["duration"] = int(spec["duration"])
    created = []
    rejected = []
    for it in items:
        tr = resolve_method(it, "AddTransition")(opts)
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
    res = apply_to_items(items, lambda it: resolve_method(it, "AddEffect")(spec["category"], spec["id"]) is not None)
    return {**res, "added": res["applied"]}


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
                failed_rows.append({"id": str(cid), "error": "not found"})
                continue
            if safe(it.GetType) == "generator":
                skipped_generators += 1
                continue
            if resolve_method(it, "SetClipColor")(str(color)):
                updated += 1
            else:
                failed_rows.append({"id": str(cid), "error": "SetClipColor returned False"})
        out_col: Dict[str, Any] = {
            "ok": not failed_rows,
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
    res = apply_to_items(non_gen, lambda it: resolve_method(it, "SetClipColor")(color))
    if skipped_gen:
        res["skippedGenerators"] = skipped_gen
        res["note"] = _GENERATOR_COLOR_NOTE
    return res


def marker_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    args: Tuple[Any, ...] = (
        spec["frame"],
        str(optional(spec, "color", "Blue")),
        str(optional(spec, "name", "")),
        str(optional(spec, "note", "")),
        int(optional(spec, "duration", 1)),
    )
    if spec.get("customData") is not None:
        args += (spec["customData"],)
    return args


def op_add_marker(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    args = marker_args(spec)
    if spec.get("target") is not None:
        return apply_to_items(resolve_target_items(tl, spec["target"]), lambda it: resolve_method(it, "AddMarker")(*args))
    return {"ok": bool(resolve_method(tl, "AddMarker")(*args))}


def op_delete_marker(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    frame_id = spec["frame"]
    if spec.get("target") is not None:
        items = resolve_target_items(tl, spec["target"])
        return apply_to_items(items, lambda it: resolve_method(it, "DeleteMarkerAtFrame")(frame_id))
    return {"ok": bool(resolve_method(tl, "DeleteMarkerAtFrame")(frame_id))}


def op_normalize_audio(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    opts = spec.get("options")
    ok = resolve_method(tl, "NormalizeAudioLevel")(items, *([opts] if opts else []))
    return {"ok": bool(ok), "count": len(items)}


def speed_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    opts: Dict[str, Any] = {"Percentage": float(spec["percentage"])}
    for k, api_k in (
        ("pitchCorrection", "PitchCorrection"),
        ("stretchKeyframes", "StretchKeyframesToFit"),
        ("ripple", "RippleTimeline"),
    ):
        if spec.get(k) is not None:
            opts[api_k] = spec[k]
    return (opts,)


def fades_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    fades: Dict[str, int] = {}
    if spec.get("fadeIn") is not None:
        fades["FadeIn"] = int(spec["fadeIn"])
    if spec.get("fadeOut") is not None:
        fades["FadeOut"] = int(spec["fadeOut"])
    return (fades,)


def op_apply_auto_color(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    with page_guard(resolve, "color" if optional(spec, "pageGuard", True) else None) as switched:
        out_ac = apply_to_items(items, lambda it: resolve_method(it, "ApplyAutoColor")())
    if switched:
        out_ac["pageGuarded"] = "color"
    return out_ac
