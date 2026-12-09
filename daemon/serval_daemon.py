#!/usr/bin/env python3
from __future__ import annotations

import argparse
import concurrent.futures
import hmac
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple

if sys.platform == "win32":
    import msvcrt
    fcntl = None
else:
    import fcntl
    msvcrt = None

_DAEMON_DIR = os.path.dirname(os.path.abspath(__file__))
if _DAEMON_DIR not in sys.path:
    sys.path.insert(0, _DAEMON_DIR)

import ops  # noqa: E402
import workflows  # noqa: E402
from resolve_core import ServalError  # noqa: E402


MAX_LINE_BYTES = 8 * 1024 * 1024
MAX_LAN_PROBE_IPS = 4


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name} is not valid JSON")


def _call_with_timeout(fn: Callable[[], Any], timeout: float) -> "concurrent.futures.Future[Any]":
    call = ops.run_in_daemon_thread(fn)
    concurrent.futures.wait([call], timeout=timeout)
    return call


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


def _lan_ipv4s() -> List[str]:
    return _parse_local_ipv4s(primary_only=True)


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

        # Built-in ResolvePython has DaVinciResolveScript pre-configured;
        # fall back to standard macOS / Linux / Windows Developer paths if launched with an external Python.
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
            import DaVinciResolveScript as dvr  # type: ignore
        self._dvr = dvr
        return self._dvr

    def is_connected(self) -> bool:
        return self._resolve is not None

    def invalidate(self) -> None:
        self._resolve = None

    @staticmethod
    def _probe_liveness_sync(handle: Any) -> bool:
        """Invoke actual Resolve RPCs (never rely on `hasattr` on PyRemoteObject)."""
        pm = handle.GetProjectManager()
        if pm is None:
            return False
        for method_name in (
            "GetCurrentProjectLibrary",
            "GetCurrentDatabase",
            "GetCurrentProject",
            "GetProjectListInCurrentFolder",
        ):
            try:
                fn = getattr(pm, method_name)
            except AttributeError:
                continue
            if not callable(fn):
                continue
            try:
                res = fn()
            except (AttributeError, TypeError):
                continue
            if res is not None:
                return True
        return False

    @classmethod
    def _check_liveness(cls, handle: Any, *, timeout: float = 5.0) -> bool:
        probe = _call_with_timeout(lambda: cls._probe_liveness_sync(handle), timeout=timeout)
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

        local_call = _call_with_timeout(lambda: dvr.scriptapp("Resolve"), timeout=handshake_timeout)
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

        # 2. macOS LAN-IP fallback (Resolve occasionally binds scripting IPC to LAN IP)
        if not self._mock_module and sys.platform == "darwin":
            lan_timeout = min(2.0, handshake_timeout)
            for ip in _lan_ipv4s():
                h = _settled_value(_call_with_timeout(lambda addr=ip: dvr.scriptapp("Resolve", addr), timeout=lan_timeout))
                if h is not None:
                    return h
            pinghosts = getattr(dvr, "pinghosts", None)
            if callable(pinghosts):
                hosts = _settled_value(_call_with_timeout(lambda: pinghosts(""), timeout=lan_timeout))
                if isinstance(hosts, dict):
                    local_ips, local_names = _local_host_identities()
                    for key, info in hosts.items():
                        if not isinstance(info, dict) or "Resolve" not in str(info.get("Hosts", "")):
                            continue
                        ip = str(info.get("IP", "") or "").strip()
                        if not ip:
                            continue
                        host_label = str(info.get("HostName") or info.get("Name") or key or "").strip().lower()
                        is_local_ip = ip in local_ips or ip.startswith("127.")
                        if not is_local_ip:
                            continue
                        if host_label and host_label not in local_names and host_label != ip and not ip.startswith("127."):
                            if host_label.split(".")[0] not in local_names:
                                continue
                        h = _settled_value(_call_with_timeout(lambda addr=ip: dvr.scriptapp("Resolve", addr), timeout=lan_timeout))
                        if h is not None:
                            return h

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


class Command(NamedTuple):
    run: Callable[[Any, Dict[str, Any]], Any]
    read_only: bool


_COMMANDS: Dict[str, Command] = {
    "status": Command(lambda resolve, args: ops.cmd_status(resolve), True),
    "inspect": Command(ops.cmd_inspect, True),
    "audit": Command(workflows.op_conform_audit, True),
    "frame": Command(ops.cmd_frame, True),
    "thumbs": Command(ops.cmd_thumbs, True),
    "diff": Command(ops.cmd_diff, True),
    "do": Command(ops.cmd_do, False),
    "exec": Command(ops.cmd_exec, False),
}


def _ms_since(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 2)


def _error_envelope(req_id: Any, exc: BaseException, ms: float) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"id": req_id, "ok": False, "ms": ms, "error": str(exc)}
    if isinstance(exc, ServalError):
        payload["errorDetail"] = exc.to_dict()
    return payload


def _encode(resp: Dict[str, Any], pretty: bool) -> bytes:
    if pretty:
        text = json.dumps(resp, ensure_ascii=False, indent=2, allow_nan=False)
    else:
        text = json.dumps(resp, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return (text + "\n").encode("utf-8")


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
            return bytes(buf)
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


def _drain(conn: socket.socket) -> None:
    try:
        conn.shutdown(socket.SHUT_WR)
        end = time.monotonic() + 1.0
        while (left := end - time.monotonic()) > 0:
            conn.settimeout(left)
            if not conn.recv(65536):
                break
    except OSError:
        pass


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
                data = self._dispatch_resolve(cmd, args)
        except Exception as exc:
            if isinstance(exc, ServalError) and exc.code == "TIMEOUT":
                self.should_stop = True
            return _error_envelope(req_id, exc, _ms_since(t0))
        return {"id": req_id, "ok": True, "ms": _ms_since(t0), "data": data}

    def _dispatch_resolve(self, cmd: Any, args: Dict[str, Any]) -> Any:
        command = _COMMANDS.get(cmd) if isinstance(cmd, str) else None
        read_only = command is not None and (command.read_only or (cmd == "do" and bool(args.get("dry_run", False))))
        for attempt in range(2 if read_only else 1):
            resolve = self.session.get()
            try:
                if command is None:
                    raise ServalError(f"Unknown command: {cmd!r}", code="UNKNOWN_COMMAND")
                return command.run(resolve, args)
            except Exception as exc:
                lost = isinstance(exc, ServalError)
                if lost and exc.code != "CONNECTION_LOST":
                    raise
                self.session.invalidate()
                if read_only and attempt == 0:
                    continue
                if read_only:
                    raise
                raise ServalError(
                    f"Resolve connection {'lost' if lost else 'error'} during mutating command {cmd!r}: {exc}",
                    code="CONNECTION_LOST",
                    fix="Do not blindly replay writes; run `serval inspect` to verify timeline state first.",
                    retryable=False,
                    details=exc.details if lost else None,
                ) from exc

    def _is_socket_live(self) -> bool:
        if not os.path.exists(self.socket_path):
            return False
        if sys.platform == "win32":
            try:
                with open(self.socket_path, "r", encoding="utf-8") as fh:
                    info = json.load(fh)
                port = int(info.get("port", 0))
                if port <= 0 or port > 65535:
                    return False
                probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    probe.settimeout(0.5)
                    probe.connect(("127.0.0.1", port))
                    return True
                finally:
                    probe.close()
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                return False
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.5)
            probe.connect(self.socket_path)
            return True
        except OSError:
            return False
        finally:
            try:
                probe.close()
            except OSError:
                pass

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

    def _acquire_lock(self) -> int:
        parent = os.path.dirname(self.lock_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif msvcrt is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        return fd

    @staticmethod
    def _release_lock(fd: Optional[int]) -> None:
        if fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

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
        srv.listen(32)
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
        srv.listen(32)
        srv.settimeout(1.0)

    def _remove_owned_endpoint(self) -> None:
        try:
            if sys.platform == "win32":
                with open(self.socket_path, "r", encoding="utf-8") as fh:
                    owned = json.load(fh).get("pid") == os.getpid()
            else:
                owned = self._socket_ino is not None and os.stat(self.socket_path).st_ino == self._socket_ino
            if owned:
                os.unlink(self.socket_path)
        except (OSError, ValueError, TypeError):
            pass
        try:
            with open(self.pid_path, "r", encoding="utf-8") as fh:
                cur_pid = fh.read().strip()
            if cur_pid == str(os.getpid()):
                os.unlink(self.pid_path)
        except OSError:
            pass

    def serve(self) -> None:
        parent = os.path.dirname(self.socket_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

        lock_fd = self._acquire_lock()
        try:
            if self._is_socket_live():
                return
            if os.path.exists(self.socket_path):
                try:
                    os.unlink(self.socket_path)
                except OSError:
                    pass
            srv = self._bind()
        finally:
            self._release_lock(lock_fd)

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
                    continue
                except OSError:
                    break
                try:
                    self._handle_conn(conn)
                except Exception:
                    pass
        finally:
            try:
                srv.close()
            except OSError:
                pass
            cleanup_lock: Optional[int] = None
            try:
                cleanup_lock = self._acquire_lock()
                self._remove_owned_endpoint()
            finally:
                self._release_lock(cleanup_lock)

    def _handle_conn(self, conn: socket.socket) -> None:
        conn_timeout = max(0.05, float(os.environ.get("SERVAL_CONN_TIMEOUT", "30.0")))
        with conn:
            try:
                line = _read_line(conn, conn_timeout)
            except ServalError as exc:
                ms = round(conn_timeout * 1000, 2) if exc.code == "REQUEST_TIMEOUT" else 0.0
                conn.settimeout(conn_timeout)
                _send(conn, _encode(_error_envelope(None, exc, ms), pretty=False))
                _drain(conn)
                return
            except OSError:
                return
            if not line:
                return
            conn.settimeout(conn_timeout)
            resp, pretty = self._respond(line)
            try:
                wire = _encode(resp, pretty)
            except (TypeError, ValueError) as exc:
                failed = ServalError(f"Response serialization failed: {exc}", code="SERIALIZATION_ERROR")
                wire = _encode(_error_envelope(resp.get("id"), failed, resp.get("ms", 0.0)), pretty=False)
            _send(conn, wire)

    def _respond(self, line: bytes) -> Tuple[Dict[str, Any], bool]:
        try:
            req = json.loads(line.decode("utf-8"), parse_constant=_reject_json_constant)
            if not isinstance(req, dict):
                raise ValueError("Request must be a JSON object")
            if self._auth_token is not None:
                token = req.get("token")
                if not isinstance(token, str) or not hmac.compare_digest(token, self._auth_token):
                    unauthorized = ServalError("Unauthorized: invalid or missing daemon auth token", code="UNAUTHORIZED")
                    return _error_envelope(req.get("id"), unauthorized, 0.0), False
            return self.handle_request(req), bool(req.get("pretty", False))
        except Exception as exc:
            return _error_envelope(None, ServalError(f"Invalid JSON request: {exc}", code="INVALID_JSON"), 0.0), False


def main() -> int:
    if sys.platform == "win32":
        state_dir = os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(), "serval")
        default_sock = os.path.join(state_dir, "serval.endpoint")
        default_pid = os.path.join(state_dir, "serval.pid")
    else:
        uid = os.getuid()
        default_sock = f"/tmp/serval-{uid}.sock"
        default_pid = f"/tmp/serval-{uid}.pid"
    parser = argparse.ArgumentParser(prog="serval-daemon")
    parser.add_argument("--socket", default=os.environ.get("SERVAL_SOCKET", default_sock))
    parser.add_argument("--pid-file", default=os.environ.get("SERVAL_PID", default_pid))
    parser.add_argument("--mock", default=os.environ.get("SERVAL_MOCK_DVR"))
    args = parser.parse_args()

    daemon = ServalDaemon(args.socket, args.pid_file, mock_module=args.mock)
    daemon.serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
