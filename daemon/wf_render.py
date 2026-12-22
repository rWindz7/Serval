import math
import os

from batch_preview import marker, may_appear
from errors import ServalError, bad
from item_ops import options
from ops import run_op
from resolve_core import as_current_timeline, obj_key, safe
from step import Step

_FORMATS = {
    "xml": "FCP_7_XML", "fcp7": "FCP_7_XML", "fcpxml": "FCPXML_1_10", "fcpxml10": "FCPXML_1_10", "fcpxml9": "FCPXML_1_9",
    "fcpxml8": "FCPXML_1_8", "aaf": "AAF", "otio": "OTIO", "edl": "EDL", "drt": "DRT", "ale": "ALE",
}


def export_timeline(s):
    path, name = s["path"], str(s["format"]).lower()
    if name not in _FORMATS:
        raise bad(f"Unsupported export format {name!r}; choose from {sorted(_FORMATS)}")
    constant = "EXPORT_" + _FORMATS[name]
    kind = getattr(s.resolve, constant, None)
    if kind is None:
        raise ServalError(f"Resolve constant {constant} unavailable", "UNSUPPORTED_FORMAT")
    out = {"dryRun": s.dry, "timeline": safe(s.timeline.GetName), "path": path, "format": name}
    if s.dry:
        return out | {"constant": constant}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ok = bool(s.timeline.Export(path, kind, getattr(s.resolve, "EXPORT_AAF_NEW" if name == "aaf" else "EXPORT_NONE", None)))
    exists = os.path.isfile(path)
    return out | {"ok": ok, "exists": exists, "bytes": os.path.getsize(path) if exists else 0}


_SETTINGS = {
    "formatWidth": "FormatWidth", "formatHeight": "FormatHeight", "flatPass": "FlatPass",
    "renderAtSourceResolution": "RenderAtSourceResolution", "disableSizingAndBlanking": "DisableSizingAndBlankingOutput",
}
_MARKS = {"MarkIn", "MarkOut"}


def batch_render_ranges(s):
    jobs = s.get("jobs", [{}])
    if not isinstance(jobs, list):
        raise bad("'jobs' must be a list of render job objects")
    warnings = []
    shared = _without_replace(s.get("settings") or {}, "", warnings)
    shared |= options(s, **_SETTINGS) | {"TargetDir": s["targetDir"]}
    jobs = [_job(s, i, job, shared, warnings) for i, job in enumerate(jobs)]
    loads = _preset_loads(jobs, s.get("preset"))
    exported = {"exportTimeline": _export(s, True)} if "exportTimeline" in s else {}
    out = {"dryRun": s.dry, "timeline": safe(s.timeline.GetName), "warnings": warnings}
    if s.dry:
        return {
            **out,
            **(marker("range") if any(job.get("MarkOut", 0) is None for job in jobs) else {}),
            "preset": s.get("preset"),
            "renderMode": s.get("renderMode"),
            "targetDir": s["targetDir"],
            "wouldQueueJobs": len(jobs),
            "startRender": s["startRender"] and bool(jobs),
            "jobs": jobs,
            **exported,
        }

    before = obj_key(safe(s.project.GetCurrentTimeline))
    queued = []
    if jobs:
        os.makedirs(s["targetDir"], exist_ok=True)
        with as_current_timeline(s.project, s.timeline):
            for i, (job, load) in enumerate(zip(jobs, loads)):
                _queue(s, i, job, load, queued)
    restored = before is not None and before == obj_key(safe(s.project.GetCurrentTimeline))

    # The jobs are in the queue now, so a failure must still return their ids.
    wanted = s["startRender"] and bool(queued)
    started = wanted and bool(safe(lambda: s.project.StartRendering(queued)))
    if exported:
        try:
            exported = {"exportTimeline": _export(s, False)}
        except Exception as exc:
            exported = {"exportTimeline": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}}
    ok = started == wanted and all(export["ok"] for export in exported.values())
    out |= {
        "ok": ok,
        "queuedJobIds": queued,
        "started": started,
        "timelineRestored": restored,
        **exported,
    }
    if queued and not ok:
        out["note"] = "The jobs in queuedJobIds are already in the render queue; running this op again would queue them twice."
    return out


def _export(s, dry):
    if not isinstance(s["exportTimeline"], dict):
        raise bad("'exportTimeline' must be a JSON object")
    spec = {"timeline": s.get("timeline")} | s["exportTimeline"] | {"op": "export_timeline", "dryRun": False, "dry_run": False}
    return run_op(Step(s.resolve, spec, dry, s.open))


def _without_replace(settings, where, warnings):
    if "ReplaceExistingFilesInPlace" in settings:
        warnings.append(f"stripped_ReplaceExistingFilesInPlace{where}_to_prevent_Resolve_SetRenderSettings_False")
    return {key: val for key, val in settings.items() if key != "ReplaceExistingFilesInPlace"}


def _job(s, i, job, shared, warnings):
    if not isinstance(job, dict):
        raise bad(f"Render job #{i} must be a JSON object")
    end = job.get("endFrame")
    if end is not None and int(end) <= 0:
        raise bad(f"Render job #{i}: endFrame must be > 0 (got {end})")
    marks = {"MarkIn": job.get("markIn"), "MarkOut": job.get("markOut")}
    if marks["MarkOut"] is None and end is not None:
        marks["MarkOut"] = int(end) - 1  # MarkOut is the last frame, GetEnd() the one after it.
    named = {"CustomName": str(job["name"])} if job.get("name") else {}
    marks = {key: val for key, val in marks.items() if val is not None}
    marks |= {"SelectAllFrames": False} if marks else {}
    out = shared | named | marks | _without_replace(job.get("settings") or {}, f"_from_job_{i}", warnings)
    out = {key: val for key, val in out.items() if val is not None}
    marked, to_end = bool(out.keys() & _MARKS), False
    if marked and not out.setdefault("SelectAllFrames", False):  # Resolve ignores the marks otherwise.
        to_end = "MarkOut" not in out
        if "MarkIn" not in out:
            out["MarkIn"] = s.timeline.GetStartFrame()
        if to_end:
            out["MarkOut"] = s.timeline.GetEndFrame() - 1
    out.setdefault("SelectAllFrames", True)
    out |= {key: int(out[key]) for key in _MARKS & out.keys()}
    first, last = out.get("MarkIn", 0), out.get("MarkOut", math.inf)
    if to_end and 0 <= first and first > last and may_appear("range"):
        out["MarkOut"] = None  # An earlier op of the batch sets the end of the timeline.
    elif min(first, last) < 0 or first > last:
        raise bad(f"Render job #{i}: a mark is below 0, or markIn ({first}) > markOut ({last})")
    return out


def _preset_loads(jobs, preset):
    """Which jobs need the preset loaded again: SetRenderSettings merges, so a job inherits every key it leaves out."""
    loads, current = [], set()
    for i, job in enumerate(jobs):
        inherited = current - job.keys() - (_MARKS if job["SelectAllFrames"] else set())
        if inherited and not preset:
            raise bad(
                f"Render job #{i} omits {', '.join(sorted(inherited))}, which an earlier job sets; "
                "Resolve would render it with the earlier value",
                "Set the same keys on every job ('name' sets CustomName), or pass 'preset' so that it is reloaded between jobs.",
            )
        current = set(job) if inherited else current | job.keys()
        loads.append(i == 0 or bool(inherited))
    return loads


def _queue(s, i, job, load_preset, queued):
    def must(code, name, *args):
        got = getattr(s.project, name)(*args)
        if not got:
            message = f"{name}({', '.join(map(repr, args))}) failed for job #{i}"
            raise ServalError(message, code, details={"jobIndex": i, "queuedJobIds": queued})
        return got

    if load_preset and s.get("preset"):
        must("RENDER_PRESET_FAILED", "LoadRenderPreset", str(s["preset"]))
    if load_preset and "renderMode" in s:  # 0 renders individual clips, 1 a single clip.
        must("RENDER_MODE_FAILED", "SetCurrentRenderMode", int(s["renderMode"]))
    must("RENDER_SETTINGS_FAILED", "SetRenderSettings", job)
    queued.append(str(must("ADD_RENDER_JOB_FAILED", "AddRenderJob")))
