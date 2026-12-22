from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from resolve_core import (
    ServalError,
    get_project,
    get_timeline,
    item_track_label,
    resolve_method,
    resolve_target_items,
    safe,
    timeline_fps,
    timeline_tc_to_frame,
    track_count,
    track_items,
)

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


_GRADE_SOURCES = ("item", "timeline", "photo")


def _node_stack_layers(settings: Any) -> int:
    if not isinstance(settings, dict):
        return 0
    raw = settings.get("nodeStackLayers")
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        val = int(raw)
        return val if val > 0 else 0
    except (TypeError, ValueError):
        return 0


def _positive_int(val: Any, name: str) -> Optional[int]:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise ServalError(f"Parameter {name!r} must be a 1-based integer, got {val!r}", code="INVALID_PARAMS")
    return val


def _reject_keys(source: str, present: List[str]) -> None:
    if present:
        flags = ", ".join(f"--{k}" for k in present)
        raise ServalError(f"{flags} cannot be used with --source {source}", code="INVALID_PARAMS")


def _item_nodes(resolve: Any, item: Any, layer: Optional[int], layers: int) -> Dict[str, Any]:
    if layer is not None and layers > 0 and layer > layers:
        raise ServalError(
            f"Requested node stack layer {layer}, but project has {layers} node stack layer(s)",
            code="INVALID_PARAMS",
        )
    get_graph = resolve_method(item, "GetNodeGraph")
    graph = safe(get_graph if layer is None else lambda: get_graph(layer))
    out: Dict[str, Any] = {"layer": layer or 1}
    if layers > 0:
        out["layers"] = layers
    # GetCDL(nodeIndex) has no layer argument, so its values cannot be tied to a node on a higher layer.
    if out["layer"] > 1:
        out["cdlUnavailable"] = True
    out["nodes"] = _nodes(resolve, graph, item if out["layer"] == 1 else None)
    return out


def _find_video_item_at_frame(tl: Any, frame: int, track: Optional[int]) -> Tuple[Any, int, bool]:
    vcount = track_count(tl, "video")
    if track is not None:
        if not 1 <= track <= vcount:
            raise ServalError(
                f"Video track {track} out of range (timeline has {vcount} video track(s))",
                code="INVALID_PARAMS",
            )
        indices = (track,)
    else:
        indices = range(vcount, 0, -1)
    for ti in indices:
        track_enabled = safe(lambda: tl.GetIsTrackEnabled("video", ti)) is not False
        if track is None and not track_enabled:
            continue
        for it in track_items(tl, "video", ti):
            if safe(it.GetType) == "transition":
                continue
            s_f, e_f = safe(it.GetStart), safe(it.GetEnd)
            if s_f is not None and e_f is not None and int(s_f) <= frame < int(e_f):
                enabled = track_enabled and safe(it.GetClipEnabled) is not False
                if enabled or track is not None:
                    return it, ti, enabled
    return None, 0, False


def _effective_color_management(proj_settings: Any, tl_settings: Any = None) -> Dict[str, Any]:
    settings: Dict[str, Any] = dict(proj_settings) if isinstance(proj_settings, dict) else {}
    if isinstance(tl_settings, dict) and tl_settings.get("useCustomSettings") == "1":
        settings.update(tl_settings)
    return color_management(settings) if settings else {}


def cmd_grade(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    source = args.get("source") or "item"
    if source not in _GRADE_SOURCES:
        raise ServalError(f"Unknown grade source {source!r}", code="INVALID_PARAMS", fix="Use item, timeline or photo.")
    target = args.get("target")
    tc = args.get("tc") if args.get("tc") is not None else args.get("timecode")
    track = args.get("track")
    layer = args.get("layer")
    timeline_arg = args.get("timeline")

    if source == "timeline":
        _reject_keys(
            source,
            [k for k, v in (("target", target), ("layer", layer), ("tc", tc), ("track", track)) if v is not None],
        )
    elif source == "photo":
        _reject_keys(
            source,
            [k for k, v in (("target", target), ("tc", tc), ("track", track), ("timeline", timeline_arg)) if v is not None],
        )
    elif target is not None and (tc is not None or track is not None):
        raise ServalError("--target cannot be combined with --tc or --track", code="INVALID_PARAMS")

    layer_idx = _positive_int(layer, "layer")
    track_idx = _positive_int(track, "track")
    if tc is not None and (not isinstance(tc, str) or not tc.strip()):
        raise ServalError("Parameter 'tc' must be a non-empty timecode string", code="INVALID_PARAMS")

    proj = get_project(resolve)
    proj_settings = safe(proj.GetSettings)
    layers = _node_stack_layers(proj_settings)

    if source == "photo":
        album = resolve_method(proj, "GetCurrentPhotoAlbum")()
        if album is None:
            raise ServalError("No current photo album open", code="TARGET_NOT_FOUND")
        item = resolve_method(album, "GetCurrentItem")()
        if item is None:
            raise ServalError(f"Photo album {safe(album.GetName)!r} has no current photo selected", code="TARGET_NOT_FOUND")
        out: Dict[str, Any] = {
            "source": "photo",
            "album": safe(album.GetName),
            "id": safe(item.GetUniqueId),
            "name": safe(item.GetName),
            **_item_nodes(resolve, item, layer_idx, layers),
        }
        out["colorManagement"] = _effective_color_management(proj_settings)
        return out

    tl = get_timeline(resolve, timeline_arg, proj=proj)
    out = {"timeline": safe(tl.GetName)}
    if source == "timeline":
        out["source"] = source
        out["nodes"] = _nodes(resolve, safe(resolve_method(tl, "GetNodeGraph")), None)
    else:
        if tc is not None or track_idx is not None:
            eff_tc = tc.strip() if tc is not None else safe(tl.GetCurrentTimecode)
            if not isinstance(eff_tc, str) or not eff_tc.strip():
                raise ServalError("Cannot read current timeline timecode; pass --tc explicitly", code="INVALID_PARAMS")
            eff_tc = eff_tc.strip()
            frame = timeline_tc_to_frame(tl, eff_tc, timeline_fps(tl, proj), proj)
            item, found_track, enabled = _find_video_item_at_frame(tl, frame, track_idx)
            if item is None:
                what = f"video clip on V{track_idx}" if track_idx is not None else "enabled video clip on any video track"
                raise ServalError(
                    f"No {what} of timeline {safe(tl.GetName)!r} at {eff_tc}",
                    code="TARGET_NOT_FOUND",
                    fix="Pass --track N to read a disabled track or clip." if track_idx is None else None,
                )
            out["id"] = safe(item.GetUniqueId)
            out["name"] = safe(item.GetName)
            out["track"] = f"V{found_track}"
            if not enabled:
                out["enabled"] = False
            out["timecode"] = eff_tc
        else:
            item = resolve_target_items(tl, target)[0]
            out["id"] = safe(item.GetUniqueId)
            out["name"] = safe(item.GetName)
            tr = item_track_label(item)
            if tr is not None:
                out["track"] = tr
        out.update(_item_nodes(resolve, item, layer_idx, layers))
    out["colorManagement"] = _effective_color_management(proj_settings, safe(tl.GetSettings))
    return out
