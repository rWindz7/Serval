from __future__ import annotations

from serval_harness import Serval

SWITCH = {"op": "set_timeline", "name": "Secondary Cut"}
CDL = {"Slope": "1.1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": 0.9}


def previews(s, *batch):
    data = s.do(list(batch), "--dry-run")["data"]
    assert data["failed"] == 0 and data["executed"] == len(batch), data
    return [r["result"] for r in data["results"]]


def pending(op, timeline):
    return {"dryRun": True, "op": op, "wouldExecute": True, "timeline": timeline, "timelineDependsOnEarlierOp": True}


def test_previews_use_the_timeline_the_batch_switches_to():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        s.exec(
            "clip = timeline.GetItemListInTrack('video', 1)[0]\n"
            "other = type(clip)('sec-0', 'Other.mov', 86400, 86448, 'video', 1, mpi=clip.GetMediaPoolItem())\n"
            "project.GetTimelineByIndex(2)._tracks['video'] = {1: [other]}"
        )
        color = {"op": "set_clip_color", "target": "V1:0", "color": "Blue"}
        for switch in (SWITCH, {"op": "detect_scene_cuts", "timeline": "Secondary Cut"}):
            for step in ({"op": "delete_clips", "target": "V1:0"}, color, {"op": "add_fusion_comp", "target": "V1:0"}):
                assert previews(s, switch, step)[1]["targets"] == [{"id": "sec-0", "name": "Other.mov"}], (switch, step)
            graded = previews(s, switch, {"op": "set_cdl", "target": "V1:0", "cdl": CDL})[1]
            assert [t["id"] for t in graded["targets"]] == ["sec-0"] and graded["undo"] and all("timeline" not in u for u in graded["undo"]), graded
            named = previews(s, switch, {**color, "timeline": "Main Cut"}, color)
            assert [r["targets"][0]["id"] for r in named[1:]] == ["v1-0", "sec-0"], named
        assert s.data("status")["timeline"] == "Main Cut"

        no_comp = s.do([SWITCH, {"op": "load_fusion_comp", "target": "V1:0", "comp": 1}], "--dry-run")["data"]["results"][1]["result"]
        assert no_comp["ok"] is False and no_comp["failed"][0]["id"] == "sec-0", no_comp

        colors = "result = [t.GetItemListInTrack('video', 1)[0].GetClipColor() for t in project._timelines[:2]]"
        main_color = s.exec(colors)[0]
        s.do([SWITCH, color])
        assert s.exec(colors) == [main_color, "Blue"]


def test_previews_wait_for_timelines_the_batch_creates():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        clip = {"op": "delete_clips", "target": "V1:0"}
        marker = {"op": "add_marker", "timeline": "New", "frame": 1}
        for create in (
            {"op": "create_timeline", "name": "New"},
            {"op": "duplicate_timeline", "name": "New"},
            {"op": "import_timeline", "path": s.path("in.otio"), "timelineName": "New"},
            {"op": "import_timeline", "path": s.path("in.otio"), "options": {"timelineName": "New"}},
        ):
            steps = previews(
                s, create, clip, marker,
                {"op": "export_timeline", "path": s.path("new.otio")},
                {"op": "quick_export", "preset": "H.264"},
                {"op": "set_timeline", "name": "Main Cut"}, clip, marker,
            )
            assert steps[1:5] == [pending(op, "New") for op in ("delete_clips", "add_marker", "export_timeline", "quick_export")], steps
            assert steps[6]["targets"][0]["id"] == "v1-0" and steps[7] == pending("add_marker", "New"), steps
            typo = s.do([create, {**marker, "timeline": "Nwe"}], "--dry-run")["data"]["results"][1]
            assert typo["errorDetail"]["code"] == "TIMELINE_NOT_FOUND", typo

        repaired = previews(s, {"op": "create_timeline", "name": "New"}, {"op": "set_cdl", "target": "V1:0", **{k.lower(): v for k, v in CDL.items()}})[1]
        assert repaired.pop("repairedParams") and repaired == pending("set_cdl", "New"), repaired

        for anything in ({"op": "exec", "code": "result = 1"}, {"op": "import_timeline", "path": s.path("in.otio")}):
            steps = previews(s, anything, clip, marker, {**clip, "timeline": "Main Cut"}, SWITCH, {"op": "delete_gaps"})
            assert steps[1:3] == [pending("delete_clips", None), pending("add_marker", "New")], steps
            assert steps[3]["targets"][0]["id"] == "v1-0" and "timelineDependsOnEarlierOp" not in steps[5], steps
        steps = previews(s, {"op": "load_project", "name": "Other"}, {**clip, "timeline": "Main Cut"}, SWITCH, clip)
        assert steps[1] == pending("delete_clips", "Main Cut") and steps[3] == pending("delete_clips", "Secondary Cut"), steps

        ignored = previews(s, {"op": "create_timeline", "name": "New", "dryRun": True}, clip)
        assert ignored[1]["targets"][0]["id"] == "v1-0", ignored


def test_previews_name_the_playhead_item_an_op_falls_back_to():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        comp = s.write("in.comp", "{}")
        node = {"node": 1}
        s.exec("timeline.GetItemListInTrack('video', 1)[0].AddFusionComp()")
        for spec in (
            {"op": "delete_clips", "targets": "V1:1"},
            {"op": "trim", "leftOffset": 1},
            {"op": "move", "trackIndex": 2},
            {"op": "set_speed", "percentage": 50},
            {"op": "set_fades", "fadeIn": 1},
            {"op": "add_transition"},
            {"op": "add_effect", "category": "ResolveFX", "id": "Blur"},
            {"op": "set_properties", "properties": {"Pan": 1}},
            {"op": "set_enabled", "enabled": False},
            {"op": "set_clip_color", "color": "Blue"},
            {"op": "rename", "name": "A"},
            {"op": "ripple_silence"},
            {"op": "normalize_audio"},
            {"op": "create_fusion_clip"},
            {"op": "add_fusion_comp"},
            {"op": "import_fusion_comp", "path": comp},
            {"op": "load_fusion_comp", "comp": 1},
            {"op": "fusion_add_tool", "id": "Blur"},
            {"op": "set_lut", "path": "a.cube"},
            {"op": "apply_drx", "path": "a.drx"},
            {"op": "apply_auto_color"},
            {"op": "set_node_enabled", "enabled": True, **node},
            {"op": "set_node_label", "label": "A", **node},
            {"op": "reset_grades"},
        ):
            preview = previews(s, spec)[0]
            assert [t["id"] for t in preview["targets"]] == ["v1-0"] and preview["wouldAffectCount"] == 1, preview
            moved = previews(s, {"op": "set_timecode", "tc": "01:00:05:00"}, spec, {**spec, "target": "V1:0"})
            assert moved[1] == {"dryRun": True, "op": spec["op"], "wouldExecute": True, "targetDependsOnEarlierOp": True}, moved
            assert moved[2]["targets"][0]["id"] == "v1-0", moved

        for spec in ({"op": "add_marker", "frame": 1}, {"op": "delete_gaps"}):
            assert "targets" not in previews(s, spec)[0], spec
        mapped = previews(s, {"op": "set_clip_color", "mapping": {"v1-1": "Blue"}})[0]
        assert [t["id"] for t in mapped["targets"]] == ["v1-1"], mapped


def test_previews_expect_comps_from_inserted_fusion_clips():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        for insert in (
            {"op": "insert_fusion_composition"},
            {"op": "insert_fusion_title", "name": "Text+"},
            {"op": "insert_fusion_generator", "name": "Noise Gradient"},
        ):
            steps = previews(s, insert, {"op": "fusion_add_tool", "id": "Blur"})
            assert steps[1]["compDependsOnEarlierOp"] is True, steps
        s.op({"op": "fusion_add_tool", "id": "Blur"}, "--dry-run", expect_ok=False)


def test_previews_check_the_named_timeline():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        for spec in (
            {"op": "add_marker", "frame": 1},
            {"op": "delete_gaps"},
            {"op": "duplicate_timeline", "name": "Copy"},
            {"op": "set_clip_color", "mapping": {"v1-1": "Blue"}},
        ):
            for flags in (("--dry-run",), ()):
                s.fails({**spec, "timeline": "Nope"}, "TIMELINE_NOT_FOUND", *flags)


def test_previews_tell_a_later_clip_from_a_wrong_name():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        add = {"op": "import_media", "paths": [s.write("new.mov", b"media")]}
        rename = {"op": "rename", "target": "V1:0", "name": "Hero"}
        for first, spec in (
            (add, {"op": "batch_append", "clips": [{"mediaName": "new.mov", "recordFrame": 90000, "startFrame": 0, "endFrame": 24}]}),
            (add, {"op": "batch_move_clips", "moves": [{"clipNames": ["new.mov"], "targetFolder": "Master/RAW"}]}),
            (add, {"op": "set_color_space_batch", "items": [{"mediaName": "new.mov", "value": "Rec.709"}]}),
            (rename, {"op": "finalize_takes", "target": "Hero"}),
        ):
            assert previews(s, first, spec)[1] == {"dryRun": True, "op": spec["op"], "wouldExecute": True, "targetDependsOnEarlierOp": True}

        conform = {"op": "add_take_conform", "mappings": [{"target": "V1:0", "newMediaName": name} for name in ("new.mov", "A001_RAW.MOV")]}
        plan = previews(s, add, conform)[1]["plan"]
        assert plan[0] == {"mappingIndex": 0, "target": "V1:0", "targetDependsOnEarlierOp": True} and plan[1]["id"] == "v1-0", plan
        assert s.op(conform, "--dry-run", expect_ok=False)["failedCount"] == 1

        cdl = s.write("grade.cc", '<ColorCorrection id="a"><SOPNode><Slope>1 1 1</Slope></SOPNode></ColorCorrection>')
        for spec in ({"op": "install_extras", "name": "Nope"}, {"op": "apply_cdl_file", "path": cdl, "id": "b", "target": "V1:0"}):
            step = s.do([rename, spec], "--dry-run")["data"]["results"][1]
            assert step["errorDetail"]["code"] == "TARGET_NOT_FOUND", step


def test_replace_preview_counts_clips_on_the_timeline_the_batch_switches_to():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        replace = {
            "op": "replace_clip_safe",
            "checkFfprobe": False,
            "replacements": [{"mediaName": "A002_REV.mov", "newPath": s.write("new.mov", b"media")}],
        }
        assert previews(s, replace)[0]["plan"][0]["currentTimelineUsage"] == 1
        assert previews(s, SWITCH, replace)[1]["plan"][0]["currentTimelineUsage"] == 0


def test_previews_of_frames_wait_for_playhead_and_edits():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        frame = {"op": "export_frame", "out": s.path("f.png")}
        later = {**frame, "tc": "01:10:00:00"}
        waiting = {"dryRun": True, "op": "export_frame", "wouldExecute": True, "targetDependsOnEarlierOp": True}
        assert previews(s, {"op": "set_timecode", "tc": "01:00:05:00"}, frame)[1] == waiting
        assert previews(s, {"op": "append_clips", "clips": ["A001_RAW.MOV"]}, later)[1] == waiting
        s.fails(later, "INVALID_PARAMS", "--dry-run")
        assert s.do([{"op": "add_track"}, later], "--dry-run")["data"]["failed"] == 1


def test_append_preview_allows_a_slot_an_earlier_op_may_free():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        append = {"op": "batch_append", "clips": [{"mediaName": "A001_RAW.MOV", "recordFrame": 86400, "startFrame": 0, "endFrame": 24, "mediaType": 1}]}
        blocked = s.op(append, "--dry-run", expect_ok=False)
        assert len(blocked["collisions"]) == 1 and "targetDependsOnEarlierOp" not in blocked, blocked
        freed = previews(s, {"op": "delete_clips", "target": "V1:0"}, append)[1]
        assert len(freed["collisions"]) == 1 and freed["targetDependsOnEarlierOp"] is True, freed


def test_create_timeline_preview_rejects_a_used_name():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        new = {"op": "create_timeline", "name": "New"}
        for batch in ([{**new, "name": "Main Cut"}], [new, new], [{"op": "duplicate_timeline", "name": "New"}, new]):
            last = s.do(batch, "--dry-run")["data"]["results"][-1]
            assert last["errorDetail"]["code"] == "INVALID_PARAMS" and "already exists" in last["error"], last
        previews(s, {"op": "load_project", "name": "Other"}, {**new, "name": "Main Cut"})


def test_import_timeline_preview_checks_source_folders():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        spec = {"op": "import_timeline", "path": s.path("in.otio"), "sourceClipsFolders": ["Master/Nope"]}
        s.fails(spec, "FOLDER_NOT_FOUND", "--dry-run")
        assert previews(s, {"op": "create_bin", "name": "Nope"}, spec)[1]["folderDependsOnEarlierOp"] is True


def test_replace_preview_checks_media_before_the_timeline_exists():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        copy = {"op": "duplicate_timeline", "name": "Copy"}
        replace = {"op": "replace_clip_safe", "checkFfprobe": False}
        good = {**replace, "replacements": [{"mediaName": "A002_REV.mov", "newPath": s.write("new.mov", b"media")}]}
        plan = previews(s, copy, good)[1]
        assert plan["timelineDependsOnEarlierOp"] is True and plan["plan"][0]["currentTimelineUsage"] is None, plan
        bad = {**replace, "replacements": [{"mediaName": "A002_REV.mov", "newPath": s.path("gone.mov")}]}
        assert s.do([copy, bad], "--dry-run")["data"]["results"][1]["errorDetail"]["code"] == "FILE_NOT_FOUND"
