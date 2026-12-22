from collections import namedtuple

from resolve_core import abs_path, earlier_ops, selects_by_name

_PROJECT = {"exec", "load_project"}
_FREES_SLOT = {
    "create_fusion_clip", "decompose_compound", "delete_clips", "delete_gaps", "delete_track", "insert_fusion_composition",
    "insert_fusion_generator", "insert_fusion_title", "insert_generator", "insert_title", "move", "move_items", "ripple_silence",
    "set_speed", "trim",
}
_CHANGES_LAYOUT = _FREES_SLOT | {"append_clips", "batch_append", "create_subtitles", "detect_scene_cuts"}
_MAKES_COMP = {"add_fusion_comp", "delete_fusion_comp", "import_fusion_comp", "rename_fusion_comp"}
_TAKES = {"add_take_conform", "finalize_takes"}
_RENAMES_MEDIA = {"compound_rename", "replace_clip_safe"}
# The only ops that change what a clip selected by id is or has: every other op leaves it as it is.
_CHANGES_CLIP_ITSELF = _PROJECT | _MAKES_COMP | _TAKES | {"apply_drx", "reset_grades", "set_node_label"}

# Per kind of thing an op needs: the earlier ops that may provide it from anywhere, those that may only on the same timeline, the
# marker for it, and the only ones that matter for a clip selected by id (None for all).
_Need = namedtuple("_Need", "everywhere here marker by_id", defaults=(frozenset(), "target", _CHANGES_CLIP_ITSELF))
_NEEDS = {
    "project": _Need(_PROJECT),
    "media": _Need(_PROJECT | _RENAMES_MEDIA | {"create_fusion_clip", "import_media", "import_timeline"}),
    "unique_media": _Need(_PROJECT | _RENAMES_MEDIA),
    "clip": _Need(_PROJECT | _RENAMES_MEDIA, _CHANGES_LAYOUT | _TAKES | {"add_transition", "rename"}),
    "clip_name": _Need(
        _PROJECT | _RENAMES_MEDIA, _CHANGES_LAYOUT | _TAKES | {"rename"}, by_id=_CHANGES_CLIP_ITSELF | _RENAMES_MEDIA | {"rename"}
    ),
    "range": _Need(_PROJECT, _CHANGES_LAYOUT, by_id=None),
    "in_point": _Need(_PROJECT | {"replace_clip_safe"}, _CHANGES_LAYOUT | _TAKES, by_id=None),
    "slot": _Need(_PROJECT, _FREES_SLOT),
    "track": _Need(_PROJECT, {"add_track", "append_clips", "batch_append", "create_subtitles"}, "track"),
    "compound_track": _Need(_PROJECT, _CHANGES_LAYOUT, "track"),
    "comp": _Need(_PROJECT, _CHANGES_LAYOUT | _MAKES_COMP, "comp"),
    "node": _Need(_PROJECT, _CHANGES_LAYOUT | {"apply_drx"}, "node"),
    "node_label": _Need(_PROJECT, _CHANGES_LAYOUT | {"apply_drx"}, "node"),
    "unique_node_label": _Need(_PROJECT, _CHANGES_LAYOUT | {"apply_drx", "reset_grades", "set_node_label"}, "node"),
    "folder": _Need(
        _PROJECT | {"batch_move_clips", "create_bin", "import_media", "import_timeline", "rename_bin"}, marker="folder"
    ),
    "file": _Need({"exec"}, marker="file"),
}
# Ops that make one thing, and the parameter that names it.
_MAKES_NAMED = {
    "file": {"export_frame": "out", "export_thumbnails": "out", "export_fusion_comp": "path"},
    "media": {"create_timeline": "name", "duplicate_timeline": "name"},
    "node_label": {"set_node_label": "label"},
}

_CHANGES_CLIPS = _NEEDS["clip"].everywhere | _NEEDS["clip"].here | {"add_track", "compound_delete_clips"}
_CHANGES_MEDIA = _NEEDS["media"].everywhere | _MAKES_NAMED["media"].keys() | {"decompose_compound", "rename"}
SWITCHES_TIMELINE = _PROJECT | {
    "create_subtitles", "create_timeline", "detect_scene_cuts", "duplicate_timeline", "import_timeline", "set_timeline",
}


def drop_outdated(known, op, earlier=()):
    """After `op`, removes from `known` what may have changed. Cuts and subtitles appear while the ops after theirs run."""
    if op in _CHANGES_CLIPS or not {"detect_scene_cuts", "create_subtitles"}.isdisjoint(earlier):
        known.clip_names.clear()
    if op in _CHANGES_MEDIA:
        known.media_index = None
    if op in SWITCHES_TIMELINE:
        known.current = None


def may_appear(kind, target=None, name=None):
    """Whether an earlier op of the batch may provide what the previewed op misses, `name` or something of the clips in `target`."""
    everywhere, here, _, by_id = _NEEDS[kind]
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


def marker(kind):
    return {f"{_NEEDS[kind].marker}DependsOnEarlierOp": True}


def pending_marker(exc):
    if getattr(exc, "preview", None):
        return exc.preview
    need = getattr(exc, "need", None)
    return marker(need[0]) if need and may_appear(*need) else None


def would_fail(kind, failed, target=None):
    if not failed:
        return {}
    if may_appear(kind, target):
        return marker(kind)
    return {"ok": False, "wouldExecute": False, "failedCount": len(failed), "failed": failed[:50]}
