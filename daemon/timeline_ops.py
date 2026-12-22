import contextlib
import os
import re

from batch_preview import would_fail
from bridge import read
from errors import ServalError, bad
from item_ops import answer, are_texts, given, options, outcome
from media_pool import MediaPoolIndex, append_infos
from resolve_core import (
    abs_path,
    as_current_timeline,
    call,
    find_folder_by_path,
    get_project_manager,
    get_timeline,
    obj_key,
    require_free_timeline_name,
    safe,
    values,
)
from step import read_entries


def open_page(s):
    done = answer(s.resolve, "OpenPage", s["page"])
    return done | {"changed": done["ok"]}


def save_project(s):
    done = answer(get_project_manager(s.resolve), "SaveProject")
    return done | {"saved": done["ok"]}


def load_project(s):
    project = call(get_project_manager(s.resolve), "LoadProject", s["name"])
    if project is None:
        raise ServalError(f"Failed to load project {s['name']!r}", "PROJECT_NOT_FOUND")
    return {"project": safe(project.GetName)}


def set_timeline(s):
    tl = get_timeline(s, s["name"])
    if s.dry:
        return s.planned()
    return answer(s.project, "SetCurrentTimeline", tl) | {"timeline": safe(tl.GetName)}


def _made(s, owner, method, *args):
    tl = call(owner, method, *args)
    if tl is None:
        raise ServalError(f"{s['op']}: {method}{args!r} failed; a timeline of that name may already exist")
    return {"timeline": safe(tl.GetName)}


def create_timeline(s):
    if s.dry:
        require_free_timeline_name(s, s["name"])
        return s.planned()
    return _made(s, s.pool, "CreateEmptyTimeline", s["name"], *given(s, "timecode"))


def duplicate_timeline(s):
    return _made(s, s.timeline, "DuplicateTimeline", s["name"])


def import_timeline(s):
    folders = [find_folder_by_path(s.pool, path) for path in _texts(s, "sourceClipsFolders")]
    if s.dry:
        return s.planned()
    names = ("timelineName", "importSourceClips", "sourceClipsPath", "interlaceProcessing", "setProjectSettings")
    how = s.get("options", {}) | options(s, *names) | ({"sourceClipsFolders": folders} if folders else {})
    return _made(s, s.pool, "ImportTimelineFromFile", s["path"], *([how] if how else []))


def _texts(s, name):
    if isinstance(s.get(name), str):
        s[name] = [s[name]]
    if name in s and not (isinstance(s[name], list) and are_texts(s[name])):
        raise bad(f"{s['op']} {name!r} must be a non-empty string or list of strings")
    return s.get(name, [])


def create_bin(s):
    under = s.get("under")
    parent = s.pool.GetCurrentFolder() if under == "current" else find_folder_by_path(s.pool, str(under or ""))
    if s.dry:
        return s.planned()
    folder = call(s.pool, "AddSubFolder", parent, s["name"])
    if folder is None:
        raise ServalError(f"AddSubFolder({s['name']!r}) failed")
    selected = not s["select"] or bool(call(s.pool, "SetCurrentFolder", folder))
    return {"ok": selected, "folder": safe(folder.GetName)}


def import_media(s):
    entries = [s["paths"]] if isinstance(s.get("paths"), str) else s.get("paths")
    paths = [entry.get("FilePath") if isinstance(entry, dict) else entry for entry in entries] if isinstance(entries, list) else []
    if not are_texts(paths):
        raise bad(f"{s['op']} requires non-empty 'paths': file paths or {{FilePath, StartIndex, EndIndex}} objects")
    if s.dry:
        return s.planned()

    # Resolve returns [] for {"FilePath": p} without StartIndex and EndIndex, so a single file goes in as its path. Each sequence
    # needs a call of its own.
    files, sequences = [], []
    for entry, path in zip(entries, map(abs_path, paths)):
        if isinstance(entry, dict) and ("StartIndex" in entry or "EndIndex" in entry):
            sequences.append(entry | {"FilePath": path})
        else:
            files.append({"FilePath": path})
    imported, unclear = [], []
    for batch in ([files] if files else []) + [[entry] for entry in sequences]:
        got = values(call(s.pool, "ImportMedia", [file["FilePath"] for file in files] if batch is files else batch))
        imported += got
        if len(got) < len(batch):
            unclear += batch
    already, failed = _missing_from_import(s.pool, imported, unclear) if unclear else ([], [])
    return outcome(failed, imported=len(imported), names=[safe(clip.GetName) for clip in imported], alreadyInPool=already)


def _missing_from_import(pool, imported, entries):
    index = MediaPoolIndex(pool)
    new = {obj_key(clip) for clip in imported}
    already, failed = [], []
    for entry in entries:
        listed = _pool_path(entry)
        rows = index.by_path.get(listed) or index.by_path.get(os.path.realpath(listed))
        if not rows:
            failed.append({"path": entry["FilePath"], "error": "not imported"})
        elif new.isdisjoint(obj_key(row["clip"]) for row in rows):
            already.append(entry["FilePath"])
    return already, failed


def _pool_path(entry):
    """The File Path that the pool shows: a sequence `a.%04d.exr` from 1 to 50 is listed as `a.[0001-0050].exr`."""
    first, last = entry.get("StartIndex"), entry.get("EndIndex")
    if type(first) is not int or type(last) is not int:
        return entry["FilePath"]
    folder, name = os.path.split(entry["FilePath"])
    return os.path.join(folder, re.sub(r"%0?(\d*)d", lambda m: f"[{first:0{m[1] or 1}d}-{last:0{m[1] or 1}d}]", name, count=1))


def on_batch_timeline(s, tl=None):
    """For calls that use Resolve's current timeline: a person may have opened another one since the batch started."""
    tl = s.open.current if tl is None else tl
    return contextlib.nullcontext() if tl is None else as_current_timeline(s.project, tl)


def append_clips(s):
    found = append_infos(s.media_index, s["clips"])
    tl = get_timeline(s, str(s["timeline"])) if s.get("timeline") else s.open.current
    if s.dry:
        return s.planned([row["clip"] for row, _ in found])
    with on_batch_timeline(s, tl):
        added = values(call(s.pool, "AppendToTimeline", [info for _, info in found]))
    if tl is None:
        tl = safe(s.project.GetCurrentTimeline)
    return {
        "ok": len(added) >= len(found),
        "timeline": None if tl is None else safe(tl.GetName),
        "appended": len(added),
        "ids": [safe(clip.GetUniqueId) for clip in added],
    }


_TRACK_SETTERS = {"name": ("SetTrackName", "text"), "enabled": ("SetTrackEnable", "bool"), "locked": ("SetTrackLock", "bool")}


def _failures(entries, error):
    return [{"trackType": entry["trackType"], "trackIndex": entry["trackIndex"], "error": error} for entry in entries]


def _missing_tracks(s, entries):
    kinds = {entry["trackType"] for entry in entries}
    counts = read(s.timeline, {kind: ("GetTrackCount", kind) for kind in kinds})
    missing = [entry for entry in entries if not 1 <= entry["trackIndex"] <= (counts[entry["trackType"]] or 0)]
    return _failures(missing, "track not found")


def delete_track(s):
    if s.dry:
        return s.planned() | would_fail("track", _missing_tracks(s, [s]))
    return answer(s.timeline, "DeleteTrack", s["trackType"], s["trackIndex"])


def track_entries(s):
    what = s["op"].rpartition("_")[2]
    entries = s if "tracks" in s else {"op": s["op"], "tracks": [s]}
    if not isinstance(entries["tracks"], list) or not entries["tracks"]:
        raise bad(f"{s['op']} 'tracks' must be a non-empty list")
    return read_entries(entries, "tracks", f"trackType:text trackIndex:int {what}:{_TRACK_SETTERS[what][1]}")


def set_tracks(s):
    entries, what = track_entries(s), s["op"].rpartition("_")[2]
    if s.dry:
        need = "compound_track" if "compound" in s else "track"
        return s.planned() | would_fail(need, _missing_tracks(s, entries), s.get("compound"))
    setter = _TRACK_SETTERS[what][0]
    refused = [entry for entry in entries if not call(s.timeline, setter, entry["trackType"], entry["trackIndex"], entry[what])]
    failed = _failures(refused, "Resolve call returned False")
    return outcome(failed, None, updated=len(entries) - len(failed), total=len(entries))


def validate_dctl(s):
    error = call(s.resolve, "ValidateDCTL", s["source"])
    return ({"dryRun": True} if s.dry else {}) | {"valid": error is None, "error": error}


def add_render_job(s):
    only_current_timeline(s)
    if s.dry:
        return s.planned()
    with on_batch_timeline(s):
        job = call(s.project, "AddRenderJob")
    return {"ok": bool(job), "jobId": job}


def only_current_timeline(s):
    if "timeline" in s:
        fix = 'Run {"op": "set_timeline", "name": "..."} before it in the same batch.'
        raise bad(f"{s['op']} renders the current timeline and does not take 'timeline'", fix)


def start_render(s):
    _texts(s, "jobIds")
    if s.dry:
        return s.planned()
    done = answer(s.project, "StartRendering", *given(s, "jobIds"))
    return done | {"started": done["ok"]}


def stop_render(s):
    call(s.project, "StopRendering")
    return {"stopped": True}
