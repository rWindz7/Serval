import difflib
import importlib
from collections import namedtuple

from batch_preview import pending_marker
from errors import ServalError, bad
from item_ops import each
from resolve_core import call, get_timeline, page_guard, safe
from step import declared_names, read_params

# `run` is one of our functions, "module.function", imported at its first use and called with the Step. Or it is a method of Resolve
# that gets the parameters in the order of `params` (see step.read_params). `kind` says what the op works on and how a dry run
# previews it: "clips" and "graphs" list the target clips, "own" is a function that previews itself, and the others ("plain", and the
# methods of "timeline", "project" and "insert") only look up a given timeline and target.
Op = namedtuple("Op", "kind run params")


def _ours(kind, run, *names, **params):
    return {
        name: Op(kind, run if "." in run else f"{run}.{name}", declared)
        for name, declared in (dict.fromkeys(names, "") | params).items()
    }


def _methods(kind, **calls):
    return {name: Op(kind, *text.partition(" ")[::2]) for name, text in calls.items()}


_NAME = "name:text"
_NODE = "|nodeIndex|NodeIndex"
_MARKER = 'frame:int|frameId color?any="Blue" name?any="" note?any="" duration?int=1 customData?any'
_IMAGE = "out:text maxDim?int|max_dim quality?int"
_POSITION = "trackIndex?int startFrame?number "
_COMPOUND = "compound:str/dict "

OPS = {
    **_ours("plain", "timeline_ops", "save_project", "stop_render",
        open_page="page:text",
        load_project=_NAME,
        duplicate_timeline=_NAME,
    ),
    **_ours("own", "timeline_ops", "import_media", "add_render_job", "start_render",
        set_timeline=_NAME,
        create_timeline=_NAME + " timecode?text",
        import_timeline="path:path options?dict importSourceClips?bool interlaceProcessing?bool setProjectSettings?bool",
        create_bin=_NAME + " select?bool=true",
        append_clips="clips:list",
        delete_track="trackType:text trackIndex:int",
        validate_dctl="source:str",
    ),
    **_ours("own", "timeline_ops.set_tracks", "set_track_name", "set_track_enabled", "set_track_locked"),
    **_methods("timeline",
        set_timecode="SetCurrentTimecode tc:text|timecode",
        delete_gaps="DeleteGaps",
        add_track='AddTrack trackType?any="video" subType?text',
    ),
    **_methods("insert",
        insert_title="InsertTitleIntoTimeline " + _NAME,
        insert_fusion_title="InsertFusionTitleIntoTimeline " + _NAME,
        insert_generator="InsertGeneratorIntoTimeline " + _NAME,
        insert_fusion_generator="InsertFusionGeneratorIntoTimeline " + _NAME,
        insert_fusion_composition="InsertFusionCompositionIntoTimeline",
    ),
    **_methods("project",
        refresh_luts="RefreshLUTList",
        load_render_preset="LoadRenderPreset " + _NAME,
        set_render_settings="SetRenderSettings settings:dict",
    ),
    **_ours("plain", "item_ops", add_marker=_MARKER, delete_marker="frame:int|frameId"),
    **_ours("own", "item_ops", "set_clip_color",
        trim="start?number|startFrame end?number|endFrame duration?number leftOffset?number rightOffset?number"
        " linked?bool=true subframe?bool=false",
    ),
    **_ours("clips", "item_ops",
        delete_clips="ripple?bool=false",
        move=_POSITION + "linked?bool=true subframe?bool=false",
        move_items="target:any " + _POSITION + "moveLinkedItems?bool linked?bool subframePrecision?bool subframe?bool",
        set_speed="percentage:int/number pitchCorrection?bool stretchKeyframes?bool ripple?bool",
        set_fades="fadeIn?int|fade_in fadeOut?int|fade_out",
        add_transition='type?any="Cross Dissolve"|transitionType category?any="simple" position?any="end" alignment?any="center"'
        " duration?int",
        add_effect="category:text id:text|effectId",
        normalize_audio="options?dict",
        apply_auto_color="pageGuard?bool=true",
    ),
    **_methods("clips",
        set_properties="SetProperties properties:dict",
        set_enabled="SetClipEnabled enabled:bool",
        rename="SetName " + _NAME,
        ripple_silence="RippleDeleteSilence options?dict",
    ),
    **_methods("graphs",
        set_lut=f"SetLUT node?int=1{_NODE} path:text|lutPath|lut",
        apply_drx="ApplyGradeFromDRX path:path|drxPath gradeMode?int=0",
        set_node_enabled=f"SetNodeEnabled node:int{_NODE} enabled:bool",
        set_node_label=f"SetNodeLabel node:int{_NODE} label:str",
        reset_grades="ResetAllGrades",
    ),
    **_ours("own", "cdl", set_cdl=f"node?any{_NODE} fillMissing?bool=false", apply_cdl_file=f"node?any{_NODE} path:path|cdlPath"),
    **_ours("own", "compound_ops.compound",
        compound_rename=_COMPOUND + _NAME,
        compound_set_track_name=_COMPOUND,
        compound_set_track_enabled=_COMPOUND,
        compound_set_track_locked=_COMPOUND,
        compound_add_marker=_COMPOUND + _MARKER,
        compound_delete_marker=_COMPOUND + "frame?any|frameId",
        compound_delete_clips=_COMPOUND + "target:str/dict ripple?bool=false",
    ),
    **_ours("clips", "fusion_ops", "create_fusion_clip", "add_fusion_comp"),
    **_ours("own", "fusion_ops",
        import_fusion_comp="path:path",
        export_fusion_comp="path:path",
        load_fusion_comp="comp:int/str",
        rename_fusion_comp="comp:int/str " + _NAME,
        delete_fusion_comp="comp:int/str",
        fusion_set_inputs="tool:text inputs:dict time?number",
        fusion_add_tool="id:text inputs?dict time?number",
        fusion_delete_tool="tool:text",
        fusion_connect="from:text to:text",
    ),
    **_ours("own", "wf_media",
        rename_bin="path:text|folderPath " + _NAME,
        batch_move_clips="moves:list chunkSize?int=60",
        batch_append="clips:list checkCollisions?bool=true chainFromEnd?bool=false skipExistingStarts?bool=false chunkSize?int=200",
        set_color_space_batch='items:list property?any="Input Color Space"',
        decompose_compound="decomposeLinked?bool=false",
    ),
    **_ours("own", "wf_replace", replace_clip_safe="replacements:list checkFfprobe?bool=true allowMismatch?bool=false"),
    **_ours("own", "wf_conform", "conform_audit", "finalize_takes",
        add_take_conform="mappings:list skipIfMatched?bool=true unlinkAudio?bool=true selectNewTake?bool=true"
        " allowTailFallback?bool=false restoreStillRange?bool=true",
    ),
    **_ours("own", "wf_render",
        export_timeline='path:path format?any="otio"',
        batch_render_ranges="targetDir:path settings?dict startRender?bool=false formatWidth?int formatHeight?int flatPass?int"
        " renderAtSourceResolution?bool disableSizingAndBlanking?bool",
    ),
    **_ours("own", "frame_cmds.frame", export_frame=_IMAGE + " offset?int"),
    **_ours("own", "frame_cmds.thumbs", export_thumbnails=_IMAGE),
    **_ours("plain", "jobs", "detect_scene_cuts", create_subtitles="options?dict"),
    **_ours("own", "jobs", "clear_transcription",
        transcribe="speakerDetection?bool",
        get_transcription="useNestedClipTranscription?bool=false",
        quick_export="preset:text targetDir?str customName?str videoQuality?any enableUpload?bool",
    ),
    **_ours("own", "lut_files", write_lut_file=_NAME + " content:str", delete_lut_file=_NAME, read_dctl="path:text"),
    **_ours("own", "extras", install_extras=_NAME),
    **_ours("own", "exec_sandbox.run_exec", exec="code:text"),
}
_NEEDS_ONE = {
    "trim": ("start", "end", "duration", "leftOffset", "rightOffset"),
    "move": ("trackIndex", "startFrame"),
    "move_items": ("trackIndex", "startFrame"),
    "set_fades": ("fadeIn", "fadeOut"),
}


def run_op(s):
    name = s.get("op")
    if not isinstance(name, str) or not name:
        raise bad("Each operation needs an 'op' name", 'Pass e.g. {"op": "set_clip_color", "target": "V1:0", "color": "Blue"}.')
    if name not in OPS:
        close = difflib.get_close_matches(name, OPS, n=3, cutoff=0.55)
        fix = f"Did you mean: {', '.join(close)}?" if close else "Check SKILL.md or README.md for supported op names."
        raise ServalError(f"Unknown op: {name!r}", "UNKNOWN_OP", fix, details={"suggestions": close} if close else None)
    if "dryRun" in s and "dry_run" in s and bool(s["dryRun"]) != bool(s["dry_run"]):
        raise bad("Conflicting flags 'dryRun' and 'dry_run'", "Use only 'dryRun'; 'dry_run' is a deprecated alias.")
    op = OPS[name]
    s.repaired = read_params(name, s, "dryRun?bool=false|dry_run " + op.params)
    s.dry = s.dry or s["dryRun"]
    with page_guard(s.resolve, None if s.dry else s.get("requirePage")) as switched:
        try:
            if name in _NEEDS_ONE and s.keys().isdisjoint(_NEEDS_ONE[name]):
                raise bad(f"{name} requires at least one of {', '.join(_NEEDS_ONE[name])}")
            if s.dry and op.kind != "own":
                out = s.planned(s.targets if op.kind in ("clips", "graphs") or "target" in s else None)
            else:
                out = _run(s, op)
            if s.dry and "timeline" in s:
                get_timeline(s, s["timeline"])
        except ServalError as exc:
            pending = pending_marker(exc)
            if pending is None:
                raise
            out = s.planned() | pending
    if s.repaired:
        out["repairedParams"] = s.repaired
    if switched:
        out["pageGuarded"] = str(s["requirePage"]).lower()
    return out


def _run(s, op):
    module, _, function = op.run.rpartition(".")
    if module:
        return getattr(importlib.import_module(module), function)(s)
    args = [s[name] for name in declared_names(op.params) if name in s]
    if op.kind in ("clips", "graphs"):
        return each(s.targets, lambda obj: call(obj, op.run, *args), graphs=op.kind == "graphs")
    got = call(s.project if op.kind == "project" else s.timeline, op.run, *args)
    if op.kind == "insert":
        return {"ok": got is not None, "id": safe(got.GetUniqueId) if got else None}
    return {"ok": bool(got)}
