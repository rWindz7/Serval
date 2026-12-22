use std::env;
use std::ffi::OsString;
use std::fs::{self, File, OpenOptions};
use std::io;
#[cfg(unix)]
use std::os::fd::AsRawFd;
#[cfg(unix)]
use std::os::unix::fs::OpenOptionsExt;
#[cfg(unix)]
use std::os::unix::process::CommandExt;
#[cfg(windows)]
use std::os::windows::fs::OpenOptionsExt;
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use crate::audit::audit_log_path;
use crate::config::env_nonempty;
use crate::error::CliError;
use crate::ipc::{self, connect_endpoint, ClientConn, BUSY_FIX};
use crate::json::{self, Obj};
use crate::output::Reply;

#[cfg(unix)]
const DEFAULT_RESOLVE_PYTHONS: &[&str] = &[
    "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Applications/ResolvePython",
    "/opt/resolve/bin/ResolvePython",
];

#[cfg(unix)]
const LOCK_EX: i32 = 2;
#[cfg(unix)]
const SIGTERM: i32 = 15;
#[cfg(unix)]
const SIGKILL: i32 = 9;
#[cfg(unix)]
const EPERM: i32 = 1;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
#[cfg(windows)]
const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
#[cfg(windows)]
const STD_INPUT_HANDLE: u32 = (-10i32) as u32;
#[cfg(windows)]
const STD_OUTPUT_HANDLE: u32 = (-11i32) as u32;
#[cfg(windows)]
const STD_ERROR_HANDLE: u32 = (-12i32) as u32;
#[cfg(windows)]
const HANDLE_FLAG_INHERIT: u32 = 0x0000_0001;
#[cfg(windows)]
const ERROR_SHARING_VIOLATION: i32 = 32;

/// How long a daemon that should accept a connection, or exit, may take to do it.
const GRACE: Duration = Duration::from_secs(3);

#[cfg(windows)]
extern "system" {
    fn GetStdHandle(n_std_handle: u32) -> isize;
    fn SetHandleInformation(h_object: isize, dw_mask: u32, dw_flags: u32) -> i32;
}

#[cfg(windows)]
fn disable_std_handle_inheritance() {
    for h_id in [STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE] {
        let h = unsafe { GetStdHandle(h_id) };
        if h != 0 && h != -1 {
            unsafe {
                SetHandleInformation(h, HANDLE_FLAG_INHERIT, 0);
            }
        }
    }
}

#[cfg(windows)]
fn strip_win_verbatim(p: PathBuf) -> PathBuf {
    let s = p.to_string_lossy();
    if let Some(rest) = s.strip_prefix(r"\\?\") {
        if !rest.starts_with("UNC\\") {
            return PathBuf::from(rest);
        }
    }
    p
}

#[cfg(target_os = "macos")]
const O_NOFOLLOW: i32 = 0x0100;
#[cfg(all(target_os = "linux", any(target_arch = "aarch64", target_arch = "arm")))]
const O_NOFOLLOW: i32 = 0x10000;
#[cfg(all(
    target_os = "linux",
    not(any(target_arch = "aarch64", target_arch = "arm"))
))]
const O_NOFOLLOW: i32 = 0x20000;
#[cfg(all(unix, not(any(target_os = "macos", target_os = "linux"))))]
const O_NOFOLLOW: i32 = 0;

#[cfg(unix)]
extern "C" {
    fn flock(fd: i32, operation: i32) -> i32;
    fn kill(pid: i32, sig: i32) -> i32;
}

#[cfg(unix)]
const SOCKET_EXT: &str = "sock";
#[cfg(windows)]
const SOCKET_EXT: &str = "endpoint";

fn default_state_path(ext: &str) -> PathBuf {
    #[cfg(unix)]
    {
        PathBuf::from(format!("/tmp/serval-{}.{ext}", ipc::uid()))
    }
    #[cfg(windows)]
    {
        env_nonempty("LOCALAPPDATA")
            .map(PathBuf::from)
            .unwrap_or_else(env::temp_dir)
            .join("serval")
            .join(format!("serval.{ext}"))
    }
}

fn state_path(var: &str, ext: &str) -> PathBuf {
    env_nonempty(var).map_or_else(|| default_state_path(ext), PathBuf::from)
}

fn with_suffix(path: &Path, suffix: &str) -> PathBuf {
    let mut os = OsString::from(path.as_os_str());
    os.push(suffix);
    PathBuf::from(os)
}

pub fn socket_path() -> PathBuf {
    state_path("SERVAL_SOCKET", SOCKET_EXT)
}

/// A daemon on its own socket gets its own PID file, never the default daemon's.
fn pid_path_from(pid_file: Option<String>, sock: Option<String>) -> PathBuf {
    match (pid_file, sock) {
        (Some(path), _) => PathBuf::from(path),
        (None, Some(sock)) => with_suffix(Path::new(&sock), ".pid"),
        (None, None) => default_state_path("pid"),
    }
}

fn pid_path() -> PathBuf {
    pid_path_from(env_nonempty("SERVAL_PID"), env_nonempty("SERVAL_SOCKET"))
}

pub fn log_path() -> PathBuf {
    state_path("SERVAL_LOG", "log")
}

fn create_parent_dir(path: &Path) {
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        let _ = fs::create_dir_all(parent);
    }
}

pub fn find_daemon_script() -> Result<PathBuf, String> {
    if let Some(p) = env_nonempty("SERVAL_DAEMON").map(PathBuf::from) {
        return if p.is_file() {
            Ok(p)
        } else {
            Err(format!("SERVAL_DAEMON is not a file: {}", p.display()))
        };
    }
    if let Ok(exe) = env::current_exe() {
        let resolved = fs::canonicalize(&exe).unwrap_or(exe);
        #[cfg(windows)]
        let resolved = strip_win_verbatim(resolved);
        for dir in resolved.ancestors().skip(1).take(6) {
            let candidate = dir.join("daemon").join("serval_daemon.py");
            if candidate.is_file() {
                return Ok(candidate);
            }
        }
    }
    #[cfg(debug_assertions)]
    {
        let compiled_fallback = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("daemon")
            .join("serval_daemon.py");
        if compiled_fallback.is_file() {
            return Ok(compiled_fallback);
        }
    }
    Err("Cannot locate daemon/serval_daemon.py (set SERVAL_DAEMON)".into())
}

pub fn find_python() -> String {
    if let Some(p) = env_nonempty("SERVAL_PYTHON") {
        return p;
    }
    #[cfg(windows)]
    {
        [
            crate::config::win_resolve_dir()
                .join("ResolvePython")
                .join("ResolvePython.exe"),
            PathBuf::from(
                r"C:\Program Files\Blackmagic Design\DaVinci Resolve\ResolvePython\ResolvePython.exe",
            ),
        ]
        .into_iter()
        .find(|p| p.exists())
        .map_or_else(|| "python".to_string(), |p| p.display().to_string())
    }
    #[cfg(unix)]
    {
        DEFAULT_RESOLVE_PYTHONS
            .iter()
            .copied()
            .find(|p| Path::new(p).exists())
            .unwrap_or("python3")
            .to_string()
    }
}

/// The OS releases the lock when this process ends, however it ends.
struct FlockGuard {
    _file: File,
}

impl FlockGuard {
    #[cfg(unix)]
    fn acquire(sock: &Path) -> Result<Self, String> {
        let lock_path = with_suffix(sock, ".lock");
        create_parent_dir(&lock_path);
        let file = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .mode(0o600)
            .custom_flags(O_NOFOLLOW)
            .open(&lock_path)
            .map_err(|e| format!("Failed to open lockfile {}: {e}", lock_path.display()))?;
        let fd = file.as_raw_fd();
        loop {
            let rc = unsafe { flock(fd, LOCK_EX) };
            if rc == 0 {
                return Ok(Self { _file: file });
            }
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(format!("Failed to lock {}: {err}", lock_path.display()));
        }
    }

    #[cfg(windows)]
    fn acquire(sock: &Path) -> Result<Self, String> {
        let lock_path = with_suffix(sock, ".lock");
        create_parent_dir(&lock_path);
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            let opened = OpenOptions::new()
                .create(true)
                .truncate(true)
                .write(true)
                .share_mode(0)
                .open(&lock_path);
            match opened {
                Ok(file) => return Ok(Self { _file: file }),
                Err(e)
                    if e.raw_os_error() == Some(ERROR_SHARING_VIOLATION)
                        && Instant::now() < deadline =>
                {
                    thread::sleep(Duration::from_millis(20));
                }
                Err(e) => return Err(format!("Failed to lock {}: {e}", lock_path.display())),
            }
        }
    }
}

fn read_pid_file(path: &Path) -> Option<i32> {
    let text = fs::read_to_string(path).ok()?;
    text.trim().parse::<i32>().ok().filter(|pid| *pid > 1)
}

fn process_alive(pid: i32) -> bool {
    if pid <= 1 {
        return false;
    }
    #[cfg(unix)]
    {
        let rc = unsafe { kill(pid, 0) };
        if rc == 0 {
            return true;
        }
        io::Error::last_os_error().raw_os_error() == Some(EPERM)
    }
    #[cfg(windows)]
    {
        Command::new("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH", "/FO", "CSV"])
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .output()
            .map(|o| {
                o.status.success()
                    && String::from_utf8_lossy(&o.stdout).contains(&format!("\"{pid}\""))
            })
            .unwrap_or(false)
    }
}

fn kill_process(pid: i32) {
    #[cfg(unix)]
    unsafe {
        kill(pid, SIGKILL);
    }
    #[cfg(windows)]
    {
        let _ = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
}

fn spawn_failed(message: String) -> CliError {
    CliError::new("DAEMON_SPAWN_FAILED", message, false, None)
}

/// Keeps a process that outlives this one clear of our process group and output pipes. A caller
/// such as Python, Node or an agent shell would otherwise wait for it to close them.
pub fn detach(cmd: &mut Command) {
    #[cfg(unix)]
    {
        cmd.process_group(0);
    }
    #[cfg(windows)]
    {
        disable_std_handle_inheritance();
        cmd.creation_flags(CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP);
    }
}

fn spawn_daemon(sock: &Path, pid: &Path, log: &Path) -> Result<ClientConn, CliError> {
    let script = find_daemon_script().map_err(spawn_failed)?;
    let python = find_python();
    create_parent_dir(log);
    let mut log_opts = OpenOptions::new();
    log_opts.create(true).append(true);
    #[cfg(unix)]
    {
        log_opts.mode(0o600).custom_flags(O_NOFOLLOW);
    }
    let log_file = log_opts
        .open(log)
        .map_err(|e| spawn_failed(format!("Failed to open log {}: {e}", log.display())))?;
    let log_err = log_file
        .try_clone()
        .map_err(|e| spawn_failed(format!("Failed to clone log fd: {e}")))?;

    let mut cmd = Command::new(&python);
    cmd.arg("-u")
        .arg(&script)
        .arg("--socket")
        .arg(sock)
        .arg("--pid-file")
        .arg(pid)
        .env(
            "SERVAL_AUDIT_LOG",
            audit_log_path().map_or_else(|| OsString::from("off"), PathBuf::into_os_string),
        )
        .stdin(Stdio::null())
        .stdout(Stdio::from(log_file))
        .stderr(Stdio::from(log_err));
    detach(&mut cmd);

    let mut child = cmd
        .spawn()
        .map_err(|e| spawn_failed(format!("Failed to spawn daemon with '{python}': {e}")))?;

    let deadline = Instant::now() + Duration::from_secs(8);
    while Instant::now() < deadline {
        if let Ok(conn) = connect_endpoint(sock) {
            return Ok(conn);
        }
        if let Ok(Some(status)) = child.try_wait() {
            return Err(spawn_failed(format!(
                "Serval daemon exited prematurely ({status}) before binding {} (see {})",
                sock.display(),
                log.display()
            )));
        }
        thread::sleep(Duration::from_millis(15));
    }

    let _ = child.kill();
    let _ = child.wait();
    if let Some(running) = live_daemon_pid(sock) {
        return Err(daemon_busy(running, "make way for a new one"));
    }
    Err(CliError::new(
        "DAEMON_NOT_RUNNING",
        format!(
            "Serval daemon did not become ready at {} within 8s (see {})",
            sock.display(),
            log.display()
        ),
        true,
        None,
    ))
}

pub fn rpc(cmd: &str, args_json: &str, timeout_secs: u64) -> Result<Reply, CliError> {
    ipc::call(connect_or_spawn()?, cmd, args_json, timeout_secs)
}

pub fn rpc_no_spawn(cmd: &str, args_json: &str, timeout_secs: u64) -> Result<Reply, CliError> {
    let sock = socket_path();
    let conn = connect_if_running(&sock)?.ok_or_else(|| {
        CliError::new(
            "DAEMON_NOT_RUNNING",
            format!("Serval daemon is not running at {}", sock.display()),
            true,
            None,
        )
    })?;
    ipc::call(conn, cmd, args_json, timeout_secs)
}

fn daemon_busy(pid: i32, what: &str) -> CliError {
    CliError::new(
        "DAEMON_BUSY",
        format!("Serval daemon (pid {pid}) is busy and did not {what} in time"),
        true,
        Some(BUSY_FIX),
    )
}

/// `None` means that no daemon serves `sock`. A live daemon also refuses connections while its
/// queue is full or while it shuts down.
fn connect_if_running(sock: &Path) -> Result<Option<ClientConn>, CliError> {
    let deadline = Instant::now() + GRACE;
    loop {
        match connect_endpoint(sock).map_err(|e| (e.kind(), e)) {
            Ok(conn) => return Ok(Some(conn)),
            Err((io::ErrorKind::NotFound, _)) => return Ok(None),
            Err((io::ErrorKind::ConnectionRefused, _)) => {}
            Err((_, e)) => {
                return Err(CliError::new(
                    "DAEMON_CONNECTION_FAILED",
                    e.to_string(),
                    false,
                    None,
                ))
            }
        }
        let Some(pid) = live_daemon_pid(sock) else {
            return Ok(None);
        };
        if Instant::now() >= deadline {
            return Err(daemon_busy(pid, "accept the connection"));
        }
        thread::sleep(Duration::from_millis(100));
    }
}

fn connect_or_spawn() -> Result<ClientConn, CliError> {
    let sock = socket_path();
    if let Some(conn) = connect_if_running(&sock)? {
        return Ok(conn);
    }
    let _guard = FlockGuard::acquire(&sock).map_err(spawn_failed)?;
    if let Some(conn) = connect_if_running(&sock)? {
        return Ok(conn);
    }
    spawn_daemon(&sock, &pid_path(), &log_path())
}

fn is_daemon_cmdline(cmdline: &str, custom_script_name: &str, sock: &Path) -> bool {
    let has_script = cmdline.contains("serval_daemon.py")
        || (!custom_script_name.is_empty() && cmdline.contains(custom_script_name));
    let serves_sock = cmdline.split_once("--socket ").is_some_and(|(_, rest)| {
        rest.trim_start_matches('"')
            .strip_prefix(&*sock.to_string_lossy())
            .is_some_and(|tail| !tail.starts_with(|c: char| c != '"' && !c.is_whitespace()))
    });
    has_script && serves_sock
}

fn is_daemon_process(pid: i32, sock: &Path) -> bool {
    if !process_alive(pid) {
        return false;
    }
    #[cfg(unix)]
    let output = Command::new("ps")
        .args(["-ww", "-p", &pid.to_string(), "-o", "args="])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output();
    #[cfg(windows)]
    let output = Command::new("powershell")
        .args([
            "-NoProfile",
            "-Command",
            &format!(
                "[Console]::OutputEncoding = [Text.Encoding]::UTF8; \
                 (Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\").CommandLine"
            ),
        ])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output();
    let Ok(output) = output else {
        return false;
    };
    if !output.status.success() {
        return false;
    }
    let cmdline = String::from_utf8_lossy(&output.stdout);
    let custom_name = env_nonempty("SERVAL_DAEMON")
        .and_then(|p| {
            Path::new(&p)
                .file_name()
                .map(|n| n.to_string_lossy().into_owned())
        })
        .unwrap_or_default();
    is_daemon_cmdline(&cmdline, &custom_name, sock)
}

fn live_daemon_pid(sock: &Path) -> Option<i32> {
    read_pid_file(&pid_path()).filter(|pid| is_daemon_process(*pid, sock))
}

fn pid_field(obj: &json::Json) -> Option<i32> {
    obj.get("pid")?.raw()?.parse().ok().filter(|pid| *pid > 1)
}

/// A crashed daemon leaves its endpoint file behind, and another program can get the same port.
#[cfg(windows)]
fn remove_stale_endpoint(sock: &Path) {
    let Ok(_guard) = FlockGuard::acquire(sock) else {
        return;
    };
    let owner = fs::read_to_string(sock)
        .ok()
        .and_then(|text| pid_field(&json::parse(&text).ok()?));
    if !owner.is_some_and(|pid| is_daemon_process(pid, sock)) {
        let _ = fs::remove_file(sock);
    }
}

fn exited(pid: i32, sock: &Path) -> bool {
    let deadline = Instant::now() + GRACE;
    while Instant::now() < deadline {
        if !process_alive(pid) {
            return true;
        }
        thread::sleep(Duration::from_millis(15));
    }
    !is_daemon_process(pid, sock)
}

fn pid_of_reply(reply: &Reply) -> Option<i32> {
    pid_field(json::parse(&reply.body).ok()?.get("data")?)
}

/// Without `force`, a daemon that is running a command is left to finish it. Also returns the
/// signal it took to end a daemon that did not answer the shutdown request.
fn stop(force: bool) -> Result<(Reply, Option<&'static str>), CliError> {
    let sock = socket_path();
    let pid_from_file = read_pid_file(&pid_path());
    let asked = rpc_no_spawn("shutdown", "{}", 5);
    let agreed = asked.as_ref().is_ok_and(|reply| reply.ok);
    let pid = if agreed {
        asked.as_ref().ok().and_then(pid_of_reply).or(pid_from_file)
    } else {
        pid_from_file.filter(|pid| is_daemon_process(*pid, &sock))
    };
    let Some(pid) = pid else {
        #[cfg(windows)]
        remove_stale_endpoint(&sock);
        return asked.map(|reply| (reply, None));
    };

    let mut signal = None;
    #[cfg(unix)]
    if !agreed {
        unsafe { kill(pid, SIGTERM) };
        signal = Some("SIGTERM");
    }
    if !exited(pid, &sock) {
        if !force {
            return Err(daemon_busy(pid, "exit"));
        }
        kill_process(pid);
        signal = Some("SIGKILL");
        if !exited(pid, &sock) {
            return Err(daemon_busy(pid, "exit after SIGKILL"));
        }
    }
    if agreed && signal.is_none() {
        return asked.map(|reply| (reply, None));
    }
    let mut data = Obj::default().raw("stopping", true).raw("pid", pid);
    if let Some(signal) = signal {
        data = data.str("escalated", signal);
    }
    let data = data.raw("exited", true).build();
    let body = Obj::default().raw("ok", true).raw("data", data).build();
    Ok((Reply { body, ok: true }, signal))
}

pub fn stop_daemon(force: bool) -> Result<Reply, CliError> {
    stop(force).map(|(reply, _)| reply)
}

pub fn restart_daemon(force: bool) -> Result<Reply, CliError> {
    let signal = match stop(force) {
        Ok((_, signal)) => signal,
        Err(e) if e.code == "DAEMON_BUSY" => return Err(e),
        Err(_) => None,
    };
    let mut reply = rpc("ping", "{}", 10)?;
    if let Some(signal) = signal {
        let escalated = format!("\"data\":{{\"escalated\":\"{signal}\",");
        reply.body = reply.body.replacen("\"data\":{", &escalated, 1);
    }
    Ok(reply)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missing_daemon_is_daemon_not_running() {
        env::set_var(
            "SERVAL_SOCKET",
            env::temp_dir().join("serval-test-missing.sock"),
        );
        let err = rpc_no_spawn("ping", "{}", 1).unwrap_err();
        assert_eq!(err.code, "DAEMON_NOT_RUNNING", "{}", err.message);
        assert!(err.retryable);
        assert!(err.fix.is_none());
    }

    #[test]
    fn daemon_cmdline_matcher_needs_the_script_and_this_socket() {
        let ours = |cmdline: &str, script| is_daemon_cmdline(cmdline, script, Path::new("/tmp/s"));
        assert!(ours(
            "/opt/resolve/bin/ResolvePython -u /repo/daemon/serval_daemon.py --socket /tmp/s --pid-file /tmp/s.pid",
            ""
        ));
        assert!(ours(
            "python3 -u /custom/my_daemon.py --socket /tmp/s\n",
            "my_daemon.py"
        ));
        assert!(ours(
            r#""C:\Python\python.exe" -u C:\daemon\serval_daemon.py --socket "/tmp/s" --pid-file p"#,
            ""
        ));
        assert!(!ours(
            "python3 -u /repo/daemon/serval_daemon.py --socket /tmp/s2 --pid-file /tmp/s",
            ""
        ));
        assert!(!ours("python3 -c import time; time.sleep(30)", ""));
        assert!(!ours("vim daemon/serval_daemon.py", ""));
        assert!(!ours("/usr/bin/ssh --socket /tmp/s", ""));
    }

    #[test]
    fn daemons_on_different_sockets_never_share_a_default_pid_file() {
        let path = |pid: Option<&str>, sock: Option<&str>| {
            pid_path_from(pid.map(String::from), sock.map(String::from))
        };
        assert_eq!(
            path(None, Some("/tmp/a.sock")),
            Path::new("/tmp/a.sock.pid")
        );
        assert_eq!(
            path(Some("/tmp/x"), Some("/tmp/a.sock")),
            Path::new("/tmp/x")
        );
        assert_eq!(path(None, None), default_state_path("pid"));
    }

    #[cfg(unix)]
    #[test]
    fn detached_process_leads_its_own_group() {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", "ps -o pgid= -p $$; echo $$"]);
        detach(&mut cmd);
        let out = String::from_utf8(cmd.output().unwrap().stdout).unwrap();
        let ids: Vec<&str> = out.split_whitespace().collect();
        assert_eq!(ids[0], ids[1]);
    }
}
