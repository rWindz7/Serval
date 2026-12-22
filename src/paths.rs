use std::path::{Path, PathBuf};
use std::{env, fs};

pub fn env_text(name: &str) -> Option<String> {
    env::var(name)
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
}

pub fn env_path(name: &str) -> Option<PathBuf> {
    env_text(name).map(PathBuf::from)
}

pub fn absolute(path: PathBuf) -> String {
    std::path::absolute(&path)
        .unwrap_or(path)
        .display()
        .to_string()
}

pub fn state_path(var: &str, ext: &str) -> PathBuf {
    #[cfg(unix)]
    let default = || format!("/tmp/serval-{}.{ext}", crate::ipc::getuid()).into();
    #[cfg(windows)]
    let default = || {
        env_path("LOCALAPPDATA")
            .unwrap_or_else(env::temp_dir)
            .join("serval")
            .join(format!("serval.{ext}"))
    };
    env_path(var).unwrap_or_else(default)
}

pub fn socket_path() -> PathBuf {
    state_path(
        "SERVAL_SOCKET",
        if cfg!(windows) { "endpoint" } else { "sock" },
    )
}

pub fn pid_path() -> PathBuf {
    let own = env_text("SERVAL_SOCKET").filter(|_| env_text("SERVAL_PID").is_none());
    own.map_or_else(
        || state_path("SERVAL_PID", "pid"),
        |sock| format!("{sock}.pid").into(),
    )
}

pub fn audit_log_path() -> Option<String> {
    let home = env_text("HOME").or_else(|| env_text("USERPROFILE"));
    if let Ok(raw) = env::var("SERVAL_AUDIT_LOG") {
        let raw = raw.trim();
        let below_home = raw
            .strip_prefix('~')
            .filter(|rest| rest.is_empty() || rest.starts_with(['/', '\\']));
        let path = below_home
            .and_then(|rest| Some(home? + rest))
            .unwrap_or_else(|| raw.into());
        let is_off = ["", "off", "none", "0", "false"].contains(&raw.to_lowercase().as_str());
        return (!is_off).then(|| absolute(path.into()));
    }
    let (var, below_home) = if cfg!(windows) {
        ("LOCALAPPDATA", "")
    } else {
        ("XDG_STATE_HOME", "/.local/state")
    };
    let shared = || {
        if cfg!(windows) {
            env::temp_dir()
        } else {
            "/tmp".into()
        }
    };
    let state_dir = env_text(var)
        .or_else(|| Some(home? + below_home))
        .map_or_else(shared, PathBuf::from);
    Some(absolute(state_dir.join("serval").join("audit.jsonl")))
}

pub fn daemon_script() -> Result<PathBuf, String> {
    if let Some(path) = env_path("SERVAL_DAEMON") {
        return if path.is_file() {
            Ok(path)
        } else {
            Err(format!("SERVAL_DAEMON is not a file: {}", path.display()))
        };
    }
    let exe = env::current_exe()
        .map(|exe| fs::canonicalize(&exe).unwrap_or(exe))
        .unwrap_or_default();
    // On Windows `canonicalize` answers with a \\?\ path, which Python does not take as a script.
    let text = exe.to_string_lossy();
    let exe = text
        .strip_prefix(r"\\?\")
        .filter(|rest| !rest.starts_with(r"UNC\"))
        .map_or(exe.as_path(), Path::new);
    let mut candidates = exe
        .ancestors()
        .skip(1)
        .take(6)
        .map(|dir| dir.join("daemon").join("serval_daemon.py"));
    candidates
        .find(|path| path.is_file())
        .ok_or_else(|| "Cannot locate daemon/serval_daemon.py (set SERVAL_DAEMON)".into())
}

pub fn below_vendor(var: &str, default: &str, rest: &str) -> PathBuf {
    env_path(var)
        .unwrap_or_else(|| default.into())
        .join("Blackmagic Design")
        .join("DaVinci Resolve")
        .join(rest)
}

/// The place on another platform would be a relative path here, where anyone may have put a file.
fn by_platform<T>(windows: T, mac: T, linux: T) -> T {
    if cfg!(windows) {
        windows
    } else if cfg!(target_os = "macos") {
        mac
    } else {
        linux
    }
}

fn installed(windows: &str, mac: &str, linux: &str) -> Option<PathBuf> {
    let mac = Path::new("/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents").join(mac);
    let path = by_platform(
        below_vendor("PROGRAMFILES", r"C:\Program Files", windows),
        mac,
        Path::new("/opt/resolve").join(linux),
    );
    Some(path).filter(|path| path.exists())
}

pub fn python() -> String {
    let resolve_python = || {
        installed(
            r"ResolvePython\ResolvePython.exe",
            "Applications/ResolvePython",
            "bin/ResolvePython",
        )
    };
    let default = if cfg!(windows) { "python" } else { "python3" };
    env_path("SERVAL_PYTHON")
        .or_else(resolve_python)
        .map_or_else(|| default.into(), |path| path.display().to_string())
}

pub fn fusionscript() -> Option<PathBuf> {
    let set = env_path("RESOLVE_SCRIPT_LIB").filter(|path| path.exists());
    set.or_else(|| {
        installed(
            "fusionscript.dll",
            "Libraries/Fusion/fusionscript.so",
            "libs/Fusion/fusionscript.so",
        )
    })
}

pub fn api_stub() -> Option<PathBuf> {
    let windows = below_vendor(
        "PROGRAMDATA",
        r"C:\ProgramData",
        r"Support\Developer\Scripting",
    );
    let mac = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting";
    let usual = by_platform(
        windows,
        mac.into(),
        "/opt/resolve/Developer/Scripting".into(),
    );
    let stub = env_path("SERVAL_API_DIR")
        .unwrap_or(usual)
        .join("DaVinciResolveScript.pyi");
    Some(stub).filter(|path| path.exists())
}
