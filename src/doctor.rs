#[cfg(unix)]
use std::os::unix::fs::MetadataExt;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};
use std::{env, fs, path::Path};

use crate::daemon::{detach, error_code, left, output_of, poll, rpc};
use crate::ipc;
use crate::json::{find, object, quote, quote_or_null};
use crate::output::{ensure, CliError, Output};
use crate::paths::{self, env_path};

fn resolve_is_running() -> bool {
    let listed = || {
        output_of("tasklist", &["/FI", "IMAGENAME eq Resolve.exe", "/NH"])
            .unwrap_or_default()
            .to_lowercase()
    };
    let name = if cfg!(target_os = "macos") {
        "Resolve"
    } else {
        "resolve"
    };
    if cfg!(windows) {
        listed().contains("resolve.exe")
    } else {
        output_of("pgrep", &["-x", name]).is_some()
    }
}

fn preferences() -> String {
    let folders = [
        ("APPDATA", r"Blackmagic Design\DaVinci Resolve\Preferences"),
        (
            "HOME",
            "Library/Preferences/Blackmagic Design/DaVinci Resolve",
        ),
        ("HOME", ".local/share/DaVinciResolve/configs"),
    ];
    let folders = folders
        .into_iter()
        .filter_map(|(var, folder)| Some(env_path(var)?.join(folder)));
    let files = folders
        .flat_map(|folder| ["config.dat", ".config.data"].map(|file| fs::read(folder.join(file))));
    String::from_utf8_lossy(&files.flatten().collect::<Vec<_>>().join(&b'\n')).into_owned()
}

fn preference(text: &str, key: &str, names: [&str; 3]) -> Option<String> {
    let value = text
        .lines()
        .find_map(|line| {
            line.trim()
                .strip_prefix(key)?
                .trim_start()
                .strip_prefix('=')
        })?
        .trim();
    let name = ["0", "1", "2"]
        .iter()
        .position(|known| *known == value)
        .map(|i| names[i]);
    Some(name.map_or_else(|| value.into(), |name| format!("{name} ({value})")))
}

fn milliseconds_since(start: Instant) -> String {
    format!("{:.2}", start.elapsed().as_secs_f64() * 1000.0)
}

pub fn doctor(no_probe: bool) -> Output {
    let start = Instant::now();
    let (python, script, api_stub, sock) = (
        paths::python(),
        paths::daemon_script(),
        paths::api_stub(),
        paths::socket_path(),
    );
    let (python_runs, running, preferences) = (
        output_of(&python, &["-c", ""]).is_some(),
        resolve_is_running(),
        preferences(),
    );
    let mode = preference(
        &preferences,
        "System.Scripting.Mode",
        ["None", "Local", "Network"],
    );
    let auto_actions = preference(
        &preferences,
        "System.Scripting.AutoActions",
        ["Allow safe", "Ask first", "Allow all"],
    );
    let asked = Instant::now();
    let (connected, probe_issue, live_probe) =
        match (!no_probe).then(|| rpc("status", "{}", 10, true)) {
            None => (false, String::new(), object([("skipped", "true".into())])),
            Some(Err(e)) => (
                false,
                format!("Live probe failed: {}", e.message),
                e.reply().body.trim_end().into(),
            ),
            Some(Ok(Output { body, ok })) => {
                let report = [
                    ("ok", ok.to_string()),
                    ("latencyMs", milliseconds_since(asked)),
                    ("response", body.trim_end().into()),
                ];
                (
                    ok,
                    "Live probe returned ok=false (see liveProbe.response for details).".into(),
                    object(report),
                )
            }
        };
    let no_python =
        format!("Python interpreter not found or not executable: {python} (set SERVAL_PYTHON).");
    let issues = list_of(&[
        (script.is_err(), script.as_ref().err().map_or("", String::as_str)),
        (!python_runs, &no_python),
        (api_stub.is_none(), "DaVinciResolveScript.pyi not found (`serval api` needs Resolve Developer stubs or SERVAL_API_DIR)."),
        (mode.as_deref() == Some("None (0)"), "External scripting is disabled in Resolve preferences (set Preferences > System > \
            General > External scripting using = Local)."),
        (!connected && !no_probe, &probe_issue),
        (!running && !connected, "DaVinci Resolve process does not appear to be running."),
    ]);
    let warnings = list_of(&[
        (
            mode.as_deref() == Some("Network (2)"),
            "External scripting is set to Network: any host that can reach Resolve's \
            scripting port can drive Resolve. Use Local unless remote control is needed.",
        ),
        (
            auto_actions.as_deref() == Some("Allow all (2)"),
            "Automatic scripted actions is set to Allow all; Resolve recommends \
            Allow safe (Preferences > System > General).",
        ),
    ]);
    #[cfg(unix)]
    let sock_mode = fs::metadata(&sock)
        .ok()
        .map(|meta| format!("{:04o}", meta.mode() & 0o777));
    #[cfg(windows)]
    let sock_mode = sock.exists().then_some("tcp-token");
    let socket = [
        ("path", quote(&sock.display().to_string())),
        ("exists", sock.exists().to_string()),
        ("mode", quote_or_null(sock_mode)),
        ("daemonAlive", ipc::connect(&sock).is_ok().to_string()),
    ];
    let script_path = quote_or_null(script.as_deref().ok().map(Path::display));
    let data = [
        ("version", quote(env!("CARGO_PKG_VERSION"))),
        (
            "platform",
            quote(&format!("{}-{}", env::consts::OS, env::consts::ARCH)),
        ),
        (
            "python",
            object([
                ("path", quote(&python)),
                ("exists", python_runs.to_string()),
            ]),
        ),
        (
            "daemonScript",
            object([
                ("path", script_path),
                ("exists", script.is_ok().to_string()),
            ]),
        ),
        ("socket", object(socket)),
        (
            "apiStub",
            quote_or_null(api_stub.as_deref().map(Path::display)),
        ),
        (
            "fusionscriptLib",
            quote_or_null(paths::fusionscript().as_deref().map(Path::display)),
        ),
        ("auditLog", quote_or_null(paths::audit_log_path())),
        ("resolveProcessRunning", running.to_string()),
        ("scriptingMode", quote_or_null(mode)),
        ("scriptingAutoActions", quote_or_null(auto_actions)),
        ("liveProbe", live_probe),
        ("issues", issues),
        ("warnings", warnings),
    ];
    let body = object([
        ("ok", "true".into()),
        ("ms", milliseconds_since(start)),
        ("data", object(data)),
    ]) + "\n";
    Output { body, ok: true }
}

fn list_of(findings: &[(bool, &str)]) -> String {
    let found: Vec<String> = findings
        .iter()
        .filter(|(found, _)| *found)
        .map(|(_, text)| quote(text))
        .collect();
    format!("[{}]", found.join(","))
}

fn start_resolve() -> Result<(), CliError> {
    let is_mac = cfg!(target_os = "macos");
    let program = if is_mac {
        "open"
    } else {
        "/opt/resolve/bin/resolve"
    };
    let in_windows = || paths::below_vendor("PROGRAMFILES", r"C:\Program Files", "Resolve.exe");
    let mut cmd = Command::new(if cfg!(windows) {
        in_windows()
    } else {
        program.into()
    });
    cmd.args(["-a", "DaVinci Resolve"].iter().filter(|_| is_mac));
    cmd.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    detach(&mut cmd);
    // `open` ends once it has started Resolve or failed to; elsewhere the process is Resolve itself.
    let status = cmd.spawn().and_then(|mut child| {
        if is_mac {
            child.wait()
        } else {
            Ok(Default::default())
        }
    });
    let status = status.map_err(|e| format!("Cannot launch Resolve: {e}"))?;
    ensure(
        status.success(),
        format!("Cannot launch Resolve: `open` ended with {status}"),
    )
}

pub fn launch(timeout_secs: u64) -> Result<Output, CliError> {
    let (start, running) = (Instant::now(), resolve_is_running());
    let deadline = Instant::now()
        .checked_add(Duration::from_secs(timeout_secs))
        .ok_or("Invalid --timeout")?;
    if !running {
        start_resolve()?;
    }
    let mut last = String::new();
    let connected = poll(deadline, 1000, || {
        let mut reply = rpc("status", "{}", left(deadline).as_secs().clamp(1, 10), true)
            .unwrap_or_else(|e| e.reply());
        if reply.ok && timeout_secs > 0 && left(deadline).is_zero() {
            let late = CliError::new(
                "DAEMON_TIMEOUT",
                "Resolve answered, but not before the --timeout",
            );
            reply = CliError {
                retryable: true,
                fix: None,
                ..late
            }
            .reply();
        }
        let is_final = reply.ok || error_code(&reply) == Some("\"DAEMON_SPAWN_FAILED\"");
        last = reply.body;
        is_final.then_some(reply.ok)
    });
    let ok = connected == Some(true);
    let steps = [
        ("ok", ok),
        ("alreadyRunning", running),
        ("launched", !running),
        ("connected", ok),
    ];
    let mut fields: Vec<(&str, String)> = steps.map(|(name, done)| (name, done.to_string())).into();
    fields.push(("ms", milliseconds_since(start)));
    fields.extend(
        ["error", "errorDetail"]
            .into_iter()
            .filter_map(|key| Some((key, find(&last, &[key])?.into()))),
    );
    Ok(Output {
        body: object(fields) + "\n",
        ok,
    })
}

#[cfg(test)]
#[test]
fn preferences_name_known_values() {
    let mode = |text| preference(text, "Mode", ["None", "Local", "Network"]);
    assert_eq!(
        mode("ModeX = 0\n Mode = 1\nMode = 2").as_deref(),
        Some("Local (1)")
    );
    assert_eq!(
        (mode("Mode=7").as_deref(), mode("Mode 1")),
        (Some("7"), None)
    );
}
