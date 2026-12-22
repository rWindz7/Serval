"""Keeps the connection to Resolve and answers the CLI: a JSON line per request, a JSON line per reply."""
import json
import os
import sys
import time
from contextlib import suppress
from types import SimpleNamespace

import audit_log
from errors import ServalError, bad
from serval_files import RESOLVE_FOLDER, acquire_lock, load, open_private

_NEUTRAL_DIR = os.path.splitdrive(os.path.abspath(__file__))[0] + os.sep
MAX_LINE_BYTES = 8 * 1024 * 1024
COMMANDS = {
    "status": "read_cmds.status", "inspect": "read_cmds.inspect", "frame": "frame_cmds.frame", "thumbs": "frame_cmds.thumbs",
    "diff": "frame_cmds.diff", "audit": "wf_conform.conform_audit", "grade": "grade_read.grade", "luts": "lut_files.luts",
    "extras": "extras.extras", "fusion": "fusion_ops.fusion", "jobs": "jobs.jobs", "do": "do_cmd.do", "exec": "exec_sandbox.run_exec",
}
WITHOUT_RESOLVE = {"api": "api_docs.api", "history": "audit_log.history"}
_CHECK_SEC = 5
_CRASH_WINDOW_SEC = 10
_CRASH_TIME = "%a %b %d %H:%M:%S %Y"
_MODULES = os.path.join(RESOLVE_FOLDER, "Developer", "Scripting", "Modules")


class ResolveSession:
    def __init__(self, mock_module=None):
        self.resolve = self._dvr = None
        self.last_command = None, 0, 0  # and when it started and ended
        self._mock_module = mock_module

    def _load_dvr(self):
        if self._mock_module:
            import runpy
            return SimpleNamespace(**runpy.run_path(self._mock_module))
        if _MODULES not in sys.path:  # ResolvePython finds the module without it.
            sys.path.append(_MODULES)
        try:
            import DaVinciResolveScript
            return DaVinciResolveScript
        except ImportError as exc:
            fix = "Run `serval doctor` to check the Resolve paths, and set RESOLVE_SCRIPT_LIB if Resolve is installed elsewhere."
            raise ServalError(f"Cannot load Resolve's scripting module: {exc}", "SCRIPTING_MODULE_MISSING", fix) from exc

    def get(self):
        if self.resolve is None:
            self._dvr = self._dvr or self._load_dvr()
            wait = max(0.2, float(os.environ.get("SERVAL_HANDSHAKE_TIMEOUT", "5.0")))
            handle, core = self._connect(wait), load("resolve_core")
            check = core.TimedCall(lambda: core.resolve_answers(handle), wait)
            if not check.value:
                raise _stuck("TIMEOUT" if check.is_alive() else "INSTANCE_STUCK")
            self.resolve = handle
            load("bridge").connect(handle)
        return self.resolve

    def _connect(self, wait):
        calls, core = [], load("resolve_core")

        def ask(method, *args, timeout=min(2.0, wait)):
            calls.append(core.TimedCall(lambda: getattr(self._dvr, method)(*args), timeout))
            return calls[-1].value

        handle = ask("scriptapp", "Resolve", timeout=wait)
        if calls[0].is_alive():
            raise _stuck("TIMEOUT")
        if handle is None and sys.platform == "darwin" and not self._mock_module:
            # Resolve on macOS sometimes binds its scripting port to the LAN address.
            handles = (ask("scriptapp", "Resolve", ip) for ip in _own_ips(ask, hasattr(self._dvr, "pinghosts")))
            handle = next((found for found in handles if found is not None), None)
        if handle is not None:
            return handle

        details = core.resolve_crash()
        if details:
            message = f"DaVinci Resolve crashed ({details['crashTime']}) and is not running."
            fix = ("Start it with `serval launch`, then run `serval inspect` to check what the last commands changed before "
                   f"retrying them. The crash dump is at the end of {details['crashLog']}.")
            cmd, started, ended = self.last_command
            crashed = core.safe(lambda: time.mktime(time.strptime(details["crashTime"], _CRASH_TIME)), 0)
            # A call that crashes Resolve can still return to the script, and the process exits about 0.1 s later, so the command
            # that made the call answers OK.
            if cmd and started - 1 <= crashed <= ended + _CRASH_WINDOW_SEC:
                message += f" It crashed during or right after the previous command `{cmd}`, so that command likely triggered it."
                details["afterCommand"] = {"cmd": cmd, "secondsAfter": max(0, round(crashed - ended))}
        else:
            message = "DaVinci Resolve is not running or external scripting is disabled."
            fix = "Open Resolve, set Preferences > System > General > External scripting using = Local, then run `serval doctor`."
            for error in filter(None, [call.error for call in calls]):
                details = {"lastError": f"{type(error).__name__}: {error}"}
        raise ServalError(message, "RESOLVE_NOT_RUNNING", fix, retryable=True, details=details)


def _stuck(code):
    message = "DaVinci Resolve is running but does not answer. It may be stuck or show a modal dialog."
    return ServalError(message, code, "Dismiss any dialog in Resolve or restart it, then run `serval daemon restart`.", retryable=True)


def _own_ips(ask, can_ping):
    import re
    import subprocess
    options, found = {"stdin": subprocess.DEVNULL, "capture_output": True, "text": True, "timeout": 3}, {}
    text = load("resolve_core").safe(lambda: subprocess.run(["ifconfig"], **options).stdout, "")
    for interface in re.split(r"\n(?=\S)", text):
        if "RUNNING" in interface:
            for ip in re.findall(r"\sinet (?!127\.|169\.254\.)(\S+)", interface):
                found.setdefault(ip, interface)
    yield from [ip for ip, interface in found.items() if interface.startswith("en")][:4]
    hosts = ask("pinghosts", "") if can_ping else None
    for info in hosts.values() if isinstance(hosts, dict) else ():
        if isinstance(info, dict) and "Resolve" in str(info.get("Hosts")):
            ip = str(info.get("IP")).strip()
            if ip in found or ip.startswith(("127.", "::1")):
                yield ip


def _line(outcome, started=None, req_id=None):
    reply = {"id": req_id, "ok": True, "ms": round((time.perf_counter() - started) * 1000, 2) if started else 0.0}
    if isinstance(outcome, Exception):
        if not isinstance(outcome, ServalError):
            outcome = ServalError(f"{type(outcome).__name__}: {outcome}", "INTERNAL_ERROR")
        reply |= {"ok": False, "error": str(outcome), "errorDetail": outcome.to_dict()}
    else:
        reply["data"] = outcome
    try:
        return (json.dumps(reply, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8", "replace")
    except (TypeError, ValueError, RecursionError) as exc:
        return _line(ServalError(f"Response serialization failed: {exc}", "SERIALIZATION_ERROR"), started, req_id)


def answer(line, run):
    started, req = time.perf_counter(), {}
    try:
        req = audit_log.parse_object(line)
        args = req.get("args") or {}
        if not isinstance(args, dict):
            raise bad("Request 'args' must be a JSON object")
        return _line(run(str(req.get("cmd")), args, req), started, req.get("id"))
    except Exception as exc:
        return _line(exc, started, req.get("id"))


def run_without_resolve(cmd, args, _req=None):
    if cmd not in WITHOUT_RESOLVE:
        raise ServalError(f"Unknown command: {cmd!r}", "UNKNOWN_COMMAND")
    return _command(WITHOUT_RESOLVE[cmd])(args)


def _command(path):
    module, name = path.split(".")
    return getattr(load(module), name)


def _read_line(conn, wait):
    import socket
    deadline, line = time.monotonic() + wait, bytearray()
    while True:
        try:
            conn.settimeout(max(0.001, deadline - time.monotonic()))
            chunk = conn.recv(65536)
        except socket.timeout:
            message = f"Request not received within {wait:g}s (SERVAL_CONN_TIMEOUT)"
            raise ServalError(message, "REQUEST_TIMEOUT", retryable=True) from None
        head, newline, _ = chunk.partition(b"\n")
        if len(line) + len(head) > MAX_LINE_BYTES:
            raise ServalError(f"Request exceeds maximum line size ({MAX_LINE_BYTES} bytes)", "PAYLOAD_TOO_LARGE")
        line += head
        if newline or not chunk:
            return line if newline else b""


def _refuse(conns, exc, grace):
    """Sends the error, then waits until the clients have read it: closing with unread input would discard it."""
    deadline = time.monotonic() + grace
    for conn in conns:
        with suppress(OSError):
            conn.settimeout(grace)
            conn.sendall(_line(exc))
            conn.shutdown(1)
    for conn in conns:
        with suppress(OSError), conn:
            while (left := deadline - time.monotonic()) > 0:
                conn.settimeout(left)
                if not conn.recv(65536):
                    break


def _write_file(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open_private(f"{path}.tmp.{os.getpid()}", "wb") as fh:
        fh.write(content)
    os.replace(fh.name, path)


class ServalDaemon:
    def __init__(self, socket_path, pid_path, mock_module=None):
        self.socket_path, self.pid_path, self._pid_line = socket_path, pid_path, b"%d\n" % os.getpid()
        self.session = ResolveSession(mock_module)
        self.started_at, self.request_count = time.time(), 0
        self.should_stop = self._sleeping = False
        self._token = self._endpoint = None

    def run(self, cmd, args, req):
        if self._token is not None:
            import hmac
            if not hmac.compare_digest(str(req.get("token")).encode(), self._token.encode()):
                raise ServalError("Unauthorized: invalid or missing daemon auth token", "UNAUTHORIZED")
        self.request_count += 1
        if cmd == "ping":
            uptime, connected = round(time.time() - self.started_at, 2), self.session.resolve is not None
            return {"pid": os.getpid(), "socket": self.socket_path, "uptimeSec": uptime, "requests": self.request_count,
                    "resolveCached": connected, "python": sys.executable}
        if cmd == "shutdown":
            self.should_stop = True
            return {"stopping": True, "pid": os.getpid()}
        if cmd not in COMMANDS:
            return run_without_resolve(cmd, args)
        cwd, log = req.get("cwd"), args.get("auditLog")
        if not (log is None or isinstance(log, str) and os.path.isabs(log)):
            raise bad("'auditLog' must be an absolute path or null")
        try:
            if cwd is not None and not os.path.isabs(cwd):
                raise ValueError("not an absolute path")
            os.chdir(_NEUTRAL_DIR if cwd is None else cwd)
        except (OSError, TypeError, ValueError) as exc:
            fix = "Run serval from a directory that exists and that the daemon can enter."
            raise bad(f"Cannot enter the caller's working directory {cwd!r}: {exc}", fix) from exc
        may_write = cmd == "exec" or cmd == "do" and not args.get("dry_run")
        try:
            return self._run_in_resolve(cmd, args, tries=0 if may_write else 2)
        except ServalError as exc:
            self.should_stop |= exc.code == "TIMEOUT"
            raise
        finally:
            os.chdir(_NEUTRAL_DIR)

    def _run_in_resolve(self, cmd, args, tries):
        """With no `tries` the command may have changed something, so it is not repeated when the connection breaks."""
        step, run, started = load("step").Step(self.session.get(), args), _command(COMMANDS[cmd]), time.time()
        try:
            return run(step)
        except Exception as exc:
            if isinstance(exc, ServalError) and exc.code != "CONNECTION_LOST":
                raise
            self.session.resolve = None
            if tries == 1:
                raise
            if tries == 0:
                crash = load("resolve_core").resolve_crash() or {}
                message = f"Lost the connection to Resolve during {cmd!r}: {exc}"
                message += f". DaVinci Resolve crashed; the dump is at the end of {crash['crashLog']}." if crash else ""
                fix = "Do not blindly replay writes; run `serval inspect` to verify timeline state first."
                details = (getattr(exc, "details", None) or {}) | crash
                raise ServalError(message, "CONNECTION_LOST", fix, details=details) from exc
        finally:
            if self.session.resolve is not None:
                self.session.last_command = cmd, started, time.time()
        return self._run_in_resolve(cmd, args, tries - 1)

    def serve(self):
        import signal
        os.makedirs(os.path.dirname(self.socket_path), exist_ok=True)
        self._lock = acquire_lock(f"{self.socket_path}.daemon.lock")
        srv = self._listen()
        for name in {"SIGTERM", "SIGINT", "SIGBREAK"} & set(dir(signal)):
            signal.signal(getattr(signal, name), self._on_signal)
        try:
            self._accept_until_done(srv)
        finally:
            self._remove_files()
            waiting = []
            with suppress(OSError):
                while True:
                    waiting.append(srv.accept()[0])
            message = "The daemon is stopping; this request was not executed"
            _refuse(waiting, ServalError(message, "DAEMON_STOPPING", retryable=True), 0.5)

    def _listen(self):
        import socket
        if sys.platform == "win32":
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
        else:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            with suppress(FileNotFoundError):
                os.unlink(self.socket_path)
            srv.bind(self.socket_path)
            os.chmod(self.socket_path, 0o600)  # Nobody can connect before `listen`.
        _write_file(self.pid_path, self._pid_line)
        srv.listen(socket.SOMAXCONN)
        srv.setblocking(False)
        if sys.platform == "win32":
            self._token = os.urandom(32).hex()
            address = {"host": "127.0.0.1", "port": srv.getsockname()[1], "token": self._token, "pid": os.getpid()}
            _write_file(self.socket_path, json.dumps(address).encode() + b"\n")
        self._endpoint = self._current_endpoint()
        return srv

    def _current_endpoint(self):
        try:
            return os.stat(self.socket_path).st_ino
        except OSError:
            return None

    def _on_signal(self, *_):
        self.should_stop = True
        if self._sleeping:
            self._sleeping = False
            raise InterruptedError

    def _accept_until_done(self, srv):
        import select
        import threading
        limit = float(os.environ.get("SERVAL_IDLE_TIMEOUT") or 600)
        used = time.monotonic()
        while not self.should_stop:
            left = used + limit - time.monotonic()
            try:
                self._sleeping = True  # From here on a signal raises, so none can come between the check and the sleep.
                ready = not self.should_stop and select.select([srv], [], [], left if 0 < left < _CHECK_SEC else _CHECK_SEC)[0]
                self._sleeping = False
                if ready:
                    self._handle(srv.accept()[0])
                    used = time.monotonic()
                    continue
            except BlockingIOError:
                continue
            except OSError:
                return
            if self._current_endpoint() != self._endpoint:
                return  # Nobody can reach this daemon any more, so give up the lock.
            if 0 < limit <= time.monotonic() - used:
                own = load("resolve_core").TimedCall, type(threading.main_thread())
                if all(isinstance(thread, own) for thread in threading.enumerate()):
                    return  # Only the threads that scripts started keep an idle daemon.
            # macOS deletes old files in /tmp but keeps sockets, and `daemon stop --force` needs the PID.
            if not os.path.exists(self.pid_path):
                with suppress(OSError):
                    _write_file(self.pid_path, self._pid_line)

    def _handle(self, conn):
        wait = max(0.05, float(os.environ.get("SERVAL_CONN_TIMEOUT", "30.0")))
        with conn:
            try:
                line = _read_line(conn, wait)
                conn.settimeout(wait)
                if line:
                    conn.sendall(answer(line, self.run))
            except ServalError as exc:
                _refuse([conn], exc, 1.0)
            except Exception:
                pass

    def _remove_files(self):
        with suppress(OSError):
            if self._current_endpoint() == self._endpoint:
                os.unlink(self.socket_path)
        with suppress(OSError):
            with open(self.pid_path, "rb") as fh:
                is_own = fh.read() == self._pid_line
            if is_own:
                os.unlink(self.pid_path)


def main():
    if sys.argv[1:] == ["--once"]:
        sys.stdout.buffer.write(answer(sys.stdin.buffer.readline(), run_without_resolve))
        return
    _, _, socket_path, _, pid_path = sys.argv  # --socket PATH --pid-file PATH
    paths = [os.path.abspath(path) for path in (socket_path, pid_path, os.environ.get("SERVAL_MOCK_DVR")) if path]
    os.chdir(_NEUTRAL_DIR)
    daemon = ServalDaemon(*paths)  # It holds its lock until this process ends, so at most one daemon per socket is alive.
    daemon.serve()

    # Run exit handlers for a second at most, then leave without a regular interpreter shutdown: it waits for the threads and
    # objects that scripts left behind, while this process still holds the lock.
    import atexit
    import threading
    deadline = threading.Timer(1.0, os._exit, (0,))
    deadline.daemon = True
    deadline.start()
    try:
        atexit._run_exitfuncs()
    finally:
        os._exit(0)

