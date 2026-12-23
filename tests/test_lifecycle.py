from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

from serval_harness import DAEMON, open_raw_conn, run_cli, Serval


def reply_of(proc):
    return json.loads(proc.communicate(timeout=20)[0])


def statuses(s, count):
    replies = [reply_of(p) for p in [s.start("status") for _ in range(count)]]
    assert all(r["ok"] for r in replies), [r for r in replies if not r["ok"]]


def test_stop_and_restart_an_idle_daemon():
    with Serval() as s:
        s.call("status")
        pid = s.pid
        restarted = s.data("daemon", "restart")
        assert restarted["pid"] != pid and "escalated" not in restarted, restarted
        assert s.data("daemon", "stop") == {"stopping": True, "pid": restarted["pid"]}
        assert not s.daemon_pids()
        s.err("DAEMON_NOT_RUNNING", "daemon", "stop")
        s.err("CLI_ERROR", "daemon", "status", "--force")


def test_stop_does_not_kill_a_busy_daemon():
    with Serval() as s:
        busy = s.start_busy(60)
        detail = s.err("DAEMON_BUSY", "daemon", "stop")["errorDetail"]
        assert detail["retryable"] is True and "`serval daemon stop --force`" in detail["fix"], detail
        assert busy.poll() is None, "the running command must go on"
        os.kill(int(s.read(s.env["SERVAL_PID"])), 9)
        busy.communicate()


def test_forced_restart_replaces_a_busy_daemon():
    with Serval() as s:
        busy = s.start_busy(60)
        pid = int(s.read(s.env["SERVAL_PID"]))
        restarted = s.data("daemon", "restart", "--force")
        assert restarted["escalated"] == "SIGKILL" and restarted["pid"] != pid, restarted
        assert reply_of(busy)["errorDetail"]["code"] == "DAEMON_DISCONNECTED"
        assert s.pid == restarted["pid"]


def test_a_daemon_on_its_own_socket_has_its_own_pid_file():
    with Serval() as s:
        del s.env["SERVAL_PID"]
        assert s.read(s.data("daemon", "start")["socket"] + ".pid").strip() == str(s.pid)


def test_forced_stop_works_after_the_pid_file_was_deleted():
    with Serval() as s:
        s.call("status")
        pid = s.pid
        os.unlink(s.env["SERVAL_PID"])
        deadline = time.monotonic() + 10
        while not os.path.exists(s.env["SERVAL_PID"]):
            assert time.monotonic() < deadline, "the daemon must write its PID file again"
            time.sleep(0.05)
        busy = s.start_busy(60)
        assert s.data("daemon", "stop", "--force")["pid"] == pid
        busy.communicate()


def test_threads_left_by_a_script_do_not_keep_a_stopped_daemon():
    pool = "import time\nfrom concurrent.futures import ThreadPoolExecutor\nThreadPoolExecutor(1).submit(time.sleep, 60).result()"
    with Serval() as s:
        s.err("TIMEOUT", "exec", "--timeout", "1", "--code", pool)
        t0 = time.monotonic()
        s.data("status")
        assert time.monotonic() - t0 < 5
        s.exec(pool.replace(".result()", ""))
        s.data("daemon", "stop")
        assert not s.daemon_pids()


def test_stop_runs_the_exit_handlers_of_scripts():
    with Serval() as s:
        done = s.path("exit.txt")
        s.exec(f"import atexit\natexit.register(lambda: open({done!r}, 'w').close())")
        s.data("daemon", "stop")
        assert os.path.exists(done)


def test_objects_left_by_a_script_do_not_keep_a_stopped_daemon():
    code = "import time\nclass Player:\n    def __del__(self, sleep=time.sleep):\n        sleep(30)\nplayer = Player()"
    with Serval() as s:
        s.exec(code)
        s.data("daemon", "stop")
        assert not s.daemon_pids()
        s.data("status")


def test_stop_leaves_a_daemon_of_another_socket_alone():
    with Serval() as s:
        s.call("status")
        pid = s.pid
        for action in ("status", "stop"):
            p, _ = run_cli(["daemon", action], {**s.env, "SERVAL_SOCKET": s.path("other.sock")})
            assert json.loads(p.stdout)["errorDetail"]["code"] == "DAEMON_NOT_RUNNING", p.stdout
        assert s.pid == pid and int(s.read(s.env["SERVAL_PID"])) == pid


def test_cold_start_and_kill_recover_with_one_daemon():
    with Serval() as s:
        statuses(s, 20)
        first = s.pid
        assert sys.platform == "win32" or s.daemon_pids() == [first]
        os.kill(first, 9)
        # Until the OS has closed the socket of the killed daemon, it accepts connections that nobody will answer.
        deadline = time.monotonic() + 20
        while s.call("daemon", "status").get("errorDetail", {}).get("code") != "DAEMON_NOT_RUNNING":
            assert time.monotonic() < deadline, "the killed daemon must go away"
        statuses(s, 20)
        assert s.pid != first
        assert sys.platform == "win32" or s.daemon_pids() == [s.pid]


def test_second_daemon_leaves_the_socket_of_the_first_alone():
    with Serval() as s:
        s.call("status")
        pid = s.pid
        other_pid = s.path("other.pid")
        second = subprocess.Popen([sys.executable, DAEMON, "--socket", s.env["SERVAL_SOCKET"], "--pid-file", other_pid], env=s.env)
        time.sleep(1)
        assert s.pid == pid and not os.path.exists(other_pid)
        second.kill()
        second.wait()


def test_denied_connect_never_replaces_the_daemon():
    if sys.platform == "win32" or os.getuid() == 0:
        return
    with Serval() as s:
        s.call("status")
        pid = s.pid
        sock = s.env["SERVAL_SOCKET"]
        inode = os.stat(sock).st_ino
        os.chmod(sock, 0)
        for args in (["status"], ["daemon", "status"]):
            res = s.err("DAEMON_CONNECTION_FAILED", *args)
            assert sock in res["error"] and "ermission denied" in res["error"], res
        os.chmod(sock, 0o600)
        assert os.stat(sock).st_ino == inode and s.pid == pid and s.daemon_pids() == [pid]


def test_refused_connect_never_replaces_a_live_daemon():
    if sys.platform == "win32":
        return
    with Serval() as s:
        s.start_busy(60)
        running = s.daemon_pids()
        sock = s.env["SERVAL_SOCKET"]
        os.unlink(sock)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as full:
            full.bind(sock)
            assert s.err("DAEMON_BUSY", "status")["errorDetail"]["retryable"] is True
            assert os.path.exists(sock) and s.daemon_pids() == running
    assert not s.daemon_pids(), "the harness must not leave a stuck daemon behind"


def test_daemon_that_lost_its_socket_makes_way():
    if sys.platform == "win32":
        return
    with Serval() as s:
        s.call("status")
        pid = s.pid
        os.unlink(s.env["SERVAL_SOCKET"])
        s.data("status")
        assert s.pid != pid and s.daemon_pids() == [s.pid]


def test_requests_queued_at_shutdown_are_refused_as_retryable():
    with Serval() as s:
        timed_out = s.start_busy(60, timeout=2)
        silent, waiting = (open_raw_conn(s.env["SERVAL_SOCKET"], 20) for _ in range(2))
        waiting.sendall(b'{"id":1,"cmd":"status"}\n')
        queued = [s.start("status") for _ in range(3)]
        try:
            assert reply_of(timed_out)["errorDetail"]["code"] == "TIMEOUT"
            with waiting.makefile("rb") as lines:
                detail = json.loads(lines.readline())["errorDetail"]
            assert detail["code"] == "DAEMON_STOPPING" and detail["retryable"] is True, detail
            assert "not executed" in detail["message"], detail
            t0 = time.monotonic()
            for proc in queued:
                assert reply_of(proc)["data"]["connected"] is True, "the client must ask the next daemon"
            s.data("status")
            assert time.monotonic() - t0 < 5, "a silent client must not hold up the next daemon"
        finally:
            silent.close()
            waiting.close()


def test_client_asks_again_once_when_the_daemon_is_stopping():
    if sys.platform == "win32":
        return
    detail = {"code": "DAEMON_STOPPING", "message": "x", "retryable": True}
    refusal = json.dumps({"ok": False, "error": "x", "errorDetail": detail}).encode() + b"\n"
    asked = []
    with Serval() as s, socket.socket(socket.AF_UNIX) as server:
        sock = s.env["SERVAL_SOCKET"]
        server.bind(sock)
        server.listen()

        def refuse(times, leave):
            for _ in range(times):
                with server.accept()[0] as conn, conn.makefile("rb") as lines:
                    asked.append(json.loads(lines.readline())["cmd"])
                    if leave:
                        os.unlink(sock)
                    conn.sendall(refusal)

        for times, leave, args in ((2, False, ["status"]), (1, False, ["daemon", "status"]), (1, True, ["do", "--ops", '[{"op":"save_project"}]'])):
            thread = threading.Thread(target=refuse, args=(times, leave), daemon=True)
            thread.start()
            res = s.call(*args)
            thread.join(10)
            assert not thread.is_alive() and (res["ok"] if leave else res["errorDetail"] == detail), (args, res)
        assert asked == ["status", "status", "ping", "do"], asked
        assert s.exec("result = pm.save_calls") == 1


def test_daemon_log_reports_what_it_cannot_read():
    with Serval() as s:
        p, _ = run_cli(["daemon", "log"], s.env)
        assert p.returncode == 0 and "no log yet" in p.stdout, p
        s.write("serval.log", "日志".encode("gbk") + b" Traceback\n")
        p, _ = run_cli(["daemon", "log"], s.env)
        assert p.returncode == 0 and "Traceback" in p.stdout and "no log yet" not in p.stdout, p
        s.env["SERVAL_LOG"] = s.tmp
        assert s.tmp in s.err("CLI_ERROR", "daemon", "log")["error"]


def test_missing_daemon_override_is_an_error():
    with Serval() as s:
        s.env["SERVAL_DAEMON"] = s.path("nope.py")
        res = s.err("DAEMON_SPAWN_FAILED", "status")
        assert "SERVAL_DAEMON" in res["error"] and "nope.py" in res["error"], res


def test_an_empty_endpoint_file_is_replaced():
    if sys.platform != "win32":
        return
    with Serval() as s:
        s.write("serval.sock", "")
        s.data("status")


def test_restart_replaces_an_endpoint_whose_port_was_reused():
    if sys.platform != "win32":
        return
    with Serval() as s, socket.create_server(("127.0.0.1", 0)) as stranger:
        s.write("serval.sock", json.dumps({"port": stranger.getsockname()[1], "token": "x", "pid": 4}))
        s.data("daemon", "restart")
        s.data("status")


def test_signal_ends_a_sleeping_daemon_at_once():
    if sys.platform == "win32":
        return
    with Serval() as s:
        s.data("status")
        os.kill(s.pid, signal.SIGTERM)
        deadline = time.monotonic() + 3
        while any(os.path.exists(s.env[name]) for name in ("SERVAL_SOCKET", "SERVAL_PID")) or s.daemon_pids():
            assert time.monotonic() < deadline, f"the daemon must exit: {s.daemon_pids()}"
            time.sleep(0.05)


def test_resident_daemon_stays_running_while_idle():
    with Serval(SERVAL_IDLE_TIMEOUT="0.2") as s:
        s.exec("import sys\nsys._serval_resident_marker = 'kept'")
        pid = s.pid
        time.sleep(1.0)
        assert s.pid == pid and s.exec("import sys\nresult = getattr(sys, '_serval_resident_marker', None)") == "kept"
