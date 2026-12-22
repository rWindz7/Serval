from __future__ import annotations

import json
import os
import subprocess
import sys

from serval_harness import BIN, Serval


def test_frame_target_converts_timeline_position_to_item_offset():
    with Serval() as s:
        out = s.path("item.jpg")
        res = s.data("frame", "--out", out, "--target", "V1:2", "--tc", "01:00:06:00")
        assert res["frameOffset"] == 24, res
        assert s.read(out) == "FAKEJPG_CLIP:24"

        explicit = s.data("frame", "--out", out, "--target", "V1:2", "--offset", "5")
        assert explicit["frameOffset"] == 5 and s.read(out) == "FAKEJPG_CLIP:5"

        s.err("INVALID_PARAMS", "frame", "--out", out, "--target", "V1:2", "--tc", "01:00:01:00")
        s.err("INVALID_PARAMS", "frame", "--out", out, "--target", "V1:2", "--offset", "120")


def test_timecodes_select_the_same_frame_in_every_command():
    with Serval() as s:
        out = s.path("tc.jpg")
        for start_tc, start_frame, fps, drop, tc in (
            ("01:00:50;00", 109392, "29.97", "1", "01:01:05:00"),
            ("10:00:00:00", 0, "24", "0", "10:00:18:16"),
        ):
            s.exec(f"""
shift = {start_frame} - timeline.GetStartFrame()
for tracks in timeline._tracks.values():
    for clips in tracks.values():
        for it in clips:
            it._start += shift
            it._end += shift
timeline.GetStartFrame = lambda: {start_frame}
timeline.GetEndFrame = lambda: {start_frame + 600}
timeline.GetSettings = lambda: {{'timelineFrameRate': '{fps}', 'timelineDropFrameTimecode': '{drop}'}}
timeline._start_tc = '{start_tc}'
timeline._tc = '{tc}'
""")
            got = {
                "frame": s.data("frame", "--out", out, "--tc", tc)["frameOffset"],
                "playhead": s.data("frame", "--out", out)["frameOffset"],
                "item": s.data("frame", "--out", out, "--target", "V2:1", "--tc", tc)["frameOffset"] + 400,
                "thumbs": s.data("thumbs", "--out", out, "--count", "1", "--start", tc)["frames"][0],
                "playheadFrame": s.data("inspect")["timeline"]["playheadFrame"] - start_frame,
            }
            assert set(got.values()) == {448}, (start_tc, got)
            ranged = s.data("inspect", "--tracks", "V2", "--range", f"{tc}..{tc}")["timeline"]["clips"]
            assert [c["id"] for c in ranged] == [s.data("grade", "--tc", tc)["id"]] == ["v2-comp"], (start_tc, ranged)
        s.exec("timeline._tc = 'bad'")
        assert s.data("inspect")["timeline"]["playheadFrame"] is None


def test_frame_rejects_a_timecode_outside_the_timeline():
    with Serval() as s:
        out = s.path("edge.jpg")
        for tc in ("00:59:59:23", "01:00:25:00"):
            s.err("INVALID_PARAMS", "frame", "--out", out, "--tc", tc)
        assert s.data("frame", "--out", out, "--tc", "01:00:00:00")["frameOffset"] == 0
        assert s.data("frame", "--out", out, "--tc", "01:00:24:23")["frameOffset"] == 599
        s.exec("timeline._tc = '01:00:25:00'")
        assert s.data("frame", "--out", out)["frameOffset"] == 600, "the playhead can sit one frame past the end"


def test_frame_clip_and_photo_sources():
    with Serval() as s:
        out = s.path("ref.jpg")
        clip = s.data("frame", "--out", out, "--source", "clip", "--clip", "A001_RAW.MOV", "--offset", "7")
        assert clip["source"] == "clip" and clip["id"] == "mpi-raw-0002", clip
        assert s.read(out) == "FAKEJPG_MPI:mpi-raw-0002:7"
        assert s.data("frame", "--out", out, "--source", "clip", "--clip", "mpi-rev-0003")["frameOffset"] == 0
        s.err("TARGET_NOT_FOUND", "frame", "--out", out, "--source", "clip", "--clip", "nope")
        s.err("INVALID_PARAMS", "frame", "--out", out, "--source", "clip")
        s.err("INVALID_PARAMS", "frame", "--out", out, "--source", "clip", "--clip", "A001_RAW.MOV", "--target", "V1:0")
        assert s.data("frame", "--out", out, "--clip", "A001_RAW.MOV")["source"] == "clip"

        photo = s.data("frame", "--out", out, "--source", "photo")
        assert photo["source"] == "photo" and photo["width"] == 4000 and s.read(out) == "FAKEJPG_PHOTO"
        s.err("INVALID_PARAMS", "frame", "--out", out, "--source", "photo", "--offset", "3")
        s.exec("project.photo_album = None")
        s.err("TARGET_NOT_FOUND", "frame", "--out", out, "--source", "photo")
        s.err("INVALID_PARAMS", "frame", "--out", out, "--source", "bogus")


def test_frame_and_thumbs_share_source_and_out_checks():
    with Serval() as s:
        out = s.path("x.jpg")
        for cmd in ("frame", "thumbs"):
            s.err("INVALID_PARAMS", cmd)
            for flags in (
                ("--source", "clip", "--clip", "A001_RAW.MOV", "--timeline", "Main Cut"),
                ("--source", "photo", "--timeline", "Main Cut"),
                ("--source", "timeline", "--clip", "A001_RAW.MOV"),
                ("--target", "V1:0", "--clip", "A001_RAW.MOV"),
            ):
                s.err("INVALID_PARAMS", cmd, "--out", out, *flags)


def test_export_frame_preview_fails_like_the_live_run():
    with Serval() as s:
        base = {"op": "export_frame", "out": s.path("new/frame.jpg")}
        for opts, code in (
            ({"source": "clip", "clip": "Nope"}, "TARGET_NOT_FOUND"),
            ({"target": "V1:0", "offset": 99999}, "INVALID_PARAMS"),
            ({"target": "V9:0"}, "TARGET_NOT_FOUND"),
            ({"tc": "05:00:00:00"}, "INVALID_PARAMS"),
            ({"timeline": "Nope"}, "TIMELINE_NOT_FOUND"),
            ({"roi": [0.25, 0.25, 0.5]}, "INVALID_PARAMS"),
            ({"roi": "0.25,0.25,0.5,0.5"}, "INVALID_PARAMS"),
            ({"roi": [0.25, 0.25, 0.5, True]}, "INVALID_PARAMS"),
        ):
            for flags in (["--dry-run"], []):
                s.fails({**base, **opts}, code, *flags)
        item = s.op({**base, "target": "V1:2", "offset": 5}, "--dry-run")
        assert item["wouldExecute"] and item["wouldAffectCount"] == 1 and item["frameOffset"] == 5, item
        assert item["targets"] == [{"id": "v1-1", "name": "A002_REV.mov"}] and item["timeline"] == "Main Cut", item
        whole = s.op({**base, "roi": [0, 0, 0.5, 1]}, "--dry-run")
        assert whole["frameOffset"] == 48 and "wouldAffectCount" not in whole, whole
        assert s.op({**base, "source": "photo"}, "--dry-run")["id"] == "photo-1"
        assert not os.path.exists(s.path("new"))
        s.op({**base, "roi": [0.25, 0, 0.5, 1]})
        assert s.read(base["out"]) == "FAKEJPG:48:None:0.25"


def test_max_dim_has_one_documented_spelling():
    with Serval() as s:
        out = s.path("dim.jpg")
        s.data("frame", "--out", out, "--offset", "1", "--max-dim", "320")
        assert s.read(out) == "FAKEJPG:1:320:None"
        for op in ("export_frame", "export_thumbnails"):
            base = {"op": op, "out": out, "target": "V1:0"}
            s.exec(f"""
item = timeline.GetItemListInTrack('video', 1)[0]
item.opts = None
def export(offsets, opts):
    item.opts = opts
    return {{'success': True}}
item.ExportFrame = item.ExportThumbnails = export
""")
            assert "repairedParams" not in s.op({**base, "maxDim": 640})
            assert s.exec("result = timeline.GetItemListInTrack('video', 1)[0].opts['maxDimension']") == 640
            assert s.op({**base, "max_dim": 320})["repairedParams"] == ["max_dim->maxDim"]
            assert s.exec("result = timeline.GetItemListInTrack('video', 1)[0].opts['maxDimension']") == 320
            s.fails({**base, "maxDim": "wide"}, "INVALID_PARAMS")


def test_thumbs_uniform_sampling():
    with Serval() as s:
        out = s.path("sheet.jpg")
        res = s.data("thumbs", "--out", out, "--count", "5")
        assert res["frames"] == [0, 150, 300, 449, 599], res
        assert s.read(out) == "FAKESHEET:[0, 150, 300, 449, 599]"
        assert len(s.data("thumbs", "--out", out)["frames"]) == 12
        assert s.data("thumbs", "--out", out, "--count", "3", "--start", "10", "--end", "20")["frames"] == [10, 15, 20]
        for bad in (["--count", "49"], ["--count", "0"], ["--frames", "0,1", "--count", "2"], ["--start", "50", "--end", "10"], ["--end", "600"]):
            s.err("INVALID_PARAMS", "thumbs", "--out", out, *bad)
        for bad_spec in (
            {"op": "export_thumbnails", "out": out, "frames": []},
            {"op": "export_thumbnails", "out": out, "frames": "bad"},
            {"op": "export_thumbnails", "out": out, "frames": [True]},
            {"op": "export_thumbnails", "out": out, "frames": [-1]},
            {"op": "export_thumbnails", "out": out, "frames": [{}]},
            {"op": "export_thumbnails", "out": out, "frames": [0], "count": 2},
            {"op": "export_thumbnails", "out": out, "count": 0},
            {"op": "export_thumbnails", "out": out, "count": 49},
            {"op": "export_thumbnails", "out": out, "start": 50, "end": 10},
        ):
            for extra in (["--dry-run"], []):
                s.fails(bad_spec, "INVALID_PARAMS", *extra)
        assert s.op({"op": "export_thumbnails", "out": out, "frames": [0, 24]}, "--dry-run")["dryRun"] is True
        assert s.op({"op": "export_thumbnails", "out": out, "frames": [{"frameOffset": 0}]}, "--dry-run")["dryRun"] is True
        assert s.op({"op": "export_thumbnails", "out": out, "count": 2})["frames"] == [0, 599]


IDENTITY = {"Slope": "1.000000 1.000000 1.000000", "Offset": "0.000000 0.000000 0.000000", "Power": "1.000000 1.000000 1.000000", "Saturation": 1.0}
FULL = {"Slope": "1.1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": 0.9}


def stored_cdl(s, track_index=0):
    return s.exec(f"result = timeline.GetItemListInTrack('video', 1)[{track_index}]._cdl")


def test_set_cdl_requires_all_values_unless_filling():
    with Serval() as s:
        partial = {"op": "set_cdl", "target": "V1:0", "cdl": {"Slope": "1.2 1 1"}}
        for extra in (["--dry-run"], []):
            s.fails(partial, "INVALID_PARAMS", *extra)
        s.fails({"op": "set_cdl", "target": "V1:0", "cdl": {**FULL, "Slope": "1 1"}}, "INVALID_PARAMS")
        s.fails({**partial, "fillMissing": "yes"}, "INVALID_PARAMS")

        s.op({"op": "set_cdl", "target": "V1:0", "cdl": FULL})
        preview = s.op({**partial, "fillMissing": True}, "--dry-run")
        target = preview["targets"][0]
        assert target["before"] == FULL, target
        assert target["after"] == {**FULL, "Slope": "1.2 1 1"}, target
        assert stored_cdl(s)["Slope"] == "1.1 1 1"


def test_set_cdl_targets_node_by_label_and_blocks_missing_nodes():
    with Serval() as s:
        s.op({"op": "set_node_label", "target": "V1:0", "node": 2, "label": "CDL"})
        preview = s.op({"op": "set_cdl", "target": "V1:0", "node": "CDL", "cdl": FULL}, "--dry-run")
        assert preview["wouldExecute"] is True and preview["targets"] == [
            {"id": "v1-0", "name": "A001_PROXY.mov", "node": 2, "before": IDENTITY, "after": FULL},
        ], preview
        s.op({"op": "set_cdl", "target": "V1:0", "node": "CDL", "cdl": FULL})
        assert stored_cdl(s) == {"NodeIndex": 2, **FULL}

        for node, reason in (("Missing", "node_label_not_found"), (5, "node_not_found")):
            spec = {"op": "set_cdl", "target": "V1:0", "node": node, "cdl": {**FULL, "Saturation": 0.5}}
            dry = s.op(spec, "--dry-run", expect_ok=False)
            assert dry["wouldExecute"] is False and dry["targets"][0]["error"] == reason and dry["undo"] == [], dry
            s.fails(spec, "TARGET_NOT_FOUND")
        assert stored_cdl(s)["Saturation"] == 0.9

        s.op({"op": "set_node_label", "target": "V1:0", "node": 1, "label": "CDL"})
        dry = s.op({"op": "set_cdl", "target": "V1:0", "node": "CDL", "cdl": FULL}, "--dry-run", expect_ok=False)
        assert dry["targets"][0]["error"] == "node_label_ambiguous"


def test_set_cdl_skips_transitions_and_generators_among_several_items():
    with Serval() as s:
        spec = {"op": "set_cdl", "target": {"track": "V1"}, "cdl": FULL}
        for extra in (["--dry-run"], []):
            res = s.op(spec, *extra)
            assert [t["id"] for t in res["targets"]] == ["v1-0", "v1-1", "v1-2"], res
            assert res["skippedCount"] == 2 and {i["id"]: i["reason"] for i in res["skipped"]} == {"tr-0": "no_node_graph", "v1-gen": "no_node_graph"}, res
        assert stored_cdl(s) == {"NodeIndex": 1, **FULL}
        s.fails({**spec, "target": {"ids": ["tr-0", "v1-gen"]}}, "TARGET_NOT_FOUND")
        assert s.op({**spec, "target": "V1:1"}, "--dry-run", expect_ok=False)["targets"][0]["error"] == "no_node_graph"


def test_set_cdl_returns_undo_ops_that_restore_the_node():
    with Serval() as s:
        res = s.op({"op": "set_cdl", "target": "V1:0", "node": 1, "cdl": FULL})
        assert res["applied"] == 1 and res["undo"] == [
            {"op": "set_cdl", "target": {"id": "v1-0"}, "node": 1, "cdl": IDENTITY},
        ], res
        assert s.do(res["undo"])["data"]["failed"] == 0
        assert stored_cdl(s) == {"NodeIndex": 1, **IDENTITY}


def test_apply_cdl_file_matches_clip_names():
    with Serval() as s:
        ccc = s.path("look.ccc")
        with open(ccc, "w", encoding="utf-8") as fh:
            fh.write("""<?xml version="1.0" encoding="UTF-8"?>
<ColorCorrectionCollection xmlns="urn:ASC:CDL:v1.01">
  <ColorCorrection id="a001_proxy">
    <SOPNode><Slope>1.1 1 1</Slope><Offset>0 0 0</Offset><Power>1 1 1</Power></SOPNode>
    <SatNode><Saturation>0.9</Saturation></SatNode>
  </ColorCorrection>
  <ColorCorrection id="A002_REV.mov">
    <SOPNode><Slope>0.9 0.9 0.9</Slope></SOPNode>
  </ColorCorrection>
  <ColorCorrection id="Z999"><SatNode><Saturation>1.2</Saturation></SatNode></ColorCorrection>
</ColorCorrectionCollection>
""")
        dry = s.op({"op": "apply_cdl_file", "path": ccc}, "--dry-run")
        assert [(t["name"], t["cdlId"]) for t in dry["targets"]] == [("A001_PROXY.mov", "a001_proxy"), ("A002_REV.mov", "A002_REV.mov")], dry
        assert dry["targets"][1]["after"] == {"Slope": "0.9 0.9 0.9", "Offset": "0.0 0.0 0.0", "Power": "1.0 1.0 1.0", "Saturation": 1.0}
        assert dry["unusedIds"] == ["Z999"] and dry["unmatchedCount"] > 0 and len(dry["undo"]) == 2, dry
        assert "a1-0" not in {u["id"] for u in dry["unmatched"]} and "tr-0" not in {u["id"] for u in dry["unmatched"]}, dry

        here = s.op({"op": "apply_cdl_file", "path": ccc, "target": None}, "--dry-run")["targets"]
        assert [clip["id"] for clip in here] == [s.exec("result = timeline.GetCurrentVideoItem().GetUniqueId()")], here

        res = s.op({"op": "apply_cdl_file", "path": ccc, "target": {"track": "V1"}})
        assert res["applied"] == 2 and stored_cdl(s) == {"NodeIndex": 1, **FULL}, res

        one = s.op({"op": "apply_cdl_file", "path": ccc, "id": "z999", "target": {"id": "v1-2"}})
        assert one["targets"][0]["after"]["Saturation"] == 1.2 and one["targets"][0]["cdlId"] == "Z999", one

        cc = s.path("shot.cc")
        with open(cc, "w", encoding="utf-8") as fh:
            fh.write('<ColorCorrection id="whatever"><SatNode><Saturation>0.8</Saturation></SatNode></ColorCorrection>')
        assert s.op({"op": "apply_cdl_file", "path": cc, "target": {"id": "v1-1"}})["applied"] == 1
        s.fails({"op": "apply_cdl_file", "path": cc}, "TARGET_NOT_FOUND")

        bad = s.path("bad.ccc")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write('<ColorCorrection id="x"><SOPNode><Slope>1 one 1</Slope></SOPNode></ColorCorrection>')
        s.fails({"op": "apply_cdl_file", "path": bad, "target": "V1:0"}, "INVALID_PARAMS")
        s.fails({"op": "apply_cdl_file", "path": s.path("missing.ccc"), "target": "V1:0"}, "FILE_NOT_FOUND")


def test_grade_reads_nodes_and_color_management():
    with Serval() as s:
        s.op({"op": "set_cdl", "target": "V1:0", "cdl": {"NodeIndex": 1, "Slope": "1.1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": 0.9}})
        s.op({"op": "set_node_label", "target": "V1:0", "node": 1, "label": "base"})
        s.op({"op": "set_lut", "target": "V1:0", "node": 1, "path": "Film/look.cube"})
        s.exec("""
g = timeline.GetItemListInTrack('video', 1)[0].GetNodeGraph()
g.tools[1] = ['Primaries', 'LUT: look.cube']
g.colors[1] = 'Teal'
g.cache[1] = 1.0
g.enabled[2] = False
""")
        grade = s.data("grade")
        assert {k: grade[k] for k in ("timeline", "id", "name", "track")} == {"timeline": "Main Cut", "id": "v1-0", "name": "A001_PROXY.mov", "track": "V1"}, grade
        assert grade["nodes"] == [
            {
                "index": 1,
                "tools": ["Primaries", "LUT: look.cube"],
                "label": "base",
                "color": "Teal",
                "lut": "Film/look.cube",
                "enabled": True,
                "cacheMode": "enabled",
                "cdl": {"Slope": "1.1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": 0.9},
            },
            {"index": 2, "enabled": False},
        ], grade["nodes"]
        assert grade["colorManagement"] == {
            "colorScienceMode": "davinciYRGBColorManagedv2",
            "isAutoColorManage": "0",
            "rcmPresetMode": "Custom",
            "colorSpaceInput": "Rec.709 Gamma 2.4",
            "colorSpaceTimeline": "DaVinci WG/Intermediate",
            "colorSpaceOutput": "Rec.709 Gamma 2.4",
            "inputDRT": "None",
            "outputDRT": "DaVinci",
            "colorSpaceOutputToneMapping": "DaVinci",
        }, grade["colorManagement"]

        s.exec("project.settings.update(colorScienceMode='acescct')")
        tl = s.data("grade", "--source", "timeline")
        assert tl["source"] == "timeline" and "id" not in tl and tl["nodes"] == [{"index": 1, "enabled": True}, {"index": 2, "enabled": True}], tl
        assert tl["colorManagement"] == {"colorScienceMode": "acescct", "colorAcesIDT": "No Input Transform", "colorAcesODT": "No Output Transform"}
        s.exec("project.settings.update(colorScienceMode='davinciYRGBColorManagedv2', isAutoColorManage='1', separateColorSpaceAndGamma='1')")
        cm = s.data("grade", "--target", "V1:2")["colorManagement"]
        assert "inputDRT" not in cm and cm["colorSpaceTimelineGamma"] == "" and cm["separateColorSpaceAndGamma"] == "1", cm
        assert s.data("grade", "--target", "V1:1")["nodes"] == []
        s.err("INVALID_PARAMS", "grade", "--source", "timeline", "--target", "V1:0")


def test_grade_shows_cdl_only_for_the_first_layer():
    with Serval() as s:
        s.op({"op": "set_cdl", "target": "V1:0", "node": 1, "cdl": FULL})
        s.exec("project.photo_album.GetCurrentItem()._cdl = {'NodeIndex': 1, 'Slope': '1.2 1 1'}")
        for subject in (("--target", "V1:0"), ("--source", "photo")):
            for layer in ((), ("--layer", "1")):
                grade = s.data("grade", *subject, *layer)
                assert "cdl" in grade["nodes"][0] and "cdlUnavailable" not in grade, grade
            second = s.data("grade", *subject, "--layer", "2")
            assert "cdl" not in second["nodes"][0] and second["cdlUnavailable"] is True, second


def test_grade_tc_skips_disabled_tracks_and_clips():
    with Serval() as s:
        at = ("grade", "--tc", "01:00:01:00")
        s.exec("timeline.SetTrackEnable('video', 3, False)")
        top = s.data(*at)
        assert top["id"] == "v2-0" and "enabled" not in top, top
        s.exec("timeline.GetItemListInTrack('video', 2)[0].SetClipEnabled(False)")
        assert s.data(*at)["id"] == "v1-0"
        for track, uid in (("2", "v2-0"), ("3", "v3-50p")):
            named = s.data(*at, "--track", track)
            assert named["id"] == uid and named["enabled"] is False, named
        s.exec("timeline.SetTrackEnable('video', 1, False)")
        assert "--track" in s.err("TARGET_NOT_FOUND", *at)["errorDetail"]["fix"]


def test_grade_uses_timeline_custom_color_management():
    with Serval() as s:
        s.exec("timeline.GetSettings = lambda: dict(useCustomSettings='1', colorScienceMode='acescct', colorAcesODT='Rec.2020')")
        for source in ("timeline", "item"):
            cm = s.data("grade", "--source", source)["colorManagement"]
            assert cm == {"colorScienceMode": "acescct", "colorAcesIDT": "No Input Transform", "colorAcesODT": "Rec.2020"}, (source, cm)

        s.exec("timeline.GetSettings = lambda: dict(useCustomSettings='0', colorScienceMode='acescct')")
        cm_off = s.data("grade", "--source", "timeline")["colorManagement"]
        assert cm_off["colorScienceMode"] == "davinciYRGBColorManagedv2", cm_off


def _lut_tree(root):
    os.makedirs(os.path.join(root, "Film"))
    for rel in ("Film/a.cube", "b.dctl", "notes.txt", "Film/c.3dl"):
        with open(os.path.join(root, rel), "w", encoding="utf-8") as fh:
            fh.write("x")
    return root


def test_luts_listing_and_lut_file_ops():
    with Serval() as s:
        root = _lut_tree(s.path("LUT"))
        s.env["SERVAL_LUT_DIR"] = root
        listed = s.data("luts")
        assert listed["root"] == root and [f["path"] for f in listed["files"]] == ["b.dctl", "Film/a.cube", "Film/c.3dl"], listed
        assert s.data("luts", "--kind", "dctl")["files"] == [{"path": "b.dctl", "kind": "dctl"}]
        s.err("INVALID_PARAMS", "luts", "--kind", "icc")

        cube = "LUT_3D_SIZE 2\n0 0 0\n1 1 1\n"
        preview = s.op({"op": "write_lut_file", "name": "show/look.cube", "content": cube}, "--dry-run")
        assert preview["root"] == root and preview["path"] == "Serval/show/look.cube" and preview["exists"] is False
        assert not os.path.exists(os.path.join(root, "Serval"))
        wrote = s.op({"op": "write_lut_file", "name": "show/look.cube", "content": cube})
        assert wrote == {"ok": True, "path": "Serval/show/look.cube", "replaced": False, "refreshed": True}, wrote
        assert s.read(os.path.join(root, "Serval", "show", "look.cube")) == cube
        assert s.op({"op": "write_lut_file", "name": "show/look.cube", "content": cube})["replaced"] is True
        assert s.op({"op": "write_lut_file", "name": "fx.dctl", "content": "DEFINE_DCTL", "lutDir": s.path("other")})["path"] == "Serval/fx.dctl"
        assert not os.path.exists(s.path("other"))
        bad_dctl = s.fails({"op": "write_lut_file", "name": "bad.dctl", "content": "nope"}, "INVALID_PARAMS")
        assert "syntax error" in bad_dctl["error"] and not os.path.exists(os.path.join(root, "Serval", "bad.dctl"))

        for name in ("../escape.cube", "/abs.cube", "a/../b.cube", "a//b.cube", "look.txt", "", "C:\\x.cube"):
            s.fails({"op": "write_lut_file", "name": name, "content": cube}, "INVALID_PARAMS", "--dry-run")
        outside = s.path("outside")
        os.makedirs(outside)
        try:
            os.symlink(outside, os.path.join(root, "Serval", "esc"))
        except (OSError, NotImplementedError):
            pass
        else:
            s.fails({"op": "write_lut_file", "name": "esc/x.cube", "content": cube}, "INVALID_PARAMS")
            assert os.listdir(outside) == []

        assert s.op({"op": "delete_lut_file", "name": "show/look.cube"}) == {"ok": True, "path": "Serval/show/look.cube", "refreshed": True}
        s.fails({"op": "delete_lut_file", "name": "show/look.cube"}, "FILE_NOT_FOUND")
        assert s.op({"op": "refresh_luts"}) == {"ok": True}
        assert s.exec("result = project.lut_refreshes") == 5

        if sys.platform != "win32" and os.geteuid() != 0:
            locked = os.path.join(root, "Serval")
            os.chmod(locked, 0o500)
            try:
                denied = s.fails({"op": "write_lut_file", "name": "x.cube", "content": cube}, "PERMISSION_DENIED")
                assert "fix" in denied["errorDetail"], denied
            finally:
                os.chmod(locked, 0o700)


def test_lut_dir_switch_and_unset_per_call():
    with Serval() as s:
        first, second = s.path("lut_first"), s.path("lut_second")
        for root, body in ((first, "first"), (second, "second")):
            os.makedirs(os.path.join(root, "Serval"))
            with open(os.path.join(root, "Serval", "x.cube"), "w", encoding="utf-8") as fh:
                fh.write(body)

        s.env["SERVAL_LUT_DIR"] = first
        assert s.data("luts")["root"] == first
        pid = s.pid

        s.env["SERVAL_LUT_DIR"] = second
        assert s.data("luts")["root"] == second
        preview = s.op({"op": "delete_lut_file", "name": "x.cube"}, "--dry-run")
        assert preview["root"] == second and preview["exists"] is True, preview
        s.op({"op": "delete_lut_file", "name": "x.cube"})
        assert os.path.isfile(os.path.join(first, "Serval", "x.cube"))
        assert not os.path.exists(os.path.join(second, "Serval", "x.cube"))

        s.op({"op": "write_lut_file", "name": "new.cube", "content": "LUT_3D_SIZE 2\n"})
        assert os.path.isfile(os.path.join(second, "Serval", "new.cube"))
        assert not os.path.exists(os.path.join(first, "Serval", "new.cube"))

        s.env.pop("SERVAL_LUT_DIR", None)
        unset_preview = s.op({"op": "delete_lut_file", "name": "x.cube"}, "--dry-run")
        assert unset_preview["root"] not in (first, second), unset_preview
        assert s.pid == pid


def test_relative_lut_dir_uses_callers_working_directory():
    with Serval(SERVAL_LUT_DIR="luts") as s:
        def call(folder, *args):
            output = subprocess.check_output([BIN, *args], cwd=s.path(folder), env=s.env, timeout=15)
            return json.loads(output)["data"]

        first = s.write("first/luts/Serval/test.dctl", "first")
        second = s.write("second/luts/Serval/test.dctl", "second")
        assert call("first", "luts", "--read", "Serval/test.dctl")["content"] == "first"
        pid = s.pid
        assert call("second", "luts", "--read", "Serval/test.dctl")["content"] == "second"
        delete = ("do", "--ops", '[{"op":"delete_lut_file","name":"test.dctl"}]')
        preview = call("second", *delete, "--dry-run")["results"][0]["result"]
        assert os.path.samefile(preview["root"], s.path("second/luts"))
        assert call("second", *delete)["failed"] == 0
        assert s.pid == pid and os.path.isfile(first) and not os.path.exists(second)


def test_extras_listing_and_guarded_install():
    with Serval() as s:
        ex = s.data("extras")
        assert ex["count"] == 3 and ex["installed"] == 1, ex
        assert ex["packages"][0] == {"name": "AI Slate ID", "status": "installed", "downloadSize": 5643811969, "installedSize": 5643683348}
        assert ex["packages"][1]["description"] == "Training for Voice Conversion" and "progress" not in ex["packages"][1]
        assert ex["packages"][2]["progress"] == 0.25

        preview = s.op({"op": "install_extras", "name": "AI Voice Training"}, "--dry-run")
        assert preview["wouldInstall"] is True and preview["downloadSize"] == 328000860, preview
        for confirm in ({}, {"confirmDownload": "true"}, {"confirmDownload": 1}):
            s.fails({"op": "install_extras", "name": "AI Voice Training", **confirm}, "INVALID_PARAMS")
        assert s.exec("result = resolve.installs") == []
        for name in ("AI Slate ID", "AI Depth Map"):
            assert s.op({"op": "install_extras", "name": name, "confirmDownload": True})["skipped"] is True
        queued = s.op({"op": "install_extras", "name": "AI Voice Training", "confirmDownload": True})
        assert queued["queued"] is True and s.exec("result = resolve.installs") == ["AI Voice Training"]
        s.fails({"op": "install_extras", "name": "AI Nope", "confirmDownload": True}, "TARGET_NOT_FOUND")


def test_grade_photo_layer_tc_and_track():
    with Serval() as s:
        s.exec("""
v10 = timeline.GetItemListInTrack('video', 1)[0]
v10.GetNodeGraph(1).labels[1] = 'Layer1'
v10.GetNodeGraph(2).labels[1] = 'Layer2'
v10.GetNodeGraph(2).tools[1] = ['ColorSlice']
photo = project.photo_album.GetCurrentItem()
photo.GetNodeGraph(1).labels[1] = 'PhotoL1'
photo.GetNodeGraph(2).labels[1] = 'PhotoL2'
photo._cdl = {'NodeIndex': 1, 'Slope': '1.2 1 1', 'Offset': '0 0 0', 'Power': '1 1 1', 'Saturation': 1.0}
""")
        g1 = s.data("grade", "--target", "V1:0")
        assert g1["layer"] == 1 and g1["layers"] == 2 and g1["nodes"][0]["label"] == "Layer1", g1
        g2 = s.data("grade", "--target", "V1:0", "--layer", "2")
        assert g2["layer"] == 2 and g2["layers"] == 2 and g2["nodes"][0]["label"] == "Layer2" and g2["nodes"][0]["tools"] == ["ColorSlice"], g2
        for bad_layer in ("0", "3"):
            s.err("INVALID_PARAMS", "grade", "--target", "V1:0", "--layer", bad_layer)

        top = s.data("grade", "--tc", "01:00:01:00")
        assert top["id"] == "v3-50p" and top["track"] == "V3" and top["timecode"] == "01:00:01:00", top
        v1 = s.data("grade", "--timecode", "01:00:01:00", "--track", "1", "--layer", "2")
        assert v1["id"] == "v1-0" and v1["track"] == "V1" and v1["timecode"] == "01:00:01:00" and v1["layer"] == 2, v1
        by_track = s.data("grade", "--track", "2")
        assert by_track["id"] == "v2-0" and by_track["track"] == "V2" and by_track["timecode"] == "01:00:02:00", by_track
        over_tr = s.data("grade", "--tc", "01:00:05:02", "--track", "1")
        assert over_tr["id"] == "v1-1" and over_tr["track"] == "V1", over_tr
        s.err("TARGET_NOT_FOUND", "grade", "--tc", "01:00:03:00", "--track", "3")
        for bad_track in ("0", "9"):
            s.err("INVALID_PARAMS", "grade", "--tc", "01:00:01:00", "--track", bad_track)

        p1 = s.data("grade", "--source", "photo")
        assert p1["source"] == "photo" and p1["album"] == "Selects" and p1["id"] == "photo-1" and p1["name"] == "Still_01.jpg", p1
        assert "timeline" not in p1 and p1["layer"] == 1 and p1["layers"] == 2, p1
        assert p1["nodes"][0]["label"] == "PhotoL1" and p1["nodes"][0]["cdl"]["Slope"] == "1.2 1 1", p1["nodes"]
        assert p1["colorManagement"]["colorScienceMode"] == "davinciYRGBColorManagedv2"
        p2 = s.data("grade", "--source", "photo", "--layer", "2")
        assert p2["layer"] == 2 and p2["nodes"][0]["label"] == "PhotoL2", p2

        for bad_args in (
            ("--source", "timeline", "--layer", "1"),
            ("--source", "timeline", "--tc", "01:00:01:00"),
            ("--source", "timeline", "--track", "1"),
            ("--source", "photo", "--target", "V1:0"),
            ("--source", "photo", "--tc", "01:00:01:00"),
            ("--source", "photo", "--track", "1"),
            ("--source", "photo", "--timeline", "Main Cut"),
            ("--target", "V1:0", "--tc", "01:00:01:00"),
            ("--target", "V1:0", "--track", "1"),
            ("--source", "bogus"),
        ):
            s.err("INVALID_PARAMS", "grade", *bad_args)

        s.exec("project.photo_album._current = None")
        s.err("TARGET_NOT_FOUND", "grade", "--source", "photo")
        s.exec("project.photo_album = None")
        s.err("TARGET_NOT_FOUND", "grade", "--source", "photo")
        s.exec("type(project).GetCurrentPhotoAlbum = None")
        s.err("UNSUPPORTED_API", "grade", "--source", "photo")


def test_thumbs_preview_resolves_source_and_bounds_without_export():
    with Serval() as s:
        base = {"op": "export_thumbnails", "out": s.path("new/sheet.jpg")}
        for opts, code in (
            ({"start": "01:00:05:00", "end": "01:00:02:00"}, "INVALID_PARAMS"),
            ({"start": "01:00:05:00", "end": 10}, "INVALID_PARAMS"),
            ({"end": 600}, "INVALID_PARAMS"),
            ({"frames": [{"frameOffset": -1}]}, "INVALID_PARAMS"),
            ({"frames": [{"frameOffset": 0, "label": 1}]}, "INVALID_PARAMS"),
            ({"source": "photo", "frames": [4]}, "INVALID_PARAMS"),
            ({"clip": "missing"}, "TARGET_NOT_FOUND"),
            ({"target": "V1:0", "end": 120}, "INVALID_PARAMS"),
        ):
            for flags in (["--dry-run"], []):
                s.fails({**base, **opts}, code, *flags)
        preview = s.op({**base, "target": "V1:0", "count": 2}, "--dry-run")
        assert preview["frames"] == [0, 119] and preview["targets"][0]["id"] == "v1-0"
        s.exec("project.GetTimelineByIndex(2).GetEndFrame = lambda: 86448")
        switch = {"op": "set_timeline", "name": "Secondary Cut"}
        for spec, last in ((base, 47), ({**base, "timeline": "Main Cut"}, 599)):
            steps = s.do([switch, {**spec, "count": 2}], "--dry-run")["data"]["results"]
            assert steps[1]["result"]["frames"] == [0, last], steps
        uncertain = s.do([{"op": "exec", "code": "result = 1"}, base], "--dry-run")["data"]["results"][1]["result"]
        assert uncertain["timelineDependsOnEarlierOp"] and "frames" not in uncertain
        assert s.data("status")["timeline"] == "Main Cut"
        assert not os.path.exists(s.path("new"))


def test_thumbs_multi_source_and_timecode_bounds():
    with Serval() as s:
        out = s.path("sheet.jpg")

        tl_tc = s.data("thumbs", "--out", out, "--count", "3", "--start", "01:00:02:00", "--end", "01:00:04:00")
        assert "source" not in tl_tc and tl_tc["frames"] == [48, 72, 96], tl_tc
        assert s.read(out) == "FAKESHEET:[48, 72, 96]"
        assert s.op({"op": "export_thumbnails", "out": out, "count": 2, "start": "01:00:01:00", "end": "01:00:03:00"}, "--dry-run")["dryRun"] is True
        assert s.op({"op": "export_thumbnails", "out": out, "count": 2, "start": "01:00:01:00", "end": "01:00:03:00"})["frames"] == [24, 72]
        s.err("INVALID_PARAMS", "thumbs", "--out", out, "--start", "00:59:59:00", "--end", "01:00:01:00")
        s.err("INVALID_PARAMS", "thumbs", "--out", out, "--start", "01:00:05:00", "--end", "01:00:02:00")

        item_res = s.data("thumbs", "--out", out, "--target", "V1:0", "--count", "3")
        assert item_res["source"] == "item" and item_res["id"] == "v1-0" and item_res["name"] == "A001_PROXY.mov", item_res
        assert item_res["frames"] == [0, 60, 119] and s.read(out) == "FAKESHEET_ITEM:v1-0:[0, 60, 119]"
        assert s.data("thumbs", "--out", out, "--source", "item", "--count", "2")["frames"] == [0, 119]

        clip_res = s.data("thumbs", "--out", out, "--source", "clip", "--clip", "A001_RAW.MOV", "--count", "4")
        assert clip_res["source"] == "clip" and clip_res["id"] == "mpi-raw-0002" and clip_res["name"] == "A001_RAW.MOV", clip_res
        assert clip_res["frames"] == [0, 80, 159, 239] and s.read(out) == "FAKESHEET_MPI:mpi-raw-0002:[0, 80, 159, 239]"
        clip_def = s.data("thumbs", "--out", out, "--clip", "mpi-rev-0003", "--count", "2")
        assert clip_def["source"] == "clip" and clip_def["id"] == "mpi-rev-0003" and clip_def["frames"] == [0, 239]
        s.err("TARGET_NOT_FOUND", "thumbs", "--out", out, "--source", "clip", "--clip", "missing")

        photo_res = s.data("thumbs", "--out", out, "--source", "photo", "--count", "3")
        assert photo_res["source"] == "photo" and photo_res["album"] == "Selects" and photo_res["photosInAlbum"] == 3, photo_res
        assert photo_res["frames"] == [1, 2, 3] and s.read(out) == "FAKESHEET_PHOTO:[1, 2, 3]"
        assert s.data("thumbs", "--out", out, "--source", "photo", "--frames", "1,3")["frames"] == [1, 3]
        s.err("INVALID_PARAMS", "thumbs", "--out", out, "--source", "photo", "--frames", "0")
        s.err("INVALID_PARAMS", "thumbs", "--out", out, "--source", "photo", "--frames", "4")
        s.err("INVALID_PARAMS", "thumbs", "--out", out, "--source", "photo", "--start", "0")

        for bad_spec in (
            {"op": "export_thumbnails", "out": out, "source": "bogus"},
            {"op": "export_thumbnails", "out": out, "source": "timeline", "clip": "A001_RAW.MOV"},
            {"op": "export_thumbnails", "out": out, "source": "clip"},
            {"op": "export_thumbnails", "out": out, "source": "clip", "clip": "A001_RAW.MOV", "target": "V1:0"},
            {"op": "export_thumbnails", "out": out, "source": "photo", "target": "V1:0"},
            {"op": "export_thumbnails", "out": out, "source": "timeline", "target": "V1:0"},
            {"op": "export_thumbnails", "out": out, "target": "V1:0", "clip": "A001_RAW.MOV"},
            {"op": "export_thumbnails", "out": out, "source": "clip", "clip": "A001_RAW.MOV", "start": "01:00:01:00"},
            {"op": "export_thumbnails", "out": out, "source": "item", "target": "V1:0", "start": "01:00:01:00"},
            {"op": "export_thumbnails", "out": out, "source": "photo", "end": "01:00:01:00"},
            {"op": "export_thumbnails", "out": out, "source": "timeline", "start": "not-a-tc"},
            {"op": "export_thumbnails", "out": out, "source": "photo", "frames": [0]},
        ):
            for extra in (["--dry-run"], []):
                s.fails(bad_spec, "INVALID_PARAMS", *extra)

        s.exec("project.photo_album._photos = []")
        s.err("TARGET_NOT_FOUND", "thumbs", "--out", out, "--source", "photo")
        s.exec("project.photo_album = None")
        s.err("TARGET_NOT_FOUND", "thumbs", "--out", out, "--source", "photo")
        s.exec("type(timeline).ExportThumbnails = None\ntype(timeline).ExportFrame = None")
        s.err("UNSUPPORTED_API", "thumbs", "--out", out, "--count", "2")
        s.err("UNSUPPORTED_API", "frame", "--out", out, "--offset", "0")


def test_luts_read_dctl_and_op():
    with Serval() as s:
        root = _lut_tree(s.path("LUT"))
        with open(os.path.join(root, "b.dctl"), "w", encoding="utf-8") as fh:
            fh.write("// root dctl\nDEFINE_DCTL_ALPHA_MODE_STRAIGHT\n")
        with open(os.path.join(root, "Film", "look.dctl"), "w", encoding="utf-8") as fh:
            fh.write("__DEVICE__ float3 transform(int p_Width, int p_Height, int p_X, int p_Y, float p_R, float p_G, float p_B) { return make_float3(p_R, p_G, p_B); }\n")
        with open(os.path.join(root, "Film", "enc.dctle"), "wb") as fh:
            fh.write(b"DCTLE:\xff\xfe:ok")
        outside_dctl = s.write("secret.dctl", "SECRET")
        s.env["SERVAL_LUT_DIR"] = root

        r_root = s.data("luts", "--read", "b.dctl")
        assert r_root == {"root": root, "path": "b.dctl", "content": "// root dctl\nDEFINE_DCTL_ALPHA_MODE_STRAIGHT\n"}, r_root
        r_sub = s.data("luts", "--read", "Film/look.dctl")
        assert r_sub["root"] == root and r_sub["path"] == "Film/look.dctl" and "transform" in r_sub["content"], r_sub
        r_enc = s.data("luts", "--read", "Film/enc.dctle")
        assert r_enc["path"] == "Film/enc.dctle" and r_enc["content"].startswith("DCTLE:") and r_enc["content"].endswith(":ok"), r_enc

        s.err("INVALID_PARAMS", "luts", "--read", "b.dctl", "--kind", "dctl")
        s.err("INVALID_PARAMS", "luts", "--read", "")
        s.err("INVALID_PARAMS", "luts", "--read", "Film/a.cube")
        s.err("FILE_NOT_FOUND", "luts", "--read", "Film/missing.dctl")

        prev = s.op({"op": "read_dctl", "path": "Film/look.dctl"}, "--dry-run")
        assert prev == {"dryRun": True, "op": "read_dctl", "root": root, "path": "Film/look.dctl", "exists": True}, prev
        prev_miss = s.op({"op": "read_dctl", "path": "Film/missing.dctl"}, "--dry-run")
        assert prev_miss["exists"] is False, prev_miss
        live_res = s.op({"op": "read_dctl", "path": "Film/look.dctl"})
        assert live_res == r_sub, live_res
        s.fails({"op": "read_dctl", "path": "Film/missing.dctl"}, "FILE_NOT_FOUND")

        for bad in ("../secret.dctl", "/abs.dctl", "Film/../b.dctl", "a//b.dctl", "Film/a.cube", "", "C:\\x.dctl"):
            for extra in (["--dry-run"], []):
                s.fails({"op": "read_dctl", "path": bad}, "INVALID_PARAMS", *extra)
        try:
            os.symlink(outside_dctl, os.path.join(root, "escape.dctl"))
        except (OSError, NotImplementedError):
            pass
        else:
            s.err("INVALID_PARAMS", "luts", "--read", "escape.dctl")
            for extra in (["--dry-run"], []):
                s.fails({"op": "read_dctl", "path": "escape.dctl"}, "INVALID_PARAMS", *extra)

        other = s.path("LUT_other")
        os.makedirs(other)
        with open(os.path.join(other, "b.dctl"), "w", encoding="utf-8") as fh:
            fh.write("// other root\n")
        s.env["SERVAL_LUT_DIR"] = other
        assert s.data("luts", "--read", "b.dctl")["content"] == "// other root\n"
        assert s.op({"op": "read_dctl", "path": "b.dctl"})["root"] == other
