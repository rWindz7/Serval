from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from serval_harness import BIN, DAEMON, ROOT, Serval
from test_wire import raw_request


def call_from(s, folder, *args):
    out = subprocess.run([BIN, *args], cwd=folder, env=s.env, capture_output=True, encoding="utf-8", timeout=15).stdout
    res = json.loads(out)
    assert res["ok"], res
    return res["data"]


def test_tc_math():
    import resolve_core as core

    assert core.tc_to_frames("01:00:00;00", 29.97) == 107892
    assert core.tc_to_frames_or_none("01:00:00;00", 29.97) == 107892
    assert core.tc_to_frames("00:01:00;02", 29.97) == 1800
    assert core.tc_to_frames_or_none("00:10:00;00", 29.97) == 17982
    assert core.tc_to_frames_or_none("01:00:00;00", 59.94) == 215784
    assert core.tc_to_frames("01:00:00:00", 29.97) == 108000
    assert core.tc_to_frames("01:59:59:23", 24) == 172799
    assert [core.tc_to_frames_or_none(tc, 24) for tc in ("01:00:00:24", "01:00:60:00", "01:60:00:00")] == [None] * 3


def test_drop_frame_timelines_count_dropped_frames():
    import resolve_core as core

    def offset(settings, project_settings=None):
        settings = {"timelineFrameRate": "29.97", **settings}
        tl = SimpleNamespace(GetStartFrame=lambda: 107892, GetStartTimecode=lambda: "01:00:00:00", GetSettings=lambda: settings)
        proj = SimpleNamespace(GetSettings=lambda: project_settings or {}, GetSetting=(project_settings or {}).get)
        tl.GetSetting = settings.get
        clock = core.Clock(tl, proj)
        return clock.frame("01:01:00:02") - clock.start

    assert offset({"timelineDropFrameTimecode": "1"}) == 1800
    assert offset({"timelineDropFrameTimecode": "0"}) == 1802
    assert offset({}, {"timelineDropFrameTimecode": "1"}) == 1800


def test_resolve_bridge_finds_ordered_dict_in_main():
    main = "import collections, sys\nmain = vars(sys.modules['__main__'])\n"
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        assert s.exec(main + "result = main.get('OrderedDict') is collections.OrderedDict") is True
        s.exec(main + """
cls = type(timeline.GetItemListInTrack('video', 3)[0].GetFusionCompByIndex(1))
real = cls.CopySettings
def copy_settings(self, what=None):
    main['OrderedDict']
    return real(self, what)
cls.CopySettings = copy_settings
del main['OrderedDict']
""")
        tool = s.data("fusion", "--target", "V3:0")["items"][0]["comps"][0]["tools"][0]
        assert tool["inputs"], tool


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
        s.err("INSTANCE_STUCK", "status")

    with Serval("mock_stale.py", SERVAL_AUDIT_LOG="off") as s:
        s.data("status")
        s.exec("resolve.stale = True; result = True")
        st = s.data("status")
        assert st["library"]["ProjectLibraryName"] == "FreshLib", st
        s.exec("resolve.stale = True; result = True")
        s.do_err("CONNECTION_LOST", [{"op": "save_project"}])

    with Serval("mock_stale.py", SERVAL_AUDIT_LOG="off") as s:
        crashed = s.err("CONNECTION_LOST", "exec", "--code", "resolve.stale = True\nresolve.GetVersionString()()")
        detail = crashed["errorDetail"]
        assert "stopped answering" in detail["message"] and "logs/ResolveDebug.txt" in detail["message"], detail
        assert "misspelled" not in detail.get("fix", ""), detail
        assert s.data("status")["library"]["ProjectLibraryName"] == "FreshLib"


def test_do_reconnects_after_resolve_dies():
    page = {"op": "open_page", "page": "edit"}
    for ops, flags in (
        ([{"op": "save_project"}], ()),
        ([page], ()),
        ([page, page], ("--continue-on-error",)),
    ):
        with Serval("mock_stale.py", SERVAL_AUDIT_LOG="off") as s:
            s.exec("resolve.stale = True")
            detail = s.do_err("CONNECTION_LOST", ops, *flags)["errorDetail"]
            assert detail["retryable"] is False and detail["details"]["failedOpIndex"] == 0, detail
            assert s.op(page) == {"ok": True, "changed": True}

    with Serval(SERVAL_AUDIT_LOG="off") as s:
        s.exec(
            "queue = project.AddRenderJob\n"
            "def add():\n"
            "    if project.GetRenderJobList():\n"
            "        resolve.GetProjectManager = lambda: None\n"
            "        return ''\n"
            "    return queue()\n"
            "project.AddRenderJob = add"
        )
        jobs = [{"markIn": 0, "markOut": 10}, {"markIn": 20, "markOut": 30}]
        detail = s.do_err("CONNECTION_LOST", [{"op": "batch_render_ranges", "targetDir": s.path("r"), "jobs": jobs}])["errorDetail"]
        assert detail["details"]["queuedJobIds"] == ["job-001"] and detail["details"]["failedOpIndex"] == 0, detail

    with Serval("mock_stale.py", SERVAL_AUDIT_LOG="off") as s:
        s.exec("resolve.stale = True")
        s.fails({"op": "set_clip_color", "target": "V1:0", "color": "Blue"}, "NO_PROJECT", "--dry-run")


def test_a_crash_log_is_only_looked_for_where_resolve_writes_it():
    import resolve_core as core

    with Serval() as s, patch.dict(os.environ, SERVAL_RESOLVE_LOG_DIR=""), patch("sys.platform", "linux"):
        s.write("ResolveDebug.txt", "[CRASH DUMP]\n#TIME Tue Dec 22 10:00:00 2026 - x\n")
        here = os.getcwd()
        os.chdir(s.tmp)
        try:
            assert core.resolve_crash() is None
        finally:
            os.chdir(here)


def test_crash_after_a_command_names_that_command():
    with Serval("mock_crash.py", SERVAL_AUDIT_LOG="off", SERVAL_HANDSHAKE_TIMEOUT="2") as s:
        os.makedirs(s.path("resolve-logs"), exist_ok=True)
        assert s.exec("resolve.crash_soon(); result = 'returned'") == "returned"
        for cmd in ("status", "inspect"):
            detail = s.err("RESOLVE_NOT_RUNNING", cmd)["errorDetail"]
            assert "the previous command `exec`, so that command likely triggered it" in detail["message"], (cmd, detail)
            assert detail["details"]["afterCommand"]["cmd"] == "exec", (cmd, detail)


def test_relative_paths_resolve_against_the_callers_directory():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        folders = [os.path.dirname(s.write(f"{name}/note.txt", name)) for name in ("first", "second")]
        for folder in folders:
            call_from(s, folder, "frame", "--out", "frame.jpg")
            call_from(s, folder, "do", "--ops", '[{"op": "export_timeline", "path": "cut.otio"}]')
            script = "import os\nresult = [open('note.txt').read(), os.getcwd()]"
            note, cwd = call_from(s, folder, "exec", "--code", script)["result"]
            assert note == os.path.basename(folder) and os.path.samefile(cwd, folder), (note, cwd)
            assert sorted(os.listdir(folder)) == ["cut.otio", "frame.jpg", "note.txt"], os.listdir(folder)
        assert s.data("daemon", "status")["requests"] == 7

        cwd_req = {"id": 1, "cmd": "exec", "args": {"code": "import os\nresult = os.getcwd()"}}
        neutral = raw_request(s, cwd_req)["data"]["result"]
        assert neutral == os.path.dirname(neutral), neutral
        for bad in (s.path("gone"), "first", s.path("first/note.txt"), 5):
            detail = raw_request(s, {**cwd_req, "cwd": bad})["errorDetail"]
            assert detail["code"] == "INVALID_PARAMS" and repr(bad) in detail["message"], detail
        assert raw_request(s, {**cwd_req, "cwd": folders[0]})["ok"] is True


def test_relative_socket_and_pid_paths_belong_to_the_starting_directory():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        absolute = dict(s.env)
        s.env.update(SERVAL_SOCKET="rel.sock", SERVAL_PID="rel.pid", SERVAL_MOCK_DVR="mock_dvr.py")
        try:
            call_from(s, s.tmp, "status")
            assert os.path.isfile(s.path("rel.pid"))
            call_from(s, s.tmp, "daemon", "stop")
            assert not os.path.exists(s.path("rel.pid")) and not os.path.exists(s.path("rel.sock"))
        finally:
            s.env.update({**absolute, "SERVAL_SOCKET": s.path("rel.sock"), "SERVAL_PID": s.path("rel.pid")})


def test_script_folders_cannot_replace_the_daemons_own_files():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        folder = os.path.dirname(s.write("mine/jobs.py", ""))
        s.write("mine/read_cmds.py", "")
        s.exec(f"import sys\nsys.path.insert(0, {folder!r})")
        assert s.data("status")["connected"] is True and "sceneCuts" in s.data("jobs")


LAN_ONLY_RESOLVE = """
import runpy
mock = runpy.run_path({mock!r})
def scriptapp(name, address=None):
    return mock["scriptapp"](name) if address == "192.168.64.1" else None
def pinghosts(_):
    return {{"studio": {{"Hosts": "Resolve", "IP": "192.168.64.1", "HostName": "localhost"}}}}
"""
IFCONFIG = """#!/bin/sh
cat <<'END'
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
	inet 10.0.0.5 netmask 0xffffff00 broadcast 10.0.0.255
bridge100: flags=8a63<UP,BROADCAST,SMART,RUNNING,ALLMULTI,SIMPLEX,MULTICAST> mtu 1500
	inet 192.168.64.1 netmask 0xffffff00 broadcast 192.168.64.255
END
"""


def test_resolve_is_found_on_a_lan_address_of_this_mac():
    if sys.platform != "darwin":
        return
    with Serval(SERVAL_AUDIT_LOG="off", SERVAL_MOCK_DVR="") as s:
        s.write("lib/DaVinciResolveScript.py", LAN_ONLY_RESOLVE.format(mock=s.path("mock_dvr.py")))
        os.chmod(s.write("bin/ifconfig", IFCONFIG), 0o755)
        s.env.update(PYTHONPATH=s.path("lib"), PATH=s.path("bin") + ":" + os.environ["PATH"])
        assert s.data("status")["connected"] is True


def test_missing_param_fix_is_uniform():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        standard = s.fails({"op": "set_timeline"}, "INVALID_PARAMS")["errorDetail"]["fix"]
        workflow = s.fails({"op": "rename_bin", "path": "Master"}, "INVALID_PARAMS")["errorDetail"]["fix"]
        assert standard == workflow == "Provide parameter 'name'.", (standard, workflow)


def test_missing_scripting_module_points_to_doctor():
    import serval_server

    with patch.dict(sys.modules, {"DaVinciResolveScript": None}), patch.dict(os.environ), patch.object(sys, "path", list(sys.path)):
        try:
            serval_server.ResolveSession()._load_dvr()
            raise AssertionError("expected a ServalError")
        except serval_server.ServalError as exc:
            assert exc.code == "SCRIPTING_MODULE_MISSING" and "serval doctor" in exc.fix, exc.to_dict()


def test_append_clips_rejects_ambiguous_media_name():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        uid = s.exec(
            "root = project.GetMediaPool().GetRootFolder()\n"
            "clip = [c for c in root.GetClipList() if c.GetName() == 'A001_RAW.MOV'][0]\n"
            "root._clips.append(type(clip)('dup-a001', 'A001_RAW.MOV', '/media/other/A001_RAW.MOV'))\n"
            "result = clip.GetUniqueId()"
        )
        err = s.fails({"op": "append_clips", "clips": ["A001_RAW.MOV"]}, "AMBIGUOUS_TARGET")
        assert "details.ids" in err["error"] and "mediaPath" not in err["error"], err
        assert err["errorDetail"]["details"] == {"ids": [uid, "dup-a001"]}, err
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
        res = s.do_err("CONNECTION_LOST", [
            {"op": "set_timecode", "tc": "01:00:01:00"},
            {"op": "set_clip_color", "target": "V1:0", "color": "Blue"},
        ])
        assert res["errorDetail"]["retryable"] is False and res["errorDetail"]["details"]["failedOpIndex"] == 1, res

        res = s.do_err("CONNECTION_LOST", [{"op": "set_clip_color", "target": "all", "color": "Blue"}])
        assert res["errorDetail"]["details"]["failedOpIndex"] == 0, res

        s.do_err("CONNECTION_LOST", [{"op": "add_take_conform", "mappings": [{"target": "V1:0", "newMediaName": "A001_RAW.MOV"}]}])

        before = s.exec("result = type(project.GetCurrentTimeline()).enum_calls")
        s.err("CONNECTION_LOST", "inspect")
        assert s.exec("result = type(project.GetCurrentTimeline()).enum_calls") == before + 2

        s.exec("def gone(self, *a):\n    raise RuntimeError('remote handle gone')\ntype(resolve).OpenPage = gone\nresult = True")
        res = s.do_err("CONNECTION_LOST", [{"op": "set_timecode", "tc": "01:00:02:00", "requirePage": "color"}])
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
        ok = s.op({"op": "set_clip_color", "target": {"trackType": "video", "trackIndex": "1"}, "color": "Blue"}, expect_ok=False)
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
        out = s.data("exec", "--code", "import sys\nprint('before')\nsys.stdout.close()\nprint('after')\nresult = 1")
        assert out["output"] == "before\nafter\n", out
        assert s.exec("import sys\nresult = sys.stdout.closed") is False

    with Serval("mock_baseexc.py", SERVAL_HANDSHAKE_TIMEOUT="2") as s:
        res, ms = s.timed("status")
        assert res["ok"] is False and res["errorDetail"]["code"] == "RESOLVE_NOT_RUNNING", res
        assert res["errorDetail"]["details"]["lastError"].startswith("KeyboardInterrupt"), res
        assert ms < 1500, ms

        s.write("resolve-logs/ResolveDebug.txt", "UI | INFO | ok\n\n==========[CRASH DUMP]==========\n#TIME Tue Dec 15 00:01:04 2026 - Uptime 00:00:23 (hh:mm:ss)\nSignal Number = 11\n")
        crashed = s.err("RESOLVE_NOT_RUNNING", "status")["errorDetail"]
        assert crashed["message"] == "DaVinci Resolve crashed (Tue Dec 15 00:01:04 2026) and is not running.", crashed
        assert "serval launch" in crashed["fix"] and "External scripting" not in crashed["fix"], crashed
        assert crashed["details"]["crashLog"] == os.path.join(s.path("resolve-logs"), "ResolveDebug.txt"), crashed


def test_exec_captures_output_from_threads_and_before_a_timeout():
    with Serval() as s:
        out = s.data("exec", "--code", "import threading\nt = threading.Thread(target=print, args=('from thread',))\nt.start()\nt.join()\nprint('main')")
        assert out["output"] == "from thread\nmain\n", out

        noisy = "import sys, time\nprint('x' * 70000)\nprint('step 1 done')\nprint('careful', file=sys.stderr)\ntime.sleep(3)"
        details = s.err("TIMEOUT", "exec", "--timeout", "1", "--code", noisy)["errorDetail"]["details"]
        assert details["output"].endswith("x\nstep 1 done\n") and len(details["output"]) == 65536, details["output"][-40:]
        assert details["stderr"] == "careful\n", details

        assert s.exec("import sys\nresult = [type(sys.stdout).__name__, sys.stdout.getvalue()]") == ["_Stream", ""]
        leak = "import threading, time\ndef late():\n    time.sleep(1)\n    print('leaked')\nthreading.Thread(target=late).start()"
        s.data("exec", "--code", leak)
        out = s.data("exec", "--code", "import time\ntime.sleep(1.5)\nprint('own')")
        assert out["output"] == "own\n" and "leaked" in s.read(s.env["SERVAL_LOG"]), out

        details = s.do_err("TIMEOUT", [{"op": "exec", "code": "print('in do', flush=True)\nimport time\ntime.sleep(3)", "timeout": 0.5}])["errorDetail"]["details"]
        assert details["output"] == "in do\n" and details["failedOpIndex"] == 0, details


def test_exec_log_handlers_work_in_the_next_exec():
    log = "import logging\nlogging.basicConfig(level=logging.INFO, format='%(message)s')\nlogging.info('run {}')"
    with Serval() as s:
        for run in (1, 2):
            out = s.data("exec", "--code", log.format(run))
            assert out["stderr"] == f"run {run}\n", out


def test_exec_drops_what_a_script_did_to_stdout():
    with Serval() as s:
        wrap = "import sys\nold = sys.stdout.write\nsys.stdout.write = lambda text: old('[job] ' + text)\nprint('a')"
        assert s.data("exec", "--code", wrap)["output"].startswith("[job] a")
        assert s.data("exec", "--code", "print('b')")["output"] == "b\n"
        s.data("exec", "--code", wrap + "\nsys.stdout.write = old")
        assert s.data("exec", "--code", "print('c')")["output"] == "c\n"
        assert s.data("exec", "--code", "import sys\nwith sys.stdout as out:\n    out.write('d')")["output"] == "d"


def test_exec_timeout_works_while_resolve_hangs():
    hang = "import time\ndef hang(self):\n    time.sleep(6)\n    return 'late'\ntype(timeline).GetName = type(project).GetName = hang\ntimeline.GetName()"
    with Serval() as s:
        res, ms = s.timed("exec", "--timeout", "1", "--code", hang)
        assert res["errorDetail"]["code"] == "TIMEOUT" and ms < 4000, (ms, res)
        last = s.audited("exec")[-1]
        assert last["timedOut"] is True and (last["project"], last["timeline"]) == ("Conform_Test_Project", "Main Cut"), last
        assert s.exec("result = timeline.GetName()") == "Main Cut"

        t0 = time.perf_counter()
        s.do_err("TIMEOUT", [{"op": "exec", "code": hang, "timeout": 1}])
        assert time.perf_counter() - t0 < 4, "the batch audit entry must not wait for Resolve"
        last = s.audited("do")[-1]
        assert (last["aborted"], last["project"], last["timeline"]) == ("TIMEOUT", "Conform_Test_Project", "Main Cut"), last


def test_exec_timeout_range():
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        assert s.data("exec", "--timeout", "0.5", "--code", "result = 1")["result"] == 1
        for bad in ("0", "301"):
            assert "0.5 to 300" in s.err("INVALID_PARAMS", "exec", "--timeout", bad, "--code", "result = 1")["error"]
        for bad in (0.4, 900, "30", True, [30]):
            for flags in ((), ("--dry-run",)):
                assert "0.5 to 300" in s.fails({"op": "exec", "code": "result = 1", "timeout": bad}, "INVALID_PARAMS", *flags)["error"]
        for good in (0.5, 300, None):
            assert s.op({"op": "exec", "code": "result = 1", "timeout": good}) == {"result": 1}


def test_exec_results_nested_too_deeply_fall_back_to_repr():
    nest = "v = 1\nfor _ in range(%d):\n    v = [v]\nresult = v"
    with Serval(SERVAL_AUDIT_LOG="off") as s:
        assert s.exec(nest % 90) == json.loads("[" * 90 + "1" + "]" * 90)
        assert s.exec(nest % 130) == "[" * 130 + "1" + "]" * 130
        assert s.op({"op": "exec", "code": nest % 130}) == {"result": "[" * 130 + "1" + "]" * 130}
        assert s.exec(nest % 200000) == "<unprintable list>"
        assert s.exec("result = {(1, 2): 3}") == "{(1, 2): 3}"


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

        res = s.do_err("CONNECTION_LOST", [
            {"op": "set_timeline", "name": "Main Cut"},
            {"op": "set_clip_color", "target": "V1:0", "color": "Orange"},
            {"op": "exec", "code": "def drop(r=resolve):\n    del r.GetProjectManager\nresolve.GetProjectManager = drop\nresult = 'drop'"},
            {"op": "set_clip_color", "target": "V1:2", "color": "Red"},
        ])
        det = res["errorDetail"]["details"]
        assert det["failedOpIndex"] == 3 and len(det["partialResults"]) == 3, det
        last = s.audited_batches()[-1]
        assert last["aborted"] == "CONNECTION_LOST" and last["executed"] == 3, last
        assert last["ops"][:3] == ["set_timeline", "set_clip_color", "exec"], last

        res = s.do_err("TIMEOUT", [
            {"op": "set_timecode", "tc": "03:00:00:00"},
            {"op": "exec", "timeout": 0.5, "code": "import time; time.sleep(3)"},
        ])
        assert res["errorDetail"]["retryable"] is False and "inspect" in res["errorDetail"]["fix"], res
        assert res["errorDetail"]["details"]["failedOpIndex"] == 1, res
        last = s.audited_batches()[-1]
        assert last["aborted"] == "TIMEOUT" and last["executed"] == 1, last

        res = s.err("TIMEOUT", "exec", "--timeout", "1", "--code", "import time; time.sleep(3)")
        assert res["errorDetail"]["retryable"] is False, res

    with Serval() as s:
        blocker = s.write("not_a_dir", "x")
        s.env["SERVAL_AUDIT_LOG"] = os.path.join(blocker, "audit.jsonl")
        res = s.do([{"op": "set_clip_color", "target": "V1:0", "color": "Blue"}])
        assert res["ok"] and res["data"].get("auditError"), res
        ex = s.data("exec", "--code", "result = 1")
        assert ex.get("auditError"), ex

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
        s.do_err("TIMELINE_SWITCH_FAILED", [{"op": "set_clip_color", "target": "V1:0", "color": "Blue"}], "--snapshot")
        last = s.audited_batches()[-1]
        assert last["aborted"] == "TIMELINE_SWITCH_FAILED" and last["executed"] == 0, last
        assert last["snapshot"].startswith("Main Cut_serval_snap_"), last


def test_audit_marks_ops_that_were_only_previewed():
    with Serval() as s:
        blue = {"op": "set_clip_color", "target": "V1:0", "color": "Blue"}
        s.do([blue, {**blue, "dryRun": True}])
        assert s.audited_batches()[-1]["dryRun"] == [1]
        s.do([blue])
        assert "dryRun" not in s.audited_batches()[-1]
        s.do([blue, {"op": "delete_clips", "target": "V9:9", "dryRun": True}])
        assert s.audited_batches()[-1]["dryRun"] == [1] and s.audited_batches()[-1]["failed"] == 1


def test_aborted_batches_name_their_snapshots():
    both = [{"op": "set_timeline", "name": "Main Cut"}, {"op": "set_timeline", "name": "Secondary Cut"}]
    second_fails = "cls = type(timeline)\nreal = cls.DuplicateTimeline\ncalls = []\ndef dup(self, name):\n    calls.append(name)\n    return real(self, name) if len(calls) == 1 else %s\ncls.DuplicateTimeline = dup"
    for outcome, code in (("None", "SNAPSHOT_FAILED"), ("1 / 0", "CONNECTION_LOST")):
        with Serval() as s:
            s.exec(second_fails % outcome)
            names = s.do_err(code, both, "--snapshot")["errorDetail"]["details"]["snapshots"]
            assert len(names) == 1 and names[0].startswith("Main Cut_serval_snap_"), names
            assert s.exec("result = timeline.GetName()") == "Main Cut"
            assert s.audited("do")[-1]["snapshots"] == names

    with Serval() as s:
        batch = [*both, {"op": "exec", "code": "import time\ntime.sleep(3)", "timeout": 0.5}]
        names = s.do_err("TIMEOUT", batch, "--snapshot")["errorDetail"]["details"]["snapshots"]
        assert [n.split("_serval_snap_")[0] for n in names] == ["Main Cut", "Secondary Cut"], names
        last = s.audited("do")[-1]
        assert last["snapshots"] == names and last["snapshot"] == names[0], last


def test_snapshot_accepts_timelines_the_batch_creates():
    marker = {"op": "add_marker", "timeline": "Copy A", "frame": 5}
    for create in (
        {"op": "duplicate_timeline", "name": "Copy A"},
        {"op": "create_timeline", "name": "Copy A"},
        {"op": "exec", "code": "timeline.DuplicateTimeline('Copy A')"},
    ):
        with Serval(SERVAL_AUDIT_LOG="off") as s:
            res = s.do([create, marker], "--snapshot")
            assert res["ok"] and res["data"]["failed"] == 0, (create, res)
            assert res["data"]["snapshot"].startswith("Main Cut_serval_snap_"), res
            s.do_err("TIMELINE_NOT_FOUND", [{"op": "duplicate_timeline", "name": "Copy B"}, {**marker, "timeline": "Copy C"}], "--snapshot")


def test_audit_log_path_applies_to_each_call():
    with Serval() as s:
        blue = {"op": "set_clip_color", "target": "V1:0", "color": "Blue"}
        s.op(blue)
        first = s.audited("do")
        s.env["SERVAL_AUDIT_LOG"] = s.path("other.jsonl")
        s.op({"op": "exec", "code": "result = 1"})
        s.exec("result = 1")
        assert len(s.audited("do")) == 1 and len(s.audited("exec")) == 2
        other = s.read(s.path("other.jsonl"))
        s.env["SERVAL_AUDIT_LOG"] = "off"
        s.op(blue)
        s.exec("result = 1")
        old_cli = raw_request(s, {"id": 1, "cmd": "do", "args": {"ops": [blue]}})
        assert old_cli["ok"] is True and "older than its daemon" in old_cli["data"]["auditError"], old_cli
        assert s.read(s.path("other.jsonl")) == other
        s.env["SERVAL_AUDIT_LOG"] = s.path("audit.jsonl")
        assert s.audited("do") == first and s.audited("exec") == []
        for bad in (5, "", "audit.jsonl"):
            bad_path = raw_request(s, {"id": 1, "cmd": "do", "args": {"ops": [blue], "auditLog": bad}})
            assert bad_path["errorDetail"]["code"] == "INVALID_PARAMS" and "auditLog" in bad_path["error"], bad_path


def test_audit_rotation():
    import audit_log

    with Serval() as s:
        audit_path = s.env["SERVAL_AUDIT_LOG"]
        for tag in ("FIRST", "SECOND"):
            s.write("audit.jsonl", tag + "\n" + "x" * audit_log.AUDIT_ROTATE_BYTES + "\n")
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

        s = {"auditLog": rot_path}
        with patch("os.replace", side_effect=flaky_replace):
            for i in range(3):
                err = audit_log.append_audit_log(s, {"cmd": "do", "i": i})
                assert err and "in use" in err, err
                assert archive_state() == archives, archive_state()
            with open(rot_path) as fh:
                assert [json.loads(l)["i"] for l in fh.read().splitlines()[1:]] == [0, 1, 2]
            fail["src"] = f"{rot_path}.2"
            err = audit_log.append_audit_log(s, {"cmd": "do", "i": 3})
            assert err and "in use" in err, err
            fail["src"] = None
            assert audit_log.append_audit_log(s, {"cmd": "do", "i": 4}) is None
            st = archive_state()
            assert st[1].startswith("LIVE") and [st[n] for n in range(2, 6)] == ["ARCHIVE1", "ARCHIVE2", "ARCHIVE3", "ARCHIVE4"], st


def test_inspect_edit_tracks_and_range():
    with Serval() as s:
        s.do([
            {"op": "add_marker", "target": "V1:0", "frame": 12, "color": "Red", "name": "Sync"},
            {"op": "set_fades", "target": "V1:0", "fadeIn": 6},
        ])
        s.exec("timeline.GetItemListInTrack('video', 1)[0]._flags = ['Blue']")
        tl = s.data("inspect", "--edit", "--tracks", "v1,A1", "--range", "86500..01:00:05:00")["timeline"]
        assert [d["track"] for d in tl["trackDetails"]["video"]] == ["V1"] and tl["trackDetails"]["audio"][0]["track"] == "A1"
        assert tl["tracks"] == {"video": 3, "audio": 1, "subtitle": 0} and tl["totalClips"] == 7
        assert [c["id"] for c in tl["clips"]] == ["v1-0", "tr-0", "v1-1", "a1-0"], [c["id"] for c in tl["clips"]]
        v10, tr, v11, a10 = tl["clips"]
        assert v10["src"] == [24, 144] and v10["fadeIn"] == 6 and v10["flags"] == ["Blue"], v10
        assert v10["markers"] == [{"frame": 12, "color": "Red", "name": "Sync", "duration": 1}], v10
        assert "speed" not in v10 and "fadeOut" not in v10
        assert "src" not in tr and v11["speed"] == 150.0 and "markers" not in v11 and "flags" not in v11, (tr, v11)
        assert set(a10) - set(v10) == set() and "speed" not in a10

        plain = s.data("inspect", "--range", "..86519")["timeline"]["clips"]
        assert {c["id"] for c in plain} == {"v1-0", "tr-0", "v2-0", "v3-50p", "a1-0"} and "src" not in plain[0], plain

        for args, code in (
            (("--tracks", "V9"), "TARGET_NOT_FOUND"),
            (("--tracks", "X1"), "INVALID_PARAMS"),
            (("--range", "86520"), "INVALID_PARAMS"),
            (("--range", "01:00:99:00..01:02:00:00"), "INVALID_PARAMS"),
            (("--range", "86600..86500"), "INVALID_PARAMS"),
        ):
            s.err(code, "inspect", *args)


def test_inspect_include_transcript_and_get_transcription():
    with Serval() as s:
        s.exec("""
def whole_only(self, k=None):
    if k is not None:
        raise RuntimeError('single-key GetClipProperty is forbidden')
    return dict(self._props)
type(mp.GetRootFolder().GetClipList()[0]).GetClipProperty = whole_only
""")
        tl = s.data("inspect", "--include-transcript", "--all-clips")["timeline"]
        by_id = {c["id"]: c for c in tl["clips"]}
        assert "src" not in by_id["v1-0"], by_id["v1-0"]
        assert by_id["v1-0"]["transcript"] == [
            [86412, "Hello world", "Speaker 1"],
            [86472, "Second line"],
        ], by_id["v1-0"]
        assert by_id["a1-0"]["transcript"] == [
            [86400, "Before Hello world", "Speaker 1"],
            [86486, "Second line"],
        ], by_id["a1-0"]
        for no_tr_id in ("tr-0", "v1-gen", "v2-0", "v1-1"):
            assert "transcript" not in by_id[no_tr_id], (no_tr_id, by_id[no_tr_id])
        assert s.exec("result = len(project._mpis['proxy'].transcription_calls)") == 1

        ranged = s.data("inspect", "--transcript", "--tracks", "V1", "--range", "86420..86460")["timeline"]["clips"]
        assert ranged[0]["transcript"] == [[86412, "Hello world", "Speaker 1"]], ranged[0]
        windowed = s.data("inspect", "--include-transcript", "--tracks", "V1", "--window", "1")["timeline"]["clips"]
        assert windowed[0]["transcript"] == [[86424, "world", "Speaker 1"]], windowed[0]

        s.exec("""
raw = project._mpis['raw']
raw._props['FPS'] = '29.97 DF'
raw._props['Start TC'] = '01:00:00;00'
raw._transcription = {
    'language': 'en',
    'segments': [{
        'start': '01:01:00;02',
        'end': '01:01:01;02',
        'speaker': 'Host',
        'words': [
            {'start': '01:01:00;02', 'end': '01:01:00;17', 'text': 'Drop'},
            {'start': '01:01:00;17', 'end': '01:01:01;02', 'text': 'frame'},
        ],
    }],
}
frz = timeline.GetItemListInTrack('video', 2)[2]
frz._src_start = 1780
frz._src_end = 1880
""")
        df_clips = {c["id"]: c for c in s.data("inspect", "--include-transcript", "--tracks", "V2")["timeline"]["clips"]}
        assert df_clips["v2-frz"]["transcript"] == [[86910, "Drop frame", "Host"]], df_clips["v2-frz"]

        prev = s.op({"op": "get_transcription", "target": "V1:0"}, "--dry-run")
        assert prev["wouldAffectCount"] == 1 and prev["targets"] == [{"id": "mpi-proxy-0001", "name": "A001_PROXY.mov"}], prev
        got = s.op({"op": "get_transcription", "target": "V1:0"})
        assert len(got["items"]) == 1 and got["items"][0]["id"] == "mpi-proxy-0001"
        assert got["items"][0]["transcription"]["language"] == "en"
        assert s.exec("result = project._mpis['proxy'].transcription_calls[-1]") is False

        nested = s.op({"op": "get_transcription", "media": ["A001_PROXY.mov"], "useNestedClipTranscription": True})
        assert nested["items"][0]["name"] == "A001_PROXY.mov"
        assert s.exec("result = project._mpis['proxy'].transcription_calls[-1]") is True

        for bad_spec in (
            {"op": "get_transcription", "media": ["A001_PROXY.mov"], "target": "V1:0"},
            {"op": "get_transcription", "media": ["A001_PROXY.mov"], "useNestedClipTranscription": "true"},
            {"op": "get_transcription", "media": ["A001_PROXY.mov"], "useNestedClipTranscription": 1},
        ):
            for extra in (["--dry-run"], []):
                s.fails(bad_spec, "INVALID_PARAMS", *extra)

        s.exec("type(project._mpis['proxy']).GetTranscription = None")
        safe_tl = s.data("inspect", "--include-transcript", "--tracks", "V1")["timeline"]
        assert "transcript" not in safe_tl["clips"][0]
        s.fails({"op": "get_transcription", "target": "V1:0"}, "UNSUPPORTED_API")


def test_once_answers_without_a_daemon():
    def once(request, **env):
        streams = {"input": json.dumps(request) + "\n", "capture_output": True, "encoding": "utf-8"}
        p = subprocess.run([sys.executable, DAEMON, "--once"], env={**os.environ, **env}, **streams)
        assert p.returncode == 0 and p.stdout.count("\n") == 1 and not p.stderr, p
        return json.loads(p.stdout)

    with tempfile.TemporaryDirectory() as tmp:
        log = os.path.join(tmp, "audit.jsonl")
        with open(log, "wb") as fh:
            fh.write(b'{"n": 1}\n{"n": 2}\n')
        env = {"SERVAL_SOCKET": os.path.join(tmp, "s"), "SERVAL_PID": os.path.join(tmp, "p")}
        for path, expected in (
            (log, {"enabled": True, "path": log, "count": 1, "entries": [{"n": 2}]}),
            (None, {"enabled": False, "count": 0, "entries": []}),
        ):
            assert once({"cmd": "history", "args": {"limit": 1, "auditLog": path}}, **env)["data"] == expected
        for request, code in (({"cmd": "status"}, "UNKNOWN_COMMAND"), ([], "INVALID_JSON")):
            assert once(request, **env)["errorDetail"]["code"] == code
        assert os.listdir(tmp) == ["audit.jsonl"], "--once must not leave a socket, lock or PID file"


def test_history_spans_archives_and_skips_broken_lines():
    import audit_log

    def history(limit):
        res = audit_log.history({"auditLog": log, "limit": limit})
        assert res["count"] == len(res["entries"])
        return [entry["n"] for entry in res["entries"]], res.get("skippedMalformed", 0)

    with tempfile.TemporaryDirectory() as tmp:
        log = os.path.join(tmp, "audit.jsonl")
        broken = b'not json\n[1]\n{"n":NaN}\n{"clip":"\xe7\x89\n'
        files = {"": b'{"n":9}\r\n\n', ".rotating": b'{"n":7}\n{"n":8}', ".1": b'{"n":5}\n' + broken + b'{"n":6}\n',
                 ".3": b'{"n":1}\n{"n":2}\n', ".6": b'{"n":0}\n'}
        for suffix, content in files.items():
            with open(log + suffix, "wb") as fh:
                fh.write(content)
        assert history(0) == ([], 0) and history(1) == ([9], 0) and history(3) == ([7, 8, 9], 0)
        assert history(4) == ([6, 7, 8, 9], 4) and history(100) == ([1, 2, 5, 6, 7, 8, 9], 4)
        with open(log, "wb") as fh:
            fh.writelines(b'{"n":%d,"pad":"%s"}\n' % (n, b"x" * 100000) for n in range(30))
        assert history(2) == ([28, 29], 0) and history(30) == (list(range(30)), 0)
