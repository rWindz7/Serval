from __future__ import annotations

import os
import re
from typing import Any, Dict, Iterator, List, Optional, Tuple

from resolve_core import ServalError, iter_values, live, safe, subfolders, tc_to_frames_or_none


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


def image_sequence_exists(file_path: str) -> bool:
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


def is_still_clip(clip_type: Any, file_path: str = "", frames: Any = None) -> bool:
    t = str(clip_type or "").strip().lower()
    if t in _STILL_TYPES:
        return True
    if file_path and not is_image_sequence_path(file_path):
        ext = os.path.splitext(file_path)[1].lower()
        if ext in _STILL_EXTS and (frames is None or str(frames).strip() in ("", "1")):
            return True
    return False


def is_compound_clip(clip_type: Any) -> bool:
    return str(clip_type or "").strip().lower() in _COMPOUND_TYPES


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


def append_info(mpi: Any, entry: Dict[str, Any]) -> Dict[str, Any]:
    info: Dict[str, Any] = {"mediaPoolItem": mpi}
    for k in ("startFrame", "endFrame", "mediaType", "trackIndex", "recordFrame"):
        if entry.get(k) is not None:
            info[k] = entry[k]
    return info


class MediaPoolIndex:
    def __init__(self, mp: Any) -> None:
        self.by_id: Dict[str, Any] = {}
        self.by_name: Dict[str, List[Any]] = {}
        self.by_path: Dict[str, Any] = {}
        for clip in iter_clips(live(mp.GetRootFolder, "MediaPool.GetRootFolder")):
            uid = safe(clip.GetUniqueId)
            name = safe(clip.GetName)
            fpath = clip_prop(clip, "File Path")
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


def mpi_frames(mpi: Any) -> Optional[int]:
    raw = str(clip_prop(mpi, "Frames")).strip()
    return int(raw) if raw.isdigit() else None


def mpi_duration_frames(mpi: Any, fps: float) -> Optional[int]:
    raw = clip_prop(mpi, "Duration")
    frames = tc_to_frames_or_none(str(raw), fps) if raw else None
    return frames if frames and frames > 0 else None
