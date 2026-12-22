from bridge import NAMES, read
from errors import ServalError, bad
from item_ops import answer, delete_clips, marker_args
from resolve_core import method, obj_key, safe, select
from timeline_ops import set_tracks, track_entries

_MARKER_DELETERS = {"frame": "DeleteMarkerAtFrame", "color": "DeleteMarkersByColor", "customData": "DeleteMarkerByCustomData"}


def compound(s):
    run, opens, check = _OPS[s["op"]]
    if check:
        check(s)
    clip, inner = _find(s)
    s.timeline = inner
    if s.dry:
        out = run(s) if run is set_tracks else s.planned(s.targets if "target" in s else None)
        out["opensInTimeline"] = opens
    else:
        out = _opened(s, run) if opens else run(s)
    return {"compound": read(inner, NAMES) | {"itemId": safe(clip.GetUniqueId)}, **out}


def _find(s):
    found = {}
    for clip in select(s.timeline, s["compound"], s.open.clip_names):
        inner = safe(method(clip, "GetCompoundClip"))
        if inner is None:
            fix = "Select the outer compound clip on the timeline. Resolve also unlinks it after CompoundClip.SetStartTimecode."
            message = f"{safe(clip.GetName)!r} is not a compound clip"
            raise ServalError(message, "NOT_COMPOUND_CLIP", fix, need=("clip", s["compound"]))
        found.setdefault(safe(inner.GetUniqueId), (clip, inner))
    if len(found) != 1:
        raise ServalError(
            f"'compound' must select exactly one compound clip, got {len(found)}",
            "AMBIGUOUS_TARGET",
            "Narrow 'compound' to one clip, e.g. {\"id\": \"...\"} or \"V2:0\".",
            need=("clip", s["compound"]),
        )
    return next(iter(found.values()))


def _opened(s, run):
    """Resolve makes some changes only while the compound clip is open; the timeline and page of before come back afterwards."""
    timeline, page = safe(s.project.GetCurrentTimeline), safe(s.resolve.GetCurrentPage)
    if not safe(method(s.timeline, "OpenInTimeline")):
        fix = "Close modal dialogs in Resolve and retry."
        raise ServalError("CompoundClip.OpenInTimeline returned False", "COMPOUND_OPEN_FAILED", fix, retryable=True)
    try:
        out = run(s)
    finally:
        timeline_back = (
            timeline is None
            or bool(safe(lambda: s.project.SetCurrentTimeline(timeline)))
            or obj_key(safe(s.project.GetCurrentTimeline)) == obj_key(timeline)
        )
        page_back = not page or safe(s.resolve.GetCurrentPage) == page or bool(safe(lambda: s.resolve.OpenPage(page)))
    return out | {"ok": out["ok"] and timeline_back, "restored": timeline_back and page_back}


def _rename(s):
    return answer(s.timeline, "SetName", s["name"]) | {"name": safe(s.timeline.GetName)}


def _add_marker(s):
    return answer(s.timeline, "AddMarker", *marker_args(s))


def _marker_key(s):
    keys = [key for key in _MARKER_DELETERS if key in s]
    if len(keys) != 1:
        raise bad(f"{s['op']} needs exactly one of 'frame', 'color' or 'customData'")
    return keys[0]


def _delete_marker(s):
    key = _marker_key(s)
    return answer(s.timeline, _MARKER_DELETERS[key], s[key])


# What each op runs, whether the compound clip must be open for it, and what checks its parameters first.
_OPS = {
    "compound_rename": (_rename, False, None),
    "compound_set_track_name": (set_tracks, False, track_entries),
    "compound_set_track_enabled": (set_tracks, True, track_entries),
    "compound_set_track_locked": (set_tracks, True, track_entries),
    "compound_add_marker": (_add_marker, False, None),
    "compound_delete_marker": (_delete_marker, False, _marker_key),
    "compound_delete_clips": (delete_clips, True, None),
}
