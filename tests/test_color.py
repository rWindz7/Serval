from __future__ import annotations

import os
import sys

from serval_harness import Serval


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

        photo = s.data("frame", "--out", out, "--source", "photo")
        assert photo["source"] == "photo" and photo["width"] == 4000 and s.read(out) == "FAKEJPG_PHOTO"
        s.err("INVALID_PARAMS", "frame", "--out", out, "--source", "photo", "--offset", "3")
        s.exec("project.photo_album = None")
        s.err("TARGET_NOT_FOUND", "frame", "--out", out, "--source", "photo")
        s.err("INVALID_PARAMS", "frame", "--out", out, "--source", "bogus")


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
        assert s.op({"op": "write_lut_file", "name": "fx.dctl", "content": "DEFINE_DCTL"})["path"] == "Serval/fx.dctl"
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
