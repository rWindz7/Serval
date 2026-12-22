import functools
import math
import os
import re

from bridge import NAMES, SELF, read
from errors import ServalError, bad
from resolve_core import abs_path, safe, tc_to_frames_or_none, whole

# Resolve writes the property Type in the language of its interface.
_STILL_TYPES = {"still", "静帧", "静止画", "standbild", "image fixe", "imagen fija"}
_COMPOUND_TYPES = {"compound", "compound clip", "复合", "复合片段", "複合", "複合クリップ"}
_VIRTUAL_TYPES = _COMPOUND_TYPES | {
    "timeline", "multicam", "fusion", "fusion clip", "fusion composition", "generator", "title", "adjustment", "adjustment clip",
    "solid color", "matte", "时间线", "多机位", "生成器", "字幕", "调整片段", "fusion 片段", "タイムライン", "マルチカム",
}
_STILL_EXTS = (
    ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".psd", ".bmp", ".webp", ".heic", ".gif", ".tga", ".exr", ".dpx", ".dng", ".svg", ".avif"
)
_SEQUENCE = re.compile(r"\[(\d+)-(\d+)\]")  # the pool lists a sequence as `a.[0001-0050].exr`


def _is_one_of(types, clip_type):
    return str(clip_type or "").strip().lower() in types


is_compound_clip = functools.partial(_is_one_of, _COMPOUND_TYPES)
is_virtual_clip = functools.partial(_is_one_of, _VIRTUAL_TYPES)


def is_still_clip(props):
    if _is_one_of(_STILL_TYPES, props.get("Type")):
        return True
    path, frames = props.get("File Path"), props.get("Frames")
    if not isinstance(path, str) or not path.lower().endswith(_STILL_EXTS) or _SEQUENCE.search(os.path.basename(path)):
        return False
    return frames is None or str(frames).strip() in ("", "1")


def media_path_exists(path):
    folder, name = os.path.split(path)
    found = _SEQUENCE.search(name)
    if not found:
        return os.path.exists(path)
    head, tail = name[:found.start()], name[found.end():]
    return any(os.path.exists(os.path.join(folder, head + number + tail)) for number in found.groups())


def clip_props(clip):
    return safe(clip.GetClipProperty) or {}


def clip_frame_count(props, fps):
    frames = str(props.get("Frames", "")).strip()
    count = int(frames) if frames.isdigit() else 0
    if not count and fps and fps > 0:
        count = tc_to_frames_or_none(str(props.get("Duration")), fps)
    return count or None


class MediaPoolIndex:
    """All clips of the pool, each as {"id", "name", "clip"}, to look them up by id, name or path."""

    def __init__(self, pool):
        bins = {"clips": ("GetClipList", NAMES | {"clip": SELF})}
        bins["bins"] = ("GetSubFolderList", bins)
        self.rows = list(_in_bins(read(pool, {"root": ("GetRootFolder", bins)})["root"]))
        self.by_id = {row["id"]: row for row in self.rows if row["id"]}

    @functools.cached_property
    def by_path(self):
        found = {}
        props = read([row["clip"] for row in self.rows], {"props": ("GetClipProperty", {"File Path"})})
        for row, got in zip(self.rows, props):
            path = (got["props"] or {}).get("File Path")
            for key in {path, os.path.realpath(path)} if isinstance(path, str) and path else ():
                found.setdefault(key, []).append(row)
        return found

    def find(self, media_id=None, media_name=None, media_path=None):
        if media_id:
            return self._find_id(str(media_id))
        if media_path:
            rows = self.by_path.get(os.path.realpath(abs_path(media_path))) or self.by_path.get(media_path)
            return only_match(rows, f"path={media_path!r}")
        if media_name:
            return only_match(self.named(media_name), f"name={media_name!r}", media_name)
        raise bad("Specify mediaId, mediaPath, or mediaName")

    def named(self, name):
        return [row for row in self.rows if row["name"] == name]

    def find_entry(self, entry):
        if isinstance(entry, str):
            return self.find(media_name=entry)
        return self.find(entry.get("mediaId") or entry.get("id"), entry.get("mediaName") or entry.get("name"), entry.get("mediaPath"))

    def _find_id(self, media_id):
        if media_id in self.by_id:
            return self.by_id[media_id]
        rows = [row for uid, row in self.by_id.items() if uid.startswith(media_id)] if len(media_id) >= 6 else []
        if len(rows) > 1:
            raise ServalError(f"{len(rows)} media ids start with {media_id!r}", "AMBIGUOUS_TARGET", need="unique_media")
        return only_match(rows, f"id={media_id!r}", target={"id": media_id})


def _in_bins(folder):
    if folder:
        yield from folder["clips"] or ()
        for sub in folder["bins"] or ():
            yield from _in_bins(sub)


def only_match(rows, selector, name=None, target=None):
    if not rows:
        raise ServalError(f"MediaPoolItem not found by {selector}", "TARGET_NOT_FOUND", need=("media", target, name))
    if len(rows) > 1:
        raise ServalError(
            f"Ambiguous MediaPoolItem {selector} ({len(rows)} matches); use one of the ids in details.ids",
            "AMBIGUOUS_TARGET",
            details={"ids": [row["id"] for row in rows[:20]]},
            need="unique_media",
        )
    return rows[0]


_INFO_FIELDS = {"startFrame": float, "endFrame": float, "mediaType": whole, "trackIndex": whole, "recordFrame": float}


def append_infos(index, entries):
    """For each entry its clip as {"id", "name", "clip"}, and the info that AppendToTimeline takes."""
    found = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, (str, dict)):
            raise bad(f"Clip entry #{i} must be a JSON object")
        row = index.find_entry(entry)
        info = {"mediaPoolItem": row["clip"]}
        for key, kind in _INFO_FIELDS.items():
            val = None if isinstance(entry, str) else entry.get(key)
            if val is None:
                continue
            if not safe(lambda: math.isfinite(kind(val)) and (key != "trackIndex" or kind(val) >= 1), False):
                raise bad(f"Clip {key!r} must be {'a frame number' if kind is float else 'a whole number from 1'}, got {val!r}")
            info[key] = val if kind is float else kind(val)
        found.append((row, info))
    return found
