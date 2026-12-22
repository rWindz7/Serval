from __future__ import annotations

from serval_harness import Serval

SWITCH = {"op": "set_timeline", "name": "Secondary Cut"}
_ITEM = "timeline.GetItemListInTrack('video', 1)[0]"
_COMPOUND = "timeline.GetItemListInTrack('video', 2)[1].GetCompoundClip()"
_COMP_ON_V3 = "timeline.GetItemListInTrack('video', 3)[0].AddFusionComp()"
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
        elsewhere = previews(s, {"op": "set_timecode", "tc": "01:00:05:00"}, {**frame, "timeline": "Secondary Cut"})[1]
        assert "targetDependsOnEarlierOp" not in elsewhere, elsewhere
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


def check_batches(s, fails, passes, setup=_COMP_ON_V3):
    """Run every batch as a dry run and live, each on a new mock project."""
    reset = "vars(resolve).clear()\nresolve.__init__()\npm = resolve.GetProjectManager()\nproject = pm.GetCurrentProject()\ntimeline = project.GetCurrentTimeline()\n"
    for batches, ok in ((fails, False), (passes, True)):
        for batch in batches:
            for flags in (["--dry-run"], []):
                s.exec(reset + setup)
                data = s.do(batch, *flags)["data"]
                assert (data["failed"] == 0) is ok and data["results"][-1]["index"] == len(batch) - 1, (flags, batch, data["results"][-1])


def test_previews_agree_with_the_live_batch():
    raw = {"mediaName": "A001_RAW.MOV", "startFrame": 0, "endFrame": 48, "mediaType": 1}
    typo = "A001_RWA.MOV"
    cut = {"op": "delete_clips", "target": "V1:0"}
    trim = {"op": "trim", "target": "V1:0", "duration": 24}
    append = {"op": "append_clips", "clips": ["A001_RAW.MOV"]}
    label = {"op": "set_node_label", "target": "V1:0", "node": 1, "label": "Key"}

    def place(*clips, **options):
        return {"op": "batch_append", "clips": [{**raw, **clip} for clip in clips], **options}

    def cdl(node, target="V1:0"):
        return {"op": "set_cdl", "target": target, "node": node, "cdl": CDL}

    with Serval(SERVAL_AUDIT_LOG="off") as s:
        new = s.write("new.mov", b"media")
        frame = {"op": "export_frame", "out": s.path("f.png")}
        thumbs = {"op": "export_thumbnails", "out": s.path("t.png")}
        render = {"op": "batch_render_ranges", "targetDir": s.path("r")}
        comp = s.write("in.comp", "{}")
        comp_out = {"op": "export_fusion_comp", "path": s.path("out.comp")}
        corrections = "".join(f'<ColorCorrection id="{cid}"><SOPNode><Slope>1.1 1 1</Slope></SOPNode></ColorCorrection>' for cid in ("sh010", "sh020"))
        grade = {"op": "apply_cdl_file", "path": s.write("g.ccc", f"<ColorCorrectionCollection>{corrections}</ColorCorrectionCollection>")}
        fails = (
            [cut, place({"mediaName": typo})],
            [cut, {"op": "append_clips", "clips": [typo]}],
            [cut, {"op": "replace_clip_safe", "checkFfprobe": False, "replacements": [{"mediaName": typo, "newPath": new}]}],
            [cut, {"op": "set_color_space_batch", "items": [{"mediaName": typo, "value": "Rec.709"}]}],
            [cut, {"op": "transcribe", "media": [typo]}],
            [cut, {**frame, "source": "clip", "clip": typo}],
            [{"op": "create_timeline", "name": "New"}, place({"mediaName": typo})],
            [{"op": "create_timeline", "name": "New"}, {"op": "append_clips", "clips": [typo]}],
            [append, {**frame, "tc": "00:00:05:00"}],
            [append, {**frame, "target": {"id": "v1-0"}, "offset": -1}],
            [append, {**thumbs, "start": "01:00:05:00", "end": "01:00:01:00"}],
            [append, {**thumbs, "start": 20, "end": 10}],
            [append, {**thumbs, "source": "clip", "clip": "A001_RAW.MOV", "end": 99999}],
            [append, {**thumbs, "source": "photo", "end": 99}],
            [cut, place({"recordFrame": 90000}, {"recordFrame": 90010})],
            [place({"recordFrame": 90000, "trackIndex": 0})],
            [place({"recordFrame": 90000, "trackIndex": 1.5})],
            [{"op": "append_clips", "clips": [{**raw, "trackIndex": 0}]}],
            [place({"recordFrame": 90000}, chunkSize="x")],
            [cut, place({"recordFrame": 86400, "trackIndex": 3}, {"recordFrame": 86410, "trackIndex": 3})],
            [{"op": "compound_delete_clips", "compound": "V2:1", "target": "V1:0"}, place({"recordFrame": 86530})],
            [{"op": "delete_gaps", "timeline": "Secondary Cut"}, place({"recordFrame": 86530})],
            [place({}, {"recordFrame": 87000})],
            [place({"recordFrame": 87000}, {}, {"recordFrame": 87048})],
            [place({"recordFrame": 90000}), place({}, {"recordFrame": 87000}, {"recordFrame": 86400})],
            [label, cdl(9)],
            [label, cdl("Kye")],
            [trim, cdl(9, {"id": "v1-1"})],
            [{"op": "rename", "target": "V1:0", "name": "X"}, cdl(9)],
            [append, {"op": "load_fusion_comp", "target": {"track": "V1", "id": "v1-1"}, "comp": 1}],
            [trim, {**grade, "target": {"id": "v1-1"}}],
            [{"op": "set_clip_color", "target": "V1:0", "color": "Blue"}, {**comp_out, "target": {"track": "V1"}}],
            [trim, {"op": "load_fusion_comp", "target": {"id": "v1-1"}, "comp": 1}],
            [trim, {"op": "compound_rename", "compound": {"id": "v1-0"}, "name": "X"}],
            [{"op": "add_transition", "target": "V1:0"}, {"op": "compound_rename", "compound": {"id": "v1-0"}, "name": "X"}],
            [append, {"op": "rename", "target": {"id": "gone"}, "name": "X"}],
            [frame, {"op": "import_fusion_comp", "target": "V1:0", "path": s.path("typo.comp")}],
            [append, {**render, "jobs": [{"markIn": 87000}, {"markIn": 10, "markOut": 5}]}],
            [{"op": "set_timecode", "tc": "01:00:05:00"}, SWITCH, {"op": "set_clip_color", "color": "Blue"}],
            [{"op": "add_render_job", "timeline": "Secondary Cut"}],
        )
        passes = (
            [SWITCH, append, thumbs],
            [{"op": "move", "target": {"id": "v1-2"}, "startFrame": 86410}, {**frame, "target": {"id": "v1-2"}, "tc": "01:00:00:20"}],
            [cut, place({"recordFrame": 86400})],
            [{"op": "exec", "code": f"{_ITEM}.AddFusionComp()"}, {"op": "load_fusion_comp", "timeline": "Main Cut", "target": {"id": "v1-0"}, "comp": 1}],
            [{"op": "export_fusion_comp", "target": "V3:0", "path": s.path("out.comp")}, {"op": "import_fusion_comp", "target": "V1:0", "path": s.path("out.comp")}],
            [append, {**render, "jobs": [{"markIn": 87000}]}],
            [{"op": "exec", "code": f"{_COMPOUND}._tracks['video'][3] = []"}, {"op": "compound_set_track_name", "timeline": "Main Cut", "compound": "V2:1", "trackType": "video", "trackIndex": 3, "name": "X"}],
            [{"op": "import_fusion_comp", "target": "V1:0", "path": comp}, {"op": "load_fusion_comp", "target": {"id": "v1-0"}, "comp": 1}],
            [place({}, {}, {"recordFrame": 90000})],
            [place({"recordFrame": 90000, "trackIndex": None}, chunkSize=None)],
            [place({"recordFrame": 90000}), place({}, {"recordFrame": 87000})],
            [place({"recordFrame": 90000}), {**thumbs, "start": 1000}],
            [{**trim, "duration": 240}, {**thumbs, "target": "V1:0", "start": 150}],
            [{"op": "rename", "target": "V1:0", "name": "sh010"}, grade],
            [{"op": "rename", "target": "V1:0", "name": "sh010"}, {**grade, "target": {"id": "v1-0"}}],
            [{"op": "rename", "target": "V3:0", "name": "A00"}, {**comp_out, "target": {"name": "A00"}}],
            [{"op": "rename", "target": "V3:0", "name": "Title"}, {"op": "load_fusion_comp", "target": {"name": "Title"}, "comp": 1}],
            [{"op": "rename", "target": "V2:0", "name": "Solid"}, cdl(1, "Solid")],
            [{"op": "rename", "target": "V1:0", "name": "Compound"}, {**frame, "target": {"name": "Compound"}, "tc": "01:00:02:00"}],
            [{"op": "delete_track", "trackType": "video", "trackIndex": 1}, {"op": "rename", "target": {"track": "V1", "id": "v2-0"}, "name": "X"}],
        )
        check_batches(s, fails, passes)


def test_previews_agree_with_the_live_batch_in_unusual_projects():
    append = {"op": "append_clips", "clips": ["A001_RAW.MOV"]}
    load = {"op": "load_project", "name": "Other"}
    bin_ = {"op": "create_bin", "name": "Day1"}
    conform = {"op": "add_take_conform", "mappings": [{"target": "V1:0", "newMediaName": "A001_RAW.MOV"}]}
    rename = {"op": "compound_rename", "compound": {"name": "Compound"}, "name": "Q"}
    inner = {"op": "compound_set_track_name", "trackType": "video", "trackIndex": 3, "name": "Q"}
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        frame = {"op": "export_frame", "out": s.path("f.png")}
        on_main = {"timeline": "Main Cut"}
        check_batches(
            s,
            fails=([{"op": "rename", "target": "V1:0", "name": "X", **on_main}, frame],),
            passes=(
                [{**append, **on_main}, frame],
                [{"op": "batch_render_ranges", "targetDir": s.path("r"), "jobs": [{"markIn": 86400}], **on_main}, frame],
                [{"op": "compound_delete_clips", "compound": "V2:1", "target": "V1:0", **on_main}, frame],
            ),
            setup="project._current = None",
        )
        check_batches(
            s,
            fails=([bin_],),
            passes=([load, bin_], [load, {"op": "set_timeline", "name": "Main Cut"}, append]),
            setup="pm._proj = None\npm.LoadProject = lambda name: vars(pm).update(_proj=project) or project",
        )
        check_batches(
            s,
            fails=([bin_, append], [bin_, {"op": "append_clips", "clips": [{"mediaId": "mpi-du"}]}]),
            passes=([load, append], [load, {"op": "append_clips", "clips": [{"mediaId": "mpi-dup"}]}]),
            setup="""
import copy
clips = project.GetMediaPool().GetRootFolder()._clips
raw = next(c for c in clips if c.GetName() == "A001_RAW.MOV")
raw._uid = "mpi-dup-1"
dup = copy.copy(raw)
dup._uid = "mpi-dup-2"
clips.append(dup)
pm.LoadProject = lambda name: clips.remove(dup) or project
""",
        )
        check_batches(
            s,
            fails=([conform], [bin_, conform]),
            passes=([{"op": "trim", "target": "V1:0", "leftOffset": 60}, conform],),
            setup="next(c for c in project.GetMediaPool().GetRootFolder()._clips if c.GetName() == 'A001_RAW.MOV')._props['Start TC'] = '01:00:02:00'",
        )
        check_batches(
            s,
            fails=([bin_, rename], [{"op": "delete_track", "trackType": "video", "trackIndex": 1}, {**inner, "compound": {"id": "v2-comp"}}]),
            passes=(
                [{"op": "delete_clips", "target": {"id": "v3-50p"}}, rename],
                [{"op": "rename", "target": "V3:0", "name": "Compound"}, rename],
                [{"op": "delete_track", "trackType": "video", "trackIndex": 2}, {**inner, "compound": "V2:0"}],
            ),
            setup="""
import copy
del timeline._tracks["video"][2][0]
first = timeline.GetItemListInTrack("video", 2)[0].GetCompoundClip()
second = copy.copy(first)
second._uid, second._name = "cc-0008", "Compound_02"
second._tracks = {**first._tracks, "video": {**first._tracks["video"], 3: []}}
second._track_names = {**first._track_names, "video": {**first._track_names["video"], 3: "Inner V3"}}
clip = timeline.GetItemListInTrack("video", 3)[0]
clip._name = "Compound_02"
clip.GetCompoundClip = lambda: second
""",
        )


def test_previews_after_load_project_name_no_timeline():
    with Serval() as s:
        batch = [SWITCH, {"op": "load_project", "name": "Conform_Test_Project"}, {"op": "delete_clips", "target": "all"}]
        assert s.do(batch, "--dry-run")["data"]["results"][2]["result"]["timeline"] is None
