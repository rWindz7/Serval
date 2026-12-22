import difflib

from bridge import NAMES, SELF, read
from errors import ServalError, bad
from item_ops import each, given
from resolve_core import abs_path, call, safe, values
from step import read_params
from timeline_ops import on_batch_timeline, only_current_timeline

_STATUS = {
    "sceneCuts": "GetDetectSceneCutsStatus",
    "subtitles": "GetCreateSubtitlesFromAudioStatus",
    "transcription": "GetTranscribeAudioStatus",
    "quickExport": "GetRenderWithQuickExportStatus",
    "smartReframe": "GetSmartReframeStatus",
    "slateAnalysis": "GetAnalyzeForSlateStatus",
}
_FAILED_EXPORTS = {"Render Failed", "Render Cancelled", "Upload Failed", "Upload Cancelled", "Unexpected"}


def _status(owner, name, *args, known=None):
    """What the method returns, `known` if that was read before, or else the reason why there is nothing."""
    try:
        return call(owner, name, *args) if known is None else known
    except ServalError as error:
        return {"error": error.to_dict()}


def jobs(s):
    project = _STATUS | {"project": SELF, "queue": "GetRenderJobList"}
    found = read(s.resolve, {
        "manager": ("GetProjectManager", {"open": ("GetCurrentProject", project)}),
        "storage": ("GetMediaStorage", {"storage": SELF, "clone": "GetCloneStatus"}),
    })
    project, storage = (found["manager"] or {}).get("open") or {}, found["storage"]
    s.open.project = project.get("project")
    queue = {str(job["JobId"]): job["JobId"] for job in values(project.get("queue")) if isinstance(job, dict) and job.get("JobId")}
    render = read(s.project, {key: ("GetRenderJobStatus", job) for key, job in queue.items()})
    return {
        **{job: _status(s.project, name, known=project[job]) for job, name in _STATUS.items()},
        "clone": storage and _status(storage["storage"], "GetCloneStatus", known=storage["clone"]),
        "render": {key: _status(s.project, "GetRenderJobStatus", job, known=render[key]) for key, job in queue.items()},
    }


def _started(s, started, job):
    return {"ok": bool(started), "started": bool(started), "status": _status(s.project, _STATUS[job])}


def detect_scene_cuts(s):
    return _started(s, call(s.timeline, "DetectSceneCuts"), "sceneCuts")


def create_subtitles(s):
    return _started(s, call(s.timeline, "CreateSubtitlesFromAudio", *given(s, "options")), "subtitles")


def _media(s):
    if "media" not in s:
        used = [row["media"] for row in read(s.targets, {"media": ("GetMediaPoolItem", NAMES | {"clip": SELF})}) if row["media"]]
        if not used:
            raise ServalError("The target clips have no media pool clips", "TARGET_NOT_FOUND", need=("clip", s.get("target")))
    else:
        read_params(s["op"], s, "media:list")
        if "target" in s or not all(isinstance(entry, (str, dict)) and entry for entry in s["media"]):
            raise bad("'media' must list clip names or {mediaId|mediaName|mediaPath} objects, and cannot be combined with 'target'")
        used = map(s.media_index.find_entry, s["media"])
    return list({row["id"]: row["clip"] for row in used}.values())


def _each_media(s, method, *args):
    clips = _media(s)
    return s.planned(clips) if s.dry else each(clips, lambda clip: call(clip, method, *args))


def transcribe(s):
    out = _each_media(s, "TranscribeAudio", *given(s, "speakerDetection"))
    return out if s.dry else out | {"status": _status(s.project, _STATUS["transcription"])}


def clear_transcription(s):
    return _each_media(s, "ClearTranscription")


def get_transcription(s):
    clips = _media(s)
    if s.dry:
        return s.planned(clips)
    nested = [True] if s["useNestedClipTranscription"] else []
    return {"items": [read(clip, NAMES) | {"transcription": call(clip, "GetTranscription", *nested)} for clip in clips]}


def quick_export(s):
    only_current_timeline(s)
    if type(s.get("videoQuality", 0)) is not int:
        raise bad(f"Parameter 'videoQuality' must be an integer, got {s['videoQuality']!r}")
    preset = s["preset"]
    presets = [str(name) for name in values(call(s.project, "GetQuickExportRenderPresets"))]
    if preset not in presets:
        close = difflib.get_close_matches(preset, presets, n=3, cutoff=0.4) or presets
        raise bad(f"Unknown Quick Export preset {preset!r}", f"Use one of: {', '.join(close)}.", details={"presets": presets})
    names = {"customName": "CustomName", "videoQuality": "VideoQuality", "enableUpload": "EnableUpload"}
    settings = {name: s[key] for key, name in names.items() if key in s}
    if s.get("targetDir", "").strip():
        settings["TargetDir"] = abs_path(s["targetDir"])
    timeline = safe(s.timeline.GetName)
    if s.dry:
        return s.planned() | {"preset": preset, "settings": settings, "timeline": timeline}
    with on_batch_timeline(s):
        status = call(s.project, "RenderWithQuickExport", preset, settings)
    job = status.get("JobStatus") if isinstance(status, dict) else None
    return {"ok": job is not None and job not in _FAILED_EXPORTS, "preset": preset, "timeline": timeline, "status": status}
