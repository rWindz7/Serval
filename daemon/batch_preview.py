from __future__ import annotations

from typing import Any, Dict, FrozenSet, NamedTuple, Optional

from resolve_core import DependsOnEarlierOp, Unmet, abs_path, earlier_ops, selects_by_name

_PROJECT = frozenset({"exec", "load_project"})
_FREES_SLOT = frozenset({
    "create_fusion_clip", "decompose_compound", "delete_clips", "delete_gaps", "delete_track", "insert_fusion_composition",
    "insert_fusion_generator", "insert_fusion_title", "insert_generator", "insert_title", "move", "move_items", "ripple_silence",
    "set_speed", "trim",
})
_CHANGES_LAYOUT = _FREES_SLOT | {"append_clips", "batch_append", "create_subtitles", "detect_scene_cuts"}
_MAKES_COMP = frozenset({"add_fusion_comp", "delete_fusion_comp", "import_fusion_comp", "rename_fusion_comp"})
_TAKES = frozenset({"add_take_conform", "finalize_takes"})
_RENAMES_MEDIA = frozenset({"compound_rename", "replace_clip_safe"})
# The only ops that change what a clip selected by id is or has: every other op leaves it as it is.
_CHANGES_CLIP_ITSELF = _PROJECT | _MAKES_COMP | _TAKES | {"apply_drx", "reset_grades", "set_node_label"}


class _Need(NamedTuple):
    marker: str
    everywhere: FrozenSet[str]
    here: FrozenSet[str] = frozenset()
    by_id: Optional[FrozenSet[str]] = _CHANGES_CLIP_ITSELF  # the only ones that matter for a clip selected by id; None for all


# Per kind of thing an op needs: the earlier ops that may provide it, from anywhere or only on the same timeline.
_NEEDS = {
    "project": _Need("target", _PROJECT),
    "media": _Need("target", _PROJECT | _RENAMES_MEDIA | {"create_fusion_clip", "import_media", "import_timeline"}),
    "unique_media": _Need("target", _PROJECT | _RENAMES_MEDIA),
    "clip": _Need("target", _PROJECT | _RENAMES_MEDIA, _CHANGES_LAYOUT | _TAKES | {"add_transition", "rename"}),
    "clip_name": _Need("target", _PROJECT | _RENAMES_MEDIA, _CHANGES_LAYOUT | _TAKES | {"rename"}, _CHANGES_CLIP_ITSELF | _RENAMES_MEDIA | {"rename"}),
    "range": _Need("target", _PROJECT, _CHANGES_LAYOUT, None),
    "in_point": _Need("target", _PROJECT | {"replace_clip_safe"}, _CHANGES_LAYOUT | _TAKES, None),
    "slot": _Need("target", _PROJECT, _FREES_SLOT),
    "track": _Need("track", _PROJECT, frozenset({"add_track", "append_clips", "batch_append", "create_subtitles"})),
    "compound_track": _Need("track", _PROJECT, _CHANGES_LAYOUT),
    "comp": _Need("comp", _PROJECT, _CHANGES_LAYOUT | _MAKES_COMP),
    "node": _Need("node", _PROJECT, _CHANGES_LAYOUT | {"apply_drx"}),
    "node_label": _Need("node", _PROJECT, _CHANGES_LAYOUT | {"apply_drx"}),
    "unique_node_label": _Need("node", _PROJECT, _CHANGES_LAYOUT | {"apply_drx", "reset_grades", "set_node_label"}),
    "folder": _Need("folder", _PROJECT | {"batch_move_clips", "create_bin", "import_media", "import_timeline", "rename_bin"}),
    "file": _Need("file", frozenset({"exec"})),
}
# Ops that make one thing, and the parameter that names it.
_MAKES_NAMED = {
    "file": {"export_frame": "out", "export_thumbnails": "out", "export_fusion_comp": "path"},
    "media": {"create_timeline": "name", "duplicate_timeline": "name"},
    "node_label": {"set_node_label": "label"},
}


def may_appear(kind: str, target: Any = None, name: Any = None) -> bool:
    """Whether an earlier op of the batch may provide what the previewed op misses, `name` or something of the clips in `target`."""
    _, everywhere, here, by_id = _NEEDS[kind]
    if isinstance(target, dict) and ("id" in target or "ids" in target):
        if by_id is not None and (kind != "clip" or target.keys().isdisjoint({"track", "trackType", "trackIndex"})):
            everywhere, here = everywhere & by_id, here & by_id
    elif selects_by_name(target):
        everywhere, here = everywhere | _RENAMES_MEDIA, here | _TAKES | {"rename"}
    if earlier_ops(everywhere, here):
        return True
    for op, key in _MAKES_NAMED.get(kind, {}).items():
        for spec in earlier_ops({op}):
            made = spec.get(key)
            if made is None or (abs_path(made) if kind == "file" else made) == name:
                return True
    return False


def marker(kind: str) -> Dict[str, Any]:
    return {f"{_NEEDS[kind].marker}DependsOnEarlierOp": True}


def pending_marker(exc: Exception) -> Optional[Dict[str, Any]]:
    """What a preview reports instead of `exc` when an earlier op of the batch may provide what is missing."""
    if isinstance(exc, DependsOnEarlierOp):
        return exc.preview
    if isinstance(exc, Unmet) and may_appear(exc.kind, exc.target, exc.name):
        return marker(exc.kind)
    return None
