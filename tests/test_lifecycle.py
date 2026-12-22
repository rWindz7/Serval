from __future__ import annotations

from serval_harness import run_cli, Serval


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
