import math
import os
from collections import Counter

from batch_preview import marker, may_appear, pending_marker
from bridge import NAMES, SELF, read
from errors import bad
from item_ops import outcome
from media_pool import is_compound_clip, is_still_clip, is_virtual_clip, media_path_exists
from resolve_core import (
    Clock,
    clips_by_id,
    or_project_settings,
    parse_fps,
    read_places,
    read_timeline,
    read_tracks,
    safe,
    select,
    tc_to_frames_or_none,
    track_label,
    whole,
)
from step import read_params

_PROPS = ("GetClipProperty", {"Type", "File Path", "Online Status", "Resolution", "FPS", "Start TC", "Frames"})
_SPAN = {"start": "GetStart", "end": "GetEnd"}
_SPEED = {"speed": ("GetSpeed", {"Percentage"})}


def _retimed_to(row, props):
    """The speed in percent of a clip that is not at 100. Resolve reports 0 for a still."""
    percentage = float((row["speed"] or {}).get("Percentage", 100))
    return None if is_still_clip(props) or abs(percentage - 100) <= 1e-3 else percentage


_SEEN = {"type": "GetType", "media": ("GetMediaPoolItem", {"id": "GetUniqueId"})}
_PICTURE = _SPEED | {"from": "GetSourceStartFrame", "to": "GetSourceEndFrame", "takes": "GetTakesCount"}
_MEDIA = {"media": ("GetMediaPoolItem", {"props": _PROPS}), "compound": ("GetCompoundClip", {})}
_SETTINGS = ("timelineFrameRate", "timelineResolutionWidth", "timelineResolutionHeight")
_ENTRY = NAMES | _SPAN
_ENTRY_WITH_TAKES = _ENTRY | {"selectedTake": "GetSelectedTakeIndex"}
_KINDS = ("offline", "retimed", "reversed", "resolutionMismatch", "fpsMismatch", "activeTakes")
_LISTED = dict.fromkeys(_KINDS, 100) | {"compounds": 50}


def conform_audit(s):
    tl, wanted = s.timeline, set(_SETTINGS)
    facts = {"name": "GetName", "settings": ("GetSettings", wanted)}
    facts, tracks = read_timeline(tl, {"video": _SEEN | _PICTURE, "audio": _SEEN}, facts=facts)
    rate, width, height = map(or_project_settings(facts["settings"], s.project, wanted).get, _SETTINGS)
    fps, size = parse_fps(rate), f"{width}x{height}" if width and height else None

    clips = {(track, at): row for track, found in tracks.items() for at, row in enumerate(found["clips"])}
    used = {place: row for place, row in clips.items() if row["media"] and row["type"] != "transition"}
    first = {row["media"]["id"]: place for place, row in reversed(used.items())}
    media = read_places(tl, dict.fromkeys(first.values(), _MEDIA))
    found = {kind: [] for kind in _LISTED}
    for place, row in used.items():
        for kind, details in _findings(row, media[first[row["media"]["id"]]], fps, size):
            found[kind].append((place, details))

    listed = {kind: found[kind][:limit] for kind, limit in _LISTED.items()}
    trees = {place: _ENTRY for places in listed.values() for place, _ in places}
    about = read_places(tl, trees | {place: _ENTRY_WITH_TAKES for place, _ in listed["activeTakes"]})

    def entry(kind, place, details):
        (track, at), tree = place, _ENTRY_WITH_TAKES if kind == "activeTakes" else _ENTRY
        return {"track": track_label(*track), "index": at, **{key: about[place][key] for key in tree}, **details}

    return {
        "timeline": facts["name"],
        "fps": fps,
        "resolution": size,
        "totalMediaClips": len(used),
        "transitions": sum(row["type"] == "transition" for row in clips.values()),
        "summary": {kind: len(places) for kind, places in found.items()},
        **{kind: [entry(kind, *finding) for finding in places] for kind, places in listed.items()},
    }


def _findings(row, media, fps, size):
    props = media["media"]["props"] or {}
    path = props.get("File Path") or ""
    if is_compound_clip(props.get("Type")) or (not path and media["compound"] is not None):
        yield "compounds", {}
    elif _is_offline(props, path):
        yield "offline", {"filePath": path}
    if "takes" not in row:
        return
    percentage, first, last = _retimed_to(row, props), row["from"], row["to"]
    if percentage is not None:
        yield "retimed", {"percentage": percentage}
    if None not in (first, last) and first > last:
        yield "reversed", {"sourceStart": first, "sourceEnd": last}
    if size and props.get("Resolution") and str(props["Resolution"]) != size:
        yield "resolutionMismatch", {"clipRes": props["Resolution"], "timelineRes": size}
    clip_fps = parse_fps(props.get("FPS"), fps)
    if abs(clip_fps - fps) > 0.01:
        yield "fpsMismatch", {"clipFps": clip_fps, "timelineFps": fps}
    if int(row["takes"] or 0) > 0:
        yield "activeTakes", {"takesCount": int(row["takes"])}


def _is_offline(props, path):
    status = str(props.get("Online Status") or "").strip().lower()  # in the language of Resolve's interface
    if is_virtual_clip(props.get("Type")) or status in ("online", "在线", "オンライン"):
        return False
    return status in ("offline", "离线", "オフライン") or not path or not media_path_exists(path)


_CLIP = NAMES | _SPAN | _SPEED | {
    "length": "GetDuration",
    "leftOffset": "GetLeftOffset",
    "media": ("GetMediaPoolItem", {"id": "GetUniqueId", "props": _PROPS}),
    "linked": ("GetLinkedItems", {"id": "GetUniqueId", "clip": SELF}),
}


def add_take_conform(s):
    for i, entry in enumerate(s["mappings"]):
        if isinstance(entry, dict):
            _check_mapping(s, i, entry)
    before = _transitions(s.timeline)
    found = {"done": [], "skipped": [], "failed": [], "unlinked": []}
    for kind, row in _takes(s):
        found[kind].append(row)
    done, skipped, failed = found["done"], found["skipped"], found["failed"]
    out = {
        "dryRun": s.dry,
        "ok": not failed,
        "timeline": safe(s.timeline.GetName),
        "wouldConform" if s.dry else "succeededCount": len(done),
        "skippedCount": len(skipped),
        "failedCount": len(failed),
        "transitionsBefore": before,
        "plan" if s.dry else "succeeded": done,
        "skipped": skipped,
        "failed": failed,
    }
    if s.dry:
        return out
    after = _transitions(s.timeline)
    changed = {track: after[track] - before[track] for track in before | after}
    return out | {
        "transitionsAfter": after,
        "transitionsDelta": {track: delta for track, delta in changed.items() if delta},
        "savedLinkGroups": found["unlinked"],
    }


def _check_mapping(s, i, entry):
    read_params(s["op"], entry, "useLeftOffset?bool=false")
    for key in ("startFrame", "endFrame"):
        if entry.get(key) is not None and (isinstance(entry[key], str) or safe(lambda: whole(entry[key])) is None):
            raise bad(f"Mapping #{i}: {key} must be a whole frame number, got {entry[key]!r}")
    if entry.get("endFrame") is not None and entry.get("startFrame") is None:
        fix = "Add startFrame, the first source frame of the take (0 for a still)."
        raise bad(f"Mapping #{i}: endFrame needs startFrame", fix)


def _transitions(tl):
    rows = read_tracks(tl, {"type": "GetType"}, ("video", "audio"))
    return Counter(track_label(*track) for track, found in rows.items() for row in found if row["type"] == "transition")


def _takes(s):
    """Adds other media as a take to the clips that each mapping selects.

    Yields what became of each: "done", "skipped" or "failed", and "unlinked" with the ids of linked clips that it took apart."""
    fps, index = Clock(s.timeline, s.project).fps, s.media_index
    left = int(s["limit"]) if "limit" in s else math.inf
    for i, entry in enumerate(s["mappings"]):
        if left <= 0:
            return
        target = _target(entry) if isinstance(entry, dict) else None
        if target is None:
            yield "failed", {"mappingIndex": i, "error": "A mapping must be an object with target, clipId or clipName"}
            continue
        where = {"mappingIndex": i, "target": target}
        try:
            clips = select(s.timeline, target, s.open.clip_names)
            # A take on a transition fails or damages it.
            rows = read(clips, {"type": "GetType", "media": ("GetMediaPoolItem", {})})
            clips = [clip for clip, row in zip(clips, rows) if row["type"] != "transition" and row["media"] is not None]
            if not clips:
                yield "skipped", where | {"reason": "no_media_items_after_filtering_transitions"}
                continue
            media = index.find(entry.get("newMediaId"), entry.get("newMediaName"), entry.get("newMediaPath"))
        except Exception as exc:
            if getattr(exc, "code", None) == "CONNECTION_LOST":
                raise
            pending = pending_marker(exc)
            yield "done" if pending else "failed", where | (pending or {"error": str(exc)})
            continue
        media = media | {"props": read(media["clip"], {"props": _PROPS})["props"] or {}}
        for clip in clips:
            if left <= 0:
                return
            row = read(clip, _CLIP)
            if s["skipIfMatched"] and _is_same(row["media"], media):
                yield "skipped", {"id": row["id"], "name": row["name"], "reason": "already_conformed"}
                continue
            left -= 1
            group = {row["id"]: clip} | {other["id"]: other["clip"] for other in row["linked"] or ()}
            plan, too_early = _plan(row, entry, media, fps)
            plan["linkedGroupSize"] = len(group)
            if too_early and not s["allowTailFallback"]:
                if s.dry and may_appear("in_point", target):
                    yield "done", plan | marker("in_point")
                else:
                    yield "failed", plan | {"error": f"{too_early} (allowTailFallback=true or an explicit startFrame overrides this)"}
            elif s.dry:
                yield "done", plan
            else:
                yield from _apply(s, clip, group, media["clip"], plan)


def _plan(row, entry, media, fps):
    row |= {"length": row["length"] or 0, "leftOffset": row["leftOffset"] or 0}
    warnings, too_early = [], None
    percentage = _retimed_to(row, media["props"])
    if percentage is not None:
        warnings.append(f"retimed_clip(percentage={percentage}); AddTake may return False")
    first, last = _frames(row, entry, media["props"], fps)
    if first is None:
        warnings.append("no_tc_alignment; the take starts at the first frame of the new media (pass startFrame or useLeftOffset=true)")
    elif first < 0 and entry.get("startFrame") is None:
        too_early = f"negative_start_tc_offset(calc_left={first}); new media starts after proxy in-point"
        warnings.append(too_early)
        first = last = None
    return {
        **{key: row[key] for key in ("id", "name", "start", "end", "leftOffset")},
        "newMediaName": media["name"],
        "newMediaId": media["id"],
        "startFrame": first,
        "endFrame": last,
        "isStill": is_still_clip(media["props"]),
        "warnings": warnings,
    }, too_early


def _frames(row, entry, new, fps):
    first, last = entry.get("startFrame"), entry.get("endFrame")
    if is_still_clip(new):  # Without both frames Resolve cuts a still to 250 frames.
        first = first or 0
        return first, int(first) + round(row["length"]) if last is None else last
    if first is not None:
        return first, last
    old = row["media"]["props"] or {}
    old_fps, new_fps = parse_fps(old.get("FPS"), fps), parse_fps(new.get("FPS"), fps)
    old_tc, new_tc = tc_to_frames_or_none(old.get("Start TC"), old_fps), tc_to_frames_or_none(new.get("Start TC"), new_fps)
    if None not in (old_tc, new_tc) and abs(old_fps - new_fps) < 0.05:
        first = round(old_tc + row["leftOffset"] * (old_fps / fps) - new_tc)
    elif entry["useLeftOffset"]:
        first = round(row["leftOffset"] * (new_fps / fps))
    else:
        return None, None
    return first, first + round(row["length"] * (new_fps / fps))


def _apply(s, clip, group, new, plan):
    tl, linked, warnings = s.timeline, list(group.values()), plan["warnings"]
    # A take on a linked clip overwrites the audio that is linked to it.
    apart = s["unlinkAudio"] and len(linked) > 1 and bool(safe(lambda: tl.SetClipsLinked(linked, False)))
    error = _add_take(clip, new, [plan["startFrame"], plan["endFrame"]], s["allowTailFallback"])
    if error:
        if apart:
            safe(lambda: tl.SetClipsLinked(linked, True))
        yield "failed", plan | {"error": error}
        return
    s.open.clip_names.clear()  # The clip has the name of the take now.
    if apart:
        yield "unlinked", list(group)

    count = int(safe(clip.GetTakesCount) or 0) if s["selectNewTake"] else 0
    selected = count if count and safe(lambda: clip.SelectTakeByIndex(count)) else None
    if count and not selected:
        warnings.append(f"SelectTakeByIndex({count}) returned False")
    if s.get("colorAfter"):
        safe(lambda: clip.SetClipColor(str(s["colorAfter"])))
    before, now = {key: plan[key] for key in _SPAN}, read(clip, _SPAN)
    # Resolve 21.2.1 cuts a still when a take is added or selected, for example to one frame.
    cut = plan["isStill"] and s["restoreStillRange"] and now != before and None not in (*before.values(), *now.values())
    if cut:
        fine = _restore_span(clip, before, now)
        now = read(clip, _SPAN)
        if now != before:
            wanted, got = list(before.values()), list(now.values())
            warnings.append(f"still_range_restore_failed(wanted={wanted}, got={got}, apiOk={fine})")
    yield "done", {
        "id": plan["id"],
        "nameBefore": plan["name"],
        "selectedTake": selected,
        "unlinkedAudio": apart,
        **now,
        **read(clip, {"nameAfter": "GetName", "leftOffset": "GetLeftOffset"}),
        "drift": [f"{key}:{before[key]}->{now[key]}" for key in _SPAN if now[key] != before[key]],
        "warnings": warnings,
        **({"stillRangeRestored": True} if cut and now == before else {}),
    }


def _target(entry):
    if entry.get("target") is not None:
        return entry["target"]
    if entry.get("clipId"):
        return {"id": entry["clipId"]}
    return {"name": entry["clipName"], "track": entry.get("track", "video")} if entry.get("clipName") else None


def _is_same(old, new):
    paths = [props.get("File Path") for props in (old["props"] or {}, new["props"])]
    return old["id"] == new["id"] or (all(paths) and len(set(map(os.path.realpath, paths))) == 1)


def _add_take(clip, media, frames, allow_tail_fallback):
    frames = [int(frame) for frame in frames if frame is not None]
    try:
        if clip.AddTake(media, *frames) or (allow_tail_fallback and len(frames) == 2 and clip.AddTake(media, frames[0])):
            return None
        return "AddTake returned False"
    except Exception as exc:
        return f"AddTake raised {type(exc).__name__}: {exc}"


def _restore_span(clip, want, have):
    steps = [("SetEnd", "end"), ("SetStart", "start")]
    if want["end"] < have["end"]:
        steps.reverse()
    done = [safe(lambda: getattr(clip, name)(float(want[key]), False, False)) for name, key in steps if want[key] != have[key]]
    return all(done)


def finalize_takes(s):
    tl, groups = s.timeline, s.get("restoreLinkGroups") or []
    if "target" in s:
        clips = s.targets
    else:
        rows = read_tracks(tl, {"clip": SELF, "takes": "GetTakesCount"}, ("video", "audio")).values()
        clips = [row["clip"] for track in rows for row in track if row["takes"]]
    about = read(clips, NAMES | {"takesCount": "GetTakesCount", "selectedTake": "GetSelectedTakeIndex"})
    taken = [(clip, row) for clip, row in zip(clips, about) if row["takesCount"]]
    if s.dry:
        return {
            "dryRun": True,
            "timeline": safe(tl.GetName),
            "wouldFinalize": len(taken),
            "wouldRestoreLinkGroups": len(groups),
            "items": [row for _, row in taken],
        }

    failed = []
    for clip, row in taken:
        if not safe(clip.FinalizeTake):
            failed.append({"id": row["id"], "name": row["name"], "error": "FinalizeTake returned False"})
        elif s.get("colorAfter"):
            safe(lambda: clip.SetClipColor(str(s["colorAfter"])))
    by_id = clips_by_id(tl, [uid for group in groups for uid in group]) if groups else {}
    apart = []
    for group in groups:
        linked = [by_id[uid] for uid in map(str, group) if uid in by_id]
        if len(linked) < 2 or not safe(lambda: tl.SetClipsLinked(linked, True)):
            apart.append({"linkGroup": group, "error": "SetClipsLinked failed, or fewer than two clips are on the timeline"})
    counts = {"finalized": len(taken) - len(failed), "restoredLinkGroups": len(groups) - len(apart)}
    failed += apart
    return outcome(failed, dryRun=False, timeline=safe(tl.GetName), **counts) | {"failed": failed}
