from bridge import INDEX, NAMES, SELF, Numbered, Rows, read, values
from errors import ServalError, bad, lost
from media_pool import clip_props
from resolve_core import (
    ALL_TRACK_TYPES,
    CLOCK,
    Clock,
    get_timeline,
    parse_fps,
    parse_track_label,
    read_places,
    read_timeline,
    safe,
    tc_to_frames_or_none,
    track_label,
)

_LISTED = 40  # bins, and clips per bin, that `inspect --media` shows
_CLIP = NAMES | {
    "type": "GetType",
    "start": "GetStart",
    "end": "GetEnd",
    "duration": "GetDuration",
    "enabled": "GetClipEnabled",
    "color": "GetClipColor",
}
_RICH = {
    "props": ("GetProperties", {"CompositeMode", "Opacity"}),
    "fusionCount": "GetFusionCompCount",
    "linked": ("GetLinkedItems", {}),
}
_POOL_CLIP = {"id": "GetUniqueId", "clip": SELF}
_SOURCE = {"from": "GetSourceStartFrame", "to": "GetSourceEndFrame"}
_EDIT = _SOURCE | {
    "speed": ("GetSpeed", {"Percentage"}),
    "fades": ("GetFades", {"FadeIn", "FadeOut"}),
    "markers": "GetMarkers",
    "flags": "GetFlagList",
    "compound": ("GetCompoundClip", {"id": "GetUniqueId", "inner": SELF}),
}


def _overview(s, tree):
    project = {"name": "GetName", "rendering": "IsRenderingInProgress"} | tree
    found = read(s.resolve, {
        "product": "GetProductName",
        "version": "GetVersionString",
        "page": "GetCurrentPage",
        "manager": ("GetProjectManager", {"library": "GetCurrentProjectLibrary", "project": ("GetCurrentProject", project)}),
    })
    manager = found.pop("manager")
    if manager is None or found["version"] is None:
        raise lost("Resolve returned no ProjectManager or no version (handle may be stale or disconnected)")
    if manager["library"] is None:
        manager["library"] = safe(lambda: s.resolve.GetProjectManager().GetCurrentDatabase())
    return found | {"library": manager["library"]}, manager["project"]


def status(s):
    out, project = _overview(s, {"timeline": ("GetCurrentTimeline", {"name": "GetName", "timecode": "GetCurrentTimecode"})})
    timeline = (project or {}).get("timeline") or {}
    return {
        "connected": True,
        **out,
        "project": project and project["name"],
        "timeline": timeline.get("name"),
        "timecode": timeline.get("timecode"),
        "rendering": bool(project and project["rendering"]),
    }


def inspect(s):
    named = {"name": "GetName"} | ({"timeline": SELF} if s.get("timeline") else {})
    out, project = _overview(s, {
        "project": SELF,
        "count": "GetTimelineCount",
        "first": ("GetTimelineCount", Numbered({"found": ("GetTimelineByIndex", INDEX, named)}, range(50))),
        "here": ("GetCurrentTimeline", {"timeline": SELF}),
    })
    out |= {"project": None, "timeline": None}
    if project is None:
        return out
    first = [row["found"] for row in project["first"] or () if row["found"]]
    out["project"] = {
        "name": project["name"],
        "timelineCount": int(project["count"] or 0),
        "timelines": [row["name"] for row in first],
        "rendering": bool(project["rendering"]),
    }
    s.open.project, tl = project["project"], (project["here"] or {}).get("timeline")
    s.open.current = tl
    if s.get("timeline"):
        s.open.timelines = {row["name"]: row["timeline"] for row in reversed(first)}
        tl = get_timeline(s, str(s["timeline"]))
    if tl is not None:
        out["timeline"] = _Timeline().describe(s, tl)
    if s.get("media") and s.pool is not None:
        out |= _bins(s.pool)
    if s.get("render"):
        out["renderJobs"] = safe(s.project.GetRenderJobList) or []
    return out


_TRACK = {"name": "GetTrackName", "enabled": "GetIsTrackEnabled", "locked": "GetIsTrackLocked", "subType": "GetTrackSubType"}
_COUNTS = {f"{kind} tracks": ("GetTrackCount", kind) for kind in ALL_TRACK_TYPES}
_FACTS = CLOCK | _COUNTS | {
    "name": "GetName",
    "endFrame": "GetEndFrame",
    "timecode": "GetCurrentTimecode",
    "playheadItem": ("GetCurrentVideoItem", {"name": "GetName"}),
    "selected": ("GetSelectedClips", {"id": "GetUniqueId"}),
}
_COMPOUND = {"name": "GetName", "startFrame": "GetStartFrame", "endFrame": "GetEndFrame", "markers": "GetMarkers"}


class _Timeline:
    def __init__(self):
        self.compounds = {}
        self.spoken = {}

    def describe(self, s, tl):
        only = _labelled(s["tracks"]) if "tracks" in s else None
        clip = {"type": "GetType"} | ({"start": "GetStart", "end": "GetEnd"} if "window" in s or "range" in s else {})
        facts, tracks = read_timeline(tl, dict.fromkeys(ALL_TRACK_TYPES, clip), _TRACK, _FACTS, only)
        missing = [track_label(*track) for track in only or () if track not in tracks]
        if missing:
            raise ServalError(f"This timeline has no track {', '.join(missing)}", "TARGET_NOT_FOUND")
        clock = Clock(tl, s.project, facts=facts)
        playhead = safe(lambda: clock.frame(facts["timecode"]))
        window = float("inf") if playhead is None or "window" not in s else int(float(s["window"]) * clock.fps)
        near = (playhead or 0) - window
        after, last = _range(s.get("range", ".."), clock)
        self.first, self.last = max(near, after), min((playhead or 0) + window, last)

        def visible(row):
            start, end = row.get("start"), row.get("end")
            return None in (start, end) or (near <= end and after < end and start <= self.last)

        places, limit = _places(tracks, visible), 0 if s.get("all_clips") else int(s.get("max_clips", 80))
        shown = dict(list(places.items())[:limit or None])
        out = {
            **{key: facts[key] for key in ("name", "startFrame", "endFrame", "timecode")},
            "playheadFrame": playhead,
            "fps": clock.fps,
            "tracks": {kind: int(facts[key] or 0) for kind, key in zip(ALL_TRACK_TYPES, _COUNTS)},
            "trackDetails": _track_details(tracks),
            "totalClips": sum(len(row["clips"]) for row in tracks.values()),
            "clips": self._clips(tl, shown, s),
            "clipsTruncated": len(shown) < len(places),
            "playheadItem": facts["playheadItem"] and facts["playheadItem"]["name"],
            "selectedIds": [row["id"] for row in facts["selected"] or []],
        }
        if self.compounds:
            out["compounds"] = self.compounds
        if s.get("markers"):
            out["markers"] = safe(tl.GetMarkers) or {}
        return out

    def _clips(self, tl, places, flags):
        def asked(flag, steps):
            return steps if flags.get(flag) else {}

        media = asked("rich", {"props": ("GetClipProperty", {"Type"})}) | asked("include_transcript", _POOL_CLIP)
        tree = _CLIP | asked("rich", _RICH) | asked("edit", _EDIT) | asked("include_transcript", _SOURCE)
        tree |= {"media": ("GetMediaPoolItem", media)} if media else {}
        transition = _CLIP | {"props": ("GetProperties", {"TransitionType", "TransitionCategory"})}
        known = next(iter(places.values()), ())
        tree, transition = ({key: step for key, step in steps.items() if key not in known} for steps in (tree, transition))
        rows = read_places(tl, {place: transition if row["type"] == "transition" else tree for place, row in places.items()})
        return [self._clip(*place, row | rows[place], flags) for place, row in places.items() if place in rows]

    def _clip(self, track, at, row, flags):
        out = {"index": at, **{key: row[key] for key in _CLIP}, "color": row["color"] or ""}
        out |= {"track": track_label(*track), "trackType": track[0], "trackIndex": track[1]}
        props, media = row.get("props") or {}, row.get("media")
        if row["type"] == "transition":
            return out | {"transitionType": props.get("TransitionType"), "transitionCategory": props.get("TransitionCategory")}
        if flags.get("rich"):
            out |= {
                "mpiType": (media["props"] or {}).get("Type") if media else "",
                "compositeMode": props.get("CompositeMode", False),
                "opacity": props.get("Opacity", False),
                "fusionCount": int(row["fusionCount"] or 0),
                "linkedCount": len(row["linked"] or []),
            }
        if flags.get("edit"):
            out |= self._edit_fields(row)
        words = self._transcript(row, media) if flags.get("include_transcript") else None
        return out | ({"transcript": words} if words else {})

    def _edit_fields(self, row):
        speed, fades = (row["speed"] or {}).get("Percentage"), row["fades"] or {}
        out = {
            "src": [row["from"], row["to"]] if None not in (row["from"], row["to"]) else None,
            "fadeIn": fades.get("FadeIn"),
            "fadeOut": fades.get("FadeOut"),
            "markers": _marker_list(row["markers"]),
            "flags": values(row["flags"]),
        }
        out = {key: val for key, val in out.items() if val} | ({} if speed in (None, 100) else {"speed": speed})
        if row["compound"]:
            out["compoundId"] = row["compound"]["id"]
            if out["compoundId"] not in self.compounds:
                self.compounds[out["compoundId"]] = {}  # A compound clip inside it may be the same one.
                self.compounds[out["compoundId"]] = self._compound(row["compound"]["inner"])
        return out

    def _compound(self, inner):
        about, tracks = read_timeline(inner, dict.fromkeys(ALL_TRACK_TYPES, {"type": "GetType"}), _TRACK, _COMPOUND)
        clips, markers = self._clips(inner, _places(tracks), {"edit": True}), _marker_list(about.pop("markers"))
        return about | {"trackDetails": _track_details(tracks), "clips": clips} | ({"markers": markers} if markers else {})

    def _transcript(self, row, media):
        start, end, first, last = row["start"], row["end"], row["from"], row["to"]
        if media is None or None in (start, end, first, last) or first == last:
            return []
        if media["id"] not in self.spoken:
            self.spoken[media["id"]] = safe(lambda: _spoken(media["clip"]), [])
        scale = (end - start) / (last - first)
        lowest, highest = max(start, self.first), min(end, self.last)
        out = []
        for speaker, words in self.spoken[media["id"]] if lowest <= highest else ():
            heard = []
            for begin, finish, text in words:
                begin, finish = sorted(start + (frame - first) * scale for frame in (begin, finish))
                if finish > lowest and begin < highest:
                    heard.append((begin, text))
            if heard:
                shown_from = max(int(start), round(min(begin for begin, _ in heard)))
                out.append([shown_from, " ".join(text for _, text in heard)] + ([speaker] if speaker else []))
        return out


def _spoken(clip):
    segments = safe(lambda: clip.GetTranscription()["segments"])
    props = clip_props(clip) if segments else {}
    fps = parse_fps(props.get("FPS"), 0.0)
    source = tc_to_frames_or_none(props.get("Start TC"), fps) if fps else None
    out = []
    for segment in segments if source is not None else ():
        words = []
        for entry in segment.get("words") or [segment]:
            begin, finish = (tc_to_frames_or_none(entry.get(key), fps) for key in ("start", "end"))
            text = " ".join((entry.get("text") or "").replace("(...)", " ").split())
            if text and None not in (begin, finish):
                words.append((begin - source, finish - source, text))
        out.append((segment.get("speaker"), words))
    return out


def _labelled(labels):
    tracks = [parse_track_label(label.strip()) for label in str(labels).split(",") if label.strip()]
    if not tracks or None in tracks:
        raise bad(f"--tracks {labels!r} must list labels like V1,A2", "Use labels like V1, A2 or S1." if tracks else None)
    return tracks


def _range(raw, clock):
    first, dots, last = str(raw).partition("..")
    if not dots:
        raise bad(f"Invalid --range {raw!r}", "Use a..b with frames or timecodes, e.g. 86400..86520 or 01:00:00:00..01:00:05:00.")
    span = [float("-inf"), float("inf")]
    for i, text in enumerate((first.strip(), last.strip())):
        if text:
            span[i] = int(text) if text.lstrip("-").isdigit() else clock.frame(text)
    if span[0] > span[1]:
        raise bad(f"--range {raw!r} starts after its end")
    return span


def _places(tracks, visible=lambda row: True):
    return {(track, at): clip for track, row in tracks.items() for at, clip in enumerate(row["clips"]) if visible(clip)}


def _track_details(tracks):
    details = {kind: [] for kind in ALL_TRACK_TYPES}
    for (kind, number), row in tracks.items():
        transitions = sum(clip["type"] == "transition" for clip in row["clips"])
        details[kind].append({
            "index": number,
            "track": track_label(kind, number),
            **{key: row[key] for key in _TRACK if key != "subType" or kind == "audio"},
            "clips": len(row["clips"]) - transitions,
            "transitions": transitions,
        })
    return details


def _marker_list(markers):
    return [
        {"frame": float(frame) if "." in frame else int(frame), **{key: val for key, val in info.items() if val not in ("", None)}}
        for frame, info in sorted((markers or {}).items(), key=lambda pair: float(pair[0]))
    ]


def _bins(pool):
    tree = {"name": "GetName", "bin": SELF}
    tree["bins"] = ("GetSubFolderList", tree)

    def flat(folder, path):
        yield path, folder["bin"]
        for sub in folder["bins"] or ():
            yield from flat(sub, f"{path}/{sub['name'] or '?'}")

    root = read(pool, {"root": ("GetRootFolder", tree)})["root"]
    found = list(flat(root, "Master")) if root else []
    clip = NAMES | {"props": ("GetClipProperty", {"Type", "Duration", "FPS"})}
    rows = read([folder for _, folder in found[:_LISTED]], {
        "all": ("GetClipList", {}),
        "clips": ("GetClipList", Rows(clip, range(_LISTED))),
    })
    bins = []
    for (path, _), row in zip(found, rows):
        clips = []
        for entry in row["clips"] or ():
            props = entry.pop("props") or {}
            clips.append(entry | {"type": props.get("Type"), "duration": props.get("Duration"), "fps": props.get("FPS")})
        bins.append({"path": path, "clipCount": len(row["all"] or ()), "clips": clips})
    return {"mediaPool": bins} | ({"mediaPoolTruncated": True} if len(found) > _LISTED else {})
