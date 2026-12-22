from __future__ import annotations

import os
import re
from typing import Any, Callable, Dict, List, Tuple

from item_ops import optional
from media_pool import MediaPoolIndex, append_info
from resolve_core import (
    ServalError,
    abs_path,
    as_current_timeline,
    find_folder_by_path,
    get_project,
    get_project_manager,
    get_timeline,
    iter_values,
    obj_key,
    resolve_method,
    safe,
    track_count,
)


CallArgs = Callable[[Dict[str, Any]], Tuple[Any, ...]]


def tl_ok(method: str, args: CallArgs = lambda spec: ()) -> Callable[[Any, Dict[str, Any]], Dict[str, Any]]:
    return lambda resolve, spec: {"ok": bool(resolve_method(get_timeline(resolve, spec.get("timeline")), method)(*args(spec)))}


def proj_ok(method: str, args: CallArgs) -> Callable[[Any, Dict[str, Any]], Dict[str, Any]]:
    return lambda resolve, spec: {"ok": bool(resolve_method(get_project(resolve), method)(*args(spec)))}


def op_open_page(resolve: Any, spec: Dict[str, Any]) -> Any:
    changed = bool(resolve_method(resolve, "OpenPage")(spec["page"]))
    return {"ok": changed, "changed": changed}


def op_save_project(resolve: Any, spec: Dict[str, Any]) -> Any:
    saved = bool(resolve_method(get_project_manager(resolve), "SaveProject")())
    return {"ok": saved, "saved": saved}


def op_load_project(resolve: Any, spec: Dict[str, Any]) -> Any:
    pm = get_project_manager(resolve)
    name = spec["name"]
    p = resolve_method(pm, "LoadProject")(name)
    if p is None:
        raise ServalError(f"Failed to load project {name!r}", code="PROJECT_NOT_FOUND")
    return {"project": safe(p.GetName)}


def op_set_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    tl = get_timeline(resolve, spec["name"], proj=proj)
    return {"ok": bool(resolve_method(proj, "SetCurrentTimeline")(tl)), "timeline": safe(tl.GetName)}


def op_create_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    name = spec["name"]
    tc = spec.get("timecode")
    tl = resolve_method(mp, "CreateEmptyTimeline")(name, *([tc] if tc else []))
    if tl is None:
        raise ServalError(f"CreateEmptyTimeline({name!r}) failed (name may already exist)")
    return {"timeline": safe(tl.GetName)}


def op_duplicate_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    new_name = spec["name"]
    dup = resolve_method(tl, "DuplicateTimeline")(new_name)
    if dup is None:
        raise ServalError(f"DuplicateTimeline({new_name!r}) failed")
    return {"timeline": safe(dup.GetName)}


def source_folders(mp: Any, spec: Dict[str, Any]) -> List[Any]:
    folders = spec.get("sourceClipsFolders") or []
    return [find_folder_by_path(mp, str(fp), create=False) for fp in ([folders] if isinstance(folders, str) else folders)]


def op_import_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    file_path = abs_path(spec["path"])
    opts = dict(spec.get("options") or {})
    for k in ("timelineName", "importSourceClips", "sourceClipsPath", "interlaceProcessing", "setProjectSettings"):
        if spec.get(k) is not None:
            opts[k] = spec[k]
    if spec.get("sourceClipsFolders") is not None:
        opts["sourceClipsFolders"] = source_folders(mp, spec)
    tl = resolve_method(mp, "ImportTimelineFromFile")(file_path, *([opts] if opts else []))
    if tl is None:
        raise ServalError(f"ImportTimelineFromFile({file_path!r}) failed")
    return {"timeline": safe(tl.GetName)}


def _pool_path(entry: Any) -> str:
    """The File Path the media pool shows: a sequence `a.%04d.exr` from 1 to 50 is listed as `a.[0001-0050].exr`."""
    if isinstance(entry, str):
        return entry
    path, first, last = entry["FilePath"], entry.get("StartIndex"), entry.get("EndIndex")
    if type(first) is not int or type(last) is not int:
        return path
    return re.sub(r"%0?(\d*)d", lambda m: f"[{first:0{m[1] or 1}d}-{last:0{m[1] or 1}d}]", path, count=1)


def op_import_media(resolve: Any, spec: Dict[str, Any]) -> Any:
    mp = get_project(resolve).GetMediaPool()
    paths = spec["paths"]
    # Resolve 21.2.1 silently returns [] for {"FilePath": p} without StartIndex/EndIndex,
    # so regular files go in as string paths, and each sequence gets a call of its own.
    files: List[Any] = []
    sequences: List[Any] = []
    for entry in [paths] if isinstance(paths, str) else paths:
        if isinstance(entry, str):
            files.append(abs_path(entry))
        elif "StartIndex" in entry or "EndIndex" in entry:
            sequences.append([{**entry, "FilePath": abs_path(entry["FilePath"])}])
        else:
            files.append(abs_path(entry["FilePath"]))
    items: List[Any] = []
    short: List[Any] = []
    for payload in filter(None, [files, *sequences]):
        got = iter_values(resolve_method(mp, "ImportMedia")(payload))
        items += got
        if len(got) < len(payload):
            short += payload
    failed: List[Dict[str, Any]] = []
    already: List[str] = []
    if short:
        index = MediaPoolIndex(mp)
        imported = {obj_key(x) for x in items}
        for entry in short:
            path = entry if isinstance(entry, str) else entry["FilePath"]
            listed = _pool_path(entry)
            clips = index.by_path.get(listed) or index.by_path.get(os.path.realpath(listed))
            if not clips:
                failed.append({"path": path, "error": "not imported"})
            elif imported.isdisjoint(map(obj_key, clips)):
                already.append(path)
    return {
        "ok": not failed,
        "imported": len(items),
        "names": [safe(x.GetName) for x in items],
        "alreadyInPool": already,
        "failedCount": len(failed),
        "failed": failed[:50],
    }


def bin_parent(mp: Any, spec: Dict[str, Any]) -> Any:
    under = spec.get("under")
    return mp.GetCurrentFolder() if under == "current" else find_folder_by_path(mp, str(under or ""), create=False)


def op_create_bin(resolve: Any, spec: Dict[str, Any]) -> Any:
    mp = get_project(resolve).GetMediaPool()
    name = spec["name"]
    folder = resolve_method(mp, "AddSubFolder")(bin_parent(mp, spec), name)
    if folder is None:
        raise ServalError(f"AddSubFolder({name!r}) failed")
    selected = not optional(spec, "select", True) or bool(resolve_method(mp, "SetCurrentFolder")(folder))
    return {"ok": selected, "folder": safe(folder.GetName)}


def op_append_clips(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    mp_index = MediaPoolIndex(mp)
    clip_infos = []
    for entry in spec["clips"]:
        if isinstance(entry, str):
            entry = {"name": entry}
        clip_infos.append(append_info(mp_index.find_entry(entry), entry))

    target_tl_name = spec.get("timeline")
    if target_tl_name:
        target_tl = get_timeline(resolve, str(target_tl_name), proj=proj)
        with as_current_timeline(proj, target_tl):
            added = iter_values(resolve_method(mp, "AppendToTimeline")(clip_infos))
    else:
        target_tl = safe(proj.GetCurrentTimeline)
        added = iter_values(resolve_method(mp, "AppendToTimeline")(clip_infos))
    return {
        "ok": len(added) >= len(clip_infos),
        "timeline": safe(target_tl.GetName) if target_tl is not None else None,
        "appended": len(added),
        "ids": [safe(x.GetUniqueId) for x in added],
    }


def op_add_track(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    tt = str(optional(spec, "trackType", "video"))
    sub = spec.get("subType")
    return {"ok": bool(resolve_method(tl, "AddTrack")(tt, *([sub] if sub else [])))}


TrackApply = Callable[[Any, str, int, Dict[str, Any]], Any]


def apply_tracks(container: Any, spec: Dict[str, Any], apply: TrackApply) -> Dict[str, Any]:
    entries = spec.get("tracks") or [spec]
    updated = 0
    failed_entries: List[Dict[str, Any]] = []
    for entry in entries:
        tt = entry["trackType"]
        ti = entry["trackIndex"]
        if bool(apply(container, tt, ti, entry)):
            updated += 1
        else:
            failed_entries.append({"trackType": tt, "trackIndex": ti, "error": "Resolve call returned False"})
    return {
        "ok": len(failed_entries) == 0,
        "updated": updated,
        "total": len(entries),
        "failedCount": len(failed_entries),
        "failed": failed_entries,
    }


def track_op(apply: TrackApply) -> Callable[[Any, Dict[str, Any]], Any]:
    return lambda resolve, spec: apply_tracks(get_timeline(resolve, spec.get("timeline")), spec, apply)


def missing_tracks(container: Any, spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        {"trackType": entry["trackType"], "trackIndex": entry["trackIndex"], "error": "track not found"}
        for entry in spec.get("tracks") or [spec]
        if not 1 <= entry["trackIndex"] <= track_count(container, entry["trackType"])
    ]


def set_track_name(container: Any, tt: str, ti: int, entry: Dict[str, Any]) -> Any:
    return resolve_method(container, "SetTrackName")(tt, ti, str(entry["name"]))


def set_track_enabled(container: Any, tt: str, ti: int, entry: Dict[str, Any]) -> Any:
    return resolve_method(container, "SetTrackEnable")(tt, ti, bool(entry["enabled"]))


def set_track_locked(container: Any, tt: str, ti: int, entry: Dict[str, Any]) -> Any:
    return resolve_method(container, "SetTrackLock")(tt, ti, bool(entry["locked"]))


def insert_op(method: str, takes_name: bool = True) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        fn = resolve_method(get_timeline(resolve, spec.get("timeline")), method)
        it = fn(spec["name"]) if takes_name else fn()
        return {"ok": it is not None, "id": safe(it.GetUniqueId) if it else None}

    return run


def op_validate_dctl(resolve: Any, spec: Dict[str, Any]) -> Any:
    err = resolve_method(resolve, "ValidateDCTL")(spec["source"])
    return {"valid": err is None, "error": err}


def op_start_render(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    jids = spec.get("jobIds")
    if isinstance(jids, str):
        jids = [jids]
    started = bool(resolve_method(proj, "StartRendering")(*([] if jids is None else [jids])))
    return {"ok": started, "started": started}


def op_add_render_job(resolve: Any, spec: Dict[str, Any]) -> Any:
    job_id = resolve_method(get_project(resolve), "AddRenderJob")()
    return {"ok": bool(job_id), "jobId": job_id}


def op_stop_render(resolve: Any, spec: Dict[str, Any]) -> Any:
    resolve_method(get_project(resolve), "StopRendering")()
    return {"stopped": True}
