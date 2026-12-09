from __future__ import annotations

import contextlib
import difflib
import math
import os
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

import wf_conform
import wf_media
import wf_render
from resolve_core import (
    ServalError,
    StaleHandleError,
    _find_folder_by_path,
    _get_project,
    _get_timeline,
    _iter_values,
    _require,
    _require_list,
    _resolve_target_items,
    _safe,
    _subfolders,
    _as_current_timeline,
    _timeline_items,
)
from read_cmds import cmd_frame, cmd_thumbs
from exec_sandbox import cmd_exec


@contextlib.contextmanager
def _page_guard(resolve: Any, required_page: Optional[str]) -> Iterator[bool]:
    if not required_page:
        yield False
        return
    want = str(required_page).strip().lower()
    prev = _safe(resolve.GetCurrentPage)
    prev_lc = str(prev).strip().lower() if prev else ""
    switched = False
    if want and prev_lc != want:
        switched = bool(_safe(lambda: resolve.OpenPage(want), False))
        if not switched:
            raise ServalError(
                f"Failed to switch Resolve page to {want!r} (current page: {prev_lc or 'unknown'})",
                code="PAGE_SWITCH_FAILED",
                fix="Verify page name (media, cut, edit, fusion, color, fairlight, deliver) and ensure no modal dialog is blocking Resolve.",
                retryable=True,
            )
    try:
        yield switched
    finally:
        if switched and prev_lc:
            _safe(lambda: resolve.OpenPage(prev_lc))


def _find_media_pool_items(mp: Any, names: Optional[List[str]] = None, ids: Optional[List[str]] = None) -> List[Any]:
    wanted_names = set(names or [])
    wanted_ids = set(ids or [])
    found: List[Any] = []

    def walk(folder: Any) -> None:
        if folder is None:
            return
        for clip in _iter_values(_safe(folder.GetClipList)):
            cname = _safe(clip.GetName)
            cid = _safe(clip.GetUniqueId)
            if (wanted_names and cname in wanted_names) or (wanted_ids and cid in wanted_ids):
                found.append(clip)
        for sub in _subfolders(folder):
            walk(sub)

    walk(mp.GetRootFolder())
    return found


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
        uid = _safe(it.GetUniqueId)
        name = _safe(it.GetName)
        if require_node_graph:
            graph = _safe(it.GetNodeGraph)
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


_TEXT = "non-empty string"


class Op(NamedTuple):
    run: Callable[..., Any]
    aliases: Tuple[Tuple[str, str], ...] = ()
    required: Tuple[Tuple[str, Any], ...] = ()
    numeric: Dict[str, Callable[[Any], Any]] = {}
    check: Optional[Callable[[str, Dict[str, Any]], None]] = None
    repair: Optional[Callable[[Dict[str, Any], List[str]], None]] = None
    workflow: bool = False


def _repair_op_spec(entry: Optional[Op], raw_spec: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    spec = dict(raw_spec)
    repairs: List[str] = []
    for old, new in (("dry_run", "dryRun"),) + (entry.aliases if entry else ()):
        if new not in spec and old in spec:
            spec[new] = spec.pop(old)
            repairs.append(f"{old}->{new}")
    if entry and entry.repair:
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
                if dst_k not in cdl_map:
                    cdl_map[dst_k] = spec.pop(src_k)
                else:
                    spec.pop(src_k)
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
            _require(spec, key, non_empty_str=True)
            continue
        val = _require(spec, key, kind)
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


def _check_import_media(op: str, spec: Dict[str, Any]) -> None:
    paths = spec.get("paths")
    if not (paths.strip() if isinstance(paths, str) else isinstance(paths, list) and paths):
        raise ServalError("import_media requires non-empty 'paths'", code="INVALID_PARAMS")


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
        _require(spec, "color", non_empty_str=True)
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


def run_op(resolve: Any, spec: Dict[str, Any], *, dry_run: bool = False) -> Any:
    op = spec.get("op")
    if not isinstance(op, str) or not op:
        raise ServalError(
            "Each operation must include a non-empty string 'op'",
            code="INVALID_PARAMS",
            fix="Provide an object like {\"op\": \"set_clip_color\", \"target\": \"V1:0\", \"color\": \"Blue\"}.",
        )

    entry = OPS.get(op)
    spec, repairs = _repair_op_spec(entry, spec)
    eff_dry = bool(dry_run or spec.get("dryRun", False) or spec.get("dry_run", False))
    explicit_page = spec.get("requirePage")
    with _page_guard(resolve, explicit_page if not eff_dry else None) as page_switched:
        res = _dispatch(resolve, op, entry, spec, eff_dry)
    if isinstance(res, dict):
        if repairs:
            res["repairedParams"] = repairs
        if page_switched:
            res["pageGuarded"] = str(explicit_page).lower()
    return res


def _dispatch(resolve: Any, op: str, entry: Optional[Op], spec: Dict[str, Any], dry_run: bool) -> Any:
    if entry is None:
        suggestions = difflib.get_close_matches(op, KNOWN_OPS, n=3, cutoff=0.55)
        hint = f"Did you mean: {', '.join(suggestions)}?" if suggestions else "Check SKILL.md or README.md for supported op names."
        raise ServalError(
            f"Unknown op: {op!r}",
            code="UNKNOWN_OP",
            fix=hint,
            details={"suggestions": suggestions} if suggestions else None,
        )
    if entry.workflow:
        return entry.run(resolve, spec, dry_run=dry_run)

    _check_required(op, spec, entry.required)
    if entry.check:
        entry.check(op, spec)
    _check_numeric(spec, entry.numeric)

    if dry_run:
        if op == "validate_dctl":
            err = resolve.ValidateDCTL(str(spec["source"]))
            return {"dryRun": True, "valid": err is None, "error": err}
        preview: Dict[str, Any] = {"dryRun": True, "op": op, "wouldExecute": True}
        if "target" in spec and spec["target"] is not None:
            tl = _get_timeline(resolve, spec.get("timeline"))
            items = _resolve_target_items(tl, spec["target"])
            preview["wouldAffectCount"] = len(items)
            preview["targets"] = [{"id": _safe(it.GetUniqueId), "name": _safe(it.GetName)} for it in items[:25]]
        return preview

    return entry.run(resolve, spec)


def _op_open_page(resolve: Any, spec: Dict[str, Any]) -> Any:
    return {"changed": bool(resolve.OpenPage(str(spec["page"])))}


def _op_save_project(resolve: Any, spec: Dict[str, Any]) -> Any:
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("ProjectManager unavailable")
    return {"saved": bool(pm.SaveProject())}


def _op_load_project(resolve: Any, spec: Dict[str, Any]) -> Any:
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("ProjectManager unavailable")
    name = spec["name"]
    p = pm.LoadProject(name)
    if p is None:
        raise ServalError(f"Failed to load project {name!r}", code="PROJECT_NOT_FOUND")
    return {"project": _safe(p.GetName)}


def _op_set_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    tl = _get_timeline(resolve, spec["name"])
    return {"ok": bool(proj.SetCurrentTimeline(tl)), "timeline": _safe(tl.GetName)}


def _op_create_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    name = spec["name"]
    tc = spec.get("timecode")
    tl = mp.CreateEmptyTimeline(name, tc) if tc else mp.CreateEmptyTimeline(name)
    if tl is None:
        raise ServalError(f"CreateEmptyTimeline({name!r}) failed (name may already exist)")
    return {"timeline": _safe(tl.GetName)}


def _op_duplicate_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    new_name = spec["name"]
    dup = tl.DuplicateTimeline(new_name)
    if dup is None:
        raise ServalError(f"DuplicateTimeline({new_name!r}) failed")
    return {"timeline": _safe(dup.GetName)}


def _op_set_timecode(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    return {"ok": bool(tl.SetCurrentTimecode(spec["tc"]))}


def _op_import_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    file_path = os.path.abspath(os.path.expanduser(spec["path"]))
    opts = dict(spec.get("options") or {})
    for k in ("timelineName", "importSourceClips", "sourceClipsPath", "interlaceProcessing", "setProjectSettings"):
        if k in spec and spec[k] is not None:
            opts[k] = spec[k]
    if "sourceClipsFolders" in spec and isinstance(spec["sourceClipsFolders"], list):
        opts["sourceClipsFolders"] = [
            _find_folder_by_path(mp, str(fp), create=False)
            for fp in spec["sourceClipsFolders"]
        ]
    tl = mp.ImportTimelineFromFile(file_path, opts) if opts else mp.ImportTimelineFromFile(file_path)
    if tl is None:
        raise ServalError(f"ImportTimelineFromFile({file_path!r}) failed")
    return {"timeline": _safe(tl.GetName)}


def _op_import_media(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    paths = spec.get("paths")
    if isinstance(paths, str):
        paths = [paths]
    # Regular files must be passed as string paths (Resolve 21.2.1 silently returns [] for
    # dict entries like {"FilePath": p} without StartIndex/EndIndex sequence keys).
    if all(isinstance(p, dict) for p in paths):
        payload: List[Any] = [
            {**p, "FilePath": os.path.abspath(os.path.expanduser(str(p["FilePath"])))}
            if "FilePath" in p else dict(p)
            for p in paths
        ]
    else:
        payload = [os.path.abspath(os.path.expanduser(str(p))) for p in paths]
    items = _iter_values(mp.ImportMedia(payload))
    return {"imported": len(items), "names": [_safe(x.GetName) for x in items]}


def _op_create_bin(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    name = spec["name"]
    parent = mp.GetCurrentFolder() if spec.get("under") == "current" else mp.GetRootFolder()
    folder = mp.AddSubFolder(parent, name)
    if folder is None:
        raise ServalError(f"AddSubFolder({name!r}) failed")
    if spec.get("select", True):
        mp.SetCurrentFolder(folder)
    return {"folder": _safe(folder.GetName)}


def _op_append_clips(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    clip_infos = []
    for entry in spec["clips"]:
        if isinstance(entry, str):
            entry = {"name": entry}
        matches = _find_media_pool_items(
            mp,
            names=[entry["name"]] if entry.get("name") else None,
            ids=[entry["id"]] if entry.get("id") else None,
        )
        if not matches:
            raise ServalError(f"MediaPoolItem not found: {entry!r}", code="TARGET_NOT_FOUND")
        info: Dict[str, Any] = {"mediaPoolItem": matches[0]}
        for k in ("startFrame", "endFrame", "mediaType", "trackIndex", "recordFrame"):
            if k in entry and entry[k] is not None:
                info[k] = entry[k]
        clip_infos.append(info)

    target_tl_name = spec.get("timeline")
    if target_tl_name:
        target_tl = _get_timeline(resolve, str(target_tl_name))
        with _as_current_timeline(proj, target_tl):
            added = _iter_values(mp.AppendToTimeline(clip_infos))
    else:
        target_tl = _safe(proj.GetCurrentTimeline)
        added = _iter_values(mp.AppendToTimeline(clip_infos))
    return {
        "timeline": _safe(target_tl.GetName) if target_tl is not None else None,
        "appended": len(added),
        "ids": [_safe(x.GetUniqueId) for x in added],
    }


def _op_add_track(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    tt = str(spec.get("trackType", "video"))
    sub = spec.get("subType")
    ok = tl.AddTrack(tt, sub) if sub else tl.AddTrack(tt)
    return {"ok": bool(ok)}


def _op_delete_track(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    return {"ok": bool(tl.DeleteTrack(spec["trackType"], spec["trackIndex"]))}


def _track_op(apply: Callable[[Any, str, int, Dict[str, Any]], Any]) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        tl = _get_timeline(resolve, spec.get("timeline"))
        entries = spec.get("tracks") or [spec]
        updated = 0
        failed_entries: List[Dict[str, Any]] = []
        for entry in entries:
            tt = entry["trackType"]
            ti = entry["trackIndex"]
            if bool(apply(tl, tt, ti, entry)):
                updated += 1
            else:
                failed_entries.append({"trackType": tt, "trackIndex": ti})
        out: Dict[str, Any] = {"ok": len(failed_entries) == 0, "updated": updated, "total": len(entries)}
        if failed_entries:
            out["failed"] = failed_entries
        return out

    return run


def _items_op(
    method: str,
    args: Callable[[Dict[str, Any]], Tuple[Any, ...]] = lambda spec: (),
    *,
    node_graph: bool = False,
) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        items = _resolve_target_items(_get_timeline(resolve, spec.get("timeline")), spec.get("target"))
        call_args = args(spec)
        return _apply_to_items(items, lambda obj: getattr(obj, method)(*call_args), require_node_graph=node_graph)

    return run


def _insert_op(method: str) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        it = getattr(_get_timeline(resolve, spec.get("timeline")), method)(spec["name"])
        return {"ok": it is not None, "id": _safe(it.GetUniqueId) if it else None}

    return run


def _op_delete_clips(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    ripple = bool(spec.get("ripple", False))
    return {"ok": bool(tl.DeleteClips(items, ripple)), "count": len(items)}


def _op_delete_gaps(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    return {"ok": bool(tl.DeleteGaps())}


def _op_trim(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    linked = bool(spec.get("linked", True))
    subframe = bool(spec.get("subframe", False))
    has_start = spec.get("start") is not None
    has_end = spec.get("end") is not None
    has_dur = spec.get("duration") is not None
    results = []
    for it in items:
        r: Dict[str, Any] = {"id": _safe(it.GetUniqueId)}
        cur_s = _safe(it.GetStart)
        cur_e = _safe(it.GetEnd)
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
        r["startAfter"] = _safe(it.GetStart)
        r["endAfter"] = _safe(it.GetEnd)
        results.append(r)
    return {"results": results}


def _op_move(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    pos: Dict[str, Any] = {}
    if "trackIndex" in spec and spec["trackIndex"] is not None:
        pos["trackIndex"] = int(spec["trackIndex"])
    if "startFrame" in spec and spec["startFrame"] is not None:
        pos["startFrame"] = float(spec["startFrame"])
    linked = bool(spec.get("linked", True))
    subframe = bool(spec.get("subframe", False))
    if len(items) == 1:
        ok = bool(items[0].SetPosition(pos, linked, subframe))
    else:
        ok = bool(tl.MoveItems(items, pos, linked, subframe))
    return {"ok": ok, "count": len(items)}


def _op_move_items(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    raw_items = _resolve_target_items(tl, spec.get("target"))
    items = [it for it in raw_items if _safe(it.GetType) != "transition"]
    if not items:
        raise ServalError("move_items target resolved to no non-transition clips", code="TARGET_NOT_FOUND")
    pos: Dict[str, Any] = {}
    if "trackIndex" in spec and spec["trackIndex"] is not None:
        pos["trackIndex"] = int(spec["trackIndex"])
    if "startFrame" in spec and spec["startFrame"] is not None:
        pos["startFrame"] = float(spec["startFrame"])
    else:
        starts = [float(_safe(it.GetStart)) for it in items if _safe(it.GetStart) is not None]
        if starts:
            pos["startFrame"] = min(starts)
    move_linked_items = bool(spec.get("moveLinkedItems", spec.get("linked", False)))
    subframe = bool(spec.get("subframePrecision", spec.get("subframe", False)))
    ok = bool(tl.MoveItems(items, pos, move_linked_items, subframe))
    return {"ok": ok, "count": len(items), "position": pos, "moveLinkedItems": move_linked_items}


def _op_add_transition(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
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
            created.append(_safe(tr.GetUniqueId))
    return {"added": len(created), "ids": created}


def _op_add_effect(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    added = 0
    for it in items:
        if it.AddEffect(spec["category"], spec["id"]) is not None:
            added += 1
    return {"added": added, "count": len(items)}


def _op_set_clip_color(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    mapping = spec.get("mapping")
    if isinstance(mapping, dict):
        id_to_item: Dict[str, Any] = {}
        for it in _timeline_items(tl):
            uid = _safe(it.GetUniqueId)
            if uid:
                id_to_item[str(uid)] = it
        updated = 0
        skipped_generators = 0
        missing: List[str] = []
        failed_ids: List[str] = []
        for cid, color in mapping.items():
            it = id_to_item.get(str(cid))
            if it is None:
                missing.append(str(cid))
                continue
            if _safe(it.GetType) == "generator":
                skipped_generators += 1
                continue
            if bool(it.SetClipColor(str(color))):
                updated += 1
            else:
                failed_ids.append(str(cid))
        out_col: Dict[str, Any] = {
            "ok": not missing and not failed_ids,
            "updated": updated,
            "total": len(mapping),
            "skippedGenerators": skipped_generators,
        }
        if missing:
            out_col["missing"] = missing
        if failed_ids:
            out_col["failed"] = failed_ids
        if skipped_generators:
            out_col["note"] = "DaVinci Resolve generators (e.g. Solid Color, Text) do not support SetClipColor and were skipped."
        return out_col

    items = _resolve_target_items(tl, spec.get("target"))
    color = spec["color"]
    non_gen = [it for it in items if _safe(it.GetType) != "generator"]
    skipped_gen = len(items) - len(non_gen)
    res = _apply_to_items(non_gen, lambda it: it.SetClipColor(color)) if non_gen else {"ok": True, "count": 0, "succeeded": 0}
    if skipped_gen:
        res["skippedGenerators"] = skipped_gen
        res["note"] = "DaVinci Resolve generators (e.g. Solid Color, Text) do not support SetClipColor and were skipped."
    return res


def _op_add_marker(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    frame_id = spec["frame"]
    color = str(spec.get("color", "Blue"))
    name = str(spec.get("name", ""))
    note = str(spec.get("note", ""))
    dur = int(spec.get("duration", 1))
    custom = spec.get("customData")
    if "target" in spec and spec["target"] is not None:
        items = _resolve_target_items(tl, spec["target"])
        return _apply_to_items(
            items,
            lambda it: it.AddMarker(frame_id, color, name, note, dur, custom)
            if custom is not None
            else it.AddMarker(frame_id, color, name, note, dur),
        )
    ok = bool(tl.AddMarker(frame_id, color, name, note, dur, custom) if custom is not None else tl.AddMarker(frame_id, color, name, note, dur))
    return {"ok": ok}


def _op_delete_marker(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    frame_id = spec["frame"]
    if "target" in spec and spec["target"] is not None:
        items = _resolve_target_items(tl, spec["target"])
        return _apply_to_items(items, lambda it: it.DeleteMarkerAtFrame(frame_id))
    return {"ok": bool(tl.DeleteMarkerAtFrame(frame_id))}


def _op_normalize_audio(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    opts = spec.get("options")
    ok = bool(tl.NormalizeAudioLevel(items, opts) if opts else tl.NormalizeAudioLevel(items))
    return {"ok": ok, "count": len(items)}


def _op_detect_scene_cuts(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    return {"started": bool(tl.DetectSceneCuts())}


def _op_create_subtitles(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    opts = spec.get("options")
    return {"started": bool(tl.CreateSubtitlesFromAudio(opts) if opts else tl.CreateSubtitlesFromAudio())}


def _speed_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    opts: Dict[str, Any] = {"Percentage": float(spec["percentage"])}
    for k, api_k in (
        ("pitchCorrection", "PitchCorrection"),
        ("stretchKeyframes", "StretchKeyframesToFit"),
        ("ripple", "RippleTimeline"),
    ):
        if k in spec:
            opts[api_k] = bool(spec[k])
    return (opts,)


def _fades_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    fades: Dict[str, int] = {}
    if spec.get("fadeIn") is not None:
        fades["FadeIn"] = int(spec["fadeIn"])
    if spec.get("fadeOut") is not None:
        fades["FadeOut"] = int(spec["fadeOut"])
    return (fades,)


def _cdl_args(spec: Dict[str, Any]) -> Tuple[Any, ...]:
    cdl = dict(spec["cdl"])
    cdl.setdefault("NodeIndex", int(spec.get("node", 1)))
    if not isinstance(cdl["NodeIndex"], int):
        try:
            cdl["NodeIndex"] = int(cdl["NodeIndex"])
        except (TypeError, ValueError):
            pass
    return (cdl,)


def _op_apply_auto_color(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = _get_timeline(resolve, spec.get("timeline"))
    items = _resolve_target_items(tl, spec.get("target"))
    auto_guard = bool(spec.get("pageGuard", True))
    with _page_guard(resolve, "color" if auto_guard else None) as switched:
        out_ac = _apply_to_items(items, lambda it: it.ApplyAutoColor())
    if switched:
        out_ac["pageGuarded"] = "color"
    return out_ac


def _op_validate_dctl(resolve: Any, spec: Dict[str, Any]) -> Any:
    err = resolve.ValidateDCTL(spec["source"])
    return {"valid": err is None, "error": err}


def _op_load_render_preset(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    return {"ok": bool(proj.LoadRenderPreset(spec["name"]))}


def _op_set_render_settings(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    return {"ok": bool(proj.SetRenderSettings(dict(spec["settings"])))}


def _op_add_render_job(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    jid = proj.AddRenderJob()
    return {"jobId": jid}


def _op_start_render(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    jids = spec.get("jobIds")
    if isinstance(jids, str):
        jids = [jids]
    ok = bool(proj.StartRendering(jids)) if jids else bool(proj.StartRendering())
    return {"started": ok}


def _op_stop_render(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = _get_project(resolve)
    proj.StopRendering()
    return {"stopped": True}


_NAME = (("name", _TEXT),)
_PATH = (("path", _TEXT),)
_NODE_ALIASES = (("nodeIndex", "node"), ("NodeIndex", "node"))
_FRAME_ALIASES = (("frameId", "frame"),)
_MOVE_NUMERIC = {"trackIndex": int, "startFrame": float}
OPS: Dict[str, Op] = {
    "conform_audit": Op(wf_conform.op_conform_audit, workflow=True),
    "add_take_conform": Op(wf_conform.op_add_take_conform, workflow=True),
    "finalize_takes": Op(wf_conform.op_finalize_takes, workflow=True),
    "replace_clip_safe": Op(wf_conform.op_replace_clip_safe, workflow=True),
    "batch_append": Op(wf_media.op_batch_append, workflow=True),
    "batch_move_clips": Op(wf_media.op_batch_move_clips, workflow=True),
    "export_timeline": Op(wf_render.op_export_timeline, workflow=True),
    "batch_render_ranges": Op(wf_render.op_batch_render_ranges, workflow=True),
    "set_color_space_batch": Op(wf_media.op_set_color_space_batch, workflow=True),
    "rename_bin": Op(wf_media.op_rename_bin, aliases=(("folderPath", "path"),), workflow=True),
    "decompose_compound": Op(wf_media.op_decompose_compound, workflow=True),
    "open_page": Op(_op_open_page, required=(("page", _TEXT),)),
    "save_project": Op(_op_save_project),
    "load_project": Op(_op_load_project, required=_NAME),
    "set_timeline": Op(_op_set_timeline, required=_NAME),
    "create_timeline": Op(_op_create_timeline, required=_NAME),
    "duplicate_timeline": Op(_op_duplicate_timeline, required=_NAME),
    "set_timecode": Op(_op_set_timecode, aliases=(("timecode", "tc"),), required=(("tc", _TEXT),)),
    "import_timeline": Op(_op_import_timeline, required=_PATH),
    "import_media": Op(_op_import_media, check=_check_import_media),
    "create_bin": Op(_op_create_bin, required=_NAME),
    "append_clips": Op(_op_append_clips, check=lambda op, spec: _require_list(spec, "clips", op)),
    "add_track": Op(_op_add_track),
    "delete_track": Op(_op_delete_track, required=_TRACK_ID, numeric={"trackIndex": int}),
    "set_track_name": Op(
        _track_op(lambda tl, tt, ti, e: tl.SetTrackName(tt, ti, str(e["name"]))),
        check=_check_track_batch(("name", _TEXT)),
    ),
    "set_track_enabled": Op(
        _track_op(lambda tl, tt, ti, e: tl.SetTrackEnable(tt, ti, bool(e["enabled"]))),
        check=_check_track_batch(("enabled", bool)),
    ),
    "set_track_locked": Op(
        _track_op(lambda tl, tt, ti, e: tl.SetTrackLock(tt, ti, bool(e["locked"]))),
        check=_check_track_batch(("locked", bool)),
    ),
    "delete_clips": Op(_op_delete_clips),
    "delete_gaps": Op(_op_delete_gaps),
    "trim": Op(
        _op_trim,
        aliases=(("startFrame", "start"), ("endFrame", "end")),
        check=_check_trim,
        numeric={"start": float, "end": float, "duration": float, "leftOffset": float, "rightOffset": float},
    ),
    "move": Op(_op_move, check=_check_move, numeric=_MOVE_NUMERIC),
    "move_items": Op(_op_move_items, check=_check_move, numeric=_MOVE_NUMERIC),
    "set_speed": Op(_items_op("SetSpeed", _speed_args), required=(("percentage", (int, float)),), numeric={"percentage": float}),
    "set_fades": Op(
        _items_op("SetFades", _fades_args),
        aliases=(("fade_in", "fadeIn"), ("fade_out", "fadeOut")),
        check=_check_fades,
        numeric={"fadeIn": int, "fadeOut": int},
    ),
    "add_transition": Op(_op_add_transition, aliases=(("transitionType", "type"),), numeric={"duration": int}),
    "add_effect": Op(_op_add_effect, aliases=(("effectId", "id"),), required=(("category", _TEXT), ("id", _TEXT))),
    "set_properties": Op(_items_op("SetProperties", lambda spec: (spec["properties"],)), required=(("properties", dict),)),
    "set_enabled": Op(_items_op("SetClipEnabled", lambda spec: (spec["enabled"],)), required=(("enabled", bool),)),
    "set_clip_color": Op(_op_set_clip_color, check=_check_clip_color),
    "rename": Op(_items_op("SetName", lambda spec: (spec["name"],)), required=_NAME),
    "add_marker": Op(_op_add_marker, aliases=_FRAME_ALIASES, required=(("frame", int),), numeric={"frame": int, "duration": int}),
    "delete_marker": Op(_op_delete_marker, aliases=_FRAME_ALIASES, required=(("frame", int),), numeric={"frame": int}),
    "ripple_silence": Op(_items_op("RippleDeleteSilence", lambda spec: (spec["options"],) if spec.get("options") else ())),
    "normalize_audio": Op(_op_normalize_audio),
    "insert_title": Op(_insert_op("InsertTitleIntoTimeline"), required=_NAME),
    "insert_fusion_title": Op(_insert_op("InsertFusionTitleIntoTimeline"), required=_NAME),
    "insert_generator": Op(_insert_op("InsertGeneratorIntoTimeline"), required=_NAME),
    "detect_scene_cuts": Op(_op_detect_scene_cuts),
    "create_subtitles": Op(_op_create_subtitles),
    "set_lut": Op(
        _items_op("SetLUT", lambda spec: (int(spec.get("node", 1)), spec["path"]), node_graph=True),
        aliases=_NODE_ALIASES + (("lutPath", "path"), ("lut", "path")),
        required=_PATH,
        numeric={"node": int},
    ),
    "set_cdl": Op(_items_op("SetCDL", _cdl_args), aliases=_NODE_ALIASES, repair=_repair_cdl, required=(("cdl", dict),), numeric={"node": int}),
    "apply_drx": Op(
        _items_op(
            "ApplyGradeFromDRX",
            lambda spec: (os.path.abspath(os.path.expanduser(spec["path"])), int(spec.get("gradeMode", 0))),
            node_graph=True,
        ),
        aliases=(("drxPath", "path"),),
        required=_PATH,
        numeric={"gradeMode": int},
    ),
    "apply_auto_color": Op(_op_apply_auto_color),
    "set_node_enabled": Op(
        _items_op("SetNodeEnabled", lambda spec: (spec["node"], spec["enabled"]), node_graph=True),
        aliases=_NODE_ALIASES,
        required=(("node", int), ("enabled", bool)),
        numeric={"node": int},
    ),
    "set_node_label": Op(
        _items_op("SetNodeLabel", lambda spec: (spec["node"], spec["label"]), node_graph=True),
        aliases=_NODE_ALIASES,
        required=(("node", int), ("label", str)),
        numeric={"node": int},
    ),
    "reset_grades": Op(_items_op("ResetAllGrades", node_graph=True)),
    "validate_dctl": Op(_op_validate_dctl, required=(("source", str),)),
    "load_render_preset": Op(_op_load_render_preset, required=_NAME),
    "set_render_settings": Op(_op_set_render_settings, required=(("settings", dict),)),
    "add_render_job": Op(_op_add_render_job),
    "start_render": Op(_op_start_render),
    "stop_render": Op(_op_stop_render),
    "export_frame": Op(cmd_frame, required=(("out", _TEXT),), numeric={"offset": int, "max_dim": int, "quality": int}),
    "export_thumbnails": Op(cmd_thumbs, required=(("out", _TEXT), ("frames", list)), numeric={"max_dim": int, "quality": int}),
    "exec": Op(cmd_exec, required=(("code", _TEXT),), numeric={"timeout": float}),
}
KNOWN_OPS = tuple(OPS)
