from __future__ import annotations

from typing import Any, Callable, Dict, List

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
    resolve_method,
    safe,
)


def tl_ok(fn: Callable[[Any, Dict[str, Any]], Any]) -> Callable[[Any, Dict[str, Any]], Dict[str, Any]]:
    return lambda resolve, spec: {"ok": bool(fn(get_timeline(resolve, spec.get("timeline")), spec))}


def proj_ok(fn: Callable[[Any, Dict[str, Any]], Any]) -> Callable[[Any, Dict[str, Any]], Dict[str, Any]]:
    return lambda resolve, spec: {"ok": bool(fn(get_project(resolve), spec))}


def op_save_project(resolve: Any, spec: Dict[str, Any]) -> Any:
    return {"saved": bool(get_project_manager(resolve).SaveProject())}


def op_load_project(resolve: Any, spec: Dict[str, Any]) -> Any:
    pm = get_project_manager(resolve)
    name = spec["name"]
    p = pm.LoadProject(name)
    if p is None:
        raise ServalError(f"Failed to load project {name!r}", code="PROJECT_NOT_FOUND")
    return {"project": safe(p.GetName)}


def op_set_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    tl = get_timeline(resolve, spec["name"], proj=proj)
    return {"ok": bool(proj.SetCurrentTimeline(tl)), "timeline": safe(tl.GetName)}


def op_create_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    name = spec["name"]
    tc = spec.get("timecode")
    tl = mp.CreateEmptyTimeline(name, tc) if tc else mp.CreateEmptyTimeline(name)
    if tl is None:
        raise ServalError(f"CreateEmptyTimeline({name!r}) failed (name may already exist)")
    return {"timeline": safe(tl.GetName)}


def op_duplicate_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    new_name = spec["name"]
    dup = tl.DuplicateTimeline(new_name)
    if dup is None:
        raise ServalError(f"DuplicateTimeline({new_name!r}) failed")
    return {"timeline": safe(dup.GetName)}


def op_import_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    file_path = abs_path(spec["path"])
    opts = dict(spec.get("options") or {})
    for k in ("timelineName", "importSourceClips", "sourceClipsPath", "interlaceProcessing", "setProjectSettings"):
        if spec.get(k) is not None:
            opts[k] = spec[k]
    if isinstance(spec.get("sourceClipsFolders"), list):
        opts["sourceClipsFolders"] = [
            find_folder_by_path(mp, str(fp), create=False)
            for fp in spec["sourceClipsFolders"]
        ]
    tl = mp.ImportTimelineFromFile(file_path, opts) if opts else mp.ImportTimelineFromFile(file_path)
    if tl is None:
        raise ServalError(f"ImportTimelineFromFile({file_path!r}) failed")
    return {"timeline": safe(tl.GetName)}


def op_import_media(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    paths = spec.get("paths")
    if isinstance(paths, str):
        paths = [paths]
    # Regular files must be passed as string paths (Resolve 21.2.1 silently returns [] for
    # dict entries like {"FilePath": p} without StartIndex/EndIndex sequence keys).
    if all(isinstance(p, dict) for p in paths):
        payload: List[Any] = [
            {**p, "FilePath": abs_path(p["FilePath"])}
            if "FilePath" in p else dict(p)
            for p in paths
        ]
    else:
        payload = [abs_path(p) for p in paths]
    items = iter_values(mp.ImportMedia(payload))
    return {"imported": len(items), "names": [safe(x.GetName) for x in items]}


def op_create_bin(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    name = spec["name"]
    parent = mp.GetCurrentFolder() if spec.get("under") == "current" else mp.GetRootFolder()
    folder = mp.AddSubFolder(parent, name)
    if folder is None:
        raise ServalError(f"AddSubFolder({name!r}) failed")
    if spec.get("select", True):
        mp.SetCurrentFolder(folder)
    return {"folder": safe(folder.GetName)}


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
            added = iter_values(mp.AppendToTimeline(clip_infos))
    else:
        target_tl = safe(proj.GetCurrentTimeline)
        added = iter_values(mp.AppendToTimeline(clip_infos))
    return {
        "timeline": safe(target_tl.GetName) if target_tl is not None else None,
        "appended": len(added),
        "ids": [safe(x.GetUniqueId) for x in added],
    }


def op_add_track(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    tt = str(spec.get("trackType", "video"))
    sub = spec.get("subType")
    return {"ok": bool(tl.AddTrack(tt, sub) if sub else tl.AddTrack(tt))}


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


def set_track_name(container: Any, tt: str, ti: int, entry: Dict[str, Any]) -> Any:
    return container.SetTrackName(tt, ti, str(entry["name"]))


def set_track_enabled(container: Any, tt: str, ti: int, entry: Dict[str, Any]) -> Any:
    return container.SetTrackEnable(tt, ti, bool(entry["enabled"]))


def set_track_locked(container: Any, tt: str, ti: int, entry: Dict[str, Any]) -> Any:
    return container.SetTrackLock(tt, ti, bool(entry["locked"]))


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
    ok = bool(proj.StartRendering(jids)) if jids else bool(proj.StartRendering())
    return {"started": ok}


def op_stop_render(resolve: Any, spec: Dict[str, Any]) -> Any:
    get_project(resolve).StopRendering()
    return {"stopped": True}
