import contextlib
import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import tempfile

from bridge import NAMES, read
from errors import ServalError, bad
from grade_read import current_album, current_photo, refuse
from media_pool import clip_frame_count, clip_props, only_match
from resolve_core import (
    Clock,
    abs_path,
    call,
    get_timeline,
    is_timecode_syntax,
    obj_key,
    parse_fps,
    require_known_playhead,
    safe,
    values,
)
from step import read_params

_REFUSED = {"timeline": ("target", "clip"), "item": ("clip",), "clip": ("target", "timeline"), "photo": ("target", "clip", "timeline")}
_MOST_THUMBS = 48


def _source(s):
    read_params("export", s, "out:text clip?text maxDim?int|max_dim quality?int")
    source = s.get("source") or ("item" if "target" in s else "clip" if "clip" in s else "timeline")
    if source not in tuple(_REFUSED):
        raise bad(f"Unknown source {source!r}", f"Use one of {', '.join(_REFUSED)}.")
    refuse(s, f"source {source!r}", _REFUSED[source])
    if source == "clip" and "clip" not in s:
        raise bad("source 'clip' requires a 'clip' name or id")
    return source


def _media_clip(s):
    index, ref = s.media_index, s["clip"].strip()
    row = index.by_id.get(ref) or only_match(index.named(ref), f"id or name {ref!r}", ref)
    return row["clip"], {"id": row["id"], "name": row["name"]}


def _span(tl):
    ends = read(tl, {"start": "GetStartFrame", "end": "GetEndFrame"})
    start = int(ends["start"] or 0)
    return start, int(ends["end"] or 0) - start


def _export(s, info, shown, obj, method, *args):
    if s.dry:
        out, source = s.planned() | info, info.get("source", "timeline")
        if source in ("timeline", "item"):
            out["timeline"] = safe(s.timeline.GetName)
        if source == "item":
            out |= {"wouldAffectCount": 1, "targets": [{"id": info["id"], "name": info["name"]}]}
        return out
    path = abs_path(s["out"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    options = {name: s[key] for key, name in (("maxDim", "maxDimension"), ("quality", "quality")) if s.get(key)}
    if "roi" in s:
        options |= dict(zip(("roiX", "roiY", "roiWidth", "roiHeight"), map(float, s["roi"])))
    got = _write(path, options, obj, method, *args)
    return {"path": path, **info} | {key: got.get(key) for key in shown}


def _write(path, options, obj, method, *args):
    got = call(obj, method, *args, {"outputType": "file", "filePath": path, **options})
    if not isinstance(got, dict) or not got.get("success"):
        raise ServalError(f"{method} to {path} failed: {got!r}")
    return got


def frame(s):
    source, roi = _source(s), s.get("roi", [0, 0, 1, 1])
    refuse(s, f"source {source!r}", {"clip": ("tc",), "photo": ("offset", "tc")}.get(source, ()))
    if not (isinstance(roi, list) and len(roi) == 4 and all(type(val) in (int, float) for val in roi)):
        raise bad(f"'roi' must be a list of 4 numbers [x, y, width, height], got {roi!r}")
    args = ()
    if source == "photo":
        obj = current_photo(current_album(s))
        info = read(obj, NAMES)
    elif source == "clip":
        obj, info = _media_clip(s)
        args = (s.get("offset", 0),)
        if args[0] < 0:
            raise bad(f"--offset must not be negative, got {args[0]}")
    elif source == "item":
        obj = s.targets[0]
        info = read(obj, NAMES | {"start": "GetStart", "count": "GetDuration"})
        args = (_offset(s, source, int(info.pop("start") or 0), int(info.pop("count") or 0)),)
    else:
        obj, info = s.timeline, {}
        args = (s["offset"] if "offset" in s else _offset(s, source, *_span(obj)),)
    info = {"source": source} | ({"frameOffset": args[0]} if args else {}) | info
    return _export(s, info, ("width", "height"), obj, "ExportFrame", *args)


def _offset(s, source, start, count):
    tc = s.get("tc")
    if "offset" in s:
        offset = s["offset"]
    else:
        if not tc:
            require_known_playhead()
        text = tc or safe(s.timeline.GetCurrentTimecode)
        if not text:
            if source == "timeline":
                return 0
            raise bad("Cannot read the playhead timecode; pass --tc or --offset")
        offset = Clock(s.timeline, s.project).frame(str(text)) - start
    if 0 <= offset < count:
        return offset
    if source == "timeline" and not tc:
        return max(0, offset)  # The playhead can sit one frame past the end.
    outside = f"Offset {offset} (timeline frame {start + offset}) is outside the {source}, which has offsets 0..{count - 1}"
    if source == "timeline":
        raise bad(outside, need="project" if offset < 0 else "range")
    if "offset" in s and offset < 0:
        raise bad(outside)
    fix = "Move the playhead or --tc inside the item, or pass --offset, counted from the start of the item."
    raise bad(outside, fix, need=("range", s.get("target")))


def thumbs(s):
    source, info = _source(s), {}
    lowest = 1 if source == "photo" else 0
    _check_frames(s, source, lowest)
    if source == "photo":
        obj = current_album(s)
        name, count = safe(obj.GetName), len(values(call(obj, "GetPhotoList")))
        if not count:
            raise ServalError(f"Photo album {name!r} has no photos", "TARGET_NOT_FOUND", need="project")
        if max(s.get("frames", [0])) > count:
            raise bad(f"'frames' must be positions 1..{count} of the photo album")
        info = {"album": name, "photosInAlbum": count}
    elif source == "clip":
        obj, info = _media_clip(s)
        props = {} if "frames" in s else clip_props(obj)
        count = clip_frame_count(props, parse_fps(props.get("FPS"), 0.0)) or 0
    elif source == "item":
        obj = s.targets[0]
        info = read(obj, NAMES | {"count": "GetDuration"})
        count = int(info.pop("count") or 0)
    else:
        obj, count = s.timeline, _span(s.timeline)[1]
    frames = s.get("frames") or _sample(s, source, lowest, count)
    info = ({"source": source} | info if info else {}) | {"frames": frames}
    shown = ("width", "height", "columns", "rows", "cellWidth", "cellHeight")
    return _export(s, info, shown, obj, "ExportThumbnails", frames)


def _check_frames(s, source, lowest):
    def fits(val):
        return type(val) is int and val >= lowest

    if "frames" not in s:
        read_params("export", s, "count?int=12")
        if not 1 <= s["count"] <= _MOST_THUMBS:
            raise bad(f"'count' must be 1..{_MOST_THUMBS}, got {s['count']}")
        for key in ("start", "end"):
            val = s.get(key, lowest)
            if not (fits(val) or (source == "timeline" and isinstance(val, str) and is_timecode_syntax(val))):
                raise bad(f"{key!r} must be an integer from {lowest}, or with source 'timeline' a timecode; got {val!r}")
        return
    refuse(s, "'frames'", ("count", "start", "end"))
    read_params("export", s, "frames:list")
    for i, entry in enumerate(s["frames"]):
        offset, label = entry, None
        if isinstance(entry, dict) and source != "photo":
            offset, label = entry.get("frameOffset"), entry.get("label")
        if not fits(offset) or not isinstance(label, (str, type(None))):
            raise bad(f"frames[{i}] must be an integer from {lowest}, or for a frame {{frameOffset, label}}; got {entry!r}")


def _sample(s, source, lowest, count):
    def offset(val):
        if not isinstance(val, str):
            return val
        clock = Clock(s.timeline, s.project)
        return clock.frame(val) - clock.start

    highest = lowest + count - 1
    first, last = offset(s.get("start", lowest)), offset(s.get("end", highest))
    if not lowest <= first <= last <= highest:
        fixed = source in ("clip", "photo") or (first > last and "end" in s)
        need = None if fixed else ("project" if first < lowest else "range", s.get("target"))
        raise bad(f"Sampling range {first}..{last} must ascend within {source} offsets {lowest}..{highest}", need=need)
    steps = max(s["count"] - 1, 1)
    return sorted({first + round(i * (last - first) / steps) for i in range(s["count"])})


def diff(s):
    read_params("diff", s, "a:text frames:list b?str max_dim?int quality?int=95")
    if not all(type(offset) is int and offset >= 0 for offset in s["frames"]):
        raise bad(f"'frames' must be frame offsets from 0, got {s['frames']!r}")
    current = safe(s.project.GetCurrentTimeline)
    a = get_timeline(s, s["a"].strip())
    b = get_timeline(s, s["b"].strip()) if s.get("b", "").strip() else current
    if b is None:
        raise ServalError("No current timeline open for '--b' default", "NO_TIMELINE")

    keep = abs_path(s["out_dir"]) if s.get("out_dir") else None
    if keep:
        os.makedirs(keep, exist_ok=True)
    with contextlib.nullcontext(keep) if keep else tempfile.TemporaryDirectory(prefix="serval-diff-") as folder:
        try:
            pairs = list(zip(_export_all(s, a, folder, "a"), _export_all(s, b, folder, "b")))
        finally:
            _switch(s, current)
        rows = [
            {"frame": offset, **_compare(*pair), **({"pathA": pair[0], "pathB": pair[1]} if keep else {})}
            for offset, pair in zip(s["frames"], pairs)
        ]
    exact = all(row["bitExact"] for row in rows)
    ratios = [row["psnrAvg"] for row in rows if isinstance(row.get("psnrAvg"), float)]
    return {
        "timelineA": safe(a.GetName),
        "timelineB": safe(b.GetName),
        "restoredTimeline": safe(lambda: s.project.GetCurrentTimeline().GetName()),
        "allIdentical": all(row["identical"] for row in rows),
        "allBitExact": exact,
        "minPsnrDb": round(min(ratios), 2) if ratios else "inf" if exact else None,
        "frames": rows,
    }


def _switch(s, tl):
    is_current = tl is None or obj_key(safe(s.project.GetCurrentTimeline)) == obj_key(tl)
    return is_current or safe(lambda: s.project.SetCurrentTimeline(tl))


def _export_all(s, tl, folder, tag):
    if not _switch(s, tl):
        raise ServalError(f"Failed to switch to timeline {safe(tl.GetName)!r}", "TIMELINE_SWITCH_FAILED", retryable=True)
    options = {"maxDimension": s.get("max_dim") or 640, "quality": s["quality"]}
    paths = [os.path.join(folder, f"{tag}_{offset}.jpg") for offset in s["frames"]]
    for offset, path in zip(s["frames"], paths):
        _write(path, options, tl, "ExportFrame", offset)
        if not os.path.isfile(path):
            raise ServalError(f"ExportFrame of frame {offset} wrote no file {path}")
    return paths


def _compare(*paths):
    images = [pathlib.Path(path).read_bytes() for path in paths]
    names = ("psnrY", "psnrU", "psnrV", "psnrAvg")
    if images[0] == images[1]:
        return {"bitExact": True, "identical": True, "method": "byte_compare", **dict.fromkeys(names, "inf")}
    # Without ffmpeg the command starts with None and fails like any other run.
    command = [shutil.which("ffmpeg"), "-hide_banner", "-i", paths[0], "-i", paths[1], "-lavfi", "psnr", "-f", "null", "-"]
    run = safe(lambda: subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=30))
    number = r"(inf|[\d.]+)"
    found = re.search(rf"PSNR\s+y:{number}\s+u:{number}\s+v:{number}\s+average:{number}", run.stderr if run else "")
    if found:
        ratios = [text if text == "inf" else round(float(text), 2) for text in found.groups()]
        same = ratios[-1] == "inf"
        return {"bitExact": same, "identical": same or ratios[-1] >= 50, "method": "ffmpeg_psnr", **dict(zip(names, ratios))}
    hashes = [hashlib.sha256(image).hexdigest()[:16] for image in images]
    return {"bitExact": False, "identical": False, "method": "byte_compare", "sha256A": hashes[0], "sha256B": hashes[1]}
