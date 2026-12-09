use std::env;
use std::ffi::OsString;
use std::fs::{self, File, OpenOptions};
use std::io;
#[cfg(windows)]
use std::io::Write;
#[cfg(unix)]
use std::os::fd::AsRawFd;
#[cfg(unix)]
use std::os::unix::fs::OpenOptionsExt;
#[cfg(unix)]
use std::os::unix::process::CommandExt;
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use crate::audit::audit_log_path;
use crate::config::env_nonempty;
use crate::error::CliError;
use crate::ipc::{self, connect_endpoint, ClientConn};
use crate::json;
use crate::output::{Output, Reply};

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
const EPERM: i32 = 1;
#[cfg(unix)]
const ESRCH: i32 = 3;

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
    fn getuid() -> u32;
    fn flock(fd: i32, operation: i32) -> i32;
    fn kill(pid: i32, sig: i32) -> i32;
}

#[cfg(unix)]
const SOCKET_EXT: &str = "sock";
#[cfg(windows)]
const SOCKET_EXT: &str = "endpoint";

fn state_path(var: &str, ext: &str) -> PathBuf {
    if let Some(p) = env_nonempty(var) {
        return PathBuf::from(p);
    }
    #[cfg(unix)]
    {
        PathBuf::from(format!("/tmp/serval-{}.{ext}", unsafe { getuid() }))
    }
    #[cfg(windows)]
    {
        env::var("LOCALAPPDATA")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(env::temp_dir)
            .join("serval")
            .join(format!("serval.{ext}"))
    }
}

pub fn socket_path() -> PathBuf {
    state_path("SERVAL_SOCKET", SOCKET_EXT)
}

pub fn pid_path() -> PathBuf {
    state_path("SERVAL_PID", "pid")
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
        if p.is_file() {
            return Ok(p);
        }
    }
    if let Ok(exe) = env::current_exe() {
        let resolved = fs::canonicalize(&exe).unwrap_or(exe);
        #[cfg(windows)]
        let resolved = strip_win_verbatim(resolved);
        let mut dir = resolved.parent();
        for _ in 0..6 {
            if let Some(d) = dir {
                let candidate = d.join("daemon").join("serval_daemon.py");
                if candidate.is_file() {
                    return Ok(candidate);
                }
                dir = d.parent();
            } else {
                break;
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
        let prog_files = env::var("PROGRAMFILES").unwrap_or_else(|_| r"C:\Program Files".into());
        let win_candidates = [
            PathBuf::from(&prog_files)
                .join("Blackmagic Design")
                .join("DaVinci Resolve")
                .join("ResolvePython")
                .join("ResolvePython.exe"),
            PathBuf::from(
                r"C:\Program Files\Blackmagic Design\DaVinci Resolve\ResolvePython\ResolvePython.exe",
            ),
        ];
        for candidate in &win_candidates {
            if candidate.exists() {
                return candidate.display().to_string();
            }
        }
        "python".to_string()
    }
    #[cfg(unix)]
    {
        for candidate in DEFAULT_RESOLVE_PYTHONS {
            if Path::new(candidate).exists() {
                return (*candidate).to_string();
            }
        }
        "python3".to_string()
    }
}

fn lock_path_for(sock: &Path) -> PathBuf {
    let mut os = OsString::from(sock.as_os_str());
    os.push(".lock");
    PathBuf::from(os)
}

#[cfg(windows)]
const STALE_LOCK_AGE: Duration = Duration::from_secs(15);

#[cfg(unix)]
struct FlockGuard {
    _file: File,
}

#[cfg(unix)]
impl FlockGuard {
    fn acquire(sock: &Path) -> Result<Self, String> {
        let lock_path = lock_path_for(sock);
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
}

#[cfg(windows)]
struct FlockGuard {
    lock_path: PathBuf,
    _file: File,
}

#[cfg(windows)]
impl FlockGuard {
    fn acquire(sock: &Path) -> Result<Self, String> {
        let lock_path = lock_path_for(sock);
        create_parent_dir(&lock_path);
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            match OpenOptions::new()
                .create_new(true)
                .write(true)
                .open(&lock_path)
            {
                Ok(mut f) => {
                    let _ = writeln!(f, "{}", std::process::id());
                    return Ok(Self {
                        lock_path,
                        _file: f,
                    });
                }
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
                    if let Ok(meta) = fs::metadata(&lock_path) {
                        if let Ok(modified) = meta.modified() {
                            if modified
                                .elapsed()
                                .map(|age| age > STALE_LOCK_AGE)
                                .unwrap_or(false)
                            {
                                let _ = fs::remove_file(&lock_path);
                                continue;
                            }
                        }
                    }
                    if Instant::now() >= deadline {
                        return Err(format!(
                            "Timed out waiting for lockfile {}",
                            lock_path.display()
                        ));
                    }
                    thread::sleep(Duration::from_millis(20));
                }
                Err(e) => {
                    return Err(format!(
                        "Failed to create lockfile {}: {e}",
                        lock_path.display()
                    ));
                }
            }
        }
    }
}

#[cfg(windows)]
impl Drop for FlockGuard {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.lock_path);
    }
}

fn read_pid_file(path: &Path) -> Option<i32> {
    let text = fs::read_to_string(path).ok()?;
    let pid = text.trim().parse::<i32>().ok()?;
    if pid > 1 {
        Some(pid)
    } else {
        None
    }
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
        match io::Error::last_os_error().raw_os_error() {
            Some(EPERM) => true,
            Some(ESRCH) => false,
            _ => false,
        }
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

fn terminate_process(pid: i32) {
    #[cfg(unix)]
    unsafe {
        kill(pid, SIGTERM);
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

fn wait_for_exit(pid: i32, max_wait: Duration) -> bool {
    let deadline = Instant::now() + max_wait;
    while Instant::now() < deadline {
        if !process_alive(pid) {
            return true;
        }
        thread::sleep(Duration::from_millis(15));
    }
    !process_alive(pid)
}

fn spawn_failed(message: String) -> CliError {
    CliError::new("DAEMON_SPAWN_FAILED", message, false, None)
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
    #[cfg(unix)]
    {
        cmd.process_group(0);
    }
    #[cfg(windows)]
    {
        // Prevent the detached background daemon from inheriting our parent's stdout/stderr
        // pipes (which would make subprocess callers like Python/Node/Agent shells hang on EOF).
        disable_std_handle_inheritance();
        cmd.creation_flags(CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP);
    }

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
    let conn = connect_endpoint(&sock).map_err(|_| {
        CliError::new(
            "DAEMON_NOT_RUNNING",
            format!("Serval daemon is not running at {}", sock.display()),
            true,
            None,
        )
    })?;
    ipc::call(conn, cmd, args_json, timeout_secs)
}

fn connect_or_spawn() -> Result<ClientConn, CliError> {
    let sock = socket_path();
    if let Ok(conn) = connect_endpoint(&sock) {
        return Ok(conn);
    }
    let _guard = FlockGuard::acquire(&sock).map_err(spawn_failed)?;
    if let Ok(conn) = connect_endpoint(&sock) {
        return Ok(conn);
    }

    let pid = pid_path();
    let log = log_path();
    if sock.exists() {
        let _ = fs::remove_file(&sock);
    }
    spawn_daemon(&sock, &pid, &log)
}

fn is_serval_daemon_cmdline(cmdline: &str, custom_script_name: &str) -> bool {
    let has_script = cmdline.contains("serval_daemon.py")
        || (!custom_script_name.is_empty() && cmdline.contains(custom_script_name));
    has_script && cmdline.contains("--socket")
}

fn is_serval_daemon_process(pid: i32) -> bool {
    if !process_alive(pid) {
        return false;
    }
    #[cfg(unix)]
    let output = Command::new("ps")
        .args(["-p", &pid.to_string(), "-o", "args="])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output();
    #[cfg(windows)]
    let output = Command::new("powershell")
        .args([
            "-NoProfile",
            "-Command",
            &format!("(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\").CommandLine"),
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
    is_serval_daemon_cmdline(&cmdline, &custom_name)
}

fn cleanup_stopped_daemon_files(sock: &Path, pid_file: &Path, expected_pid: i32) {
    if let Ok(_guard) = FlockGuard::acquire(sock) {
        if connect_endpoint(sock).is_err() {
            let _ = fs::remove_file(sock);
        }
        if read_pid_file(pid_file) == Some(expected_pid) {
            let _ = fs::remove_file(pid_file);
        }
    }
}

fn exited(pid: i32, grace: Duration) -> bool {
    wait_for_exit(pid, grace) || !is_serval_daemon_process(pid)
}

fn daemon_running(sock: &Path, pid_file: &Path) -> bool {
    connect_endpoint(sock).is_ok() || read_pid_file(pid_file).is_some_and(is_serval_daemon_process)
}

pub fn stop_daemon() -> Result<Output, CliError> {
    let sock = socket_path();
    let pid_file = pid_path();
    let pid_from_file = read_pid_file(&pid_file);

    match rpc_no_spawn("shutdown", "{}", 5) {
        Ok(reply) => {
            let pid = json::parse(&reply.body)
                .ok()
                .and_then(|r| r.get("data")?.get("pid")?.raw()?.parse::<i32>().ok())
                .filter(|p| *p > 1)
                .or(pid_from_file);
            if let Some(p) = pid {
                if !exited(p, Duration::from_secs(3)) {
                    terminate_process(p);
                    if !exited(p, Duration::from_secs(2)) {
                        return Err(format!(
                            "Serval daemon (pid {p}) did not exit after shutdown and terminate"
                        )
                        .into());
                    }
                }
                cleanup_stopped_daemon_files(&sock, &pid_file, p);
            }
            Ok(Output::Json(reply))
        }
        Err(rpc_err) => {
            let Some(p) = pid_from_file else {
                return Err(rpc_err);
            };
            if !is_serval_daemon_process(p) {
                cleanup_stopped_daemon_files(&sock, &pid_file, p);
                return Err(rpc_err);
            }
            terminate_process(p);
            if !exited(p, Duration::from_secs(3)) {
                return Err(format!(
                    "Serval daemon (pid {p}) did not exit after terminate (RPC error: {rpc_err})"
                )
                .into());
            }
            cleanup_stopped_daemon_files(&sock, &pid_file, p);
            Ok(Output::json(format!(
                "{{\"ok\":true,\"data\":{{\"stopping\":true,\"pid\":{p},\"escalated\":\"SIGTERM\",\"exited\":true}}}}"
            )))
        }
    }
}

pub fn restart_daemon() -> Result<Output, CliError> {
    let sock = socket_path();
    let pid_file = pid_path();
    if daemon_running(&sock, &pid_file) {
        if let Err(e) = stop_daemon() {
            if daemon_running(&sock, &pid_file) {
                return Err(e);
            }
        }
    } else if let Some(stale_pid) = read_pid_file(&pid_file) {
        cleanup_stopped_daemon_files(&sock, &pid_file, stale_pid);
    }
    rpc("ping", "{}", 10).map(Output::Json)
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
    fn serval_daemon_cmdline_matcher_rejects_unrelated_processes() {
        assert!(is_serval_daemon_cmdline(
            "/opt/resolve/bin/ResolvePython -u /repo/daemon/serval_daemon.py --socket /tmp/s.sock --pid-file /tmp/s.pid",
            ""
        ));
        assert!(is_serval_daemon_cmdline(
            "python3 -u /custom/my_daemon.py --socket /tmp/s.sock --pid-file /tmp/s.pid",
            "my_daemon.py"
        ));
        assert!(!is_serval_daemon_cmdline(
            "python3 -c import time; time.sleep(30)",
            ""
        ));
        assert!(!is_serval_daemon_cmdline("vim daemon/serval_daemon.py", ""));
        assert!(!is_serval_daemon_cmdline("/usr/bin/ssh --socket foo", ""));
    }
}
