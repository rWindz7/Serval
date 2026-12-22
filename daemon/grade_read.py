from bridge import INDEX, NAMES, SELF, Numbered, read
from cdl import IDENTITY, KEYS
from errors import ServalError, bad
from resolve_core import CLOCK, Clock, call, method, read_places, read_timeline, safe, track_label, values
from step import Open, read_params

_MANAGED = ("isAutoColorManage", "rcmPresetMode", "colorSpaceInput", "colorSpaceTimeline", "colorSpaceOutput")
_MANUAL = ("inputDRT", "outputDRT", "colorSpaceOutputToneMapping")
_GAMMA = ("separateColorSpaceAndGamma", "colorSpaceInputGamma", "colorSpaceTimelineGamma", "colorSpaceOutputGamma")
_ACES = ("colorAcesIDT", "colorAcesODT")
_SETTINGS = {"nodeStackLayers", "useCustomSettings", "colorScienceMode", *_MANAGED, *_MANUAL, *_GAMMA, *_ACES}
_GRAPH = {"nodes": ("GetNumNodes", Numbered({
    "tools": ("GetToolsInNode", INDEX),
    "label": ("GetNodeLabel", INDEX),
    "color": ("GetNodeColor", INDEX),
    "lut": ("GetLUT", INDEX),
    "enabled": ("GetNodeEnabled", INDEX),
    "cache": ("GetNodeCacheMode", INDEX),
}))}
_REFUSED = {"item": (), "timeline": ("target", "layer", "tc", "track"), "photo": ("target", "tc", "track", "timeline")}


def refuse(s, other, keys):
    given = [repr(key) for key in keys if key in s]
    if given:
        raise bad(f"{', '.join(given)} cannot be used with {other}")


def current_album(s):
    album = call(s.project, "GetCurrentPhotoAlbum")
    if album is None:
        raise ServalError("No current photo album open", "TARGET_NOT_FOUND", need="project")
    return album


def current_photo(album):
    photo = call(album, "GetCurrentItem")
    if photo is None:
        raise ServalError("The current photo album has no current photo", "TARGET_NOT_FOUND", need="project")
    return photo


def grade(s):
    read_params("grade", s, 'source?str="item" tc?text|timecode layer?int track?int')
    source = s["source"]
    if source not in _REFUSED:
        raise bad(f"Unknown grade source {source!r}", "Use item, timeline or photo.")
    refuse(s, f"source {source!r}", _REFUSED[source])
    if "target" in s:
        refuse(s, "'target'", ("tc", "track"))
    if min(s.get("layer", 1), s.get("track", 1)) < 1:
        raise bad("'layer' and 'track' must be 1-based integers")

    tree = {"timeline": SELF, "name": "GetName", "settings": ("GetSettings", _SETTINGS)}
    project = read(s.project, {"settings": ("GetSettings", _SETTINGS), "here": ("GetCurrentTimeline", tree)})
    settings, about = project["settings"] or {}, project["here"]
    if source == "photo":
        album = current_album(s)
        out = {"source": source, "album": safe(album.GetName)} | _with_nodes(s, current_photo(album), settings, NAMES)
        return out | {"colorManagement": _color_management(settings)}
    if about is not None:
        s.open = Open(s.project, about["timeline"], about["name"])
    if about is None or s.get("timeline", about["name"]) != about["name"]:
        about = read(s.timeline, tree)
    s.timeline = about["timeline"]
    if source == "timeline":
        out = {"source": source, "nodes": _nodes(s, s.timeline, read(s.timeline, {"graph": ("GetNodeGraph", _GRAPH)})["graph"], {})}
    elif "tc" in s or "track" in s:
        clip, out = _clip_at(s, s.timeline, s.get("track"))
        out |= _with_nodes(s, clip, settings, {})
    else:
        out = _with_nodes(s, s.targets[0], settings, NAMES | {"track": "GetTrackTypeAndIndex"})
        track = values(out.pop("track"))
        out |= {"track": track_label(*track)} if track else {}
    return {"timeline": about["name"], **out, "colorManagement": _color_management(settings, about["settings"])}


def _color_management(project, timeline=None):
    settings = project | (timeline if timeline and timeline.get("useCustomSettings") == "1" else {})
    mode, keys = str(settings.get("colorScienceMode")), ("colorScienceMode",)
    if mode.startswith("davinciYRGBColorManaged"):
        keys += _MANAGED
        keys += _MANUAL if settings.get("isAutoColorManage") != "1" else ()
        keys += _GAMMA if settings.get("separateColorSpaceAndGamma") == "1" else ()
    elif mode.startswith("aces"):
        keys += _ACES
    return {key: settings[key] for key in keys if key in settings}


def _clip_at(s, tl, wanted):
    facts, tracks = read_timeline(
        tl,
        {"video": {"start": "GetStart", "end": "GetEnd"}},
        {"enabled": "GetIsTrackEnabled"},
        CLOCK | {"timecode": "GetCurrentTimecode"},
        wanted and [("video", wanted)],
    )
    tc = (s.get("tc") or facts["timecode"] or "").strip()
    if not tc:
        raise bad("Cannot read the playhead timecode; pass --tc")
    frame = Clock(tl, s.project, facts=facts).frame(tc)
    if wanted and not tracks:
        raise bad(f"The timeline has no video track {wanted}")
    places = [
        (track, at)
        for track, row in reversed(tracks.items())
        for at, clip in enumerate(row["clips"])
        if None not in clip.values() and clip["start"] <= frame < clip["end"]
    ]
    rows = read_places(tl, dict.fromkeys(places, NAMES | {"type": "GetType", "enabled": "GetClipEnabled", "clip": SELF}))
    for track, at in places:
        row = rows[track, at]
        enabled = tracks[track]["enabled"] is not False and row["enabled"] is not False
        if row["type"] != "transition" and (enabled or wanted):
            about = {"id": row["id"], "name": row["name"], "track": track_label(*track), "timecode": tc}
            return row["clip"], about | ({} if enabled else {"enabled": False})
    where, fix = f"on video track {wanted}", None
    if not wanted:
        where, fix = "on an enabled video track", "Pass --track N to read a disabled track or clip."
    raise ServalError(f"No clip {where} at {tc}", "TARGET_NOT_FOUND", fix)


def _with_nodes(s, clip, settings, tree):
    layer, layers = s.get("layer", 1), safe(lambda: int(settings["nodeStackLayers"]), 0)
    if 0 < layers < layer:
        raise bad(f"Requested node stack layer {layer}, but project has {layers} node stack layer(s)")
    row = read(clip, tree | {"graph": ("GetNodeGraph", *([layer] if "layer" in s else []), _GRAPH)})
    graph = row.pop("graph")
    row |= {"layer": layer} | ({"layers": layers} if layers > 0 else {})
    count = len((graph or {}).get("nodes") or ())
    if layer > 1:  # GetCDL takes no layer, so its values cannot be tied to a node on a higher one.
        row["cdlUnavailable"], count = True, 0
    cdls = read(clip, {str(i): ("GetCDL", i, set(KEYS)) for i in range(1, count + 1)})
    return row | {"nodes": _nodes(s, clip, graph, cdls)}


def _nodes(s, owner, graph, cdls):
    if graph is None:
        method(owner, "GetNodeGraph")
        return []
    auto = getattr(s.resolve, "CACHE_AUTO_ENABLED", None)
    nodes = []
    for i, row in enumerate(graph["nodes"] or (), 1):
        node = {"index": i} | {key: row[key] for key in ("tools", "label", "color", "lut") if row[key]}
        node["enabled"] = row["enabled"] is None or bool(row["enabled"])
        if None not in (row["cache"], auto) and float(row["cache"]) != float(auto):
            node["cacheMode"] = "enabled" if row["cache"] > 0 else "disabled"
        cdl = cdls.get(str(i))
        if cdl and any(_numbers(cdl.get(key)) != _numbers(val) for key, val in IDENTITY.items()):
            node["cdl"] = {key: cdl[key] for key in KEYS if key in cdl}
        nodes.append(node)
    return nodes


def _numbers(val):
    return safe(lambda: [float(part) for part in str(val).split()])
