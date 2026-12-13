from __future__ import annotations

import json
import os
import sys
import tempfile

from serval_harness import ROOT, Serval


def test_skill_sync_and_tc_math():
    root_skill = os.path.join(ROOT, "SKILL.md")
    pkg_skill = os.path.join(ROOT, "skills", "serval", "SKILL.md")
    assert os.path.isfile(root_skill) and os.path.isfile(pkg_skill)
    assert not os.path.islink(pkg_skill), "skills/serval/SKILL.md must be a regular file, not a symlink (Codex plugin cache validation rejects symlinks)"
    with open(root_skill, "rb") as f1, open(pkg_skill, "rb") as f2:
        assert f1.read() == f2.read(), "SKILL.md and skills/serval/SKILL.md must be byte-identical"

    import resolve_core as core

    assert core.tc_to_frames("01:00:00;00", 29.97) == 107892
    assert core.tc_to_frames_or_none("01:00:00;00", 29.97) == 107892
    assert core.tc_to_frames("00:01:00;02", 29.97) == 1800
    assert core.tc_to_frames_or_none("00:10:00;00", 29.97) == 17982
    assert core.tc_to_frames_or_none("01:00:00;00", 59.94) == 215784
    assert core.tc_to_frames("01:00:00:00", 29.97) == 108000


def test_daemon_stdlib_only():
    import ast

    stdlib = getattr(sys, "stdlib_module_names", None)
    if stdlib is None:
        print("[SKIP] daemon stdlib-only check needs Python 3.10+")
        return
    daemon_dir = os.path.join(ROOT, "daemon")
    local = {n[:-3] for n in os.listdir(daemon_dir) if n.endswith(".py")}
    allowed = set(stdlib) | local | {"DaVinciResolveScript"}
    bad = []
    for name in sorted(local):
        path = os.path.join(daemon_dir, name + ".py")
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                mods = [node.module or ""]
            else:
                continue
            bad += [f"daemon/{name}.py:{node.lineno} imports {m}" for m in mods if m.split(".")[0] not in allowed]
    assert not bad, (
        "The daemon runs inside Resolve's bundled ResolvePython, which has no third-party packages. "
        "Use the standard library only: " + "; ".join(bad)
    )


def test_wedged_and_stale_handles():
    with Serval("mock_wedged.py", SERVAL_AUDIT_LOG="off") as s:
        res = s.call("status")
        assert res["ok"] is False and res["errorDetail"]["code"] == "INSTANCE_STUCK", res

    with Serval("mock_stale.py", SERVAL_AUDIT_LOG="off") as s:
        assert s.call("status")["ok"] is True
        s.exec("resolve.stale = True; result = True")
        st = s.call("status")
        assert st["ok"] is True and st["data"]["library"]["ProjectLibraryName"] == "FreshLib", st
        s.exec("resolve.stale = True; result = True")
        res = s.do([{"op": "save_project"}])
        assert res["ok"] is False and res["errorDetail"]["code"] == "CONNECTION_LOST", res


def test_missing_param_fix_is_uniform():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        standard = s.fails({"op": "set_timeline"}, "INVALID_PARAMS")["errorDetail"]["fix"]
        workflow = s.fails({"op": "rename_bin", "path": "Master"}, "INVALID_PARAMS")["errorDetail"]["fix"]
        assert standard == workflow == "Provide parameter 'name'.", (standard, workflow)


def test_append_clips_rejects_ambiguous_media_name():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        uid = s.exec(
            "root = project.GetMediaPool().GetRootFolder()\n"
            "clip = [c for c in root.GetClipList() if c.GetName() == 'A001_RAW.MOV'][0]\n"
            "root._clips.append(type(clip)('dup-a001', 'A001_RAW.MOV', '/media/other/A001_RAW.MOV'))\n"
            "result = clip.GetUniqueId()"
        )
        err = s.fails({"op": "append_clips", "clips": ["A001_RAW.MOV"]}, "AMBIGUOUS_TARGET")
        assert "mediaId" in err["error"] and "mediaPath" in err["error"], err
        assert s.op({"op": "append_clips", "clips": [{"mediaId": uid}]})["appended"] == 1
        assert s.op({"op": "append_clips", "clips": [{"id": "dup-a001"}]})["appended"] == 1


def test_track_enumeration_errors_surface_as_connection_lost():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        s.exec(
            "cls = type(project.GetCurrentTimeline())\n"
            "cls.enum_calls = 0\n"
            "def dead(self, *a):\n"
            "    type(self).enum_calls += 1\n"
            "    raise RuntimeError('remote handle gone')\n"
            "cls.GetTrackCount = dead\n"
            "cls.GetItemListInTrack = dead\n"
            "result = True"
        )
        res = s.do([
            {"op": "set_timecode", "tc": "01:00:01:00"},
            {"op": "set_clip_color", "target": "V1:0", "color": "Blue"},
        ])
        assert res["ok"] is False and res["errorDetail"]["code"] == "CONNECTION_LOST", res
        assert res["errorDetail"]["retryable"] is False and res["errorDetail"]["details"]["failedOpIndex"] == 1, res

        res = s.do([{"op": "set_clip_color", "target": "all", "color": "Blue"}])
        assert res["ok"] is False and res["errorDetail"]["code"] == "CONNECTION_LOST", res
        assert res["errorDetail"]["details"]["failedOpIndex"] == 0, res

        res = s.do([{"op": "add_take_conform", "mappings": [{"target": "V1:0", "newMediaName": "A001_RAW.MOV"}]}])
        assert res["ok"] is False and res["errorDetail"]["code"] == "CONNECTION_LOST", res

        before = s.exec("result = type(project.GetCurrentTimeline()).enum_calls")
        res = s.call("inspect")
        assert res["ok"] is False and res["errorDetail"]["code"] == "CONNECTION_LOST", res
        assert s.exec("result = type(project.GetCurrentTimeline()).enum_calls") == before + 2

        s.exec("def gone(self, *a):\n    raise RuntimeError('remote handle gone')\ntype(resolve).OpenPage = gone\nresult = True")
        res = s.do([{"op": "set_timecode", "tc": "01:00:02:00", "requirePage": "color"}])
        assert res["ok"] is False and res["errorDetail"]["code"] == "CONNECTION_LOST", res
        assert res["errorDetail"]["details"]["failedOpIndex"] == 0, res


def test_malformed_track_selectors_are_invalid_params():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        for target in (
            {"trackType": ["video"], "trackIndex": 1},
            {"trackType": "video", "trackIndex": "x"},
            {"trackType": "video", "trackIndex": 2**40},
            {"trackType": "vidoe", "trackIndex": 1},
        ):
            res = s.do([
                {"op": "set_clip_color", "target": target, "color": "Blue"},
                {"op": "set_timecode", "tc": "01:00:01:00"},
            ], "--continue-on-error")
            assert res["ok"] and res["data"]["failed"] == 1 and res["data"]["executed"] == 2, (target, res)
            assert res["data"]["results"][0]["errorDetail"]["code"] == "INVALID_PARAMS", (target, res)
        ok = s.op({"op": "set_clip_color", "target": {"trackType": "video", "trackIndex": "1"}, "color": "Blue"})
        assert ok["applied"] >= 1, ok


def test_exec_base_exceptions_and_streams():
    with Serval() as s:
        res, ms = s.timed("exec", "--timeout", "3", "--code", "raise KeyboardInterrupt('stop')")
        assert res["ok"] is False and res["errorDetail"]["code"] == "EXEC_ERROR", res
        assert "KeyboardInterrupt" in res["error"] and ms < 2500, (ms, res)

        res = s.do([
            {"op": "exec", "code": "raise KeyboardInterrupt('stop')", "timeout": 2},
            {"op": "set_clip_color", "target": "V1:0", "color": "Orange"},
        ], "--continue-on-error")
        assert res["ok"] and res["data"]["failed"] == 1, res
        assert res["data"]["results"][0]["errorDetail"]["code"] == "EXEC_ERROR", res
        assert res["data"]["results"][1]["ok"] is True, res
        assert s.exec("result = timeline.GetItemListInTrack('video', 1)[0].GetClipColor()") == "Orange"

        assert s.exec("import sys\nresult = [sys.stdout.tell(), sys.stdout.readable()]") == [0, True]
        res = s.call("exec", "--code", "import sys\nprint('before')\nsys.stdout.close()\nprint('after')\nresult = 1")
        assert res["ok"] and res["data"]["output"] == "before\nafter\n", res
        assert s.exec("import sys\nresult = sys.stdout.closed") is False

    with Serval("mock_baseexc.py", SERVAL_HANDSHAKE_TIMEOUT="2") as s:
        res, ms = s.timed("status")
        assert res["ok"] is False and res["errorDetail"]["code"] == "RESOLVE_NOT_RUNNING", res
        assert res["errorDetail"]["details"]["lastError"].startswith("KeyboardInterrupt"), res
        assert ms < 1500, ms


def test_snapshot_and_audit_integrity():
    with Serval() as s:
        res = s.do([
            {"op": "set_timeline", "name": "Secondary Cut"},
            {"op": "add_marker", "frame": 10, "name": "after switch"},
        ], "--snapshot")
        assert res["ok"] and res["data"]["failed"] == 0, res
        snaps = res["data"].get("snapshots") or [res["data"]["snapshot"]]
        assert any(n.startswith("Secondary Cut_serval_snap_") for n in snaps), snaps
        assert any(n.startswith("Main Cut_serval_snap_") for n in snaps), snaps

        res = s.do([
            {"op": "set_timeline", "name": "Main Cut"},
            {"op": "set_clip_color", "target": "V1:0", "color": "Orange"},
            {"op": "exec", "code": "def drop(r=resolve):\n    del r.GetProjectManager\nresolve.GetProjectManager = drop\nresult = 'drop'"},
            {"op": "set_clip_color", "target": "V1:2", "color": "Red"},
        ])
        assert res["ok"] is False and res["errorDetail"]["code"] == "CONNECTION_LOST", res
        det = res["errorDetail"]["details"]
        assert det["failedOpIndex"] == 3 and len(det["partialResults"]) == 3, det
        last = s.audited_batches()[-1]
        assert last["aborted"] == "CONNECTION_LOST" and last["executed"] == 3, last
        assert last["ops"][:3] == ["set_timeline", "set_clip_color", "exec"], last

        res = s.do([
            {"op": "set_timecode", "tc": "03:00:00:00"},
            {"op": "exec", "timeout": 0.5, "code": "import time; time.sleep(3)"},
        ])
        assert res["ok"] is False and res["errorDetail"]["code"] == "TIMEOUT", res
        assert res["errorDetail"]["retryable"] is False and "inspect" in res["errorDetail"]["fix"], res
        assert res["errorDetail"]["details"]["failedOpIndex"] == 1, res
        last = s.audited_batches()[-1]
        assert last["aborted"] == "TIMEOUT" and last["executed"] == 1, last

        res = s.call("exec", "--timeout", "1", "--code", "import time; time.sleep(3)")
        assert res["ok"] is False and res["errorDetail"]["code"] == "TIMEOUT" and res["errorDetail"]["retryable"] is False, res

    with Serval() as s:
        blocker = s.path("not_a_dir")
        with open(blocker, "w") as fh:
            fh.write("x")
        s.env["SERVAL_AUDIT_LOG"] = os.path.join(blocker, "audit.jsonl")
        res = s.do([{"op": "set_clip_color", "target": "V1:0", "color": "Blue"}])
        assert res["ok"] and res["data"].get("auditError"), res
        res = s.call("exec", "--code", "result = 1")
        assert res["ok"] and res["data"].get("auditError"), res

    with Serval() as s:
        res = s.do([
            {"op": "create_timeline", "name": "Brand New"},
            {"op": "set_timeline", "name": "Brand New"},
        ], "--snapshot")
        assert res["ok"] and res["data"]["failed"] == 0, res
        assert res["data"]["snapshot"].startswith("Main Cut_serval_snap_"), res
        res = s.do([
            {"op": "set_timeline", "name": "Nope"},
            {"op": "set_timeline", "name": "Main Cut"},
            {"op": "set_clip_color", "target": "V1:0", "color": "Green"},
        ], "--snapshot", "--continue-on-error")
        assert res["ok"] and res["data"]["failed"] == 1, res
        assert res["data"]["results"][0]["errorDetail"]["code"] == "TIMELINE_NOT_FOUND", res
        assert res["data"]["results"][1]["ok"] is True and res["data"]["results"][2]["ok"] is True, res

    with Serval() as s:
        s.exec("type(project).SetCurrentTimeline = lambda self, tl: False")
        res = s.do([{"op": "set_clip_color", "target": "V1:0", "color": "Blue"}], "--snapshot")
        assert res["ok"] is False and res["errorDetail"]["code"] == "TIMELINE_SWITCH_FAILED", res
        last = s.audited_batches()[-1]
        assert last["aborted"] == "TIMELINE_SWITCH_FAILED" and last["executed"] == 0, last
        assert last["snapshot"].startswith("Main Cut_serval_snap_"), last


def test_audit_rotation():
    import audit_log

    with Serval() as s:
        audit_path = s.env["SERVAL_AUDIT_LOG"]
        for tag in ("FIRST", "SECOND"):
            with open(audit_path, "w") as fh:
                fh.write(tag + "\n" + "x" * audit_log.AUDIT_ROTATE_BYTES + "\n")
            s.op({"op": "set_clip_color", "target": "V1:0", "color": "Blue"})
        with open(audit_path + ".1") as fh:
            assert fh.read(6) == "SECOND"
        with open(audit_path + ".2") as fh:
            assert fh.read(5) == "FIRST"

    with tempfile.TemporaryDirectory(prefix="serval-rot-") as tmp:
        rot_path = os.path.join(tmp, "flaky_audit.jsonl")
        archives = {n: f"ARCHIVE{n}" for n in range(1, audit_log.AUDIT_KEEP_ARCHIVES + 1)}
        for n, body in archives.items():
            with open(f"{rot_path}.{n}", "w") as fh:
                fh.write(body + "\n")
        with open(rot_path, "w") as fh:
            fh.write("LIVE" + "x" * audit_log.AUDIT_ROTATE_BYTES + "\n")
        real_replace = os.replace
        fail = {"src": rot_path}

        def flaky_replace(src, dst):
            if src == fail["src"]:
                raise PermissionError(13, "in use")
            return real_replace(src, dst)

        def archive_state():
            out = {}
            for n in range(1, audit_log.AUDIT_KEEP_ARCHIVES + 1):
                with open(f"{rot_path}.{n}") as fh:
                    out[n] = fh.readline().strip()
            return out

        old_env = os.environ.get("SERVAL_AUDIT_LOG")
        os.environ["SERVAL_AUDIT_LOG"] = rot_path
        os.replace = flaky_replace
        try:
            for i in range(3):
                err = audit_log.append_audit_log({"cmd": "do", "i": i})
                assert err and "in use" in err, err
                assert archive_state() == archives, archive_state()
            with open(rot_path) as fh:
                assert [json.loads(l)["i"] for l in fh.read().splitlines()[1:]] == [0, 1, 2]
            fail["src"] = f"{rot_path}.2"
            err = audit_log.append_audit_log({"cmd": "do", "i": 3})
            assert err and "in use" in err, err
            fail["src"] = None
            assert audit_log.append_audit_log({"cmd": "do", "i": 4}) is None
            st = archive_state()
            assert st[1].startswith("LIVE") and [st[n] for n in range(2, 6)] == ["ARCHIVE1", "ARCHIVE2", "ARCHIVE3", "ARCHIVE4"], st
        finally:
            os.replace = real_replace
            if old_env is None:
                os.environ.pop("SERVAL_AUDIT_LOG", None)
            else:
                os.environ["SERVAL_AUDIT_LOG"] = old_env


def test_inspect_edit_tracks_and_range():
    with Serval() as s:
        s.do([
            {"op": "add_marker", "target": "V1:0", "frame": 12, "color": "Red", "name": "Sync"},
            {"op": "set_fades", "target": "V1:0", "fadeIn": 6},
        ])
        s.exec("timeline.GetItemListInTrack('video', 1)[0]._flags = ['Blue']")
        tl = s.call("inspect", "--edit", "--tracks", "v1,A1", "--range", "86500..01:00:05:00")["data"]["timeline"]
        assert [d["track"] for d in tl["trackDetails"]["video"]] == ["V1"] and tl["trackDetails"]["audio"][0]["track"] == "A1"
        assert tl["tracks"] == {"video": 3, "audio": 1, "subtitle": 0} and tl["totalClips"] == 7
        assert [c["id"] for c in tl["clips"]] == ["v1-0", "tr-0", "v1-1", "a1-0"], [c["id"] for c in tl["clips"]]
        v10, tr, v11, a10 = tl["clips"]
        assert v10["src"] == [24, 144] and v10["fadeIn"] == 6 and v10["flags"] == ["Blue"], v10
        assert v10["markers"] == [{"frame": 12, "color": "Red", "name": "Sync", "duration": 1}], v10
        assert "speed" not in v10 and "fadeOut" not in v10
        assert "src" not in tr and v11["speed"] == 150.0 and "markers" not in v11 and "flags" not in v11, (tr, v11)
        assert set(a10) - set(v10) == set() and "speed" not in a10

        plain = s.call("inspect", "--range", "..86519")["data"]["timeline"]["clips"]
        assert {c["id"] for c in plain} == {"v1-0", "tr-0", "v2-0", "v3-50p", "a1-0"} and "src" not in plain[0], plain

        for args, code in (
            (("--tracks", "V9"), "TARGET_NOT_FOUND"),
            (("--tracks", "X1"), "INVALID_PARAMS"),
            (("--range", "86520"), "INVALID_PARAMS"),
            (("--range", "86600..86500"), "INVALID_PARAMS"),
        ):
            bad = s.call("inspect", *args)
            assert bad["errorDetail"]["code"] == code, (args, bad)
