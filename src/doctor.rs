use std::env;
use std::fs;
#[cfg(unix)]
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Instant;

use crate::api_search;
use crate::audit::audit_log_path;
use crate::config::{env_nonempty, win_resolve_dir};
use crate::daemon::{find_daemon_script, find_python, rpc, socket_path};
use crate::ipc::connect_endpoint;
use crate::json::{self, Obj};
use crate::output::{Output, Reply};

pub fn check_resolve_process() -> bool {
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

fn pref_value<'a>(text: &'a str, key: &str) -> Option<&'a str> {
    text.lines().find_map(|line| {
        line.trim()
            .strip_prefix(key)
            .and_then(|rest| rest.trim_start().strip_prefix('='))
            .map(str::trim)
    })
}

fn scripting_mode_label(raw: &str) -> String {
    match raw {
        "0" => "None (0)".into(),
        "1" => "Local (1)".into(),
        "2" => "Network (2)".into(),
        other => other.to_string(),
    }
}

fn auto_actions_label(raw: &str) -> String {
    match raw {
        "0" => "Allow safe (0)".into(),
        "1" => "Ask first (1)".into(),
        "2" => "Allow all (2)".into(),
        other => other.to_string(),
    }
}

#[derive(Default)]
struct ScriptingPrefs {
    mode: Option<String>,
    auto_actions: Option<String>,
}

impl ScriptingPrefs {
    fn parse(text: &str) -> Self {
        Self {
            mode: pref_value(text, "System.Scripting.Mode").map(scripting_mode_label),
            auto_actions: pref_value(text, "System.Scripting.AutoActions").map(auto_actions_label),
        }
    }

    fn issues_and_warnings(&self) -> (Vec<String>, Vec<String>) {
        let mut issues = Vec::new();
        let mut warnings = Vec::new();
        match self.mode.as_deref() {
            Some("None (0)") => issues.push("External scripting is disabled in Resolve preferences (set Preferences > System > General > External scripting using = Local).".into()),
            Some("Network (2)") => warnings.push("External scripting is set to Network: any host that can reach Resolve's scripting port can drive Resolve. Use Local unless remote control is needed.".into()),
            _ => {}
        }
        if self.auto_actions.as_deref() == Some("Allow all (2)") {
            warnings.push("Automatic scripted actions is set to Allow all; Resolve recommends Allow safe (Preferences > System > General).".into());
        }
        (issues, warnings)
    }
}

fn read_scripting_prefs_in(pref_dir: &Path) -> ScriptingPrefs {
    ["config.dat", ".config.data"]
        .iter()
        .filter_map(|f| fs::read(pref_dir.join(f)).ok())
        .map(|bytes| ScriptingPrefs::parse(&String::from_utf8_lossy(&bytes)))
        .fold(ScriptingPrefs::default(), |mut acc, parsed| {
            acc.mode = acc.mode.or(parsed.mode);
            acc.auto_actions = acc.auto_actions.or(parsed.auto_actions);
            acc
        })
}

fn read_scripting_prefs() -> ScriptingPrefs {
    let pref_dir = if cfg!(target_os = "windows") {
        env_nonempty("APPDATA").map(|appdata| {
            PathBuf::from(appdata)
                .join("Blackmagic Design")
                .join("DaVinci Resolve")
                .join("Preferences")
        })
    } else {
        let rel = if cfg!(target_os = "macos") {
            "Library/Preferences/Blackmagic Design/DaVinci Resolve"
        } else {
            ".local/share/DaVinciResolve/configs"
        };
        env_nonempty("HOME").map(|home| PathBuf::from(home).join(rel))
    };
    pref_dir
        .map(|dir| read_scripting_prefs_in(&dir))
        .unwrap_or_default()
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

fn json_strings(items: &[String]) -> String {
    format!(
        "[{}]",
        items
            .iter()
            .map(|s| json::escape(s))
            .collect::<Vec<_>>()
            .join(",")
    )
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
        lib_candidates.insert(0, win_resolve_dir().join("fusionscript.dll"));
    }
    let fusionscript_lib = env_nonempty("RESOLVE_SCRIPT_LIB")
        .map(PathBuf::from)
        .filter(|p| p.exists())
        .or_else(|| lib_candidates.into_iter().find(|p| p.exists()));

    let resolve_running = check_resolve_process();
    let prefs = read_scripting_prefs();
    let (pref_issues, warnings) = prefs.issues_and_warnings();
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
    issues.extend(pref_issues);

    let probe_json = if no_probe {
        Obj::default().raw("skipped", true).build()
    } else {
        let tp = Instant::now();
        match rpc("status", "{}", 10) {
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
        .opt_str("scriptingMode", prefs.mode)
        .opt_str("scriptingAutoActions", prefs.auto_actions)
        .raw("liveProbe", probe_json)
        .raw("issues", json_strings(&issues))
        .raw("warnings", json_strings(&warnings))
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
    fn pref_parser_enforces_delimiter() {
        let cfg = "System.Scripting.ModeExtra = 0\nSystem.Scripting.Mode = 1\n";
        assert_eq!(pref_value(cfg, "System.Scripting.Mode"), Some("1"));
        assert_eq!(
            pref_value("System.Scripting.Mode=0\n", "System.Scripting.Mode"),
            Some("0")
        );
        assert_eq!(
            pref_value("System.Scripting.ModeFoo = 1", "System.Scripting.Mode"),
            None
        );
        assert_eq!(
            pref_value(
                "System.Scripting.AutoActions = 2\n",
                "System.Scripting.AutoActions"
            ),
            Some("2")
        );
    }

    #[test]
    fn scripting_prefs_map_values_and_split_issues_from_warnings() {
        let p =
            ScriptingPrefs::parse("System.Scripting.Mode = 1\nSystem.Scripting.AutoActions = 2\n");
        assert_eq!(p.mode.as_deref(), Some("Local (1)"));
        assert_eq!(p.auto_actions.as_deref(), Some("Allow all (2)"));
        let (issues, warnings) = p.issues_and_warnings();
        assert!(issues.is_empty());
        assert_eq!(warnings.len(), 1);
        assert!(warnings[0].contains("Allow safe"));

        for (raw, label) in [("0", "Allow safe (0)"), ("1", "Ask first (1)"), ("7", "7")] {
            assert_eq!(auto_actions_label(raw), label);
        }

        let old = ScriptingPrefs::parse("System.Scripting.Mode = 2\n");
        assert_eq!(old.auto_actions, None);
        let (issues, warnings) = old.issues_and_warnings();
        assert!(issues.is_empty());
        assert!(warnings[0].contains("Network"), "{warnings:?}");

        let off =
            ScriptingPrefs::parse("System.Scripting.Mode = 0\nSystem.Scripting.AutoActions = 0\n");
        let (issues, warnings) = off.issues_and_warnings();
        assert_eq!(issues.len(), 1);
        assert!(warnings.is_empty());
    }

    #[test]
    fn read_scripting_prefs_detects_auto_actions_without_mode_and_merges_files() {
        let dir = env::temp_dir().join(format!(
            "serval-doctor-prefs-test-{}-{}",
            std::process::id(),
            Instant::now().elapsed().as_nanos()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        fs::write(dir.join("config.dat"), "System.Scripting.AutoActions = 2\n").unwrap();
        let auto_only = read_scripting_prefs_in(&dir);
        assert_eq!(auto_only.mode, None);
        assert_eq!(auto_only.auto_actions.as_deref(), Some("Allow all (2)"));
        let (issues, warnings) = auto_only.issues_and_warnings();
        assert!(issues.is_empty());
        assert_eq!(warnings.len(), 1);
        assert!(warnings[0].contains("Allow safe"));

        fs::write(
            dir.join(".config.data"),
            "System.Scripting.Mode = 1\nSystem.Scripting.AutoActions = 0\n",
        )
        .unwrap();
        let merged = read_scripting_prefs_in(&dir);
        assert_eq!(merged.mode.as_deref(), Some("Local (1)"));
        assert_eq!(merged.auto_actions.as_deref(), Some("Allow all (2)"));

        let _ = fs::remove_dir_all(&dir);
    }
}
