from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "target", "release", "serval.exe" if sys.platform == "win32" else "serval")
DAEMON = os.path.join(ROOT, "daemon", "serval_daemon.py")
sys.path.insert(0, os.path.join(ROOT, "daemon"))


def run_cli(args, env, stdin_text=None):
    t0 = time.perf_counter()
    p = subprocess.run([BIN, *args], input=stdin_text, capture_output=True, encoding="utf-8", env=env, timeout=30)
    return p, (time.perf_counter() - t0) * 1000.0


def open_raw_conn(sock_path: str, timeout: float = 5.0) -> socket.socket:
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
    s = open_raw_conn(sock_path, timeout=timeout)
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
            "SERVAL_RESOLVE_LOG_DIR": self.path("resolve-logs"),
            **env,
        }

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            run_cli(["daemon", "stop", "--force"], self.env)
        finally:
            for pid in self.daemon_pids():
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def daemon_pids(self):
        """Every live daemon of this instance, also one that its PID file no longer names (Unix only)."""
        if sys.platform == "win32":
            return []
        ps = subprocess.run(["ps", "-axww", "-o", "pid=,args="], capture_output=True, encoding="utf-8", errors="replace")
        return [int(p.split()[0]) for p in ps.stdout.splitlines() if self.tmp in p and "serval_daemon.py" in p]

    def path(self, name):
        return os.path.join(self.tmp, name)

    def write(self, name, content):
        path = self.path(name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if isinstance(content, bytes):
            with open(path, "wb") as fh:
                fh.write(content)
        else:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)
        return path

    def read(self, path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def start(self, *args):
        return subprocess.Popen([BIN, *args], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")

    def start_busy(self, seconds, timeout=60):
        """Start an exec that sleeps, and return it once the daemon is running it."""
        started = self.path("busy.started")
        code = f"import time\nopen({started!r}, 'w').close()\ntime.sleep({seconds})\nresult = 'done'"
        proc = self.start("exec", "--timeout", str(timeout), "--code", code)
        deadline = time.monotonic() + 10
        while not os.path.exists(started):
            assert time.monotonic() < deadline, "busy exec never started"
            time.sleep(0.02)
        return proc

    def timed(self, *args, stdin=None):
        p, ms = run_cli(list(args), self.env, stdin)
        res = json.loads(p.stdout)
        assert (p.returncode == 0) == res["ok"], (args[:2], p.returncode, res)
        return res, ms

    def call(self, *args, stdin=None):
        return self.timed(*args, stdin=stdin)[0]

    def data(self, *args, stdin=None):
        res = self.call(*args, stdin=stdin)
        assert res["ok"], res
        return res["data"]

    def err(self, code, *args, stdin=None):
        res = self.call(*args, stdin=stdin)
        assert res["ok"] is False and res["errorDetail"]["code"] == code, (code, res)
        return res

    def do(self, ops, *flags):
        return self.call("do", *flags, "--stdin", stdin=json.dumps(ops))

    def do_err(self, code, ops, *flags):
        return self.err(code, "do", *flags, "--stdin", stdin=json.dumps(ops))

    def op(self, spec, *flags, expect_ok=True):
        res = self.do([spec], *flags)
        r0 = res["data"]["results"][0]
        assert res["ok"] and r0["ok"] is expect_ok and res["data"]["failed"] == (0 if expect_ok else 1), res
        return r0["result"]

    def fails(self, spec, code, *flags):
        res = self.do([spec], *flags)
        r0 = res["data"]["results"][0]
        assert res["data"]["failed"] == 1 and r0["errorDetail"]["code"] == code, (code, res)
        return r0

    def exec(self, code):
        return self.data("exec", "--code", code).get("result")

    @property
    def pid(self):
        return self.data("daemon", "status")["pid"]

    def audited(self, cmd):
        with open(self.env["SERVAL_AUDIT_LOG"], encoding="utf-8") as fh:
            return [e for e in map(json.loads, filter(str.strip, fh)) if e["cmd"] == cmd]

    def audited_batches(self):
        return self.audited("do")
