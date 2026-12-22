from __future__ import annotations

import math
import os
import re
from typing import Any, Dict, Iterator, List, Optional, Tuple

from resolve_core import (
    ServalError,
    Unmet,
    abs_path,
    iter_values,
    live,
    require_object,
    safe,
    subfolders,
    tc_to_frames_or_none,
    whole,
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


def is_image_sequence_path(file_path: str) -> bool:
    if not file_path:
        return False
    return _IMAGE_SEQ_RE.search(os.path.basename(file_path)) is not None


def media_path_exists(file_path: str) -> bool:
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


def is_still_clip(props: Dict[str, Any]) -> bool:
    if str(props.get("Type") or "").strip().lower() in _STILL_TYPES:
        return True
    fpath = props.get("File Path")
    frames = props.get("Frames")
    if isinstance(fpath, str) and fpath and not is_image_sequence_path(fpath):
        ext = os.path.splitext(fpath)[1].lower()
        if ext in _STILL_EXTS and (frames is None or str(frames).strip() in ("", "1")):
            return True
    return False


def is_compound_clip(clip_type: Any) -> bool:
    return str(clip_type or "").strip().lower() in _COMPOUND_TYPES


def compound_of(item: Any) -> Any:
    getter = getattr(item, "GetCompoundClip", None)
    return safe(getter) if getter is not None else None


def is_virtual_clip(clip_type: Any) -> bool:
    return str(clip_type or "").strip().lower() in _VIRTUAL_CLIP_TYPES


def clip_props(mpi: Any) -> Dict[str, Any]:
    props = safe(lambda: mpi.GetClipProperty())
    return props if isinstance(props, dict) else {}


def clip_prop(mpi: Any, key: str) -> Any:
    return clip_props(mpi).get(key)


def iter_folders(folder: Any, path: str = "Master") -> Iterator[Tuple[str, Any]]:
    if folder is None:
        return
    yield path, folder
    for sub in subfolders(folder):
        yield from iter_folders(sub, f"{path}/{safe(sub.GetName, '?')}")


def iter_clips(root: Any) -> Iterator[Any]:
    for _, folder in iter_folders(root):
        yield from iter_values(live(folder.GetClipList, "Folder.GetClipList"))


def _append_info(mpi: Any, entry: Dict[str, Any]) -> Dict[str, Any]:
    info: Dict[str, Any] = {"mediaPoolItem": mpi}
    for key, kind in (("startFrame", float), ("endFrame", float), ("mediaType", whole), ("trackIndex", whole), ("recordFrame", float)):
        val = entry.get(key)
        if val is None:
            continue
        try:
            number = kind(val)
            valid = math.isfinite(number) and (key != "trackIndex" or number >= 1)
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            wanted = "a frame number" if kind is float else "a whole number from 1"
            raise ServalError(f"Clip {key!r} must be {wanted}, got {val!r}", code="INVALID_PARAMS")
        info[key] = val if kind is float else number
    return info


def append_infos(mp: Any, clips: List[Any]) -> List[Dict[str, Any]]:
    index = MediaPoolIndex(mp)
    entries = [{"mediaName": clip} if isinstance(clip, str) else require_object(clip, f"Clip entry #{i}") for i, clip in enumerate(clips)]
    return [_append_info(index.find_entry(entry), entry) for entry in entries]


def only_match(matches: List[Any], selector: str, wanted: Optional[str] = None) -> Any:
    if not matches:
        raise Unmet(f"MediaPoolItem not found by {selector}", code="TARGET_NOT_FOUND", kind="media", name=wanted)
    if len(matches) > 1:
        raise Unmet(
            f"Ambiguous MediaPoolItem {selector} ({len(matches)} matches); use one of the ids in details.ids",
            code="AMBIGUOUS_TARGET",
            kind="unique_media",
            details={"ids": [safe(c.GetUniqueId) for c in matches[:20]]},
        )
    return matches[0]


class MediaPoolIndex:
    def __init__(self, mp: Any) -> None:
        self.by_id: Dict[str, Any] = {}
        self.by_name: Dict[str, List[Any]] = {}
        self.by_path: Dict[str, List[Any]] = {}
        for clip in iter_clips(live(mp.GetRootFolder, "MediaPool.GetRootFolder")):
            uid = safe(clip.GetUniqueId)
            name = safe(clip.GetName)
            fpath = clip_prop(clip, "File Path")
            if uid:
                self.by_id[str(uid)] = clip
            if name:
                self.by_name.setdefault(str(name), []).append(clip)
            if isinstance(fpath, str) and fpath:
                for key in {fpath, os.path.realpath(fpath)}:
                    self.by_path.setdefault(key, []).append(clip)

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
                    raise Unmet(f"Ambiguous mediaId prefix {media_id!r} ({len(pref)} matches)", code="AMBIGUOUS_TARGET", kind="unique_media")
            raise Unmet(f"MediaPoolItem not found by id={media_id!r}", code="TARGET_NOT_FOUND", kind="media", target={"id": media_id})
        if media_path:
            matches = self.by_path.get(os.path.realpath(abs_path(media_path))) or self.by_path.get(media_path, [])
            return only_match(matches, f"path={media_path!r}")
        if media_name:
            return only_match(self.by_name.get(media_name, []), f"name={media_name!r}", media_name)
        raise ServalError("Specify mediaId, mediaPath, or mediaName", code="INVALID_PARAMS")

    def find_entry(self, entry: Any) -> Any:
        if isinstance(entry, str):
            return self.find(media_name=entry)
        return self.find(
            media_id=entry.get("mediaId") or entry.get("id"),
            media_name=entry.get("mediaName") or entry.get("name"),
            media_path=entry.get("mediaPath"),
        )


def clip_frame_count(props: Dict[str, Any], fps: Optional[float]) -> Optional[int]:
    raw_frames = str(props.get("Frames", "")).strip()
    if raw_frames.isdigit():
        count = int(raw_frames)
        if count > 0:
            return count
    if fps is None or fps <= 0:
        return None
    raw_dur = props.get("Duration")
    frames = tc_to_frames_or_none(str(raw_dur), fps) if raw_dur else None
    return frames if frames and frames > 0 else None
