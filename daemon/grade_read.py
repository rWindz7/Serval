from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from resolve_core import ServalError, get_project, get_timeline, item_track_label, resolve_target_items, safe

_IDENTITY_CDL = {"Slope": (1.0, 1.0, 1.0), "Offset": (0.0, 0.0, 0.0), "Power": (1.0, 1.0, 1.0), "Saturation": (1.0,)}

_MANAGED_KEYS = ("isAutoColorManage", "rcmPresetMode", "colorSpaceInput", "colorSpaceTimeline", "colorSpaceOutput")
_MANUAL_RCM_KEYS = ("inputDRT", "outputDRT", "colorSpaceOutputToneMapping")
_GAMMA_KEYS = ("colorSpaceInputGamma", "colorSpaceTimelineGamma", "colorSpaceOutputGamma")
_ACES_KEYS = ("colorAcesIDT", "colorAcesODT")


def _floats(raw: Any) -> Optional[Tuple[float, ...]]:
    try:
        return tuple(float(x) for x in str(raw).split())
    except ValueError:
        return None


def _cdl(item: Any, index: int) -> Optional[Dict[str, Any]]:
    raw = safe(lambda: item.GetCDL(index))
    if not isinstance(raw, dict):
        return None
    cdl = {k: raw[k] for k in _IDENTITY_CDL if k in raw}
    if all(_floats(cdl.get(k)) == v for k, v in _IDENTITY_CDL.items()):
        return None
    return cdl


def _node(graph: Any, index: int, item: Any, auto_cache: Any) -> Dict[str, Any]:
    node: Dict[str, Any] = {"index": index}
    tools = safe(lambda: graph.GetToolsInNode(index))
    if tools:
        node["tools"] = list(tools)
    for key, getter in (("label", "GetNodeLabel"), ("color", "GetNodeColor"), ("lut", "GetLUT")):
        val = safe(lambda g=getter: getattr(graph, g)(index))
        if val:
            node[key] = val
    node["enabled"] = bool(safe(lambda: graph.GetNodeEnabled(index), True))
    cache = safe(lambda: graph.GetNodeCacheMode(index))
    if cache is not None and auto_cache is not None and float(cache) != float(auto_cache):
        node["cacheMode"] = "enabled" if float(cache) > 0 else "disabled"
    if item is not None:
        cdl = _cdl(item, index)
        if cdl:
            node["cdl"] = cdl
    return node


def _nodes(resolve: Any, graph: Any, item: Any) -> List[Dict[str, Any]]:
    if graph is None:
        return []
    auto_cache = getattr(resolve, "CACHE_AUTO_ENABLED", None)
    count = int(safe(graph.GetNumNodes, 0) or 0)
    return [_node(graph, i, item, auto_cache) for i in range(1, count + 1)]


def color_management(settings: Dict[str, Any]) -> Dict[str, Any]:
    mode = settings.get("colorScienceMode")
    keys: Tuple[str, ...] = ("colorScienceMode",)
    if str(mode).startswith("davinciYRGBColorManaged"):
        keys += _MANAGED_KEYS
        if settings.get("isAutoColorManage") != "1":
            keys += _MANUAL_RCM_KEYS
        if settings.get("separateColorSpaceAndGamma") == "1":
            keys += ("separateColorSpaceAndGamma",) + _GAMMA_KEYS
    elif str(mode).startswith("aces"):
        keys += _ACES_KEYS
    return {k: settings[k] for k in keys if k in settings}


_GRADE_SOURCES = ("item", "timeline")


def cmd_grade(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    source = args.get("source") or "item"
    if source not in _GRADE_SOURCES:
        raise ServalError(f"Unknown grade source {source!r}", code="INVALID_PARAMS", fix="Use item or timeline.")
    if source == "timeline" and args.get("target") is not None:
        raise ServalError("--target cannot be used with --source timeline", code="INVALID_PARAMS")
    proj = get_project(resolve)
    tl = get_timeline(resolve, args.get("timeline"), proj=proj)
    out: Dict[str, Any] = {"timeline": safe(tl.GetName)}
    if source == "timeline":
        out["source"] = source
        out["nodes"] = _nodes(resolve, safe(tl.GetNodeGraph), None)
    else:
        item = resolve_target_items(tl, args.get("target"))[0]
        out["id"] = safe(item.GetUniqueId)
        out["name"] = safe(item.GetName)
        track = item_track_label(item)
        if track is not None:
            out["track"] = track
        out["nodes"] = _nodes(resolve, safe(item.GetNodeGraph), item)
    proj_settings = safe(proj.GetSettings)
    tl_settings = safe(tl.GetSettings)
    settings: Dict[str, Any] = dict(proj_settings) if isinstance(proj_settings, dict) else {}
    if isinstance(tl_settings, dict) and tl_settings.get("useCustomSettings") == "1":
        settings.update(tl_settings)
    out["colorManagement"] = color_management(settings) if settings else {}
    return out
