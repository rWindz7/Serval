from __future__ import annotations

from serval_harness import Serval

_RESET = "vars(resolve).clear()\nresolve.__init__()"
_V1 = "timeline.GetItemListInTrack('video', 1)[0]"
_FULL_CDL = {"Slope": "1.1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": 0.9}
_TRACK = {"trackType": "video", "trackIndex": 2}


def _steps(s, specs):
    res = s.do(specs, "--continue-on-error")
    assert res["ok"], res
    return res["data"]["results"]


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

        s.exec("real = mp.ImportMedia\nmp.ImportMedia = lambda items, real=real: real([i for i in items if str(i).endswith('/new.mov')])")
        again = s.op({"op": "import_media", "paths": [{"FilePath": plain}]})
        assert again == {"ok": True, "imported": 0, "names": [], "alreadyInPool": [plain], "failedCount": 0, "failed": []}, again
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
        ):
            for flag in flags:
                for bad in ("false", 0):
                    for step in _steps(s, [{**spec, flag: bad, "dryRun": True}, {**spec, flag: bad}]):
                        assert step.get("errorDetail", {}).get("code") == "INVALID_PARAMS", (spec, flag, bad, step)
                assert _on_fresh_mock(s, "pass", {**spec, flag: None})["ok"], (spec, flag)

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
        for first, then, key in (
            ({"op": "import_media", "paths": [s.path("new.mov")]}, {"op": "append_clips", "clips": ["new.mov"]}, "target"),
            ({"op": "import_media", "paths": [s.path("new.mov")]}, {"op": "transcribe", "media": ["new.mov"]}, "target"),
            ({"op": "add_track"}, {"op": "set_track_name", "trackType": "video", "trackIndex": 4, "name": "X"}, "track"),
            ({"op": "create_bin", "name": "RAW"}, {"op": "create_bin", "name": "Day1", "under": "Master/RAW"}, "folder"),
            ({"op": "append_clips", "clips": ["A001_RAW.MOV"]}, {"op": "set_clip_color", "target": "V1:5", "color": "Teal"}, "target"),
            ({"op": "append_clips", "clips": ["A001_RAW.MOV"]}, {"op": "set_cdl", "target": "V1:5", "cdl": _FULL_CDL}, "target"),
            ({"op": "exec", "code": "pass"}, {"op": "append_clips", "clips": ["new.mov"]}, "target"),
        ):
            dry = s.do([first, then], "--dry-run")["data"]
            assert dry["failed"] == 0 and dry["results"][1]["result"][f"{key}DependsOnEarlierOp"] is True, dry
            assert "targets" not in dry["results"][1]["result"], dry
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
