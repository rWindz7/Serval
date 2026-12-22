from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap

from serval_harness import BIN, ROOT, run_cli, raw_socket_send, Serval


def test_exec_stderr_and_sys_exit_isolation():
    with Serval() as s:
        ex = s.data("exec", "--code", "import sys; print('out_ok'); print('err_ok', file=sys.stderr); result = 42")
        assert ex["output"].strip() == "out_ok" and ex["stderr"].strip() == "err_ok" and ex["result"] == 42
        pid = s.pid
        s.err("EXEC_ERROR", "exec", "--code", "import sys; sys.exit(1)")
        assert s.pid == pid, "sys.exit() inside exec must not kill the daemon"


def test_socket_hardening():
    with Serval() as s:
        s.call("status")
        pid = s.pid
        raw_socket_send(s.env["SERVAL_SOCKET"], b"", expect_reply=False)
        raw_socket_send(s.env["SERVAL_SOCKET"], b'{"id":1,"cmd":"shutdown","args":{}}', expect_reply=False)
        if sys.platform == "win32":
            unauth = json.loads(raw_socket_send(s.env["SERVAL_SOCKET"], b'{"id":1,"cmd":"ping","args":{}}\n').decode("utf-8"))
            assert unauth["ok"] is False and unauth["errorDetail"]["code"] == "UNAUTHORIZED", unauth
        big_payload = b'{"id":1,"cmd":"ping","args":{"pad":"' + (b"x" * (8 * 1024 * 1024 + 128)) + b'"}}\n'
        big = json.loads(raw_socket_send(s.env["SERVAL_SOCKET"], big_payload).decode("utf-8"))
        assert big["ok"] is False and big["errorDetail"]["code"] == "PAYLOAD_TOO_LARGE", big
        s.exec("type(project._mpis['proxy']).GetTranscription = lambda self: {1, 2}")
        res = s.do_err("SERIALIZATION_ERROR", [{"op": "get_transcription", "media": ["A001_PROXY.mov"]}])
        assert res["errorDetail"]["retryable"] is False and "not JSON serializable" in res["error"], res
        assert s.pid == pid, "EOF, a cut-off request, oversize and unserializable replies must not stop the daemon"


def test_lone_surrogates_do_not_discard_the_reply():
    with Serval() as s:
        assert s.data("exec", "--code", r"print('a\ud83d'); result = 'b\ud83d'") == {"output": "a?\n", "result": "b?"}
        assert "ValueError: c?" in s.err("EXEC_ERROR", "exec", "--code", r"raise ValueError('c\ud83d')")["error"]
        res = s.data("do", "--ops", r'[{"op":"create_timeline","name":"Cut \ud83d"}]')
        assert res["results"][0]["result"] == {"timeline": "Cut ?"} and "auditError" not in res, res
        assert s.audited_batches()[-1]["timeline"] == "Cut ?"


def test_inspect_track_ops_and_diff():
    with Serval() as s:
        tl_ir = s.data("inspect", "--all-clips", "--rich")["timeline"]
        assert tl_ir["clipsTruncated"] is False and len(tl_ir["clips"]) == tl_ir["totalClips"]
        assert "trackDetails" in tl_ir and tl_ir["trackDetails"]["audio"][0]["subType"] == "mono"
        first_non_tr = next(c for c in tl_ir["clips"] if c["type"] != "transition")
        assert "mpiType" in first_non_tr and "linkedCount" in first_non_tr
        tr = next(c for c in tl_ir["clips"] if c["type"] == "transition")
        assert (tr["name"], tr["transitionType"], tr["transitionCategory"]) == ("交叉叠化", "Cross Dissolve", "simple"), tr
        added = s.op({"op": "add_transition", "target": "V1:1", "type": tr["transitionType"], "position": "end"})
        assert added["added"] == 1, added
        bad = s.fails({"op": "add_transition", "target": "V1:1", "type": "Cross Fade 0dB"}, "ADD_TRANSITION_FAILED")
        assert "inspect" in bad["errorDetail"]["fix"] and bad["errorDetail"]["details"]["rejected"], bad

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

        td = s.data("inspect")["timeline"]["trackDetails"]
        assert td["video"][0]["name"] == "V01_Main"
        assert td["video"][2]["enabled"] is False
        assert td["video"][1]["locked"] is True
        assert td["audio"][0]["name"] == "A01_DX"

        s.do([{"op": "duplicate_timeline", "name": "Diff_Target_v2"}, {"op": "set_timeline", "name": "Main Cut"}])
        diff = s.data("diff", "--a", "Main Cut", "--b", "Diff_Target_v2", "--frames", "0,24", "--max-dim", "320", "--out-dir", s.path("kept"))
        assert diff["allBitExact"] is True and diff["allIdentical"] is True
        assert s.read(diff["frames"][0]["pathA"]) == "FAKEJPG:0:320:None"
        assert {f["method"] for f in diff["frames"]} == {"byte_compare"}
        assert diff["restoredTimeline"] == "Main Cut"
        assert len(diff["frames"]) == 2


def test_diff_reads_ffmpeg_output_with_undecodable_bytes():
    with Serval() as s:
        script = """import sys
sys.stderr.buffer.write(b"Input 'caf\\x81.jpg'\\nPSNR y:40.1 u:41.2 v:42.3 average:40.5 min:1 max:9\\n")
"""
        if sys.platform == "win32":
            s.write("bin/fake_ffmpeg.py", script)
            s.write("bin/ffmpeg.cmd", f'@"{sys.executable}" "%~dp0fake_ffmpeg.py"\r\n')
        else:
            os.chmod(s.write("bin/ffmpeg", f"#!{sys.executable}\n{script}"), 0o700)
        s.env["PATH"] = s.path("bin") + os.pathsep + s.env["PATH"]
        s.exec("""
def export(offset, opts):
    with open(opts['filePath'], 'wb') as fh:
        fh.write(b'other')
    return {'success': True}
project.GetTimelineByIndex(2).ExportFrame = export
""")
        diff = s.data("diff", "--a", "Main Cut", "--b", "Secondary Cut", "--frames", "0")
        assert diff["frames"][0]["method"] == "ffmpeg_psnr" and diff["minPsnrDb"] == 40.5, diff
        assert diff["allBitExact"] is False and diff["restoredTimeline"] == "Main Cut", diff


def test_inspect_media_marks_a_truncated_folder_list():
    with Serval() as s:
        s.exec("for i in range(39): mp.AddSubFolder(mp.GetRootFolder(), f'Bin {i}')")
        full = s.data("inspect", "--media")
        assert len(full["mediaPool"]) == 40 and "mediaPoolTruncated" not in full
        s.exec("mp.AddSubFolder(mp.GetRootFolder(), 'One more')")
        cut = s.data("inspect", "--media")
        assert len(cut["mediaPool"]) == 40 and cut["mediaPoolTruncated"] is True


def test_frame_thumbs_and_exec_timeout_recycle():
    with Serval() as s:
        frame_out = s.path("preview.jpg")
        s.data("frame", "--out", frame_out, "--offset", "24", "--max-dim", "1280", "--roi", "0.1,0.2,0.5,0.5")
        assert os.path.isfile(frame_out)
        thumbs_out = s.path("sheet.jpg")
        s.data("thumbs", "--out", thumbs_out, "--frames", "0,24,48,72")
        assert os.path.isfile(thumbs_out)

        pid1 = s.pid
        s.do_err("TIMEOUT", [
            {"op": "exec", "timeout": 0.5, "code": "import time; time.sleep(4)"},
            {"op": "save_project"},
        ])
        s.data("status")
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
    with open(os.path.join(ROOT, "Cargo.toml"), encoding="utf-8") as f:
        cargo_version = re.search(r'^version = "([^"]+)"', f.read(), re.M).group(1)
    with open(os.path.join(ROOT, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
        assert json.load(f)["version"] == cargo_version
    for flag in ("--version", "-V"):
        p, _ = run_cli([flag], dict(os.environ))
        assert p.returncode == 0 and p.stdout == f"serval {cargo_version}\n", (p.returncode, p.stdout)


def test_doctor_reports_missing_daemon_script():
    with Serval() as s:
        env = {k: v for k, v in s.env.items() if k != "SERVAL_DAEMON"}
        alone = shutil.copy(BIN, s.tmp)
        p = subprocess.run([alone, "doctor", "--no-probe"], capture_output=True, encoding="utf-8", env=env, timeout=15)
        doc = json.loads(p.stdout)["data"]
        assert doc["daemonScript"] == {"path": None, "exists": False}, doc
        assert sum("serval_daemon.py" in issue for issue in doc["issues"]) == 1, doc


def test_doctor_trusts_the_live_probe_over_the_process_check():
    if sys.platform != "win32":
        with Serval() as s:
            os.chmod(s.write("pgrep", "#!/bin/sh\nexit 1\n"), 0o700)
            s.env["PATH"] = s.tmp + os.pathsep + os.environ["PATH"]
            for flags, reported in (([], 0), (["--no-probe"], 1)):
                doc = s.data("doctor", *flags)
                assert doc["resolveProcessRunning"] is False, doc
                assert sum("does not appear to be running" in issue for issue in doc["issues"]) == reported, doc


def test_help_goes_to_stdout_only_when_asked_for():
    with Serval() as s:
        for args in (["--help"], ["-h"], ["help"], ["--pretty", "--help"]):
            p, _ = run_cli(args, s.env)
            assert p.returncode == 0 and "USAGE:" in p.stdout and not p.stderr, (args, p)
        for args in ([], ["--pretty"]):
            p, _ = run_cli(args, s.env)
            assert p.returncode == 2 and "USAGE:" in p.stderr and not p.stdout, (args, p)


def test_output_that_cannot_be_written():
    with Serval() as s:
        s.write("serval.log", "x" * 200_000)
        for args, code in ((["--help"], 0), (["--version"], 0), (["daemon", "log"], 0), (["bogus"], 1)):
            unread, closed = os.pipe()
            os.close(unread)
            p = subprocess.run([BIN, *args], stdout=closed, stderr=subprocess.PIPE, env=s.env)
            os.close(closed)
            assert p.returncode == code and not p.stderr, (args, p)
        if os.path.exists("/dev/full"):
            with open("/dev/full", "w") as full:
                p = subprocess.run([BIN, "--version"], stdout=full, stderr=subprocess.PIPE, env=s.env)
            assert p.returncode == 1 and b"Cannot write output" in p.stderr, p


def test_non_utf8_argument_is_a_json_error():
    if sys.platform == "win32":
        return
    with Serval() as s:
        p = subprocess.run([BIN, "frame", "--out", b"\xff.jpg"], capture_output=True, env=s.env)
        res = json.loads(p.stdout)
        assert p.returncode == 1 and res["errorDetail"]["code"] == "CLI_ERROR" and "UTF-8" in res["error"], res


def test_source_with_byte_order_mark():
    with Serval() as s:
        ops = "\ufeff" + json.dumps([{"op": "save_project"}])
        assert s.data("do", "--dry-run", "--file", s.write("ops.json", ops))["failed"] == 0
        assert s.data("do", "--dry-run", "--stdin", stdin=ops)["failed"] == 0
        assert s.data("exec", "--file", s.write("script.py", "\ufeffresult = 7"))["result"] == 7


def test_doctor_auto_actions_without_mode_and_launch_timeout():
    if sys.platform != "win32":
        with Serval() as s:
            rel = (
                "Library/Preferences/Blackmagic Design/DaVinci Resolve/"
                if sys.platform == "darwin"
                else ".local/share/DaVinciResolve/configs/"
            )
            s.env["HOME"] = s.tmp
            s.write(rel + "config.dat", "System.Scripting.AutoActions = 2\n")
            doc = s.data("doctor", "--no-probe")
            assert doc["scriptingMode"] is None and doc["scriptingAutoActions"] == "Allow all (2)", doc
            assert any("Allow safe" in w for w in doc["warnings"]), doc
            for mode, label, listed, words in ((0, "None (0)", "issues", "scripting is disabled"), (2, "Network (2)", "warnings", "any host")):
                s.write(rel + "config.dat", f"System.Scripting.Mode = {mode}\n")
                doc = s.data("doctor", "--no-probe")
                assert doc["scriptingMode"] == label and any(words in text for text in doc[listed]), doc

        with Serval() as s:
            for name, outcome in (("pgrep", 0), ("open", 1)):
                os.chmod(s.write(name, f"#!/bin/sh\nexit {outcome}\n"), 0o700)
            s.env["PATH"] = s.tmp + os.pathsep + os.environ["PATH"]
            with open(s.env["SERVAL_MOCK_DVR"], "a", encoding="utf-8") as fh:
                fh.write("\nimport time\ndef scriptapp(name):\n    time.sleep(2)\n    return _INSTANCE\n")
            late = s.call("launch", "--timeout", "1")
            assert late["ok"] is False and late["alreadyRunning"] is True and late["launched"] is False and late["connected"] is False, late
            assert late["errorDetail"]["code"] == "DAEMON_TIMEOUT" and late["error"] == late["errorDetail"]["message"], late


def test_launch_starts_resolve_and_waits_until_it_answers():
    if sys.platform != "darwin":
        return
    with Serval() as s:
        for name, script in (("pgrep", "exit 1"), ("open", f"echo \"$@\" > '{s.path('opened')}'")):
            os.chmod(s.write(name, f"#!/bin/sh\n{script}\n"), 0o700)
        s.env["PATH"] = s.tmp + os.pathsep + os.environ["PATH"]
        with open(s.env["SERVAL_MOCK_DVR"], "a", encoding="utf-8") as fh:
            fh.write("\ncalls = []\ndef scriptapp(name):\n    calls.append(name)\n    return _INSTANCE if len(calls) > 1 else None\n")
        res = s.call("launch", "--timeout", "20")
        assert [res[key] for key in ("ok", "alreadyRunning", "launched", "connected")] == [True, False, True, True], res
        assert s.read(s.path("opened")) == "-a DaVinci Resolve\n"


def test_launch_reports_why_it_could_not_connect():
    if sys.platform == "win32":
        return

    def stub_resolve(s, running):
        for name, script in (("pgrep", f"exit {0 if running else 1}"), ("open", f"touch '{s.path('opened')}'")):
            os.chmod(s.write(name, f"#!/bin/sh\n{script}\n"), 0o700)
        s.env["PATH"] = s.tmp + os.pathsep + os.environ["PATH"]

    with Serval("mock_baseexc.py", SERVAL_HANDSHAKE_TIMEOUT="0.2") as s:
        stub_resolve(s, running=True)
        res = s.err("RESOLVE_NOT_RUNNING", "launch", "--timeout", "2")
        assert res["alreadyRunning"] is True and res["connected"] is False and res["errorDetail"]["fix"], res

    with Serval() as s:
        stub_resolve(s, running=True)
        s.env["SERVAL_PYTHON"] = s.path("no-python")
        res = s.err("DAEMON_SPAWN_FAILED", "launch", "--timeout", "20")
        assert res["alreadyRunning"] is True and res["ms"] < 10_000, res

    with Serval() as s:
        stub_resolve(s, running=False)
        res = s.err("CLI_ERROR", "launch", "--timeout", str(2**64 - 1))
        assert "--timeout" in res["error"] and not os.path.exists(s.path("opened")), res
