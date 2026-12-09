from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, Optional

from media_pool import append_info, iter_clips
from resolve_core import (
    ServalError,
    StaleHandleError,
    as_current_timeline,
    find_folder_by_path,
    get_project,
    get_timeline,
    iter_values,
    safe,
)


def _find_media_pool_items(mp: Any, names: Optional[List[str]] = None, ids: Optional[List[str]] = None) -> List[Any]:
    wanted_names = set(names or [])
    wanted_ids = set(ids or [])
    return [
        clip
        for clip in iter_clips(mp.GetRootFolder())
        if (wanted_names and safe(clip.GetName) in wanted_names) or (wanted_ids and safe(clip.GetUniqueId) in wanted_ids)
    ]


def op_open_page(resolve: Any, spec: Dict[str, Any]) -> Any:
    return {"changed": bool(resolve.OpenPage(str(spec["page"])))}


def op_save_project(resolve: Any, spec: Dict[str, Any]) -> Any:
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("ProjectManager unavailable")
    return {"saved": bool(pm.SaveProject())}


def op_load_project(resolve: Any, spec: Dict[str, Any]) -> Any:
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("ProjectManager unavailable")
    name = spec["name"]
    p = pm.LoadProject(name)
    if p is None:
        raise ServalError(f"Failed to load project {name!r}", code="PROJECT_NOT_FOUND")
    return {"project": safe(p.GetName)}


def op_set_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    tl = get_timeline(resolve, spec["name"])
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


def op_set_timecode(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    return {"ok": bool(tl.SetCurrentTimecode(spec["tc"]))}


def op_import_timeline(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    mp = proj.GetMediaPool()
    file_path = os.path.abspath(os.path.expanduser(spec["path"]))
    opts = dict(spec.get("options") or {})
    for k in ("timelineName", "importSourceClips", "sourceClipsPath", "interlaceProcessing", "setProjectSettings"):
        if k in spec and spec[k] is not None:
            opts[k] = spec[k]
    if "sourceClipsFolders" in spec and isinstance(spec["sourceClipsFolders"], list):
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
            {**p, "FilePath": os.path.abspath(os.path.expanduser(str(p["FilePath"])))}
            if "FilePath" in p else dict(p)
            for p in paths
        ]
    else:
        payload = [os.path.abspath(os.path.expanduser(str(p))) for p in paths]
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
    clip_infos = []
    for entry in spec["clips"]:
        if isinstance(entry, str):
            entry = {"name": entry}
        matches = _find_media_pool_items(
            mp,
            names=[entry["name"]] if entry.get("name") else None,
            ids=[entry["id"]] if entry.get("id") else None,
        )
        if not matches:
            raise ServalError(f"MediaPoolItem not found: {entry!r}", code="TARGET_NOT_FOUND")
        clip_infos.append(append_info(matches[0], entry))

    target_tl_name = spec.get("timeline")
    if target_tl_name:
        target_tl = get_timeline(resolve, str(target_tl_name))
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
    ok = tl.AddTrack(tt, sub) if sub else tl.AddTrack(tt)
    return {"ok": bool(ok)}


def op_delete_track(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    return {"ok": bool(tl.DeleteTrack(spec["trackType"], spec["trackIndex"]))}


def track_op(apply: Callable[[Any, str, int, Dict[str, Any]], Any]) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        tl = get_timeline(resolve, spec.get("timeline"))
        entries = spec.get("tracks") or [spec]
        updated = 0
        failed_entries: List[Dict[str, Any]] = []
        for entry in entries:
            tt = entry["trackType"]
            ti = entry["trackIndex"]
            if bool(apply(tl, tt, ti, entry)):
                updated += 1
            else:
                failed_entries.append({"trackType": tt, "trackIndex": ti})
        out: Dict[str, Any] = {"ok": len(failed_entries) == 0, "updated": updated, "total": len(entries)}
        if failed_entries:
            out["failed"] = failed_entries
        return out

    return run


def insert_op(method: str) -> Callable[[Any, Dict[str, Any]], Any]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        it = getattr(get_timeline(resolve, spec.get("timeline")), method)(spec["name"])
        return {"ok": it is not None, "id": safe(it.GetUniqueId) if it else None}

    return run


def op_delete_gaps(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    return {"ok": bool(tl.DeleteGaps())}


def op_detect_scene_cuts(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    return {"started": bool(tl.DetectSceneCuts())}


def op_create_subtitles(resolve: Any, spec: Dict[str, Any]) -> Any:
    tl = get_timeline(resolve, spec.get("timeline"))
    opts = spec.get("options")
    return {"started": bool(tl.CreateSubtitlesFromAudio(opts) if opts else tl.CreateSubtitlesFromAudio())}


def op_validate_dctl(resolve: Any, spec: Dict[str, Any]) -> Any:
    err = resolve.ValidateDCTL(spec["source"])
    return {"valid": err is None, "error": err}


def preview_validate_dctl(resolve: Any, spec: Dict[str, Any]) -> Any:
    return {"dryRun": True, **op_validate_dctl(resolve, spec)}


def op_load_render_preset(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    return {"ok": bool(proj.LoadRenderPreset(spec["name"]))}


def op_set_render_settings(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    return {"ok": bool(proj.SetRenderSettings(dict(spec["settings"])))}


def op_add_render_job(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    jid = proj.AddRenderJob()
    return {"jobId": jid}


def op_start_render(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    jids = spec.get("jobIds")
    if isinstance(jids, str):
        jids = [jids]
    ok = bool(proj.StartRendering(jids)) if jids else bool(proj.StartRendering())
    return {"started": ok}


def op_stop_render(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    proj.StopRendering()
    return {"stopped": True}
