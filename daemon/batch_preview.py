from __future__ import annotations

from typing import Any, Dict, Optional

from resolve_core import DependsOnEarlierOp, ServalError, SettledNotFound, previewed_ops

# Earlier ops of a batch that can create, move or rename what a later op looks up.
_MAKES_TARGET = frozenset({
    "add_take_conform", "add_transition", "append_clips", "batch_append", "create_fusion_clip", "create_subtitles", "create_timeline",
    "decompose_compound", "delete_clips", "delete_gaps", "delete_track", "detect_scene_cuts", "duplicate_timeline", "exec", "finalize_takes",
    "import_media", "import_timeline", "insert_fusion_composition", "insert_fusion_generator", "insert_fusion_title", "insert_generator",
    "insert_title", "load_project", "move", "move_items", "rename", "replace_clip_safe", "ripple_silence", "set_speed", "trim",
})
_MAKES_FOLDER = frozenset({"batch_move_clips", "create_bin", "exec", "import_media", "import_timeline", "load_project", "rename_bin"})
MAKES_TRACK = frozenset({"add_track", "append_clips", "batch_append", "create_subtitles", "exec", "load_project"})
MAKES_COMP = frozenset({
    "add_fusion_comp", "create_fusion_clip", "delete_fusion_comp", "exec", "import_fusion_comp", "insert_fusion_composition",
    "insert_fusion_generator", "insert_fusion_title", "load_project", "rename_fusion_comp",
})
_PENDING = {
    "TARGET_NOT_FOUND": (_MAKES_TARGET, {"targetDependsOnEarlierOp": True}),
    "FOLDER_NOT_FOUND": (_MAKES_FOLDER, {"folderDependsOnEarlierOp": True}),
}


def pending_marker(exc: Exception) -> Optional[Dict[str, Any]]:
    """What a preview reports instead of `exc` when an earlier op of the batch may provide what is missing."""
    if isinstance(exc, DependsOnEarlierOp):
        return exc.preview
    if not isinstance(exc, ServalError) or isinstance(exc, SettledNotFound):
        return None
    makers, marker = _PENDING.get(exc.code or "", (frozenset(), {}))
    return marker if previewed_ops() & makers else None
