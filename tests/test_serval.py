#!/usr/bin/env python3
"""End-to-end tests for Serval: the real CLI binary talks to a real daemon driving the mock Resolve in tests/mock_resolve.py.

Run all scenarios with `python3 tests/test_serval.py`, or pass name fragments to run a subset.
"""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import textwrap
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "target", "release", "serval.exe" if sys.platform == "win32" else "serval")
DAEMON = os.path.join(ROOT, "daemon", "serval_daemon.py")
sys.path.insert(0, os.path.join(ROOT, "daemon"))


def run_cli(args, env, stdin_text=None):
    t0 = time.perf_counter()
    p = subprocess.run([BIN, *args], input=stdin_text, capture_output=True, text=True, env=env, timeout=15)
    return p, (time.perf_counter() - t0) * 1000.0


def _open_raw_conn(sock_path: str, timeout: float = 5.0) -> socket.socket:
    if sys.platform == "win32":
        with open(sock_path, "r", encoding="utf-8") as fh:
            info = json.load(fh)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(("127.0.0.1", int(info["port"])))
        return s
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(sock_path)
    return s


def raw_socket_send(sock_path: str, payload: bytes, *, expect_reply: bool = True, timeout: float = 5.0) -> bytes:
    s = _open_raw_conn(sock_path, timeout=timeout)
    try:
        if payload:
            s.sendall(payload)
        if not expect_reply:
            return b""
        chunks = []
        while True:
            c = s.recv(65536)
            if not c:
                break
            chunks.append(c)
            if b"\n" in c:
                break
        return b"".join(chunks)
    finally:
        s.close()


class Serval:
    def __init__(self, mock="mock_resolve.py", **env):
        self.tmp = tempfile.mkdtemp(prefix="serval-test-")
        mock_path = self.path("mock_dvr.py")
        shutil.copyfile(os.path.join(ROOT, "tests", mock), mock_path)
        self.env = {
            **os.environ,
            "SERVAL_SOCKET": self.path("serval.sock"),
            "SERVAL_PID": self.path("serval.pid"),
            "SERVAL_LOG": self.path("serval.log"),
            "SERVAL_AUDIT_LOG": self.path("audit.jsonl"),
            "SERVAL_PYTHON": sys.executable,
            "SERVAL_DAEMON": DAEMON,
            "SERVAL_MOCK_DVR": mock_path,
            "SERVAL_TEST_TMP": self.tmp,
            **env,
        }

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        run_cli(["daemon", "stop"], self.env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmp, name)

    def timed(self, *args, stdin=None):
        p, ms = run_cli(list(args), self.env, stdin)
        res = json.loads(p.stdout)
        assert (p.returncode == 0) == res["ok"], (args[:2], p.returncode, res)
        return res, ms

    def call(self, *args, stdin=None):
        return self.timed(*args, stdin=stdin)[0]

    def do(self, ops, *flags):
        return self.call("do", *flags, "--stdin", stdin=json.dumps(ops))

    def op(self, spec, *flags):
        res = self.do([spec], *flags)
        r0 = res["data"]["results"][0]
        assert res["ok"] and r0["ok"], res
        return r0["result"]

    def fails(self, spec, code, *flags):
        res = self.do([spec], *flags)
        r0 = res["data"]["results"][0]
        assert res["data"]["failed"] == 1 and r0["errorDetail"]["code"] == code, (code, res)
        return r0

    def exec(self, code):
        res = self.call("exec", "--code", code)
        assert res["ok"], res
        return res["data"].get("result")

    @property
    def pid(self):
        return self.call("daemon", "status")["data"]["pid"]

    def audited_batches(self):
        with open(self.env["SERVAL_AUDIT_LOG"], encoding="utf-8") as fh:
            return [e for e in map(json.loads, filter(str.strip, fh)) if e["cmd"] == "do"]


def test_op_dispatch_table():
    import ops

    workflow_ops = set(ops._WORKFLOW_HANDLERS)
    standard_ops = set(ops._STANDARD_HANDLERS)
    assert not workflow_ops & standard_ops, f"ops dispatched twice: {sorted(workflow_ops & standard_ops)}"
    known = set(ops.KNOWN_OPS)
    assert len(known) == len(ops.KNOWN_OPS), "KNOWN_OPS has duplicates"
    dispatched = workflow_ops | standard_ops
    assert known - dispatched == set(), f"KNOWN_OPS without handler: {sorted(known - dispatched)}"
    assert dispatched - known == set(), f"handlers missing from KNOWN_OPS: {sorted(dispatched - known)}"


def test_skill_sync_and_tc_math():
    root_skill = os.path.join(ROOT, "SKILL.md")
    pkg_skill = os.path.join(ROOT, "skills", "serval", "SKILL.md")
    assert os.path.isfile(root_skill) and os.path.isfile(pkg_skill)
    assert not os.path.islink(pkg_skill), "skills/serval/SKILL.md must be a regular file, not a symlink (Codex plugin cache validation rejects symlinks)"
    with open(root_skill, "rb") as f1, open(pkg_skill, "rb") as f2:
        assert f1.read() == f2.read(), "SKILL.md and skills/serval/SKILL.md must be byte-identical"

    # Drop-frame `;` TC math in both ops.py and workflows.py
    import ops as ops_mod
    import workflows as wf_mod

    assert ops_mod._tc_to_frames("01:00:00;00", 29.97) == 107892
    assert wf_mod._tc_to_frames("01:00:00;00", 29.97) == 107892
    assert ops_mod._tc_to_frames("00:01:00;02", 29.97) == 1800
    assert wf_mod._tc_to_frames("00:10:00;00", 29.97) == 17982
    assert wf_mod._tc_to_frames("01:00:00;00", 59.94) == 215784
    assert ops_mod._tc_to_frames("01:00:00:00", 29.97) == 108000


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
    import ops as ops_mod

    with Serval() as s:
        audit_path = s.env["SERVAL_AUDIT_LOG"]
        for tag in ("FIRST", "SECOND"):
            with open(audit_path, "w") as fh:
                fh.write(tag + "\n" + "x" * ops_mod.AUDIT_ROTATE_BYTES + "\n")
            s.op({"op": "set_clip_color", "target": "V1:0", "color": "Blue"})
        with open(audit_path + ".1") as fh:
            assert fh.read(6) == "SECOND"
        with open(audit_path + ".2") as fh:
            assert fh.read(5) == "FIRST"

    with tempfile.TemporaryDirectory(prefix="serval-rot-") as tmp:
        rot_path = os.path.join(tmp, "flaky_audit.jsonl")
        archives = {n: f"ARCHIVE{n}" for n in range(1, ops_mod.AUDIT_KEEP_ARCHIVES + 1)}
        for n, body in archives.items():
            with open(f"{rot_path}.{n}", "w") as fh:
                fh.write(body + "\n")
        with open(rot_path, "w") as fh:
            fh.write("LIVE" + "x" * ops_mod.AUDIT_ROTATE_BYTES + "\n")
        real_replace = os.replace
        fail = {"src": rot_path}

        def flaky_replace(src, dst):
            if src == fail["src"]:
                raise PermissionError(13, "in use")
            return real_replace(src, dst)

        def archive_state():
            out = {}
            for n in range(1, ops_mod.AUDIT_KEEP_ARCHIVES + 1):
                with open(f"{rot_path}.{n}") as fh:
                    out[n] = fh.readline().strip()
            return out

        old_env = os.environ.get("SERVAL_AUDIT_LOG")
        os.environ["SERVAL_AUDIT_LOG"] = rot_path
        os.replace = flaky_replace
        try:
            for i in range(3):
                err = ops_mod._append_audit_log({"cmd": "do", "i": i})
                assert err and "in use" in err, err
                assert archive_state() == archives, archive_state()
            with open(rot_path) as fh:
                assert [json.loads(l)["i"] for l in fh.read().splitlines()[1:]] == [0, 1, 2]
            fail["src"] = f"{rot_path}.2"
            err = ops_mod._append_audit_log({"cmd": "do", "i": 3})
            assert err and "in use" in err, err
            fail["src"] = None
            assert ops_mod._append_audit_log({"cmd": "do", "i": 4}) is None
            st = archive_state()
            assert st[1].startswith("LIVE") and [st[n] for n in range(2, 6)] == ["ARCHIVE1", "ARCHIVE2", "ARCHIVE3", "ARCHIVE4"], st
        finally:
            os.replace = real_replace
            if old_env is None:
                os.environ.pop("SERVAL_AUDIT_LOG", None)
            else:
                os.environ["SERVAL_AUDIT_LOG"] = old_env


def test_param_and_wire_validation():
    with Serval(SERVAL_CONN_TIMEOUT="0.25") as s:
        for spec in (
            {"op": "set_fades", "target": "V1:0", "fadeIn": "abc"},
            {"op": "trim", "target": "V1:0", "start": "abc"},
            {"op": "add_marker", "frame": 10, "duration": "two"},
        ):
            for extra in (["--dry-run"], []):
                s.fails(spec, "INVALID_PARAMS", *extra)

        r0 = s.do([{"op": "set_clip_color", "target": {"ids": 5}, "color": "Blue"}])["data"]["results"][0]
        assert r0["ok"] is False and r0["errorDetail"]["code"], r0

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
                r0 = s.call("do", *extra, "--ops", ops_text)["data"]["results"][0]
                assert r0["ok"] is False and r0["errorDetail"]["code"] == "INVALID_PARAMS", (ops_text, extra, r0)

        for raw in (b'{"id":1,"cmd":"ping","args":{"x":NaN}}\n', b'{"id":2,"cmd":"ping","args":{"x":Infinity}}\n'):
            resp = json.loads(raw_socket_send(s.env["SERVAL_SOCKET"], raw).decode("utf-8"))
            assert resp["ok"] is False and resp["errorDetail"]["code"] == "INVALID_JSON", resp

        pid = s.pid
        conn = _open_raw_conn(s.env["SERVAL_SOCKET"])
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


def expect_error(s, args, code, retryable, fix_has="", stdin=None):
    res = s.call(*args, stdin=stdin)
    ed = res["errorDetail"]
    assert res["ok"] is False and ed["code"] == code and ed["retryable"] is retryable, (args[:2], res)
    assert ed["message"] == res["error"] and fix_has in ed.get("fix", ""), (args[:2], res)


def test_cli_ipc_error_detail():
    with Serval() as s:
        expect_error(s, ["daemon", "status"], "DAEMON_NOT_RUNNING", True)
        expect_error(s, ["bogus"], "CLI_ERROR", False)
        s.call("status")
        big = s.path("big.json")
        with open(big, "w") as fh:
            json.dump([{"op": "add_marker", "frame": 10, "note": "x" * (9 * 1024 * 1024)}], fh)
        expect_error(s, ["do", "--dry-run", "--file", big], "PAYLOAD_TOO_LARGE", False)
        expect_error(s, ["exec", "--stdin"], "PAYLOAD_TOO_LARGE", False, stdin="result = 1\n#" + "x" * (9 * 1024 * 1024))
        assert s.call("daemon", "status")["ok"]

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
        p, _ = run_cli(["api", "ExportFrame"], s.env)
        assert p.returncode == 0 and "def ExportFrame" in p.stdout, p.stdout
        p, _ = run_cli(["api", "SetStart"], s.env)
        assert p.returncode == 0 and "def SetStart" in p.stdout, p.stdout
        assert not os.path.exists(s.env["SERVAL_SOCKET"]), "api must not spawn the daemon"

        res = s.call("do", "--dry-run", "--stdin", stdin='[]},"cmd":"exec","args":{"code":"result=999"},"_":{"a":0')
        assert res["ok"] is False, f"Frame injection must be rejected: {res}"
        assert not os.path.exists(s.env["SERVAL_SOCKET"]), "Invalid JSON must be rejected before spawning the daemon"


def test_status_and_conform_audit():
    with Serval() as s:
        st = s.call("status")
        assert st["ok"] and st["data"]["version"] == "21.2.1.0001"
        assert st["data"]["library"]["ProjectLibraryName"] == "Studio_Shared_Lib"

        au = s.call("audit")
        assert au["ok"]
        summary = au["data"]["summary"]
        # V1:0 + A1:0 proxy offline; VFX_Plate.[0001-0050].exr is online; the compound is virtual.
        assert summary["offline"] == 2, f"Expected 2 offline, got {au['data']['offline']}"
        # V1:1 (150%), V2:2 freeze (0%), V2:3 (-50%) are retimed; the still Title_Old.png (0%) is not.
        assert summary["retimed"] == 3, f"Expected 3 retimed (150%, 0%, -50%), got {au['data']['retimed']}"
        assert summary["reversed"] == 1
        assert summary["compounds"] == 2
        assert au["data"]["transitions"] == 1, f"Generator must not be counted as transition: {au['data']['transitions']}"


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
        # 48fps clip on a 24fps timeline with left_offset=12 -> 12 * (48/24) = 24 source frames.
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
        # A004_LATE_RAW starts at 02:00:00:00, after proxy 01:00:00:00 + 24f.
        neg = s.op({"op": "add_take_conform", "mappings": [{"target": "V1:0", "newMediaName": "A004_LATE_RAW.MOV"}]})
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

        rt = s.op({"op": "add_take_conform", "mappings": [{"target": "V1:2", "newMediaName": "A001_RAW.MOV"}]})
        assert rt["failedCount"] == 1 and rt["savedLinkGroups"] == []

        fin = s.op({"op": "finalize_takes", "restoreLinkGroups": c_res1["savedLinkGroups"], "colorAfter": "Green"})
        assert fin["finalized"] == 2 and fin["restoredLinkGroups"] == 1
        vl = s.exec("""
v10 = timeline.GetItemListInTrack('video', 1)[0]
result = {'linked': [x.GetUniqueId() for x in v10.GetLinkedItems()], 'color': v10.GetClipColor(), 'tl': project.GetCurrentTimeline().GetName()}
""")
        assert vl == {"linked": ["a1-0"], "color": "Green", "tl": "Main Cut"}, vl


def test_replace_clip_safe():
    with Serval() as s:
        new_rev = s.path("A002_REV_UPSCALED.mov")
        with open(new_rev, "wb") as fh:
            fh.write(b"upscaled")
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

        # The mock reports FPS=24, Frames=240 for A002_REV.mov; ffprobe is faked to disagree.
        s.exec(f"import workflows\nworkflows._ffprobe_info = lambda p: {{'fps': 60.0, 'nbFrames': 999, 'duration': 16.65}} if p == {new_rev!r} else None")
        s.fails({**rep, "checkFfprobe": True}, "REPLACE_MISMATCH_BLOCKED")

        rl = s.op(rep)
        assert rl["replaced"] == 1 and rl["videoTrackDrifts"] == []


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
        # With no range, Frames=240 reaches the V1 clip at 86400.
        s.fails({
            "op": "batch_append",
            "clips": [{"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86300, "mediaType": 1}],
        }, "TRACK_COLLISION")
        # V1 is empty at 86810, but with mediaType unset the audio lands on a1-comp [86800, 86900].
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
        assert ga["skipped"] == 1 and ga["appended"] == 2 and ga["items"][1]["start"] == ga["items"][0]["end"] == 87148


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

        imp_file = s.path("extra_clip.mov")
        with open(imp_file, "wb") as fh:
            fh.write(b"clip")
        r21 = s.do([
            # Expand-first trim: [86400, 86800] -> [86850, 86950], the new start lies past the old end.
            {"op": "trim", "target": "V2:0", "start": 86850, "end": 86950},
            {"op": "rename_bin", "folderPath": "Master/RAW/Day1", "name": "Day1_Renamed"},
            # v2-comp is a compound, v1-0 is not, and a1-comp is v2-comp's linked partner.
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
        assert dec_r["decomposed"] == 1 and dec_r["failed"] == 0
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


def test_eager_multi_item_ops():
    with Serval() as s:
        eag = s.do([
            {"op": "set_clip_color", "target": {"track": "V1"}, "color": "Orange"},
            {"op": "set_lut", "target": {"track": "V1"}, "nodeIndex": 1, "lutPath": "/tmp/test.cube"},
        ])
        assert eag["ok"] and eag["data"]["failed"] == 0, eag
        # V1 holds v1-0, tr-0 (a transition), v1-1, v1-2 and v1-gen (a generator); the loop must not stop at tr-0.
        col_r = eag["data"]["results"][0]["result"]
        assert col_r["ok"] is False and col_r["count"] == 4 and col_r["applied"] == 3 and col_r["failed"] == 1 and col_r["skippedGenerators"] == 1, col_r
        # tr-0 and v1-gen both return GetNodeGraph() == None.
        lut_r = eag["data"]["results"][1]["result"]
        assert lut_r["ok"] is False and lut_r["count"] == 5 and lut_r["applied"] == 3 and lut_r["failed"] == 2, lut_r
        assert all(f["reason"] == "no_node_graph" for f in lut_r["failedItems"])


def test_color_space_doctor_page_guard_and_audit_log():
    with Serval() as s:
        cs = s.op({
            "op": "set_color_space_batch",
            "property": "Input Color Space",
            "items": [
                {"mediaId": "mpi-raw-", "value": "DJI D-Gamut/D-Log"},
                {"mediaId": "mpi-rev-", "value": "DJI D-Gamut/DJI D-Log"},
            ],
        })
        assert cs["updated"] == 1 and cs["mismatches"] == 1

        doc = s.call("doctor")
        assert doc["ok"] and doc["data"]["liveProbe"]["ok"] is True
        assert doc["data"]["socket"]["mode"] == ("tcp-token" if sys.platform == "win32" else "0600")

        pg = s.call("do", "--stdin", stdin=json.dumps([
            {"op": "open_page", "page": "edit"},
            {"op": "apply_auto_color", "target": "V1:0"},
            {"op": "set_cdl", "target": "V1:0", "NodeIndex": 2, "cdl": {"slope": "1.02 1.0 1.0", "saturation": "1.05"}},
            {"op": "set_fades", "target": "V1:0", "fade_in": 6, "fade_out": 8},
        ], indent=2))
        assert pg["ok"] and pg["data"]["failed"] == 0, pg
        assert pg["data"]["results"][1]["result"]["pageGuarded"] == "color"
        repaired = pg["data"]["results"][2]["result"]["repairedParams"]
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
        hist = s.call("audit", "--history", "5")
        assert hist["ok"] and 1 <= hist["data"]["count"] <= 5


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


def main():
    assert os.path.isfile(BIN), f"Binary not built: {BIN}"
    tests = [f for name, f in globals().items() if name.startswith("test_")]
    for test in tests:
        if not sys.argv[1:] or any(arg in test.__name__ for arg in sys.argv[1:]):
            test()
            print(f"[PASS] {test.__name__}")
    print("\nALL SERVAL E2E + CONFORM GUARDRAIL TESTS PASSED.")


if __name__ == "__main__":
    main()
