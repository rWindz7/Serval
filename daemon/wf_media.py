import math
from collections import defaultdict

from batch_preview import marker, may_appear
from bridge import NAMES, read
from errors import ServalError, bad
from item_ops import outcome
from media_pool import append_infos, clip_frame_count, is_compound_clip, is_still_clip
from resolve_core import Clock, as_current_timeline, find_folder_by_path, parse_fps, read_tracks, safe, track_label, values
from step import read_entries

_SPAN = {"start": "GetStart", "end": "GetEnd"}


_PROPS = {"Type", "File Path", "Frames", "FPS", "Duration", "Resolution", "Video Codec", "Audio Ch"}
_LENGTH_FIX = "Set startFrame and endFrame on stills: Resolve picks their length otherwise, so the overlap cannot be ruled out."


def _length(info, props, fps):
    start, end = info.get("startFrame"), info.get("endFrame")
    if None in (start, end) and is_still_clip(props):
        return math.inf
    clip_fps = parse_fps(props.get("FPS"), fps)
    end = clip_frame_count(props, clip_fps) if end is None else end
    if end is None:
        return math.inf
    # Clips sit on whole frames. Halves round up, so that a clip that may be a frame longer still counts as a collision.
    return max(1.0, float(math.floor((float(end) - float(start or 0)) * (fps / clip_fps) + 0.5)))


def _tracks(info, props):
    """The tracks that the clip will take: without a mediaType Resolve appends its picture and its sound."""
    number, media_type = info.get("trackIndex", 1), info.get("mediaType")
    if media_type is not None:
        return [("audio" if media_type == 2 else "video", number)]
    if "Resolution" in props and "Video Codec" in props:  # Type is localized.
        only_audio = not props["Resolution"] and not props["Video Codec"]
    else:
        only_audio = str(props.get("Type") or "").strip().lower() == "audio"
    if only_audio:
        return [("audio", number)]
    silent = is_still_clip(props) or str(props.get("Audio Ch")).strip() == "0"
    return [("video", number)] if silent else [("video", number), ("audio", number)]


def _known(frame):
    return frame if math.isfinite(frame) else None


def _lay_out(s, clips):
    """Finds the place of each (name, info, properties, tracks), and the clips it would overlap there.

    Returns the infos to append with their tracks, the end of the timeline, and the report of a dry run."""
    tl, chain = s.timeline, s["chainFromEnd"]
    fps = Clock(tl, s.project).fps
    used = {track for *_, on in clips for track in on}
    rows = read_tracks(tl, _SPAN, only=used) if s["checkCollisions"] or s["skipExistingStarts"] else {}
    # Per track (start, end, need), where an earlier op that provides `need` (see batch_preview) may free the place.
    taken = defaultdict(list)
    for track, found in rows.items():
        taken[track] = [(float(row["start"]), float(row["end"]), "slot") for row in found if None not in row.values()]
    starts = {(track, round(start)) for track, spans in taken.items() for start, _, _ in spans}
    span = read(tl, {"start": "GetStartFrame", "end": "GetEndFrame"})
    tail = last = float(max(span["start"] or 0, span["end"] or 0))
    ends = {}
    chosen, plan, skipped, collisions, needs = [], [], [], [], set()
    for i, (name, info, props, on) in enumerate(clips):
        record, label = info.get("recordFrame"), track_label(*on[0])
        if record is not None:
            start = float(record)
        else:  # Unless told otherwise, Resolve puts it after everything else.
            start = max(ends.get(track, tail) for track in on) if chain else last
        frame = round(start) if math.isfinite(start) else None
        if s["skipExistingStarts"] and (on[0], frame) in starts:
            skipped.append({"index": i, "track": label, "recordFrame": start, "reason": "start_already_present"})
            continue

        length = _length(info, props, fps)
        end = start + length
        last = max(last, end)
        need = "range" if record is None else None
        for track in on:
            hit = [other for other in taken[track] if start < other[1] and end > other[0]]
            if s["checkCollisions"] and hit:
                needs |= {need or other[2] for other in hit}
                collisions.append({
                    "index": i,
                    "mediaName": name,
                    "track": track_label(*track),
                    "recordFrame": start,
                    "estimatedEnd": _known(end),
                    "conflictsWith": [hit[0][0], _known(hit[0][1])],
                    **({"fix": _LENGTH_FIX} if math.inf in (end, hit[0][1]) else {}),
                })
            taken[track].append((tail if frame is None else start, end, need))
            ends[track] = end
            if frame is not None:
                starts.add((track, frame))
        chosen.append((info, on))
        plan.append({
            "index": i,
            "mediaName": name,
            "track": label,
            "recordFrame": _known(start) if chain else record,
            "estimatedDuration": _known(round(length, 2)),
            **{key: info.get(key) for key in ("startFrame", "endFrame", "mediaType")},
        })
    pending = bool(needs) and all(need and may_appear(need) for need in needs)
    return chosen, tail, {
        "dryRun": True,
        "ok": pending or not collisions,
        **(marker("slot") if pending else {}),
        "wouldAppend": len(chosen),
        "skippedCount": len(skipped),
        "skipped": skipped,
        "collisions": collisions,
        "plan": plan[:100],
    }


def batch_append(s):
    found = append_infos(s.media_index, s["clips"])
    size, tl, chain = max(1, min(s["chunkSize"], 250)), s.timeline, s["chainFromEnd"]
    rows = read([row["clip"] for row, _ in found], {"props": ("GetClipProperty", _PROPS)})
    clips = []
    for (row, info), got in zip(found, rows):
        props = got["props"] or {}
        clips.append((row["name"], info, props, _tracks(info, props)))
    chosen, tail, report = _lay_out(s, clips)
    if s.dry:
        return report | {"timeline": safe(tl.GetName)}
    collisions = report["collisions"]
    if collisions:
        raise ServalError(
            f"Nothing was appended, because clips would overlap in {len(collisions)} place(s) (first: {collisions[0]}). "
            "Pass checkCollisions=false to override.",
            "TRACK_COLLISION",
            next((hit["fix"] for hit in collisions if "fix" in hit), None),
            details={"collisions": collisions[:25]},
        )

    done, ends = [], {}
    with as_current_timeline(s.project, tl):
        for i in range(0, len(chosen), 1 if chain else size):
            infos, on = [info for info, _ in chosen[i:i + size]], chosen[i][1]
            if chain:
                infos = [{"recordFrame": max(ends.get(track, tail) for track in on)} | infos[0]]
            placed = [clip for clip in values(s.pool.AppendToTimeline(infos)) if clip is not None]
            done += read(placed, NAMES | _SPAN | {"duration": "GetDuration"})
            if len(placed) < len(infos):
                raise ServalError(
                    f"AppendToTimeline placed {len(placed)} of {len(infos)} clip(s)",
                    "WORKFLOW_ERROR",
                    "The clips in details.items are already on the timeline; leave them out when you retry.",
                    details={"requested": len(chosen), "appended": len(done), "items": done[:100]},
                )
            if done[-1]["end"] is not None:
                ends |= dict.fromkeys(on, float(done[-1]["end"]))
    return {
        "dryRun": False,
        "timeline": safe(tl.GetName),
        "appended": len(done),
        "skippedCount": report["skippedCount"],
        "skipped": report["skipped"],
        "items": done[:100],
    }


def batch_move_clips(s):
    size, index = max(1, min(s["chunkSize"], 60)), s.media_index
    moves = []
    for move in read_entries(s, "moves", "targetFolder:text createFolder?bool=true"):
        rows = [index.find(media_id=str(uid)) for uid in move.get("clipIds") or ()]
        rows += [index.find(media_name=str(name)) for name in move.get("clipNames") or ()]
        if not rows:
            raise bad(f"No clips specified for move to {move['targetFolder']!r}")
        moves.append((move, rows, _folder_exists(s.pool, move)))
    if s.dry:
        plan = [
            {
                "targetFolder": move["targetFolder"],
                "folderExists": exists,
                "wouldCreate": not exists,
                "clipCount": len(rows),
                "chunks": math.ceil(len(rows) / size),
            }
            for move, rows, exists in moves
        ]
        return {"dryRun": True, "moves": plan}

    report = []
    for move, rows, _ in moves:
        folder = find_folder_by_path(s.pool, move["targetFolder"], create=move["createFolder"])
        for i in range(0, len(rows), size):
            s.pool.MoveClips([row["clip"] for row in rows[i:i + size]], folder)
        # MoveClips can skip clips without a word.
        there = {row["id"] for row in read(folder, {"clips": ("GetClipList", {"id": "GetUniqueId"})})["clips"] or ()}
        wanted = {row["id"] for row in rows}
        missing = sorted(wanted - there)
        landed = {"requested": len(rows), "verifiedLanded": len(wanted) - len(missing), "missingIds": missing}
        report.append({"targetFolder": move["targetFolder"], **landed, "verified": not missing})
    return {"dryRun": False, "ok": all(row["verified"] for row in report), "moves": report}


def _folder_exists(pool, move):
    try:
        return find_folder_by_path(pool, move["targetFolder"]) is not None
    except ServalError as exc:
        if exc.code != "FOLDER_NOT_FOUND":
            raise
        if not move["createFolder"]:
            exc.fix = "Set createFolder=true or create the target bin first."
            raise
        return False


def set_color_space_batch(s):
    name = str(s["property"])
    if name not in ("Input Color Space", "IDT"):
        raise bad("property must be 'Input Color Space' or 'IDT'")
    rows = [s.media_index.find_entry(entry) for entry in read_entries(s, "items", "value:str")]
    clips = [row["clip"] for row in rows]

    def current():
        return [(got["props"] or {}).get(name) for got in read(clips, {"props": ("GetClipProperty", {name})})]

    plan = [
        {"mediaId": row["id"], "name": row["name"], "property": name, "before": before, "target": entry["value"]}
        for row, before, entry in zip(rows, current(), s["items"])
    ]
    if s.dry:
        return {"dryRun": True, "property": name, "wouldUpdate": len(plan), "plan": plan}
    done = [bool(clip.SetClipProperty(name, row["target"])) for clip, row in zip(clips, plan)]
    results = [
        row | {"ok": ok, "after": after, "verified": ok and after == row["target"]} for row, ok, after in zip(plan, done, current())
    ]
    updated = sum(row["verified"] for row in results)
    counts = {"updated": updated, "mismatches": len(results) - updated}
    return {"dryRun": False, "ok": updated == len(results), "property": name, **counts, "results": results}


def rename_bin(s):
    path, name = s["path"], s["name"].strip()
    if "/" in name or "\\" in name or path.strip("/").lower() in ("", "master"):
        raise bad(f"Cannot rename {path!r} to {name!r}: the root 'Master' keeps its name, and a name has no path separators")
    folder = find_folder_by_path(s.pool, path)
    out = {"dryRun": s.dry, "path": path, "oldName": safe(folder.GetName), "newName": name}
    if s.dry:
        return out
    ok = bool(folder.SetName(name))
    after = safe(folder.GetName)
    return out | {"ok": ok, "after": after, "verified": ok and after == name}


def decompose_compound(s):
    tl, clips = s.timeline, s.targets
    rows = read(clips, NAMES | {
        "type": "GetType",
        "compound": ("GetCompoundClip", {}),
        "media": ("GetMediaPoolItem", {"props": ("GetClipProperty", {"Type"})}),
        "linked": ("GetLinkedItems", {"id": "GetUniqueId"}),
    })
    compounds, others, linked = [], [], set()
    for clip, row in zip(clips, rows):
        names = {"id": row["id"], "name": row["name"]}
        media_type = ((row["media"] or {}).get("props") or {}).get("Type")
        if row["compound"] is None and not is_compound_clip(media_type):
            others.append(names | {"type": media_type or row["type"], "reason": "not_compound_clip"})
        elif row["id"] not in linked:
            if s["decomposeLinked"]:
                linked |= {other["id"] for other in row["linked"] or ()}
            compounds.append((clip, names))
    out = {"dryRun": s.dry, "timeline": safe(tl.GetName)}
    if others:
        out |= {"skippedNonCompounds": others, "warnings": [f"skipped_{len(others)}_non_compound_items"]}
    if s.dry:
        plan = {"wouldDecompose": len(compounds), "targets": [names for _, names in compounds]}
        return out | {"decomposeLinked": s["decomposeLinked"], **plan}
    results = [names | {"ok": bool(clip.DecomposeInPlace(s["decomposeLinked"]))} for clip, names in compounds]
    failed = [names | {"error": "DecomposeInPlace returned False"} for (_, names), row in zip(compounds, results) if not row["ok"]]
    return out | outcome(failed, decomposed=len(results) - len(failed), results=results) | {"failed": failed}
