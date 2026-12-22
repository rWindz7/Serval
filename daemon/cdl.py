import math

from batch_preview import marker, may_appear
from bridge import INDEX, NAMES, Numbered, read
from errors import ServalError, bad
from item_ops import options, outcome
from resolve_core import method, safe, values, whole
from step import read_params

KEYS = ("Slope", "Offset", "Power", "Saturation")
IDENTITY = {"Slope": "1.0 1.0 1.0", "Offset": "0.0 0.0 0.0", "Power": "1.0 1.0 1.0", "Saturation": 1.0}
_SHOWN = 50
_NEEDS = {
    "no_node_graph": "node",
    "node_not_found": "node",
    "node_label_not_found": "node_label",
    "node_label_ambiguous": "unique_node_label",
}


def set_cdl(s):
    _repair(s)
    read_params(s["op"], s, "cdl:dict")
    wanted = _parse(s["cdl"], "cdl.")
    if len(wanted) < len(KEYS) and not s["fillMissing"]:
        fix = "Add the missing ones, or set \"fillMissing\": true to keep the node's current values for them."
        raise bad(f"set_cdl needs {', '.join(KEYS)}, got only {list(wanted)}", fix)
    node = _node(s)
    clips, skipped = _video_clips(s, node)
    return _apply(s, node, [(clip, row, wanted, {}) for clip, row in clips], skipped)


def _repair(s):
    cdl = s.get("cdl", {})
    if not isinstance(cdl, dict):
        return
    cdl = dict(cdl)
    for alias, key in [(key.lower(), key) for key in KEYS] + [("nodeIndex", "NodeIndex"), ("node", "NodeIndex")]:
        if alias in cdl and key not in cdl:
            cdl[key] = cdl.pop(alias)
            s.repaired.append(f"cdl.{alias}->cdl.{key}")
    for key in KEYS:
        for alias in (key.lower(), key):
            if alias in s:
                cdl.setdefault(key, s.pop(alias))
                s.repaired.append(f"{alias}->cdl.{key}")
    saturation = cdl.get("Saturation", 1.0)
    if not isinstance(saturation, (float, bool)) and safe(lambda: float(saturation)) is not None:
        cdl["Saturation"] = float(saturation)
        s.repaired.append("cdl.Saturation->float")
    if cdl:
        s["cdl"] = cdl


def _parse(raw, where):
    """The values as SetCDL takes them: three numbers in a text, but the saturation as a number."""
    parsed = {}
    for key in KEYS:
        if key not in raw:
            continue
        val, size = raw[key], 1 if key == "Saturation" else 3
        parts = val.split() if isinstance(val, str) else [val] if size == 1 else val
        numbers = safe(lambda: [float(part) for part in parts], [])
        if len(numbers) != size or isinstance(val, bool) or not all(map(math.isfinite, numbers)):
            fix = None if size == 1 else 'Use a string like "1.0 1.0 1.0".'
            raise bad(f"{where}{key} must be {'a number' if size == 1 else 'three numbers'}, got {val!r}", fix)
        parsed[key] = numbers[0] if size == 1 else " ".join(str(part).strip() for part in parts)
    return parsed


def _node(s):
    node = s.get("node", safe(lambda: s["cdl"]["NodeIndex"], 1))
    if isinstance(node, str):
        label = node.strip()
        return int(label) if label.isdigit() else label or node
    number = safe(lambda: whole(node))
    if number is None:
        raise bad(f"'node' must be a 1-based node number or a node label, got {node!r}")
    return number


def _video_clips(s, node):
    nodes = {"count": "GetNumNodes"} if type(node) is int else {"labels": ("GetNumNodes", Numbered({"label": ("GetNodeLabel", INDEX)}))}
    tree = NAMES | {"track": "GetTrackTypeAndIndex", "type": "GetType", "graph": ("GetNodeGraph", nodes)}
    rows = list(zip(s.targets, read(s.targets, tree)))
    video = [(clip, row) for clip, row in rows if (values(row.pop("track")) or ["video"])[0] == "video"]
    ungraded = ("transition", "generator") if len(rows) > 1 else ()
    graded = [(clip, row) for clip, row in video if row["type"] not in ungraded]
    if not graded:
        message, fix = "CDL applies to video clips, and the target has none", "Target clips on a video track."
        raise ServalError(message, "TARGET_NOT_FOUND", fix, need=("clip", s.get("target")))
    skipped = [{"id": row["id"], "name": row["name"], "reason": "no_node_graph"} for _, row in video if row["type"] in ungraded]
    return graded, skipped


def _find_node(graph, node):
    if graph is None:
        return "no_node_graph"
    if type(node) is int:
        return node if 1 <= node <= (graph["count"] or 0) else "node_not_found"
    found = [i for i, row in enumerate(graph["labels"] or (), 1) if row["label"] == node]
    return found[0] if len(found) == 1 else "node_label_ambiguous" if found else "node_label_not_found"


def _plan(chosen, node):
    nodes = [_find_node(row["graph"], node) for _, row, *_ in chosen]
    before = {}
    for number in set(nodes) - _NEEDS.keys():
        at = [i for i, found in enumerate(nodes) if found == number]
        before |= zip(at, read([chosen[i][0] for i in at], {"cdl": ("GetCDL", number, set(KEYS))}))
    plans = []
    for i, (_, row, wanted, more) in enumerate(chosen):
        plan = {"id": row["id"], "name": row["name"]}
        if i in before:
            old = before[i]["cdl"] or {}
            old = {key: old[key] for key in KEYS} | {"Saturation": float(old["Saturation"])} if len(old) == len(KEYS) else {}
            plan |= {"node": nodes[i], "before": old or None}
            after = old | wanted
            plan |= {"after": after} if len(after) == len(KEYS) else {"error": "current_cdl_unreadable"}
        else:
            plan["error"] = nodes[i]
        plans.append(plan | more)
    return plans


def _apply(s, node, chosen, skipped):
    """`chosen` lists each clip, what was read of it, the values to write and what else to report about it."""
    plans = _plan(chosen, node)
    failed = [plan for plan in plans if "error" in plan]
    if failed and not s.dry:
        raise ServalError(
            f"{s['op']}: {len(failed)} of {len(plans)} target(s) cannot be written; nothing was changed",
            "TARGET_NOT_FOUND",
            "Run the op with --dry-run to see each target's error, then fix 'node' or 'target'.",
            details={"failed": failed[:_SHOWN]},
        )
    if s.dry:
        needs = {_NEEDS.get(plan["error"]) for plan in failed}
        pending = bool(needs) and all(need and may_appear(need, s.get("target"), node) for need in needs)
        fine = pending or not failed
        out = s.planned() | {"ok": fine, "wouldExecute": fine, "wouldAffectCount": len(plans), "failedCount": len(failed)}
        out |= marker("node") if pending else {}
    else:
        for (clip, *_), plan in zip(chosen, plans):
            write = method(clip, "SetCDL")
            if not safe(lambda: write({"NodeIndex": plan["node"]} | plan["after"])):
                plan["error"] = "Resolve call returned False"
        failed = [plan for plan in plans if "error" in plan]
        out = outcome(failed, count=len(plans), applied=len(plans) - len(failed))
    undo = [
        {"op": "set_cdl", **options(s, "timeline"), "target": {"id": plan["id"]}, "node": plan["node"], "cdl": plan["before"]}
        for plan in plans
        if "error" not in plan and plan["before"]
    ]
    return out | {"skippedCount": len(skipped), "skipped": skipped[:_SHOWN], "targets": plans[:_SHOWN], "undo": undo}


def _read_file(path):
    import xml.etree.ElementTree as ET

    try:
        root = ET.parse(path).getroot()
    except FileNotFoundError:
        raise ServalError(f"CDL file not found: {path}", "FILE_NOT_FOUND", need=("file", None, path)) from None
    except (ET.ParseError, OSError) as exc:
        raise bad(f"Cannot read CDL file {path}: {exc}", "Pass an ASC CDL .cc, .ccc or .cdl XML file.") from exc

    def tag(element):
        return str(element.tag).rsplit("}", 1)[-1].lower()

    found, seen = [], set()
    for correction in root.iter():
        if tag(correction) != "colorcorrection":
            continue
        cdl_id = (correction.get("id") or "").strip() or None
        if cdl_id and cdl_id.lower() in seen:
            raise bad(f"CDL file {path} has duplicate ColorCorrection id {cdl_id!r}")
        seen.add((cdl_id or "").lower())
        texts = {}
        for element in correction.iter():
            texts.setdefault(tag(element), (element.text or "").strip())
        raw = {key: texts[key.lower()] for key in KEYS if key.lower() in texts}
        found.append((cdl_id, IDENTITY | _parse(raw, f"ColorCorrection {cdl_id or '(no id)'}: ")))
    if not found:
        fix = "ColorCorrectionRef entries are not followed; pass the .ccc file they point to."
        raise bad(f"No ColorCorrection found in {path}", fix)
    return found


def apply_cdl_file(s):
    path = s["path"]
    corrections = _read_file(path)
    node = _node(s)
    one = corrections[0] if len(corrections) == 1 and "target" in s else None
    s.setdefault("target", "playhead" if "target" in s.nulls else "all")
    clips, skipped = _video_clips(s, node)
    by_id = {found[0].lower(): found for found in corrections if found[0]}
    ids = sorted(cdl_id for cdl_id, _ in by_id.values())
    if "id" in s:
        one = by_id.get(str(s["id"]).lower())
        if one is None:
            message = f"No ColorCorrection with id {s['id']!r} in {path}"
            raise ServalError(message, "TARGET_NOT_FOUND", details={"ids": ids[:_SHOWN]})

    def match(name):
        name = str(name or "").lower()
        return one or by_id.get(name) or by_id.get(name.rsplit(".", 1)[0])

    matches = [(clip, row, match(row["name"])) for clip, row in clips]
    chosen = [(clip, row, found[1], {"cdlId": found[0]}) for clip, row, found in matches if found]
    if not chosen:
        raise ServalError(
            f"No target clip name matches a ColorCorrection id in {path}",
            "TARGET_NOT_FOUND",
            "Clip names are matched with and without their extension, ignoring case. Pass 'id' to apply one correction to the targets.",
            details={"ids": ids[:_SHOWN]},
            need=("clip_name", s["target"]),
        )
    unmatched = [{"id": row["id"], "name": row["name"]} for _, row, found in matches if not found]
    used = {more["cdlId"] for *_, more in chosen}
    return _apply(s, node, chosen, skipped) | {
        "file": path,
        "unmatchedCount": len(unmatched),
        "unmatched": unmatched[:_SHOWN],
        "unusedIds": [cdl_id for cdl_id in ids if cdl_id not in used][:_SHOWN],
    }
