from bridge import NAMES, read
from errors import ServalError, bad
from resolve_core import call, clips_by_id, page_guard, safe
from batch_preview import would_fail
from step import read_params


def outcome(failed, shown=50, **counts):
    return {"ok": not failed, **counts, "failedCount": len(failed), "failed": failed[:shown]}


def answer(obj, name, *args):
    return {"ok": bool(call(obj, name, *args))}


def each(clips, fn, graphs=False):
    failed = []
    for clip in clips:
        subject = safe(clip.GetNodeGraph) if graphs else clip
        if subject is None:
            failed.append((clip, {"reason": "no_node_graph"}))
        elif not fn(subject):
            failed.append((clip, {"error": "Resolve call returned False"}))
    names = read([clip for clip, _ in failed], NAMES)
    return outcome([name | why for name, (_, why) in zip(names, failed)], count=len(clips), applied=len(clips) - len(failed))


def given(s, *names):
    return [s[name] for name in names if name in s]


def options(s, *names, **renamed):
    """The parameters that the op has of these, some under the name that Resolve has for them."""
    return {name: s[key] for key, name in (dict(zip(names, names)) | renamed).items() if key in s}


def are_texts(vals):
    return bool(vals) and all(isinstance(val, str) and val.strip() for val in vals)


def delete_clips(s):
    return answer(s.timeline, "DeleteClips", s.targets, s["ripple"]) | {"count": len(s.targets)}


def normalize_audio(s):
    return answer(s.timeline, "NormalizeAudioLevel", s.targets, *given(s, "options")) | {"count": len(s.targets)}


def trim(s):
    start, end, duration = map(s.get, ("start", "end", "duration"))
    if end is not None and duration is not None:
        raise bad("trim cannot take both 'end' and 'duration'", "'end' is an absolute frame, 'duration' a length in frames.")
    if (duration is not None and duration <= 0) or (None not in (start, end) and start >= end):
        raise bad(f"trim must leave at least one frame, got {start=}, {end=}, {duration=}")
    if s.dry:
        return s.planned(s.targets)

    results, failed = [], []
    for clip in s.targets:
        before = read(clip, NAMES | {"start": "GetStart", "end": "GetEnd"})
        if duration is not None:
            first = before["start"] if start is None else start
            if first is None:
                raise ServalError("Cannot compute SetEnd from duration: GetStart returned None")
            end = float(first) + duration
        edits = [("start", "SetStart", start), ("end", "SetEnd", end)]
        if None not in (end, before["end"]) and end > before["end"]:
            edits.reverse()  # Moved to the right, the start would pass the old end.
        edits += [("left", "SetLeftOffset", s.get("leftOffset")), ("right", "SetRightOffset", s.get("rightOffset"))]
        done = {key: bool(call(clip, name, val, s["subframe"], s["linked"])) for key, name, val in edits if val is not None}
        if not all(done.values()):
            refused = [name for key, name, _ in edits if done.get(key) is False]
            failed.append({"id": before["id"], "name": before["name"], "error": f"{', '.join(refused)} returned False"})
        results.append({"id": before["id"], **done, **read(clip, {"startAfter": "GetStart", "endAfter": "GetEnd"})})
    return outcome(failed, results=results)


def move(s):
    how = options(s, "trackIndex", "startFrame"), s["linked"], s["subframe"]
    done = answer(s.targets[0], "SetPosition", *how) if len(s.targets) == 1 else answer(s.timeline, "MoveItems", s.targets, *how)
    return done | {"count": len(s.targets)}


def move_items(s):
    rows = read(s.targets, {"type": "GetType", "start": "GetStart"})
    moved = [(clip, row["start"]) for clip, row in zip(s.targets, rows) if row["type"] != "transition"]
    if not moved:
        raise ServalError("move_items target resolved to no non-transition clips", "TARGET_NOT_FOUND")
    starts = [float(start) for _, start in moved if start is not None]
    position = ({"startFrame": min(starts)} if starts else {}) | options(s, "trackIndex", "startFrame")
    linked = s.get("moveLinkedItems", s.get("linked", False))
    precise = s.get("subframePrecision", s.get("subframe", False))
    done = answer(s.timeline, "MoveItems", [clip for clip, _ in moved], position, linked, precise)
    return done | {"count": len(moved), "position": position, "moveLinkedItems": linked}


def add_transition(s):
    wanted = {key: str(s[key]) for key in ("type", "category", "position", "alignment")} | options(s, "duration")
    made = [call(clip, "AddTransition", wanted) for clip in s.targets]
    created = [safe(transition.GetUniqueId) for transition in made if transition is not None]
    rejected = [safe(clip.GetUniqueId) for clip, transition in zip(s.targets, made) if transition is None]
    if rejected:
        raise ServalError(
            f"Resolve rejected AddTransition({wanted}) on {len(rejected)} of {len(made)} items",
            "ADD_TRANSITION_FAILED",
            "'type' is Resolve's English API name, not the localized UI label (Resolve has no API to list them): copy transitionType and "
            "transitionCategory from an existing transition in `serval inspect --all-clips`. Also check that the clip has handle media.",
            details={"rejected": rejected, "created": created},
        )
    return {"added": len(created), "ids": created}


def add_effect(s):
    out = each(s.targets, lambda clip: call(clip, "AddEffect", s["category"], s["id"]) is not None)
    return out | {"added": out["applied"]}


def set_clip_color(s):
    if "mapping" in s:
        return _set_colors_by_id(s)
    read_params(s["op"], s, "color:text")
    if s.dry:
        return s.planned(s.targets)
    colored, skipped = _without_generators(s.targets, s.targets)
    return each(colored, lambda clip: call(clip, "SetClipColor", s["color"])) | skipped


def _without_generators(clips, names):
    colored = [name for name, row in zip(names, read(clips, {"type": "GetType"})) if row["type"] != "generator"]
    skipped = len(clips) - len(colored)
    note = "DaVinci Resolve generators (e.g. Solid Color, Text) do not support SetClipColor and were skipped."
    return colored, {"skippedGenerators": skipped, "note": note} if skipped else {}


def _set_colors_by_id(s):
    colors = s["mapping"]
    if not isinstance(colors, dict) or not are_texts([*colors, *colors.values()]):
        raise bad("set_clip_color 'mapping' must be a non-empty {clipId: color} object of non-empty strings")
    found = clips_by_id(s.timeline, colors)
    missing = [uid for uid in colors if uid not in found]
    failed = [{"id": uid, "error": "not found"} for uid in missing]
    clips = list(found.values())
    if s.dry:
        return s.planned(clips) | would_fail("clip", failed, {"ids": colors})
    colored, skipped = _without_generators(clips, found)
    refused = [uid for uid in colored if not call(found[uid], "SetClipColor", colors[uid])]
    failed += [{"id": uid, "error": "SetClipColor returned False"} for uid in refused]
    counts = {"updated": len(colored) - len(refused), "total": len(colors), "skippedGenerators": 0} | skipped
    return outcome(failed, None, **counts) | ({"missing": missing} if missing else {})


def _on_timeline_or_clips(s, *step):
    return each(s.targets, lambda clip: call(clip, *step)) if "target" in s else answer(s.timeline, *step)


def marker_args(s):
    return [s["frame"], *(str(s[key]) for key in ("color", "name", "note")), s["duration"], *given(s, "customData")]


def add_marker(s):
    return _on_timeline_or_clips(s, "AddMarker", *marker_args(s))


def delete_marker(s):
    return _on_timeline_or_clips(s, "DeleteMarkerAtFrame", s["frame"])


def set_speed(s):
    speed = {"Percentage": float(s["percentage"])}
    speed |= options(s, pitchCorrection="PitchCorrection", stretchKeyframes="StretchKeyframesToFit", ripple="RippleTimeline")
    return each(s.targets, lambda clip: call(clip, "SetSpeed", speed))


def set_fades(s):
    return each(s.targets, lambda clip: call(clip, "SetFades", options(s, fadeIn="FadeIn", fadeOut="FadeOut")))


def apply_auto_color(s):
    clips = s.targets
    with page_guard(s.resolve, "color" if s["pageGuard"] else None) as switched:
        out = each(clips, lambda clip: call(clip, "ApplyAutoColor"))
    return out | ({"pageGuarded": "color"} if switched else {})
