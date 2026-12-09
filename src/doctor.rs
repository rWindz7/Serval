use std::env;
use std::fs;
#[cfg(unix)]
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Instant;

use crate::api_search;
use crate::audit::audit_log_path;
use crate::cli::Output;
use crate::daemon::{find_daemon_script, find_python, socket_path};
use crate::env_nonempty;
use crate::ipc::{connect_endpoint, rpc_call, Reply};
use crate::json::{self, Obj};

fn check_resolve_process() -> bool {
    #[cfg(windows)]
    {
        Command::new("tasklist")
            .args(["/FI", "IMAGENAME eq Resolve.exe", "/NH"])
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .output()
            .map(|o| {
                o.status.success()
                    && String::from_utf8_lossy(&o.stdout)
                        .to_lowercase()
                        .contains("resolve.exe")
            })
            .unwrap_or(false)
    }
    #[cfg(unix)]
    {
        let name = if cfg!(target_os = "macos") {
            "Resolve"
        } else {
            "resolve"
        };
        Command::new("pgrep")
            .arg("-x")
            .arg(name)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map(|s| s.success())
            .unwrap_or(false)
    }
}

fn parse_scripting_mode_text(text: &str) -> Option<String> {
    for line in text.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("System.Scripting.Mode") {
            if !rest.starts_with('=') && !rest.starts_with(char::is_whitespace) {
                continue;
            }
            let after_ws = rest.trim_start();
            let Some(val_part) = after_ws.strip_prefix('=') else {
                continue;
            };
            let val = val_part.trim();
            return match val {
                "1" => Some("Local (1)".into()),
                "2" => Some("Network (2)".into()),
                "0" => Some("None (0)".into()),
                _ => Some(val.to_string()),
            };
        }
    }
    None
}

fn read_scripting_mode() -> Option<String> {
    let pref_dir = if cfg!(target_os = "windows") {
        let appdata = env::var("APPDATA").ok()?;
        PathBuf::from(appdata)
            .join("Blackmagic Design")
            .join("DaVinci Resolve")
            .join("Preferences")
    } else if cfg!(target_os = "macos") {
        let home = env::var("HOME").ok()?;
        PathBuf::from(&home).join("Library/Preferences/Blackmagic Design/DaVinci Resolve")
    } else {
        let home = env::var("HOME").ok()?;
        PathBuf::from(&home).join(".local/share/DaVinciResolve/configs")
    };
    for fname in ["config.dat", ".config.data"] {
        let cfg = pref_dir.join(fname);
        let Ok(bytes) = fs::read(&cfg) else {
            continue;
        };
        let text = String::from_utf8_lossy(&bytes);
        if let Some(mode) = parse_scripting_mode_text(&text) {
            return Some(mode);
        }
    }
    None
}

fn is_executable_file(p: &Path) -> bool {
    #[cfg(unix)]
    {
        fs::metadata(p)
            .map(|m| m.is_file() && (m.mode() & 0o111 != 0))
            .unwrap_or(false)
    }
    #[cfg(windows)]
    {
        fs::metadata(p).map(|m| m.is_file()).unwrap_or(false)
    }
}

fn command_exists(cmd: &str) -> bool {
    if cmd.trim().is_empty() {
        return false;
    }
    if cmd.contains(std::path::MAIN_SEPARATOR) || cmd.contains('/') {
        return is_executable_file(Path::new(cmd));
    }
    if let Some(path_os) = env::var_os("PATH") {
        for dir in env::split_paths(&path_os) {
            let candidate = dir.join(cmd);
            if is_executable_file(&candidate) {
                return true;
            }
            #[cfg(windows)]
            for ext in ["exe", "cmd", "bat"] {
                let with_ext = dir.join(format!("{cmd}.{ext}"));
                if is_executable_file(&with_ext) {
                    return true;
                }
            }
        }
    }
    false
}

pub fn run_doctor(no_probe: bool) -> Output {
    let t0 = Instant::now();
    let python = find_python();
    let python_exists = command_exists(&python);
    let (daemon_path, daemon_exists) = match find_daemon_script() {
        Ok(p) => (p.display().to_string(), true),
        Err(e) => (e, false),
    };

    let api_stub = api_search::stub_sources(Some(api_search::Stub::Resolve))
        .into_iter()
        .next()
        .map(|(_, p)| p);

    let mut lib_candidates: Vec<PathBuf> = vec![
        PathBuf::from("/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"),
        PathBuf::from("/opt/resolve/libs/Fusion/fusionscript.so"),
    ];
    if cfg!(target_os = "windows") {
        let prog_files = env::var("PROGRAMFILES").unwrap_or_else(|_| r"C:\Program Files".into());
        lib_candidates.insert(
            0,
            PathBuf::from(prog_files)
                .join("Blackmagic Design")
                .join("DaVinci Resolve")
                .join("fusionscript.dll"),
        );
    }
    let fusionscript_lib = env_nonempty("RESOLVE_SCRIPT_LIB")
        .map(PathBuf::from)
        .filter(|p| p.exists())
        .or_else(|| lib_candidates.into_iter().find(|p| p.exists()));

    let resolve_running = check_resolve_process();
    let scripting_mode = read_scripting_mode();
    let audit_path = audit_log_path();
    let mock_dvr_active = env_nonempty("SERVAL_MOCK_DVR").is_some();

    let mut issues: Vec<String> = Vec::new();
    if !daemon_exists {
        issues.push("Cannot locate daemon/serval_daemon.py (set SERVAL_DAEMON).".into());
    }
    if !python_exists {
        issues.push(format!(
            "Python interpreter not found or not executable: {python} (set SERVAL_PYTHON)."
        ));
    }
    if api_stub.is_none() {
        issues.push("DaVinciResolveScript.pyi not found (`serval api` needs Resolve Developer stubs or SERVAL_API_DIR).".into());
    }
    if !resolve_running && !mock_dvr_active {
        issues.push("DaVinci Resolve process does not appear to be running.".into());
    }
    if matches!(scripting_mode.as_deref(), Some("None (0)")) {
        issues.push("External scripting is disabled in Resolve preferences (set Preferences > System > General > External scripting using = Local).".into());
    }

    let probe_json = if no_probe {
        Obj::default().raw("skipped", true).build()
    } else {
        let tp = Instant::now();
        let spawn_daemon_if_missing = true;
        match rpc_call("status", "{}", spawn_daemon_if_missing, 10) {
            Ok(Reply { body, ok }) => {
                let ms = tp.elapsed().as_secs_f64() * 1000.0;
                if !ok {
                    issues.push(
                        "Live probe returned ok=false (see liveProbe.response for details).".into(),
                    );
                }
                Obj::default()
                    .raw("ok", ok)
                    .raw("latencyMs", format!("{ms:.2}"))
                    .raw("response", body)
                    .build()
            }
            Err(e) => {
                issues.push(format!("Live probe failed: {e}"));
                e.to_json()
            }
        }
    };

    let sock = socket_path();
    let sock_exists = sock.exists();
    #[cfg(unix)]
    let sock_mode = fs::metadata(&sock)
        .ok()
        .map(|m| format!("{:04o}", m.mode() & 0o777));
    #[cfg(windows)]
    let sock_mode: Option<String> = sock_exists.then(|| "tcp-token".into());
    let daemon_alive = connect_endpoint(&sock).is_ok();

    let display = |p: PathBuf| p.display().to_string();
    let data = Obj::default()
        .str("version", env!("CARGO_PKG_VERSION"))
        .str(
            "platform",
            &format!("{}-{}", env::consts::OS, env::consts::ARCH),
        )
        .raw(
            "python",
            Obj::default()
                .str("path", &python)
                .raw("exists", python_exists)
                .build(),
        )
        .raw(
            "daemonScript",
            Obj::default()
                .str("path", &daemon_path)
                .raw("exists", daemon_exists)
                .build(),
        )
        .raw(
            "socket",
            Obj::default()
                .str("path", &sock.display().to_string())
                .raw("exists", sock_exists)
                .opt_str("mode", sock_mode)
                .raw("daemonAlive", daemon_alive)
                .build(),
        )
        .opt_str("apiStub", api_stub.map(display))
        .opt_str("fusionscriptLib", fusionscript_lib.map(display))
        .opt_str("auditLog", audit_path.map(display))
        .raw("resolveProcessRunning", resolve_running)
        .opt_str("scriptingMode", scripting_mode)
        .raw("liveProbe", probe_json)
        .raw(
            "issues",
            format!(
                "[{}]",
                issues
                    .iter()
                    .map(|s| json::escape(s))
                    .collect::<Vec<_>>()
                    .join(",")
            ),
        )
        .build();
    let total_ms = t0.elapsed().as_secs_f64() * 1000.0;
    Output::json(
        Obj::default()
            .raw("ok", true)
            .raw("ms", format!("{total_ms:.2}"))
            .raw("data", data)
            .build(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scripting_mode_parser_enforces_delimiter() {
        let cfg = "System.Scripting.ModeExtra = 0\nSystem.Scripting.Mode = 1\n";
        assert_eq!(parse_scripting_mode_text(cfg), Some("Local (1)".into()));
        assert_eq!(
            parse_scripting_mode_text("System.Scripting.Mode=0\n"),
            Some("None (0)".into())
        );
        assert_eq!(
            parse_scripting_mode_text("System.Scripting.ModeFoo = 1"),
            None
        );
    }
}
