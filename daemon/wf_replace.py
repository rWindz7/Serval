import json
import os
import re
import shutil
import subprocess

from bridge import NAMES
from errors import ServalError
from item_ops import outcome
from media_pool import clip_frame_count, clip_props
from resolve_core import earlier_ops, get_timeline, parse_fps, read_tracks, safe, track_label
from step import read_entries

_SOURCE = {"sourceStart": "GetSourceStartFrame", "sourceEnd": "GetSourceEndFrame"}
_PLACED = NAMES | {"start": "GetStart", "end": "GetEnd", "leftOffset": "GetLeftOffset"} | _SOURCE
_FRAMING = {"ZoomX", "ZoomY", "Pan", "Tilt"}
_PROBED = "stream=width,height,avg_frame_rate,r_frame_rate,nb_frames,duration:format=duration"
_NOTE = "ReplaceClip modifies the MediaPoolItem across ALL timelines referencing it; use add_take_conform to affect only one timeline."


def replace_clip_safe(s):
    tl, pending = _current_timeline(s)
    index, usage = s.media_index, None if pending else _usage(tl)
    timelines = int(safe(s.project.GetTimelineCount) or 0)
    plans = []
    for entry in read_entries(s, "replacements", "newPath:path preserveSubClip?bool=true"):
        if not os.path.isfile(entry["newPath"]):
            message = f"Replacement file does not exist: {entry['newPath']}"
            raise ServalError(message, "FILE_NOT_FOUND", need=("file", None, entry["newPath"]))
        row = index.find(entry.get("mediaId"), entry.get("mediaName"), entry.get("oldPath"))
        plans.append((row["clip"], _plan(s, entry, row, usage) | {"totalTimelinesInProject": timelines}))
    if s.dry:
        blocked = sum("blocked" in plan for _, plan in plans)
        count = {"wouldReplace": 0 if blocked else len(plans), "wouldBlock": blocked}
        return {"dryRun": True, "ok": not blocked, **pending, "note": _NOTE, **count, "plan": [plan for _, plan in plans]}

    before, results = _snapshot(tl), []
    for clip, plan in plans:
        replace = clip.ReplaceClipPreserveSubClip if plan["preserveSubClip"] else clip.ReplaceClip
        ok = bool(replace(plan["newPath"]))
        results.append(plan | {"ok": ok, "pathAfter": clip_props(clip).get("File Path")})
    failed = [
        {key: row[key] for key in ("mediaId", "name", "newPath")} | {"error": "ReplaceClip returned False"}
        for row in results
        if not row["ok"]
    ]
    drifts = _drifts(before, _snapshot(tl))
    out = outcome(failed, dryRun=False, replaced=len(results) - len(failed), results=results, videoTrackDrifts=drifts)
    return out | {"failed": failed}


def _current_timeline(s):
    try:
        return get_timeline(s), {}
    except ServalError as exc:
        if exc.preview and not earlier_ops({"load_project"}):
            return None, exc.preview
        if exc.code != "NO_TIMELINE":
            raise
        return None, {}


def _usage(tl):
    used = {}
    tree = {"id": "GetUniqueId", "media": ("GetMediaPoolItem", {"id": "GetUniqueId"})} | _SOURCE
    for track, rows in ({} if tl is None else read_tracks(tl, tree, ("video", "audio"))).items():
        for row in rows:
            media = row.pop("media")
            if media:
                used.setdefault(media["id"], []).append(row | {"track": track_label(*track)})
    return used


def _plan(s, entry, row, usage):
    props, warnings = clip_props(row["clip"]), []
    old_path, compared, mismatches = props.get("File Path") or "", None, []
    if s["checkFfprobe"]:
        old = (ffprobe_info(old_path) if old_path else None) or listed_info(props)
        new = ffprobe_info(entry["newPath"])
        compared = {"old": old, "new": new}
        mismatches = probe_mismatches(old, new) if old and new else []
        warnings += mismatches if old and new else ["new_media_not_probed"]

    clips = (usage or {}).get(row["id"], [])
    here = None if usage is None else len(clips)
    everywhere = str(props.get("Usage")).strip()
    everywhere = int(everywhere) if everywhere.isdigit() else None
    if None not in (here, everywhere) and everywhere > here:
        warnings.append(f"used_in_other_timelines(globalUsage={everywhere},currentTimelineUsage={here})")
    backwards = [clip for clip in clips if None not in clip.values() and clip["sourceStart"] > clip["sourceEnd"]]
    if backwards:
        warnings.append(f"has_{len(backwards)}_reversed_clips_verify_head_tail_frames")

    blocked = bool(mismatches) and not s["allowMismatch"]
    if blocked and not s.dry:
        raise ServalError(
            f"Blocked replace_clip_safe on {row['name']!r}: {mismatches} (pass allowMismatch=true to override)",
            "REPLACE_MISMATCH_BLOCKED",
            "Verify replacement clip FPS/frame count/duration matches original, or pass allowMismatch=true to override.",
            details={"mediaId": row["id"], "name": row["name"], "mismatches": mismatches},
        )
    return {
        "mediaId": row["id"],
        "name": row["name"],
        "oldPath": old_path,
        "newPath": entry["newPath"],
        "preserveSubClip": entry["preserveSubClip"],
        "currentTimelineUsage": here,
        "globalUsage": everywhere,
        "reversedClips": backwards,
        "ffprobe": compared,
        "warnings": warnings,
        **({"blocked": True} if blocked else {}),
    }


def _snapshot(tl):
    rows = () if tl is None else read_tracks(tl, _PLACED | {"props": ("GetProperties", _FRAMING)}, ("video",)).values()
    return {row["id"]: (row.pop("props") or {}) | row for track in rows for row in track}


def _drifts(before, after):
    drifts = []
    for uid, old in before.items():
        if uid not in after:
            drifts.append({"id": uid, "kind": "missing_after"})
            continue
        pairs = {key: (old.get(key), after[uid].get(key)) for key in (*_PLACED, *sorted(_FRAMING)) if key not in NAMES}
        diffs = {key: pair for key, pair in pairs.items() if pair[0] != pair[1]}
        if diffs:
            drifts.append({"id": uid, "name": old["name"], "diffs": diffs})
    return drifts


def _rate(text):
    """A frame rate such as 25 or 24000/1001; ffprobe writes an unknown one as 0/0."""
    top, _, bottom = str(text).partition("/")
    return round(safe(lambda: float(top) / float(bottom or 1), 0), 4) or None


def ffprobe_info(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not os.path.isfile(path):
        return None
    command = [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", _PROBED, "-of", "json", path]
    try:
        run = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=True)
        data = json.loads(run.stdout)
        stream = data["streams"][0]
    except Exception:
        return None
    return {
        "width": stream.get("width"),
        "height": stream.get("height"),
        # Media with a variable frame rate may list 90000/1 as r_frame_rate.
        "fps": _rate(stream.get("avg_frame_rate")) or _rate(stream.get("r_frame_rate")),
        "nbFrames": safe(lambda: int(stream["nb_frames"])),
        "duration": safe(lambda: float(stream.get("duration") or data["format"]["duration"])),
    }


def listed_info(props):
    fps = parse_fps(props.get("FPS"), 0.0) or None
    frames = clip_frame_count(props, fps)
    if fps is None and frames is None:
        return None
    size = re.fullmatch(r"\s*(\d+)\s*x\s*(\d+)\s*", str(props.get("Resolution")).lower())
    return {
        "source": "resolve_metadata",
        "width": size and int(size[1]),
        "height": size and int(size[2]),
        "fps": fps and round(fps, 4),
        "nbFrames": frames,
        "duration": round(frames / fps, 4) if frames and fps else None,
    }


def probe_mismatches(old, new):
    out = []
    if old.get("fps") and new.get("fps") and abs(old["fps"] - new["fps"]) > 0.01:
        out.append(f"fps_mismatch:{old['fps']}->{new['fps']}")
    before, after = old.get("duration"), new.get("duration")
    if old.get("nbFrames") and new.get("nbFrames") and old["nbFrames"] != new["nbFrames"]:
        out.append(f"frame_count_mismatch:{old['nbFrames']}->{new['nbFrames']}")
    elif None not in (before, after) and abs(before - after) > 0.1:
        out.append(f"duration_mismatch:{round(before, 3)}s->{round(after, 3)}s")
    return out
