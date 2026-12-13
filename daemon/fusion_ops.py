from __future__ import annotations

import contextlib
import math
import os
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from resolve_core import (
    ServalError,
    expose_ordered_dict_to_bridge,
    get_timeline,
    iter_values,
    resolve_method,
    resolve_target_items,
    safe,
    timeline_items,
    track_label,
)

_AUTO_POS = -32768
_UNDO_NAME = "Serval"


class ItemFailed(Exception):
    def __init__(self, reason: str, **details: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = details


def _number(val: Any) -> Any:
    if isinstance(val, float) and math.isfinite(val) and val.is_integer():
        return int(val)
    return val


def _list_index(key: Any) -> Optional[int]:
    if isinstance(key, bool):
        return None
    if isinstance(key, int):
        return key
    if isinstance(key, float) and key.is_integer():
        return int(key)
    if isinstance(key, str) and key.isdigit():
        return int(key)
    return None


def _key(key: Any) -> str:
    idx = _list_index(key)
    return str(idx) if idx is not None else str(key)


def plain(val: Any) -> Any:
    if isinstance(val, float):
        return _number(val)
    if not isinstance(val, dict):
        return val
    if val.get("__ctor") == "FuID":
        return plain(next((v for k, v in val.items() if _list_index(k) == 1), None))
    body = {k: v for k, v in val.items() if k not in ("__flags", "__ctor")}
    indexed = {_list_index(k): v for k, v in body.items()}
    if body and None not in indexed and sorted(indexed) == list(range(1, len(body) + 1)):
        return [plain(indexed[i]) for i in range(1, len(body) + 1)]
    return {_key(k): plain(v) for k, v in body.items()}


def _read_input(name: str, raw: Any, inputs: Dict[str, Any], links: Dict[str, str]) -> None:
    if not isinstance(raw, dict):
        inputs[name] = plain(raw)
        return
    if raw.get("SourceOp") is not None:
        links[name] = f"{raw['SourceOp']}.{raw.get('Source') or 'Output'}"
        return
    if raw.get("Expression") is not None:
        inputs[name] = {"expression": raw["Expression"]}
        return
    body = {k: v for k, v in raw.items() if k not in ("__flags", "__ctor")}
    inputs[name] = plain(body["Value"]) if set(body) == {"Value"} else plain(body)


def tool_entry(name: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"name": name, "type": raw.get("__ctor")}
    view = raw.get("ViewInfo")
    if isinstance(view, dict) and view.get("Pos") is not None:
        out["pos"] = plain(view["Pos"])
    inputs: Dict[str, Any] = {}
    links: Dict[str, str] = {}
    for in_name, in_raw in (raw.get("Inputs") or {}).items():
        _read_input(_key(in_name), in_raw, inputs, links)
    out["inputs"] = inputs
    out["links"] = links
    if raw.get("KeyFrames") is not None:
        out["keyframes"] = plain(raw["KeyFrames"])
    return out


def _settings_table(comp: Any) -> Dict[str, Any]:
    tools = safe(lambda: comp.GetToolList(False)) or {}
    if not tools:
        return {}
    expose_ordered_dict_to_bridge()
    table = (safe(lambda: comp.CopySettings(tools)) or {}).get("Tools") or {}
    if table:
        return table
    for tool in iter_values(tools):
        table.update((safe(lambda t=tool: comp.CopySettings(t)) or {}).get("Tools") or {})
    return table


def _comp_range(comp: Any) -> List[Any]:
    attrs = safe(comp.GetAttrs) or {}
    return [_number(attrs.get("COMPN_RenderStart")), _number(attrs.get("COMPN_RenderEnd"))]


def comp_entry(index: int, name: Any, comp: Any) -> Dict[str, Any]:
    table = _settings_table(comp)
    return {
        "index": index,
        "name": name,
        "range": _comp_range(comp),
        "tools": [tool_entry(str(n), raw) for n, raw in table.items() if isinstance(raw, dict)],
    }


def _comp_names(item: Any) -> List[str]:
    return [str(n) for n in iter_values(safe(item.GetFusionCompNameList))]


def _comp_index(item: Any, ref: Any) -> Optional[int]:
    names = _comp_names(item)
    if ref is None:
        ref = 1
    idx = _list_index(ref)
    if idx is None:
        return names.index(str(ref)) + 1 if str(ref) in names else None
    return idx if 1 <= idx <= len(names) else None


def _comp_ref(item: Any, ref: Any) -> Tuple[int, str, Any]:
    idx = _comp_index(item, ref)
    comp = safe(lambda: item.GetFusionCompByIndex(idx)) if idx else None
    if comp is None:
        raise ItemFailed("no_fusion_comp", comp=ref if ref is not None else 1)
    return idx, _comp_names(item)[idx - 1], comp


def _item_header(item: Any) -> Dict[str, Any]:
    kind = iter_values(safe(item.GetTrackTypeAndIndex))
    return {
        "id": safe(item.GetUniqueId),
        "name": safe(item.GetName),
        "track": track_label(str(kind[0]), int(kind[1])) if len(kind) == 2 else None,
        "start": safe(item.GetStart),
        "end": safe(item.GetEnd),
    }


def cmd_fusion(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    tl = get_timeline(resolve, args.get("timeline"))
    if args.get("target") is not None:
        items = resolve_target_items(tl, args["target"])
    else:
        items = [it for it in timeline_items(tl, ("video",)) if (safe(it.GetFusionCompCount) or 0) > 0]
    want = args.get("comp")
    rows = []
    for item in items:
        names = _comp_names(item)
        picked = range(1, len(names) + 1) if want is None else [i for i in [_comp_index(item, want)] if i]
        comps = [
            comp_entry(i, names[i - 1], comp)
            for i in picked
            for comp in [safe(lambda i=i: item.GetFusionCompByIndex(i))]
            if comp is not None
        ]
        rows.append({**_item_header(item), "comps": comps})
    return {"timeline": safe(tl.GetName), "count": len(rows), "items": rows}


def _per_item(resolve: Any, spec: Dict[str, Any], fn: Callable[[Any], Dict[str, Any]]) -> Dict[str, Any]:
    items = resolve_target_items(get_timeline(resolve, spec.get("timeline")), spec.get("target"))
    results: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for item in items:
        row = {"id": safe(item.GetUniqueId), "name": safe(item.GetName)}
        try:
            results.append({**row, **fn(item)})
        except ItemFailed as exc:
            failed.append({**row, "reason": exc.reason, **exc.details})
    return {
        "ok": not failed,
        "count": len(items),
        "applied": len(results),
        "failedCount": len(failed),
        "failed": failed[:50],
        "results": results[:50],
    }


@contextlib.contextmanager
def _undo(comp: Any) -> Iterator[None]:
    comp.Lock()
    comp.StartUndo(_UNDO_NAME)
    try:
        yield
    finally:
        comp.EndUndo(True)
        comp.Unlock()


def _find_tool(comp: Any, name: str) -> Any:
    tool = safe(lambda: comp.FindTool(name))
    if tool is None:
        raise ItemFailed("tool_not_found", tool=name)
    return tool


def _input_value(val: Any) -> Any:
    if isinstance(val, list):
        return {i + 1: v for i, v in enumerate(val)}
    return val


def _matches(want: Any, got: Any) -> bool:
    if isinstance(want, list):
        return isinstance(got, list) and len(got) >= len(want) and all(_matches(w, g) for w, g in zip(want, got))
    if isinstance(want, (int, float)) and isinstance(got, (int, float)):
        return math.isclose(float(want), float(got), rel_tol=1e-6, abs_tol=1e-9)
    return want == got


def _input_time(comp: Any, spec: Dict[str, Any]) -> float:
    if spec.get("time") is not None:
        return float(spec["time"])
    return float((safe(comp.GetAttrs) or {}).get("COMPN_RenderStart") or 0.0)


def _set_inputs(tool: Any, inputs: Dict[str, Any], at: float) -> List[Dict[str, Any]]:
    mismatches = []
    for in_id, want in inputs.items():
        tool.SetInput(in_id, _input_value(want), at)
        got = plain(safe(lambda i=in_id: tool.GetInput(i, at)))
        if not _matches(want, got):
            mismatches.append({"input": in_id, "want": want, "got": got})
    return mismatches


def _comp_label(item: Any) -> Dict[str, Any]:
    names = _comp_names(item)
    return {"comp": names[-1] if names else None, "compCount": len(names)}


def op_add_fusion_comp(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    def add(item: Any) -> Dict[str, Any]:
        if item.AddFusionComp() is None:
            raise ItemFailed("add_failed")
        return _comp_label(item)

    return _per_item(resolve, spec, add)


def fusion_file(spec: Dict[str, Any]) -> str:
    return os.path.abspath(os.path.expanduser(str(spec["path"])))


def check_import_file(op: str, spec: Dict[str, Any]) -> None:
    path = fusion_file(spec)
    if not os.path.isfile(path):
        raise ServalError(f"{op}: file not found: {path}", code="FILE_NOT_FOUND")


def op_import_fusion_comp(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    path = fusion_file(spec)

    def imp(item: Any) -> Dict[str, Any]:
        before = _comp_names(item)
        if item.ImportFusionComp(path) is None:
            raise ItemFailed("import_failed", path=path)
        after = _comp_names(item)
        return {"comps": after, "added": len(after) > len(before)}

    return _per_item(resolve, spec, imp)


def require_single_target(resolve: Any, spec: Dict[str, Any]) -> None:
    items = resolve_target_items(get_timeline(resolve, spec.get("timeline")), spec.get("target"))
    if len(items) != 1:
        raise ServalError(
            f"{spec['op']} needs a target that resolves to exactly one item, got {len(items)}",
            code="INVALID_PARAMS",
            fix="Narrow 'target' to one item, e.g. {\"id\": \"...\"} or \"V2:0\".",
        )


def op_export_fusion_comp(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    require_single_target(resolve, spec)
    path = fusion_file(spec)

    def export(item: Any) -> Dict[str, Any]:
        idx, name, _comp = _comp_ref(item, spec.get("comp"))
        if not item.ExportFusionComp(path, idx):
            raise ItemFailed("export_failed", path=path)
        return {"comp": name, "path": path}

    return _per_item(resolve, spec, export)


def comp_name_op(method: str, reason: str, extra: Callable[[Dict[str, Any]], Tuple[Any, ...]] = lambda spec: ()) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        def apply(item: Any) -> Dict[str, Any]:
            _idx, name, _comp = _comp_ref(item, spec["comp"])
            res = resolve_method(item, method)(name, *extra(spec))
            if res is None or res is False:
                raise ItemFailed(reason, comp=name)
            return {"comp": name, "comps": _comp_names(item)}

        return _per_item(resolve, spec, apply)

    return run


def op_insert_fusion_composition(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    item = get_timeline(resolve, spec.get("timeline")).InsertFusionCompositionIntoTimeline()
    return {"ok": item is not None, "id": safe(item.GetUniqueId) if item else None}


def op_create_fusion_clip(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    tl = get_timeline(resolve, spec.get("timeline"))
    items = resolve_target_items(tl, spec.get("target"))
    expected = max(int(it.GetEnd()) for it in items) - min(int(it.GetStart()) for it in items)
    clip = tl.CreateFusionClip(items)
    out: Dict[str, Any] = {"ok": clip is not None, "count": len(items), "id": safe(clip.GetUniqueId) if clip else None}
    got = safe(clip.GetDuration) if clip else None
    if got is not None and int(got) != expected:
        out["ok"] = False
        out["durationMismatch"] = {"expected": expected, "got": int(got)}
    return out


def comp_edit_op(edit: Callable[[Any, Dict[str, Any]], Dict[str, Any]]) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        def apply(item: Any) -> Dict[str, Any]:
            _idx, name, comp = _comp_ref(item, spec.get("comp"))
            with _undo(comp):
                return {"comp": name, **edit(comp, spec)}

        return _per_item(resolve, spec, apply)

    return run


def _edit_set_inputs(comp: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    tool = _find_tool(comp, str(spec["tool"]))
    at = _input_time(comp, spec)
    mismatches = _set_inputs(tool, spec["inputs"], at)
    if mismatches:
        raise ItemFailed("input_mismatch", tool=spec["tool"], time=_number(at), mismatches=mismatches)
    return {"tool": spec["tool"], "time": _number(at), "set": list(spec["inputs"])}


def _edit_add_tool(comp: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    x, y = spec.get("pos") or (_AUTO_POS, _AUTO_POS)
    tool = comp.AddTool(str(spec["id"]), x, y)
    if tool is None:
        raise ItemFailed("add_tool_failed", id=spec["id"])
    if spec.get("name"):
        tool.SetAttrs({"TOOLS_Name": str(spec["name"])})
    name = (safe(tool.GetAttrs) or {}).get("TOOLS_Name")
    out: Dict[str, Any] = {"tool": name, "type": spec["id"]}
    if spec.get("inputs"):
        at = _input_time(comp, spec)
        mismatches = _set_inputs(tool, spec["inputs"], at)
        if mismatches:
            raise ItemFailed("input_mismatch", tool=name, time=_number(at), mismatches=mismatches)
        out["set"] = list(spec["inputs"])
    return out


def _edit_delete_tool(comp: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    name = str(spec["tool"])
    _find_tool(comp, name).Delete()
    if safe(lambda: comp.FindTool(name)) is not None:
        raise ItemFailed("delete_failed", tool=name)
    return {"deleted": name}


def split_port(ref: str, default: Optional[str]) -> Tuple[str, Optional[str]]:
    tool, sep, port = ref.partition(".")
    return tool, port if sep else default


def _edit_connect(comp: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    src_name, out_name = split_port(str(spec["from"]), "Output")
    dst_name, in_id = split_port(str(spec["to"]), None)
    dst = _find_tool(comp, dst_name)
    src = _find_tool(comp, src_name)
    source = src if out_name == "Output" else getattr(src, str(out_name), None)
    if source is None:
        raise ItemFailed("output_not_found", tool=src_name, output=out_name)
    if not dst.ConnectInput(in_id, source):
        raise ItemFailed("connect_failed", to=spec["to"], **{"from": spec["from"]})
    return {"from": f"{src_name}.{out_name}", "to": f"{dst_name}.{in_id}"}


op_fusion_set_inputs = comp_edit_op(_edit_set_inputs)
op_fusion_add_tool = comp_edit_op(_edit_add_tool)
op_fusion_delete_tool = comp_edit_op(_edit_delete_tool)
op_fusion_connect = comp_edit_op(_edit_connect)


def check_add_tool(op: str, spec: Dict[str, Any]) -> None:
    pos = spec.get("pos")
    if pos is not None and not (
        isinstance(pos, list) and len(pos) == 2 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in pos)
    ):
        raise ServalError(f"{op} 'pos' must be [x, y] numbers", code="INVALID_PARAMS")
    if spec.get("inputs") is not None and not isinstance(spec["inputs"], dict):
        raise ServalError(f"{op} 'inputs' must be an object", code="INVALID_PARAMS")


def check_connect(op: str, spec: Dict[str, Any]) -> None:
    for key in ("from", "to"):
        tool, port = split_port(str(spec[key]), "Output" if key == "from" else None)
        if not tool or not port:
            raise ServalError(
                f"{op} {key!r} must look like {'Tool or Tool.Output' if key == 'from' else 'Tool.Input'}, got {spec[key]!r}",
                code="INVALID_PARAMS",
            )
