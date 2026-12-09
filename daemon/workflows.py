from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from resolve_core import (
    ServalError,
    _as_current_timeline,
    _find_folder_by_path,
    _get_project,
    _get_timeline,
    _iter_values,
    _parse_fps,
    _require,
    _require_list,
    _require_object,
    _resolve_target_items,
    _safe,
    _subfolders,
    _tc_to_frames_or_none,
    _timeline_fps,
    _timeline_items,
    _track_label,
    _tracks,
)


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
    itype = _safe(it.GetType)
    if itype is not None:
        return str(itype).strip().lower() == "transition"
    return _safe(it.GetMediaPoolItem) is None


def _clip_prop(mpi: Any, key: str) -> Any:
    return _safe(lambda: mpi.GetClipProperty(key))


def _walk_media_pool(mp: Any) -> List[Tuple[str, Any, Any]]:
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


class MediaPoolIndex:
    def __init__(self, mp: Any) -> None:
        self.by_id: Dict[str, Any] = {}
        self.by_name: Dict[str, List[Any]] = {}
        self.by_path: Dict[str, Any] = {}
        for _fpath, _folder, clip in _walk_media_pool(mp):
            uid = _safe(clip.GetUniqueId)
            name = _safe(clip.GetName)
            fpath = _clip_prop(clip, "File Path")
            if uid:
                self.by_id[str(uid)] = clip
            if name:
                self.by_name.setdefault(str(name), []).append(clip)
            if isinstance(fpath, str) and fpath:
                self.by_path[os.path.realpath(fpath)] = clip
                self.by_path[fpath] = clip

    def find(
        self,
        *,
        media_id: Optional[str] = None,
        media_name: Optional[str] = None,
        media_path: Optional[str] = None,
    ) -> Any:
        if media_id:
            if media_id in self.by_id:
                return self.by_id[media_id]
            if len(media_id) >= 6:
                pref = [c for uid, c in self.by_id.items() if uid.startswith(media_id)]
                if len(pref) == 1:
                    return pref[0]
                if len(pref) > 1:
                    raise ServalError(f"Ambiguous mediaId prefix {media_id!r} ({len(pref)} matches)", code="AMBIGUOUS_TARGET")
            raise ServalError(f"MediaPoolItem not found by id={media_id!r}", code="TARGET_NOT_FOUND")
        if media_path:
            abs_p = os.path.abspath(os.path.expanduser(media_path))
            real_p = os.path.realpath(abs_p)
            for key in (media_path, abs_p, real_p):
                if key in self.by_path:
                    return self.by_path[key]
            raise ServalError(f"MediaPoolItem not found by path={media_path!r}", code="TARGET_NOT_FOUND")
        if media_name:
            matches = self.by_name.get(media_name, [])
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise ServalError(
                    f"Ambiguous MediaPoolItem name={media_name!r} ({len(matches)} matches); use mediaId or mediaPath",
                    code="AMBIGUOUS_TARGET",
                )
            raise ServalError(f"MediaPoolItem not found by name={media_name!r}", code="TARGET_NOT_FOUND")
        raise ServalError("Specify mediaId, mediaPath, or mediaName", code="INVALID_PARAMS")

    def find_entry(self, entry: Dict[str, Any]) -> Any:
        return self.find(
            media_id=entry.get("mediaId") or entry.get("id"),
            media_name=entry.get("mediaName") or entry.get("name"),
            media_path=entry.get("mediaPath"),
        )


def _mpi_frames(mpi: Any) -> Optional[int]:
    raw = str(_clip_prop(mpi, "Frames")).strip()
    return int(raw) if raw.isdigit() else None


def _mpi_duration_frames(mpi: Any, fps: float) -> Optional[int]:
    raw = _clip_prop(mpi, "Duration")
    frames = _tc_to_frames_or_none(str(raw), fps) if raw else None
    return frames if frames and frames > 0 else None


def _count_transitions(tl: Any) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for tt, ti, items in _tracks(tl, ("video", "audio")):
        tr = sum(1 for it in items if _is_transition_item(it))
        if tr:
            counts[_track_label(tt, ti)] = tr
    return counts


def _video_track_snapshot(tl: Any) -> Dict[str, Dict[str, Any]]:
    snap: Dict[str, Dict[str, Any]] = {}
    for tt, ti, items in _tracks(tl, ("video",)):
        for it in items:
            uid = _safe(it.GetUniqueId)
            if not uid:
                continue
            props = _safe(it.GetProperties) or {}
            snap[str(uid)] = {
                "track": _track_label(tt, ti),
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


def op_conform_audit(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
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

    for tt, ti, track_items in _tracks(tl, ("video", "audio")):
        for idx, it in enumerate(track_items):
            mpi = _safe(it.GetMediaPoolItem)
            is_transition = _is_transition_item(it)
            if is_transition or mpi is None:
                transitions += is_transition
                continue
            total_media_clips += 1
            entry = {
                "id": _safe(it.GetUniqueId),
                "name": _safe(it.GetName),
                "track": _track_label(tt, ti),
                "index": idx,
                "start": _safe(it.GetStart),
                "end": _safe(it.GetEnd),
            }

            clip_type = _clip_prop(mpi, "Type")
            if _is_compound_clip(clip_type):
                compounds.append(entry)

            fpath = _clip_prop(mpi, "File Path") or ""
            if not _is_virtual_clip(clip_type):
                online_status = _clip_prop(mpi, "Online Status")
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
                clip_frames = _clip_prop(mpi, "Frames")
                is_still_item = _is_still_clip(clip_type, fpath if isinstance(fpath, str) else "", clip_frames)
                spd = _safe(it.GetSpeed)
                pct = spd.get("Percentage") if isinstance(spd, dict) else None
                if not is_still_item and pct is not None and abs(float(pct) - 100.0) > 1e-3:
                    retimed.append({**entry, "percentage": pct})

                src_s = _safe(it.GetSourceStartFrame)
                src_e = _safe(it.GetSourceEndFrame)
                if src_s is not None and src_e is not None and src_s > src_e:
                    reversed_clips.append({**entry, "sourceStart": src_s, "sourceEnd": src_e})

                c_res = _clip_prop(mpi, "Resolution")
                if tl_res and c_res and str(c_res) != tl_res:
                    res_mismatch.append({**entry, "clipRes": c_res, "timelineRes": tl_res})

                c_fps = _clip_prop(mpi, "FPS")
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


class _TakeSource(NamedTuple):
    mpi: Any
    uid: Any
    path: str
    fps: float
    start_tc: Any
    is_still: bool


def _take_source(mpi: Any, tl_fps: float) -> _TakeSource:
    path = _clip_prop(mpi, "File Path") or ""
    clip_type = _clip_prop(mpi, "Type") or ""
    return _TakeSource(
        mpi=mpi,
        uid=_safe(mpi.GetUniqueId),
        path=path,
        fps=_parse_fps(_clip_prop(mpi, "FPS"), tl_fps),
        start_tc=_clip_prop(mpi, "Start TC"),
        is_still=_is_still_clip(clip_type, path, _clip_prop(mpi, "Frames")),
    )


class _TakeOptions(NamedTuple):
    unlink_audio: bool
    select_new: bool
    allow_tail_fallback: bool
    restore_still_range: bool
    color_after: Any


def _mapping_target(entry: Dict[str, Any]) -> Any:
    if entry.get("target") is not None:
        return entry["target"]
    if entry.get("clipId"):
        return {"id": entry["clipId"]}
    if entry.get("clipName"):
        return {"name": entry["clipName"], "track": entry.get("track", "video")}
    return None


def _already_conformed(cur_mpi: Any, src: _TakeSource) -> bool:
    if (_safe(cur_mpi.GetUniqueId) if cur_mpi else None) == src.uid:
        return True
    cur_path = _clip_prop(cur_mpi, "File Path") or ""
    return bool(src.path and cur_path and os.path.realpath(cur_path) == os.path.realpath(src.path))


def _take_range(
    entry: Dict[str, Any],
    cur_mpi: Any,
    src: _TakeSource,
    tl_fps: float,
    dur_before: Any,
    left_offset: Any,
) -> Tuple[Any, Any, Optional[int]]:
    sf = entry.get("startFrame")
    ef = entry.get("endFrame")
    if src.is_still:
        # Stills must pass explicit (start, end) or Resolve truncates them to 250 frames
        # (including when caller provided startFrame without endFrame).
        if sf is None:
            sf = 0
        if ef is None:
            ef = int(sf) + int(round(dur_before))
        return sf, ef, None
    if sf is not None or ef is not None:
        return sf, ef, None
    cur_start_tc = _clip_prop(cur_mpi, "Start TC")
    cur_fps = _parse_fps(_clip_prop(cur_mpi, "FPS"), tl_fps)
    cur_tc_frames = _tc_to_frames_or_none(cur_start_tc, cur_fps)
    new_tc_frames = _tc_to_frames_or_none(src.start_tc, src.fps)
    if cur_tc_frames is not None and new_tc_frames is not None and abs(cur_fps - src.fps) < 0.05:
        sf = int(round(cur_tc_frames + float(left_offset) * (cur_fps / tl_fps) - new_tc_frames))
        if sf < 0:
            return None, None, sf
    elif entry.get("useLeftOffset"):
        sf = int(round(float(left_offset) * (src.fps / tl_fps)))
    else:
        return None, None, None
    return sf, sf + int(round(dur_before * (src.fps / tl_fps))), None


def _link_group(it: Any) -> Tuple[List[Any], List[str]]:
    seen: Set[str] = set()
    objs: List[Any] = []
    ids: List[str] = []
    for obj in [it] + _iter_values(_safe(it.GetLinkedItems)):
        uid = _safe(obj.GetUniqueId)
        key = str(uid) if uid else f"obj:{id(obj)}"
        if key in seen:
            continue
        seen.add(key)
        objs.append(obj)
        if uid:
            ids.append(str(uid))
    return objs, ids


def _add_take(it: Any, mpi: Any, sf: Any, ef: Any, allow_tail_fallback: bool) -> bool:
    if sf is None:
        return bool(it.AddTake(mpi))
    if ef is None:
        return bool(it.AddTake(mpi, int(sf)))
    if bool(it.AddTake(mpi, int(sf), int(ef))):
        return True
    return allow_tail_fallback and bool(it.AddTake(mpi, int(sf)))


def _select_last_take(it: Any, warnings: List[str]) -> Optional[int]:
    tcount = int(_safe(it.GetTakesCount, 0) or 0)
    if tcount <= 0:
        return None
    if bool(_safe(lambda: it.SelectTakeByIndex(tcount), False)):
        return tcount
    warnings.append(f"SelectTakeByIndex({tcount}) returned False")
    return None


def _restore_still_range(it: Any, start_before: Any, end_before: Any, start_after: Any, end_after: Any) -> bool:
    calls_ok = True
    if end_before > end_after:
        calls_ok = bool(_safe(lambda: it.SetEnd(float(end_before), False, False), False)) and calls_ok
    if start_before != start_after:
        calls_ok = bool(_safe(lambda: it.SetStart(float(start_before), False, False), False)) and calls_ok
    if end_before < end_after:
        calls_ok = bool(_safe(lambda: it.SetEnd(float(end_before), False, False), False)) and calls_ok
    return calls_ok


def _plan_take(
    it: Any,
    cur_mpi: Any,
    entry: Dict[str, Any],
    src: _TakeSource,
    tl_fps: float,
) -> Tuple[Dict[str, Any], Tuple[List[Any], List[str]], Optional[int]]:
    start_before = _safe(it.GetStart)
    end_before = _safe(it.GetEnd)
    dur_before = _safe(it.GetDuration) or 0
    left_offset = _safe(it.GetLeftOffset) or 0

    # Warn on retimed clips (AddTake returns False when RetimeProcess != 0 or speed != 100%)
    # Note: Resolve reports Percentage == 0.0 for stills; do not false-warn on stills,
    # but DO warn on 0% freeze frames and <0% reversed non-still clips.
    spd = _safe(it.GetSpeed)
    pct = spd.get("Percentage") if isinstance(spd, dict) else None
    warnings: List[str] = []
    if not src.is_still and pct is not None and abs(float(pct) - 100.0) > 1e-3:
        warnings.append(f"retimed_clip(percentage={pct}); AddTake may return False")

    sf, ef, negative_offset = _take_range(entry, cur_mpi, src, tl_fps, dur_before, left_offset)
    if negative_offset is not None:
        warnings.append(f"negative_start_tc_offset(calc_left={negative_offset}); new media starts after proxy in-point")

    link_group = _link_group(it)
    row = {
        "id": _safe(it.GetUniqueId),
        "name": _safe(it.GetName),
        "start": start_before,
        "end": end_before,
        "leftOffset": left_offset,
        "newMediaName": _safe(src.mpi.GetName),
        "newMediaId": src.uid,
        "startFrame": sf,
        "endFrame": ef,
        "isStill": src.is_still,
        "linkedGroupSize": len(link_group[1]),
        "warnings": warnings,
    }
    return row, link_group, negative_offset


def _apply_take(
    tl: Any,
    it: Any,
    src: _TakeSource,
    plan: Dict[str, Any],
    link_group: Tuple[List[Any], List[str]],
    options: _TakeOptions,
) -> Tuple[bool, Dict[str, Any], Optional[List[str]]]:
    link_objs, linked_ids = link_group
    # Unlink the full audio link group before AddTake so linked audio is not overwritten
    unlinked = False
    if options.unlink_audio and len(link_objs) > 1:
        unlinked = bool(_safe(lambda: tl.SetClipsLinked(link_objs, False), False))

    if not _add_take(it, src.mpi, plan["startFrame"], plan["endFrame"], options.allow_tail_fallback):
        if unlinked:
            _safe(lambda: tl.SetClipsLinked(link_objs, True))
        return False, {**plan, "error": "AddTake returned False"}, None

    warnings = plan["warnings"]
    selected_idx = _select_last_take(it, warnings) if options.select_new else None
    if options.color_after:
        _safe(lambda: it.SetClipColor(str(options.color_after)))

    start_before, end_before = plan["start"], plan["end"]
    start_after = _safe(it.GetStart)
    end_after = _safe(it.GetEnd)

    # Resolve 21.2.1 clamps 1-frame stills after AddTake/SelectTakeByIndex (e.g. to 1f);
    # auto-restore original [start_before, end_before] via 21.2.1 SetStart/SetEnd
    # using expand-first ordering so the interval never collapses to 0 length.
    still_range_restored = False
    if (
        src.is_still
        and options.restore_still_range
        and None not in (start_before, end_before, start_after, end_after)
        and (start_after != start_before or end_after != end_before)
    ):
        calls_ok = _restore_still_range(it, start_before, end_before, start_after, end_after)
        start_after = _safe(it.GetStart)
        end_after = _safe(it.GetEnd)
        if start_after == start_before and end_after == end_before:
            still_range_restored = True
        else:
            warnings.append(
                f"still_range_restore_failed(wanted=[{start_before},{end_before}], got=[{start_after},{end_after}], apiOk={calls_ok})"
            )

    left_after = _safe(it.GetLeftOffset)
    drift = []
    if start_after != start_before:
        drift.append(f"start:{start_before}->{start_after}")
    if end_after != end_before:
        drift.append(f"end:{end_before}->{end_after}")

    row: Dict[str, Any] = {
        "id": plan["id"],
        "nameBefore": plan["name"],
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
        row["stillRangeRestored"] = True
    return True, row, linked_ids if unlinked else None


def _transitions_delta(before: Dict[str, int], after: Dict[str, int]) -> Dict[str, int]:
    return {
        k: after.get(k, 0) - before.get(k, 0)
        for k in set(before) | set(after)
        if after.get(k, 0) != before.get(k, 0)
    }


def op_add_take_conform(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    tl = _get_timeline(resolve, spec.get("timeline"))
    tl_fps = _timeline_fps(tl, proj)
    mappings = _require_list(spec, "mappings", "add_take_conform")
    skip_if_matched = bool(spec.get("skipIfMatched", True))
    options = _TakeOptions(
        unlink_audio=bool(spec.get("unlinkAudio", True)),
        select_new=bool(spec.get("selectNewTake", True)),
        allow_tail_fallback=bool(spec.get("allowTailFallback", False)),
        restore_still_range=bool(spec.get("restoreStillRange", True)),
        color_after=spec.get("colorAfter"),
    )
    limit = spec.get("limit")

    mp_index = MediaPoolIndex(mp)
    transitions_before = _count_transitions(tl)

    planned: List[Dict[str, Any]] = []
    succeeded: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    saved_link_groups: List[List[str]] = []

    take_limit = int(limit) if limit is not None else None
    takes_attempted = 0

    def _take_limit_reached() -> bool:
        return take_limit is not None and takes_attempted >= take_limit

    for m_idx, entry in enumerate(mappings):
        if _take_limit_reached():
            break
        if not isinstance(entry, dict):
            failed.append({"mappingIndex": m_idx, "error": "Mapping entry must be an object"})
            continue
        target_sel = _mapping_target(entry)
        if target_sel is None:
            failed.append({"mappingIndex": m_idx, "error": "Missing target / clipId / clipName"})
            continue
        try:
            raw_items = _resolve_target_items(tl, target_sel)
        except Exception as exc:
            failed.append({"mappingIndex": m_idx, "target": target_sel, "error": str(exc)})
            continue

        # Filter out transitions / items without MediaPoolItem (AddTake fails or corrupts transitions)
        items = [it for it in raw_items if not _is_transition_item(it) and _safe(it.GetMediaPoolItem) is not None]
        if not items:
            skipped.append({"mappingIndex": m_idx, "target": target_sel, "reason": "no_media_items_after_filtering_transitions"})
            continue

        try:
            new_mpi = mp_index.find(
                media_id=entry.get("newMediaId"),
                media_name=entry.get("newMediaName"),
                media_path=entry.get("newMediaPath"),
            )
        except Exception as exc:
            failed.append({"mappingIndex": m_idx, "target": target_sel, "error": str(exc)})
            continue
        src = _take_source(new_mpi, tl_fps)

        for it in items:
            if _take_limit_reached():
                break
            cur_mpi = _safe(it.GetMediaPoolItem)
            if skip_if_matched and _already_conformed(cur_mpi, src):
                skipped.append({"id": _safe(it.GetUniqueId), "name": _safe(it.GetName), "reason": "already_conformed"})
                continue

            takes_attempted += 1
            plan, link_group, negative_offset = _plan_take(it, cur_mpi, entry, src, tl_fps)
            if dry_run:
                planned.append(plan)
                continue
            if negative_offset is not None and not options.allow_tail_fallback:
                failed.append({
                    **plan,
                    "error": f"Computed negative startFrame ({negative_offset}); new media starts after proxy in-point (pass allowTailFallback=true or explicit startFrame to override)",
                })
                continue

            ok, row, saved_ids = _apply_take(tl, it, src, plan, link_group, options)
            if not ok:
                failed.append(row)
                continue
            if saved_ids is not None:
                saved_link_groups.append(saved_ids)
            succeeded.append(row)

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
    return {
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "succeededCount": len(succeeded),
        "skippedCount": len(skipped),
        "failedCount": len(failed),
        "transitionsBefore": transitions_before,
        "transitionsAfter": transitions_after,
        "transitionsDelta": _transitions_delta(transitions_before, transitions_after),
        "savedLinkGroups": saved_link_groups,
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
    }


def op_finalize_takes(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    tl = _get_timeline(resolve, spec.get("timeline"))
    target_sel = spec.get("target")
    if target_sel is not None:
        candidates = _resolve_target_items(tl, target_sel)
    else:
        candidates = _timeline_items(tl, ("video", "audio"))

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

    restored_groups = 0
    if restore_groups:
        id_map: Dict[str, Any] = {}
        for it in _timeline_items(tl, ("video", "audio")):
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


def _resolve_mpi_probe_fallback(mpi: Any, tl_fps: float = 24.0) -> Optional[Dict[str, Any]]:
    raw_fps = _clip_prop(mpi, "FPS")
    raw_res = _clip_prop(mpi, "Resolution")
    fps = _parse_fps(raw_fps, 0.0) if raw_fps not in (None, "") else None
    if fps == 0.0:
        fps = None
    nb_frames = _mpi_frames(mpi)
    if nb_frames is None and fps:
        nb_frames = _mpi_duration_frames(mpi, fps)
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
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    cur_tl = _safe(proj.GetCurrentTimeline)
    tl_fps = _timeline_fps(cur_tl, proj) if cur_tl is not None else 24.0

    replacements = _require_list(spec, "replacements", "replace_clip_safe")

    check_ffprobe = bool(spec.get("checkFfprobe", True))
    allow_mismatch = bool(spec.get("allowMismatch", False))
    mp_index = MediaPoolIndex(mp)

    usage_by_mpi_id: Dict[str, List[Dict[str, Any]]] = {}
    reversed_by_mpi_id: Dict[str, List[Dict[str, Any]]] = {}
    if cur_tl is not None:
        tl_name = _safe(cur_tl.GetName)
        for tt, ti, track_items in _tracks(cur_tl, ("video", "audio")):
            for it in track_items:
                m = _safe(it.GetMediaPoolItem)
                if m is None:
                    continue
                mid = str(_safe(m.GetUniqueId) or "")
                if not mid:
                    continue
                usage_by_mpi_id.setdefault(mid, []).append({
                    "timeline": tl_name,
                    "track": _track_label(tt, ti),
                    "id": _safe(it.GetUniqueId),
                    "start": _safe(it.GetStart),
                    "end": _safe(it.GetEnd),
                })
                src_s = _safe(it.GetSourceStartFrame)
                src_e = _safe(it.GetSourceEndFrame)
                if src_s is not None and src_e is not None and src_s > src_e:
                    reversed_by_mpi_id.setdefault(mid, []).append({
                        "id": _safe(it.GetUniqueId),
                        "track": _track_label(tt, ti),
                        "sourceStart": src_s,
                        "sourceEnd": src_e,
                    })

    validated: List[Tuple[Any, str, bool, Dict[str, Any]]] = []
    for idx, r in enumerate(replacements):
        _require_object(r, f"Replacement #{idx}")
        raw_new = _require(r, "newPath", non_empty_str=True, fix="Provide 'newPath' pointing to an existing media file.")
        new_path = os.path.abspath(os.path.expanduser(raw_new))
        if not os.path.isfile(new_path):
            raise ServalError(f"Replacement file does not exist: {new_path}", code="FILE_NOT_FOUND")

        mpi = mp_index.find(
            media_id=r.get("mediaId"),
            media_name=r.get("mediaName"),
            media_path=r.get("oldPath"),
        )
        mid = str(_safe(mpi.GetUniqueId) or "")
        old_path = _clip_prop(mpi, "File Path") or ""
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
        raw_usage = _clip_prop(mpi, "Usage")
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
                raise ServalError(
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

    snap_before = _video_track_snapshot(cur_tl) if cur_tl is not None else {}
    results: List[Dict[str, Any]] = []
    for mpi, new_path, preserve, item_report in validated:
        ok = bool(mpi.ReplaceClipPreserveSubClip(new_path) if preserve else mpi.ReplaceClip(new_path))
        results.append({**item_report, "ok": ok, "pathAfter": _clip_prop(mpi, "File Path")})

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


def _estimate_append_duration_tl(entry: Dict[str, Any], mpi: Any, tl_fps: float) -> float:
    clip_fps = _parse_fps(_clip_prop(mpi, "FPS"), tl_fps)
    scale = (tl_fps / clip_fps) if clip_fps > 0 else 1.0
    if entry.get("startFrame") is not None and entry.get("endFrame") is not None:
        src_dur = max(1.0, float(entry["endFrame"]) - float(entry["startFrame"]))
        return max(1.0, src_dur * scale)
    frames = _mpi_frames(mpi) or _mpi_duration_frames(mpi, clip_fps)
    return max(1.0, float(frames) * scale) if frames else 1.0


def op_batch_append(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    tl = _get_timeline(resolve, spec.get("timeline"))
    tl_fps = _timeline_fps(tl, proj)
    entries = _require_list(spec, "clips", "batch_append")

    check_collisions = bool(spec.get("checkCollisions", True))
    chain_from_end = bool(spec.get("chainFromEnd", False))
    skip_existing_starts = bool(spec.get("skipExistingStarts", False))
    chunk_size = max(1, min(int(spec.get("chunkSize", 200)), 250))

    mp_index = MediaPoolIndex(mp)

    occupied: Dict[Tuple[str, int], List[Tuple[float, float]]] = {}
    existing_starts: Dict[Tuple[str, int], set] = {}
    for tt, ti, track_items in _tracks(tl, ("video", "audio")):
        ivals = []
        starts = set()
        for it in track_items:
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
            raise ServalError(f"Clip entry #{idx} must be a JSON object or string", code="INVALID_PARAMS")
        mpi = mp_index.find_entry(entry)
        ti = int(entry.get("trackIndex", 1))
        raw_mtype = entry.get("mediaType")
        clip_type = str(_clip_prop(mpi, "Type") or "").strip().lower()
        clip_path = str(_clip_prop(mpi, "File Path") or "")
        clip_frames = _clip_prop(mpi, "Frames")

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
            skipped.append({"index": idx, "track": _track_label(tt, ti), "recordFrame": eff_rec, "reason": "start_already_present"})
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
                                "track": _track_label(chk_tt, chk_ti),
                                "recordFrame": rec_f,
                                "estimatedEnd": rec_end,
                                "conflictsWith": [os_, oe_],
                            })
                            break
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
            "track": _track_label(tt, ti),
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
        raise ServalError(
            f"Aborted batch_append: {len(collisions)} target-track collision(s) detected "
            f"(first: {collisions[0]}). Pass checkCollisions=false to override.",
            code="TRACK_COLLISION",
            details={"collisions": collisions[:25]},
        )

    appended_report: List[Dict[str, Any]] = []
    with _as_current_timeline(proj, tl):
        if chain_from_end:
            live_cursors: Dict[Tuple[str, int], float] = {}
            for info, track_key in resolved_infos:
                cur_info = dict(info)
                if cur_info.get("recordFrame") is None and track_key in live_cursors:
                    cur_info["recordFrame"] = live_cursors[track_key]
                added = _iter_values(mp.AppendToTimeline([cur_info]))
                if not added:
                    raise ServalError("AppendToTimeline returned empty while chaining", code="WORKFLOW_ERROR")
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

    return {
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "appended": len(appended_report),
        "skipped": len(skipped),
        "items": appended_report[:100],
    }


def op_batch_move_clips(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    moves = _require_list(spec, "moves", "batch_move_clips")

    chunk_size = max(1, min(int(spec.get("chunkSize", 60)), 60))
    mp_index = MediaPoolIndex(mp)

    validated: List[Tuple[str, bool, bool, List[Any], Set[str], int]] = []
    for idx, m in enumerate(moves):
        _require_object(m, f"Move entry #{idx}")
        target_path = _require(m, "targetFolder", non_empty_str=True, where="")
        create_folder = bool(m.get("createFolder", True))
        clip_objs = []
        for cid in m.get("clipIds") or []:
            clip_objs.append(mp_index.find(media_id=str(cid)))
        for cname in m.get("clipNames") or []:
            clip_objs.append(mp_index.find(media_name=str(cname)))
        if not clip_objs:
            raise ServalError(f"No clips specified for move to {target_path!r}", code="INVALID_PARAMS")

        folder_exists = True
        try:
            _find_folder_by_path(mp, target_path, create=False)
        except ServalError:
            folder_exists = False
            if not create_folder:
                raise ServalError(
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
    out_path = os.path.abspath(os.path.expanduser(_require(spec, "path", non_empty_str=True, where="")))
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


def op_batch_render_ranges(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = _get_project(resolve)
    tl = _get_timeline(resolve, spec.get("timeline"))
    preset = spec.get("preset")
    render_mode = spec.get("renderMode")  # 0=Individual clips, 1=Single clip
    target_dir = _require(spec, "targetDir", non_empty_str=True, where="")
    target_dir = os.path.abspath(os.path.expanduser(target_dir))

    base_settings = dict(spec.get("settings") or {})
    warnings: List[str] = []
    _strip_replace_in_place(base_settings, warnings, "")

    fmt_w = spec.get("formatWidth")
    fmt_h = spec.get("formatHeight")
    if fmt_w is not None:
        base_settings["FormatWidth"] = int(fmt_w)
    if fmt_h is not None:
        base_settings["FormatHeight"] = int(fmt_h)
    if "renderAtSourceResolution" in spec and spec["renderAtSourceResolution"] is not None:
        base_settings["RenderAtSourceResolution"] = bool(spec["renderAtSourceResolution"])
    if "disableSizingAndBlanking" in spec and spec["disableSizingAndBlanking"] is not None:
        base_settings["DisableSizingAndBlankingOutput"] = bool(spec["disableSizingAndBlanking"])
    if "flatPass" in spec and spec["flatPass"] is not None:
        base_settings["FlatPass"] = int(spec["flatPass"])
    base_settings["TargetDir"] = target_dir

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
        export_spec = dict(_require_object(export_spec, "'exportTimeline'"))
        if "timeline" not in export_spec and spec.get("timeline") is not None:
            export_spec["timeline"] = spec.get("timeline")

    normalized_jobs: List[Dict[str, Any]] = []
    for idx, j in enumerate(jobs):
        _require_object(j, f"Render job #{idx}")
        s = dict(base_settings)
        if j.get("name"):
            s["CustomName"] = str(j["name"])
        mark_in = j.get("markIn")
        mark_out = j.get("markOut")
        end_frame = j.get("endFrame")
        if end_frame is not None:
            ef_int = int(end_frame)
            if ef_int <= 0:
                raise ServalError(
                    f"Render job #{idx}: endFrame must be > 0 (got {ef_int})",
                    code="INVALID_PARAMS",
                )
            if mark_out is None:
                mark_out = ef_int - 1  # Resolve MarkOut is inclusive while GetEnd() is exclusive
        mark_in = _mark_frame(idx, "markIn", mark_in)
        mark_out = _mark_frame(idx, "markOut", mark_out)
        if mark_in is not None and mark_out is not None and mark_in > mark_out:
            raise ServalError(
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
            _strip_replace_in_place(extra, warnings, f"_from_job_{idx}")
            s.update(extra)
        normalized_jobs.append(s)

    def with_export(out: Dict[str, Any]) -> Dict[str, Any]:
        if export_spec:
            out["exportTimeline"] = op_export_timeline(resolve, export_spec, dry_run=dry_run)
        return out

    if dry_run:
        return with_export({
            "dryRun": True,
            "timeline": _safe(tl.GetName),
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
            "timeline": _safe(tl.GetName),
            "queuedJobIds": [],
            "started": False,
            "warnings": warnings,
        })

    os.makedirs(target_dir, exist_ok=True)
    if not proj.SetCurrentTimeline(tl):
        raise ServalError(
            f"SetCurrentTimeline({_safe(tl.GetName)!r}) returned False",
            code="TIMELINE_SWITCH_FAILED",
            retryable=True,
        )
    if preset:
        if not proj.LoadRenderPreset(str(preset)):
            raise ServalError(f"LoadRenderPreset({preset!r}) returned False", code="RENDER_PRESET_FAILED")
    if render_mode is not None:
        if not proj.SetCurrentRenderMode(int(render_mode)):
            raise ServalError(f"SetCurrentRenderMode({render_mode!r}) returned False", code="RENDER_MODE_FAILED")

    queued_ids: List[str] = []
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

    started = False
    if start_render and queued_ids:
        started = bool(proj.StartRendering(queued_ids))

    return with_export({
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "queuedJobIds": queued_ids,
        "started": started,
        "warnings": warnings,
    })


def op_set_color_space_batch(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    prop = str(spec.get("property", "Input Color Space"))
    if prop not in ("Input Color Space", "IDT"):
        raise ServalError("property must be 'Input Color Space' or 'IDT'", code="INVALID_PARAMS")

    items = _require_list(spec, "items", "set_color_space_batch")

    mp_index = MediaPoolIndex(mp)

    validated: List[Tuple[Any, str, Dict[str, Any]]] = []
    for idx, entry in enumerate(items):
        _require_object(entry, f"Item #{idx}")
        want = _require(entry, "value", str, where="")
        mpi = mp_index.find_entry(entry)
        before = _clip_prop(mpi, prop)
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

    results = []
    mismatches = 0
    for mpi, want, row in validated:
        ok = bool(mpi.SetClipProperty(prop, want))
        after = _clip_prop(mpi, prop)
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


def op_rename_bin(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    proj = _get_project(resolve)
    mp = proj.GetMediaPool()
    folder_path = _require(spec, "path", non_empty_str=True, where="")
    new_name = _require(spec, "name", non_empty_str=True, where="").strip()
    if "/" in new_name or "\\" in new_name:
        raise ServalError(
            f"Folder name {new_name!r} must not contain path separators ('/' or '\\\\')",
            code="INVALID_PARAMS",
        )
    parts = [p for p in folder_path.strip("/").split("/") if p]
    if not parts or (len(parts) == 1 and parts[0].lower() == "master"):
        raise ServalError("Cannot rename the root 'Master' MediaPool folder", code="INVALID_PARAMS")

    folder = _find_folder_by_path(mp, folder_path, create=False)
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


def op_decompose_compound(resolve: Any, spec: Dict[str, Any], *, dry_run: bool) -> Dict[str, Any]:
    tl = _get_timeline(resolve, spec.get("timeline"))
    raw_items = _resolve_target_items(tl, spec.get("target"))
    decompose_linked = bool(spec.get("decomposeLinked", False))

    compounds: List[Tuple[Any, Any, Any, List[str]]] = []
    skipped_non_compounds: List[Dict[str, Any]] = []
    for it in raw_items:
        uid = _safe(it.GetUniqueId)
        name = _safe(it.GetName)
        mpi = _safe(it.GetMediaPoolItem)
        clip_type = _clip_prop(mpi, "Type") if mpi is not None else None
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

    skipped_report: Dict[str, Any] = {}
    if skipped_non_compounds:
        skipped_report = {
            "skippedNonCompounds": skipped_non_compounds,
            "warnings": [f"skipped_{len(skipped_non_compounds)}_non_compound_items"],
        }

    if dry_run:
        return {
            "dryRun": True,
            "timeline": _safe(tl.GetName),
            "decomposeLinked": decompose_linked,
            "wouldDecompose": len(compounds),
            "targets": [{"id": uid, "name": name} for _, uid, name, _ in compounds],
            **skipped_report,
        }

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

    return {
        "dryRun": False,
        "timeline": _safe(tl.GetName),
        "decomposed": sum(1 for r in results if r["ok"]),
        "failed": sum(1 for r in results if not r["ok"]),
        "results": results,
        **skipped_report,
    }
