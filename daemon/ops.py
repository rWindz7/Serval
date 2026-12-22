from __future__ import annotations

import difflib
import math
from functools import partial
from typing import AbstractSet, Any, Callable, Dict, List, NamedTuple, Optional, Tuple

import cdl
import compound_ops
import extras
import fusion_ops
import item_ops
import lut_files
import jobs
import read_cmds
import timeline_ops
import wf_conform
import wf_media
import wf_render
import wf_replace
from exec_sandbox import cmd_exec, exec_timeout
from media_pool import MediaPoolIndex
from resolve_core import (
    DependsOnEarlierOp,
    ServalError,
    abs_path,
    get_project,
    get_timeline,
    items_by_id,
    page_guard,
    require,
    require_list,
    resolve_target_items,
    safe,
)


_TEXT = "non-empty string"


class Op(NamedTuple):
    run: Callable[..., Any]
    aliases: Tuple[Tuple[str, str], ...] = ()
    repair: Optional[Callable[[Dict[str, Any], List[str]], None]] = None
    preview_context: Tuple[str, ...] = ()


def _repair_op_spec(entry: Op, raw_spec: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    spec = dict(raw_spec)
    repairs: List[str] = []
    if "dryRun" in spec and "dry_run" in spec and bool(spec["dryRun"]) != bool(spec["dry_run"]):
        raise ServalError(
            f"Conflicting dry-run flags: dryRun={spec['dryRun']!r} but dry_run={spec['dry_run']!r}",
            code="INVALID_PARAMS",
            fix="Use only 'dryRun'; 'dry_run' is a deprecated alias.",
        )
    for old, new in (("dry_run", "dryRun"),) + entry.aliases:
        if new not in spec and old in spec:
            spec[new] = spec.pop(old)
            repairs.append(f"{old}->{new}")
    if entry.repair:
        entry.repair(spec, repairs)
    return spec, repairs


def _repair_cdl(spec: Dict[str, Any], repairs: List[str]) -> None:
    cdl_raw = spec.get("cdl")
    cdl_map: Dict[str, Any] = dict(cdl_raw) if isinstance(cdl_raw, dict) else {}
    if isinstance(cdl_raw, dict):
        for src_k, dst_k in (
            ("slope", "Slope"),
            ("offset", "Offset"),
            ("power", "Power"),
            ("saturation", "Saturation"),
            ("nodeIndex", "NodeIndex"),
            ("node", "NodeIndex"),
        ):
            if src_k in cdl_map and dst_k not in cdl_map:
                cdl_map[dst_k] = cdl_map.pop(src_k)
                repairs.append(f"cdl.{src_k}->cdl.{dst_k}")
    for dst_k in ("Slope", "Offset", "Power", "Saturation"):
        for src_k in (dst_k.lower(), dst_k):
            if src_k in spec:
                cdl_map.setdefault(dst_k, spec.pop(src_k))
                repairs.append(f"{src_k}->cdl.{dst_k}")
    if cdl_map:
        # Resolve 21.2.1 types CDL.Saturation as float
        if "Saturation" in cdl_map and not isinstance(cdl_map["Saturation"], (float, bool)):
            try:
                cdl_map["Saturation"] = float(cdl_map["Saturation"])
                repairs.append("cdl.Saturation->float")
            except (TypeError, ValueError):
                pass
        spec["cdl"] = cdl_map


def _check_required(op: str, spec: Dict[str, Any], required: Tuple[Tuple[str, Any], ...]) -> None:
    for key, kind in required:
        if kind is _TEXT:
            require(spec, key, non_empty_str=True)
            continue
        val = require(spec, key, kind)
        if kind in (dict, list) and not val:
            raise ServalError(f"{op} requires non-empty {key!r} {kind.__name__}", code="INVALID_PARAMS")


def _check_numeric(spec: Dict[str, Any], numeric: Dict[str, Callable[[Any], Any]]) -> None:
    for key, kind in numeric.items():
        val = spec.get(key)
        if val is None:
            continue
        try:
            finite = math.isfinite(kind(val))
        except (TypeError, ValueError, OverflowError):
            finite = False
        if not finite:
            raise ServalError(
                f"Parameter {key!r} must be {'an integer' if kind is int else 'a number'}, got {val!r}",
                code="INVALID_PARAMS",
            )


def _check_flags(spec: Dict[str, Any], flags: Tuple[str, ...]) -> None:
    for key in flags:
        if spec.get(key) is not None:
            require(spec, key, bool, fix=f"Pass JSON true or false for {key!r}.")


def _is_text_or_texts(val: Any) -> bool:
    texts = [val] if isinstance(val, str) else val
    return isinstance(texts, list) and bool(texts) and all(isinstance(t, str) and t.strip() for t in texts)


def _check_import_media(op: str, spec: Dict[str, Any]) -> None:
    paths = spec.get("paths")
    if isinstance(paths, list):
        paths = [p.get("FilePath") if isinstance(p, dict) else p for p in paths]
    if not _is_text_or_texts(paths):
        raise ServalError(f"{op} requires non-empty 'paths': file paths or {{FilePath, StartIndex, EndIndex}} objects", code="INVALID_PARAMS")


def _check_optional_texts(key: str) -> Callable[[str, Dict[str, Any]], None]:
    def check(op: str, spec: Dict[str, Any]) -> None:
        if spec.get(key) is not None and not _is_text_or_texts(spec[key]):
            raise ServalError(f"{op} {key!r} must be a non-empty string or list of strings", code="INVALID_PARAMS")

    return check


def _check_trim(op: str, spec: Dict[str, Any]) -> None:
    if spec.get("end") is not None and spec.get("duration") is not None:
        raise ServalError(
            "Cannot specify both 'end' and 'duration' in trim",
            code="INVALID_PARAMS",
            fix="Provide either 'end' (absolute frame) or 'duration' (length in frames), not both.",
        )
    if not any(spec.get(k) is not None for k in ("start", "end", "duration", "leftOffset", "rightOffset")):
        raise ServalError(
            "trim requires at least one of 'start', 'end', 'duration', 'leftOffset', or 'rightOffset'",
            code="INVALID_PARAMS",
        )
    start, end, duration = (float(v) if (v := spec.get(k)) is not None else None for k in ("start", "end", "duration"))
    if duration is not None and duration <= 0:
        raise ServalError(f"trim 'duration' must be greater than 0, got {duration}", code="INVALID_PARAMS")
    if start is not None and end is not None and start >= end:
        raise ServalError(f"trim 'start' ({start}) must be less than 'end' ({end})", code="INVALID_PARAMS")


def _check_move(op: str, spec: Dict[str, Any]) -> None:
    if spec.get("trackIndex") is None and spec.get("startFrame") is None:
        raise ServalError(f"{op} requires 'trackIndex' and/or 'startFrame'", code="INVALID_PARAMS")
    if op == "move_items" and spec.get("target") is None:
        raise ServalError("move_items requires 'target' selector", code="INVALID_PARAMS")


def _check_fades(op: str, spec: Dict[str, Any]) -> None:
    if spec.get("fadeIn") is None and spec.get("fadeOut") is None:
        raise ServalError("set_fades requires 'fadeIn' and/or 'fadeOut'", code="INVALID_PARAMS")


def _check_clip_color(op: str, spec: Dict[str, Any]) -> None:
    mapping = spec.get("mapping")
    if mapping is None:
        require(spec, "color", non_empty_str=True)
        return
    if not isinstance(mapping, dict) or not mapping:
        raise ServalError("set_clip_color 'mapping' must be a non-empty {clipId: color} object", code="INVALID_PARAMS")
    for k, v in mapping.items():
        if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
            raise ServalError("set_clip_color 'mapping' entries must be non-empty strings", code="INVALID_PARAMS")


_TRACK_ID = (("trackType", _TEXT), ("trackIndex", int))


def _check_track_batch(value: Tuple[str, Any]) -> Callable[[str, Dict[str, Any]], None]:
    required = _TRACK_ID + (value,)

    def check(op: str, spec: Dict[str, Any]) -> None:
        batch = spec.get("tracks")
        if batch is None:
            _check_required(op, spec, required)
            return
        if not isinstance(batch, list) or not batch:
            raise ServalError(f"{op} 'tracks' must be a non-empty list", code="INVALID_PARAMS")
        for idx, entry in enumerate(batch):
            if not isinstance(entry, dict):
                raise ServalError(f"{op} tracks[{idx}] must be an object", code="INVALID_PARAMS")
            _check_required(op, entry, required)

    return check


def run_op(resolve: Any, spec: Dict[str, Any], *, dry_run: bool = False, **preview_context: Any) -> Any:
    op = spec.get("op")
    if not isinstance(op, str) or not op:
        raise ServalError(
            "Each operation must include a non-empty string 'op'",
            code="INVALID_PARAMS",
            fix="Provide an object like {\"op\": \"set_clip_color\", \"target\": \"V1:0\", \"color\": \"Blue\"}.",
        )

    entry = OPS.get(op)
    if entry is None:
        raise _unknown_op(op)
    spec, repairs = _repair_op_spec(entry, spec)
    eff_dry = bool(dry_run or spec.get("dryRun", False))
    explicit_page = spec.get("requirePage")
    with page_guard(resolve, explicit_page if not eff_dry else None) as page_switched:
        context = {k: preview_context[k] for k in entry.preview_context if k in preview_context}
        try:
            res = entry.run(resolve, spec, dry_run=eff_dry, **context)
        except DependsOnEarlierOp as exc:
            res = {"dryRun": True, "op": op, "wouldExecute": True, **exc.preview}
    if isinstance(res, dict):
        if repairs:
            res["repairedParams"] = repairs
        if page_switched:
            res["pageGuarded"] = str(explicit_page).lower()
    return res


def _unknown_op(op: str) -> ServalError:
    suggestions = difflib.get_close_matches(op, KNOWN_OPS, n=3, cutoff=0.55)
    hint = f"Did you mean: {', '.join(suggestions)}?" if suggestions else "Check SKILL.md or README.md for supported op names."
    return ServalError(
        f"Unknown op: {op!r}",
        code="UNKNOWN_OP",
        fix=hint,
        details={"suggestions": suggestions} if suggestions else None,
    )


def _preview_items(op: str, items: Optional[List[Any]]) -> Dict[str, Any]:
    preview: Dict[str, Any] = {"dryRun": True, "op": op, "wouldExecute": True}
    if items is not None:
        preview["wouldAffectCount"] = len(items)
        preview["targets"] = [{"id": safe(it.GetUniqueId), "name": safe(it.GetName)} for it in items[:25]]
    return preview


def _preview_with(resolver: Callable[[Any, Dict[str, Any]], Optional[List[Any]]]) -> Callable[[Any, Dict[str, Any]], Dict[str, Any]]:
    return lambda resolve, spec: _preview_items(spec["op"], resolver(resolve, spec))


def _would_fail(kind: str, failed_count: int, failed: List[Dict[str, Any]], unsettled: Any = False) -> Dict[str, Any]:
    if not failed_count:
        return {}
    if unsettled:
        return {f"{kind}DependsOnEarlierOp": True}
    return {"ok": False, "wouldExecute": False, "failedCount": failed_count, "failed": failed[:50]}


def _target_items(resolve: Any, spec: Dict[str, Any]) -> List[Any]:
    return resolve_target_items(get_timeline(resolve, spec.get("timeline")), spec.get("target"))


_item_preview = _preview_with(_target_items)


def _target_preview(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    if spec.get("target") is not None:
        return _item_preview(resolve, spec)
    if spec.get("timeline"):
        get_timeline(resolve, spec["timeline"])
    return _preview_items(spec["op"], None)


def _comp_preview(single_target: bool = False) -> Callable[..., Dict[str, Any]]:
    lookup = fusion_ops.require_single_target if single_target else _target_items

    def preview(resolve: Any, spec: Dict[str, Any], *, comps_unsettled: bool = False) -> Dict[str, Any]:
        items = lookup(resolve, spec)
        comps = fusion_ops.check_comp_refs(items, spec.get("comp"))
        return {**_preview_items(spec["op"], items), **_would_fail("comp", comps["failedCount"], comps["failed"], comps_unsettled)}

    return preview


# Earlier ops of a batch that can create, move or rename what a later op looks up.
_MAKES_TARGET = {
    "add_take_conform", "add_transition", "append_clips", "batch_append", "create_fusion_clip", "create_subtitles", "create_timeline",
    "decompose_compound", "delete_clips", "delete_gaps", "delete_track", "detect_scene_cuts", "duplicate_timeline", "exec", "finalize_takes",
    "import_media", "import_timeline", "insert_fusion_composition", "insert_fusion_generator", "insert_fusion_title", "insert_generator",
    "insert_title", "load_project", "move", "move_items", "rename", "replace_clip_safe", "ripple_silence", "set_speed", "trim",
}
_MAKES_FOLDER = {"batch_move_clips", "create_bin", "exec", "import_media", "import_timeline", "load_project", "rename_bin"}
_MAKES_TRACK = {"add_track", "append_clips", "batch_append", "create_subtitles", "exec", "load_project"}
_PENDING = {
    "TARGET_NOT_FOUND": (_MAKES_TARGET, {"targetDependsOnEarlierOp": True}),
    "FOLDER_NOT_FOUND": (_MAKES_FOLDER, {"folderDependsOnEarlierOp": True}),
}
_EARLIER = ("earlier_ops",)


def _set_timeline_preview(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    get_timeline(resolve, spec["name"])
    return _preview_items(spec["op"], None)


def _create_bin_preview(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    timeline_ops.bin_parent(get_project(resolve).GetMediaPool(), spec)
    return _preview_items(spec["op"], None)


def _append_preview(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    if spec.get("timeline"):
        get_timeline(resolve, str(spec["timeline"]))
    index = MediaPoolIndex(get_project(resolve).GetMediaPool())
    return _preview_items(spec["op"], [index.find_entry(entry) for entry in spec["clips"]])


def _track_preview(resolve: Any, spec: Dict[str, Any], *, earlier_ops: AbstractSet[str]) -> Dict[str, Any]:
    missing = timeline_ops.missing_tracks(get_timeline(resolve, spec.get("timeline")), spec)
    return {**_preview_items(spec["op"], None), **_would_fail("track", len(missing), missing, earlier_ops & _MAKES_TRACK)}


def _clip_color_preview(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    if spec.get("mapping") is None:
        return _item_preview(resolve, spec)
    found = items_by_id(get_timeline(resolve, spec.get("timeline")))
    missing = [{"id": cid, "error": "not found"} for cid in spec["mapping"] if cid not in found]
    out = _preview_items(spec["op"], [found[cid] for cid in spec["mapping"] if cid in found])
    return {**out, **_would_fail("target", len(missing), missing)}


def _compound_preview(opens: bool, tracks: bool) -> Callable[..., Dict[str, Any]]:
    def preview(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        item, cc = compound_ops.compound_target(resolve, spec)
        items = resolve_target_items(cc, spec["target"]) if spec.get("target") is not None else None
        missing = timeline_ops.missing_tracks(cc, spec) if tracks else []
        return {
            **_preview_items(spec["op"], items),
            "compound": compound_ops.compound_ref(item, cc),
            "opensInTimeline": opens,
            **_would_fail("track", len(missing), missing),
        }

    return preview


def _standard(
    fn: Callable[[Any, Dict[str, Any]], Any],
    *,
    aliases: Tuple[Tuple[str, str], ...] = (),
    repair: Optional[Callable[[Dict[str, Any], List[str]], None]] = None,
    required: Tuple[Tuple[str, Any], ...] = (),
    numeric: Optional[Dict[str, Callable[[Any], Any]]] = None,
    flags: Tuple[str, ...] = (),
    check: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    preview: Callable[..., Any] = _target_preview,
    preview_context: Tuple[str, ...] = (),
) -> Op:
    def run(resolve: Any, spec: Dict[str, Any], *, dry_run: bool, earlier_ops: AbstractSet[str] = frozenset(), **context: Any) -> Any:
        op = spec["op"]
        _check_required(op, spec, required)
        _check_flags(spec, flags)
        _check_numeric(spec, numeric or {})
        if check:
            check(op, spec)
        if not dry_run:
            return fn(resolve, spec)
        if "earlier_ops" in preview_context:
            context["earlier_ops"] = earlier_ops
        try:
            return preview(resolve, spec, **context)
        except ServalError as exc:
            makers, pending = _PENDING.get(exc.code or "", (set(), {}))
            if not earlier_ops & makers:
                raise
            return {**_preview_items(op, None), **pending}

    return Op(run, aliases, repair, preview_context + _EARLIER)


def _item_op(fn: Callable[[Any, Dict[str, Any]], Any], **kwargs: Any) -> Op:
    """An op that acts on the clip at the playhead when it has no target."""
    return _standard(fn, preview=_item_preview, **kwargs)


def _track_op(fn: Callable[[Any, Dict[str, Any]], Any], **kwargs: Any) -> Op:
    return _standard(fn, preview=_track_preview, preview_context=_EARLIER, **kwargs)


def _comp_op(fn: Callable[[Any, Dict[str, Any]], Any], *, single_target: bool = False, **kwargs: Any) -> Op:
    return _standard(fn, preview=_comp_preview(single_target), preview_context=("comps_unsettled",), **kwargs)


def _compound(
    fn: compound_ops.CompoundFn,
    *,
    opens: bool = False,
    tracks: bool = False,
    required: Tuple[Tuple[str, Any], ...] = (),
    **kwargs: Any,
) -> Op:
    return _standard(
        compound_ops.compound_op(fn, opens=opens),
        required=(("compound", (str, dict)),) + required,
        preview=_compound_preview(opens, tracks),
        **kwargs,
    )


_NAME = (("name", _TEXT),)
_PATH = (("path", _TEXT),)
_NODE_ALIASES = (("nodeIndex", "node"), ("NodeIndex", "node"))
_FRAME_ALIASES = (("frameId", "frame"),)
_EXPORT_ALIASES = (("max_dim", "maxDim"),)
_MOVE_NUMERIC = {"trackIndex": int, "startFrame": float}
_COMP = (("comp", (int, str)),)
_FUSION_TIME = {"time": float}
OPS: Dict[str, Op] = {
    "conform_audit": Op(wf_conform.op_conform_audit),
    "add_take_conform": Op(wf_conform.op_add_take_conform),
    "finalize_takes": Op(wf_conform.op_finalize_takes),
    "replace_clip_safe": Op(wf_replace.op_replace_clip_safe),
    "batch_append": Op(wf_media.op_batch_append),
    "batch_move_clips": Op(wf_media.op_batch_move_clips),
    "export_timeline": Op(wf_render.op_export_timeline),
    "batch_render_ranges": Op(wf_render.op_batch_render_ranges),
    "set_color_space_batch": Op(wf_media.op_set_color_space_batch),
    "rename_bin": Op(wf_media.op_rename_bin, aliases=(("folderPath", "path"),)),
    "decompose_compound": Op(wf_media.op_decompose_compound),
    "open_page": _standard(timeline_ops.op_open_page, required=(("page", _TEXT),)),
    "save_project": _standard(timeline_ops.op_save_project),
    "load_project": _standard(timeline_ops.op_load_project, required=_NAME),
    "set_timeline": _standard(timeline_ops.op_set_timeline, required=_NAME, preview=_set_timeline_preview),
    "create_timeline": _standard(timeline_ops.op_create_timeline, required=_NAME),
    "duplicate_timeline": _standard(timeline_ops.op_duplicate_timeline, required=_NAME),
    "set_timecode": _standard(
        timeline_ops.tl_ok("SetCurrentTimecode", lambda s: (s["tc"],)),
        aliases=(("timecode", "tc"),),
        required=(("tc", _TEXT),),
    ),
    "import_timeline": _standard(
        timeline_ops.op_import_timeline,
        required=_PATH,
        flags=("importSourceClips", "interlaceProcessing", "setProjectSettings"),
        check=_check_optional_texts("sourceClipsFolders"),
    ),
    "import_media": _standard(timeline_ops.op_import_media, check=_check_import_media),
    "create_bin": _standard(
        timeline_ops.op_create_bin,
        required=_NAME,
        flags=("select",),
        preview=_create_bin_preview,
    ),
    "append_clips": _standard(
        timeline_ops.op_append_clips,
        check=lambda op, spec: require_list(spec, "clips", op),
        preview=_append_preview,
    ),
    "add_track": _standard(timeline_ops.op_add_track),
    "delete_track": _track_op(
        timeline_ops.tl_ok("DeleteTrack", lambda s: (s["trackType"], s["trackIndex"])),
        required=_TRACK_ID,
    ),
    "set_track_name": _track_op(
        timeline_ops.track_op(timeline_ops.set_track_name),
        check=_check_track_batch(("name", _TEXT)),
    ),
    "set_track_enabled": _track_op(
        timeline_ops.track_op(timeline_ops.set_track_enabled),
        check=_check_track_batch(("enabled", bool)),
    ),
    "set_track_locked": _track_op(
        timeline_ops.track_op(timeline_ops.set_track_locked),
        check=_check_track_batch(("locked", bool)),
    ),
    "compound_rename": _compound(compound_ops.rename, required=_NAME),
    "compound_set_track_name": _compound(
        compound_ops.tracks(timeline_ops.set_track_name),
        tracks=True,
        check=_check_track_batch(("name", _TEXT)),
    ),
    "compound_set_track_enabled": _compound(
        compound_ops.tracks(timeline_ops.set_track_enabled),
        opens=True,
        tracks=True,
        check=_check_track_batch(("enabled", bool)),
    ),
    "compound_set_track_locked": _compound(
        compound_ops.tracks(timeline_ops.set_track_locked),
        opens=True,
        tracks=True,
        check=_check_track_batch(("locked", bool)),
    ),
    "compound_add_marker": _compound(
        compound_ops.add_marker,
        aliases=_FRAME_ALIASES,
        required=(("frame", int),),
        numeric={"duration": int},
    ),
    "compound_delete_marker": _compound(compound_ops.delete_marker, aliases=_FRAME_ALIASES, check=compound_ops.check_delete_marker),
    "compound_delete_clips": _compound(compound_ops.delete_clips, opens=True, required=(("target", (str, dict)),), flags=("ripple",)),
    "delete_clips": _item_op(item_ops.op_delete_clips, flags=("ripple",)),
    "delete_gaps": _standard(timeline_ops.tl_ok("DeleteGaps")),
    "trim": _item_op(
        item_ops.op_trim,
        aliases=(("startFrame", "start"), ("endFrame", "end")),
        flags=("linked", "subframe"),
        check=_check_trim,
        numeric={"start": float, "end": float, "duration": float, "leftOffset": float, "rightOffset": float},
    ),
    "move": _item_op(item_ops.op_move, check=_check_move, numeric=_MOVE_NUMERIC, flags=("linked", "subframe")),
    "move_items": _item_op(
        item_ops.op_move_items,
        check=_check_move,
        numeric=_MOVE_NUMERIC,
        flags=("moveLinkedItems", "linked", "subframePrecision", "subframe"),
    ),
    "set_speed": _item_op(
        item_ops.items_op("SetSpeed", item_ops.speed_args),
        required=(("percentage", (int, float)),),
        flags=("pitchCorrection", "stretchKeyframes", "ripple"),
    ),
    "set_fades": _item_op(
        item_ops.items_op("SetFades", item_ops.fades_args),
        aliases=(("fade_in", "fadeIn"), ("fade_out", "fadeOut")),
        check=_check_fades,
        numeric={"fadeIn": int, "fadeOut": int},
    ),
    "add_transition": _item_op(item_ops.op_add_transition, aliases=(("transitionType", "type"),), numeric={"duration": int}),
    "add_effect": _item_op(item_ops.op_add_effect, aliases=(("effectId", "id"),), required=(("category", _TEXT), ("id", _TEXT))),
    "set_properties": _item_op(item_ops.items_op("SetProperties", lambda spec: (spec["properties"],)), required=(("properties", dict),)),
    "set_enabled": _item_op(item_ops.items_op("SetClipEnabled", lambda spec: (spec["enabled"],)), required=(("enabled", bool),)),
    "set_clip_color": _standard(item_ops.op_set_clip_color, check=_check_clip_color, preview=_clip_color_preview),
    "rename": _item_op(item_ops.items_op("SetName", lambda spec: (spec["name"],)), required=_NAME),
    "add_marker": _standard(item_ops.op_add_marker, aliases=_FRAME_ALIASES, required=(("frame", int),), numeric={"duration": int}),
    "delete_marker": _standard(item_ops.op_delete_marker, aliases=_FRAME_ALIASES, required=(("frame", int),)),
    "ripple_silence": _item_op(item_ops.items_op("RippleDeleteSilence", lambda spec: (spec["options"],) if spec.get("options") else ())),
    "normalize_audio": _item_op(item_ops.op_normalize_audio),
    "insert_title": _standard(timeline_ops.insert_op("InsertTitleIntoTimeline"), required=_NAME),
    "insert_fusion_title": _standard(timeline_ops.insert_op("InsertFusionTitleIntoTimeline"), required=_NAME),
    "insert_generator": _standard(timeline_ops.insert_op("InsertGeneratorIntoTimeline"), required=_NAME),
    "insert_fusion_composition": _standard(timeline_ops.insert_op("InsertFusionCompositionIntoTimeline", takes_name=False)),
    "insert_fusion_generator": _standard(timeline_ops.insert_op("InsertFusionGeneratorIntoTimeline"), required=_NAME),
    "create_fusion_clip": _item_op(fusion_ops.op_create_fusion_clip),
    "add_fusion_comp": _item_op(fusion_ops.op_add_fusion_comp),
    "import_fusion_comp": _item_op(fusion_ops.op_import_fusion_comp, required=_PATH, check=fusion_ops.check_import_file),
    "export_fusion_comp": _comp_op(fusion_ops.op_export_fusion_comp, single_target=True, required=_PATH),
    "load_fusion_comp": _comp_op(fusion_ops.comp_name_op("LoadFusionCompByName", "load_failed"), required=_COMP),
    "rename_fusion_comp": _comp_op(
        fusion_ops.comp_name_op("RenameFusionCompByName", "rename_failed", lambda spec: (str(spec["name"]),)),
        required=_COMP + _NAME,
    ),
    "delete_fusion_comp": _comp_op(fusion_ops.comp_name_op("DeleteFusionCompByName", "delete_failed"), required=_COMP),
    "fusion_set_inputs": _comp_op(
        fusion_ops.op_fusion_set_inputs,
        required=(("tool", _TEXT), ("inputs", dict)),
        numeric=_FUSION_TIME,
    ),
    "fusion_add_tool": _comp_op(
        fusion_ops.op_fusion_add_tool,
        required=(("id", _TEXT),),
        check=fusion_ops.check_add_tool,
        numeric=_FUSION_TIME,
    ),
    "fusion_delete_tool": _comp_op(fusion_ops.op_fusion_delete_tool, required=(("tool", _TEXT),)),
    "fusion_connect": _comp_op(fusion_ops.op_fusion_connect, required=(("from", _TEXT), ("to", _TEXT)), check=fusion_ops.check_connect),
    "detect_scene_cuts": _standard(jobs.op_detect_scene_cuts),
    "create_subtitles": _standard(jobs.op_create_subtitles),
    "transcribe": _standard(jobs.op_transcribe, check=jobs.check_transcribe, preview=_preview_with(jobs.media_items)),
    "clear_transcription": _standard(jobs.op_clear_transcription, check=jobs.check_media_target, preview=_preview_with(jobs.media_items)),
    "get_transcription": _standard(
        jobs.op_get_transcription,
        flags=("useNestedClipTranscription",),
        check=jobs.check_media_target,
        preview=_preview_with(jobs.media_items),
    ),
    "quick_export": _standard(
        jobs.op_quick_export,
        required=(("preset", _TEXT),),
        check=jobs.check_quick_export,
        preview=jobs.preview_quick_export,
    ),
    "set_lut": _item_op(
        item_ops.items_op("SetLUT", lambda spec: (int(item_ops.optional(spec, "node", 1)), spec["path"]), node_graph=True),
        aliases=_NODE_ALIASES + (("lutPath", "path"), ("lut", "path")),
        required=_PATH,
        numeric={"node": int},
    ),
    "set_cdl": _standard(
        partial(cdl.op_set_cdl, dry_run=False),
        aliases=_NODE_ALIASES,
        repair=_repair_cdl,
        required=(("cdl", dict),),
        preview=partial(cdl.op_set_cdl, dry_run=True),
    ),
    "apply_cdl_file": _standard(
        partial(cdl.op_apply_cdl_file, dry_run=False),
        aliases=_NODE_ALIASES + (("cdlPath", "path"),),
        required=_PATH,
        preview=partial(cdl.op_apply_cdl_file, dry_run=True),
    ),
    "apply_drx": _item_op(
        item_ops.items_op(
            "ApplyGradeFromDRX",
            lambda spec: (abs_path(spec["path"]), int(item_ops.optional(spec, "gradeMode", 0))),
            node_graph=True,
        ),
        aliases=(("drxPath", "path"),),
        required=_PATH,
        numeric={"gradeMode": int},
    ),
    "apply_auto_color": _item_op(item_ops.op_apply_auto_color, flags=("pageGuard",)),
    "set_node_enabled": _item_op(
        item_ops.items_op("SetNodeEnabled", lambda spec: (spec["node"], spec["enabled"]), node_graph=True),
        aliases=_NODE_ALIASES,
        required=(("node", int), ("enabled", bool)),
    ),
    "set_node_label": _item_op(
        item_ops.items_op("SetNodeLabel", lambda spec: (spec["node"], spec["label"]), node_graph=True),
        aliases=_NODE_ALIASES,
        required=(("node", int), ("label", str)),
    ),
    "reset_grades": _item_op(item_ops.items_op("ResetAllGrades", node_graph=True)),
    "write_lut_file": _standard(
        lut_files.op_write_lut_file,
        required=(("name", _TEXT), ("content", str)),
        preview=lut_files.preview_lut_file,
    ),
    "delete_lut_file": _standard(lut_files.op_delete_lut_file, required=_NAME, preview=lut_files.preview_lut_file),
    "read_dctl": _standard(lut_files.op_read_dctl, required=_PATH, preview=lut_files.preview_read_dctl),
    "refresh_luts": _standard(lut_files.op_refresh_luts),
    "install_extras": _standard(extras.op_install_extras, required=_NAME, preview=extras.preview_install_extras),
    "validate_dctl": _standard(
        timeline_ops.op_validate_dctl,
        required=(("source", str),),
        preview=lambda r, s: {"dryRun": True, **timeline_ops.op_validate_dctl(r, s)},
    ),
    "load_render_preset": _standard(timeline_ops.proj_ok("LoadRenderPreset", lambda s: (s["name"],)), required=_NAME),
    "set_render_settings": _standard(timeline_ops.proj_ok("SetRenderSettings", lambda s: (s["settings"],)), required=(("settings", dict),)),
    "add_render_job": _standard(timeline_ops.op_add_render_job),
    "start_render": _standard(timeline_ops.op_start_render, check=_check_optional_texts("jobIds")),
    "stop_render": _standard(timeline_ops.op_stop_render),
    "export_frame": _standard(
        read_cmds.cmd_frame,
        aliases=_EXPORT_ALIASES,
        required=(("out", _TEXT),),
        preview=partial(read_cmds.cmd_frame, dry_run=True),
        numeric={"offset": int, "maxDim": int, "quality": int},
    ),
    "export_thumbnails": _standard(
        read_cmds.cmd_thumbs,
        aliases=_EXPORT_ALIASES,
        required=(("out", _TEXT),),
        preview=partial(read_cmds.cmd_thumbs, dry_run=True),
        numeric={"maxDim": int, "quality": int},
    ),
    "exec": _standard(cmd_exec, required=(("code", _TEXT),), check=lambda _op, spec: exec_timeout(spec)),
}
KNOWN_OPS = tuple(OPS)
