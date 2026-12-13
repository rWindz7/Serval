from __future__ import annotations

import difflib
from typing import Any, Dict, List

from item_ops import apply_to_items
from media_pool import MediaPoolIndex
from resolve_core import (
    ServalError,
    abs_path,
    get_project,
    get_timeline,
    iter_values,
    obj_key,
    require,
    resolve_method,
    resolve_target_items,
    safe,
)

PROJECT_JOB_GETTERS = {
    "sceneCuts": "GetDetectSceneCutsStatus",
    "subtitles": "GetCreateSubtitlesFromAudioStatus",
    "transcription": "GetTranscribeAudioStatus",
    "quickExport": "GetRenderWithQuickExportStatus",
    "smartReframe": "GetSmartReframeStatus",
    "slateAnalysis": "GetAnalyzeForSlateStatus",
}

_QUICK_EXPORT_FAILED = {"Render Failed", "Render Cancelled", "Upload Failed", "Upload Cancelled", "Unexpected"}
UNKNOWN_TIMELINE: Any = object()


def _status(owner: Any, getter: str, *args: Any) -> Any:
    try:
        return resolve_method(owner, getter)(*args)
    except ServalError as exc:
        return {"error": exc.to_dict()}


def job_status(proj: Any, job: str) -> Any:
    return _status(proj, PROJECT_JOB_GETTERS[job])


def cmd_jobs(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    proj = get_project(resolve)
    out: Dict[str, Any] = {job: job_status(proj, job) for job in PROJECT_JOB_GETTERS}
    storage = safe(lambda: resolve.GetMediaStorage())
    out["clone"] = _status(storage, "GetCloneStatus") if storage is not None else None
    out["render"] = {
        str(job["JobId"]): _status(proj, "GetRenderJobStatus", job["JobId"])
        for job in iter_values(safe(proj.GetRenderJobList))
        if isinstance(job, dict) and job.get("JobId")
    }
    return out


def op_detect_scene_cuts(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    tl = get_timeline(resolve, spec.get("timeline"), proj=proj)
    started = bool(resolve_method(tl, "DetectSceneCuts")())
    return {"started": started, "status": job_status(proj, "sceneCuts")}


def op_create_subtitles(resolve: Any, spec: Dict[str, Any]) -> Any:
    proj = get_project(resolve)
    tl = get_timeline(resolve, spec.get("timeline"), proj=proj)
    opts = spec.get("options")
    fn = resolve_method(tl, "CreateSubtitlesFromAudio")
    started = bool(fn(opts) if opts else fn())
    return {"started": started, "status": job_status(proj, "subtitles")}


def check_media_target(op: str, spec: Dict[str, Any]) -> None:
    media = spec.get("media")
    if media is None:
        return
    if spec.get("target") is not None:
        raise ServalError(f"{op} takes either 'media' or 'target', not both", code="INVALID_PARAMS")
    if not isinstance(media, list) or not media or not all(isinstance(m, (str, dict)) and m for m in media):
        raise ServalError(
            f"{op} 'media' must be a non-empty list of clip names or {{mediaId|mediaName|mediaPath}} objects",
            code="INVALID_PARAMS",
        )


def media_items(resolve: Any, spec: Dict[str, Any]) -> List[Any]:
    if spec.get("media") is not None:
        index = MediaPoolIndex(get_project(resolve).GetMediaPool())
        return list({obj_key(mpi): mpi for mpi in (index.find_entry(ref) for ref in spec["media"])}.values())
    items = resolve_target_items(get_timeline(resolve, spec.get("timeline")), spec.get("target"))
    mpis = {obj_key(mpi): mpi for mpi in (safe(it.GetMediaPoolItem) for it in items) if mpi is not None}
    if not mpis:
        raise ServalError("Target timeline items have no media pool clips", code="TARGET_NOT_FOUND")
    return list(mpis.values())


def check_transcribe(op: str, spec: Dict[str, Any]) -> None:
    check_media_target(op, spec)
    if spec.get("speakerDetection") is not None:
        require(spec, "speakerDetection", bool, fix="Pass JSON true or false for 'speakerDetection'.")


def op_transcribe(resolve: Any, spec: Dict[str, Any]) -> Any:
    speaker = require(spec, "speakerDetection", bool, fix="Pass JSON true or false for 'speakerDetection'.") if spec.get("speakerDetection") is not None else None
    args = (speaker,) if speaker is not None else ()
    res = apply_to_items(media_items(resolve, spec), lambda mpi: resolve_method(mpi, "TranscribeAudio")(*args))
    res["status"] = job_status(get_project(resolve), "transcription")
    return res


def op_clear_transcription(resolve: Any, spec: Dict[str, Any]) -> Any:
    return apply_to_items(media_items(resolve, spec), lambda mpi: resolve_method(mpi, "ClearTranscription")())


def check_get_transcription(op: str, spec: Dict[str, Any]) -> None:
    check_media_target(op, spec)
    if spec.get("useNestedClipTranscription") is not None:
        require(
            spec,
            "useNestedClipTranscription",
            bool,
            fix="Pass JSON true or false for 'useNestedClipTranscription'.",
        )


def op_get_transcription(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    use_nested = (
        require(
            spec,
            "useNestedClipTranscription",
            bool,
            fix="Pass JSON true or false for 'useNestedClipTranscription'.",
        )
        if spec.get("useNestedClipTranscription") is not None
        else False
    )
    items: List[Dict[str, Any]] = []
    for mpi in media_items(resolve, spec):
        fn = resolve_method(mpi, "GetTranscription")
        data = fn(True) if use_nested else fn()
        items.append({"id": safe(mpi.GetUniqueId), "name": safe(mpi.GetName), "transcription": data})
    return {"items": items}


def _quick_export_request(resolve: Any, spec: Dict[str, Any], *, resolve_timeline: bool = True) -> Dict[str, Any]:
    proj = get_project(resolve)
    preset = spec["preset"]
    presets = [str(p) for p in iter_values(resolve_method(proj, "GetQuickExportRenderPresets")())]
    if preset not in presets:
        suggestions = difflib.get_close_matches(preset, presets, n=3, cutoff=0.4)
        raise ServalError(
            f"Unknown Quick Export preset {preset!r}",
            code="INVALID_PARAMS",
            fix=f"Did you mean: {', '.join(suggestions)}?" if suggestions else "Use one of the names in details.presets.",
            details={"presets": presets},
        )
    settings: Dict[str, Any] = {}
    if spec.get("targetDir") is not None:
        target_dir = require(spec, "targetDir", str)
        if target_dir.strip():
            settings["TargetDir"] = abs_path(target_dir)
    for key, api_key, kind, fix in (
        ("customName", "CustomName", str, None),
        ("videoQuality", "VideoQuality", int, None),
        ("enableUpload", "EnableUpload", bool, "Pass JSON true or false for 'enableUpload'."),
    ):
        if spec.get(key) is not None:
            settings[api_key] = require(spec, key, kind, fix=fix)
    timeline_name = safe(get_timeline(resolve, proj=proj).GetName) if resolve_timeline else None
    return {"project": proj, "preset": preset, "settings": settings, "timeline": timeline_name}


def preview_quick_export(resolve: Any, spec: Dict[str, Any], *, preview_timeline: Any = None) -> Dict[str, Any]:
    req = _quick_export_request(resolve, spec, resolve_timeline=(preview_timeline is None))
    uncertain = preview_timeline is UNKNOWN_TIMELINE
    timeline = None if uncertain else (preview_timeline if preview_timeline is not None else req["timeline"])
    out: Dict[str, Any] = {
        "dryRun": True,
        "op": spec["op"],
        "wouldExecute": True,
        "preset": req["preset"],
        "settings": req["settings"],
        "timeline": timeline,
    }
    if uncertain:
        out["timelineDependsOnEarlierOp"] = True
    return out


def op_quick_export(resolve: Any, spec: Dict[str, Any]) -> Any:
    req = _quick_export_request(resolve, spec)
    status = resolve_method(req["project"], "RenderWithQuickExport")(req["preset"], req["settings"])
    job = status.get("JobStatus") if isinstance(status, dict) else None
    return {
        "ok": job is not None and job not in _QUICK_EXPORT_FAILED,
        "preset": req["preset"],
        "timeline": req["timeline"],
        "status": status,
    }
