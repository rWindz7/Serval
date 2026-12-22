from __future__ import annotations

import json
import os
import sys
import tempfile
from unittest.mock import patch

from serval_harness import Serval


def test_status_and_conform_audit():
    with Serval() as s:
        st = s.data("status")
        assert st["version"] == "21.2.1.0001"
        assert st["library"]["ProjectLibraryName"] == "Studio_Shared_Lib"

        au = s.data("audit")
        summary = au["summary"]
        assert summary["offline"] == 2, f"Expected 2 offline, got {au['offline']}"
        assert summary["retimed"] == 3, f"Expected 3 retimed (150%, 0%, -50%), got {au['retimed']}"
        assert summary["reversed"] == 1
        assert summary["compounds"] == 2
        assert au["transitions"] == 1, f"Generator must not be counted as transition: {au['transitions']}"


def test_dry_run_guardrails():
    conform_ops = [
        {"op": "add_take_conform", "colorAfter": "Teal", "mappings": [
            {"target": {"track": "V1"}, "newMediaName": "A001_RAW.MOV"},
            {"target": "V2:0", "newMediaName": "Title_v2.png", "startFrame": 0},
            {"target": "V3:0", "newMediaName": "A003_50P_RAW.MOV"},
        ]},
        {"op": "save_project"},
    ]
    with Serval() as s:
        dr = s.do(conform_ops, "--dry-run", "--snapshot")
        assert dr["ok"] and dr["data"]["dryRun"] is True
        assert "(dry-run:" in dr["data"]["snapshot"]
        c_plan = dr["data"]["results"][0]["result"]
        assert c_plan["dryRun"] is True
        still_row = next(r for r in c_plan["plan"] if r["id"] == "v2-0")
        assert still_row["isStill"] is True and still_row["startFrame"] == 0 and still_row["endFrame"] == 400
        fps_row = next(r for r in c_plan["plan"] if r["id"] == "v3-50p")
        assert fps_row["startFrame"] == 24 and fps_row["endFrame"] == 144, f"Mixed-FPS math wrong: {fps_row}"
        assert not os.path.exists(s.env["SERVAL_AUDIT_LOG"]), "dry-run must not write audit log"

        unk = s.fails({"op": "set_clip_colr", "target": "V1:0", "color": "Blue"}, "UNKNOWN_OP", "--dry-run")
        assert "set_clip_color" in unk["errorDetail"]["details"]["suggestions"]
        s.fails({"op": "set_clip_color", "target": "V1:0"}, "INVALID_PARAMS", "--dry-run")
        assert s.op({"op": "delete_clips", "target": "all", "dry_run": True})["dryRun"] is True

        chk = s.exec("""
st = timeline.GetItemListInTrack('video', 2)[0]
result = {
    'dups': len(timeline.duplicates),
    'saves': pm.save_calls,
    'takes': timeline.GetItemListInTrack('video',1)[0].GetTakesCount(),
    'stillRange': [st.GetStart(), st.GetEnd()],
    'links': len(timeline.link_calls),
    'deleted': len(timeline.deleted_clips),
}
""")
        assert chk == {"dups": 0, "saves": 0, "takes": 0, "stillRange": [86400, 86800], "links": 0, "deleted": 0}, f"dry-run mutated Resolve: {chk}"


def test_add_take_conform_and_finalize():
    with Serval() as s:
        neg = s.op({"op": "add_take_conform", "mappings": [{"target": "V1:0", "newMediaName": "A004_LATE_RAW.MOV"}]}, expect_ok=False)
        assert neg["failedCount"] == 1 and "negative" in neg["failed"][0]["error"].lower(), neg

        conform = {
            "op": "add_take_conform",
            "mappings": [
                {"target": "V1:0", "newMediaName": "A001_RAW.MOV"},
                {"target": "V2:0", "newMediaName": "Title_v2.png"},
            ],
            "limit": 1,
            "colorAfter": "Teal",
        }
        cf1 = s.do([conform], "--snapshot")
        assert cf1["ok"]
        c_res1 = cf1["data"]["results"][0]["result"]
        assert c_res1["succeededCount"] == 1 and c_res1["skippedCount"] == 0
        assert c_res1["savedLinkGroups"] == [["v1-0", "a1-0"]]

        cf2 = s.do([conform], "--snapshot")
        assert cf2["ok"]
        assert cf2["data"]["snapshot"] != cf1["data"]["snapshot"], "Same-second snapshots must have unique names"
        c_res2 = cf2["data"]["results"][0]["result"]
        assert c_res2["succeededCount"] == 1 and c_res2["skippedCount"] == 1, f"limit resume broken: {c_res2}"
        still_after = c_res2["succeeded"][0]
        assert still_after["start"] == 86400 and still_after["end"] == 86800 and still_after.get("stillRangeRestored") is True

        rt = s.op({"op": "add_take_conform", "mappings": [{"target": "V1:2", "newMediaName": "A001_RAW.MOV"}]}, expect_ok=False)
        assert rt["failedCount"] == 1 and rt["savedLinkGroups"] == []

        fin = s.op({"op": "finalize_takes", "restoreLinkGroups": c_res1["savedLinkGroups"], "colorAfter": "Green"})
        assert fin["finalized"] == 2 and fin["restoredLinkGroups"] == 1
        vl = s.exec("""
v10 = timeline.GetItemListInTrack('video', 1)[0]
result = {'linked': [x.GetUniqueId() for x in v10.GetLinkedItems()], 'color': v10.GetClipColor(), 'tl': project.GetCurrentTimeline().GetName()}
""")
        assert vl == {"linked": ["a1-0"], "color": "Green", "tl": "Main Cut"}, vl


def _take_op(**mapping):
    return {"op": "add_take_conform", "mappings": [{"target": "V1:0", **mapping}]}


def test_add_take_conform_checks_frames_while_planning():
    good = {"target": "V3:0", "newMediaName": "A003_50P_RAW.MOV"}
    with Serval() as s:
        for frames in ({"startFrame": "01:00:01:00"}, {"startFrame": 0, "endFrame": "48"}, {"startFrame": True}, {"endFrame": 144}):
            for flags in (["--dry-run"], []):
                bad = {"target": "V1:0", "newMediaName": "A001_RAW.MOV", **frames}
                err = s.fails({"op": "add_take_conform", "mappings": [good, bad]}, "INVALID_PARAMS", *flags)
                assert "Mapping #1" in err["error"], err
        assert s.exec("result = timeline.GetItemListInTrack('video', 3)[0].GetTakesCount()") == 0


def test_add_take_conform_warns_when_timecode_cannot_align():
    with Serval() as s:
        row = s.op(_take_op(newMediaName="A003_50P_RAW.MOV"), "--dry-run")["plan"][0]
        assert row["startFrame"] is None and "no_tc_alignment" in row["warnings"][0], row
        aligned = s.op(_take_op(newMediaName="A001_RAW.MOV"), "--dry-run")["plan"][0]
        by_offset = s.op(_take_op(newMediaName="A003_50P_RAW.MOV", useLeftOffset=True), "--dry-run")["plan"][0]
        assert aligned["warnings"] == by_offset["warnings"] == [] and by_offset["startFrame"] == 48, (aligned, by_offset)
        assert "no_tc_alignment" in s.op(_take_op(newMediaName="A003_50P_RAW.MOV"))["succeeded"][0]["warnings"][0]


def test_add_take_conform_relinks_and_keeps_results_when_add_take_fails():
    state = "result = [i.GetUniqueId() for i in timeline.GetItemListInTrack('video', 1)[0].GetLinkedItems()]"
    with Serval() as s:
        for failure, error in (("return False", "AddTake returned False"), ("raise ValueError('bad extents')", "ValueError: bad extents")):
            s.exec(f"def add(*a):\n    {failure}\ntimeline.GetItemListInTrack('video', 1)[0].AddTake = add")
            res = s.op({"op": "add_take_conform", "mappings": [
                {"target": "V1:0", "newMediaName": "A001_RAW.MOV"},
                {"target": "V3:0", "newMediaName": "A003_50P_RAW.MOV"},
            ], "skipIfMatched": False}, expect_ok=False)
            assert res["succeededCount"] == 1 and res["failed"][0]["id"] == "v1-0" and error in res["failed"][0]["error"], res
            assert s.exec(state) == ["a1-0"]


def test_add_take_conform_leaves_transitions_alone():
    with Serval() as s:
        s.exec("timeline.GetItemListInTrack('video', 1)[1]._mpi = project._mpis['proxy']")
        track = {"op": "add_take_conform", "mappings": [{"target": {"track": "V1"}, "newMediaName": "A001_RAW.MOV"}]}
        assert [r["id"] for r in s.op(track, "--dry-run")["plan"]] == ["v1-0", "v1-1", "v1-2"]
        s.exec("""
clip = timeline.GetItemListInTrack('video', 1)[0]
real = clip.AddTake
def drops_transition(*a):
    timeline._tracks['video'][1].pop(1)
    return real(*a)
clip.AddTake = drops_transition
""")
        res = s.op(_take_op(newMediaName="A001_RAW.MOV"))
        assert res["transitionsBefore"] == {"V1": 1} and res["transitionsAfter"] == {} and res["transitionsDelta"] == {"V1": -1}, res


def test_conform_audit_lists_close_frame_rates_and_untranslated_compounds():
    with Serval() as s:
        s.exec("project._mpis['raw']._props['FPS'] = '23.976'\nproject._mpis['compound']._props['Type'] = 'Verbundclip'")
        audit = s.data("audit")
        assert {"v2-frz", "v2-neg"} <= {r["id"] for r in audit["fpsMismatch"]}, audit["fpsMismatch"]
        assert [r["id"] for r in audit["compounds"]] == ["v2-comp", "a1-comp"], audit["compounds"]
        assert [r["id"] for r in audit["offline"]] == ["v1-0", "a1-0"], audit["offline"]


def test_replace_clip_safe():
    with Serval() as s:
        new_rev = s.write("A002_REV_UPSCALED.mov", b"upscaled")
        s.fails({
            "op": "replace_clip_safe",
            "checkFfprobe": False,
            "replacements": [
                {"mediaName": "A002_REV.mov", "newPath": new_rev},
                {"mediaName": "A001_RAW.MOV", "newPath": s.path("does_not_exist.mov")},
            ],
        }, "FILE_NOT_FOUND")
        untouched = s.exec("""
mpi = [c for c in mp.GetRootFolder().GetClipList() if c.GetName() == 'A002_REV.mov'][0]
result = len(mpi.replace_calls)
""")
        assert untouched == 0, "replace_clip_safe mutated entry #0 before validating entry #1"

        rep = {"op": "replace_clip_safe", "replacements": [{"mediaName": "A002_REV.mov", "newPath": new_rev}], "checkFfprobe": False}
        rd = s.op(rep, "--dry-run")
        assert rd["plan"][0]["currentTimelineUsage"] == 1 and rd["plan"][0]["globalUsage"] == 3
        assert any("used_in_other_timelines" in w for w in rd["plan"][0]["warnings"])
        assert any("reversed" in w for w in rd["plan"][0]["warnings"])

        s.exec(f"import wf_replace\nwf_replace.real_ffprobe_info = wf_replace.ffprobe_info\nwf_replace.ffprobe_info = lambda p: {{'fps': 60.0, 'nbFrames': 999, 'duration': 16.65}} if p == {new_rev!r} else None")
        try:
            s.fails({**rep, "checkFfprobe": True}, "REPLACE_MISMATCH_BLOCKED")
        finally:
            s.exec("import wf_replace\nwf_replace.ffprobe_info = wf_replace.real_ffprobe_info")

        rl = s.op(rep)
        assert rl["replaced"] == 1 and rl["videoTrackDrifts"] == []


def _fake_probe(s, infos):
    s.exec(f"import wf_replace\nprobe_infos = {infos!r}\nwf_replace.ffprobe_info = lambda p, infos=probe_infos: infos.get(p)")


def test_replace_clip_safe_dry_run_shows_what_live_blocks():
    slow = {"width": 1920, "height": 1080, "fps": 23.976, "nbFrames": 240, "duration": 10.01}
    with Serval() as s:
        new_ok, new_bad = s.write("ok.mov", b"ok"), s.write("bad.mov", b"bad")
        _fake_probe(s, {new_ok: {**slow, "fps": 24.0}, new_bad: slow})
        rep = {"op": "replace_clip_safe", "replacements": [
            {"mediaName": "A001_RAW.MOV", "newPath": new_ok},
            {"mediaName": "A002_REV.mov", "newPath": new_bad},
        ]}
        dry = s.op(rep, "--dry-run", expect_ok=False)
        assert dry["wouldReplace"] == 0 and dry["wouldBlock"] == 1 and [r.get("blocked") for r in dry["plan"]] == [None, True], dry
        assert "fps_mismatch:24.0->23.976" in dry["plan"][1]["warnings"], dry
        s.fails(rep, "REPLACE_MISMATCH_BLOCKED")
        allowed = s.op({**rep, "allowMismatch": True}, "--dry-run")
        assert allowed["wouldReplace"] == 2 and allowed["wouldBlock"] == 0, allowed


def test_replace_clip_safe_warns_when_the_new_file_was_not_compared():
    with Serval() as s:
        new = s.write("A001_RAW_v2.braw", b"raw")
        _fake_probe(s, {})
        rep = {"op": "replace_clip_safe", "replacements": [{"mediaName": "A001_RAW.MOV", "newPath": new}]}
        assert "new_media_not_probed" in s.op(rep, "--dry-run")["plan"][0]["warnings"]
        assert "new_media_not_probed" not in s.op({**rep, "checkFfprobe": False}, "--dry-run")["plan"][0]["warnings"]
        live = s.op(rep)
        assert live["replaced"] == 1 and "new_media_not_probed" in live["results"][0]["warnings"], live


def test_replace_clip_safe_reports_moved_clips_and_needs_no_timeline():
    with Serval() as s:
        new = s.write("new.mov", b"new")
        rep = {"op": "replace_clip_safe", "checkFfprobe": False, "replacements": [{"mediaName": "A001_RAW.MOV", "newPath": new}]}
        s.exec("""
raw = project._mpis['raw']
def shifts(path):
    timeline.GetItemListInTrack('video', 2)[2]._left = 7
    timeline._tracks['video'][3].clear()
    return True
raw.ReplaceClipPreserveSubClip = shifts
""")
        assert s.op(rep)["videoTrackDrifts"] == [
            {"id": "v2-frz", "name": "Freeze_Clip.mov", "diffs": {"leftOffset": [0, 7]}},
            {"id": "v3-50p", "kind": "missing_after"},
        ]
        s.exec("project._current = None")
        assert s.op(rep, "--dry-run")["plan"][0]["currentTimelineUsage"] == 0
        assert s.op(rep)["videoTrackDrifts"] == []


def test_ffprobe_info_and_mismatches():
    import wf_replace

    stream = {"width": 1920, "height": 1080, "avg_frame_rate": "24000/1001", "r_frame_rate": "90000/1", "nb_frames": "240"}
    reply = {"streams": [stream], "format": {"duration": "10.01"}}
    with tempfile.NamedTemporaryFile() as clip, patch.object(wf_replace.shutil, "which", return_value="ffprobe"), \
            patch.object(wf_replace.subprocess, "run") as run:
        run.return_value.returncode, run.return_value.stdout = 0, json.dumps(reply)
        info = wf_replace.ffprobe_info(clip.name)
        assert info == {"width": 1920, "height": 1080, "fps": 23.976, "nbFrames": 240, "duration": 10.01}, info
        run.return_value.stdout = '{"streams": []}'
        assert wf_replace.ffprobe_info(clip.name) is None

    other = {**info, "fps": 24.0, "nbFrames": 239}
    assert wf_replace.probe_mismatches(info, other) == ["fps_mismatch:23.976->24.0", "frame_count_mismatch:240->239"]
    assert wf_replace.probe_mismatches({**info, "fps": 29.97}, {**info, "fps": 30.0}) == ["fps_mismatch:29.97->30.0"]
    assert wf_replace.probe_mismatches(info, {**info, "fps": 23.98, "nbFrames": None, "duration": 11.0}) == ["duration_mismatch:10.01s->11.0s"]


def test_replace_clip_safe_rejects_a_path_shared_by_a_subclip():
    with Serval() as s:
        raw = s.path("A001_RAW.MOV")
        s.exec(f"raw = project._mpis['raw']\nmp.GetRootFolder()._clips.append(type(raw)('mpi-sub-0099', 'A001_RAW subclip', {raw!r}))")
        rep = {"op": "replace_clip_safe", "checkFfprobe": False, "replacements": [{"oldPath": raw, "newPath": s.path("A002_REV.mov")}]}
        err = s.fails(rep, "AMBIGUOUS_TARGET", "--dry-run")
        assert err["errorDetail"]["details"] == {"ids": ["mpi-raw-0002", "mpi-sub-0099"]}, err
        rep["replacements"][0] = {"mediaId": "mpi-raw-0002", "newPath": s.path("A002_REV.mov")}
        assert s.op(rep, "--dry-run")["plan"][0]["mediaId"] == "mpi-raw-0002"
        rep["replacements"][0] = {"oldPath": s.path("A003_50P_RAW.MOV"), "newPath": s.path("A002_REV.mov")}
        assert s.op(rep, "--dry-run")["plan"][0]["mediaId"] == "mpi-50p-r-0009"


def test_batch_append_and_append_clips():
    secondary = """
sec = [project.GetTimelineByIndex(i) for i in range(1, project.GetTimelineCount()+1) if project.GetTimelineByIndex(i).GetName() == 'Secondary Cut'][0]
result = {'cur': project.GetCurrentTimeline().GetName(), 'secV1': len(sec.GetItemListInTrack('video', 1))}
"""
    with Serval() as s:
        nc = s.do([{
            "op": "batch_append",
            "timeline": "Secondary Cut",
            "clips": [{"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86400, "startFrame": 0, "endFrame": 48, "mediaType": 1}],
        }], "--snapshot")
        assert nc["ok"] and nc["data"]["snapshot"].startswith("Secondary Cut_serval_snap_"), nc
        assert nc["data"]["results"][0]["result"]["timeline"] == "Secondary Cut"
        assert s.exec(secondary) == {"cur": "Main Cut", "secV1": 1}

        s.op({
            "op": "append_clips",
            "timeline": "Secondary Cut",
            "clips": [{"name": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86500, "startFrame": 0, "endFrame": 24, "mediaType": 1}],
        })
        assert s.exec(secondary) == {"cur": "Main Cut", "secV1": 2}

        s.fails({
            "op": "batch_append",
            "clips": [
                {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 88000, "startFrame": 0, "endFrame": 60, "mediaType": 1},
                {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 88030, "startFrame": 0, "endFrame": 60, "mediaType": 1},
            ],
        }, "TRACK_COLLISION")
        s.fails({
            "op": "batch_append",
            "clips": [{"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86300, "mediaType": 1}],
        }, "TRACK_COLLISION")
        va = s.fails({
            "op": "batch_append",
            "clips": [{"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86810, "startFrame": 0, "endFrame": 40}],
        }, "TRACK_COLLISION")
        assert "A1" in va["error"], va

        ga = s.op({"op": "batch_append", "chainFromEnd": True, "skipExistingStarts": True, "clips": [
            {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86400, "startFrame": 0, "endFrame": 48, "mediaType": 1},
            {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 87100, "startFrame": 0, "endFrame": 48, "mediaType": 1},
            {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "startFrame": 48, "endFrame": 96, "mediaType": 1},
        ]})
        assert ga["skippedCount"] == 1 and ga["appended"] == 2 and ga["items"][1]["start"] == ga["items"][0]["end"] == 87148


def _append_op(*clips, **options):
    return {"op": "batch_append", "clips": [{"trackIndex": 1, **c} for c in clips], **options}


def test_batch_append_checks_only_the_tracks_a_clip_uses():
    with Serval() as s:
        s.exec("""
kind = type(project._mpis['raw'])
clips = mp.GetRootFolder()._clips
clips.append(kind('mpi-snd', 'Score.wav', '/media/Score.wav', '音频'))
clips[-1]._props.update({'Resolution': '', 'Video Codec': '', 'Audio Ch': '2'})
clips.append(kind('mpi-mute', 'Silent.mov', '/media/Silent.mov', '视频'))
clips[-1]._props.update({'Audio Codec': '', 'Audio Ch': '0'})
clips.append(kind('mpi-old', 'Legacy.wav', '/media/Legacy.wav', 'Audio'))
for key in ('Resolution', 'Video Codec', 'Audio Ch'):
    del clips[-1]._props[key]
""")
        placed = {"startFrame": 0, "endFrame": 24}
        for name, free_at, busy_at, track in (
            ("Score.wav", 86600, 86400, "A1"),
            ("Legacy.wav", 86600, 86400, "A1"),
            ("Silent.mov", 86810, 86410, "V1"),
        ):
            row = s.op(_append_op({"mediaName": name, "recordFrame": free_at, **placed}), "--dry-run")
            assert row["collisions"] == [] and row["plan"][0]["track"] == track, (name, row)
            row = s.op(_append_op({"mediaName": name, "recordFrame": busy_at, **placed}), "--dry-run", expect_ok=False)
            assert [c["track"] for c in row["collisions"]] == [track], (name, row)


def test_batch_append_treats_a_still_without_range_as_unknown_length():
    still = {"mediaName": "Title_v2.png", "trackIndex": 2}
    with Serval() as s:
        before_clip = _append_op({**still, "recordFrame": 86380})
        dry = s.op(before_clip, "--dry-run", expect_ok=False)
        assert dry["collisions"][0]["estimatedEnd"] is None and dry["plan"][0]["estimatedDuration"] is None, dry
        err = s.fails(before_clip, "TRACK_COLLISION")
        assert "startFrame" in err["errorDetail"]["fix"] and "endFrame" in err["errorDetail"]["fix"], err
        assert s.op(_append_op({**still, "recordFrame": 86380, "startFrame": 0, "endFrame": 20}), "--dry-run")["collisions"] == []

        followed = _append_op({**still, "recordFrame": 87000}, {**still, "recordFrame": 87100, "startFrame": 0, "endFrame": 24})
        assert s.op(followed, "--dry-run", expect_ok=False)["collisions"][0]["conflictsWith"] == [87000, None]
        s.fails(followed, "TRACK_COLLISION")

        chained = _append_op(still, {"mediaName": "A001_RAW.MOV", "trackIndex": 2, "startFrame": 0, "endFrame": 24}, chainFromEnd=True)
        dry = s.op(chained, "--dry-run")
        assert dry["collisions"] == [] and [p["recordFrame"] for p in dry["plan"]] == [87000, None], dry
        beside = {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "startFrame": 0, "endFrame": 24}
        mixed = _append_op({**still, "trackIndex": 1}, beside, {**beside, "mediaType": 2, "recordFrame": 87100}, chainFromEnd=True)
        assert [c["track"] for c in s.op(mixed, "--dry-run", expect_ok=False)["collisions"]] == ["A1"]
        live = s.op(chained)["items"]
        assert live[1]["start"] == live[0]["end"], live
        assert s.op(_append_op({**still, "recordFrame": 90000}))["appended"] == 1


def test_batch_append_range_with_one_end():
    raw = {"mediaName": "A001_RAW.MOV", "trackIndex": 3, "recordFrame": 86350, "mediaType": 1}
    with Serval() as s:
        dry = s.op(_append_op({**raw, "startFrame": 200}, {**raw, "endFrame": 30, "recordFrame": 88000}), "--dry-run")
        assert dry["collisions"] == [] and [p["estimatedDuration"] for p in dry["plan"]] == [40, 30], dry
        assert s.op(_append_op({**raw, "startFrame": 100}), "--dry-run", expect_ok=False)["collisions"][0]["estimatedEnd"] == 86490


def test_batch_append_counts_whole_frames():
    clip = {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "mediaType": 1, "startFrame": 0}
    with Serval() as s:
        s.exec("project._mpis['raw']._props['FPS'] = '23.976'")
        s.op(_append_op({**clip, "recordFrame": 90000, "endFrame": 100}, {**clip, "recordFrame": 90100, "endFrame": 100}))
        s.exec("project._mpis['raw']._props['FPS'] = '48'")
        half = _append_op({**clip, "recordFrame": 91000, "endFrame": 25}, {**clip, "recordFrame": 91012, "endFrame": 24})
        s.fails(half, "TRACK_COLLISION")


def test_batch_append_chain_moves_past_linked_audio():
    clip = {"mediaName": "A001_RAW.MOV", "startFrame": 0, "endFrame": 48}
    with Serval() as s:
        chain = _append_op(clip, {**clip, "mediaType": 2}, {**clip, "endFrame": 12}, chainFromEnd=True)
        dry = s.op(chain, "--dry-run")
        assert dry["collisions"] == [] and [p["recordFrame"] for p in dry["plan"]] == [87000, 87048, 87096], dry
        assert [i["start"] for i in s.op(chain)["items"]] == [87000, 87048, 87096]
    with Serval() as s:
        chain = _append_op({**clip, "mediaType": 2, "recordFrame": 86600}, clip, chainFromEnd=True)
        assert [p["recordFrame"] for p in s.op(chain, "--dry-run")["plan"]] == [86600, 87000]
        assert [i["start"] for i in s.op(chain)["items"]] == [86600, 87000]


def test_batch_append_chain_names_every_position():
    clip = {"mediaName": "A001_RAW.MOV", "startFrame": 0, "endFrame": 48, "mediaType": 1}
    with Serval() as s:
        s.exec("calls = mp.append_calls = []\nreal = mp.AppendToTimeline\nmp.AppendToTimeline = lambda infos, calls=calls, real=real: calls.extend(infos) or real(infos)")
        s.op(_append_op(clip, {**clip, "trackIndex": 3}, clip, chainFromEnd=True))
        assert s.exec("result = [i['recordFrame'] for i in mp.append_calls]") == [87000, 87000, 87048]
        s.op({"op": "create_timeline", "name": "Empty"})
        s.exec("timeline.GetEndFrame = lambda: 0")
        assert s.op(_append_op(clip, chainFromEnd=True))["items"][0]["start"] == 86400


def test_batch_append_fails_when_resolve_places_fewer_clips():
    clip = {"mediaName": "A001_RAW.MOV", "startFrame": 0, "endFrame": 24, "mediaType": 1}
    clips = [{**clip, "recordFrame": f} for f in (90000, 90100, 90200)]
    with Serval() as s:
        s.exec("mp.real_append = mp.AppendToTimeline")
        for refused, options in (("[]", {"chunkSize": 1}), ("[None]", {"chunkSize": 1}), ("[]", {"chainFromEnd": True})):
            s.exec(f"mp.AppendToTimeline = lambda infos: mp.real_append(infos) if infos[0]['recordFrame'] == 90000 else {refused}")
            res = s.do([_append_op(*clips, checkCollisions=False, **options), {"op": "save_project"}])["data"]
            assert res["executed"] == 1 and res["results"][0]["errorDetail"]["code"] == "WORKFLOW_ERROR", res
            details = res["results"][0]["errorDetail"]["details"]
            assert details["requested"] == 3 and [i["start"] for i in details["items"]] == [90000], details
        assert s.op(_append_op({**clip, "recordFrame": 86400}, skipExistingStarts=True))["appended"] == 0


def test_batch_move_clips_splits_large_moves_and_reads_back():
    with Serval() as s:
        ids = s.exec("""
kind = type(project._mpis['raw'])
extra = [kind(f'bulk-{i:03d}', f'bulk {i}', f'/media/bulk{i}.mov') for i in range(130)]
mp.GetRootFolder()._clips.extend(extra)
result = [c.GetUniqueId() for c in extra]
""")
        move = {"op": "batch_move_clips", "chunkSize": 500, "moves": [{"clipIds": ids, "targetFolder": "Master/Bulk"}]}
        assert s.op(move, "--dry-run")["moves"][0]["chunks"] == 3
        moved = s.op(move)
        assert moved["ok"] is True and moved["moves"][0]["verifiedLanded"] == 130, moved

        s.exec("mp.MoveClips = lambda clips, folder: True")
        lost = s.op({"op": "batch_move_clips", "moves": [{"clipIds": ids[:2], "targetFolder": "Master/Other"}]}, expect_ok=False)
        assert lost["moves"][0]["missingIds"] == ids[:2] and lost["moves"][0]["verified"] is False, lost


def test_batch_move_clips_reports_a_lost_connection():
    with Serval() as s:
        s.exec("""
root = mp.GetRootFolder()
root.walks = 0
def subfolders():
    root.walks += 1
    if root.walks % 2 == 0:
        raise RuntimeError('remote handle gone')
    return []
root.GetSubFolderList = subfolders
""")
        for create in (True, False):
            s.do_err("CONNECTION_LOST", [
                {"op": "batch_move_clips", "moves": [{"clipNames": ["A001_RAW.MOV"], "targetFolder": "Master/X", "createFolder": create}]},
            ])


def test_decompose_compound_counts_linked_parts_once():
    both = {"op": "decompose_compound", "target": {"ids": ["v2-comp", "a1-comp"]}}
    with Serval() as s:
        linked = {**both, "decomposeLinked": True}
        dry = s.op(linked, "--dry-run")
        assert dry["wouldDecompose"] == 1 and dry["targets"] == [{"id": "v2-comp", "name": "Compound_01"}], dry
        assert s.op(both, "--dry-run")["wouldDecompose"] == 2
        assert s.op(linked)["decomposed"] == 1


def test_workflow_ops_stop_the_batch_when_resolve_refuses():
    with Serval() as s:
        s.exec("""
clip, comp = timeline.GetItemListInTrack('video', 1)[0], timeline.GetItemListInTrack('video', 2)[1]
clip._takes = [(None, 0, 1)]
clip.AddTake = clip.FinalizeTake = lambda *a: False
comp.DecomposeInPlace = lambda linked: False
raw = project._mpis['raw']
raw.SetClipProperty = lambda k, v: False
raw.ReplaceClipPreserveSubClip = lambda path: False
mp.MoveClips = lambda clips, folder: False
""")
        for spec in (
            _take_op(newMediaName="A001_RAW.MOV"),
            {"op": "finalize_takes"},
            {"op": "decompose_compound", "target": "V2:1"},
            {"op": "set_color_space_batch", "items": [{"mediaName": "A001_RAW.MOV", "value": "Rec.709 Gamma 2.4"}]},
            {"op": "replace_clip_safe", "checkFfprobe": False, "replacements": [{"mediaName": "A001_RAW.MOV", "newPath": s.path("A002_REV.mov")}]},
            {"op": "batch_move_clips", "moves": [{"clipNames": ["A001_RAW.MOV"], "targetFolder": "Master/X"}]},
        ):
            res = s.do([spec, {"op": "save_project"}])["data"]
            assert res["executed"] == 1 and res["results"][0]["result"]["ok"] is False, res
        assert s.op(_take_op(newMediaName="nope.mov"), "--dry-run", expect_ok=False)["failedCount"] == 1


def test_finalize_takes_reports_link_groups_it_could_not_restore():
    with Serval() as s:
        s.op(_take_op(newMediaName="A001_RAW.MOV"))
        fin = s.op({"op": "finalize_takes", "restoreLinkGroups": [["v1-0", "a1-0"], ["v1-0", "gone"]]}, expect_ok=False)
        assert fin["finalized"] == 1 and fin["restoredLinkGroups"] == 1 and fin["failedCount"] == 1, fin
        assert fin["failed"][0]["linkGroup"] == ["v1-0", "gone"] and fin["failed"][0]["error"], fin


def test_workflow_flags_must_be_booleans():
    with Serval() as s:
        append = _append_op({"mediaName": "A001_RAW.MOV", "recordFrame": 90000})
        take = _take_op(newMediaName="A001_RAW.MOV")
        decompose = {"op": "decompose_compound", "target": "V2:1"}
        render = {"op": "batch_render_ranges", "targetDir": s.path("r")}
        swap = {"mediaName": "A001_RAW.MOV", "newPath": s.path("A002_REV.mov")}
        replace = {"op": "replace_clip_safe", "replacements": [swap]}

        def specs(val):
            for op, keys in (
                (append, ("checkCollisions", "chainFromEnd", "skipExistingStarts")),
                (take, ("skipIfMatched", "unlinkAudio", "selectNewTake", "allowTailFallback", "restoreStillRange")),
                (decompose, ("decomposeLinked",)),
                (render, ("startRender", "renderAtSourceResolution", "disableSizingAndBlanking")),
                (replace, ("checkFfprobe", "allowMismatch")),
            ):
                yield from ({**op, key: val} for key in keys)
            yield _take_op(newMediaName="A001_RAW.MOV", useLeftOffset=val)
            yield {**replace, "replacements": [{**swap, "preserveSubClip": val}]}
            yield {"op": "batch_move_clips", "moves": [{"clipNames": ["A001_RAW.MOV"], "targetFolder": "Master/X", "createFolder": val}]}

        for bad in ("false", 1):
            for flags in (["--dry-run"], []):
                res = s.do(list(specs(bad)), "--continue-on-error", *flags)["data"]["results"]
                assert [r.get("errorDetail", {}).get("code") for r in res] == ["INVALID_PARAMS"] * 17, res
        res = s.do(list(specs(None)), "--dry-run")["data"]
        assert res["executed"] == 17 and res["failed"] == 0, res


def test_bins_render_and_timeline_roundtrip():
    with Serval() as s:
        s.fails({
            "op": "batch_move_clips",
            "moves": [{"clipNames": ["A001_RAW.MOV"], "targetFolder": "Master/NoSuchBin", "createFolder": False}],
        }, "FOLDER_NOT_FOUND", "--dry-run")
        mv = s.op({"op": "batch_move_clips", "moves": [
            {"clipNames": ["A001_RAW.MOV", "Title_v2.png"], "targetFolder": "Master/RAW/Day1", "createFolder": True},
        ]})["moves"][0]
        assert mv["verified"] is True and mv["verifiedLanded"] == 2

        r0 = s.fails({"op": "rename_bin", "path": "Master", "name": "NewRoot"}, "INVALID_PARAMS", "--dry-run")
        assert "root 'Master'" in r0["error"], r0
        r0 = s.fails({"op": "rename_bin", "path": "Master/RAW/Day1", "name": "Bad/Name"}, "INVALID_PARAMS", "--dry-run")
        assert "path separators" in r0["error"], r0

        ej = s.op({"op": "batch_render_ranges", "targetDir": s.path("renders_empty"), "jobs": [], "startRender": True})
        assert ej["queuedJobIds"] == [] and ej["started"] is False
        assert s.exec("result = {'calls': project.start_render_calls, 'jobs': len(project.render_jobs)}") == {"calls": 0, "jobs": 0}

        r0 = s.fails({"op": "batch_render_ranges", "targetDir": s.tmp, "jobs": [{"markIn": 100, "markOut": 50}]}, "INVALID_PARAMS", "--dry-run")
        assert "markIn (100) > markOut (50)" in r0["error"], r0
        r0 = s.fails({"op": "batch_render_ranges", "targetDir": s.tmp, "jobs": [{"endFrame": 0}]}, "INVALID_PARAMS", "--dry-run")
        assert "endFrame must be > 0" in r0["error"], r0
        r0 = s.fails({"op": "export_timeline", "path": s.path("bad.fcpxml"), "format": "fcpxml11"}, "INVALID_PARAMS", "--dry-run")
        assert "'fcpxml11'" in r0["error"], r0

        otio_out = s.path("roundtrip.otio")
        render = {
            "op": "batch_render_ranges", "timeline": "Main Cut", "preset": "Premiere XML", "renderMode": 0,
            "targetDir": s.path("renders"), "formatWidth": 3840, "formatHeight": 2160,
            "renderAtSourceResolution": True, "disableSizingAndBlanking": True, "flatPass": 1,
            "settings": {"ReplaceExistingFilesInPlace": True},
            "jobs": [{"name": "EP01", "markIn": 0, "endFrame": 120, "settings": {"ReplaceExistingFilesInPlace": True}}],
            "exportTimeline": {"path": otio_out, "format": "otio"},
        }
        rn_dr = s.op(render, "--dry-run")
        assert rn_dr["exportTimeline"]["timeline"] == "Main Cut"
        assert any("job_0" in w for w in rn_dr["warnings"])
        rn = s.op(render)
        assert len(rn["queuedJobIds"]) == 1 and os.path.isfile(otio_out)
        rj = s.exec("result = project.GetRenderJobList()[0]['settings']")
        assert rj["MarkIn"] == 0 and rj["MarkOut"] == 119 and rj["FormatWidth"] == 3840
        assert rj["RenderAtSourceResolution"] is True and rj["DisableSizingAndBlankingOutput"] is True and rj["FlatPass"] == 1

        imp_file = s.write("extra_clip.mov", b"clip")
        r21 = s.do([
            {"op": "trim", "target": "V2:0", "start": 86850, "end": 86950},
            {"op": "rename_bin", "folderPath": "Master/RAW/Day1", "name": "Day1_Renamed"},
            {"op": "decompose_compound", "target": {"ids": ["v2-comp", "a1-comp", "v1-0"]}, "decomposeLinked": True},
            {"op": "import_timeline", "path": otio_out, "timelineName": "Reimported", "setProjectSettings": False, "sourceClipsFolders": ["Master/RAW/Day1_Renamed"]},
            {"op": "import_media", "paths": [imp_file]},
            {"op": "add_marker", "target": "VFX: Shot 01", "frameId": 12, "color": "Red", "name": "Note"},
            {"op": "delete_marker", "target": "VFX: Shot 01", "frameId": 12},
        ])
        assert r21["ok"] and r21["data"]["failed"] == 0, r21
        tr_r = r21["data"]["results"][0]["result"]["results"][0]
        assert tr_r["start"] is True and tr_r["end"] is True and tr_r["startAfter"] == 86850 and tr_r["endAfter"] == 86950
        assert r21["data"]["results"][1]["result"]["verified"] is True
        dec_r = r21["data"]["results"][2]["result"]
        assert dec_r["decomposed"] == 1 and dec_r["failedCount"] == 0 and dec_r["failed"] == []
        assert dec_r["results"][0] == {"id": "v2-comp", "name": "Compound_01", "ok": True}
        assert len(dec_r["skippedNonCompounds"]) == 1 and dec_r["skippedNonCompounds"][0]["id"] == "v1-0"
        assert r21["data"]["results"][3]["result"]["timeline"] == "Reimported"
        assert r21["data"]["results"][6]["result"]["ok"] is True and r21["data"]["results"][6]["result"]["applied"] == 1

        imp_chk = s.exec("""
path, opts = mp.last_import
result = {
    'setProj': opts.get('setProjectSettings'),
    'folderNames': [f.GetName() for f in opts.get('sourceClipsFolders', [])],
    'importMediaIsStr': isinstance(mp.last_import_media[0], str),
}
""")
        assert imp_chk == {"setProj": False, "folderNames": ["Day1_Renamed"], "importMediaIsStr": True}, imp_chk

        r0 = s.fails({"op": "trim", "target": "V2:0", "end": 86900, "duration": 50}, "INVALID_PARAMS")
        assert "both 'end' and 'duration'" in r0["error"], r0


def test_batch_render_ranges_restores_current_timeline():
    with Serval() as s:
        rn = s.op({
            "op": "batch_render_ranges", "timeline": "Secondary Cut", "targetDir": s.path("renders_sec"),
            "jobs": [{"markIn": 0, "markOut": 10}, {"markIn": 20, "markOut": 30}], "startRender": True,
        })
        assert len(rn["queuedJobIds"]) == 2 and rn["started"] is True and rn["timelineRestored"] is True, rn
        chk = s.exec("result = {'cur': project.GetCurrentTimeline().GetName(), 'jobs': project.render_job_timelines, 'start': project.start_render_timelines}")
        assert chk == {"cur": "Main Cut", "jobs": ["Secondary Cut", "Secondary Cut"], "start": ["Main Cut"]}, chk


_RENDER_CALLS = "result = {'jobs': len(project.render_jobs), 'starts': project.start_render_calls}"


def test_batch_render_ranges_checks_the_export_before_queueing():
    with Serval() as s:
        for export, code in (
            ({"format": "otio"}, "INVALID_PARAMS"),
            ({}, "INVALID_PARAMS"),
            ({"path": s.path("x.otio"), "format": "bogus"}, "INVALID_PARAMS"),
            ({"path": s.path("x.otio"), "timeline": "Nope"}, "TIMELINE_NOT_FOUND"),
        ):
            s.fails({"op": "batch_render_ranges", "targetDir": s.path("r"), "startRender": True, "exportTimeline": export}, code)
        assert s.exec(_RENDER_CALLS) == {"jobs": 0, "starts": 0}
        for number, flag in enumerate(("dryRun", "dry_run"), 1):  # Only the op itself can be a dry run.
            export = {"path": s.path(f"{flag}.otio"), flag: True}
            res = s.op({"op": "batch_render_ranges", "targetDir": s.path("r"), "exportTimeline": export})
            assert res["queuedJobIds"] == [f"job-00{number}"] and res["exportTimeline"]["exists"] is True, res


def test_batch_render_ranges_fails_but_keeps_job_ids_after_queueing():
    with Serval() as s:
        render = {"op": "batch_render_ranges", "targetDir": s.path("r"), "startRender": True, "exportTimeline": {"path": s.path("x.otio")}}
        assert s.op(render)["ok"] is True
        s.exec("timeline.Export = lambda *a: False")
        refused = s.op(render, expect_ok=False)
        s.exec("def boom(*a):\n    raise OSError('disk full')\ntimeline.Export = boom")
        raised = s.op(render, expect_ok=False)
        assert raised["exportTimeline"] == {"ok": False, "error": "OSError: disk full"}, raised
        s.exec("del timeline.Export\nproject.StartRendering = lambda ids: False")
        res = s.do([render, {"op": "save_project"}])["data"]
        assert res["executed"] == 1 and res["results"][0]["result"]["started"] is False, res
        for idx, out in enumerate((refused, raised, res["results"][0]["result"]), 2):
            assert out["queuedJobIds"] == [f"job-00{idx}"] and "already in the render queue" in out["note"], out


def test_batch_render_ranges_reads_marks_from_settings():
    marks = {"MarkIn": 86410, "MarkOut": 86420}
    with Serval() as s:
        def jobs(*jobs, **options):
            return s.op({"op": "batch_render_ranges", "targetDir": s.tmp, "jobs": list(jobs), **options}, "--dry-run")["jobs"]

        assert jobs({}, settings=marks)[0] == {"TargetDir": s.tmp, **marks, "SelectAllFrames": False}
        assert jobs({"settings": marks})[0]["SelectAllFrames"] is False
        assert jobs({"settings": {**marks, "SelectAllFrames": True}})[0]["SelectAllFrames"] is True
        assert jobs({})[0] == {"TargetDir": s.tmp, "SelectAllFrames": True}
        for bad in ({"MarkIn": 20, "MarkOut": 10}, {"MarkIn": -1}):
            s.fails({"op": "batch_render_ranges", "targetDir": s.tmp, "settings": bad}, "INVALID_PARAMS", "--dry-run")
        after_end = {"op": "batch_render_ranges", "targetDir": s.tmp, "jobs": [{"name": "Tail", "markIn": 87000}]}
        assert "86999" in s.fails(after_end, "INVALID_PARAMS", "--dry-run")["error"]
        longer = s.do([{"op": "append_clips", "clips": ["A001_RAW.MOV"]}, after_end], "--dry-run")["data"]
        assert longer["failed"] == 0 and longer["results"][1]["result"]["targetDependsOnEarlierOp"] is True, longer


def test_batch_render_ranges_jobs_do_not_inherit_settings():
    first = {"name": "EP01", "markIn": 86400, "markOut": 86500}
    with Serval() as s:
        render = {"op": "batch_render_ranges", "targetDir": s.path("r"), "renderMode": 0}
        queued = "result = [(j['mode'], j['settings']) for j in project.GetRenderJobList()]"

        s.op({**render, "jobs": [first, {"name": "EP02", "markIn": 86600}, {"name": "EP03", "markOut": 86410}, {"name": "EP04"}]})
        got = [(j["CustomName"], j["SelectAllFrames"], j["MarkIn"], j["MarkOut"]) for _, j in s.exec(queued)]
        assert got[:3] == [("EP01", False, 86400, 86500), ("EP02", False, 86600, 86999), ("EP03", False, 86400, 86410)], got
        assert got[3][:2] == ("EP04", True), got

        for jobs, key in (
            ([first, {"markIn": 86600}], "CustomName"),
            ([{**first, "settings": {"ExportAudio": False}}, {"name": "EP02"}], "ExportAudio"),
            ([first, {"name": "EP02", "settings": {"SelectAllFrames": False}}], "MarkIn"),
        ):
            err = s.fails({**render, "jobs": jobs}, "INVALID_PARAMS", "--dry-run")
            assert "job #1" in err["error"] and key in err["error"], err

        s.exec("project.render_jobs.clear()")
        s.op({**render, "preset": "Master", "jobs": [{**first, "settings": {"ExportAudio": False}}, {"markIn": 86600}, {"markIn": 86700}]})
        assert s.exec("result = project.loaded_presets") == ["Master", "Master"]
        jobs = s.exec(queued)
        assert [mode for mode, _ in jobs] == [0, 0, 0] and jobs[0][1]["ExportAudio"] is False, jobs
        assert "CustomName" not in jobs[1][1] and "ExportAudio" not in jobs[1][1] and jobs[2][1]["MarkIn"] == 86700, jobs


def _assert_report_types(res, *, failed, skipped):
    for key, count in (("failed", failed), ("skipped", skipped)):
        if count is None:
            continue
        rows = res[key]
        assert isinstance(rows, list) and res[f"{key}Count"] == len(rows) == count, (key, res)
        assert all(isinstance(r, dict) and (r.get("error") or r.get("reason")) for r in rows), (key, res)
    assert not {"errors", "errorItems", "skippedItems", "failedItems"} & set(res), res


def test_workflow_failed_skipped_types():
    with Serval() as s:
        conform = {"op": "add_take_conform", "mappings": [
            "bad",
            {"target": "V1:0", "newMediaName": "A004_LATE_RAW.MOV"},
            {"target": "V2:0", "newMediaName": "Title_Old.png"},
        ]}
        _assert_report_types(s.op(conform, "--dry-run", expect_ok=False), failed=2, skipped=1)
        _assert_report_types(s.op(conform, expect_ok=False), failed=2, skipped=1)

        append = {"op": "batch_append", "skipExistingStarts": True, "checkCollisions": False, "clips": [
            {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86400, "startFrame": 0, "endFrame": 48, "mediaType": 1},
            {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 90000, "startFrame": 0, "endFrame": 48, "mediaType": 1},
        ]}
        _assert_report_types(s.op(append, "--dry-run"), failed=None, skipped=1)
        _assert_report_types(s.op(append), failed=None, skipped=1)

        new_rev = s.write("A002_REV_NEW.mov", b"new")
        s.exec("mpi = [c for c in mp.GetRootFolder().GetClipList() if c.GetName() == 'A002_REV.mov'][0]\nmpi.ReplaceClipPreserveSubClip = lambda p: False")
        rep = s.op({"op": "replace_clip_safe", "checkFfprobe": False, "replacements": [{"mediaName": "A002_REV.mov", "newPath": new_rev}]}, expect_ok=False)
        _assert_report_types(rep, failed=1, skipped=None)
        assert rep["failed"][0]["mediaId"] == "mpi-rev-0003" and rep["replaced"] == 0, rep

        s.exec("comp = [i for i in timeline.GetItemListInTrack('video', 2) if i.GetUniqueId() == 'v2-comp'][0]\ncomp.DecomposeInPlace = lambda linked=False: False")
        dec = s.op({"op": "decompose_compound", "target": {"ids": ["v2-comp"]}}, expect_ok=False)
        _assert_report_types(dec, failed=1, skipped=None)
        assert dec["failed"][0]["id"] == "v2-comp" and dec["decomposed"] == 0, dec

        fin = s.op({"op": "finalize_takes"})
        _assert_report_types(fin, failed=0, skipped=None)

        col = s.op({"op": "set_clip_color", "mapping": {"tr-0": "Blue", "v1-0": "Blue"}}, expect_ok=False)
        _assert_report_types(col, failed=1, skipped=None)
        assert col["failed"][0]["id"] == "tr-0", col

        trk = s.op({"op": "set_track_name", "trackType": "video", "trackIndex": 99, "name": "X"}, expect_ok=False)
        _assert_report_types(trk, failed=1, skipped=None)
        ok_trk = s.op({"op": "set_track_name", "trackType": "video", "trackIndex": 1, "name": "X"})
        _assert_report_types(ok_trk, failed=0, skipped=None)


def test_eager_multi_item_ops():
    with Serval() as s:
        eag = s.do([
            {"op": "set_clip_color", "target": {"track": "V1"}, "color": "Orange"},
            {"op": "set_lut", "target": {"track": "V1"}, "nodeIndex": 1, "lutPath": "/tmp/test.cube"},
        ], "--continue-on-error")
        assert eag["ok"] and eag["data"]["failed"] == 2, eag
        assert eag["data"]["results"][0]["ok"] is False and eag["data"]["results"][1]["ok"] is False, eag
        col_r = eag["data"]["results"][0]["result"]
        assert col_r["ok"] is False and col_r["count"] == 4 and col_r["applied"] == 3 and col_r["failedCount"] == 1 and col_r["skippedGenerators"] == 1, col_r
        lut_r = eag["data"]["results"][1]["result"]
        assert lut_r["ok"] is False and lut_r["count"] == 5 and lut_r["applied"] == 3 and lut_r["failedCount"] == 2, lut_r
        assert all(f["reason"] == "no_node_graph" for f in lut_r["failed"])
        _assert_report_types(col_r, failed=1, skipped=None)
        _assert_report_types(lut_r, failed=2, skipped=None)


def test_clip_color_generator_only_shape():
    with Serval() as s:
        gen_only = s.op({"op": "set_clip_color", "target": {"ids": ["v1-gen"]}, "color": "Blue"})
        mixed = s.op({"op": "set_clip_color", "target": {"ids": ["v1-0", "v1-gen"]}, "color": "Blue"})
        assert set(gen_only) == set(mixed), (gen_only, mixed)
        assert gen_only["count"] == 0 and gen_only["applied"] == 0 and gen_only["skippedGenerators"] == 1, gen_only


def test_color_space_doctor_page_guard_and_audit_log():
    with Serval() as s:
        cs = s.op({
            "op": "set_color_space_batch",
            "property": "Input Color Space",
            "items": [
                {"mediaId": "mpi-raw-", "value": "DJI D-Gamut/D-Log"},
                {"mediaId": "mpi-rev-", "value": "DJI D-Gamut/DJI D-Log"},
            ],
        }, expect_ok=False)
        assert cs["updated"] == 1 and cs["mismatches"] == 1

        doc = s.data("doctor")
        assert doc["liveProbe"]["ok"] is True
        assert doc["socket"]["mode"] == ("tcp-token" if sys.platform == "win32" else "0600")

        pg = s.data("do", "--stdin", stdin=json.dumps([
            {"op": "open_page", "page": "edit"},
            {"op": "apply_auto_color", "target": "V1:0"},
            {"op": "set_cdl", "target": "V1:0", "NodeIndex": 2, "fillMissing": True, "cdl": {"slope": "1.02 1.0 1.0", "saturation": "1.05"}},
            {"op": "set_fades", "target": "V1:0", "fade_in": 6, "fade_out": 8},
        ], indent=2))
        assert pg["failed"] == 0, pg
        assert pg["results"][1]["result"]["pageGuarded"] == "color"
        repaired = pg["results"][2]["result"]["repairedParams"]
        assert "NodeIndex->node" in repaired and "cdl.slope->cdl.Slope" in repaired and "cdl.Saturation->float" in repaired
        vc = s.exec("""
v10 = timeline.GetItemListInTrack('video', 1)[0]
result = {'cdl': v10._cdl, 'fades': v10.GetFades(), 'page': resolve.GetCurrentPage()}
""")
        assert vc["page"] == "edit"
        assert vc["cdl"]["NodeIndex"] == 2 and vc["cdl"]["Slope"] == "1.02 1.0 1.0" and vc["cdl"]["Saturation"] == 1.05
        assert vc["fades"] == {"FadeIn": 6, "FadeOut": 8}

        s.fails({"op": "set_clip_color", "target": "V1:0", "color": "Lime", "requirePage": "invalid_page"}, "PAGE_SWITCH_FAILED")

        assert os.path.isfile(s.env["SERVAL_AUDIT_LOG"])
        if sys.platform != "win32":
            assert (os.stat(s.env["SERVAL_AUDIT_LOG"]).st_mode & 0o777) == 0o600
        hist = s.data("audit", "--history", "5")
        assert 1 <= hist["count"] <= 5


def test_missing_resolve_method_reports_unsupported_api():
    with Serval() as s:
        s.exec("timeline.InsertTitleIntoTimeline = None")
        ins = s.fails({"op": "insert_title", "name": "Text+"}, "UNSUPPORTED_API")
        assert ins["errorDetail"]["details"] == {"class": "MockTimeline", "method": "InsertTitleIntoTimeline"}, ins
        assert "serval api InsertTitleIntoTimeline" in ins["errorDetail"]["fix"], ins

        s.exec("type(timeline.GetItemListInTrack('video', 1)[0]).SetSpeed = None")
        spd = s.fails({"op": "set_speed", "target": "V1:0", "percentage": 50}, "UNSUPPORTED_API")
        assert "MockItem.SetSpeed" in spd["error"], spd

        ex = s.err("EXEC_ERROR", "exec", "--code", "getattr(timeline, 'GetTrackCont', None)('video')")
        assert "serval api" in ex["errorDetail"]["fix"], ex
        plain = s.err("EXEC_ERROR", "exec", "--code", "raise ValueError('x')")
        assert "fix" not in plain["errorDetail"], plain


def test_read_paths_use_canonical_getters():
    with Serval() as s:
        s.exec("""
type(timeline).GetSetting = lambda self, k: '30'
def whole_only(self, k=None):
    if k is not None:
        raise RuntimeError('single-key GetClipProperty is deprecated')
    return dict(self._props)
type(mp.GetRootFolder().GetClipList()[0]).GetClipProperty = whole_only
""")
        data = s.data("inspect", "--rich", "--media", "--all-clips")
        assert data["timeline"]["fps"] == 24.0, data["timeline"]["fps"]
        v10 = data["timeline"]["clips"][0]
        assert v10["mpiType"] == "Video + Audio" and v10["opacity"] == 100.0, v10
        raw = next(c for c in data["mediaPool"][0]["clips"] if c["name"] == "A001_RAW.MOV")
        assert raw == {"name": "A001_RAW.MOV", "id": "mpi-raw-0002", "type": "Video + Audio", "duration": "00:00:10:00", "fps": "24"}, raw
        assert s.data("audit")["summary"]["offline"] == 2


def test_async_jobs_report_status():
    with Serval() as s:
        idle = s.data("jobs")
        assert set(idle) == {"sceneCuts", "subtitles", "transcription", "quickExport", "smartReframe", "slateAnalysis", "clone", "render"}, idle
        assert idle["sceneCuts"] == {"JobStatus": "Inactive"} and idle["clone"]["JobStatus"] == "Complete" and idle["render"] == {}

        assert s.op({"op": "detect_scene_cuts"}) == {"ok": True, "started": True, "status": {"JobStatus": "Analyzing", "CompletionPercentage": 5}}
        assert s.op({"op": "create_subtitles"})["status"] == {"JobStatus": "Initializing"}

        dr = s.op({"op": "transcribe", "target": {"ids": ["v1-0", "a1-0", "v1-gen"]}}, "--dry-run")
        assert dr["wouldAffectCount"] == 1 and dr["targets"] == [{"id": "mpi-proxy-0001", "name": "A001_PROXY.mov"}], dr
        tr = s.op({"op": "transcribe", "media": ["A001_RAW.MOV", {"mediaId": "mpi-rev-0003"}], "speakerDetection": True})
        assert tr["count"] == 2 and tr["applied"] == 2 and tr["status"]["JobStatus"] == "Analyzing", tr
        cl = s.op({"op": "clear_transcription", "media": [{"mediaName": "A001_RAW.MOV"}]})
        assert cl["applied"] == 1 and cl["failedCount"] == 0, cl
        calls = s.exec("result = [c.transcribe_calls for c in mp.GetRootFolder().GetClipList() if c.GetName() in ('A001_RAW.MOV', 'A002_REV.mov')]")
        assert calls == [[["transcribe", True], ["clear"]], [["transcribe", True]]], calls
        s.fails({"op": "transcribe", "media": ["A001_RAW.MOV"], "target": "V1:0"}, "INVALID_PARAMS", "--dry-run")
        gen = s.fails({"op": "transcribe", "target": {"ids": ["v1-gen"]}}, "TARGET_NOT_FOUND", "--dry-run")
        assert "no media pool clips" in gen["error"], gen

        bad = s.fails({"op": "quick_export", "preset": "H264"}, "INVALID_PARAMS", "--dry-run")
        assert bad["errorDetail"]["details"]["presets"] == ["H.264", "H.265", "YouTube 1080p"] and "H.264" in bad["errorDetail"]["fix"], bad
        qd = s.op({"op": "quick_export", "preset": "H.264", "targetDir": s.tmp, "customName": "cut"}, "--dry-run")
        assert qd["settings"] == {"TargetDir": s.tmp, "CustomName": "cut"} and qd["timeline"] == "Main Cut", qd
        assert s.exec("result = len(project.quick_exports)") == 0
        qe = s.op({"op": "quick_export", "preset": "H.264", "videoQuality": 0})
        assert qe == {"ok": True, "preset": "H.264", "timeline": "Main Cut", "status": {"JobStatus": "Rendering", "CompletionPercentage": 0}}, qe

        s.op({"op": "add_render_job"})
        busy = s.data("jobs")
        assert busy["quickExport"]["JobStatus"] == "Rendering" and busy["transcription"]["JobStatus"] == "Analyzing", busy
        assert busy["render"] == {"job-001": {"JobStatus": "Ready", "CompletionPercentage": 0}}, busy

        s.exec("type(project).GetSmartReframeStatus = None")
        assert s.data("jobs")["smartReframe"]["error"]["code"] == "UNSUPPORTED_API"


def test_quick_export_and_transcribe_strict_param_types():
    with Serval() as s:
        for bad_bool in ("false", "true", 1, 0):
            for extra in (["--dry-run"], []):
                s.fails({"op": "quick_export", "preset": "YouTube 1080p", "enableUpload": bad_bool}, "INVALID_PARAMS", *extra)
                s.fails({"op": "transcribe", "media": ["A001_RAW.MOV"], "speakerDetection": bad_bool}, "INVALID_PARAMS", *extra)
        for bad_spec in (
            {"op": "quick_export", "preset": "YouTube 1080p", "customName": 123},
            {"op": "quick_export", "preset": "YouTube 1080p", "videoQuality": True},
            {"op": "quick_export", "preset": "YouTube 1080p", "videoQuality": "0"},
            {"op": "quick_export", "preset": "YouTube 1080p", "videoQuality": 1.5},
            {"op": "quick_export", "preset": "YouTube 1080p", "targetDir": 123},
        ):
            for extra in (["--dry-run"], []):
                s.fails(bad_spec, "INVALID_PARAMS", *extra)
        assert s.exec("result = project.quick_exports") == []

        default_prev = s.op({"op": "quick_export", "preset": "YouTube 1080p"}, "--dry-run")
        assert "EnableUpload" not in default_prev["settings"], default_prev
        s.op({"op": "quick_export", "preset": "YouTube 1080p", "enableUpload": False})
        assert s.exec("result = project.quick_exports[-1][1]") == {"EnableUpload": False}
        s.op({"op": "quick_export", "preset": "YouTube 1080p", "enableUpload": True})
        assert s.exec("result = project.quick_exports[-1][1]") == {"EnableUpload": True}

        s.op({"op": "transcribe", "media": ["A001_RAW.MOV"], "speakerDetection": False})
        assert s.exec("result = [c.transcribe_calls for c in mp.GetRootFolder().GetClipList() if c.GetName() == 'A001_RAW.MOV'][0]") == [["transcribe", False]]


def test_quick_export_preview_tracks_batch_timeline_switches():
    with Serval() as s:
        batch = [{"op": "set_timeline", "name": "Secondary Cut"}, {"op": "quick_export", "preset": "H.264"}]
        dry = s.do(batch, "--dry-run")["data"]["results"][1]["result"]
        assert dry["timeline"] == "Secondary Cut" and "timelineDependsOnEarlierOp" not in dry, dry
        live = s.do(batch)["data"]["results"][1]["result"]
        assert live["timeline"] == "Secondary Cut", live

        for switch_op, expected in (
            ({"op": "create_timeline", "name": "New Cut"}, "New Cut"),
            ({"op": "duplicate_timeline", "name": "Dup Cut"}, "Dup Cut"),
            ({"op": "import_timeline", "path": s.path("in.otio"), "timelineName": "Imp Cut"}, "Imp Cut"),
            ({"op": "import_timeline", "path": s.path("in.otio"), "options": {"timelineName": "Opt Cut"}}, "Opt Cut"),
        ):
            r1 = s.do([switch_op, {"op": "quick_export", "preset": "H.264"}], "--dry-run")["data"]["results"][1]["result"]
            assert r1["timeline"] == expected and r1["timelineDependsOnEarlierOp"] is True, (switch_op, r1)

        for uncertain_op in (
            {"op": "exec", "code": "result = 1"},
            {"op": "import_timeline", "path": s.path("in.otio")},
        ):
            r1 = s.do([uncertain_op, {"op": "quick_export", "preset": "H.264"}], "--dry-run")["data"]["results"][1]["result"]
            assert r1["timeline"] is None and r1["timelineDependsOnEarlierOp"] is True, (uncertain_op, r1)

        for ai_op in ("detect_scene_cuts", "create_subtitles"):
            s.op({"op": "set_timeline", "name": "Main Cut"})
            batch = [{"op": ai_op, "timeline": "Secondary Cut"}, {"op": "quick_export", "preset": "H.264"}]
            dry = s.do(batch, "--dry-run")["data"]["results"][1]["result"]
            assert dry["timeline"] == "Secondary Cut" and "timelineDependsOnEarlierOp" not in dry, (ai_op, dry)
            live = s.do(batch)["data"]["results"][1]["result"]
            assert live["timeline"] == "Secondary Cut", (ai_op, live)
            s.op({"op": "set_timeline", "name": "Main Cut"})
            on_current = s.do([{"op": ai_op}, {"op": "quick_export", "preset": "H.264"}], "--dry-run")["data"]["results"][1]["result"]
            assert on_current["timeline"] == "Main Cut", (ai_op, on_current)

        recovered = s.do([
            {"op": "exec", "code": "result = 1"},
            {"op": "set_timeline", "name": "Main Cut"},
            {"op": "quick_export", "preset": "H.264"},
        ], "--dry-run")["data"]["results"][2]["result"]
        assert recovered["timeline"] == "Main Cut" and "timelineDependsOnEarlierOp" not in recovered, recovered


def test_quick_export_preview_ignores_preview_only_switches():
    with Serval() as s:
        for flag in ("dryRun", "dry_run"):
            batch = [
                {"op": "set_timeline", "name": "Secondary Cut", flag: True},
                {"op": "quick_export", "preset": "H.264"},
            ]
            for flags in (["--dry-run"], []):
                steps = s.do(batch, *flags)["data"]["results"]
                assert steps[1]["result"]["timeline"] == "Main Cut", steps


def test_missing_resolve_apis_report_unsupported_api():
    with Serval() as s:
        s.exec("resolve.GetExtrasPackages = lambda: []")
        assert s.data("extras") == {"count": 0, "installed": 0, "packages": []}
        s.exec("del resolve.GetExtrasPackages\ntype(resolve).GetExtrasPackages = None")
        s.err("UNSUPPORTED_API", "extras")

    with Serval() as s:
        s.exec("""
type(resolve).InstallExtrasPackage = None
type(timeline).DetectSceneCuts = None
type(timeline).CreateSubtitlesFromAudio = None
type(resolve).ValidateDCTL = None
type(project).RefreshLUTList = None
""")
        s.env["SERVAL_LUT_DIR"] = s.path("luts")
        os.makedirs(s.env["SERVAL_LUT_DIR"], exist_ok=True)
        for spec in (
            {"op": "install_extras", "name": "AI Voice Training", "confirmDownload": True},
            {"op": "detect_scene_cuts"},
            {"op": "create_subtitles"},
            {"op": "validate_dctl", "source": "DEFINE_DCTL"},
            {"op": "write_lut_file", "name": "fx.dctl", "content": "DEFINE_DCTL"},
            {"op": "refresh_luts"},
        ):
            s.fails(spec, "UNSUPPORTED_API")
        s.fails({"op": "write_lut_file", "name": "fx.dctl", "content": "DEFINE_DCTL"}, "UNSUPPORTED_API", "--dry-run")


_CC = "result = project._mpis['compound'].compound"
_CC_STATE = _CC + """
cc = result
result = {
    'cur': project.GetCurrentTimeline().GetName(), 'page': resolve.GetCurrentPage(), 'opens': cc.open_calls,
    'locked': cc._track_locked['video'], 'enabled': cc._track_enabled['video'], 'names': cc._track_names['video'],
    'name': cc.GetName(), 'markers': sorted(cc._markers), 'inner': [c.GetUniqueId() for c in cc._tracks['video'][1]],
}"""


def test_inspect_edit_lists_compound_clip_contents():
    with Serval() as s:
        tl = s.data("inspect", "--edit", "--all-clips")["timeline"]
        by_id = {c["id"]: c for c in tl["clips"]}
        assert by_id["v2-comp"]["compoundId"] == by_id["a1-comp"]["compoundId"] == "cc-0007"
        assert "compoundId" not in by_id["v1-0"]
        assert list(tl["compounds"]) == ["cc-0007"], tl["compounds"]
        cc = tl["compounds"]["cc-0007"]
        assert (cc["name"], cc["startFrame"], cc["endFrame"]) == ("Compound_01", 0, 100)
        assert [(d["track"], d["name"], d["clips"]) for d in cc["trackDetails"]["video"]] == [("V1", "Inner V1", 2), ("V2", "Inner V2", 0)]
        assert [(c["id"], c["track"], c["src"]) for c in cc["clips"]] == [
            ("cc-v1-0", "V1", [0, 60]), ("cc-v1-1", "V1", [0, 40]), ("cc-a1-0", "A1", [10, 130]),
        ], cc["clips"]
        assert cc["markers"] == [{"frame": 10, "color": "Red", "name": "Inner", "duration": 1, "customData": "cd-inner"}]
        assert "compounds" not in s.data("inspect")["timeline"]


def test_compound_ops_open_then_restore_timeline_and_page():
    with Serval() as s:
        s.op({"op": "open_page", "page": "color"})
        dry = s.op({"op": "compound_set_track_locked", "compound": "V2:1", "trackType": "video", "trackIndex": 2, "locked": True}, "--dry-run")
        assert dry["compound"] == {"id": "cc-0007", "name": "Compound_01", "itemId": "v2-comp"} and dry["opensInTimeline"] is True, dry
        assert s.exec(_CC_STATE)["opens"] == 0

        res = s.do([
            {"op": "compound_set_track_locked", "compound": "V2:1", "trackType": "video", "trackIndex": 2, "locked": True},
            {"op": "compound_set_track_name", "compound": "A1:1", "trackType": "video", "trackIndex": 1, "name": "Hero"},
            {"op": "compound_rename", "compound": "V2:1", "name": "Compound_Renamed"},
        ])
        locked, named, renamed = (r["result"] for r in res["data"]["results"])
        assert locked["ok"] and locked["restored"] and locked["compound"]["id"] == "cc-0007", locked
        enabled = s.op({"op": "compound_set_track_enabled", "compound": {"ids": ["v2-comp", "a1-comp"]}, "tracks": [
            {"trackType": "video", "trackIndex": 1, "enabled": False}, {"trackType": "video", "trackIndex": 9, "enabled": False},
        ]}, expect_ok=False)
        assert enabled["updated"] == 1 and enabled["failed"][0]["trackIndex"] == 9 and enabled["restored"], enabled
        assert named["ok"] and "restored" not in named and renamed == {**renamed, "ok": True, "name": "Compound_Renamed"}, (named, renamed)
        st = s.exec(_CC_STATE)
        assert (st["cur"], st["page"], st["opens"]) == ("Main Cut", "color", 2), st
        assert st["locked"]["2"] is True and st["enabled"]["1"] is False and st["names"]["1"] == "Hero" and st["name"] == "Compound_Renamed", st


def test_compound_markers_and_inner_clip_delete():
    with Serval() as s:
        s.do([
            {"op": "compound_add_marker", "compound": "V2:1", "frameId": 20, "color": "Blue", "name": "N", "customData": "cd-20"},
            {"op": "compound_delete_marker", "compound": "V2:1", "customData": "cd-inner"},
        ])
        assert s.exec(_CC_STATE)["markers"] == [20]
        s.op({"op": "compound_delete_marker", "compound": "V2:1", "color": "Blue"})
        s.fails({"op": "compound_delete_marker", "compound": "V2:1", "frame": 20, "color": "Blue"}, "INVALID_PARAMS")

        dry = s.op({"op": "compound_delete_clips", "compound": "V2:1", "target": "V1:1"}, "--dry-run")
        assert dry["targets"] == [{"id": "cc-v1-1", "name": "A002_REV.mov"}] and dry["opensInTimeline"] is True, dry
        dele = s.op({"op": "compound_delete_clips", "compound": "V2:1", "target": "V1:1"})
        assert dele["ok"] and dele["count"] == 1 and dele["restored"], dele
        st = s.exec(_CC_STATE)
        assert st["markers"] == [] and st["inner"] == ["cc-v1-0"] and st["cur"] == "Main Cut", st

        s.fails({"op": "compound_rename", "compound": "V1:0", "name": "X"}, "NOT_COMPOUND_CLIP")
        s.fails({"op": "compound_delete_clips", "compound": "V2:1"}, "INVALID_PARAMS")


def test_compound_detection_prefers_get_compound_clip_and_degrades_on_21_2_1():
    with Serval() as s:
        s.exec("project._mpis['compound']._props['Type'] = 'Timeline'")
        dec = s.op({"op": "decompose_compound", "target": {"ids": ["v2-comp"]}}, "--dry-run")
        assert dec["wouldDecompose"] == 1, dec

    with Serval() as s:
        s.exec("type(timeline.GetItemListInTrack('video', 1)[0]).GetCompoundClip = None")
        tl = s.data("inspect", "--edit", "--all-clips")["timeline"]
        assert "compounds" not in tl and not any("compoundId" in c for c in tl["clips"]), tl
        err = s.fails({"op": "compound_rename", "compound": "V2:1", "name": "X"}, "UNSUPPORTED_API")
        assert err["errorDetail"]["details"]["method"] == "GetCompoundClip", err
        dec = s.op({"op": "decompose_compound", "target": {"ids": ["v2-comp", "v1-0"]}}, "--dry-run")
        assert dec["targets"] == [{"id": "v2-comp", "name": "Compound_01"}] and dec["skippedNonCompounds"][0]["id"] == "v1-0", dec
