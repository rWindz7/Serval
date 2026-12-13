use std::path::PathBuf;

pub fn env_nonempty(name: &str) -> Option<String> {
    std::env::var(name)
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
}

pub fn win_resolve_dir() -> PathBuf {
    PathBuf::from(std::env::var("PROGRAMFILES").unwrap_or_else(|_| r"C:\Program Files".into()))
        .join("Blackmagic Design")
        .join("DaVinci Resolve")
}
