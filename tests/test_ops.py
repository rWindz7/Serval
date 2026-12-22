from __future__ import annotations

import os

from serval_harness import Serval

import batch_preview
import ops
import step

_RESET = "vars(resolve).clear()\nresolve.__init__()"
_V1 = "timeline.GetItemListInTrack('video', 1)[0]"
_HASH = "import hashlib, pickle\nresult = hashlib.md5(pickle.dumps(resolve)).hexdigest()"
_FULL_CDL = {"Slope": "1.1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": 0.9}
_TRACK = {"trackType": "video", "trackIndex": 2}
_READ_ONLY = {"conform_audit", "export_frame", "export_fusion_comp", "export_thumbnails", "read_dctl", "validate_dctl"}


def _rows(s):
    comp_file = s.write("in.comp", "{}")
    new_media = s.write("new.mov", b"media")
    s.write("LUT/look.dctl", "DEFINE_DCTL")
    s.write("LUT/Serval/old.cube", "x")
    two_comps = f"[{_V1}.AddFusionComp() for _ in range(2)]"
    comp = {"target": "V3:0"}
    compound = {"compound": "V2:1"}
    return {
        "conform_audit": {},
        "add_take_conform": {"mappings": [{"target": "V1:0", "newMediaName": "A001_RAW.MOV"}]},
        "finalize_takes": ({"target": "V1:0"}, f"{_V1}.AddTake(project._mpis['raw'], 0, 120)"),
        "replace_clip_safe": {"replacements": [{"mediaName": "A002_REV.mov", "newPath": new_media}], "checkFfprobe": False},
        "batch_append": {"clips": [{"mediaName": "A001_RAW.MOV", "recordFrame": 90000, "startFrame": 0, "endFrame": 24, "mediaType": 1}]},
        "batch_move_clips": {"moves": [{"clipNames": ["A001_RAW.MOV"], "targetFolder": "Master/RAW"}]},
        "export_timeline": {"path": s.path("cut.otio"), "format": "otio"},
        "batch_render_ranges": {"targetDir": s.path("renders"), "jobs": [{"markIn": 0, "markOut": 10}]},
        "set_color_space_batch": {"items": [{"mediaName": "A001_RAW.MOV", "value": "Rec.709"}]},
        "rename_bin": ({"path": "Master/RAW", "name": "Raw"}, "mp.AddSubFolder(mp.GetRootFolder(), 'RAW')"),
        "decompose_compound": {"target": "V2:1"},
        "open_page": {"page": "color"},
        "save_project": {},
        "load_project": {"name": "Conform_Test_Project"},
        "set_timeline": {"name": "Secondary Cut"},
        "create_timeline": {"name": "New"},
        "duplicate_timeline": {"name": "Copy"},
        "set_timecode": {"tc": "01:00:03:00"},
        "import_timeline": {"path": s.path("in.otio")},
        "import_media": {"paths": [new_media]},
        "create_bin": {"name": "Day1"},
        "append_clips": {"clips": ["A001_RAW.MOV"]},
        "add_track": {"trackType": "audio", "subType": "5.1"},
        "delete_track": _TRACK,
        "set_track_name": {**_TRACK, "name": "B-roll"},
        "set_track_enabled": {**_TRACK, "enabled": False},
        "set_track_locked": {**_TRACK, "locked": True},
        "compound_rename": {**compound, "name": "Nested"},
        "compound_set_track_name": {**compound, **_TRACK, "name": "B-roll"},
        "compound_set_track_enabled": {**compound, **_TRACK, "enabled": False},
        "compound_set_track_locked": {**compound, **_TRACK, "locked": True},
        "compound_add_marker": {**compound, "frame": 5},
        "compound_delete_marker": {**compound, "frame": 10},
        "compound_delete_clips": {**compound, "target": "V1:0"},
        "delete_clips": {"target": "V1:0"},
        "delete_gaps": {},
        "trim": {"target": "V1:0", "duration": 24},
        "move": {"target": "V1:0", "startFrame": 90000},
        "move_items": {"target": {"ids": ["v1-0", "v1-1"]}, "trackIndex": 2},
        "set_speed": {"target": "V1:0", "percentage": 50},
        "set_fades": {"target": "V1:0", "fadeIn": 6},
        "add_transition": {"target": "V1:0"},
        "add_effect": {"target": "V1:0", "category": "ofx", "id": "Blur"},
        "set_properties": {"target": "V1:0", "properties": {"ZoomX": 2.0}},
        "set_enabled": {"target": "V1:0", "enabled": False},
        "set_clip_color": {"target": "V1:0", "color": "Teal"},
        "rename": {"target": "V1:0", "name": "Hero"},
        "add_marker": {"frame": 5},
        "delete_marker": {"frame": 48},
        "ripple_silence": {"target": "A1:0"},
        "normalize_audio": {"target": "A1:0"},
        "insert_title": {"name": "Text"},
        "insert_fusion_title": {"name": "Text+"},
        "insert_generator": {"name": "Solid Color"},
        "insert_fusion_composition": {},
        "insert_fusion_generator": {"name": "Noise Gradient"},
        "create_fusion_clip": {"target": "V1:0"},
        "add_fusion_comp": {"target": "V1:0"},
        "import_fusion_comp": {"target": "V1:0", "path": comp_file},
        "export_fusion_comp": {**comp, "path": s.path("out.comp")},
        "load_fusion_comp": ({"target": "V1:0", "comp": 2}, two_comps),
        "rename_fusion_comp": {**comp, "comp": 1, "name": "Lower Third"},
        "delete_fusion_comp": {**comp, "comp": 1},
        "fusion_set_inputs": {**comp, "tool": "Template", "inputs": {"Size": 0.2}},
        "fusion_add_tool": {**comp, "id": "Blur"},
        "fusion_delete_tool": {**comp, "tool": "Template"},
        "fusion_connect": {**comp, "from": "TemplateSize", "to": "MediaOut1.Input"},
        "detect_scene_cuts": {},
        "create_subtitles": {},
        "transcribe": {"target": "V1:0"},
        "clear_transcription": {"target": "V1:0"},
        "get_transcription": {"target": "V1:0"},
        "quick_export": {"preset": "H.264"},
        "set_lut": {"target": "V1:0", "path": "Film/look.cube"},
        "set_cdl": {"target": "V1:0", "cdl": _FULL_CDL},
        "apply_cdl_file": {
            "target": "V1:0",
            "path": s.write("shot.cc", '<ColorCorrection id="x"><SatNode><Saturation>0.8</Saturation></SatNode></ColorCorrection>'),
        },
        "apply_drx": {"target": "V1:0", "path": s.path("still.drx")},
        "apply_auto_color": {"target": "V1:0"},
        "set_node_enabled": {"target": "V1:0", "node": 1, "enabled": False},
        "set_node_label": {"target": "V1:0", "node": 1, "label": "base"},
        "reset_grades": {"target": "V1:0"},
        "write_lut_file": {"name": "look.cube", "content": "LUT_3D_SIZE 2\n"},
        "delete_lut_file": {"name": "old.cube"},
        "read_dctl": {"path": "look.dctl"},
        "refresh_luts": {},
        "install_extras": {"name": "AI Voice Training", "confirmDownload": True},
        "validate_dctl": {"source": "DEFINE_DCTL"},
        "load_render_preset": {"name": "H.264 Master"},
        "set_render_settings": {"settings": {"TargetDir": s.tmp}},
        "add_render_job": {},
        "start_render": {},
        "stop_render": ({}, "project.StartRendering()"),
        "export_frame": {"out": s.path("frame.jpg")},
        "export_thumbnails": {"out": s.path("sheet.jpg")},
        "exec": {"code": "resolve.installs.append('x')"},
    }


def _steps(s, specs):
    res = s.do(specs, "--continue-on-error")
    assert res["ok"], res
    return res["data"]["results"]


def test_every_op_previews_without_changes_then_runs():
    with Serval() as s:
        s.env["SERVAL_LUT_DIR"] = s.path("LUT")
        s.exec("import sys, types\nname = type(resolve).__module__\nsys.modules[name] = types.ModuleType(name)\nvars(sys.modules[name]).update(type(resolve).__init__.__globals__)")
        rows = _rows(s)
        assert set(rows) == set(ops.OPS), set(rows) ^ set(ops.OPS)
        for op, row in rows.items():
            spec, setup = row if isinstance(row, tuple) else (row, "pass")
            state = {"op": "exec", "code": _HASH}
            live = {"op": op, **spec}
            steps = _steps(s, [
                {"op": "exec", "code": _RESET},
                {"op": "exec", "code": setup}, state, {**live, "dryRun": True}, state, live, state,
            ])
            assert [r["ok"] for r in steps] == [True] * 7, (op, steps)
            before, dry, after_dry, after_live = steps[2]["result"], steps[3]["result"], steps[4]["result"], steps[6]["result"]
            assert dry.get("dryRun") is True or op == "conform_audit", (op, dry)
            assert after_dry["result"] == before["result"], f"{op}: dry run changed Resolve"
            assert (after_live["result"] == before["result"]) is (op in _READ_ONLY), f"{op}: effect on Resolve"
        for name in ("cut.otio", "out.comp", "frame.jpg", "sheet.jpg", "LUT/Serval/look.cube"):
            assert os.path.isfile(s.path(name)), name


def test_ops_that_open_another_timeline_are_known():
    """A batch asks for the current timeline again only after one of SWITCHES_TIMELINE."""
    here = {"op": "exec", "code": "result = repr(project.GetCurrentTimeline())"}
    with Serval() as s:
        s.env["SERVAL_LUT_DIR"] = s.path("LUT")
        switched = set()
        for op, row in _rows(s).items():
            spec, setup = row if isinstance(row, tuple) else (row, "pass")
            steps = _steps(s, [{"op": "exec", "code": _RESET}, {"op": "exec", "code": setup}, here, {"op": op, **spec}, here])
            switched |= {op} if steps[2]["result"] != steps[4]["result"] else set()
        assert {"create_timeline", "set_timeline"} < switched <= batch_preview.SWITCHES_TIMELINE, switched


def test_only_the_last_argument_of_a_resolve_method_can_be_missing():
    for name, op in ops.OPS.items():
        if "." not in op.run:
            declared = step._DECLARED.findall(op.params)
            assert all(mark == ":" or default for _, mark, _, default, _ in declared[:-1]), name


def _on_fresh_mock(s, patch, spec):
    return _steps(s, [{"op": "exec", "code": _RESET}, {"op": "exec", "code": patch}, spec])[2]


def test_refused_resolve_calls_fail_the_step():
    with Serval() as s:
        new_media = s.write("new.mov", b"media")
        two_clips = {"op": "append_clips", "clips": ["A001_RAW.MOV", "A002_REV.mov"]}
        for patch, spec, key, value in (
            ("resolve.OpenPage = lambda p: False", {"op": "open_page", "page": "color"}, "changed", False),
            ("pm.SaveProject = lambda: False", {"op": "save_project"}, "saved", False),
            ("mp.ImportMedia = lambda items: []", {"op": "import_media", "paths": [new_media]}, "imported", 0),
            ("mp.AppendToTimeline = lambda infos: []", two_clips, "appended", 0),
            ("mp.AppendToTimeline = lambda infos: [timeline.GetCurrentVideoItem()]", two_clips, "appended", 1),
            ("mp.SetCurrentFolder = lambda folder: False", {"op": "create_bin", "name": "Day1"}, "folder", "Day1"),
            ("project.AddRenderJob = lambda: ''", {"op": "add_render_job"}, "jobId", ""),
            ("project.StartRendering = lambda *a: False", {"op": "start_render"}, "started", False),
            ("timeline.DetectSceneCuts = lambda: False", {"op": "detect_scene_cuts"}, "started", False),
            ("timeline.CreateSubtitlesFromAudio = lambda *a: False", {"op": "create_subtitles"}, "started", False),
            (f"{_V1}.AddEffect = lambda *a: None", {"op": "add_effect", "target": {"ids": ["v1-0", "v1-1"]}, "category": "ofx", "id": "Blur"}, "added", 1),
            (f"{_V1}.SetEnd = lambda *a: False", {"op": "trim", "target": {"ids": ["v1-0", "v1-1"]}, "duration": 24}, "failedCount", 1),
        ):
            step = _on_fresh_mock(s, patch, spec)
            assert step["ok"] is False and step["result"][key] == value, (patch, step)

        rows = {op: _on_fresh_mock(s, f"{_V1}.{method} = lambda *a: None", spec)["result"]["failed"] for op, method, spec in (
            ("add_effect", "AddEffect", {"op": "add_effect", "target": "V1:0", "category": "ofx", "id": "Blur"}),
            ("trim", "SetEnd", {"op": "trim", "target": "V1:0", "start": 86410, "duration": 24}),
        )}
        assert rows["add_effect"] == [{"id": "v1-0", "name": "A001_PROXY.mov", "error": "Resolve call returned False"}], rows
        assert rows["trim"] == [{"id": "v1-0", "name": "A001_PROXY.mov", "error": "SetEnd returned False"}], rows

        stopped = s.do([{"op": "exec", "code": f"{_RESET}\nresolve.GetProjectManager().SaveProject = lambda: False"}, {"op": "save_project"}, {"op": "delete_clips", "target": "all"}])["data"]
        assert stopped["failed"] == 1 and stopped["executed"] == 2, stopped


def test_missing_resolve_methods_are_named():
    with Serval() as s:
        item, target = _V1, {"target": "V1:0"}
        comp_file = s.write("in.comp", "{}")
        for owner, method, spec in (
            ("resolve", "OpenPage", {"op": "open_page", "page": "color"}),
            ("pm", "SaveProject", {"op": "save_project"}),
            ("pm", "LoadProject", {"op": "load_project", "name": "X"}),
            ("project", "SetCurrentTimeline", {"op": "set_timeline", "name": "Secondary Cut"}),
            ("project", "LoadRenderPreset", {"op": "load_render_preset", "name": "X"}),
            ("project", "SetRenderSettings", {"op": "set_render_settings", "settings": {"MarkIn": 0}}),
            ("project", "AddRenderJob", {"op": "add_render_job"}),
            ("project", "StartRendering", {"op": "start_render"}),
            ("project", "StopRendering", {"op": "stop_render"}),
            ("mp", "CreateEmptyTimeline", {"op": "create_timeline", "name": "New"}),
            ("mp", "ImportTimelineFromFile", {"op": "import_timeline", "path": comp_file}),
            ("mp", "ImportMedia", {"op": "import_media", "paths": [comp_file]}),
            ("mp", "AddSubFolder", {"op": "create_bin", "name": "Day1"}),
            ("mp", "SetCurrentFolder", {"op": "create_bin", "name": "Day1"}),
            ("mp", "AppendToTimeline", {"op": "append_clips", "clips": ["A001_RAW.MOV"]}),
            ("timeline", "DuplicateTimeline", {"op": "duplicate_timeline", "name": "Copy"}),
            ("timeline", "SetCurrentTimecode", {"op": "set_timecode", "tc": "01:00:03:00"}),
            ("timeline", "AddTrack", {"op": "add_track"}),
            ("timeline", "DeleteTrack", {"op": "delete_track", **_TRACK}),
            ("timeline", "SetTrackName", {"op": "set_track_name", **_TRACK, "name": "X"}),
            ("timeline", "SetTrackEnable", {"op": "set_track_enabled", **_TRACK, "enabled": True}),
            ("timeline", "SetTrackLock", {"op": "set_track_locked", **_TRACK, "locked": True}),
            ("timeline", "DeleteClips", {"op": "delete_clips", **target}),
            ("timeline", "DeleteGaps", {"op": "delete_gaps"}),
            ("timeline", "MoveItems", {"op": "move_items", **target, "trackIndex": 2}),
            ("timeline", "AddMarker", {"op": "add_marker", "frame": 5}),
            ("timeline", "DeleteMarkerAtFrame", {"op": "delete_marker", "frame": 48}),
            ("timeline", "NormalizeAudioLevel", {"op": "normalize_audio", **target}),
            ("timeline", "CreateFusionClip", {"op": "create_fusion_clip", **target}),
            (item, "SetStart", {"op": "trim", **target, "start": 86410}),
            (item, "SetEnd", {"op": "trim", **target, "duration": 24}),
            (item, "SetLeftOffset", {"op": "trim", **target, "leftOffset": 5}),
            (item, "SetRightOffset", {"op": "trim", **target, "rightOffset": 5}),
            (item, "SetPosition", {"op": "move", **target, "startFrame": 90000}),
            (item, "AddTransition", {"op": "add_transition", **target}),
            (item, "AddEffect", {"op": "add_effect", **target, "category": "ofx", "id": "Blur"}),
            (item, "SetClipColor", {"op": "set_clip_color", **target, "color": "Teal"}),
            (item, "SetClipColor", {"op": "set_clip_color", "mapping": {"v1-0": "Teal"}}),
            (item, "AddMarker", {"op": "add_marker", **target, "frame": 5}),
            (item, "DeleteMarkerAtFrame", {"op": "delete_marker", **target, "frame": 5}),
            (item, "ApplyAutoColor", {"op": "apply_auto_color", **target}),
            (item, "SetCDL", {"op": "set_cdl", **target, "cdl": _FULL_CDL}),
            (item, "AddFusionComp", {"op": "add_fusion_comp", **target}),
            (item, "ImportFusionComp", {"op": "import_fusion_comp", **target, "path": comp_file}),
            ("project._mpis['compound'].compound", "OpenInTimeline", {"op": "compound_delete_clips", "compound": "V2:1", **target}),
            ("project._mpis['compound'].compound", "DeleteClips", {"op": "compound_delete_clips", "compound": "V2:1", **target}),
            ("project._mpis['compound'].compound", "SetName", {"op": "compound_rename", "compound": "V2:1", "name": "X"}),
            ("project._mpis['compound'].compound", "AddMarker", {"op": "compound_add_marker", "compound": "V2:1", "frame": 5}),
            ("project._mpis['compound'].compound", "DeleteMarkersByColor", {"op": "compound_delete_marker", "compound": "V2:1", "color": "Red"}),
        ):
            step = _on_fresh_mock(s, f"{owner}.{method} = None", spec)
            detail = step.get("errorDetail") or {}
            assert detail.get("code") == "UNSUPPORTED_API" and detail["details"]["method"] == method, (method, step)


def test_import_media_payloads_and_media_already_in_the_pool():
    with Serval() as s:
        plain, seq = s.write("a.mov", b"x"), s.path("seq.%04d.exr")
        sequence = {"FilePath": seq, "StartIndex": 1, "EndIndex": 9}
        s.exec("calls = mp.import_calls = []\nreal = mp.ImportMedia\ndef record(items, calls=calls, real=real):\n    calls.append(items)\n    return real(items)\nmp.ImportMedia = record")
        res = s.op({"op": "import_media", "paths": [plain, {"FilePath": plain}, sequence]})
        assert res["imported"] == 3 and s.exec("result = mp.import_calls") == [[plain, plain], [sequence]], res

        s.exec("real = mp.ImportMedia\nmp.ImportMedia = lambda items, real=real: real([i for i in items if str(i).endswith('new.mov')])")
        again = s.op({"op": "import_media", "paths": [{"FilePath": plain}]})
        assert again == {"ok": True, "imported": 0, "names": [], "alreadyInPool": [plain], "failedCount": 0, "failed": []}, again
        plate = {"FilePath": s.path("VFX_Plate.%04d.exr"), "StartIndex": 1, "EndIndex": 50}
        listed = s.op({"op": "import_media", "paths": [plate]})
        assert listed["alreadyInPool"] == [plate["FilePath"]] and listed["failed"] == [], listed
        folder = s.path("100%done")
        percent = {"FilePath": os.path.join(folder, "a.%04d.exr"), "StartIndex": 1, "EndIndex": 2}
        s.exec(f"mp.GetRootFolder()._clips.append(type(project._mpis['raw'])('mpi-pct', 'a', {os.path.join(folder, 'a.[0001-0002].exr')!r}))")
        assert s.op({"op": "import_media", "paths": [percent]})["alreadyInPool"] == [percent["FilePath"]]
        other = s.op({"op": "import_media", "paths": [{**plate, "EndIndex": 60}]}, expect_ok=False)
        assert other["failed"] == [{"path": plate["FilePath"], "error": "not imported"}], other
        missing = s.path("missing.mov")
        mixed = s.op({"op": "import_media", "paths": [plain, s.path("new.mov"), missing]}, expect_ok=False)
        assert mixed["names"] == ["new.mov"] and mixed["alreadyInPool"] == [plain], mixed
        assert mixed["failed"] == [{"path": missing, "error": "not imported"}], mixed
        for bad in ([5], [{}], [{"FilePath": 5}], [""]):
            for flags in (["--dry-run"], []):
                s.fails({"op": "import_media", "paths": bad}, "INVALID_PARAMS", *flags)


def test_compound_op_that_cannot_restore_the_timeline_stops_the_batch():
    batch = [{"op": "compound_delete_clips", "compound": "V2:1", "target": "V1:0"}, {"op": "delete_clips", "target": "V1:0"}]
    with Serval() as s:
        s.exec("project.SetCurrentTimeline = lambda tl: False")
        res = s.do(batch)["data"]
        assert res["executed"] == 1 and res["results"][0]["result"]["ok"] is False and res["results"][0]["result"]["restored"] is False, res

    with Serval() as s:
        s.exec("cc = project._mpis['compound'].compound\ncc.OpenInTimeline = cc._is_open = lambda: True\nproject.SetCurrentTimeline = lambda tl: False")
        res = s.op(batch[0])
        assert res["ok"] is True and res["restored"] is True, res


def test_start_render_job_ids():
    with Serval() as s:
        for bad in ([], "", [""], [1], 5):
            for flags in (["--dry-run"], []):
                s.fails({"op": "start_render", "jobIds": bad}, "INVALID_PARAMS", *flags)
        assert s.exec("result = project.start_render_calls") == 0
        for given, sent in ((["job-1"], ["job-1"]), ("job-1", ["job-1"]), (None, None)):
            s.op({"op": "start_render", "jobIds": given})
            assert s.exec("result = project.started_job_ids") == sent, given


def test_quick_export_rejects_timeline():
    with Serval() as s:
        for flags in (["--dry-run"], []):
            err = s.fails({"op": "quick_export", "preset": "H.264", "timeline": "Secondary Cut"}, "INVALID_PARAMS", *flags)
            assert "set_timeline" in err["errorDetail"]["fix"], err


def test_flags_must_be_booleans_and_null_means_omitted():
    with Serval() as s:
        comp_file = s.write("in.otio", "{}")
        for spec, flags in (
            ({"op": "delete_clips", "target": "V1:0"}, ("ripple",)),
            ({"op": "compound_delete_clips", "compound": "V2:1", "target": "V1:0"}, ("ripple",)),
            ({"op": "trim", "target": "V1:0", "duration": 24}, ("linked", "subframe")),
            ({"op": "move", "target": "V1:0", "startFrame": 90000}, ("linked", "subframe")),
            ({"op": "move_items", "target": "V1:0", "trackIndex": 2}, ("moveLinkedItems", "linked", "subframePrecision", "subframe")),
            ({"op": "set_speed", "target": "V1:0", "percentage": 50}, ("pitchCorrection", "stretchKeyframes", "ripple")),
            ({"op": "apply_auto_color", "target": "V1:0"}, ("pageGuard",)),
            ({"op": "create_bin", "name": "Day1"}, ("select",)),
            ({"op": "import_timeline", "path": comp_file}, ("importSourceClips", "interlaceProcessing", "setProjectSettings")),
            ({"op": "get_transcription", "target": "V1:0"}, ("useNestedClipTranscription",)),
            ({"op": "transcribe", "media": ["A001_RAW.MOV"]}, ("speakerDetection",)),
            ({"op": "quick_export", "preset": "H.264"}, ("enableUpload",)),
            ({"op": "set_cdl", "target": "V1:0", "cdl": _FULL_CDL}, ("fillMissing",)),
        ):
            for flag in flags:
                for bad in ("false", 0):
                    for step in _steps(s, [{**spec, flag: bad, "dryRun": True}, {**spec, flag: bad}]):
                        assert step.get("errorDetail", {}).get("code") == "INVALID_PARAMS", (spec, flag, bad, step)
                assert _on_fresh_mock(s, "pass", {**spec, flag: None})["ok"], (spec, flag)

        s.fails({"op": "delete_gaps", "dryRun": "false"}, "INVALID_PARAMS")
        s.fails({"op": "delete_gaps", "dryRun": "false"}, "INVALID_PARAMS", "--dry-run")

        s.exec(_RESET)
        s.op({"op": "set_speed", "target": "V1:0", "percentage": 50, "pitchCorrection": None, "ripple": False})
        assert s.exec(f"result = {_V1}.GetSpeed()") == {"Percentage": 50, "RippleTimeline": False}
        s.op({"op": "create_bin", "name": "Day1", "select": None})
        assert s.exec("result = mp.GetCurrentFolder().GetName()") == "Day1"


def test_explicit_nulls_use_defaults():
    with Serval() as s:
        nulls = {"color": None, "name": None, "note": None, "duration": None}
        s.op({"op": "add_marker", "frame": 5, **nulls})
        assert s.exec("result = timeline.GetMarkers()[5]") == {"color": "Blue", "name": "", "note": "", "duration": 1}
        s.op({"op": "set_lut", "target": "V1:0", "path": "a.cube", "node": None})
        s.op({"op": "apply_drx", "target": "V1:0", "path": s.path("a.drx"), "gradeMode": None})
        assert s.exec(f"g = {_V1}.GetNodeGraph()\nresult = [g.GetLUT(1), g.drx[0][1]]") == ["a.cube", 0]
        s.op({"op": "add_track", "trackType": None})
        assert s.exec("result = timeline.GetTrackCount('video')") == 4
        s.op({"op": "add_transition", "target": "V1:0", "type": None, "category": None, "position": None, "alignment": None})
        assert s.exec(f"result = {_V1}._transitions[0][0]") == {"type": "Cross Dissolve", "category": "simple", "position": "end", "alignment": "center"}


def test_create_bin_parent_and_import_timeline_folders():
    with Serval() as s:
        s.do([{"op": "create_bin", "name": "RAW"}, {"op": "create_bin", "name": "Day1", "under": "Master/RAW"}, {"op": "create_bin", "name": "Cam A", "under": "current"}])
        assert s.exec("raw = mp.GetRootFolder().GetSubFolderList()\nresult = [len(raw), raw[0].GetSubFolderList()[0].GetSubFolderList()[0].GetName()]") == [1, "Cam A"]
        for flags in (["--dry-run"], []):
            s.fails({"op": "create_bin", "name": "X", "under": "Master/Nope"}, "FOLDER_NOT_FOUND", *flags)
            for bad in (5, [5], {"a": 1}):
                s.fails({"op": "import_timeline", "path": "a.otio", "sourceClipsFolders": bad}, "INVALID_PARAMS", *flags)
        s.op({"op": "import_timeline", "path": s.path("a.otio"), "sourceClipsFolders": "Master/RAW"})
        assert s.exec("result = [f.GetName() for f in mp.last_import[1]['sourceClipsFolders']]") == ["RAW"]


def test_previews_fail_when_the_live_op_would():
    with Serval() as s:
        for spec, code in (
            ({"op": "set_timeline", "name": "Nope"}, "TIMELINE_NOT_FOUND"),
            ({"op": "delete_gaps", "timeline": "Nope"}, "TIMELINE_NOT_FOUND"),
            ({"op": "add_marker", "frame": 5, "timeline": "Nope"}, "TIMELINE_NOT_FOUND"),
            ({"op": "append_clips", "clips": ["Nope.mov"]}, "TARGET_NOT_FOUND"),
            ({"op": "append_clips", "clips": ["A001_RAW.MOV"], "timeline": "Nope"}, "TIMELINE_NOT_FOUND"),
            ({"op": "trim", "target": "V1:0", "start": 200, "end": 100}, "INVALID_PARAMS"),
            ({"op": "trim", "target": "V1:0", "duration": -5}, "INVALID_PARAMS"),
        ):
            for flags in (["--dry-run"], []):
                s.fails(spec, code, *flags)

        track = {"trackType": "video", "trackIndex": 99}
        for spec in (
            {"op": "delete_track", **track},
            {"op": "set_track_name", **track, "name": "X"},
            {"op": "set_track_enabled", "tracks": [{**_TRACK, "enabled": True}, {**track, "enabled": True}]},
            {"op": "compound_set_track_locked", "compound": "V2:1", **track, "locked": True},
        ):
            dry = s.op(spec, "--dry-run", expect_ok=False)
            assert dry["wouldExecute"] is False and dry["failed"] == [{**track, "error": "track not found"}], dry
            s.op(spec, expect_ok=False)

        mapping = {"op": "set_clip_color", "mapping": {"v1-0": "Teal", "gone": "Teal"}}
        dry = s.op(mapping, "--dry-run", expect_ok=False)
        assert dry["wouldAffectCount"] == 1 and dry["failedCount"] == 1, dry
        live = s.op(mapping, expect_ok=False)
        assert dry["failed"] == live["failed"] == [{"id": "gone", "error": "not found"}] and live["missing"] == ["gone"], live

        item = s.op({"op": "delete_clips", "targets": "V3:0"}, "--dry-run")
        assert item["targets"] == [{"id": "v1-0", "name": "A001_PROXY.mov"}], item
        comp = s.op({"op": "fusion_add_tool", "id": "Blur"}, "--dry-run", expect_ok=False)
        assert comp["targets"] == [{"id": "v1-0", "name": "A001_PROXY.mov"}], comp


def test_previews_allow_what_an_earlier_op_creates():
    with Serval() as s:
        s.exec(f"{_V1}.AddFusionComp()")
        for first, then, key in (
            ({"op": "import_media", "paths": [s.path("new.mov")]}, {"op": "append_clips", "clips": ["new.mov"]}, "target"),
            ({"op": "import_media", "paths": [s.path("new.mov")]}, {"op": "transcribe", "media": ["new.mov"]}, "target"),
            ({"op": "add_track"}, {"op": "set_track_name", "trackType": "video", "trackIndex": 4, "name": "X"}, "track"),
            ({"op": "create_bin", "name": "RAW"}, {"op": "create_bin", "name": "Day1", "under": "Master/RAW"}, "folder"),
            ({"op": "append_clips", "clips": ["A001_RAW.MOV"]}, {"op": "set_clip_color", "target": "V1:5", "color": "Teal"}, "target"),
            ({"op": "append_clips", "clips": ["A001_RAW.MOV"]}, {"op": "set_cdl", "target": "V1:5", "cdl": _FULL_CDL}, "target"),
            ({"op": "exec", "code": "pass"}, {"op": "append_clips", "clips": ["new.mov"]}, "target"),
            ({"op": "compound_rename", "compound": "V2:1", "name": "Hero"}, {"op": "set_clip_color", "target": "Hero", "color": "Teal"}, "target"),
            ({"op": "rename_fusion_comp", "comp": 1, "name": "Glow"}, {"op": "delete_fusion_comp", "comp": "Glow"}, "comp"),
            ({"op": "export_fusion_comp", "comp": 1, "path": s.path("a.comp")}, {"op": "import_fusion_comp", "path": s.path("a.comp")}, "file"),
            ({"op": "set_node_label", "node": 1, "label": "Key"}, {"op": "set_cdl", "node": "Key", "cdl": _FULL_CDL}, "node"),
        ):
            dry = s.do([first, then], "--dry-run")["data"]
            assert dry["failed"] == 0 and dry["results"][1]["result"][f"{key}DependsOnEarlierOp"] is True, dry
            assert key in ("comp", "node") or "targets" not in dry["results"][1]["result"], dry
        named = {op for need in batch_preview._NEEDS.values() for op in need.everywhere | need.here}
        named |= batch_preview._CHANGES_CLIP_ITSELF | {op for makers in batch_preview._MAKES_NAMED.values() for op in makers}
        assert named <= set(ops.OPS), named - set(ops.OPS)
        for first in ({"op": "save_project"}, {"op": "add_track", "dryRun": True}):
            dry = s.do([first, {"op": "set_track_name", "trackType": "video", "trackIndex": 4, "name": "X"}], "--dry-run")["data"]
            assert dry["failed"] == 1, dry


def test_edit_ops_reach_resolve_with_the_right_arguments():
    with Serval() as s:
        s.op({"op": "delete_clips", "target": {"ids": ["v1-1", "v1-2"]}, "ripple": True})
        assert s.exec("result = [[i.GetUniqueId() for i in timeline.GetItemListInTrack('video', 1)], timeline.ripple_deletes]") == [["v1-0", "tr-0", "v1-gen"], [True]]

        s.op({"op": "trim", "target": "V1:0", "duration": 24, "leftOffset": 7, "rightOffset": 9})
        assert s.exec(f"i = {_V1}\nresult = [i.GetStart(), i.GetEnd(), i.GetLeftOffset(), i.GetRightOffset()]") == [86400, 86424, 7, 9]
        s.op({"op": "trim", "target": "V1:0", "start": 86410, "duration": 24})
        assert s.exec(f"result = [{_V1}.GetStart(), {_V1}.GetEnd()]") == [86410, 86434]
        s.exec(f"calls = timeline.end_calls = []\n{_V1}.SetEnd = lambda *args, calls=calls: calls.append(args) or True")
        s.op({"op": "trim", "target": "V1:0", "end": 86440, "linked": False, "subframe": True})
        assert s.exec("result = timeline.end_calls") == [[86440, True, False]]

        s.op({"op": "move", "target": "V1:0", "startFrame": 90000, "trackIndex": 2, "linked": False, "subframe": True})
        assert s.exec(f"result = [list(c) for c in {_V1}.position_calls]") == [[{"trackIndex": 2, "startFrame": 90000}, False, True]]

        moved = s.op({"op": "move_items", "target": {"track": "V1"}, "trackIndex": 2, "moveLinkedItems": False, "linked": True, "subframePrecision": True})
        assert moved["count"] == 2 and moved["position"] == {"trackIndex": 2, "startFrame": 86760}, moved
        s.op({"op": "move", "target": {"ids": ["v1-0", "v1-gen"]}, "startFrame": 1, "linked": False, "subframe": True})
        groups = s.exec("result = [list(g) for g in timeline.moved_groups]")
        assert groups == [
            [["v1-0", "v1-gen"], {"trackIndex": 2, "startFrame": 86760}, False, True],
            [["v1-0", "v1-gen"], {"startFrame": 1}, False, True],
        ], groups
        s.fails({"op": "move_items", "target": {"ids": ["tr-0"]}, "trackIndex": 2}, "TARGET_NOT_FOUND")


def test_create_timeline_refuses_a_used_name():
    with Serval() as s:
        err = s.fails({"op": "create_timeline", "name": "Main Cut"}, "OP_ERROR")
        assert "already exist" in err["error"], err
