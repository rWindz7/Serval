from __future__ import annotations

import json
import os
import re
import statistics
import sys
import tempfile
import textwrap

from serval_harness import run_cli, raw_socket_send, Serval


def test_exec_stderr_and_sys_exit_isolation():
    with Serval() as s:
        ex = s.call("exec", "--code", "import sys; print('out_ok'); print('err_ok', file=sys.stderr); result = 42")
        assert ex["ok"] and ex["data"]["output"].strip() == "out_ok" and ex["data"]["stderr"].strip() == "err_ok" and ex["data"]["result"] == 42
        pid = s.pid
        res = s.call("exec", "--code", "import sys; sys.exit(1)")
        assert res["ok"] is False and res["errorDetail"]["code"] == "EXEC_ERROR", res
        assert s.pid == pid, "sys.exit() inside exec must not kill the daemon"


def test_socket_hardening():
    with Serval() as s:
        s.call("status")
        pid = s.pid
        raw_socket_send(s.env["SERVAL_SOCKET"], b"", expect_reply=False)
        if sys.platform == "win32":
            unauth = json.loads(raw_socket_send(s.env["SERVAL_SOCKET"], b'{"id":1,"cmd":"ping","args":{}}\n').decode("utf-8"))
            assert unauth["ok"] is False and unauth["errorDetail"]["code"] == "UNAUTHORIZED", unauth
        big_payload = b'{"id":1,"cmd":"ping","args":{"pad":"' + (b"x" * (8 * 1024 * 1024 + 128)) + b'"}}\n'
        big = json.loads(raw_socket_send(s.env["SERVAL_SOCKET"], big_payload).decode("utf-8"))
        assert big["ok"] is False and big["errorDetail"]["code"] == "PAYLOAD_TOO_LARGE", big
        res = s.call("exec", "--code", r"result = '\ud800'")
        assert res["ok"] is False and res["errorDetail"]["code"] == "SERIALIZATION_ERROR", res
        assert res["errorDetail"]["retryable"] is False and "surrogates not allowed" in res["error"], res
        assert s.pid == pid, "EOF, oversize and unserializable replies must not crash the daemon"


def test_inspect_track_ops_and_diff():
    with Serval() as s:
        ir = s.call("inspect", "--all-clips", "--rich")
        assert ir["ok"], ir
        tl_ir = ir["data"]["timeline"]
        assert tl_ir["clipsTruncated"] is False and len(tl_ir["clips"]) == tl_ir["totalClips"]
        assert "trackDetails" in tl_ir and tl_ir["trackDetails"]["audio"][0]["subType"] == "mono"
        first_non_tr = next(c for c in tl_ir["clips"] if c["type"] != "transition")
        assert "mpiType" in first_non_tr and "linkedCount" in first_non_tr

        tr_ops = s.do([
            {"op": "set_track_name", "tracks": [
                {"trackType": "video", "trackIndex": 1, "name": "V01_Main"},
                {"trackType": "audio", "trackIndex": 1, "name": "A01_DX"},
            ]},
            {"op": "set_track_enabled", "trackType": "video", "trackIndex": 3, "enabled": False},
            {"op": "set_track_locked", "trackType": "video", "trackIndex": 2, "locked": True},
            {"op": "move_items", "target": {"ids": ["v1-0", "v1-1"]}, "trackIndex": 2},
            {"op": "set_clip_color", "mapping": {"v1-0": "Blue", "v1-gen": "Beige"}},
        ])
        assert tr_ops["ok"] and tr_ops["data"]["failed"] == 0, tr_ops
        results = [r["result"] for r in tr_ops["data"]["results"]]
        assert results[0]["updated"] == 2
        assert results[3]["moveLinkedItems"] is False
        assert results[4]["updated"] == 1 and results[4]["skippedGenerators"] == 1

        td = s.call("inspect")["data"]["timeline"]["trackDetails"]
        assert td["video"][0]["name"] == "V01_Main"
        assert td["video"][2]["enabled"] is False
        assert td["video"][1]["locked"] is True
        assert td["audio"][0]["name"] == "A01_DX"

        s.do([{"op": "duplicate_timeline", "name": "Diff_Target_v2"}, {"op": "set_timeline", "name": "Main Cut"}])
        diff = s.call("diff", "--a", "Main Cut", "--b", "Diff_Target_v2", "--frames", "0,24", "--max-dim", "640")
        assert diff["ok"], diff
        assert diff["data"]["allBitExact"] is True and diff["data"]["allIdentical"] is True
        assert diff["data"]["restoredTimeline"] == "Main Cut"
        assert len(diff["data"]["frames"]) == 2


def test_frame_thumbs_and_exec_timeout_recycle():
    with Serval() as s:
        frame_out = s.path("preview.jpg")
        assert s.call("frame", "--out", frame_out, "--offset", "24", "--max-dim", "1280", "--roi", "0.1,0.2,0.5,0.5")["ok"]
        assert os.path.isfile(frame_out)
        thumbs_out = s.path("sheet.jpg")
        assert s.call("thumbs", "--out", thumbs_out, "--frames", "0,24,48,72")["ok"]
        assert os.path.isfile(thumbs_out)

        latencies = []
        for _ in range(20):
            res, ms = s.timed("status")
            assert res["ok"]
            latencies.append(ms)
        print(f"[BENCH] 20x warm `serval status`: median={statistics.median(latencies):.2f} ms (min={min(latencies):.2f})")

        pid1 = s.pid
        res = s.do([
            {"op": "exec", "timeout": 0.5, "code": "import time; time.sleep(4)"},
            {"op": "save_project"},
        ])
        assert res["ok"] is False and res["errorDetail"]["code"] == "TIMEOUT", res
        assert s.call("status")["ok"]
        pid2 = s.pid
        assert pid2 != pid1, f"Daemon must recycle after exec timeout inside do ({pid1} == {pid2})"
        assert s.exec("result = pm.save_calls") == 0, "save_project ran after the timed-out exec"
        assert run_cli(["daemon", "stop"], s.env)[0].returncode == 0


def test_audit_history_reads_rotated_archives():
    with tempfile.TemporaryDirectory() as d:
        log = os.path.join(d, "audit.jsonl")
        for suffix, seqs in (("", (7, 8)), (".1", (4, 5, 6)), (".2", (1, 2, 3))):
            with open(log + suffix, "w", encoding="utf-8") as fh:
                fh.writelines(json.dumps({"seq": n}) + "\n" for n in seqs)
        env = {**os.environ, "SERVAL_AUDIT_LOG": log}
        p, _ = run_cli(["audit", "--history", "5"], env)
        assert p.returncode == 0, p.stdout + p.stderr
        data = json.loads(p.stdout)["data"]
        assert data["path"] == log and data["count"] == 5, data
        assert [e["seq"] for e in data["entries"]] == [4, 5, 6, 7, 8], data
        p, _ = run_cli(["audit", "--history", "50"], env)
        assert [e["seq"] for e in json.loads(p.stdout)["data"]["entries"]] == list(range(1, 9))


def test_pretty_output():
    def pretty(*args):
        p, _ = run_cli(["--pretty", *args], s.env)
        return p.returncode, re.sub(r'"ms": [0-9.]+', '"ms": 0', p.stdout)

    with Serval() as s:
        assert pretty("status") == (0, textwrap.dedent("""\
            {
              "id": 1,
              "ok": true,
              "ms": 0,
              "data": {
                "connected": true,
                "product": "DaVinci Resolve Studio",
                "version": "21.2.1.0001",
                "page": "edit",
                "library": {
                  "ProjectLibraryType": "PostgreSQL",
                  "ProjectLibraryName": "Studio_Shared_Lib",
                  "IpAddress": "192.0.2.10"
                },
                "project": "Conform_Test_Project",
                "timeline": "Main Cut",
                "timecode": "01:00:02:00",
                "rendering": false
              }
            }
            """))
        assert pretty("do", "--ops", '[{"op":"add_marker","frame":10}]') == (0, textwrap.dedent("""\
            {
              "id": 1,
              "ok": true,
              "ms": 0,
              "data": {
                "dryRun": false,
                "total": 1,
                "executed": 1,
                "failed": 0,
                "results": [
                  {
                    "index": 0,
                    "op": "add_marker",
                    "ok": true,
                    "ms": 0,
                    "result": {
                      "ok": true
                    }
                  }
                ]
              }
            }
            """))
        assert pretty("inspect", "--timeline", "Nope") == (1, textwrap.dedent("""\
            {
              "id": 1,
              "ok": false,
              "ms": 0,
              "error": "Timeline not found: 'Nope'",
              "errorDetail": {
                "code": "TIMELINE_NOT_FOUND",
                "message": "Timeline not found: 'Nope'",
                "retryable": false
              }
            }
            """))
        assert pretty("bogus") == (1, textwrap.dedent("""\
            {
              "ok": false,
              "error": "Unknown command: bogus (run `serval --help`)",
              "errorDetail": {
                "code": "CLI_ERROR",
                "message": "Unknown command: bogus (run `serval --help`)",
                "retryable": false
              }
            }
            """))


def test_version_matches_manifests():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "Cargo.toml"), encoding="utf-8") as f:
        cargo_version = re.search(r'^version = "([^"]+)"', f.read(), re.M).group(1)
    with open(os.path.join(root, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
        assert json.load(f)["version"] == cargo_version
    for flag in ("--version", "-V"):
        p, _ = run_cli([flag], dict(os.environ))
        assert p.returncode == 0 and p.stdout == f"serval {cargo_version}\n", (p.returncode, p.stdout)
