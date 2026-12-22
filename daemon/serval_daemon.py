#!/usr/bin/env python3
from __future__ import annotations

import argparse
import atexit
import concurrent.futures
import contextlib
import hmac
import json
import os
import pathlib
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

_DAEMON_DIR = os.path.dirname(os.path.abspath(__file__))
if _DAEMON_DIR not in sys.path:
    sys.path.insert(0, _DAEMON_DIR)
_NEUTRAL_DIR = pathlib.Path(_DAEMON_DIR).anchor

import do_cmd  # noqa: E402
import exec_sandbox  # noqa: E402
import extras  # noqa: E402
import grade_read  # noqa: E402
import lut_files  # noqa: E402
import fusion_ops  # noqa: E402
import jobs  # noqa: E402
import read_cmds  # noqa: E402
import wf_conform  # noqa: E402
from audit_log import NOT_SENT, audit_log_context  # noqa: E402
from file_lock import acquire_lock  # noqa: E402
from resolve_core import ServalError, resolve_answers, resolve_crash  # noqa: E402
from timed_call import call_with_timeout  # noqa: E402


MAX_LINE_BYTES = 8 * 1024 * 1024
MAX_LAN_PROBE_IPS = 4


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name} is not valid JSON")


_IFACE_HEADER_RE = re.compile(r"^([A-Za-z0-9_.:-]+):\s+flags=\d+<([^>]*)>")


def _parse_local_ipv4s(*, primary_only: bool = True) -> List[str]:
    try:
        proc = subprocess.run(
            ["ifconfig"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return []

    ips: List[str] = []
    cur_iface = ""
    cur_up_running = False
    for line in proc.stdout.splitlines():
        m = _IFACE_HEADER_RE.match(line)
        if m:
            cur_iface = m.group(1)
            flags = {f.strip() for f in m.group(2).split(",")}
            cur_up_running = ("UP" in flags) and ("RUNNING" in flags) and ("LOOPBACK" not in flags)
            continue
        if not cur_up_running:
            continue
        if primary_only and not cur_iface.startswith("en"):
            continue
        s = line.strip()
        if s.startswith("inet "):
            parts = s.split()
            if len(parts) >= 2:
                ip = parts[1]
                if not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in ips:
                    ips.append(ip)
                    if primary_only and len(ips) >= MAX_LAN_PROBE_IPS:
                        break
    return ips


def _local_host_identities() -> Tuple[Set[str], Set[str]]:
    local_ips: Set[str] = {"127.0.0.1", "::1"}
    local_ips.update(_parse_local_ipv4s(primary_only=False))
    names: Set[str] = {"localhost"}
    for fn in (socket.gethostname, socket.getfqdn):
        try:
            n = fn().strip().lower()
            if n:
                names.add(n)
                names.add(n.split(".")[0])
        except OSError:
            pass
    return local_ips, names


def _pinghost_local_ips(hosts: Any) -> List[str]:
    if not isinstance(hosts, dict):
        return []
    local_ips, local_names = _local_host_identities()
    out: List[str] = []
    for key, info in hosts.items():
        if not isinstance(info, dict) or "Resolve" not in str(info.get("Hosts", "")):
            continue
        ip = str(info.get("IP", "") or "").strip()
        if not ip or (ip not in local_ips and not ip.startswith("127.")):
            continue
        host_label = str(info.get("HostName") or info.get("Name") or key or "").strip().lower()
        if (
            host_label
            and not ip.startswith("127.")
            and host_label != ip
            and host_label not in local_names
            and host_label.split(".")[0] not in local_names
        ):
            continue
        out.append(ip)
    return out


class ResolveSession:
    def __init__(self, mock_module: Optional[str] = None) -> None:
        self._dvr: Any = None
        self._resolve: Any = None
        self._mock_module = mock_module

    def _load_dvr(self) -> Any:
        if self._dvr is not None:
            return self._dvr
        if self._mock_module:
            import importlib.util

            spec = importlib.util.spec_from_file_location("_serval_mock_dvr", self._mock_module)
            if spec is None or spec.loader is None:
                raise ServalError(f"Cannot load mock module: {self._mock_module}", code="INVALID_PARAMS")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self._dvr = mod
            return self._dvr

        # Built-in ResolvePython has DaVinciResolveScript pre-configured.
        try:
            import DaVinciResolveScript as dvr  # type: ignore
        except ImportError:
            candidates = [
                (
                    "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules",
                    "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
                ),
                (
                    "/opt/resolve/Developer/Scripting/Modules",
                    "/opt/resolve/libs/Fusion/fusionscript.so",
                ),
            ]
            if sys.platform == "win32":
                prog_data = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
                prog_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
                candidates.insert(
                    0,
                    (
                        os.path.join(prog_data, "Blackmagic Design", "DaVinci Resolve", "Support", "Developer", "Scripting", "Modules"),
                        os.path.join(prog_files, "Blackmagic Design", "DaVinci Resolve", "fusionscript.dll"),
                    ),
                )
            for mod_dir, lib_path in candidates:
                if os.path.isdir(mod_dir) and mod_dir not in sys.path:
                    sys.path.append(mod_dir)
                if os.path.isfile(lib_path):
                    os.environ.setdefault("RESOLVE_SCRIPT_LIB", lib_path)
            try:
                import DaVinciResolveScript as dvr  # type: ignore
            except ImportError as exc:
                raise ServalError(
                    f"Cannot load Resolve's scripting module: {exc}",
                    code="SCRIPTING_MODULE_MISSING",
                    fix="Run `serval doctor` to check the Resolve paths, and set RESOLVE_SCRIPT_LIB if Resolve is installed elsewhere.",
                ) from exc
        self._dvr = dvr
        return self._dvr

    def is_connected(self) -> bool:
        return self._resolve is not None

    def invalidate(self) -> None:
        self._resolve = None

    @classmethod
    def _check_liveness(cls, handle: Any, *, timeout: float = 5.0) -> bool:
        probe = call_with_timeout(lambda: resolve_answers(handle), timeout=timeout)
        if not probe.done():
            raise ServalError(
                "Timed out checking DaVinci Resolve liveness (ProjectManager RPC hung; instance may have a modal dialog).",
                code="TIMEOUT",
                fix="Dismiss any modal dialog in DaVinci Resolve (or restart Resolve), then run `serval daemon restart`.",
                retryable=True,
            )
        return probe.exception() is None and bool(probe.result())

    def _connect_handle(self, dvr: Any, handshake_timeout: float) -> Any:
        last_exc: Optional[BaseException] = None

        def _settled_value(call: "concurrent.futures.Future[Any]") -> Any:
            nonlocal last_exc
            if not call.done():
                return None
            exc = call.exception()
            if exc is not None:
                last_exc = exc
                return None
            return call.result()

        local_call = call_with_timeout(lambda: dvr.scriptapp("Resolve"), timeout=handshake_timeout)
        if not local_call.done():
            raise ServalError(
                "Timed out connecting to DaVinci Resolve (scriptapp hung).",
                code="TIMEOUT",
                fix="Check if DaVinci Resolve has an open modal dialog, or restart Resolve and run `serval daemon restart`.",
                retryable=True,
            )
        handle = _settled_value(local_call)
        if handle is not None:
            return handle

        # Resolve on macOS occasionally binds scripting IPC to the LAN IP.
        if not self._mock_module and sys.platform == "darwin":
            lan_timeout = min(2.0, handshake_timeout)

            def _lan_addrs() -> Iterator[str]:
                yield from _parse_local_ipv4s(primary_only=True)
                pinghosts = getattr(dvr, "pinghosts", None)
                if callable(pinghosts):
                    yield from _pinghost_local_ips(_settled_value(call_with_timeout(lambda: pinghosts(""), timeout=lan_timeout)))

            for ip in _lan_addrs():
                h = _settled_value(call_with_timeout(lambda addr=ip: dvr.scriptapp("Resolve", addr), timeout=lan_timeout))
                if h is not None:
                    return h

        crash = resolve_crash()
        if crash:
            raise ServalError(
                f"DaVinci Resolve crashed ({crash['crashTime']}) and is not running.",
                code="RESOLVE_NOT_RUNNING",
                fix=f"Start it with `serval launch`, then run `serval inspect` to check what the last commands changed before retrying them. The crash dump is at the end of {crash['crashLog']}.",
                retryable=True,
                details=crash,
            )
        msg = "DaVinci Resolve is not running or external scripting is disabled."
        details: Optional[Dict[str, Any]] = None
        if last_exc is not None:
            msg = f"{msg} (last error: {type(last_exc).__name__}: {last_exc})"
            details = {"lastError": f"{type(last_exc).__name__}: {last_exc}"}
        raise ServalError(
            msg,
            code="RESOLVE_NOT_RUNNING",
            fix="Open DaVinci Resolve Studio, set Preferences > System > General > External scripting using = Local, then run `serval doctor`.",
            retryable=True,
            details=details,
        )

    def get(self) -> Any:
        if self._resolve is not None:
            return self._resolve
        handshake_timeout = max(0.2, float(os.environ.get("SERVAL_HANDSHAKE_TIMEOUT", "5.0")))
        handle = self._connect_handle(self._load_dvr(), handshake_timeout)
        if not self._check_liveness(handle, timeout=handshake_timeout):
            raise ServalError(
                "Connected to DaVinci Resolve, but ProjectManager/database is unresponsive (instance may be stuck or in a modal dialog).",
                code="INSTANCE_STUCK",
                fix="Dismiss any modal dialog in DaVinci Resolve (or restart Resolve), then run `serval daemon restart`.",
                retryable=True,
            )
        self._resolve = handle
        return self._resolve


def _always(args: Dict[str, Any]) -> bool:
    return True


def _never(args: Dict[str, Any]) -> bool:
    return False


class Command(NamedTuple):
    run: Callable[[Any, Dict[str, Any]], Any]
    read_only: Callable[[Dict[str, Any]], bool] = _always


_COMMANDS: Dict[str, Command] = {
    "status": Command(read_cmds.cmd_status),
    "inspect": Command(read_cmds.cmd_inspect),
    "audit": Command(lambda resolve, args: wf_conform.op_conform_audit(resolve, args, dry_run=False)),
    "frame": Command(read_cmds.cmd_frame),
    "thumbs": Command(read_cmds.cmd_thumbs),
    "diff": Command(read_cmds.cmd_diff),
    "grade": Command(grade_read.cmd_grade),
    "luts": Command(lut_files.cmd_luts),
    "extras": Command(extras.cmd_extras),
    "fusion": Command(fusion_ops.cmd_fusion),
    "jobs": Command(jobs.cmd_jobs),
    "do": Command(do_cmd.cmd_do, do_cmd.is_dry_run),
    "exec": Command(exec_sandbox.cmd_exec, _never),
}


def _ms_since(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 2)


def _error_envelope(req_id: Any, exc: BaseException, ms: float) -> Dict[str, Any]:
    if not isinstance(exc, ServalError):
        exc = ServalError(f"{type(exc).__name__}: {exc}", code="INTERNAL_ERROR")
    return {"id": req_id, "ok": False, "ms": ms, "error": str(exc), "errorDetail": exc.to_dict()}


def _encode(resp: Dict[str, Any]) -> bytes:
    return (json.dumps(resp, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8", "replace")


def _read_line(conn: socket.socket, conn_timeout: float) -> bytes:
    timed_out = ServalError(
        f"Request not received within {conn_timeout:g}s (SERVAL_CONN_TIMEOUT)",
        code="REQUEST_TIMEOUT",
        retryable=True,
    )
    deadline = time.monotonic() + conn_timeout
    buf = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise timed_out
        conn.settimeout(remaining)
        try:
            chunk = conn.recv(65536)
        except socket.timeout:
            raise timed_out from None
        if not chunk:
            return b""  # The client gave up before the newline and was told that nothing ran.
        nl = chunk.find(b"\n")
        end = nl if nl != -1 else len(chunk)
        if len(buf) + end > MAX_LINE_BYTES:
            raise ServalError(f"Request exceeds maximum line size ({MAX_LINE_BYTES} bytes)", code="PAYLOAD_TOO_LARGE")
        buf.extend(chunk[:end])
        if nl != -1:
            return bytes(buf)


def _send(conn: socket.socket, wire: bytes) -> None:
    try:
        conn.sendall(wire)
    except OSError:
        pass


def _drain(conn: socket.socket, deadline: float) -> None:
    try:
        conn.shutdown(socket.SHUT_WR)
        while (left := deadline - time.monotonic()) > 0:
            conn.settimeout(left)
            if not conn.recv(65536):
                break
    except OSError:
        pass


# A call that crashes Resolve can still return to the script, and the process
# exits about 0.1 s later, so the command that made the call answers OK.
_CRASH_TRIGGER_WINDOW_SEC = 10


def _name_crash_trigger(exc: ServalError, previous: Optional[Tuple[str, float, float]]) -> ServalError:
    crash_time = (exc.details or {}).get("crashTime")
    if previous is None or not crash_time:
        return exc
    cmd, started, ended = previous
    try:
        crashed = time.mktime(time.strptime(crash_time, "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return exc
    if not started - 1 <= crashed <= ended + _CRASH_TRIGGER_WINDOW_SEC:
        return exc
    secs = max(0, round(crashed - ended))
    when = f"{secs} s after" if secs else "during or right after"
    return ServalError(
        f"{exc} It crashed {when} the previous command `{cmd}`, so that command likely triggered it even though it reported no crash.",
        code=exc.code,
        fix=exc.fix,
        retryable=exc.retryable,
        details={**(exc.details or {}), "afterCommand": {"cmd": cmd, "secondsAfter": secs}},
    )


@contextlib.contextmanager
def _working_dir(path: Any) -> Iterator[None]:
    if path is not None:
        try:
            if not isinstance(path, str) or not os.path.isabs(path):
                raise ValueError("not an absolute path")
            os.chdir(path)
        except (OSError, ValueError) as exc:
            raise ServalError(
                f"Cannot enter the caller's working directory {path!r}: {exc}",
                code="INVALID_PARAMS",
                fix="Run serval from a directory that exists and that the daemon can enter.",
            ) from exc
    try:
        yield
    finally:
        os.chdir(_NEUTRAL_DIR)


class ServalDaemon:
    def __init__(self, socket_path: str, pid_path: str, mock_module: Optional[str] = None) -> None:
        self.socket_path = socket_path
        self.pid_path = pid_path
        self.lock_path = f"{socket_path}.daemon.lock"
        self.session = ResolveSession(mock_module=mock_module)
        self.started_at = time.time()
        self.request_count = 0
        self.should_stop = False
        self._auth_token: Optional[str] = None
        self._socket_ino: Optional[int] = None
        self._last_command: Optional[Tuple[str, float, float]] = None

    def handle_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        req_id = req.get("id")
        cmd = req.get("cmd")
        args = req.get("args") or {}
        if not isinstance(args, dict):
            return _error_envelope(req_id, ServalError("Request 'args' must be a JSON object", code="INVALID_PARAMS"), _ms_since(t0))

        self.request_count += 1
        try:
            if cmd == "ping":
                data: Any = {
                    "pid": os.getpid(),
                    "socket": self.socket_path,
                    "uptimeSec": round(time.time() - self.started_at, 2),
                    "requests": self.request_count,
                    "resolveCached": self.session.is_connected(),
                    "python": sys.executable,
                }
            elif cmd == "shutdown":
                self.should_stop = True
                data = {"stopping": True, "pid": os.getpid()}
            else:
                with _working_dir(req.get("cwd")), audit_log_context(args.get("auditLog", NOT_SENT)):
                    data = self._dispatch_resolve(cmd, args)
        except Exception as exc:
            if isinstance(exc, ServalError) and exc.code == "TIMEOUT":
                self.should_stop = True
            return _error_envelope(req_id, exc, _ms_since(t0))
        return {"id": req_id, "ok": True, "ms": _ms_since(t0), "data": data}

    def _dispatch_resolve(self, cmd: Any, args: Dict[str, Any]) -> Any:
        command = _COMMANDS.get(cmd) if isinstance(cmd, str) else None
        if command is None:
            raise ServalError(f"Unknown command: {cmd!r}", code="UNKNOWN_COMMAND")
        read_only = command.read_only(args)
        previous = self._last_command
        for attempt in range(2 if read_only else 1):
            try:
                resolve = self.session.get()
            except ServalError as exc:
                raise _name_crash_trigger(exc, previous)
            started = time.time()
            try:
                result = command.run(resolve, args)
            except Exception as exc:
                lost = isinstance(exc, ServalError)
                if lost and exc.code != "CONNECTION_LOST":
                    self._last_command = (cmd, started, time.time())
                    raise
                self.session.invalidate()
                if read_only and attempt == 0:
                    continue
                if read_only:
                    raise
                crash = resolve_crash()
                raise ServalError(
                    f"Resolve connection {'lost' if lost else 'error'} during mutating command {cmd!r}: {exc}"
                    + (f". DaVinci Resolve crashed ({crash['crashTime']}); the crash dump is at the end of {crash['crashLog']}." if crash else ""),
                    code="CONNECTION_LOST",
                    fix="Do not blindly replay writes; run `serval inspect` to verify timeline state first.",
                    retryable=False,
                    details={**((exc.details or {}) if lost else {}), **(crash or {})} or None,
                ) from exc
            self._last_command = (cmd, started, time.time())
            return result

    def _write_file_atomic(self, target_path: str, content: bytes) -> None:
        parent = os.path.dirname(target_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{target_path}.tmp.{os.getpid()}"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, content)
        finally:
            os.close(fd)
        os.replace(tmp_path, target_path)

    def _write_pid_atomic(self) -> None:
        self._write_file_atomic(self.pid_path, f"{os.getpid()}\n".encode("utf-8"))

    def _acquire_lock(self) -> None:
        """Held until this process ends, so at most one daemon per socket is alive."""
        parent = os.path.dirname(self.lock_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        acquire_lock(self.lock_path)

    def _bind(self) -> socket.socket:
        family = socket.AF_INET if sys.platform == "win32" else socket.AF_UNIX
        srv = socket.socket(family, socket.SOCK_STREAM)
        try:
            if sys.platform == "win32":
                self._bind_tcp_endpoint(srv)
            else:
                self._bind_unix_socket(srv)
        except BaseException:
            try:
                srv.close()
            except OSError:
                pass
            raise
        return srv

    def _bind_tcp_endpoint(self, srv: socket.socket) -> None:
        srv.bind(("127.0.0.1", 0))
        port = int(srv.getsockname()[1])
        self._auth_token = secrets.token_hex(32)
        srv.listen(socket.SOMAXCONN)
        srv.settimeout(1.0)
        endpoint_payload = json.dumps(
            {"host": "127.0.0.1", "port": port, "token": self._auth_token, "pid": os.getpid()},
            separators=(",", ":"),
        ).encode("utf-8")
        self._write_file_atomic(self.socket_path, endpoint_payload + b"\n")
        self._write_pid_atomic()

    def _bind_unix_socket(self, srv: socket.socket) -> None:
        old_umask = os.umask(0o077)
        try:
            srv.bind(self.socket_path)
        finally:
            os.umask(old_umask)
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            pass
        self._socket_ino = os.stat(self.socket_path).st_ino
        self._write_pid_atomic()
        srv.listen(socket.SOMAXCONN)
        srv.settimeout(1.0)

    def _owns_endpoint(self) -> bool:
        try:
            if sys.platform == "win32":
                with open(self.socket_path, "r", encoding="utf-8") as fh:
                    return json.load(fh).get("pid") == os.getpid()
            return os.stat(self.socket_path).st_ino == self._socket_ino
        except (OSError, ValueError):
            return False

    def _restore_pid_file(self) -> None:
        # macOS deletes old files in /tmp but keeps sockets, and `daemon stop --force` needs the PID.
        if not os.path.exists(self.pid_path):
            with contextlib.suppress(OSError):
                self._write_pid_atomic()

    def _remove_owned_endpoint(self) -> None:
        try:
            if self._owns_endpoint():
                os.unlink(self.socket_path)
        except OSError:
            pass
        try:
            with open(self.pid_path, "r", encoding="utf-8") as fh:
                cur_pid = fh.read().strip()
            if cur_pid == str(os.getpid()):
                os.unlink(self.pid_path)
        except OSError:
            pass

    def _refuse_backlog(self, srv: socket.socket) -> None:
        stopping = ServalError(
            "The daemon is stopping; this request was not executed", code="DAEMON_STOPPING", retryable=True
        )
        wire = _encode(_error_envelope(None, stopping, 0.0))
        queued: List[socket.socket] = []
        srv.setblocking(False)
        try:
            while True:
                queued.append(srv.accept()[0])
        except OSError:
            pass
        for conn in queued:
            conn.settimeout(0.5)
            _send(conn, wire)
        deadline = time.monotonic() + 0.5
        for conn in queued:
            with conn:
                _drain(conn, deadline)

    def serve(self) -> None:
        self._acquire_lock()
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
        srv = self._bind()

        def _on_signal(_signum: int, _frame: Any) -> None:
            self.should_stop = True

        for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _on_signal)
                except (ValueError, OSError):
                    pass

        try:
            while not self.should_stop:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    if self._owns_endpoint():
                        self._restore_pid_file()
                        continue
                    break  # Nobody can reach this daemon any more, so give up the lock.
                except OSError:
                    break
                try:
                    self._handle_conn(conn)
                except Exception:
                    pass
        finally:
            self._remove_owned_endpoint()
            self._refuse_backlog(srv)
            srv.close()

    def _handle_conn(self, conn: socket.socket) -> None:
        conn_timeout = max(0.05, float(os.environ.get("SERVAL_CONN_TIMEOUT", "30.0")))
        with conn:
            try:
                line = _read_line(conn, conn_timeout)
            except ServalError as exc:
                ms = round(conn_timeout * 1000, 2) if exc.code == "REQUEST_TIMEOUT" else 0.0
                conn.settimeout(conn_timeout)
                _send(conn, _encode(_error_envelope(None, exc, ms)))
                _drain(conn, time.monotonic() + 1.0)
                return
            except OSError:
                return
            if not line:
                return
            conn.settimeout(conn_timeout)
            resp = self._respond(line)
            try:
                wire = _encode(resp)
            except (TypeError, ValueError, RecursionError) as exc:
                failed = ServalError(f"Response serialization failed: {exc}", code="SERIALIZATION_ERROR")
                wire = _encode(_error_envelope(resp.get("id"), failed, resp.get("ms", 0.0)))
            _send(conn, wire)

    def _respond(self, line: bytes) -> Dict[str, Any]:
        try:
            req = json.loads(line.decode("utf-8"), parse_constant=_reject_json_constant)
            if not isinstance(req, dict):
                raise ValueError("Request must be a JSON object")
            if self._auth_token is not None:
                token = req.get("token")
                if not isinstance(token, str) or not hmac.compare_digest(token, self._auth_token):
                    unauthorized = ServalError("Unauthorized: invalid or missing daemon auth token", code="UNAUTHORIZED")
                    return _error_envelope(req.get("id"), unauthorized, 0.0)
        except Exception as exc:
            return _error_envelope(None, ServalError(f"Invalid JSON request: {exc}", code="INVALID_JSON"), 0.0)
        return self.handle_request(req)


def main() -> None:
    parser = argparse.ArgumentParser(prog="serval-daemon")
    parser.add_argument("--socket", required=True)
    parser.add_argument("--pid-file", required=True)
    parser.add_argument("--mock", default=os.environ.get("SERVAL_MOCK_DVR"))
    args = parser.parse_args()

    daemon = ServalDaemon(
        os.path.abspath(args.socket),
        os.path.abspath(args.pid_file),
        mock_module=os.path.abspath(args.mock) if args.mock else None,
    )
    os.chdir(_NEUTRAL_DIR)
    daemon.serve()
    # Run exit handlers for a second at most, then leave without a regular interpreter shutdown: it waits for the threads and
    # objects that scripts left behind, while this process still holds the daemon lock.
    deadline = threading.Timer(1.0, os._exit, (0,))
    deadline.daemon = True
    deadline.start()
    try:
        atexit._run_exitfuncs()
    finally:
        os._exit(0)


if __name__ == "__main__":
    main()
