from __future__ import annotations

from typing import Any, Dict, Optional

from resolve_core import DependsOnEarlierOp, ServalError, SettledNotFound, previewed_ops

# What earlier ops of a batch can change before a later op runs. A preview sees the project without those changes.
MOVES_CLIPS = frozenset({
    "compound_delete_clips", "create_fusion_clip", "decompose_compound", "delete_clips", "delete_gaps", "delete_track", "exec",
    "insert_fusion_composition", "insert_fusion_generator", "insert_fusion_title", "insert_generator", "insert_title", "load_project",
    "move", "move_items", "ripple_silence", "set_speed", "trim",
})
CHANGES_LAYOUT = MOVES_CLIPS | {"append_clips", "batch_append", "create_subtitles", "detect_scene_cuts"}
_MAKES_TARGET = CHANGES_LAYOUT | {
    "add_take_conform", "add_transition", "compound_rename", "create_timeline", "duplicate_timeline", "finalize_takes", "import_media",
    "import_timeline", "rename", "replace_clip_safe",
}
_MAKES_FOLDER = frozenset({"batch_move_clips", "create_bin", "exec", "import_media", "import_timeline", "load_project", "rename_bin"})
_MAKES_FILE = frozenset({"exec", "export_frame", "export_fusion_comp", "export_thumbnails"})
MAKES_TRACK = frozenset({"add_track", "append_clips", "batch_append", "create_subtitles", "exec", "load_project"})
MAKES_COMP = CHANGES_LAYOUT | {"add_fusion_comp", "delete_fusion_comp", "import_fusion_comp", "rename_fusion_comp"}
MAKES_NODE = CHANGES_LAYOUT | {"apply_drx", "reset_grades", "set_node_label"}
_PENDING = {
    "TARGET_NOT_FOUND": (_MAKES_TARGET, {"targetDependsOnEarlierOp": True}),
    "NOT_COMPOUND_CLIP": (_MAKES_TARGET, {"targetDependsOnEarlierOp": True}),
    "FOLDER_NOT_FOUND": (_MAKES_FOLDER, {"folderDependsOnEarlierOp": True}),
    "FILE_NOT_FOUND": (_MAKES_FILE, {"fileDependsOnEarlierOp": True}),
}


def pending_marker(exc: Exception) -> Optional[Dict[str, Any]]:
    """What a preview reports instead of `exc` when an earlier op of the batch may provide what is missing."""
    if isinstance(exc, DependsOnEarlierOp):
        return exc.preview
    if not isinstance(exc, ServalError) or isinstance(exc, SettledNotFound):
        return None
    makers, marker = _PENDING.get(exc.code or "", (frozenset(), {}))
    return marker if previewed_ops() & makers else None


def out_of_range(message: str, fix: Optional[str] = None) -> ServalError:
    """An error for a position outside a clip or timeline whose range an earlier op of the batch may change."""
    if previewed_ops() & CHANGES_LAYOUT:
        return DependsOnEarlierOp(message, code="INVALID_PARAMS", targetDependsOnEarlierOp=True)
    return ServalError(message, code="INVALID_PARAMS", fix=fix)
