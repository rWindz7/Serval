from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time

from serval_harness import BIN, run_cli, open_raw_conn, raw_socket_send, Serval


def expect_error(s, args, code, retryable, fix_has="", stdin=None):
    res = s.err(code, *args, stdin=stdin)
    ed = res["errorDetail"]
    assert ed["retryable"] is retryable and ed["message"] == res["error"] and fix_has in ed.get("fix", ""), (args[:2], res)


def raw_request(s, req):
    if sys.platform == "win32":
        with open(s.env["SERVAL_SOCKET"], "r", encoding="utf-8") as fh:
            req = {**req, "token": json.load(fh)["token"]}
    return json.loads(raw_socket_send(s.env["SERVAL_SOCKET"], (json.dumps(req) + "\n").encode("utf-8")).decode("utf-8"))


def test_unknown_command_rejected_without_resolve():
    with Serval("mock_baseexc.py", SERVAL_HANDSHAKE_TIMEOUT="2") as s:
        s.err("RESOLVE_NOT_RUNNING", "status")
        resp = raw_request(s, {"id": 1, "cmd": "nope"})
        assert resp["id"] == 1 and resp["ok"] is False and resp["errorDetail"]["code"] == "UNKNOWN_COMMAND", resp


def test_conflicting_dry_run_flags_rejected():
    with Serval() as s:
        color = "result = timeline.GetItemListInTrack('video', 1)[0].GetClipColor()"
        before = s.exec(color)
        spec = {"op": "set_clip_color", "target": "V1:0", "color": "Pink"}
        r0 = s.fails({**spec, "dryRun": False, "dry_run": True}, "INVALID_PARAMS")
        assert "dryRun" in r0["error"] and "dry_run" in r0["error"] and "dryRun" in r0["errorDetail"]["fix"], r0
        assert s.exec(color) == before
        assert s.op({**spec, "dryRun": True, "dry_run": True})["dryRun"] is True
        assert s.op({**spec, "dry_run": True})["repairedParams"] == ["dry_run->dryRun"]
        assert s.exec(color) == before


def test_unexpected_handler_error_is_internal_error():
    with Serval() as s:
        s.exec(
            "def broken(self):\n"
            "    raise RuntimeError('kaboom')\n"
            "type(resolve).GetExtrasPackages = broken"
        )
        res = s.err("INTERNAL_ERROR", "extras")
        assert res["error"] == res["errorDetail"]["message"] == "RuntimeError: kaboom", res
        assert s.data("status")["connected"] is True


def test_param_and_wire_validation():
    with Serval(SERVAL_CONN_TIMEOUT="0.25") as s:
        for spec in (
            {"op": "set_fades", "target": "V1:0", "fadeIn": "abc"},
            {"op": "trim", "target": "V1:0", "start": "abc"},
            {"op": "add_marker", "frame": 10, "duration": "two"},
        ):
            for extra in (["--dry-run"], []):
                s.fails(spec, "INVALID_PARAMS", *extra)

        r0 = s.fails({"op": "set_clip_color", "target": {"ids": ["v1-1", "v1-typo"]}, "color": "Pink"}, "TARGET_NOT_FOUND")
        assert "v1-typo" in r0["error"], r0
        assert s.exec("result = timeline.GetItemListInTrack('video', 1)[2].GetClipColor()") == "Blue"

        s.fails({"op": "set_clip_color", "target": {"ids": []}, "color": "Blue"}, "TARGET_NOT_FOUND")

        for ops_text in (
            '[{"op":"set_speed","target":"V1:0","percentage":1e999}]',
            '[{"op":"trim","target":"V1:0","start":"NaN"}]',
            '[{"op":"add_marker","frame":1e999}]',
        ):
            for extra in (["--dry-run"], []):
                r0 = s.data("do", *extra, "--ops", ops_text)["results"][0]
                assert r0["ok"] is False and r0["errorDetail"]["code"] == "INVALID_PARAMS", (ops_text, extra, r0)

        for raw in (b'{"id":1,"cmd":"ping","args":{"x":NaN}}\n', b'{"id":2,"cmd":"ping","args":{"x":Infinity}}\n'):
            resp = json.loads(raw_socket_send(s.env["SERVAL_SOCKET"], raw).decode("utf-8"))
            assert resp["ok"] is False and resp["errorDetail"]["code"] == "INVALID_JSON", resp

        pid = s.pid
        conn = open_raw_conn(s.env["SERVAL_SOCKET"])
        try:
            t0 = time.perf_counter()
            for b in b'{"id":3,"cmd":"ping","args":{"pad":"xxxxxxxxxxxxxxxxxxxx"}}':
                if select.select([conn], [], [], 0)[0]:
                    break
                try:
                    conn.sendall(bytes([b]))
                except OSError:
                    break
                time.sleep(0.05)
            data = conn.recv(65536)
            elapsed = time.perf_counter() - t0
        finally:
            conn.close()
        resp = json.loads(data.decode("utf-8"))
        assert resp["ok"] is False and resp["errorDetail"]["code"] == "REQUEST_TIMEOUT", resp
        assert resp["errorDetail"]["retryable"] is True and elapsed < 3.0, (elapsed, resp)
        assert s.pid == pid, "a stalled client must not crash the daemon"


def test_bad_selectors_are_invalid_params():
    with Serval() as s:
        for target in (
            "",
            " ",
            {"name": ""},
            {"track": "V1", "name": " "},
            {"ids": 5},
            {"ids": "v1-0"},
            {"track": "V1", "index": "x"},
            {"name": "A001", "index": [0]},
        ):
            for extra in (["--dry-run"], []):
                s.fails({"op": "delete_clips", "target": target}, "INVALID_PARAMS", *extra)
            if isinstance(target, dict):
                s.err("INVALID_PARAMS", "grade", "--target", json.dumps(target))
        assert s.exec("result = timeline.deleted_clips") == []


def test_cli_ipc_error_detail():
    with Serval() as s:
        expect_error(s, ["daemon", "status"], "DAEMON_NOT_RUNNING", True)
        expect_error(s, ["bogus"], "CLI_ERROR", False)
        s.call("status")
        big = s.write("big.json", json.dumps([{"op": "add_marker", "frame": 10, "note": "x" * (9 * 1024 * 1024)}]))
        expect_error(s, ["do", "--dry-run", "--file", big], "PAYLOAD_TOO_LARGE", False)
        expect_error(s, ["exec", "--stdin"], "PAYLOAD_TOO_LARGE", False, stdin="result = 1\n#" + "x" * (9 * 1024 * 1024))
        s.data("daemon", "status")

        started = s.path("busy.started")
        busy = subprocess.Popen(
            [BIN, "exec", "--timeout", "20", "--code", f"import time\nopen({started!r}, 'w').close()\ntime.sleep(8)\nresult = 'done'"],
            env=s.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        deadline = time.monotonic() + 10
        while not os.path.exists(started):
            assert time.monotonic() < deadline, "busy exec never started"
            time.sleep(0.02)
        expect_error(s, ["daemon", "status"], "DAEMON_TIMEOUT", False, "serval inspect")
        busy.communicate()
        expect_error(s, ["exec", "--code", "import os\nos._exit(0)"], "DAEMON_DISCONNECTED", False, "serval inspect")

    with Serval() as s:
        s.env["SERVAL_PYTHON"] = s.path(os.path.join("missing", "python3"))
        expect_error(s, ["status"], "DAEMON_SPAWN_FAILED", False)


def test_api_and_client_side_rejection():
    with Serval() as s:
        s.env["SERVAL_API_DIR"] = s.tmp
        s.write(
            "DaVinciResolveScript.pyi",
            "class TimelineItem:\n"
            "    def SetStart(self, frame: int) -> bool:\n        ...\n"
            "    def ExportFrame(self, offset: int) -> dict:\n        ...\n",
        )
        p, _ = run_cli(["api", "ExportFrame"], s.env)
        assert p.returncode == 0 and "def ExportFrame" in p.stdout, p.stdout
        p, _ = run_cli(["api", "SetStart"], s.env)
        assert p.returncode == 0 and "def SetStart" in p.stdout, p.stdout
        s.write("README.md", "# Guide\n")
        s.write("CHANGELOG.md", "# Changes\n## 1.0\n- one\n")
        for flags in (["--doc", "readme"], ["--changelog"]):
            p, _ = run_cli(["api", *flags, ""], s.env)
            assert p.returncode == 0 and p.stdout, p.stdout
            for extra in (["SetStart"], ["--class", "x"], ["--stub", "all"], ["--limit", "1"]):
                assert "only apply to a stub search" in s.err("CLI_ERROR", "api", *flags, *extra)["error"]
        assert not os.path.exists(s.env["SERVAL_SOCKET"]), "api must not spawn the daemon"

        s.err("CLI_ERROR", "do", "--dry-run", "--stdin", stdin='[]},"cmd":"exec","args":{"code":"result=999"},"_":{"a":0')
        assert not os.path.exists(s.env["SERVAL_SOCKET"]), "Invalid JSON must be rejected before spawning the daemon"

        s.err("INVALID_PARAMS", "fusion", "--target", '{"ids": [')
        assert not os.path.exists(s.env["SERVAL_SOCKET"]), "Invalid --target JSON must be rejected before spawning the daemon"


def test_do_string_target_matches_brace_clip_names_literally():
    with Serval() as s:
        brace_name = '{"track":"V1"}'
        s.op({"op": "rename", "target": "V3:0", "name": brace_name})
        preview = s.op({"op": "rename", "target": brace_name, "name": "updated"}, "--dry-run")
        assert [t["id"] for t in preview["targets"]] == ["v3-50p"], preview

        bad_json_name = "{unclosed"
        s.op({"op": "rename", "target": "V3:0", "name": bad_json_name})
        preview2 = s.op({"op": "rename", "target": bad_json_name, "name": "updated2"}, "--dry-run")
        assert [t["id"] for t in preview2["targets"]] == ["v3-50p"], preview2

        by_cli = s.data("grade", "--target", '{"ids": ["v1-0"]}')
        assert by_cli["id"] == "v1-0", by_cli
