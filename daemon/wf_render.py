from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from resolve_core import ServalError, as_current_timeline, get_project, get_timeline, obj_key, require, require_object, safe


EXPORT_FORMAT_MAP = {
    "xml": ("EXPORT_FCP_7_XML", "EXPORT_NONE"),
    "fcp7": ("EXPORT_FCP_7_XML", "EXPORT_NONE"),
    "fcpxml": ("EXPORT_FCPXML_1_10", "EXPORT_NONE"),
    "fcpxml10": ("EXPORT_FCPXML_1_10", "EXPORT_NONE"),
    "fcpxml9": ("EXPORT_FCPXML_1_9", "EXPORT_NONE"),
    "fcpxml8": ("EXPORT_FCPXML_1_8", "EXPORT_NONE"),
    "aaf": ("EXPORT_AAF", "EXPORT_AAF_NEW"),
    "otio": ("EXPORT_OTIO", "EXPORT_NONE"),
    "edl": ("EXPORT_EDL", "EXPORT_NONE"),
    "drt": ("EXPORT_DRT", "EXPORT_NONE"),
    "ale": ("EXPORT_ALE", "EXPORT_NONE"),
}


def op_export_timeline(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    tl = get_timeline(resolve, spec.get("timeline"))
    out_path = os.path.abspath(os.path.expanduser(require(spec, "path", non_empty_str=True)))
    fmt = str(spec.get("format", "otio")).lower()
    if fmt not in EXPORT_FORMAT_MAP:
        raise ServalError(
            f"Unsupported export format {fmt!r}; choose from {sorted(EXPORT_FORMAT_MAP)}",
            code="INVALID_PARAMS",
        )
    type_attr, sub_attr = EXPORT_FORMAT_MAP[fmt]
    export_type = getattr(resolve, type_attr, None)
    export_sub = getattr(resolve, sub_attr, None)
    if export_type is None:
        raise ServalError(f"Resolve constant {type_attr} unavailable", code="UNSUPPORTED_FORMAT")

    if dry_run:
        return {
            "dryRun": True,
            "timeline": safe(tl.GetName),
            "path": out_path,
            "format": fmt,
            "constant": type_attr,
        }

    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    ok = bool(tl.Export(out_path, export_type, export_sub))
    return {
        "dryRun": False,
        "timeline": safe(tl.GetName),
        "path": out_path,
        "format": fmt,
        "ok": ok,
        "exists": os.path.isfile(out_path),
        "bytes": os.path.getsize(out_path) if os.path.isfile(out_path) else 0,
    }


def _strip_replace_in_place(settings: Dict[str, Any], warnings: List[str], where: str) -> None:
    if "ReplaceExistingFilesInPlace" in settings:
        settings.pop("ReplaceExistingFilesInPlace")
        warnings.append(f"stripped_ReplaceExistingFilesInPlace{where}_to_prevent_Resolve_SetRenderSettings_False")


def _mark_frame(job_idx: int, key: str, value: Any) -> Optional[int]:
    if value is None:
        return None
    frame = int(value)
    if frame < 0:
        raise ServalError(f"Render job #{job_idx}: {key} must be >= 0 (got {frame})", code="INVALID_PARAMS")
    return frame


def _base_render_settings(spec: Dict[str, Any], target_dir: str, warnings: List[str]) -> Dict[str, Any]:
    settings = dict(spec.get("settings") or {})
    _strip_replace_in_place(settings, warnings, "")
    if spec.get("formatWidth") is not None:
        settings["FormatWidth"] = int(spec["formatWidth"])
    if spec.get("formatHeight") is not None:
        settings["FormatHeight"] = int(spec["formatHeight"])
    if spec.get("renderAtSourceResolution") is not None:
        settings["RenderAtSourceResolution"] = bool(spec["renderAtSourceResolution"])
    if spec.get("disableSizingAndBlanking") is not None:
        settings["DisableSizingAndBlankingOutput"] = bool(spec["disableSizingAndBlanking"])
    if spec.get("flatPass") is not None:
        settings["FlatPass"] = int(spec["flatPass"])
    settings["TargetDir"] = target_dir
    return settings


def _render_job_settings(idx: int, job: Any, base_settings: Dict[str, Any], warnings: List[str]) -> Dict[str, Any]:
    require_object(job, f"Render job #{idx}")
    s = dict(base_settings)
    if job.get("name"):
        s["CustomName"] = str(job["name"])
    mark_out = job.get("markOut")
    end_frame = job.get("endFrame")
    if end_frame is not None:
        ef_int = int(end_frame)
        if ef_int <= 0:
            raise ServalError(
                f"Render job #{idx}: endFrame must be > 0 (got {ef_int})",
                code="INVALID_PARAMS",
            )
        if mark_out is None:
            mark_out = ef_int - 1  # Resolve MarkOut is inclusive while GetEnd() is exclusive
    mark_in = _mark_frame(idx, "markIn", job.get("markIn"))
    mark_out = _mark_frame(idx, "markOut", mark_out)
    if mark_in is not None and mark_out is not None and mark_in > mark_out:
        raise ServalError(
            f"Render job #{idx}: markIn ({mark_in}) > markOut ({mark_out})",
            code="INVALID_PARAMS",
        )
    if mark_in is None and mark_out is None:
        s.setdefault("SelectAllFrames", True)
    else:
        s["SelectAllFrames"] = False
        if mark_in is not None:
            s["MarkIn"] = mark_in
        if mark_out is not None:
            s["MarkOut"] = mark_out
    if job.get("settings"):
        extra = dict(job["settings"])
        _strip_replace_in_place(extra, warnings, f"_from_job_{idx}")
        s.update(extra)
    return s


def op_batch_render_ranges(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = get_project(resolve)
    tl = get_timeline(resolve, spec.get("timeline"))
    preset = spec.get("preset")
    render_mode = spec.get("renderMode")  # 0=Individual clips, 1=Single clip
    target_dir = require(spec, "targetDir", non_empty_str=True)
    target_dir = os.path.abspath(os.path.expanduser(target_dir))

    warnings: List[str] = []
    base_settings = _base_render_settings(spec, target_dir, warnings)

    jobs_raw = spec.get("jobs")
    if jobs_raw is None:
        jobs: List[Dict[str, Any]] = [{}]
    elif not isinstance(jobs_raw, list):
        raise ServalError("'jobs' must be a list of render job objects", code="INVALID_PARAMS")
    else:
        jobs = jobs_raw

    start_render = bool(spec.get("startRender", False))
    export_spec = spec.get("exportTimeline")
    if export_spec is not None:
        export_spec = dict(require_object(export_spec, "'exportTimeline'"))
        if "timeline" not in export_spec and spec.get("timeline") is not None:
            export_spec["timeline"] = spec.get("timeline")

    normalized_jobs = [_render_job_settings(idx, j, base_settings, warnings) for idx, j in enumerate(jobs)]

    def with_export(out: Dict[str, Any]) -> Dict[str, Any]:
        if export_spec:
            out["exportTimeline"] = op_export_timeline(resolve, export_spec, dry_run=dry_run)
        return out

    if dry_run:
        return with_export({
            "dryRun": True,
            "timeline": safe(tl.GetName),
            "preset": preset,
            "renderMode": render_mode,
            "targetDir": target_dir,
            "wouldQueueJobs": len(normalized_jobs),
            "startRender": start_render and len(normalized_jobs) > 0,
            "warnings": warnings,
            "jobs": normalized_jobs,
        })

    if not normalized_jobs:
        return with_export({
            "dryRun": False,
            "timeline": safe(tl.GetName),
            "queuedJobIds": [],
            "started": False,
            "warnings": warnings,
        })

    os.makedirs(target_dir, exist_ok=True)
    prev_tl = safe(proj.GetCurrentTimeline)
    queued_ids: List[str] = []
    with as_current_timeline(proj, tl):
        if preset:
            if not proj.LoadRenderPreset(str(preset)):
                raise ServalError(f"LoadRenderPreset({preset!r}) returned False", code="RENDER_PRESET_FAILED")
        if render_mode is not None:
            if not proj.SetCurrentRenderMode(int(render_mode)):
                raise ServalError(f"SetCurrentRenderMode({render_mode!r}) returned False", code="RENDER_MODE_FAILED")
        for idx, s in enumerate(normalized_jobs):
            if not proj.SetRenderSettings(s):
                raise ServalError(
                    f"SetRenderSettings failed for job #{idx} settings={s}",
                    code="RENDER_SETTINGS_FAILED",
                    details={"jobIndex": idx, "queuedJobIds": queued_ids},
                )
            jid = proj.AddRenderJob()
            if not jid:
                raise ServalError(
                    f"AddRenderJob failed for job #{idx} settings={s}",
                    code="ADD_RENDER_JOB_FAILED",
                    details={"jobIndex": idx, "queuedJobIds": queued_ids},
                )
            queued_ids.append(str(jid))
    cur_tl = safe(proj.GetCurrentTimeline)
    timeline_restored = prev_tl is not None and cur_tl is not None and obj_key(cur_tl) == obj_key(prev_tl)

    started = False
    if start_render and queued_ids:
        started = bool(proj.StartRendering(queued_ids))

    return with_export({
        "dryRun": False,
        "timeline": safe(tl.GetName),
        "queuedJobIds": queued_ids,
        "started": started,
        "timelineRestored": timeline_restored,
        "warnings": warnings,
    })
