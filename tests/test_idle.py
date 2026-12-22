import json
import os
import signal
import subprocess
import sys
import tempfile
import time

from serval_harness import DAEMON, Serval

REFUSED_WHILE_EXITING = """
import sys
sys.path[:0] = sys.argv[3:]
import serval_server
from serval_harness import open_raw_conn
remove_files = serval_server.ServalDaemon._remove_files
def connect_just_before(self):
    global client
    client = open_raw_conn(self.socket_path)
    client.sendall(b'{"id":1,"cmd":"ping"}\\n')
    remove_files(self)
serval_server.ServalDaemon._remove_files = connect_just_before
serval_server.ServalDaemon(sys.argv[1], sys.argv[2]).serve()
print(client.recv(65536).decode())
"""


def files(s):
    return [name for name in ("SERVAL_SOCKET", "SERVAL_PID") if os.path.exists(s.env[name])]


def wait_until_gone(s, seconds):
    deadline = time.monotonic() + seconds
    while files(s) or s.daemon_pids():
        assert time.monotonic() < deadline, f"the daemon must exit: {files(s)}, {s.daemon_pids()}"
        time.sleep(0.05)


def once(request, **env):
    streams = {"input": json.dumps(request) + "\n", "capture_output": True, "encoding": "utf-8"}
    p = subprocess.run([sys.executable, DAEMON, "--once"], env={**os.environ, **env}, **streams)
    assert p.returncode == 0 and p.stdout.count("\n") == 1 and not p.stderr, p
    return json.loads(p.stdout)


def test_idle_daemon_exits_and_the_next_command_starts_another():
    with Serval(SERVAL_IDLE_TIMEOUT="0.5") as s:
        s.data("status")
        wait_until_gone(s, 5)
        s.env["SERVAL_IDLE_TIMEOUT"] = "0"
        assert s.data("status")["connected"] is True
        pid = s.pid
        time.sleep(1.5)
        assert s.pid == pid, "0 must keep the daemon"


def test_idle_daemon_waits_for_the_threads_of_scripts():
    with Serval(SERVAL_IDLE_TIMEOUT="0.5") as s:
        done = s.path("done.txt")
        s.exec(f"import threading\nthreading.Timer(2, lambda: open({done!r}, 'w').close()).start()")
        time.sleep(1.2)
        assert len(files(s)) == 2, "a daemon with a running thread must stay"
        wait_until_gone(s, 12)
        assert os.path.exists(done)


def test_request_during_the_idle_exit_is_refused_as_retryable():
    with Serval(SERVAL_IDLE_TIMEOUT="0.3") as s:
        folders = os.path.dirname(DAEMON), os.path.dirname(os.path.abspath(__file__))
        argv = [sys.executable, "-c", REFUSED_WHILE_EXITING, s.env["SERVAL_SOCKET"], s.env["SERVAL_PID"], *folders]
        p = subprocess.run(argv, env=s.env, capture_output=True, encoding="utf-8", timeout=20)
        detail = json.loads(p.stdout)["errorDetail"]
        assert detail["code"] == "DAEMON_STOPPING" and detail["retryable"] is True and not files(s), (detail, p.stderr)


def test_signal_ends_a_sleeping_daemon_at_once():
    if sys.platform == "win32":
        return
    with Serval() as s:
        s.data("status")
        os.kill(s.pid, signal.SIGTERM)
        wait_until_gone(s, 3)


def test_once_answers_without_a_daemon():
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
