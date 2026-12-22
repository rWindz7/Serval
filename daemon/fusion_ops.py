import math
import os

from batch_preview import would_fail
from bridge import NAMES, SELF, read
from errors import ServalError, bad
from item_ops import outcome
from resolve_core import call, expose_ordered_dict_to_bridge, read_tracks, safe, track_label, values

_AUTO_POSITION = [-32768, -32768]


def _number(val):
    return int(val) if isinstance(val, float) and val.is_integer() else val


def _table(val):
    return {str(_number(key)): plain(item) for key, item in val.items() if key not in ("__flags", "__ctor")}


def _listed(table):
    numbers = [str(i + 1) for i in range(len(table))]
    return [table[number] for number in numbers] if table and table.keys() == set(numbers) else table


def plain(val):
    if not isinstance(val, dict):
        return _number(val)
    return _table(val).get("1") if val.get("__ctor") == "FuID" else _listed(_table(val))


def tool_entry(name, raw):
    inputs, links = {}, {}
    for key, val in (raw.get("Inputs") or {}).items():
        key = str(_number(key))
        if not isinstance(val, dict):
            inputs[key] = plain(val)
        elif val.get("SourceOp") is not None:
            links[key] = f"{val['SourceOp']}.{val.get('Source') or 'Output'}"
        elif val.get("Expression") is not None:
            inputs[key] = {"expression": val["Expression"]}
        else:
            table = _table(val)
            inputs[key] = table["Value"] if table.keys() == {"Value"} else _listed(table)
    out = {"name": name, "type": raw.get("__ctor"), "inputs": inputs, "links": links}
    extras = {"pos": (raw.get("ViewInfo") or {}).get("Pos"), "keyframes": raw.get("KeyFrames")}
    return out | {key: plain(val) for key, val in extras.items() if val is not None}


def _settings(comp):
    """The settings table of all tools; where Resolve cannot copy all at once, tool by tool."""
    tools = safe(lambda: comp.GetToolList(False)) or {}
    if not tools:
        return {}
    expose_ordered_dict_to_bridge()

    def copy(which):
        return (safe(lambda: comp.CopySettings(which)) or {}).get("Tools") or {}

    return copy(tools) or {name: raw for tool in values(tools) for name, raw in copy(tool).items()}


def _comp_entry(index, name, comp):
    attrs = safe(comp.GetAttrs) or {}
    return {
        "index": index,
        "name": name,
        "range": [_number(attrs.get("COMPN_RenderStart")), _number(attrs.get("COMPN_RenderEnd"))],
        "tools": [tool_entry(str(tool), raw) for tool, raw in _settings(comp).items() if isinstance(raw, dict)],
    }


def fusion(s):
    if "target" in s:
        clips = s.targets
    else:
        rows = read_tracks(s.timeline, {"clip": SELF, "comps": "GetFusionCompCount"}, ("video",)).values()
        clips = [row["clip"] for track in rows for row in track if row["comps"]]
    tree = NAMES | {"track": "GetTrackTypeAndIndex", "start": "GetStart", "end": "GetEnd", "comps": "GetFusionCompNameList"}
    items = read(clips, tree)
    for clip, item in zip(clips, items):
        names = [str(name) for name in values(item["comps"])]
        numbers = [_comp_index(names, s["comp"])] if "comp" in s else range(1, len(names) + 1)
        comps = [(i, safe(lambda: clip.GetFusionCompByIndex(i))) for i in numbers if i]
        item["comps"] = [_comp_entry(i, names[i - 1], comp) for i, comp in comps if comp is not None]
        item["track"] = track_label(*values(item["track"])) if item["track"] else None
    return {"timeline": safe(s.timeline.GetName), "count": len(items), "items": items}


class _Failed(Exception):
    def __init__(self, reason, **details):
        self.report = {"reason": reason, **details}


def _must(result, reason, **details):
    if result is None or result is False:
        raise _Failed(reason, **details)
    return result


def _comp_names(clip):
    return [str(name) for name in values(safe(clip.GetFusionCompNameList))]


def _comp_index(names, ref, strict=False):
    """The number of the comp that `ref`, a number from 1 or a name, selects. A name may look like another comp's number."""
    text = str(_number(ref))
    by_number = int(text) if text.isdigit() and 0 < int(text) <= len(names) else None
    by_name = names.index(ref) + 1 if ref in names else None
    if strict and by_name and by_number and by_name != by_number:
        raise _Failed("ambiguous_comp", comp=ref, byIndex=names[by_number - 1], byName=ref)
    return by_name or by_number


def _on_clips(s, act):
    results, failed = [], []
    for clip, row in zip(s.targets, read(s.targets, NAMES)):
        try:
            results.append(row | act(clip))
        except _Failed as exc:
            failed.append(row | exc.report)
    if s.dry:
        return s.planned(s.targets) | would_fail("comp", failed, s.get("target"))
    return outcome(failed, count=len(s.targets), applied=len(results)) | {"results": results[:50]}


def _on_comps(s, act):
    def run(clip):
        ref, names = s.get("comp", 1), _comp_names(clip)
        number = _comp_index(names, ref, strict=True)
        comp = _must(number and safe(lambda: clip.GetFusionCompByIndex(number)), "no_fusion_comp", comp=ref)
        name = names[number - 1]
        return {"comp": name} | ({} if s.dry else act(clip, number, name, comp))

    return _on_clips(s, run)


def add_fusion_comp(s):
    def add(clip):
        _must(call(clip, "AddFusionComp"), "add_failed")
        names = _comp_names(clip)
        return {"comp": names[-1] if names else None, "compCount": len(names)}

    return _on_clips(s, add)


def import_fusion_comp(s):
    path = s["path"]
    if not os.path.isfile(path):
        raise ServalError(f"{s['op']}: file not found: {path}", "FILE_NOT_FOUND", need=("file", None, path))
    if s.dry:
        return s.planned(s.targets)

    def add(clip):
        before = _comp_names(clip)
        _must(call(clip, "ImportFusionComp", path), "import_failed", path=path)
        names = _comp_names(clip)
        return {"comps": names, "added": len(names) > len(before)}

    return _on_clips(s, add)


def export_fusion_comp(s):
    if len(s.targets) != 1:
        message = f"{s['op']} needs a target that selects exactly one clip, got {len(s.targets)}"
        raise bad(message, "Narrow 'target' to one clip, e.g. \"V2:0\".", need=("clip", s.get("target")))

    def export(clip, number, name, comp):
        _must(call(clip, "ExportFusionComp", s["path"], number), "export_failed", path=s["path"])
        return {"path": s["path"]}

    return _on_comps(s, export)


def _comp_op(method, reason, *params):
    def run(s):
        def act(clip, number, name, comp):
            _must(call(clip, method, name, *(s[param] for param in params)), reason, comp=name)
            return {"comps": _comp_names(clip)}

        return _on_comps(s, act)

    return run


load_fusion_comp = _comp_op("LoadFusionCompByName", "load_failed")
rename_fusion_comp = _comp_op("RenameFusionCompByName", "rename_failed", "name")
delete_fusion_comp = _comp_op("DeleteFusionCompByName", "delete_failed")


def create_fusion_clip(s):
    rows = read(s.targets, {"start": "GetStart", "end": "GetEnd"})
    expected = max(int(row["end"]) for row in rows) - min(int(row["start"]) for row in rows)
    clip = call(s.timeline, "CreateFusionClip", s.targets)
    made = read(clip, {"id": "GetUniqueId", "length": "GetDuration"}) or {}
    out = {"ok": clip is not None, "count": len(s.targets), "id": made.get("id")}
    length = int(expected if made.get("length") is None else made["length"])
    return out if length == expected else out | {"ok": False, "durationMismatch": {"expected": expected, "got": length}}


def _edit(s, change):
    def act(clip, number, name, comp):
        comp.Lock()
        comp.StartUndo("Serval")
        try:
            return change(comp)
        finally:
            comp.EndUndo(True)
            comp.Unlock()

    return _on_comps(s, act)


def _find_tool(comp, name):
    return _must(safe(lambda: comp.FindTool(name)), "tool_not_found", tool=name)


def _matches(want, got):
    if isinstance(want, list):
        return isinstance(got, list) and len(got) >= len(want) and all(map(_matches, want, got))
    if isinstance(want, (int, float)) and isinstance(got, (int, float)):
        return math.isclose(want, got, rel_tol=1e-6, abs_tol=1e-9)
    return want == got


def _set_inputs(s, comp, tool, name):
    """Sets the inputs and reads them back, because Fusion ignores what it does not accept."""
    at = s["time"] if "time" in s else float((safe(comp.GetAttrs) or {}).get("COMPN_RenderStart") or 0.0)
    mismatches = []
    for key, want in s["inputs"].items():
        tool.SetInput(key, dict(enumerate(want, 1)) if isinstance(want, list) else want, at)
        got = plain(safe(lambda: tool.GetInput(key, at)))
        if not _matches(want, got):
            mismatches.append({"input": key, "want": want, "got": got})
    if mismatches:
        raise _Failed("input_mismatch", tool=name, time=_number(at), mismatches=mismatches)
    return {"time": _number(at), "set": list(s["inputs"])}


def fusion_set_inputs(s):
    return _edit(s, lambda comp: {"tool": s["tool"]} | _set_inputs(s, comp, _find_tool(comp, s["tool"]), s["tool"]))


def fusion_add_tool(s):
    position = s.get("pos", _AUTO_POSITION)
    if not (isinstance(position, list) and len(position) == 2 and all(type(number) in (int, float) for number in position)):
        raise bad(f"{s['op']} 'pos' must be [x, y] numbers")

    def add(comp):
        tool = _must(comp.AddTool(s["id"], *position), "add_tool_failed", id=s["id"])
        if s.get("name"):
            tool.SetAttrs({"TOOLS_Name": str(s["name"])})
        name = (safe(tool.GetAttrs) or {}).get("TOOLS_Name")
        done = {"set": _set_inputs(s, comp, tool, name)["set"]} if "inputs" in s else {}
        return {"tool": name, "type": s["id"], **done}

    return _edit(s, add)


def fusion_delete_tool(s):
    def delete(comp):
        _find_tool(comp, s["tool"]).Delete()
        if safe(lambda: comp.FindTool(s["tool"])) is not None:
            raise _Failed("delete_failed", tool=s["tool"])
        return {"deleted": s["tool"]}

    return _edit(s, delete)


def fusion_connect(s):
    source, dot, output = s["from"].partition(".")
    target, _, port = s["to"].partition(".")
    output = output if dot else "Output"
    if not (source and output and target and port):
        raise bad(f"'from' must look like Tool or Tool.Output and 'to' like Tool.Input, got {s['from']!r} and {s['to']!r}")

    def connect(comp):
        into, tool = _find_tool(comp, target), _find_tool(comp, source)
        out = tool if output == "Output" else getattr(tool, output, None)
        _must(out, "output_not_found", tool=source, output=output)
        _must(into.ConnectInput(port, out), "connect_failed", **{"from": s["from"], "to": s["to"]})
        return {"from": f"{source}.{output}", "to": f"{target}.{port}"}

    return _edit(s, connect)
