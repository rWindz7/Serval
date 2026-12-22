from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

from batch_preview import marker, may_appear
from resolve_core import (
    ServalError,
    Unmet,
    abs_path,
    get_timeline,
    iter_values,
    resolve_method,
    resolve_target_items,
    safe,
)

KEYS = ("Slope", "Offset", "Power", "Saturation")
_TRIPLES = ("Slope", "Offset", "Power")
_IDENTITY = {"Slope": "1.0 1.0 1.0", "Offset": "0.0 0.0 0.0", "Power": "1.0 1.0 1.0", "Saturation": 1.0}
_REPORT_CAP = 50
_UNGRADED_TYPES = ("transition", "generator")


def _triple(key: str, val: Any, where: str) -> str:
    parts = val.split() if isinstance(val, str) else val if isinstance(val, (list, tuple)) else None
    try:
        nums = [float(p) for p in parts]
    except (TypeError, ValueError):
        nums = []
    if len(nums) != 3 or not all(math.isfinite(n) for n in nums):
        raise ServalError(f"{where}{key} must be three numbers, got {val!r}", code="INVALID_PARAMS", fix='Use a string like "1.0 1.0 1.0".')
    return " ".join(str(p).strip() for p in parts)


def _saturation(val: Any, where: str) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        num = math.nan
    if isinstance(val, bool) or not math.isfinite(num):
        raise ServalError(f"{where}Saturation must be a number, got {val!r}", code="INVALID_PARAMS")
    return num


def parse_values(raw: Dict[str, Any], where: str = "cdl.") -> Dict[str, Any]:
    out: Dict[str, Any] = {k: _triple(k, raw[k], where) for k in _TRIPLES if k in raw}
    if "Saturation" in raw:
        out["Saturation"] = _saturation(raw["Saturation"], where)
    return out


def node_ref(spec: Dict[str, Any]) -> Any:
    cdl = spec.get("cdl")
    raw = spec.get("node", cdl.get("NodeIndex", 1) if isinstance(cdl, dict) else 1)
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    if isinstance(raw, str) and raw.strip():
        raw = int(raw.strip()) if raw.strip().isdigit() else raw.strip()
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ServalError(f"'node' must be a 1-based node number or a node label, got {raw!r}", code="INVALID_PARAMS")
    return raw


_NODE_NEEDS = {
    "no_node_graph": "node",
    "node_not_found": "node",
    "node_label_not_found": "node_label",
    "node_label_ambiguous": "unique_node_label",
}


def _find_node(item: Any, ref: Any) -> Tuple[Optional[int], Optional[str]]:
    graph = safe(item.GetNodeGraph)
    if graph is None:
        return None, "no_node_graph"
    count = int(safe(graph.GetNumNodes, 0) or 0)
    if isinstance(ref, int):
        return (ref, None) if 1 <= ref <= count else (None, "node_not_found")
    hits = [i for i in range(1, count + 1) if safe(lambda i=i: graph.GetNodeLabel(i)) == ref]
    if len(hits) == 1:
        return hits[0], None
    return None, "node_label_ambiguous" if hits else "node_label_not_found"


def read_cdl(item: Any, index: int) -> Optional[Dict[str, Any]]:
    raw = safe(lambda: item.GetCDL(index))
    if not isinstance(raw, dict) or not all(k in raw for k in KEYS):
        return None
    return {k: raw[k] for k in KEYS}


def _plan(item: Any, ref: Any, values: Dict[str, Any]) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"id": safe(item.GetUniqueId), "name": safe(item.GetName)}
    index, error = _find_node(item, ref)
    if error:
        return {**entry, "error": error}
    before = read_cdl(item, index)
    entry.update(node=index, before=before)
    if len(values) < len(KEYS):
        if before is None:
            return {**entry, "error": "current_cdl_unreadable"}
        values = {**before, **values}
    entry["after"] = {k: values[k] for k in KEYS}
    return entry


def _execute(spec: Dict[str, Any], pairs: List[Tuple[Any, Dict[str, Any]]], skipped: List[Dict[str, Any]], dry_run: bool) -> Dict[str, Any]:
    op = spec["op"]
    items = [it for it, _ in pairs]
    plans = [plan for _, plan in pairs]
    failed = [p for p in plans if "error" in p]
    undo_base = {"timeline": spec["timeline"]} if spec.get("timeline") is not None else {}

    def undo_for(chosen: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {"op": "set_cdl", **undo_base, "target": {"id": p["id"]}, "node": p["node"], "cdl": p["before"]}
            for p in chosen
            if p.get("before") is not None
        ]

    if dry_run:
        needs = {_NODE_NEEDS.get(p["error"]) for p in failed}
        pending = bool(needs) and all(need and may_appear(need, spec.get("target"), node_ref(spec)) for need in needs)
        return {
            "ok": pending or not failed,
            "dryRun": True,
            "op": op,
            "wouldExecute": pending or not failed,
            **(marker("node") if pending else {}),
            "wouldAffectCount": len(plans),
            "failedCount": len(failed),
            "skippedCount": len(skipped),
            "skipped": skipped[:_REPORT_CAP],
            "targets": plans[:_REPORT_CAP],
            "undo": undo_for([p for p in plans if "error" not in p]),
        }
    if failed:
        raise ServalError(
            f"{op}: {len(failed)} of {len(plans)} target(s) cannot be written; nothing was changed",
            code="TARGET_NOT_FOUND",
            fix="Run the op with --dry-run to see each target's error, then fix 'node' or 'target'.",
            details={"failed": failed[:_REPORT_CAP]},
        )
    written: List[Dict[str, Any]] = []
    for item, plan in zip(items, plans):
        set_cdl = resolve_method(item, "SetCDL")
        if safe(lambda: set_cdl({"NodeIndex": plan["node"], **plan["after"]})):
            written.append(plan)
        else:
            plan["error"] = "Resolve call returned False"
    errors = [p for p in plans if "error" in p]
    return {
        "ok": not errors,
        "count": len(plans),
        "applied": len(written),
        "failedCount": len(errors),
        "failed": errors[:_REPORT_CAP],
        "skippedCount": len(skipped),
        "skipped": skipped[:_REPORT_CAP],
        "targets": plans[:_REPORT_CAP],
        "undo": undo_for(written),
    }


def _video_items(resolve: Any, spec: Dict[str, Any], default_target: Any = None) -> Tuple[List[Any], List[Dict[str, Any]]]:
    items = resolve_target_items(get_timeline(resolve, spec.get("timeline")), spec.get("target", default_target))
    video = [it for it in items if (iter_values(safe(it.GetTrackTypeAndIndex)) or ["video"])[0] == "video"]
    skipped: List[Dict[str, Any]] = []
    if len(items) > 1:
        skipped = [
            {"id": safe(it.GetUniqueId), "name": safe(it.GetName), "reason": "no_node_graph"}
            for it in video
            if safe(it.GetType) in _UNGRADED_TYPES
        ]
        video = [it for it in video if safe(it.GetType) not in _UNGRADED_TYPES]
    if not video:
        raise Unmet(
            "CDL applies to video clips, and the target has none",
            code="TARGET_NOT_FOUND",
            kind="clip",
            target=spec.get("target"),
            fix="Target clips on a video track.",
        )
    return video, skipped


def op_set_cdl(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    values = parse_values(spec["cdl"])
    missing = [k for k in KEYS if k not in values]
    if missing and not spec.get("fillMissing"):
        raise ServalError(
            f"set_cdl needs all four CDL values; missing {missing}",
            code="INVALID_PARAMS",
            fix='Pass Slope, Offset, Power and Saturation, or set "fillMissing": true to keep the node\'s current values for the missing ones.',
        )
    ref = node_ref(spec)
    items, skipped = _video_items(resolve, spec)
    return _execute(spec, [(it, _plan(it, ref, values)) for it in items], skipped, dry_run)


def _local(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1].lower()


def _text(el: ET.Element, name: str) -> Optional[str]:
    for child in el.iter():
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return None


def parse_cdl_file(path: str) -> List[Tuple[Optional[str], Dict[str, Any]]]:
    try:
        root = ET.parse(path).getroot()
    except FileNotFoundError:
        raise Unmet(f"CDL file not found: {path}", code="FILE_NOT_FOUND", kind="file", name=path)
    except (ET.ParseError, OSError) as exc:
        raise ServalError(f"Cannot read CDL file {path}: {exc}", code="INVALID_PARAMS", fix="Pass an ASC CDL .cc, .ccc or .cdl XML file.")
    out: List[Tuple[Optional[str], Dict[str, Any]]] = []
    seen: set = set()
    for el in root.iter():
        if _local(el.tag) != "colorcorrection":
            continue
        cid = (el.get("id") or "").strip() or None
        if cid is not None:
            if cid.lower() in seen:
                raise ServalError(f"CDL file {path} has duplicate ColorCorrection id {cid!r}", code="INVALID_PARAMS")
            seen.add(cid.lower())
        raw = {k: _text(el, k.lower()) for k in KEYS}
        values = parse_values({k: v for k, v in raw.items() if v is not None}, f"ColorCorrection {cid or '(no id)'}: ")
        out.append((cid, {**_IDENTITY, **values}))
    if not out:
        raise ServalError(
            f"No ColorCorrection found in {path}",
            code="INVALID_PARAMS",
            fix="ColorCorrectionRef entries are not followed; pass the .ccc file they point to.",
        )
    return out


def _stem(name: str) -> str:
    return name.rsplit(".", 1)[0] if "." in name else name


def op_apply_cdl_file(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    path = abs_path(spec["path"])
    corrections = parse_cdl_file(path)
    ref = node_ref(spec)
    items, skipped = _video_items(resolve, spec, "all")
    by_id = {cid.lower(): (cid, values) for cid, values in corrections if cid}
    chosen: List[Tuple[Any, Optional[str], Dict[str, Any]]] = []
    unmatched: List[Dict[str, Any]] = []
    if spec.get("id") is not None:
        hit = by_id.get(str(spec["id"]).lower())
        if hit is None:
            raise ServalError(f"No ColorCorrection with id {spec['id']!r} in {path}", code="TARGET_NOT_FOUND", details={"ids": sorted(c for c, _ in by_id.values())[:_REPORT_CAP]})
        chosen = [(it, hit[0], hit[1]) for it in items]
    elif len(corrections) == 1 and spec.get("target") is not None:
        cid, values = corrections[0]
        chosen = [(it, cid, values) for it in items]
    else:
        for it in items:
            name = str(safe(it.GetName, "") or "")
            hit = by_id.get(name.lower()) or by_id.get(_stem(name).lower())
            if hit is None:
                unmatched.append({"id": safe(it.GetUniqueId), "name": name})
            else:
                chosen.append((it, hit[0], hit[1]))
        if not chosen:
            raise Unmet(
                f"No target clip name matches a ColorCorrection id in {path}",
                code="TARGET_NOT_FOUND",
                kind="clip_name",
                target=spec.get("target"),
                fix="Clip names are matched with and without their extension, ignoring case. Pass 'id' to apply one correction to the targets.",
                details={"ids": sorted(c for c, _ in by_id.values())[:_REPORT_CAP]},
            )
    pairs = [(it, {**_plan(it, ref, values), "cdlId": cid}) for it, cid, values in chosen]
    out = _execute(spec, pairs, skipped, dry_run)
    used = {cid.lower() for _, cid, _ in chosen if cid}
    out["file"] = path
    out["unmatchedCount"] = len(unmatched)
    out["unmatched"] = unmatched[:_REPORT_CAP]
    out["unusedIds"] = sorted(c for key, (c, _) in by_id.items() if key not in used)[:_REPORT_CAP]
    return out
