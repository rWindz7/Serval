from __future__ import annotations

import os
import shutil
import sys
import tempfile

from serval_harness import Serval


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_frame_target_converts_timeline_position_to_item_offset():
    with Serval() as s:
        out = s.path("item.jpg")
        res = s.call("frame", "--out", out, "--target", "V1:2", "--tc", "01:00:06:00")
        assert res["ok"] and res["data"]["frameOffset"] == 24, res
        assert _read(out) == "FAKEJPG_CLIP:24"

        explicit = s.call("frame", "--out", out, "--target", "V1:2", "--offset", "5")
        assert explicit["data"]["frameOffset"] == 5 and _read(out) == "FAKEJPG_CLIP:5"

        outside = s.call("frame", "--out", out, "--target", "V1:2", "--tc", "01:00:01:00")
        assert outside["ok"] is False and outside["errorDetail"]["code"] == "INVALID_PARAMS", outside
        assert s.call("frame", "--out", out, "--target", "V1:2", "--offset", "120")["errorDetail"]["code"] == "INVALID_PARAMS"


def test_frame_clip_and_photo_sources():
    with Serval() as s:
        out = s.path("ref.jpg")
        clip = s.call("frame", "--out", out, "--source", "clip", "--clip", "A001_RAW.MOV", "--offset", "7")
        assert clip["data"]["source"] == "clip" and clip["data"]["id"] == "mpi-raw-0002", clip
        assert _read(out) == "FAKEJPG_MPI:mpi-raw-0002:7"
        assert s.call("frame", "--out", out, "--source", "clip", "--clip", "mpi-rev-0003")["data"]["frameOffset"] == 0
        assert s.call("frame", "--out", out, "--source", "clip", "--clip", "nope")["errorDetail"]["code"] == "TARGET_NOT_FOUND"
        assert s.call("frame", "--out", out, "--source", "clip")["errorDetail"]["code"] == "INVALID_PARAMS"
        assert s.call("frame", "--out", out, "--source", "clip", "--clip", "A001_RAW.MOV", "--target", "V1:0")["errorDetail"]["code"] == "INVALID_PARAMS"

        photo = s.call("frame", "--out", out, "--source", "photo")
        assert photo["data"]["source"] == "photo" and photo["data"]["width"] == 4000 and _read(out) == "FAKEJPG_PHOTO"
        assert s.call("frame", "--out", out, "--source", "photo", "--offset", "3")["errorDetail"]["code"] == "INVALID_PARAMS"
        s.exec("project.photo_album = None")
        assert s.call("frame", "--out", out, "--source", "photo")["errorDetail"]["code"] == "TARGET_NOT_FOUND"
        assert s.call("frame", "--out", out, "--source", "bogus")["errorDetail"]["code"] == "INVALID_PARAMS"


def test_thumbs_uniform_sampling():
    with Serval() as s:
        out = s.path("sheet.jpg")
        res = s.call("thumbs", "--out", out, "--count", "5")
        assert res["data"]["frames"] == [0, 150, 300, 449, 599], res
        assert _read(out) == "FAKESHEET:[0, 150, 300, 449, 599]"
        assert len(s.call("thumbs", "--out", out)["data"]["frames"]) == 12
        assert s.call("thumbs", "--out", out, "--count", "3", "--start", "10", "--end", "20")["data"]["frames"] == [10, 15, 20]
        for bad in (["--count", "49"], ["--count", "0"], ["--frames", "0,1", "--count", "2"], ["--start", "50", "--end", "10"], ["--end", "600"]):
            assert s.call("thumbs", "--out", out, *bad)["errorDetail"]["code"] == "INVALID_PARAMS", bad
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
        grade = s.call("grade")["data"]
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
        tl = s.call("grade", "--source", "timeline")["data"]
        assert tl["source"] == "timeline" and "id" not in tl and tl["nodes"] == [{"index": 1, "enabled": True}, {"index": 2, "enabled": True}], tl
        assert tl["colorManagement"] == {"colorScienceMode": "acescct", "colorAcesIDT": "No Input Transform", "colorAcesODT": "No Output Transform"}
        s.exec("project.settings.update(colorScienceMode='davinciYRGBColorManagedv2', isAutoColorManage='1', separateColorSpaceAndGamma='1')")
        cm = s.call("grade", "--target", "V1:2")["data"]["colorManagement"]
        assert "inputDRT" not in cm and cm["colorSpaceTimelineGamma"] == "" and cm["separateColorSpaceAndGamma"] == "1", cm
        assert s.call("grade", "--target", "V1:1")["data"]["nodes"] == []
        assert s.call("grade", "--source", "timeline", "--target", "V1:0")["errorDetail"]["code"] == "INVALID_PARAMS"


def _lut_tree(root):
    os.makedirs(os.path.join(root, "Film"))
    for rel in ("Film/a.cube", "b.dctl", "notes.txt", "Film/c.3dl"):
        with open(os.path.join(root, rel), "w", encoding="utf-8") as fh:
            fh.write("x")
    return root


def test_luts_listing_and_lut_file_ops():
    lut_dir = tempfile.mkdtemp(prefix="serval-lut-")
    try:
        with Serval(SERVAL_LUT_DIR=os.path.join(lut_dir, "LUT")) as s:
            root = _lut_tree(os.path.join(lut_dir, "LUT"))
            listed = s.call("luts")["data"]
            assert listed["root"] == root and [f["path"] for f in listed["files"]] == ["b.dctl", "Film/a.cube", "Film/c.3dl"], listed
            assert s.call("luts", "--kind", "dctl")["data"]["files"] == [{"path": "b.dctl", "kind": "dctl"}]
            assert s.call("luts", "--kind", "icc")["errorDetail"]["code"] == "INVALID_PARAMS"

            cube = "LUT_3D_SIZE 2\n0 0 0\n1 1 1\n"
            preview = s.op({"op": "write_lut_file", "name": "show/look.cube", "content": cube}, "--dry-run")
            assert preview["path"] == "Serval/show/look.cube" and preview["exists"] is False
            assert not os.path.exists(os.path.join(root, "Serval"))
            wrote = s.op({"op": "write_lut_file", "name": "show/look.cube", "content": cube})
            assert wrote == {"ok": True, "path": "Serval/show/look.cube", "replaced": False, "refreshed": True}, wrote
            assert _read(os.path.join(root, "Serval", "show", "look.cube")) == cube
            assert s.op({"op": "write_lut_file", "name": "show/look.cube", "content": cube})["replaced"] is True
            assert s.op({"op": "write_lut_file", "name": "fx.dctl", "content": "DEFINE_DCTL"})["path"] == "Serval/fx.dctl"
            bad_dctl = s.fails({"op": "write_lut_file", "name": "bad.dctl", "content": "nope"}, "INVALID_PARAMS")
            assert "syntax error" in bad_dctl["error"] and not os.path.exists(os.path.join(root, "Serval", "bad.dctl"))

            for name in ("../escape.cube", "/abs.cube", "a/../b.cube", "a//b.cube", "look.txt", "", "C:\\x.cube"):
                s.fails({"op": "write_lut_file", "name": name, "content": cube}, "INVALID_PARAMS", "--dry-run")
            outside = os.path.join(lut_dir, "outside")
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
    finally:
        shutil.rmtree(lut_dir, ignore_errors=True)


def test_extras_listing_and_guarded_install():
    with Serval() as s:
        ex = s.call("extras")["data"]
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
