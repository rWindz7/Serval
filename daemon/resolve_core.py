import collections
import contextlib
import os
import re
import sys
import threading

from bridge import ALL, INDEX, SELF, Numbered, Rows, read, values
from errors import ServalError, bad, lost

ALL_TRACK_TYPES = ("video", "audio", "subtitle")
_TRACK_LETTERS = {"V": "video", "A": "audio", "S": "subtitle"}
_CHUNK = 200  # clips per track in one read, because Resolve's window does not redraw meanwhile


def safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def live(obj, name, *args):
    """A call that every such object has, so when it fails the connection is gone."""
    try:
        return getattr(obj, name)(*args)
    except Exception as exc:
        raise lost(f"{name} raised {type(exc).__name__}: {exc}") from exc


def method(obj, name):
    """`obj.name`. A Resolve object has None for a method it lacks, and its text is like `Timeline (0x...)`."""
    fn = getattr(obj, name, None)
    if fn is None:
        head = str(obj).partition(" (")[0]
        owner = head if head.isidentifier() else type(obj).__name__
        raise ServalError(
            f"{owner}.{name} is not available on this Resolve object",
            "UNSUPPORTED_API",
            f"Check the spelling and owner class with `serval api {name}`; an older Resolve may lack it.",
            details={"class": owner, "method": name},
        )
    return fn


def call(obj, name, *args):
    return method(obj, name)(*args)


def whole(val):
    if isinstance(val, bool) or (isinstance(val, float) and not val.is_integer()):
        raise ValueError(val)
    return int(val)


def abs_path(raw):
    return os.path.abspath(os.path.expanduser(str(raw)))


def expose_ordered_dict_to_bridge():
    vars(sys.modules["__main__"]).setdefault("OrderedDict", collections.OrderedDict)


class TimedCall(threading.Thread):
    """A call that may hang inside Resolve, on a thread that is alive until it returns: `value`, unless it raised `error`."""

    value = error = None

    def __init__(self, fn, timeout):
        """Waits for the call as long as the timeout says; after that it goes on in the background."""
        super().__init__(daemon=True)
        self._fn = fn
        self.start()
        self.join(timeout)

    def run(self):
        try:
            self.value = self._fn()
        except BaseException as exc:
            self.error = exc


def resolve_answers(handle):
    """Asks for something every open Resolve has: without a connection each attribute is None, and hasattr is always true."""
    pm = handle.GetProjectManager()
    questions = ("GetCurrentProjectLibrary", "GetCurrentDatabase", "GetCurrentProject", "GetProjectListInCurrentFolder")
    return pm is not None and any(safe(getattr(pm, name, None)) is not None for name in questions)


def stopped_answering(resolve):
    probe = TimedCall(lambda: resolve_answers(resolve), 2.0)
    return not probe.is_alive() and not probe.value


_LOGS = {
    "darwin": "~/Library/Application Support/Blackmagic Design/DaVinci Resolve/logs",
    "win32": r"%APPDATA%\Blackmagic Design\DaVinci Resolve\Support\logs",
}


def resolve_crash():
    """Resolve rotates ResolveDebug.txt on launch, so a crash dump in it means the last session crashed."""
    folder = os.environ.get("SERVAL_RESOLVE_LOG_DIR") or os.path.expandvars(os.path.expanduser(_LOGS.get(sys.platform, "")))
    if not folder:
        return None
    path = os.path.join(folder, "ResolveDebug.txt")
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - 65536))
            _, dumped, tail = fh.read().decode("utf-8", "replace").rpartition("[CRASH DUMP]")
    except OSError:
        return None
    when = re.search("^#TIME (.*?)(?: - |$)", tail, re.MULTILINE)
    return {"crashLog": path, "crashTime": when[1].strip() if when else "unknown time"} if dumped else None


def get_project_manager(resolve):
    pm = live(resolve, "GetProjectManager")
    if pm is None:
        raise lost("ProjectManager unavailable (Resolve handle may be stale or disconnected)")
    return pm


def get_project(resolve):
    proj = get_project_manager(resolve).GetCurrentProject()
    if proj is None:
        raise ServalError("No current project open in DaVinci Resolve", "NO_PROJECT", need="project")
    return proj


@contextlib.contextmanager
def page_guard(resolve, page):
    """Opens `page` for the block when it is not None; yields whether it had to switch."""
    want = str(page or "").strip().lower()
    prev = str(live(resolve, "GetCurrentPage") or "").strip().lower() if want else ""
    switched = want != prev
    if switched and not live(resolve, "OpenPage", want):
        raise ServalError(
            f"Failed to switch Resolve page to {want!r} (current page: {prev or 'unknown'})",
            "PAGE_SWITCH_FAILED",
            "Verify page name (media, cut, edit, fusion, color, fairlight, deliver) and ensure no modal dialog is blocking Resolve.",
            retryable=True,
        )
    try:
        yield switched
    finally:
        if switched and prev:
            safe(lambda: resolve.OpenPage(prev))


UNKNOWN_TIMELINE = object()


class Preview:
    """What the ops previewed so far in a dry run would have changed."""

    def __init__(self, no_timeline=False):
        self.no_timeline = no_timeline  # the project had no current timeline when the batch started
        self.other_project = False
        self.current = None  # the timeline the batch switched to
        self.here = None  # the timeline of the op being previewed
        self.created = []
        self.done = []  # each earlier op and its timeline


preview = Preview()  # do_cmd replaces it for every batch


def earlier_ops(everywhere, here=()):
    """The previewed ops named in `everywhere`, and those named in `here` that worked on the timeline of the current op."""
    return [
        spec
        for spec, timeline in preview.done
        if spec["op"] in everywhere
        or (spec["op"] in here and (timeline == preview.here or UNKNOWN_TIMELINE in (timeline, preview.here)))
    ]


def require_known_playhead():
    if earlier_ops((), {"set_timecode"}):
        message = "The playhead position depends on an earlier operation"
        raise ServalError(message, "TARGET_NOT_FOUND", preview={"targetDependsOnEarlierOp": True})


def _pending_timeline(name):
    name = None if name is UNKNOWN_TIMELINE else name
    message = f"Timeline {name!r} depends on an earlier operation"
    return ServalError(message, "TIMELINE_NOT_FOUND", preview={"timeline": name, "timelineDependsOnEarlierOp": True})


def _timelines(proj):
    """{name: timeline}; of several with one name the first."""
    tree = {"found": ("GetTimelineByIndex", INDEX, {"name": "GetName", "timeline": SELF})}
    rows = [row["found"] for row in read(proj, {"all": ("GetTimelineCount", Numbered(tree))})["all"] or ()]
    return {row["name"]: row["timeline"] for row in reversed(rows) if row}


def get_timeline(s, name=None):
    """The named timeline or the current one, which in a dry run is the one that the earlier ops would have made current."""
    name = name or preview.current
    if preview.other_project or name is UNKNOWN_TIMELINE:
        raise _pending_timeline(name)
    if s.open.current is None:
        s.open.current = s.project.GetCurrentTimeline()
    current, known = s.open.current, s.open.timelines
    if not name:
        if current is None:
            raise ServalError("No current timeline open in project", "NO_TIMELINE")
        return current
    name = str(name)
    if name in known and safe(known[name].GetName) != name:
        known.clear()
    elif not known and current is not None:  # Often the wanted one, and found faster than by looking through all.
        known[safe(current.GetName)] = current
    if name not in known:
        known |= _timelines(s.project)
    if name in known:
        return known[name]
    if name in preview.created or UNKNOWN_TIMELINE in preview.created:
        raise _pending_timeline(name)
    raise ServalError(f"Timeline not found: {name!r}", "TIMELINE_NOT_FOUND")


def require_free_timeline_name(s, name):
    if earlier_ops({"exec", "load_project"}):
        return
    if name in preview.created or name in _timelines(s.project):
        raise bad(f"A timeline named {name!r} already exists", "Pick another name.")


def obj_key(obj):
    if obj is None:
        return None
    return safe(lambda: obj.GetUniqueId()) or safe(lambda: obj.GetName()) or id(obj)


@contextlib.contextmanager
def as_current_timeline(proj, tl):
    """For calls that always work on the current timeline, such as AppendToTimeline."""
    prev = safe(proj.GetCurrentTimeline)
    switched = prev is None or obj_key(tl) != obj_key(prev)
    if switched and not proj.SetCurrentTimeline(tl):
        raise ServalError(f"Failed to switch current timeline to {safe(tl.GetName)!r}", "TIMELINE_SWITCH_FAILED", retryable=True)
    try:
        yield
    finally:
        if switched and prev is not None:
            safe(lambda: proj.SetCurrentTimeline(prev))


def parse_fps(raw, default=24.0):
    fps = safe(lambda: float(str(raw).replace(" DF", "")), 0)
    return fps if fps > 0 else default


def or_project_settings(found, project, wanted):
    """The `found` settings of a timeline, with those of the project for the `wanted` ones that the timeline does not set itself."""
    found = found or {}
    if project is None or len(found) == len(wanted):
        return found
    return (read(project, {"settings": ("GetSettings", wanted)})["settings"] or {}) | found


def is_timecode_syntax(raw):
    return re.fullmatch(r"\d+[:;]\d+[:;]\d+[:;]\d+", raw.strip()) is not None


def tc_to_frames(tc, fps, *, drop_frame=False):
    text = tc.strip()
    if not is_timecode_syntax(text):
        raise bad(f"Invalid timecode {tc!r}; expected HH:MM:SS:FF")
    hours, minutes, seconds, frames = map(int, re.split("[:;]", text))
    nominal = round(fps) if fps > 0 else 24
    if minutes > 59 or seconds > 59 or frames >= nominal:
        limits = f"minutes and seconds go up to 59, and frames up to {nominal - 1} at {nominal} fps"
        raise bad(f"Timecode {tc!r} is out of range: {limits}")
    minutes += hours * 60
    total = (minutes * 60 + seconds) * nominal + frames
    if (drop_frame or ";" in text) and nominal in (30, 60):
        total -= nominal // 15 * (minutes - minutes // 10)
    return total


def tc_to_frames_or_none(tc, fps, *, drop_frame=False):
    return safe(lambda: tc_to_frames(tc, fps, drop_frame=drop_frame))


_CLOCK_SETTINGS = {"timelineFrameRate", "timelineDropFrameTimecode"}
CLOCK = {"settings": ("GetSettings", _CLOCK_SETTINGS), "startFrame": "GetStartFrame", "startTimecode": "GetStartTimecode"}


class Clock:
    """The frame rate of a timeline, and its timecodes as frames. `facts` is what `CLOCK` read of the timeline."""

    def __init__(self, tl, project=None, facts=None):
        facts = facts or read(tl, CLOCK)
        settings = or_project_settings(facts["settings"], project, _CLOCK_SETTINGS)
        self.fps = parse_fps(settings.get("timelineFrameRate"))
        self.drop_frame = str(settings.get("timelineDropFrameTimecode")) == "1"
        self.start, self._start_tc = int(facts["startFrame"] or 0), facts["startTimecode"]

    def frame(self, tc):
        drop_frame = self.drop_frame or ";" in tc
        frame = tc_to_frames(tc, self.fps, drop_frame=drop_frame)
        first = tc_to_frames_or_none(self._start_tc, self.fps, drop_frame=drop_frame)
        return frame if first is None else self.start + frame - first


def find_folder_by_path(mp, folder_path, *, create=False):
    folder = live(mp, "GetRootFolder")
    if folder is None:
        raise ServalError("Cannot access MediaPool root folder", "WORKFLOW_ERROR")
    names = [name for name in folder_path.split("/") if name]
    for name in names[1:] if names and names[0].lower() == "master" else names:
        subs = read(folder, {"subs": ("GetSubFolderList", {"name": "GetName", "folder": SELF})})["subs"] or []
        match = next((sub["folder"] for sub in subs if sub["name"] == name), None)
        if match is None and not create:
            raise ServalError(f"MediaPool folder not found: {folder_path!r} (missing {name!r})", "FOLDER_NOT_FOUND", need="folder")
        folder = match if match is not None else mp.AddSubFolder(folder, name)
        if folder is None:
            raise ServalError(f"Failed to create MediaPool folder {name!r} under {folder_path!r}", "WORKFLOW_ERROR")
    return folder


def track_label(track_type, track_index):
    return f"{track_type[0].upper()}{int(track_index)}"


def parse_track_label(label):
    found = re.fullmatch(r"([VAS])(\d+)", label.upper())
    return (_TRACK_LETTERS[found[1]], int(found[2])) if found else None


def read_timeline(tl, clip, track=None, facts=None, only=None):
    """What `facts` names of the timeline, and {(track type, number): what the methods in `track` say of it, with its `clips`}.

    `clip` has the tree for the clips of each track type to read. `only` limits this to some tracks, as far as they exist."""

    def listed(kind, number, start):
        return ("GetItemListInTrack", kind, number, Rows(clip[kind], range(start, start + _CHUNK)))

    def about(kind):
        return {key: (name, kind, INDEX) for key, name in (track or {}).items()} | {"clips": listed(kind, INDEX, 0)}

    wanted = {kind: ALL if only is None else sorted({at - 1 for other, at in only if other == kind and at > 0}) for kind in clip}
    wanted = {kind: positions for kind, positions in wanted.items() if positions}
    steps = {kind: ("GetTrackCount", kind, Numbered(about(kind), positions)) for kind, positions in wanted.items()}
    found = read(tl, (facts or {}) | steps)
    tracks = {}
    for kind, positions in wanted.items():
        for at, row in zip(positions, found.pop(kind) or ()):
            tracks[kind, at + 1] = row | {"clips": row["clips"] or []}
    start = _CHUNK
    while unfinished := [at for at, row in tracks.items() if len(row["clips"]) == start]:
        for at, rows in zip(unfinished, read(tl, {str(at): listed(*at, start) for at in unfinished}).values()):
            tracks[at]["clips"] += rows or []
        start += _CHUNK
    return found, tracks


def read_tracks(tl, tree, track_types=ALL_TRACK_TYPES, only=None):
    """{(track type, number): [what `tree` names, per clip]} of all tracks of these types, or of `only` some."""
    return {at: row["clips"] for at, row in read_timeline(tl, dict.fromkeys(track_types, tree), only=only)[1].items()}


def read_places(tl, trees):
    """{(track, position): what the tree given for this place names of the clip there}, as far as there is one."""
    found, places = {}, list(trees)
    for start in range(0, len(places), _CHUNK):
        groups = {}
        for track, at in sorted(places[start:start + _CHUNK]):
            groups.setdefault((track, id(trees[track, at])), []).append((track, at))
        steps = {
            str(i): ("GetItemListInTrack", *group[0][0], Rows(trees[group[0]], [at for _, at in group]))
            for i, group in enumerate(groups.values())
        }
        for group, rows in zip(groups.values(), read(tl, steps).values()):
            found |= zip(group, rows or ())
    return found


def _all_clips(tl, track_types, only):
    return [row["clip"] for rows in read_tracks(tl, {"clip": SELF}, track_types, only).values() for row in rows]


def clips_by_id(tl, ids, track_types=ALL_TRACK_TYPES, only=None):
    """{id: clip} of those that exist, in the order of the timeline.

    Resolve finds them itself, except on given tracks or in a version that cannot."""
    ids = list(dict.fromkeys(map(str, ids)))
    found = None
    if only is None and tuple(track_types) == ALL_TRACK_TYPES:
        found = safe(lambda: tl.GetItemsByUniqueIds(ids))
    if found is None:
        rows = read_tracks(tl, {"id": "GetUniqueId", "clip": SELF}, track_types, only).values()
        return {row["id"]: row["clip"] for track in rows for row in track if row["id"] in ids}
    clips = {uid: clip for uid, clip in zip(ids, found) if clip is not None}
    if len(clips) < 2:
        return clips

    def place(row):
        kind, number = values(row["track"]) or ("video", 0)
        return ALL_TRACK_TYPES.index(kind), number, row["start"] or 0

    rows = read(list(clips.values()), {"track": "GetTrackTypeAndIndex", "start": "GetStart"})
    places = dict(zip(clips, map(place, rows)))
    return {uid: clips[uid] for uid in sorted(clips, key=places.get)}


def _no_clip(message, target=None):
    return ServalError(message, "TARGET_NOT_FOUND", need=("clip", target))


def _found(items, otherwise):
    if not items:
        raise _no_clip(otherwise)
    return items


def _pick(items, index, what):
    at = safe(lambda: whole(index))
    if at is None:
        raise bad(f"Target 'index' must be an integer, got {index!r}")
    if not -len(items) <= at < len(items):
        raise _no_clip(what.format(f"{index} out of range") + f" (len={len(items)})")
    return [items[at]]


def _parse_selector(text):
    label, sep, index = text.partition(":")
    track = parse_track_label(label) if sep else None
    if track and re.fullmatch(r"-?\d+", index):
        return {"trackType": track[0], "trackIndex": track[1], "index": int(index)}
    return {"name": text}


def selects_by_name(target):
    if isinstance(target, str) and target not in ("playhead", "selected", "all"):
        target = _parse_selector(target)
    return isinstance(target, dict) and "name" in target


def _target_track(target):
    kind, number, label = target.get("trackType"), target.get("trackIndex"), target.get("track")
    if isinstance(label, str) and label:
        kind, number = parse_track_label(label) or (label.lower(), number)
    if kind and kind not in ALL_TRACK_TYPES:
        raise bad(f"Unsupported trackType {kind!r}", f"Use one of {', '.join(ALL_TRACK_TYPES)}.")
    if number is not None:
        number = safe(lambda: whole(number), 0)
        if not 0 < number < 2**31:
            raise bad(f"Invalid trackIndex {target.get('trackIndex', label)!r}", "Use a 1-based track number.")
    return kind, number


def select(tl, target, names):
    """The clips of a target: None or "playhead", "selected", "all", "V1:0", a name, or an object that narrows them down by
    track (or trackType and trackIndex), index, id, ids and name. `names` keeps the names that were read, for the next target."""
    if target is None or target == "playhead":
        require_known_playhead()
        clip = live(tl, "GetCurrentVideoItem")
        return _found([] if clip is None else [clip], "No video item at playhead")
    if target == "selected":
        return _found(values(live(tl, "GetSelectedClips")), "No timeline items selected")
    if target == "all":
        return _found(_all_clips(tl, ALL_TRACK_TYPES, None), "Timeline has no items")
    if isinstance(target, str):
        target = _parse_selector(target)
    if not isinstance(target, dict):
        raise bad(f"Unsupported target selector: {target!r}")

    kind, number = _target_track(target)
    kinds = (kind,) if kind else ALL_TRACK_TYPES
    track = [(kind, number)] if kind and number is not None else None
    index = target.get("index")
    if track and index is not None:
        exact = read_places(tl, {(track[0], index): {"clip": SELF}}) if type(index) is int and index >= 0 else {}
        return [row["clip"] for row in exact.values()] or _pick(
            _all_clips(tl, kinds, track), index, f"Clip index {{}} on {kind} {number}"
        )
    if "id" in target or "ids" in target:
        ids = [target["id"]] if "id" in target else target["ids"]
        if not isinstance(ids, list):
            raise bad(f"Target 'ids' must be a list, got {ids!r}", 'Pass a list, e.g. {"ids": ["v1-0"]}.')
        found = clips_by_id(tl, ids, kinds, track)
        missing = {str(uid) for uid in ids} - found.keys()
        if missing or not found:
            raise _no_clip(f"No timeline items with ids {sorted(missing)}", target)
        return list(found.values())
    if "name" in target:
        return _named(tl, str(target["name"]), index, kinds, track, names)
    if track:
        return _found(_all_clips(tl, kinds, track), f"No items on {kind} track {number}")
    raise bad(f"Incomplete target selector: {target!r}")


def _named(tl, name, index, track_types, only, names):
    if not name.strip():
        raise bad("Target name must not be blank", 'Pass a clip name, e.g. {"name": "A001"}.')
    where = safe(tl.GetUniqueId), track_types, tuple(only or ())
    known = names.get(where)
    if known is None:
        tracks = read_tracks(tl, {"name": "GetName"}, track_types, only)
        names[where] = {(track, at): row["name"] for track, rows in tracks.items() for at, row in enumerate(rows)}
    have = names[where]
    places = [place for place, text in have.items() if text == name]
    places = places or [place for place, text in have.items() if name.lower() in (text or "").lower()]
    rows = read_places(tl, dict.fromkeys(places, {"name": "GetName", "clip": SELF}))
    if known is not None and any(rows.get(place, {}).get("name") != have[place] for place in places):
        names.clear()  # Someone edited the timeline in the meantime.
        return _named(tl, name, index, track_types, only, names)
    matched = _found([rows[place]["clip"] for place in places if place in rows], f"No timeline item matching name={name!r}")
    return matched if index is None else _pick(matched, index, "Matched clip index {}")
