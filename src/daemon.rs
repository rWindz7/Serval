use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Write};
#[cfg(unix)]
use std::os::unix::{fs::OpenOptionsExt, process::CommandExt};
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};
use std::{path::Path, thread};

use crate::ipc::{self, Connection};
use crate::json::find;
use crate::output::{ensure, CliError, Output};
use crate::paths;

/// How long a daemon that should accept a connection, or exit, may take to do it.
const GRACE: Duration = Duration::from_secs(3);
#[cfg(unix)]
const O_NOFOLLOW: i32 = match (
    cfg!(target_os = "macos"),
    cfg!(any(target_arch = "aarch64", target_arch = "arm")),
) {
    (true, _) => 0x100,
    (_, true) => 0x8000,
    _ => 0x20000,
};

#[cfg(windows)]
unsafe extern "system" {
    safe fn GetStdHandle(id: u32) -> isize;
    safe fn SetHandleInformation(handle: isize, mask: u32, flags: u32) -> i32;
}

/// /tmp is shared, so a link that someone else put there is not followed.
fn open_private(path: &Path) -> Result<File, CliError> {
    let _ = path.parent().map(fs::create_dir_all);
    let mut options = OpenOptions::new();
    options.read(true).create(true).append(true); // Windows locks no file that is open for appending only.
    #[cfg(unix)]
    options.mode(0o600).custom_flags(O_NOFOLLOW);
    options
        .open(path)
        .map_err(|e| spawn_failed(format!("Cannot open {}: {e}", path.display())))
}

/// The OS releases the lock when this process ends, however it ends.
fn lock(sock: &Path) -> Result<File, CliError> {
    let file = open_private(Path::new(&format!("{}.lock", sock.display())))?;
    file.lock()
        .map_err(|e| spawn_failed(format!("Cannot lock {}.lock: {e}", sock.display())))?;
    Ok(file)
}

pub fn poll<T>(
    deadline: Instant,
    pause_ms: u64,
    mut attempt: impl FnMut() -> Option<T>,
) -> Option<T> {
    loop {
        if let Some(answer) = attempt() {
            return Some(answer);
        }
        thread::sleep(left(deadline).min(Duration::from_millis(pause_ms)));
        if left(deadline).is_zero() {
            return None;
        }
    }
}

pub fn left(deadline: Instant) -> Duration {
    deadline.saturating_duration_since(Instant::now())
}

pub fn output_of(tool: &str, args: &[&str]) -> Option<String> {
    let output = Command::new(tool)
        .args(args)
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .ok()?;
    output
        .status
        .success()
        .then(|| String::from_utf8_lossy(&output.stdout).into_owned())
}

#[cfg(unix)]
fn process_alive(pid: i32) -> bool {
    ipc::kill(pid, 0) == 0 || std::io::Error::last_os_error().kind() == ErrorKind::PermissionDenied
}

#[cfg(windows)]
fn process_alive(pid: i32) -> bool {
    let listed = output_of(
        "tasklist",
        &["/FI", &format!("PID eq {pid}"), "/NH", "/FO", "CSV"],
    );
    listed.is_some_and(|out| out.contains(&format!("\"{pid}\"")))
}

/// Another program may have got the PID of a daemon that is gone, so this looks at what is running.
fn is_daemon_process(pid: i32, sock: &Path) -> bool {
    #[cfg(unix)]
    let command = output_of("ps", &["-ww", "-p", &pid.to_string(), "-o", "args="]);
    #[cfg(windows)]
    let query = format!(
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; (Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\").CommandLine"
    );
    #[cfg(windows)]
    let command = output_of("powershell", &["-NoProfile", "-Command", &query]);
    let script = paths::env_path("SERVAL_DAEMON")
        .and_then(|path| Some(path.file_name()?.to_string_lossy().into_owned()));
    command.is_some_and(|command| is_daemon_command(&command, script.as_deref(), sock))
}

fn is_daemon_command(command: &str, script: Option<&str>, sock: &Path) -> bool {
    let socket = command
        .split_once("--socket ")
        .map(|(_, socket)| socket.trim_start_matches('"'));
    let rest = socket.and_then(|socket| socket.strip_prefix(&*sock.to_string_lossy()));
    let is_ours = rest.is_some_and(|rest| {
        rest.is_empty() || rest.starts_with(|c: char| c == '"' || c.is_whitespace())
    });
    is_ours
        && (command.contains("serval_daemon.py")
            || script.is_some_and(|script| command.contains(script)))
}

fn parse_pid(text: &str) -> Option<i32> {
    text.trim().parse().ok().filter(|pid| *pid > 1)
}

fn live_daemon_pid(sock: &Path) -> Option<i32> {
    let filed = parse_pid(&fs::read_to_string(paths::pid_path()).ok()?);
    filed.filter(|pid| process_alive(*pid) && is_daemon_process(*pid, sock))
}

/// Keeps a process that outlives this one clear of our process group and output pipes. A caller such as Python, Node or an agent
/// shell would otherwise wait for it to close them.
pub fn detach(cmd: &mut Command) {
    #[cfg(unix)]
    cmd.process_group(0);
    // Clears HANDLE_FLAG_INHERIT of stdin, stdout and stderr. This fails for a handle that is missing, which then needs nothing done.
    #[cfg(windows)]
    for id in [-10_i32, -11, -12] {
        SetHandleInformation(GetStdHandle(id as u32), 1, 0);
    }
    #[cfg(windows)]
    cmd.creation_flags(0x0800_0200); // CREATE_NO_WINDOW and CREATE_NEW_PROCESS_GROUP
}

fn spawn_failed(message: String) -> CliError {
    CliError::new("DAEMON_SPAWN_FAILED", message)
}

fn late(what: &str) -> CliError {
    CliError::new(
        "DAEMON_BUSY",
        format!("The running Serval daemon is busy and did not {what} in time"),
    )
}

fn spawn_daemon(sock: &Path) -> Result<Connection, CliError> {
    let _lock = lock(sock)?;
    if let Some(conn) = connect_if_running(sock)? {
        return Ok(conn);
    }
    let script = paths::daemon_script().map_err(spawn_failed)?;
    let (python, log) = (paths::python(), paths::state_path("SERVAL_LOG", "log"));
    let mut cmd = Command::new(&python);
    cmd.arg("-u")
        .arg(script)
        .arg("--socket")
        .arg(sock)
        .arg("--pid-file")
        .arg(paths::pid_path());
    cmd.envs(paths::fusionscript().map(|lib| ("RESOLVE_SCRIPT_LIB", lib)));
    cmd.stdin(Stdio::null())
        .stdout(open_private(&log)?)
        .stderr(open_private(&log)?);
    detach(&mut cmd);
    let mut child = cmd
        .spawn()
        .map_err(|e| spawn_failed(format!("Failed to spawn daemon with '{python}': {e}")))?;

    let (place, log) = (sock.display(), log.display());
    let ready = poll(Instant::now() + Duration::from_secs(8), 2, || {
        match (ipc::connect(sock), child.try_wait()) {
            (Ok(conn), _) => Some(Ok(conn)),
            (_, Ok(Some(status))) => Some(Err(spawn_failed(format!(
                "Serval daemon ended ({status}), see {log}"
            )))),
            _ => None,
        }
    });
    ready.unwrap_or_else(|| {
        let _ = child.kill();
        let _ = child.wait();
        let not_ready = || {
            CliError::new(
                "DAEMON_NOT_RUNNING",
                format!("Serval daemon not ready at {place} within 8s (see {log})"),
            )
        };
        Err(live_daemon_pid(sock).map_or_else(not_ready, |_| late("make way for a new one")))
    })
}

/// A live daemon also refuses connections while its queue is full or while it shuts down.
fn connect_if_running(sock: &Path) -> Result<Option<Connection>, CliError> {
    let answer = poll(Instant::now() + GRACE, 25, || match ipc::connect(sock) {
        Ok(conn) => Some(Ok(Some(conn))),
        Err(e) if e.kind() == ErrorKind::NotFound => Some(Ok(None)),
        // InvalidData is a damaged endpoint file on Windows.
        Err(e)
            if matches!(
                e.kind(),
                ErrorKind::ConnectionRefused | ErrorKind::InvalidData
            ) =>
        {
            live_daemon_pid(sock).is_none().then_some(Ok(None))
        }
        Err(e) => Some(Err(CliError::new(
            "DAEMON_CONNECTION_FAILED",
            format!("Failed to connect to {}: {e}", sock.display()),
        ))),
    });
    answer.unwrap_or_else(|| Err(late("accept the connection")))
}

pub fn rpc(cmd: &str, args: &str, timeout_secs: u64, may_start: bool) -> Result<Output, CliError> {
    let sock = paths::socket_path();
    let ask_once = || {
        let conn = match connect_if_running(&sock)? {
            Some(conn) => conn,
            None if may_start => spawn_daemon(&sock)?,
            None => {
                return Err(CliError::new(
                    "DAEMON_NOT_RUNNING",
                    format!("Serval daemon is not running at {}", sock.display()),
                ))
            }
        };
        ipc::call(conn, cmd, args, Duration::from_secs(timeout_secs))
    };
    let reply = ask_once()?;
    // A daemon that was exiting, such as an idle one, did not run the request. The next one starts when it has gone.
    let is_stopping = !reply.ok && error_code(&reply) == Some("\"DAEMON_STOPPING\"");
    if is_stopping && may_start {
        ask_once()
    } else {
        Ok(reply)
    }
}

pub fn error_code(reply: &Output) -> Option<&str> {
    find(&reply.body, &["errorDetail", "code"])
}

pub fn ask(cmd: &str, args: &str) -> Result<Output, CliError> {
    // Any other reply than a result or a refusal, as from an older daemon or one that is stopping, is worth asking elsewhere.
    let settled = |reply: &Output| reply.ok || error_code(reply) == Some("\"CLI_ERROR\"");
    let conn = ipc::connect(&paths::socket_path()).ok();
    let quick = conn.and_then(|conn| ipc::call(conn, cmd, args, Duration::from_millis(150)).ok());
    if let Some(reply) = quick.filter(settled) {
        return Ok(reply);
    }
    let (python, script) = (
        paths::python(),
        paths::daemon_script().map_err(spawn_failed)?,
    );
    let mut once = Command::new(&python);
    once.arg(&script)
        .arg("--once")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped());
    let mut child = once
        .spawn()
        .map_err(|e| spawn_failed(format!("Failed to run '{python}': {e}")))?;
    let _ = child
        .stdin
        .take()
        .map(|mut stdin| stdin.write_all(ipc::request_line(cmd, args, None).as_bytes()));
    let reply = child
        .stdout
        .take()
        .and_then(|stdout| ipc::read_reply(stdout).ok())
        .filter(settled);
    reply.ok_or_else(|| {
        spawn_failed(format!(
            "'{python}' {} --once gave no usable answer to `{cmd}`",
            script.display()
        ))
    })
}

fn exited(pid: i32, sock: &Path) -> bool {
    poll(Instant::now() + GRACE, 5, || {
        (!process_alive(pid)).then_some(())
    })
    .is_some()
        || !is_daemon_process(pid, sock)
}

fn stop(force: bool) -> Result<Output, CliError> {
    let sock = paths::socket_path();
    let asked = rpc("shutdown", "{}", 5, false);
    let agreed = asked
        .as_ref()
        .ok()
        .and_then(|reply| parse_pid(find(&reply.body, &["data", "pid"])?));
    let Some(pid) = agreed.or_else(|| live_daemon_pid(&sock)) else {
        // A crashed daemon leaves its endpoint file behind, and another program can get the same port.
        #[cfg(windows)]
        if let (Ok(_lock), None) = (lock(&sock), live_daemon_pid(&sock)) {
            let _ = fs::remove_file(&sock);
        }
        return asked;
    };
    let mut escalated = "";
    #[cfg(unix)]
    if agreed.is_none() {
        ipc::kill(pid, 15);
        escalated = "\"escalated\":\"SIGTERM\",";
    }
    if !exited(pid, &sock) {
        ensure(force, late("exit"))?;
        #[cfg(unix)]
        ipc::kill(pid, 9);
        #[cfg(windows)]
        output_of("taskkill", &["/PID", &pid.to_string(), "/T", "/F"]);
        escalated = "\"escalated\":\"SIGKILL\",";
        ensure(exited(pid, &sock), late("exit after SIGKILL"))?;
    }
    if agreed.is_some() && escalated.is_empty() {
        return asked;
    }
    let body = format!(
        "{{\"ok\":true,\"data\":{{\"stopping\":true,\"pid\":{pid},{escalated}\"exited\":true}}}}\n"
    );
    Ok(Output { body, ok: true })
}

fn restart(force: bool) -> Result<Output, CliError> {
    let stopped = stop(force);
    if stopped.as_ref().is_err_and(|e| e.code == "DAEMON_BUSY") {
        return stopped;
    }
    let mut reply = rpc("ping", "{}", 10, true)?;
    if let Some(signal) = stopped
        .as_ref()
        .ok()
        .and_then(|stopped| find(&stopped.body, &["data", "escalated"]))
    {
        reply.body = reply.body.replacen(
            "\"data\":{",
            &format!("\"data\":{{\"escalated\":{signal},"),
            1,
        );
    }
    Ok(reply)
}

pub fn command(args: &[String]) -> Result<Output, CliError> {
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    match args[..] {
        [] | ["status"] => rpc("ping", "{}", 5, false),
        ["start"] => rpc("ping", "{}", 10, true),
        ["stop"] | ["stop", "--force"] => stop(args.len() > 1),
        ["restart"] | ["restart", "--force"] => restart(args.len() > 1),
        ["log"] => {
            let path = paths::state_path("SERVAL_LOG", "log");
            let body = match fs::read(&path) {
                Err(e) if e.kind() == ErrorKind::NotFound => {
                    format!("(no log yet at {})\n", path.display())
                }
                text => String::from_utf8_lossy(
                    &text.map_err(|e| format!("Cannot read {}: {e}", path.display()))?,
                )
                .into_owned(),
            };
            Ok(Output { body, ok: true })
        }
        _ => Err(format!(
            "Unknown daemon action: {} (use status|start|stop [--force]|restart [--force]|log)",
            args.join(" ")
        )
        .into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_daemon_is_known_by_its_script_and_socket() {
        for (command, ours) in [
            (
                "python3 -u /x/serval_daemon.py --socket /tmp/s --pid-file /tmp/s.pid",
                true,
            ),
            ("python3 -u /x/custom.py --socket /tmp/s\n", true),
            (
                r#"python.exe -u C:\x\serval_daemon.py --socket "/tmp/s" --pid-file p"#,
                true,
            ),
            (
                "python3 -u /x/serval_daemon.py --socket /tmp/s2 --pid-file /tmp/s",
                false,
            ),
            ("vim serval_daemon.py", false),
            ("ssh --socket /tmp/s", false),
        ] {
            assert_eq!(
                is_daemon_command(command, Some("custom.py"), Path::new("/tmp/s")),
                ours,
                "{command}"
            );
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_detached_process_leads_its_own_group() {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", "ps -o pgid= -p $$; echo $$"]);
        detach(&mut cmd);
        let out = String::from_utf8(cmd.output().unwrap().stdout).unwrap();
        let ids: Vec<&str> = out.split_whitespace().collect();
        assert_eq!(ids[0], ids[1]);
    }
}
