from __future__ import annotations

import os
from typing import Any, Dict, List, Set

from batch_preview import marker, may_appear
from resolve_core import ServalError, abs_path, as_current_timeline, flag, get_project, get_timeline, obj_key, require, require_object, safe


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
    out_path = abs_path(require(spec, "path", non_empty_str=True))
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

    base: Dict[str, Any] = {"dryRun": dry_run, "timeline": safe(tl.GetName), "path": out_path, "format": fmt}
    if dry_run:
        return {**base, "constant": type_attr}

    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    ok = bool(tl.Export(out_path, export_type, export_sub))
    exists = os.path.isfile(out_path)
    return {**base, "ok": ok, "exists": exists, "bytes": os.path.getsize(out_path) if exists else 0}


def _strip_replace_in_place(settings: Dict[str, Any], warnings: List[str], where: str) -> None:
    if "ReplaceExistingFilesInPlace" in settings:
        settings.pop("ReplaceExistingFilesInPlace")
        warnings.append(f"stripped_ReplaceExistingFilesInPlace{where}_to_prevent_Resolve_SetRenderSettings_False")


def _check_marks(job_idx: int, s: Dict[str, Any]) -> None:
    for key, api_key in (("markIn", "MarkIn"), ("markOut", "MarkOut")):
        if s.get(api_key) is not None:
            s[api_key] = int(s[api_key])
            if s[api_key] < 0:
                raise ServalError(f"Render job #{job_idx}: {key} must be >= 0 (got {s[api_key]})", code="INVALID_PARAMS")
    if s.get("MarkIn") is not None and s.get("MarkOut") is not None and s["MarkIn"] > s["MarkOut"]:
        raise ServalError(
            f"Render job #{job_idx}: markIn ({s['MarkIn']}) > markOut ({s['MarkOut']})",
            code="INVALID_PARAMS",
        )


_RENDER_SETTING_FIELDS = (
    ("formatWidth", "FormatWidth", int),
    ("formatHeight", "FormatHeight", int),
    ("renderAtSourceResolution", "RenderAtSourceResolution", bool),
    ("disableSizingAndBlanking", "DisableSizingAndBlankingOutput", bool),
    ("flatPass", "FlatPass", int),
)


def _base_render_settings(spec: Dict[str, Any], target_dir: str, warnings: List[str]) -> Dict[str, Any]:
    settings = dict(spec.get("settings") or {})
    _strip_replace_in_place(settings, warnings, "")
    for key, api_key, kind in _RENDER_SETTING_FIELDS:
        if spec.get(key) is not None:
            settings[api_key] = require(spec, key, bool) if kind is bool else kind(spec[key])
    settings["TargetDir"] = target_dir
    return settings


def _render_job_settings(idx: int, job: Any, base_settings: Dict[str, Any], tl: Any, warnings: List[str]) -> Dict[str, Any]:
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
    for api_key, mark in (("MarkIn", job.get("markIn")), ("MarkOut", mark_out)):
        if mark is not None:
            s[api_key] = mark
            s["SelectAllFrames"] = False
    if job.get("settings"):
        extra = dict(job["settings"])
        _strip_replace_in_place(extra, warnings, f"_from_job_{idx}")
        s.update(extra)
    s = {key: val for key, val in s.items() if val is not None}
    marked = "MarkIn" in s or "MarkOut" in s
    # Resolve ignores the marks while SelectAllFrames is on.
    s.setdefault("SelectAllFrames", not marked)
    if marked and not s["SelectAllFrames"]:
        if "MarkIn" not in s:
            s["MarkIn"] = tl.GetStartFrame()
        if "MarkOut" not in s:
            s["MarkOut"] = tl.GetEndFrame() - 1
            if int(s["MarkIn"]) > s["MarkOut"]:
                if not may_appear("range"):
                    raise ServalError(
                        f"Render job #{idx}: markIn ({s['MarkIn']}) is after the last timeline frame ({s['MarkOut']})", code="INVALID_PARAMS"
                    )
                s["MarkOut"] = None  # The timeline end that an earlier op of the batch sets.
    _check_marks(idx, s)
    return s


def _preset_loads(jobs: List[Dict[str, Any]], preset: Any) -> List[bool]:
    """Which jobs need the preset (re)loaded: SetRenderSettings merges, so a job inherits every key it omits."""
    loads: List[bool] = []
    current: Set[str] = set()
    for idx, s in enumerate(jobs):
        inherited = current - set(s)
        if s["SelectAllFrames"]:
            inherited -= {"MarkIn", "MarkOut"}
        if inherited and not preset:
            raise ServalError(
                f"Render job #{idx} omits {', '.join(sorted(inherited))}, which an earlier job sets; Resolve would render it with the earlier value",
                code="INVALID_PARAMS",
                fix="Set the same keys on every job ('name' sets CustomName), or pass 'preset' so that it is reloaded between jobs.",
            )
        current = set(s) if inherited else current | set(s)
        loads.append(idx == 0 or bool(inherited))
    return loads


def op_batch_render_ranges(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = get_project(resolve)
    tl = get_timeline(resolve, spec.get("timeline"), proj=proj)
    preset = spec.get("preset")
    render_mode = spec.get("renderMode")  # 0=Individual clips, 1=Single clip
    target_dir = abs_path(require(spec, "targetDir", non_empty_str=True))

    warnings: List[str] = []
    base_settings = _base_render_settings(spec, target_dir, warnings)

    jobs = [{}] if spec.get("jobs") is None else spec["jobs"]
    if not isinstance(jobs, list):
        raise ServalError("'jobs' must be a list of render job objects", code="INVALID_PARAMS")

    start_render = flag(spec, "startRender", False)
    normalized_jobs = [_render_job_settings(idx, j, base_settings, tl, warnings) for idx, j in enumerate(jobs)]
    preset_loads = _preset_loads(normalized_jobs, preset)

    export_spec = spec.get("exportTimeline")
    export: Dict[str, Any] = {}
    if export_spec is not None:
        export_spec = dict(require_object(export_spec, "'exportTimeline'"))
        if "timeline" not in export_spec and spec.get("timeline") is not None:
            export_spec["timeline"] = spec.get("timeline")
        export = {"exportTimeline": op_export_timeline(resolve, export_spec, dry_run=True)}

    if dry_run:
        pending = any(s.get("MarkOut", 0) is None for s in normalized_jobs)
        return {
            "dryRun": True,
            **(marker("range") if pending else {}),
            "timeline": safe(tl.GetName),
            "preset": preset,
            "renderMode": render_mode,
            "targetDir": target_dir,
            "wouldQueueJobs": len(normalized_jobs),
            "startRender": start_render and len(normalized_jobs) > 0,
            "warnings": warnings,
            "jobs": normalized_jobs,
            **export,
        }

    queued_ids: List[str] = []
    prev_tl = safe(proj.GetCurrentTimeline)
    if normalized_jobs:
        os.makedirs(target_dir, exist_ok=True)
        with as_current_timeline(proj, tl):
            for idx, s in enumerate(normalized_jobs):
                details = {"jobIndex": idx, "queuedJobIds": queued_ids}
                if preset_loads[idx]:
                    if preset and not proj.LoadRenderPreset(str(preset)):
                        raise ServalError(f"LoadRenderPreset({preset!r}) returned False", code="RENDER_PRESET_FAILED", details=details)
                    if render_mode is not None and not proj.SetCurrentRenderMode(int(render_mode)):
                        raise ServalError(f"SetCurrentRenderMode({render_mode!r}) returned False", code="RENDER_MODE_FAILED", details=details)
                if not proj.SetRenderSettings(s):
                    raise ServalError(f"SetRenderSettings failed for job #{idx} settings={s}", code="RENDER_SETTINGS_FAILED", details=details)
                jid = proj.AddRenderJob()
                if not jid:
                    raise ServalError(f"AddRenderJob failed for job #{idx} settings={s}", code="ADD_RENDER_JOB_FAILED", details=details)
                queued_ids.append(str(jid))
    cur_tl = safe(proj.GetCurrentTimeline)
    timeline_restored = prev_tl is not None and cur_tl is not None and obj_key(cur_tl) == obj_key(prev_tl)

    # From here on the jobs are in the queue, so a failure must still return their ids.
    must_start = start_render and bool(queued_ids)
    started = must_start and bool(safe(lambda: proj.StartRendering(queued_ids), False))
    ok = started or not must_start
    if export_spec is not None:
        try:
            export = {"exportTimeline": op_export_timeline(resolve, export_spec, dry_run=False)}
        except Exception as exc:
            export = {"exportTimeline": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}}
        ok = ok and export["exportTimeline"]["ok"]
    out: Dict[str, Any] = {
        "dryRun": False,
        "ok": ok,
        "timeline": safe(tl.GetName),
        "queuedJobIds": queued_ids,
        "started": started,
        "timelineRestored": timeline_restored,
        "warnings": warnings,
        **export,
    }
    if queued_ids and not ok:
        out["note"] = "The jobs in queuedJobIds are already in the render queue; running this op again would queue them twice."
    return out
