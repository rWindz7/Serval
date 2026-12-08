"""Production conform, clip replacement, batch edit, and roundtrip workflows for Serval.

Encodes battle-tested DaVinci Resolve 21.2 guardrails:
  - Every mutating workflow supports `dry_run=True` (zero Resolve writes, full impact preview).
  - Never calls SaveProject() automatically.
  - Filters transitions (`GetType() != "video"` or `GetMediaPoolItem() is None`) before AddTake.
  - Unlinks full audio link groups (`[clip] + clip.GetLinkedItems()`) before AddTake and returns
    link groups so `finalize_takes` can restore them.
  - Checks transition counts & Start/End/LeftOffset before/after AddTake and ReplaceClip.
  - Enforces explicit range on stills in AddTake so stills are not truncated to 250 frames.
  - Audits global timeline usage + optional ffprobe delta + reversed clips before ReplaceClip.
  - Checks target-track collisions before AppendToTimeline (prevents silent truncation).
  - Chunks MediaPool.MoveClips to <= 60 items per call with UUID readback verification.
  - Strips `ReplaceExistingFilesInPlace` from SetRenderSettings, handles `MarkIn == 0`,
    and enforces inclusive `MarkOut = endFrame - 1`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any, Callable, Dict, List, Optional, Set, Tuple


class WorkflowError(RuntimeError):
    """Structured workflow error carrying diagnostic code, fix hint, and retryable flag."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "WORKFLOW_ERROR",
        fix: Optional[str] = None,
        retryable: bool = False,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix
        self.retryable = retryable
        self.details = details

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "code": self.code,
            "message": str(self),
            "retryable": self.retryable,
        }
        if self.fix:
            out["fix"] = self.fix
        if self.details:
            out["details"] = self.details
        return out


class StaleHandleError(WorkflowError):
    """Raised when the cached DaVinci Resolve proxy is dead or disconnected."""

    def __init__(self, message: str, *, fix: Optional[str] = None) -> None:
        super().__init__(
            message,
            code="CONNECTION_LOST",
            fix=fix or "Verify DaVinci Resolve is running and re-run `serval inspect`.",
            retryable=True,
        )


def _require(
    spec: Dict[str, Any],
    key: str,
    expected_type: Any = None,
    *,
    non_empty_str: bool = False,
    fix: Optional[str] = None,
) -> Any:
    if key not in spec or spec[key] is None:
        raise WorkflowError(
            f"Missing required parameter {key!r}",
            code="INVALID_PARAMS",
            fix=fix or f"Provide parameter {key!r}.",
        )
    val = spec[key]
    if non_empty_str:
        if not isinstance(val, str) or not val.strip():
            raise WorkflowError(
                f"Parameter {key!r} must be a non-empty string",
                code="INVALID_PARAMS",
                fix=fix or f"Provide a non-empty string for {key!r}.",
            )
        return val
    if expected_type is not None:
        if expected_type is int or (isinstance(expected_type, tuple) and int in expected_type and bool not in expected_type):
            if isinstance(val, bool):
                raise WorkflowError(f"Parameter {key!r} must be numeric, not bool", code="INVALID_PARAMS", fix=fix)
        if not isinstance(val, expected_type):
            raise WorkflowError(f"Parameter {key!r} has invalid type {type(val).__name__}", code="INVALID_PARAMS", fix=fix)
    return val


_STILL_TYPES = {
    "still",
    "静帧",
    "静止画",
    "standbild",
    "image fixe",
    "imagen fija",
}
_STILL_EXTS = {
    ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".psd",
    ".bmp", ".webp", ".heic", ".gif", ".tga",
    ".exr", ".dpx", ".dng", ".svg", ".avif",
}
_COMPOUND_TYPES = {
    "compound",
    "compound clip",
    "复合",
    "复合片段",
    "複合",
    "複合クリップ",
}
_VIRTUAL_CLIP_TYPES = _COMPOUND_TYPES | {
    "timeline",
    "multicam",
    "fusion",
    "fusion clip",
    "fusion composition",
    "generator",
    "title",
    "adjustment",
    "adjustment clip",
    "solid color",
    "matte",
    "时间线",
    "多机位",
    "生成器",
    "字幕",
    "调整片段",
    "fusion 片段",
    "タイムライン",
    "マルチカム",
}
_IMAGE_SEQ_RE = re.compile(r"\[(\d+)-(\d+)\]")


def _is_image_sequence_path(file_path: str) -> bool:
    if not file_path:
        return False
    return _IMAGE_SEQ_RE.search(os.path.basename(file_path)) is not None


def _image_sequence_exists(file_path: str) -> bool:
    """Check whether a Resolve image-sequence pattern like `shot.[0001-0100].exr` exists on disk."""
    base = os.path.basename(file_path)
    m = _IMAGE_SEQ_RE.search(base)
    if not m:
        return os.path.exists(file_path)
    parent = os.path.dirname(file_path)
    if parent and not os.path.isdir(parent):
        return False
    start_tok, end_tok = m.group(1), m.group(2)
    for tok in (start_tok, end_tok):
        cand_base = base[: m.start()] + tok + base[m.end() :]
        cand = os.path.join(parent, cand_base) if parent else cand_base
        if os.path.exists(cand):
            return True
    return False


def _is_still_clip(clip_type: Any, file_path: str = "", frames: Any = None) -> bool:
    t = str(clip_type or "").strip().lower()
    if t in _STILL_TYPES:
        return True
    if file_path and not _is_image_sequence_path(file_path):
        ext = os.path.splitext(file_path)[1].lower()
        if ext in _STILL_EXTS and (frames is None or str(frames).strip() in ("", "1")):
            return True
    return False


def _is_compound_clip(clip_type: Any) -> bool:
    return str(clip_type or "").strip().lower() in _COMPOUND_TYPES


def _is_virtual_clip(clip_type: Any) -> bool:
    return str(clip_type or "").strip().lower() in _VIRTUAL_CLIP_TYPES


def _is_transition_item(it: Any) -> bool:
    """Detect timeline transitions without miscounting titles/generators on Resolve 21.2+."""
    itype = _safe(it.GetType)
    if itype is not None:
        return str(itype).strip().lower() == "transition"
    return _safe(it.GetMediaPoolItem) is None


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    try:
        return fn()
    except Exception:
        return default


def _get_project(resolve: Any) -> Any:
    pm = resolve.GetProjectManager()
    if pm is None:
        raise StaleHandleError("ProjectManager unavailable (Resolve handle may be stale or disconnected)")
    proj = pm.GetCurrentProject()
    if proj is None:
        raise WorkflowError("No current project open in DaVinci Resolve", code="NO_PROJECT")
    return proj


def _get_timeline(resolve: Any, name: Optional[str] = None) -> Any:
    proj = _get_project(resolve)
    if name:
        count = int(proj.GetTimelineCount() or 0)
        for i in range(1, count + 1):
            tl = proj.GetTimelineByIndex(i)
            if tl is not None and _safe(tl.GetName) == name:
                return tl
        raise WorkflowError(f"Timeline not found: {name!r}", code="TIMELINE_NOT_FOUND")
    tl = proj.GetCurrentTimeline()
    if tl is None:
        raise WorkflowError("No current timeline open in project", code="NO_TIMELINE")
    return tl


def _iter_values(obj: Any) -> List[Any]:
    """Handle Resolve remote API quirk where GetClipList/GetSubFolders can return a dict."""
    if obj is None:
        return []
    if isinstance(obj, dict):
        return list(obj.values())
    return list(obj)


def _subfolders(folder: Any) -> List[Any]:
    subs = _safe(lambda: folder.GetSubFolderList())
    if subs is None:
        subs = _safe(lambda: folder.GetSubFolders())
    return _iter_values(subs)


def _obj_key(obj: Any) -> Any:
    if obj is None:
        return None
    uid = _safe(lambda: obj.GetUniqueId())
    if uid:
        return uid
    name = _safe(lambda: obj.GetName())
    if name:
        return name
    return id(obj)


def _timeline_fps(tl: Any, proj: Any = None) -> float:
    for obj in (tl, proj):
        if obj is None:
            continue
        raw = _safe(lambda o=obj: o.GetSetting("timelineFrameRate"))
        if raw is None:
            settings = _safe(obj.GetSettings)
            if isinstance(settings, dict):
                raw = settings.get("timelineFrameRate")
        if raw is not None:
            try:
                val = float(str(raw).replace(" DF", "").strip())
                if val > 0:
                    return val
            except ValueError:
                pass
    return 24.0


def _tc_to_frames(tc: str, fps: float) -> Optional[int]:
    if not tc or not isinstance(tc, str):
        return None
    is_df = ";" in tc
    parts = tc.replace(";", ":").split(":")
    if len(parts) != 4:
        return None
    try:
        h, m, s, f = (int(p) for p in parts)
    except ValueError:
        return None
    nominal = int(round(fps)) if fps > 0 else 24
    total_frames = ((h * 3600 + m * 60 + s) * nominal) + f
    if is_df and nominal in (30, 60):
        drop = 2 if nominal == 30 else 4
        total_minutes = h * 60 + m
        total_frames -= drop * (total_minutes - (total_minutes // 10))
    return total_frames


def _parse_fps(raw: Any, default: float = 24.0) -> float:
    if raw is None:
        return default
    try:
        val = float(str(raw).replace(" DF", "").strip())
        return val if val > 0 else default
    except ValueError:
        return default


def _walk_media_pool(mp: Any) -> List[Tuple[str, Any, Any]]:
    """Return list of (folder_path, folder_obj, clip_obj) across the entire Media Pool."""
    out: List[Tuple[str, Any, Any]] = []

    def walk(folder: Any, path: str) -> None:
        if folder is None:
            return
        for clip in _iter_values(_safe(folder.GetClipList)):
            out.append((path, folder, clip))
        for sub in _subfolders(folder):
            walk(sub, f"{path}/{_safe(sub.GetName, '?')}")

    walk(_safe(mp.GetRootFolder), "Master")
    return out


def _find_folder_by_path(mp: Any, folder_path: str, *, create: bool = False) -> Any:
    """Resolve folder strictly step-by-step from Master root (avoids ambiguous global name search)."""
    parts = [p for p in folder_path.strip("/").split("/") if p]
    root = _safe(mp.GetRootFolder)
    if root is None:
        raise WorkflowError("Cannot access MediaPool root folder")
    if not parts or (len(parts) == 1 and parts[0].lower() == "master"):
        return root
    if parts[0].lower() == "master":
        parts = parts[1:]

    cur = root
    for seg in parts:
        subs = _subfolders(cur)
        match = next((s for s in subs if _safe(s.GetName) == seg), None)
        if match is None:
            if not create:
                raise WorkflowError(
                    f"MediaPool folder not found: {folder_path!r} (missing {seg!r})",
                    code="FOLDER_NOT_FOUND",
                )
            match = mp.AddSubFolder(cur, seg)
            if match is None:
                raise WorkflowError(f"Failed to create MediaPool folder {seg!r} under {folder_path!r}")
        cur = match
    return cur


def _index_media_pool(mp: Any) -> Tuple[Dict[str, Any], Dict[str, List[Any]], Dict[str, Any]]:
    by_id: Dict[str, Any] = {}
    by_name: Dict[str, List[Any]] = {}
    by_path: Dict[str, Any] = {}
    for _fpath, _folder, clip in _walk_media_pool(mp):
        uid = _safe(clip.GetUniqueId)
        name = _safe(clip.GetName)
        fpath = _safe(lambda c=clip: c.GetClipProperty("File Path"))
        if uid:
            by_id[str(uid)] = clip
        if name:
            by_name.setdefault(str(name), []).append(clip)
        if isinstance(fpath, str) and fpath:
            by_path[os.path.realpath(fpath)] = clip
            by_path[fpath] = clip
    return by_id, by_name, by_path


def _find_single_mpi(
    mp: Any,
    *,
    media_id: Optional[str] = None,
    media_name: Optional[str] = None,
    media_path: Optional[str] = None,
    index: Optional[Tuple[Dict[str, Any], Dict[str, List[Any]], Dict[str, Any]]] = None,
) -> Any:
    by_id, by_name, by_path = index if index is not None else _index_media_pool(mp)
    if media_id:
        if media_id in by_id:
            return by_id[media_id]
        # Allow unique 6+ char UUID prefix shorthand for convenience
        if len(media_id) >= 6:
            pref = [c for uid, c in by_id.items() if uid.startswith(media_id)]
            if len(pref) == 1:
                return pref[0]
            if len(pref) > 1:
                raise WorkflowError(f"Ambiguous mediaId prefix {media_id!r} ({len(pref)} matches)", code="AMBIGUOUS_TARGET")
        raise WorkflowError(f"MediaPoolItem not found by id={media_id!r}", code="TARGET_NOT_FOUND")
    if media_path:
        abs_p = os.path.abspath(os.path.expanduser(media_path))
        real_p = os.path.realpath(abs_p)
        for key in (media_path, abs_p, real_p):
            if key in by_path:
                return by_path[key]
        raise WorkflowError(f"MediaPoolItem not found by path={media_path!r}", code="TARGET_NOT_FOUND")
    if media_name:
        matches = by_name.get(media_name, [])
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise WorkflowError(
                f"Ambiguous MediaPoolItem name={media_name!r} ({len(matches)} matches); use mediaId or mediaPath",
                code="AMBIGUOUS_TARGET",
            )
        raise WorkflowError(f"MediaPoolItem not found by name={media_name!r}", code="TARGET_NOT_FOUND")
    raise WorkflowError("Specify mediaId, mediaPath, or mediaName", code="INVALID_PARAMS")


def _count_transitions(tl: Any) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for tt in ("video", "audio"):
        tcount = int(_safe(lambda t=tt: tl.GetTrackCount(t), 0) or 0)
        for ti in range(1, tcount + 1):
            items = _iter_values(_safe(lambda t=tt, i=ti: tl.GetItemListInTrack(t, i)))
            tr = sum(1 for it in items if _is_transition_item(it))
            if tr:
                counts[f"{tt[0].upper()}{ti}"] = tr
    return counts


def _video_track_snapshot(tl: Any) -> Dict[str, Dict[str, Any]]:
    snap: Dict[str, Dict[str, Any]] = {}
    tcount = int(_safe(lambda: tl.GetTrackCount("video"), 0) or 0)
    for ti in range(1, tcount + 1):
        for it in _iter_values(_safe(lambda i=ti: tl.GetItemListInTrack("video", i))):
            uid = _safe(it.GetUniqueId)
            if not uid:
                continue
            props = _safe(it.GetProperties) or {}
            snap[str(uid)] = {
                "track": f"V{ti}",
                "name": _safe(it.GetName),
                "start": _safe(it.GetStart),
                "end": _safe(it.GetEnd),
                "leftOffset": _safe(it.GetLeftOffset),
                "sourceStart": _safe(it.GetSourceStartFrame),
                "sourceEnd": _safe(it.GetSourceEndFrame),
                "ZoomX": props.get("ZoomX"),
                "ZoomY": props.get("ZoomY"),
                "Pan": props.get("Pan"),
                "Tilt": props.get("Tilt"),
            }
    return snap


def _parse_ratio_fps(rate_str: Any) -> Optional[float]:
    if not rate_str:
        return None
    s = str(rate_str).strip()
    if "/" in s:
        num_s, den_s = s.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
            if den != 0 and num > 0:
                return round(num / den, 4)
        except ValueError:
            return None
    try:
        v = float(s)
        return round(v, 4) if v > 0 else None
    except ValueError:
        return None


def _ffprobe_info(path: str) -> Optional[Dict[str, Any]]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not os.path.isfile(path):
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,avg_frame_rate,r_frame_rate,nb_frames,duration:format=duration",
                "-of",
                "json",
                path,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "{}")
        streams = data.get("streams") or []
        if not streams:
            return None
        st = streams[0]
        fmt = data.get("format") or {}
        # Prefer avg_frame_rate over r_frame_rate (r_frame_rate can be 90000/1 on VFR media)
        fps = _parse_ratio_fps(st.get("avg_frame_rate")) or _parse_ratio_fps(st.get("r_frame_rate"))
        raw_dur = st.get("duration")
        if raw_dur in (None, "", "N/A"):
            raw_dur = fmt.get("duration")
        duration = None
        if raw_dur not in (None, "", "N/A"):
            try:
                duration = float(raw_dur)
            except ValueError:
                duration = None
        return {
            "width": st.get("width"),
            "height": st.get("height"),
            "fps": fps,
            "nbFrames": int(st["nb_frames"]) if str(st.get("nb_frames", "")).isdigit() else None,
            "duration": duration,
        }
    except Exception:
        return None


# ── 1. Conform Audit (always read-only) ──────────────────────────────────────


def op_conform_audit(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    """One-shot read-only conform health check of the current/named timeline."""
    proj = _get_project(resolve)
    tl = _get_timeline(resolve, spec.get("timeline"))
    tl_fps = _timeline_fps(tl, proj)
    settings = _safe(tl.GetSettings) or _safe(proj.GetSettings) or {}
    tl_w = str(settings.get("timelineResolutionWidth", ""))
    tl_h = str(settings.get("timelineResolutionHeight", ""))
    tl_res = f"{tl_w}x{tl_h}" if tl_w and tl_h else None

    offline: List[Dict[str, Any]] = []
    retimed: List[Dict[str, Any]] = []
    reversed_clips: List[Dict[str, Any]] = []
    res_mismatch: List[Dict[str, Any]] = []
    fps_mismatch: List[Dict[str, Any]] = []
    active_takes: List[Dict[str, Any]] = []
    compounds: List[Dict[str, Any]] = []
    transitions = 0
    total_media_clips = 0

    for tt in ("video", "audio"):
        tcount = int(_safe(lambda t=tt: tl.GetTrackCount(t), 0) or 0)
        for ti in range(1, tcount + 1):
            for idx, it in enumerate(_iter_values(_safe(lambda t=tt, i=ti: tl.GetItemListInTrack(t, i)))):
                itype = _safe(it.GetType)
                mpi = _safe(it.GetMediaPoolItem)
                if _is_transition_item(it) or mpi is None:
                    if _is_transition_item(it):
                        transitions += 1
                    continue
                total_media_clips += 1
                entry = {
                    "id": _safe(it.GetUniqueId),
                    "name": _safe(it.GetName),
                    "track": f"{tt[0].upper()}{ti}",
                    "index": idx,
                    "start": _safe(it.GetStart),
                    "end": _safe(it.GetEnd),
                }

                clip_type = _safe(lambda m=mpi: m.GetClipProperty("Type"))
                if _is_compound_clip(clip_type):
                    compounds.append(entry)

                fpath = _safe(lambda m=mpi: m.GetClipProperty("File Path")) or ""
                if not _is_virtual_clip(clip_type):
                    online_status = _safe(lambda m=mpi: m.GetClipProperty("Online Status"))
                    status_lc = str(online_status or "").strip().lower()
                    if status_lc in ("offline", "离线", "オフライン"):
                        offline.append({**entry, "filePath": fpath})
                    elif status_lc in ("online", "在线", "オンライン"):
                        pass
                    else:
                        if not fpath:
                            offline.append({**entry, "filePath": ""})
                        elif isinstance(fpath, str):
                            exists = _image_sequence_exists(fpath) if _is_image_sequence_path(fpath) else os.path.exists(fpath)
                            if not exists:
                                offline.append({**entry, "filePath": fpath})

                if tt == "video":
                    clip_frames = _safe(lambda m=mpi: m.GetClipProperty("Frames"))
                    is_still_item = _is_still_clip(clip_type, fpath if isinstance(fpath, str) else "", clip_frames)
                    spd = _safe(it.GetSpeed)
                    pct = spd.get("Percentage") if isinstance(spd, dict) else None
                    # Detect all non-100% speeds including 0% freeze frames and <0% reversed clips (excluding stills)
                    if not is_still_item and pct is not None and abs(float(pct) - 100.0) > 1e-3:
                        retimed.append({**entry, "percentage": pct})

                    src_s = _safe(it.GetSourceStartFrame)
                    src_e = _safe(it.GetSourceEndFrame)
                    if src_s is not None and src_e is not None and src_s > src_e:
                        reversed_clips.append({**entry, "sourceStart": src_s, "sourceEnd": src_e})

                    c_res = _safe(lambda m=mpi: m.GetClipProperty("Resolution"))
                    if tl_res and c_res and str(c_res) != tl_res:
                        res_mismatch.append({**entry, "clipRes": c_res, "timelineRes": tl_res})

                    c_fps = _safe(lambda m=mpi: m.GetClipProperty("FPS"))
                    if c_fps is not None:
                        cf = _parse_fps(c_fps, tl_fps)
                        if abs(cf - tl_fps) > 0.05:
                            fps_mismatch.append({**entry, "clipFps": cf, "timelineFps": tl_fps})

                    takes = int(_safe(it.GetTakesCount, 0) or 0)
                    if takes > 0:
                        active_takes.append({
                            **entry,
                            "takesCount": takes,
                            "selectedTake": _safe(it.GetSelectedTakeIndex),
                        })

    return {
        "timeline": _safe(tl.GetName),
        "fps": tl_fps,
        "resolution": tl_res,
        "totalMediaClips": total_media_clips,
        "transitions": transitions,
        "summary": {
            "offline": len(offline),
            "retimed": len(retimed),
            "reversed": len(reversed_clips),
            "resolutionMismatch": len(res_mismatch),
            "fpsMismatch": len(fps_mismatch),
            "activeTakes": len(active_takes),
            "compounds": len(compounds),
        },
        "offline": offline[:100],
        "retimed": retimed[:100],
        "reversed": reversed_clips[:100],
        "resolutionMismatch": res_mismatch[:100],
        "fpsMismatch": fps_mismatch[:100],
        "activeTakes": active_takes[:100],
        "compounds": compounds[:50],
    }


# ── 2. AddTake Conform & Finalize ────────────────────────────────────────────


def op_add_take_conform(
    resolve: Any,
    spec: Dict[str, Any],
    *,
    dry_run: bool,
    resolve_target_fn: Callable[[Any, Any], List[Any]],
) -> Dict[str, Any]:
    """Safe AddTake conform / single-timeline clip replacement with audio-unlink & transition checks."""
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    tl = _get_timeline(resolve, spec.get("timeline"))
    tl_fps = _timeline_fps(tl, proj)

    mappings = spec.get("mappings")
    if not isinstance(mappings, list) or not mappings:
        raise WorkflowError("add_take_conform requires non-empty 'mappings' list", code="INVALID_PARAMS")

    unlink_audio = bool(spec.get("unlinkAudio", True))
    select_new = bool(spec.get("selectNewTake", True))
    skip_if_matched = bool(spec.get("skipIfMatched", True))
    allow_tail_fallback = bool(spec.get("allowTailFallback", False))
    restore_still_range = bool(spec.get("restoreStillRange", True))
    color_after = spec.get("colorAfter")
    limit = spec.get("limit")

    mp_index = _index_media_pool(mp)
    transitions_before = _count_transitions(tl)

    planned: List[Dict[str, Any]] = []
    succeeded: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    saved_link_groups: List[List[str]] = []

    processed = 0
    for m_idx, entry in enumerate(mappings):
        if limit is not None and processed >= int(limit):
            break
        if not isinstance(entry, dict):
            failed.append({"mappingIndex": m_idx, "error": "Mapping entry must be an object"})
            continue

        # Locate target timeline items
        target_sel = entry.get("target")
        if target_sel is None:
            if entry.get("clipId"):
                target_sel = {"id": entry["clipId"]}
            elif entry.get("clipName"):
                target_sel = {"name": entry["clipName"], "track": entry.get("track", "video")}
            else:
                failed.append({"mappingIndex": m_idx, "error": "Missing target / clipId / clipName"})
                continue

        try:
            raw_items = resolve_target_fn(tl, target_sel)
        except Exception as exc:
            failed.append({"mappingIndex": m_idx, "target": target_sel, "error": str(exc)})
            continue

        # Filter out transitions / items without MediaPoolItem (AddTake fails or corrupts transitions)
        items = [it for it in raw_items if not _is_transition_item(it) and _safe(it.GetMediaPoolItem) is not None]
        if not items:
            skipped.append({"mappingIndex": m_idx, "target": target_sel, "reason": "no_media_items_after_filtering_transitions"})
            continue

        try:
            new_mpi = _find_single_mpi(
                mp,
                media_id=entry.get("newMediaId"),
                media_name=entry.get("newMediaName"),
                media_path=entry.get("newMediaPath"),
                index=mp_index,
            )
        except Exception as exc:
            failed.append({"mappingIndex": m_idx, "target": target_sel, "error": str(exc)})
            continue

        new_uid = _safe(new_mpi.GetUniqueId)
        new_path = _safe(lambda m=new_mpi: m.GetClipProperty("File Path")) or ""
        new_type = _safe(lambda m=new_mpi: m.GetClipProperty("Type")) or ""
        new_fps = _parse_fps(_safe(lambda m=new_mpi: m.GetClipProperty("FPS")), tl_fps)
        new_start_tc = _safe(lambda m=new_mpi: m.GetClipProperty("Start TC"))

        for it in items:
            if limit is not None and processed >= int(limit):
                break

            uid = _safe(it.GetUniqueId)
            name = _safe(it.GetName)
            cur_mpi = _safe(it.GetMediaPoolItem)
            cur_uid = _safe(cur_mpi.GetUniqueId) if cur_mpi else None
            cur_path = (_safe(lambda m=cur_mpi: m.GetClipProperty("File Path")) if cur_mpi else "") or ""

            if skip_if_matched and (cur_uid == new_uid or (new_path and cur_path and os.path.realpath(cur_path) == os.path.realpath(new_path))):
                skipped.append({"id": uid, "name": name, "reason": "already_conformed"})
                continue

            # Increment `processed` ONLY after `skip_if_matched` so `limit` supports idempotent resume!
            processed += 1

            start_before = _safe(it.GetStart)
            end_before = _safe(it.GetEnd)
            dur_before = _safe(it.GetDuration) or 0
            left_before = _safe(it.GetLeftOffset) or 0

            # Compute startFrame / endFrame
            sf = entry.get("startFrame")
            ef = entry.get("endFrame")
            new_frames = _safe(lambda m=new_mpi: m.GetClipProperty("Frames"))
            is_still = _is_still_clip(new_type, new_path, new_frames)

            # Warn on retimed clips (AddTake returns False when RetimeProcess != 0 or speed != 100%)
            # Note: Resolve reports Percentage == 0.0 for stills; do not false-warn on stills,
            # but DO warn on 0% freeze frames and <0% reversed non-still clips.
            spd = _safe(it.GetSpeed)
            pct = spd.get("Percentage") if isinstance(spd, dict) else None
            warnings: List[str] = []
            negative_offset: Optional[int] = None
            if not is_still and pct is not None and abs(float(pct) - 100.0) > 1e-3:
                warnings.append(f"retimed_clip(percentage={pct}); AddTake may return False")

            if is_still:
                # Stills must pass explicit (start, end) or Resolve truncates them to 250 frames
                # (including when caller provided startFrame without endFrame).
                if sf is None:
                    sf = 0
                if ef is None:
                    ef = int(sf) + int(round(dur_before))
            elif sf is None and ef is None:
                cur_start_tc = _safe(lambda m=cur_mpi: m.GetClipProperty("Start TC")) if cur_mpi else None
                cur_fps = _parse_fps(_safe(lambda m=cur_mpi: m.GetClipProperty("FPS")) if cur_mpi else None, tl_fps)
                p_tc_f = _tc_to_frames(cur_start_tc, cur_fps)
                n_tc_f = _tc_to_frames(new_start_tc, new_fps)
                if p_tc_f is not None and n_tc_f is not None and abs(cur_fps - new_fps) < 0.05:
                    # Scale left_before (timeline FPS) -> source clip FPS before combining with Start TC!
                    left_in_src = float(left_before) * (cur_fps / tl_fps)
                    calc_left = int(round(p_tc_f + left_in_src - n_tc_f))
                    if calc_left >= 0:
                        sf = calc_left
                        ef = calc_left + int(round(dur_before * (new_fps / tl_fps)))
                    else:
                        negative_offset = calc_left
                        warnings.append(
                            f"negative_start_tc_offset(calc_left={calc_left}); new media starts after proxy in-point"
                        )
                elif entry.get("useLeftOffset"):
                    sf = int(round(float(left_before) * (new_fps / tl_fps)))
                    ef = sf + int(round(dur_before * (new_fps / tl_fps)))

            # Deduplicate `[it] + linked` by UID (in case Resolve's GetLinkedItems() includes `it`)
            linked = _iter_values(_safe(it.GetLinkedItems))
            seen_link_keys: Set[str] = set()
            link_group_objs: List[Any] = []
            linked_ids: List[str] = []
            for obj in [it] + linked:
                ouid = _safe(obj.GetUniqueId)
                k = str(ouid) if ouid else f"obj:{id(obj)}"
                if k in seen_link_keys:
                    continue
                seen_link_keys.add(k)
                link_group_objs.append(obj)
                if ouid:
                    linked_ids.append(str(ouid))

            plan_row: Dict[str, Any] = {
                "id": uid,
                "name": name,
                "start": start_before,
                "end": end_before,
                "leftOffset": left_before,
                "newMediaName": _safe(new_mpi.GetName),
                "newMediaId": new_uid,
                "startFrame": sf,
                "endFrame": ef,
                "isStill": is_still,
                "linkedGroupSize": len(linked_ids),
                "warnings": warnings,
            }

            if dry_run:
                planned.append(plan_row)
                continue

            if negative_offset is not None and not allow_tail_fallback:
                failed.append({
                    **plan_row,
                    "error": f"Computed negative startFrame ({negative_offset}); new media starts after proxy in-point (pass allowTailFallback=true or explicit startFrame to override)",
                })
                continue

            # Unlink the full audio link group before AddTake so linked audio is not overwritten
            unlinked = False
            if unlink_audio and len(link_group_objs) > 1:
                unlinked = bool(_safe(lambda: tl.SetClipsLinked(link_group_objs, False), False))

            if sf is not None and ef is not None:
                ok = bool(it.AddTake(new_mpi, int(sf), int(ef)))
                if not ok and allow_tail_fallback:
                    ok = bool(it.AddTake(new_mpi, int(sf)))
            elif sf is not None:
                ok = bool(it.AddTake(new_mpi, int(sf)))
            else:
                ok = bool(it.AddTake(new_mpi))

            if not ok:
                # Re-link immediately if AddTake refused (and do NOT record in saved_link_groups!)
                if unlinked:
                    _safe(lambda: tl.SetClipsLinked(link_group_objs, True))
                failed.append({**plan_row, "error": "AddTake returned False"})
                continue

            if unlinked:
                saved_link_groups.append(linked_ids)

            selected_idx = None
            if select_new:
                tcount = int(_safe(it.GetTakesCount, 0) or 0)
                if tcount > 0:
                    if bool(_safe(lambda: it.SelectTakeByIndex(tcount), False)):
                        selected_idx = tcount
                    else:
                        warnings.append(f"SelectTakeByIndex({tcount}) returned False")

            if color_after:
                _safe(lambda: it.SetClipColor(str(color_after)))

            start_after = _safe(it.GetStart)
            end_after = _safe(it.GetEnd)

            # Resolve 21.2.1 clamps 1-frame stills after AddTake/SelectTakeByIndex (e.g. to 1f);
            # auto-restore original [start_before, end_before] via 21.2.1 SetStart/SetEnd
            # using expand-first ordering so the interval never collapses to 0 length.
            still_range_restored = False
            if (
                is_still
                and restore_still_range
                and start_before is not None
                and end_before is not None
                and start_after is not None
                and end_after is not None
                and (start_after != start_before or end_after != end_before)
            ):
                restore_calls_ok = True
                if end_before > end_after:
                    restore_calls_ok = bool(_safe(lambda: it.SetEnd(float(end_before), False, False), False)) and restore_calls_ok
                if start_before < start_after:
                    restore_calls_ok = bool(_safe(lambda: it.SetStart(float(start_before), False, False), False)) and restore_calls_ok
                if start_before > start_after:
                    restore_calls_ok = bool(_safe(lambda: it.SetStart(float(start_before), False, False), False)) and restore_calls_ok
                if end_before < end_after:
                    restore_calls_ok = bool(_safe(lambda: it.SetEnd(float(end_before), False, False), False)) and restore_calls_ok
                start_after = _safe(it.GetStart)
                end_after = _safe(it.GetEnd)
                if start_after == start_before and end_after == end_before:
                    still_range_restored = True
                else:
                    warnings.append(
                        f"still_range_restore_failed(wanted=[{start_before},{end_before}], got=[{start_after},{end_after}], apiOk={restore_calls_ok})"
                    )

            left_after = _safe(it.GetLeftOffset)
            drift = []
            if start_after != start_before:
                drift.append(f"start:{start_before}->{start_after}")
            if end_after != end_before:
                drift.append(f"end:{end_before}->{end_after}")

            row_out: Dict[str, Any] = {
                "id": uid,
                "nameBefore": name,
                "nameAfter": _safe(it.GetName),
                "selectedTake": selected_idx,
                "unlinkedAudio": unlinked,
                "start": start_after,
                "end": end_after,
                "leftOffset": left_after,
                "drift": drift,
                "warnings": warnings,
            }
            if still_range_restored:
                row_out["stillRangeRestored"] = True
            succeeded.append(row_out)

    if dry_run:
        return {
            "dryRun": True,
            "timeline": _safe(tl.GetName),
            "wouldConform": len(planned),
            "skipped": len(skipped),
            "errors": len(failed),
            "transitionsBefore": transitions_before,
            "plan": planned,
            "skippedItems": skipped,
            "errorItems": failed,
        }

    transitions_after = _count_transitions(tl)
    transitions_delta = {
        k: transitions_after.get(k, 0) - transitions_before.get(k, 0)
        for k in set(transitions_before) | set(transitions_after)
        if transitions_after.get(k, 0) != transitions_before.get(k, 0)
    }

    return {
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "succeededCount": len(succeeded),
        "skippedCount": len(skipped),
        "failedCount": len(failed),
        "transitionsBefore": transitions_before,
        "transitionsAfter": transitions_after,
        "transitionsDelta": transitions_delta,
        "savedLinkGroups": saved_link_groups,
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
    }


def op_finalize_takes(
    resolve: Any,
    spec: Dict[str, Any],
    *,
    dry_run: bool,
    resolve_target_fn: Callable[[Any, Any], List[Any]],
) -> Dict[str, Any]:
    """Finalize selected takes on target items (or all take-selectors on timeline) and optionally restore links."""
    tl = _get_timeline(resolve, spec.get("timeline"))
    target_sel = spec.get("target")
    if target_sel is not None:
        candidates = resolve_target_fn(tl, target_sel)
    else:
        candidates = []
        for tt in ("video", "audio"):
            for ti in range(1, int(_safe(lambda t=tt: tl.GetTrackCount(t), 0) or 0) + 1):
                candidates.extend(_iter_values(_safe(lambda t=tt, i=ti: tl.GetItemListInTrack(t, i))))

    with_takes = [it for it in candidates if int(_safe(it.GetTakesCount, 0) or 0) > 0]
    color_after = spec.get("colorAfter")
    restore_groups = spec.get("restoreLinkGroups") or []

    if dry_run:
        return {
            "dryRun": True,
            "timeline": _safe(tl.GetName),
            "wouldFinalize": len(with_takes),
            "wouldRestoreLinkGroups": len(restore_groups),
            "items": [
                {
                    "id": _safe(it.GetUniqueId),
                    "name": _safe(it.GetName),
                    "takesCount": _safe(it.GetTakesCount),
                    "selectedTake": _safe(it.GetSelectedTakeIndex),
                }
                for it in with_takes
            ],
        }

    finalized = 0
    failed = []
    for it in with_takes:
        if bool(_safe(it.FinalizeTake, False)):
            finalized += 1
            if color_after:
                _safe(lambda x=it: x.SetClipColor(str(color_after)))
        else:
            failed.append({"id": _safe(it.GetUniqueId), "name": _safe(it.GetName)})

    # Restore saved link groups by uniqueId
    restored_groups = 0
    if restore_groups:
        id_map: Dict[str, Any] = {}
        for tt in ("video", "audio"):
            for ti in range(1, int(_safe(lambda t=tt: tl.GetTrackCount(t), 0) or 0) + 1):
                for it in _iter_values(_safe(lambda t=tt, i=ti: tl.GetItemListInTrack(t, i))):
                    u = _safe(it.GetUniqueId)
                    if u:
                        id_map[str(u)] = it
        for grp in restore_groups:
            objs = [id_map[str(i)] for i in grp if str(i) in id_map]
            if len(objs) >= 2 and bool(_safe(lambda g=objs: tl.SetClipsLinked(g, True), False)):
                restored_groups += 1

    return {
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "finalized": finalized,
        "failed": failed,
        "restoredLinkGroups": restored_groups,
    }


# ── 3. Safe MediaPool ReplaceClip ────────────────────────────────────────────


def _resolve_mpi_probe_fallback(mpi: Any, tl_fps: float = 24.0) -> Optional[Dict[str, Any]]:
    """Build probe-like metadata from Resolve clip properties when file is offline or ffprobe unavailable."""
    raw_fps = _safe(lambda m=mpi: m.GetClipProperty("FPS"))
    raw_frames = _safe(lambda m=mpi: m.GetClipProperty("Frames"))
    raw_res = _safe(lambda m=mpi: m.GetClipProperty("Resolution"))
    fps = _parse_fps(raw_fps, 0.0) if raw_fps not in (None, "") else None
    if fps == 0.0:
        fps = None
    nb_frames: Optional[int] = None
    if raw_frames is not None and str(raw_frames).strip().isdigit():
        nb_frames = int(str(raw_frames).strip())
    else:
        raw_dur = _safe(lambda m=mpi: m.GetClipProperty("Duration"))
        if raw_dur and fps:
            f_est = _tc_to_frames(str(raw_dur), fps)
            if f_est and f_est > 0:
                nb_frames = f_est
    width = height = None
    if isinstance(raw_res, str) and "x" in raw_res:
        parts = raw_res.lower().split("x", 1)
        if parts[0].strip().isdigit() and parts[1].strip().isdigit():
            width, height = int(parts[0].strip()), int(parts[1].strip())
    duration = round(nb_frames / fps, 4) if (nb_frames and fps and fps > 0) else None
    if fps is None and nb_frames is None and duration is None:
        return None
    return {
        "source": "resolve_metadata",
        "width": width,
        "height": height,
        "fps": round(fps, 4) if fps else None,
        "nbFrames": nb_frames,
        "duration": duration,
    }


def op_replace_clip_safe(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    """Global MediaPoolItem replacement with cross-timeline usage audit, ffprobe check & track snapshot."""
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    cur_tl = _safe(proj.GetCurrentTimeline)
    tl_fps = _timeline_fps(cur_tl, proj) if cur_tl is not None else 24.0

    replacements = spec.get("replacements")
    if not isinstance(replacements, list) or not replacements:
        raise WorkflowError("replace_clip_safe requires non-empty 'replacements' list", code="INVALID_PARAMS")

    check_ffprobe = bool(spec.get("checkFfprobe", True))
    allow_mismatch = bool(spec.get("allowMismatch", False))
    mp_index = _index_media_pool(mp)

    # Audit usage across current timeline
    usage_by_mpi_id: Dict[str, List[Dict[str, Any]]] = {}
    reversed_by_mpi_id: Dict[str, List[Dict[str, Any]]] = {}
    if cur_tl is not None:
        tl_name = _safe(cur_tl.GetName)
        for tt in ("video", "audio"):
            for ti in range(1, int(_safe(lambda t=tt: cur_tl.GetTrackCount(t), 0) or 0) + 1):
                for it in _iter_values(_safe(lambda t=tt, i=ti: cur_tl.GetItemListInTrack(t, i))):
                    m = _safe(it.GetMediaPoolItem)
                    if m is None:
                        continue
                    mid = str(_safe(m.GetUniqueId) or "")
                    if not mid:
                        continue
                    usage_by_mpi_id.setdefault(mid, []).append({
                        "timeline": tl_name,
                        "track": f"{tt[0].upper()}{ti}",
                        "id": _safe(it.GetUniqueId),
                        "start": _safe(it.GetStart),
                        "end": _safe(it.GetEnd),
                    })
                    src_s = _safe(it.GetSourceStartFrame)
                    src_e = _safe(it.GetSourceEndFrame)
                    if src_s is not None and src_e is not None and src_s > src_e:
                        reversed_by_mpi_id.setdefault(mid, []).append({
                            "id": _safe(it.GetUniqueId),
                            "track": f"{tt[0].upper()}{ti}",
                            "sourceStart": src_s,
                            "sourceEnd": src_e,
                        })

    # Pass 1: Validate ALL entries before mutating ANY MediaPoolItem.
    validated: List[Tuple[Any, str, bool, Dict[str, Any]]] = []
    for idx, r in enumerate(replacements):
        if not isinstance(r, dict):
            raise WorkflowError(f"Replacement #{idx} must be a JSON object", code="INVALID_PARAMS")
        raw_new = _require(r, "newPath", non_empty_str=True, fix="Provide 'newPath' pointing to an existing media file.")
        new_path = os.path.abspath(os.path.expanduser(raw_new))
        if not os.path.isfile(new_path):
            raise WorkflowError(f"Replacement file does not exist: {new_path}", code="FILE_NOT_FOUND")

        mpi = _find_single_mpi(
            mp,
            media_id=r.get("mediaId"),
            media_name=r.get("mediaName"),
            media_path=r.get("oldPath"),
            index=mp_index,
        )
        mid = str(_safe(mpi.GetUniqueId) or "")
        old_path = _safe(lambda m=mpi: m.GetClipProperty("File Path")) or ""
        preserve = bool(r.get("preserveSubClip", True))

        warnings: List[str] = []
        probe_cmp = None
        if check_ffprobe:
            old_info = _ffprobe_info(old_path) if old_path else None
            if old_info is None:
                old_info = _resolve_mpi_probe_fallback(mpi, tl_fps)
            new_info = _ffprobe_info(new_path)
            probe_cmp = {"old": old_info, "new": new_info}
            if old_info and new_info:
                if old_info.get("fps") and new_info.get("fps") and abs(old_info["fps"] - new_info["fps"]) > 0.05:
                    warnings.append(f"fps_mismatch:{old_info['fps']}->{new_info['fps']}")
                if old_info.get("nbFrames") and new_info.get("nbFrames") and old_info["nbFrames"] != new_info["nbFrames"]:
                    warnings.append(f"frame_count_mismatch:{old_info['nbFrames']}->{new_info['nbFrames']}")
                elif (
                    old_info.get("duration") is not None
                    and new_info.get("duration") is not None
                    and abs(float(old_info["duration"]) - float(new_info["duration"])) > 0.1
                ):
                    warnings.append(
                        f"duration_mismatch:{round(float(old_info['duration']), 3)}s->{round(float(new_info['duration']), 3)}s"
                    )

        cur_usage = len(usage_by_mpi_id.get(mid, []))
        raw_usage = _safe(lambda m=mpi: m.GetClipProperty("Usage"))
        global_usage: Optional[int] = None
        if raw_usage is not None and str(raw_usage).strip().isdigit():
            global_usage = int(str(raw_usage).strip())
            if global_usage > cur_usage:
                warnings.append(f"used_in_other_timelines(globalUsage={global_usage},currentTimelineUsage={cur_usage})")

        revs = reversed_by_mpi_id.get(mid, [])
        if revs:
            warnings.append(f"has_{len(revs)}_reversed_clips_verify_head_tail_frames")

        item_report = {
            "mediaId": mid,
            "name": _safe(mpi.GetName),
            "oldPath": old_path,
            "newPath": new_path,
            "preserveSubClip": preserve,
            "currentTimelineUsage": cur_usage,
            "globalUsage": global_usage,
            "totalTimelinesInProject": int(_safe(proj.GetTimelineCount, 0) or 0),
            "reversedClips": revs,
            "ffprobe": probe_cmp,
            "warnings": warnings,
        }

        if not dry_run:
            blocking = [w for w in warnings if w.startswith(("fps_mismatch", "frame_count_mismatch", "duration_mismatch"))]
            if blocking and not allow_mismatch:
                raise WorkflowError(
                    f"Blocked replace_clip_safe on {item_report['name']!r}: {blocking} (pass allowMismatch=true to override)",
                    code="REPLACE_MISMATCH_BLOCKED",
                    fix="Verify replacement clip FPS/frame count/duration matches original, or pass allowMismatch=true to override.",
                    details={"mediaId": mid, "name": item_report["name"], "mismatches": blocking},
                )

        validated.append((mpi, new_path, preserve, item_report))

    if dry_run:
        return {
            "dryRun": True,
            "note": "ReplaceClip modifies the MediaPoolItem across ALL timelines referencing it; use add_take_conform to affect only one timeline.",
            "wouldReplace": len(validated),
            "plan": [rep for _, _, _, rep in validated],
        }

    # Pass 2: Execute replacements after all entries passed validation.
    snap_before = _video_track_snapshot(cur_tl) if cur_tl is not None else {}
    results: List[Dict[str, Any]] = []
    for mpi, new_path, preserve, item_report in validated:
        ok = bool(mpi.ReplaceClipPreserveSubClip(new_path) if preserve else mpi.ReplaceClip(new_path))
        results.append({**item_report, "ok": ok, "pathAfter": _safe(lambda m=mpi: m.GetClipProperty("File Path"))})

    snap_after = _video_track_snapshot(cur_tl) if cur_tl is not None else {}
    drifts = []
    for uid, before in snap_before.items():
        after = snap_after.get(uid)
        if after is None:
            drifts.append({"id": uid, "kind": "missing_after"})
            continue
        diffs = {
            k: (before[k], after[k])
            for k in ("start", "end", "leftOffset", "sourceStart", "sourceEnd", "ZoomX", "ZoomY", "Pan", "Tilt")
            if before.get(k) != after.get(k)
        }
        if diffs:
            drifts.append({"id": uid, "name": before.get("name"), "diffs": diffs})

    return {
        "dryRun": False,
        "replaced": sum(1 for r in results if r["ok"]),
        "failed": sum(1 for r in results if not r["ok"]),
        "results": results,
        "videoTrackDrifts": drifts,
    }


# ── 4. Safe Batch Append (Collision Check + Chained GetEnd + Resume) ─────────


def _estimate_append_duration_tl(entry: Dict[str, Any], mpi: Any, tl_fps: float) -> float:
    """Estimate appended clip duration in timeline frames, scaling from clip FPS -> timeline FPS."""
    clip_fps = _parse_fps(_safe(lambda m=mpi: m.GetClipProperty("FPS")), tl_fps)
    scale = (tl_fps / clip_fps) if clip_fps > 0 else 1.0
    if entry.get("startFrame") is not None and entry.get("endFrame") is not None:
        src_dur = max(1.0, float(entry["endFrame"]) - float(entry["startFrame"]))
        return max(1.0, src_dur * scale)
    raw_frames = _safe(lambda m=mpi: m.GetClipProperty("Frames"))
    if raw_frames is not None and str(raw_frames).strip().isdigit():
        f_cnt = int(str(raw_frames).strip())
        if f_cnt > 0:
            return max(1.0, float(f_cnt) * scale)
    raw_dur = _safe(lambda m=mpi: m.GetClipProperty("Duration"))
    if raw_dur:
        f_est = _tc_to_frames(str(raw_dur), clip_fps)
        if f_est and f_est > 0:
            return max(1.0, float(f_est) * scale)
    return 1.0


def op_batch_append(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    """Append clips with track-occupancy collision checks, GetEnd chaining, and idempotent resume."""
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    tl = _get_timeline(resolve, spec.get("timeline"))
    tl_fps = _timeline_fps(tl, proj)
    entries = spec.get("clips")
    if not isinstance(entries, list) or not entries:
        raise WorkflowError("batch_append requires non-empty 'clips' list", code="INVALID_PARAMS")

    check_collisions = bool(spec.get("checkCollisions", True))
    chain_from_end = bool(spec.get("chainFromEnd", False))
    skip_existing_starts = bool(spec.get("skipExistingStarts", False))
    chunk_size = max(1, min(int(spec.get("chunkSize", 200)), 250))

    mp_index = _index_media_pool(mp)

    # Index existing intervals per (trackType, trackIndex)
    occupied: Dict[Tuple[str, int], List[Tuple[float, float]]] = {}
    existing_starts: Dict[Tuple[str, int], set] = {}
    for tt in ("video", "audio"):
        for ti in range(1, int(_safe(lambda t=tt: tl.GetTrackCount(t), 0) or 0) + 1):
            ivals = []
            starts = set()
            for it in _iter_values(_safe(lambda t=tt, i=ti: tl.GetItemListInTrack(t, i))):
                s = _safe(it.GetStart)
                e = _safe(it.GetEnd)
                if s is not None and e is not None:
                    ivals.append((float(s), float(e)))
                    starts.add(int(round(float(s))))
            occupied[(tt, ti)] = ivals
            existing_starts[(tt, ti)] = starts

    tl_end_default = float(_safe(tl.GetEndFrame, 0) or 0)
    plan_cursors: Dict[Tuple[str, int], float] = {}

    plan: List[Dict[str, Any]] = []
    collisions: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    resolved_infos: List[Tuple[Dict[str, Any], Tuple[str, int]]] = []

    for idx, entry in enumerate(entries):
        if isinstance(entry, str):
            entry = {"mediaName": entry}
        if not isinstance(entry, dict):
            raise WorkflowError(f"Clip entry #{idx} must be a JSON object or string", code="INVALID_PARAMS")
        mpi = _find_single_mpi(
            mp,
            media_id=entry.get("mediaId") or entry.get("id"),
            media_name=entry.get("mediaName") or entry.get("name"),
            media_path=entry.get("mediaPath"),
            index=mp_index,
        )
        ti = int(entry.get("trackIndex", 1))
        raw_mtype = entry.get("mediaType")
        clip_type = str(_safe(lambda m=mpi: m.GetClipProperty("Type")) or "").strip().lower()
        clip_path = str(_safe(lambda m=mpi: m.GetClipProperty("File Path")) or "")
        clip_frames = _safe(lambda m=mpi: m.GetClipProperty("Frames"))

        if raw_mtype is not None:
            mtype = int(raw_mtype)
            tt = "audio" if mtype == 2 else "video"
            check_tracks = [(tt, ti)]
        else:
            if clip_type == "audio":
                tt = "audio"
                check_tracks = [("audio", ti)]
            elif _is_still_clip(clip_type, clip_path, clip_frames):
                tt = "video"
                check_tracks = [("video", ti)]
            else:
                # Unset mediaType appends both video and audio in Resolve — check BOTH tracks!
                tt = "video"
                check_tracks = [("video", ti), ("audio", ti)]

        track_key = (tt, ti)
        rec = entry.get("recordFrame")
        if rec is None and chain_from_end:
            eff_rec: Optional[float] = plan_cursors.get(track_key, tl_end_default)
        elif rec is not None:
            eff_rec = float(rec)
        else:
            eff_rec = None

        if skip_existing_starts and eff_rec is not None and int(round(eff_rec)) in existing_starts.get(track_key, set()):
            skipped.append({"index": idx, "track": f"{tt[0].upper()}{ti}", "recordFrame": eff_rec, "reason": "start_already_present"})
            continue

        est_dur = _estimate_append_duration_tl(entry, mpi, tl_fps)
        if eff_rec is not None:
            rec_f = float(eff_rec)
            rec_end = rec_f + est_dur
            if check_collisions:
                for chk_tt, chk_ti in check_tracks:
                    for os_, oe_ in occupied.get((chk_tt, chk_ti), []):
                        if rec_f < oe_ and rec_end > os_:
                            collisions.append({
                                "index": idx,
                                "mediaName": _safe(mpi.GetName),
                                "track": f"{chk_tt[0].upper()}{chk_ti}",
                                "recordFrame": rec_f,
                                "estimatedEnd": rec_end,
                                "conflictsWith": [os_, oe_],
                            })
                            break
            # Record planned intervals in `occupied` & `existing_starts` to catch intra-batch collisions!
            for chk_tt, chk_ti in check_tracks:
                occupied.setdefault((chk_tt, chk_ti), []).append((rec_f, rec_end))
                existing_starts.setdefault((chk_tt, chk_ti), set()).add(int(round(rec_f)))
            plan_cursors[track_key] = rec_end

        info: Dict[str, Any] = {"mediaPoolItem": mpi}
        for k in ("startFrame", "endFrame", "mediaType", "trackIndex", "recordFrame"):
            if k in entry and entry[k] is not None:
                info[k] = entry[k]
        resolved_infos.append((info, track_key))
        plan.append({
            "index": idx,
            "mediaName": _safe(mpi.GetName),
            "track": f"{tt[0].upper()}{ti}",
            "recordFrame": eff_rec if chain_from_end else rec,
            "estimatedDuration": round(est_dur, 2),
            "startFrame": entry.get("startFrame"),
            "endFrame": entry.get("endFrame"),
            "mediaType": entry.get("mediaType"),
        })

    if dry_run:
        return {
            "dryRun": True,
            "timeline": _safe(tl.GetName),
            "wouldAppend": len(plan),
            "skipped": len(skipped),
            "collisions": collisions,
            "plan": plan[:100],
        }

    if check_collisions and collisions:
        raise WorkflowError(
            f"Aborted batch_append: {len(collisions)} target-track collision(s) detected "
            f"(first: {collisions[0]}). Pass checkCollisions=false to override.",
            code="TRACK_COLLISION",
            details={"collisions": collisions[:25]},
        )

    # Resolve's AppendToTimeline ALWAYS writes to the CURRENT timeline.
    # Switch to `tl` if it differs from the current timeline and restore in `finally`.
    prev_tl = _safe(proj.GetCurrentTimeline)
    switched_tl = False
    tl_key = _obj_key(tl)
    prev_key = _obj_key(prev_tl)
    if prev_tl is None or tl_key != prev_key:
        if not proj.SetCurrentTimeline(tl):
            raise WorkflowError(
                f"Failed to switch current timeline to {_safe(tl.GetName)!r} before AppendToTimeline",
                code="TIMELINE_SWITCH_FAILED",
                retryable=True,
            )
        switched_tl = True

    appended_report: List[Dict[str, Any]] = []
    try:
        if chain_from_end:
            # Sequential placement per track using actual GetEnd() of previous clip (prevents 1-frame rounding gaps)
            live_cursors: Dict[Tuple[str, int], float] = {}
            for info, track_key in resolved_infos:
                cur_info = dict(info)
                if cur_info.get("recordFrame") is None and track_key in live_cursors:
                    cur_info["recordFrame"] = live_cursors[track_key]
                added = _iter_values(mp.AppendToTimeline([cur_info]))
                if not added:
                    raise WorkflowError("AppendToTimeline returned empty while chaining")
                it = added[0]
                s = _safe(it.GetStart)
                e = _safe(it.GetEnd)
                d = _safe(it.GetDuration)
                if e is not None:
                    live_cursors[track_key] = float(e)
                appended_report.append({"id": _safe(it.GetUniqueId), "name": _safe(it.GetName), "start": s, "end": e, "duration": d})
        else:
            raw_infos = [info for info, _ in resolved_infos]
            for i in range(0, len(raw_infos), chunk_size):
                chunk = raw_infos[i : i + chunk_size]
                added = _iter_values(mp.AppendToTimeline(chunk))
                for it in added:
                    appended_report.append({
                        "id": _safe(it.GetUniqueId),
                        "name": _safe(it.GetName),
                        "start": _safe(it.GetStart),
                        "end": _safe(it.GetEnd),
                        "duration": _safe(it.GetDuration),
                    })
    finally:
        if switched_tl and prev_tl is not None:
            _safe(lambda: proj.SetCurrentTimeline(prev_tl))

    return {
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "appended": len(appended_report),
        "skipped": len(skipped),
        "items": appended_report[:100],
    }


# ── 5. Chunked MoveClips with UUID Readback Verification ─────────────────────


def op_batch_move_clips(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    """Move MediaPoolItems in <=60-item batches with independent UUID readback verification."""
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    moves = spec.get("moves")
    if not isinstance(moves, list) or not moves:
        raise WorkflowError("batch_move_clips requires non-empty 'moves' list", code="INVALID_PARAMS")

    chunk_size = max(1, min(int(spec.get("chunkSize", 60)), 60))
    mp_index = _index_media_pool(mp)

    # Pass 1: Validate ALL move entries before moving ANY clips.
    validated: List[Tuple[str, bool, bool, List[Any], Set[str], int]] = []
    for idx, m in enumerate(moves):
        if not isinstance(m, dict):
            raise WorkflowError(f"Move entry #{idx} must be a JSON object", code="INVALID_PARAMS")
        target_path = _require(m, "targetFolder", non_empty_str=True)
        create_folder = bool(m.get("createFolder", True))
        clip_objs = []
        for cid in m.get("clipIds") or []:
            clip_objs.append(_find_single_mpi(mp, media_id=str(cid), index=mp_index))
        for cname in m.get("clipNames") or []:
            clip_objs.append(_find_single_mpi(mp, media_name=str(cname), index=mp_index))
        if not clip_objs:
            raise WorkflowError(f"No clips specified for move to {target_path!r}", code="INVALID_PARAMS")

        folder_exists = True
        try:
            _find_folder_by_path(mp, target_path, create=False)
        except WorkflowError:
            folder_exists = False
            if not create_folder:
                raise WorkflowError(
                    f"Target MediaPool folder does not exist and createFolder=false: {target_path!r}",
                    code="FOLDER_NOT_FOUND",
                    fix="Set createFolder=true or create the target bin first.",
                )

        wanted_ids: Set[str] = set()
        unverifiable = 0
        for c in clip_objs:
            u = _safe(c.GetUniqueId)
            if u:
                wanted_ids.add(str(u))
            else:
                unverifiable += 1
        validated.append((target_path, create_folder, folder_exists, clip_objs, wanted_ids, unverifiable))

    # Pass 2: Return dry-run preview OR execute moves.
    report = []
    for target_path, create_folder, folder_exists, clip_objs, wanted_ids, unverifiable in validated:
        if dry_run:
            report.append({
                "targetFolder": target_path,
                "folderExists": folder_exists,
                "wouldCreate": (not folder_exists) and create_folder,
                "clipCount": len(clip_objs),
                "chunks": (len(clip_objs) + chunk_size - 1) // chunk_size,
            })
            continue

        target_folder = _find_folder_by_path(mp, target_path, create=create_folder)
        for i in range(0, len(clip_objs), chunk_size):
            batch = clip_objs[i : i + chunk_size]
            mp.MoveClips(batch, target_folder)

        # Independent UUID readback from target folder (MoveClips can silently skip items)
        landed_ids = {
            str(_safe(c.GetUniqueId))
            for c in _iter_values(_safe(target_folder.GetClipList))
            if _safe(c.GetUniqueId)
        }
        missing = sorted(wanted_ids - landed_ids)
        row: Dict[str, Any] = {
            "targetFolder": target_path,
            "requested": len(clip_objs),
            "verifiedLanded": len(wanted_ids) - len(missing),
            "missingIds": missing,
            "verified": (len(missing) == 0) and (unverifiable == 0),
        }
        if unverifiable:
            row["unverifiableCount"] = unverifiable
        report.append(row)

    return {"dryRun": dry_run, "moves": report}


# ── 6. Safe Batch Render Ranges & Timeline Export (Roundtrip) ────────────────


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
    tl = _get_timeline(resolve, spec.get("timeline"))
    out_path = os.path.abspath(os.path.expanduser(_require(spec, "path", non_empty_str=True)))
    fmt = str(spec.get("format", "otio")).lower()
    if fmt not in EXPORT_FORMAT_MAP:
        raise WorkflowError(
            f"Unsupported export format {fmt!r}; choose from {sorted(EXPORT_FORMAT_MAP)}",
            code="INVALID_PARAMS",
        )
    type_attr, sub_attr = EXPORT_FORMAT_MAP[fmt]
    export_type = getattr(resolve, type_attr, None)
    export_sub = getattr(resolve, sub_attr, None)
    if export_type is None:
        raise WorkflowError(f"Resolve constant {type_attr} unavailable", code="UNSUPPORTED_FORMAT")

    if dry_run:
        return {
            "dryRun": True,
            "timeline": _safe(tl.GetName),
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
        "timeline": _safe(tl.GetName),
        "path": out_path,
        "format": fmt,
        "ok": ok,
        "exists": os.path.isfile(out_path),
        "bytes": os.path.getsize(out_path) if os.path.isfile(out_path) else 0,
    }


def op_batch_render_ranges(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    """Queue safe render jobs with MarkIn==0 safety, MarkOut=end-1, explicit resolution, and no ReplaceExistingFilesInPlace."""
    proj = _get_project(resolve)
    tl = _get_timeline(resolve, spec.get("timeline"))
    preset = spec.get("preset")
    render_mode = spec.get("renderMode")  # 0=Individual clips, 1=Single clip
    target_dir = _require(spec, "targetDir", non_empty_str=True)
    target_dir = os.path.abspath(os.path.expanduser(target_dir))

    base_settings = dict(spec.get("settings") or {})
    warnings: List[str] = []
    if "ReplaceExistingFilesInPlace" in base_settings:
        base_settings.pop("ReplaceExistingFilesInPlace")
        warnings.append("stripped_ReplaceExistingFilesInPlace_to_prevent_Resolve_SetRenderSettings_False")

    fmt_w = spec.get("formatWidth")
    fmt_h = spec.get("formatHeight")
    if fmt_w is not None:
        base_settings["FormatWidth"] = int(fmt_w)
    if fmt_h is not None:
        base_settings["FormatHeight"] = int(fmt_h)
    # Resolve 21.2.1 roundtrip render settings
    if "renderAtSourceResolution" in spec and spec["renderAtSourceResolution"] is not None:
        base_settings["RenderAtSourceResolution"] = bool(spec["renderAtSourceResolution"])
    if "disableSizingAndBlanking" in spec and spec["disableSizingAndBlanking"] is not None:
        base_settings["DisableSizingAndBlankingOutput"] = bool(spec["disableSizingAndBlanking"])
    if "flatPass" in spec and spec["flatPass"] is not None:
        base_settings["FlatPass"] = int(spec["flatPass"])
    base_settings["TargetDir"] = target_dir

    # Distinguish explicit empty `"jobs": []` (queue 0 jobs cleanly, NEVER render!) from omitted `jobs` (`None` -> `[{}]`).
    jobs_raw = spec.get("jobs")
    if jobs_raw is None:
        jobs: List[Dict[str, Any]] = [{}]
    else:
        if not isinstance(jobs_raw, list):
            raise WorkflowError("'jobs' must be a list of render job objects", code="INVALID_PARAMS")
        jobs = jobs_raw

    start_render = bool(spec.get("startRender", False))
    export_spec = spec.get("exportTimeline")
    if export_spec is not None:
        if not isinstance(export_spec, dict):
            raise WorkflowError("'exportTimeline' must be a JSON object", code="INVALID_PARAMS")
        export_spec = dict(export_spec)
        if "timeline" not in export_spec and spec.get("timeline") is not None:
            export_spec["timeline"] = spec.get("timeline")

    normalized_jobs: List[Dict[str, Any]] = []
    for idx, j in enumerate(jobs):
        if not isinstance(j, dict):
            raise WorkflowError(f"Render job #{idx} must be a JSON object", code="INVALID_PARAMS")
        s = dict(base_settings)
        if j.get("name"):
            s["CustomName"] = str(j["name"])
        mark_in = j.get("markIn")
        mark_out = j.get("markOut")
        end_frame = j.get("endFrame")
        if end_frame is not None:
            ef_int = int(end_frame)
            if ef_int <= 0:
                raise WorkflowError(
                    f"Render job #{idx}: endFrame must be > 0 (got {ef_int})",
                    code="INVALID_PARAMS",
                )
            if mark_out is None:
                mark_out = ef_int - 1  # Resolve MarkOut is inclusive while GetEnd() is exclusive
        if mark_in is not None:
            mi_int = int(mark_in)
            if mi_int < 0:
                raise WorkflowError(f"Render job #{idx}: markIn must be >= 0 (got {mi_int})", code="INVALID_PARAMS")
            mark_in = mi_int
        if mark_out is not None:
            mo_int = int(mark_out)
            if mo_int < 0:
                raise WorkflowError(f"Render job #{idx}: markOut must be >= 0 (got {mo_int})", code="INVALID_PARAMS")
            mark_out = mo_int
        if mark_in is not None and mark_out is not None and mark_in > mark_out:
            raise WorkflowError(
                f"Render job #{idx}: markIn ({mark_in}) > markOut ({mark_out})",
                code="INVALID_PARAMS",
            )
        if mark_in is not None or mark_out is not None:
            s["SelectAllFrames"] = False
            if mark_in is not None:
                s["MarkIn"] = mark_in
            if mark_out is not None:
                s["MarkOut"] = mark_out
        else:
            s.setdefault("SelectAllFrames", True)
        if j.get("settings"):
            extra = dict(j["settings"])
            if "ReplaceExistingFilesInPlace" in extra:
                extra.pop("ReplaceExistingFilesInPlace", None)
                warnings.append(f"stripped_ReplaceExistingFilesInPlace_from_job_{idx}_to_prevent_Resolve_SetRenderSettings_False")
            s.update(extra)
        normalized_jobs.append(s)

    if dry_run:
        out: Dict[str, Any] = {
            "dryRun": True,
            "timeline": _safe(tl.GetName),
            "preset": preset,
            "renderMode": render_mode,
            "targetDir": target_dir,
            "wouldQueueJobs": len(normalized_jobs),
            "startRender": start_render and len(normalized_jobs) > 0,
            "warnings": warnings,
            "jobs": normalized_jobs,
        }
        if export_spec:
            out["exportTimeline"] = op_export_timeline(resolve, export_spec, dry_run=True)
        return out

    if not normalized_jobs:
        result_empty: Dict[str, Any] = {
            "dryRun": False,
            "timeline": _safe(tl.GetName),
            "queuedJobIds": [],
            "started": False,
            "warnings": warnings,
        }
        if export_spec:
            result_empty["exportTimeline"] = op_export_timeline(resolve, export_spec, dry_run=False)
        return result_empty

    os.makedirs(target_dir, exist_ok=True)
    if not proj.SetCurrentTimeline(tl):
        raise WorkflowError(
            f"SetCurrentTimeline({_safe(tl.GetName)!r}) returned False",
            code="TIMELINE_SWITCH_FAILED",
            retryable=True,
        )
    if preset:
        if not proj.LoadRenderPreset(str(preset)):
            raise WorkflowError(f"LoadRenderPreset({preset!r}) returned False", code="RENDER_PRESET_FAILED")
    if render_mode is not None:
        if not proj.SetCurrentRenderMode(int(render_mode)):
            raise WorkflowError(f"SetCurrentRenderMode({render_mode!r}) returned False", code="RENDER_MODE_FAILED")

    queued_ids: List[str] = []
    for idx, s in enumerate(normalized_jobs):
        if not proj.SetRenderSettings(s):
            raise WorkflowError(
                f"SetRenderSettings failed for job #{idx} settings={s}",
                code="RENDER_SETTINGS_FAILED",
                details={"jobIndex": idx, "queuedJobIds": queued_ids},
            )
        jid = proj.AddRenderJob()
        if not jid:
            raise WorkflowError(
                f"AddRenderJob failed for job #{idx} settings={s}",
                code="ADD_RENDER_JOB_FAILED",
                details={"jobIndex": idx, "queuedJobIds": queued_ids},
            )
        queued_ids.append(str(jid))

    started = False
    if start_render and queued_ids:
        started = bool(proj.StartRendering(queued_ids))

    result: Dict[str, Any] = {
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "queuedJobIds": queued_ids,
        "started": started,
        "warnings": warnings,
    }
    if export_spec:
        result["exportTimeline"] = op_export_timeline(resolve, export_spec, dry_run=False)
    return result


# ── 7. Batch Color Space / IDT Setter with Per-Item Readback ─────────────────


def op_set_color_space_batch(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    """Batch write Input Color Space or IDT on MediaPoolItems with mandatory readback verification."""
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    prop = str(spec.get("property", "Input Color Space"))
    if prop not in ("Input Color Space", "IDT"):
        raise WorkflowError("property must be 'Input Color Space' or 'IDT'", code="INVALID_PARAMS")

    items = spec.get("items")
    if not isinstance(items, list) or not items:
        raise WorkflowError("set_color_space_batch requires non-empty 'items' list", code="INVALID_PARAMS")

    mp_index = _index_media_pool(mp)

    # Pass 1: Validate ALL entries before mutating ANY clip.
    validated: List[Tuple[Any, str, Dict[str, Any]]] = []
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise WorkflowError(f"Item #{idx} must be a JSON object", code="INVALID_PARAMS")
        want = _require(entry, "value", str)
        mpi = _find_single_mpi(
            mp,
            media_id=entry.get("mediaId") or entry.get("id"),
            media_name=entry.get("mediaName") or entry.get("name"),
            media_path=entry.get("mediaPath"),
            index=mp_index,
        )
        before = _safe(lambda m=mpi: m.GetClipProperty(prop))
        row = {
            "mediaId": _safe(mpi.GetUniqueId),
            "name": _safe(mpi.GetName),
            "property": prop,
            "before": before,
            "target": want,
        }
        validated.append((mpi, want, row))

    if dry_run:
        return {"dryRun": True, "property": prop, "wouldUpdate": len(validated), "plan": [row for _, _, row in validated]}

    # Pass 2: Execute writes + readback verification.
    results = []
    mismatches = 0
    for mpi, want, row in validated:
        ok = bool(mpi.SetClipProperty(prop, want))
        after = _safe(lambda m=mpi: m.GetClipProperty(prop))
        verified = ok and (after == want)
        if not verified:
            mismatches += 1
        results.append({**row, "ok": ok, "after": after, "verified": verified})

    return {
        "dryRun": False,
        "property": prop,
        "updated": len(results) - mismatches,
        "mismatches": mismatches,
        "results": results,
    }


# ── 8. Resolve 21.2.1 Folder Rename & Compound Decompose ─────────────────────


def op_rename_bin(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    """Rename a MediaPool folder via Resolve 21.2.1 Folder.SetName with readback verification."""
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    folder_path = _require(spec, "path", non_empty_str=True)
    new_name = _require(spec, "name", non_empty_str=True).strip()
    if "/" in new_name or "\\" in new_name:
        raise WorkflowError(
            f"Folder name {new_name!r} must not contain path separators ('/' or '\\\\')",
            code="INVALID_PARAMS",
        )
    parts = [p for p in folder_path.strip("/").split("/") if p]
    if not parts or (len(parts) == 1 and parts[0].lower() == "master"):
        raise WorkflowError("Cannot rename the root 'Master' MediaPool folder", code="INVALID_PARAMS")

    root = _safe(mp.GetRootFolder)
    folder = _find_folder_by_path(mp, folder_path, create=False)
    if root is not None and (
        folder is root or (_safe(lambda: folder.GetUniqueId()) and _safe(lambda: folder.GetUniqueId()) == _safe(lambda: root.GetUniqueId()))
    ):
        raise WorkflowError("Cannot rename the root 'Master' MediaPool folder", code="INVALID_PARAMS")

    old_name = _safe(folder.GetName)
    if dry_run:
        return {"dryRun": True, "path": folder_path, "oldName": old_name, "newName": new_name}
    ok = bool(folder.SetName(new_name))
    after = _safe(folder.GetName)
    return {
        "dryRun": False,
        "path": folder_path,
        "oldName": old_name,
        "newName": new_name,
        "ok": ok,
        "after": after,
        "verified": ok and (after == new_name),
    }


def op_decompose_compound(
    resolve: Any,
    spec: Dict[str, Any],
    *,
    dry_run: bool,
    resolve_target_fn: Callable[[Any, Any], List[Any]],
) -> Dict[str, Any]:
    """Decompose compound clip(s) in place via Resolve 21.2.1 TimelineItem.DecomposeInPlace."""
    tl = _get_timeline(resolve, spec.get("timeline"))
    raw_items = resolve_target_fn(tl, spec.get("target"))
    decompose_linked = bool(spec.get("decomposeLinked", False))

    compounds: List[Tuple[Any, Any, Any, List[str]]] = []
    skipped_non_compounds: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for it in raw_items:
        uid = _safe(it.GetUniqueId)
        name = _safe(it.GetName)
        mpi = _safe(it.GetMediaPoolItem)
        clip_type = _safe(lambda m=mpi: m.GetClipProperty("Type")) if mpi is not None else None
        if mpi is None or not _is_compound_clip(clip_type):
            skipped_non_compounds.append({
                "id": uid,
                "name": name,
                "type": clip_type or _safe(it.GetType),
                "reason": "not_compound_clip",
            })
            continue
        linked_uids: List[str] = []
        if decompose_linked:
            for lk in _iter_values(_safe(it.GetLinkedItems)):
                luid = _safe(lk.GetUniqueId)
                if luid:
                    linked_uids.append(str(luid))
        compounds.append((it, uid, name, linked_uids))

    if skipped_non_compounds:
        warnings.append(f"skipped_{len(skipped_non_compounds)}_non_compound_items")

    if dry_run:
        out_dr: Dict[str, Any] = {
            "dryRun": True,
            "timeline": _safe(tl.GetName),
            "decomposeLinked": decompose_linked,
            "wouldDecompose": len(compounds),
            "targets": [{"id": uid, "name": name} for _, uid, name, _ in compounds],
        }
        if skipped_non_compounds:
            out_dr["skippedNonCompounds"] = skipped_non_compounds
            out_dr["warnings"] = warnings
        return out_dr

    results = []
    already_decomposed: Set[str] = set()
    for it, uid, name, linked_uids in compounds:
        uid_str = str(uid) if uid else None
        if uid_str and uid_str in already_decomposed:
            continue
        ok = bool(it.DecomposeInPlace(decompose_linked))
        if ok:
            if uid_str:
                already_decomposed.add(uid_str)
            if decompose_linked:
                already_decomposed.update(linked_uids)
        results.append({"id": uid, "name": name, "ok": ok})

    out_live: Dict[str, Any] = {
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "decomposed": sum(1 for r in results if r["ok"]),
        "failed": sum(1 for r in results if not r["ok"]),
        "results": results,
    }
    if skipped_non_compounds:
        out_live["skippedNonCompounds"] = skipped_non_compounds
        out_live["warnings"] = warnings
    return out_live
