use std::env;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

use crate::config::env_nonempty;
use crate::json::{self, Obj};
use crate::output::Output;

const AUDIT_KEEP_ARCHIVES: usize = 5;

fn expand_tilde_with_home(raw: &str, home: Option<&str>) -> PathBuf {
    if let Some(h) = home {
        if raw == "~" {
            return PathBuf::from(h);
        }
        if let Some(rest) = raw.strip_prefix("~/").or_else(|| raw.strip_prefix("~\\")) {
            return PathBuf::from(h).join(rest);
        }
    }
    PathBuf::from(raw)
}

fn audit_log_path_from_env(
    audit_env: Option<&str>,
    state_override: Option<&str>,
    home: Option<&str>,
) -> Option<PathBuf> {
    if let Some(p) = audit_env {
        let t = p.trim();
        if t.is_empty() || matches!(t.to_lowercase().as_str(), "off" | "none" | "0" | "false") {
            return None;
        }
        return Some(absolute(expand_tilde_with_home(t, home)));
    }
    let state_base = state_override
        .map(PathBuf::from)
        .or_else(|| {
            home.map(|h| {
                if cfg!(target_os = "windows") {
                    PathBuf::from(h)
                } else {
                    PathBuf::from(h).join(".local").join("state")
                }
            })
        })
        .unwrap_or_else(|| {
            if cfg!(target_os = "windows") {
                env::temp_dir()
            } else {
                PathBuf::from("/tmp")
            }
        });
    Some(absolute(state_base.join("serval").join("audit.jsonl")))
}

fn absolute(p: PathBuf) -> PathBuf {
    std::path::absolute(&p).unwrap_or(p)
}

pub fn audit_log_path() -> Option<PathBuf> {
    let audit_env = env::var("SERVAL_AUDIT_LOG").ok();
    let state_override = if cfg!(target_os = "windows") {
        env_nonempty("LOCALAPPDATA")
    } else {
        env_nonempty("XDG_STATE_HOME")
    };
    let home = env_nonempty("HOME").or_else(|| env_nonempty("USERPROFILE"));
    audit_log_path_from_env(
        audit_env.as_deref(),
        state_override.as_deref(),
        home.as_deref(),
    )
}

pub fn read_audit_history(limit: usize) -> Result<Output, String> {
    let path = match audit_log_path() {
        Some(p) => p,
        None => {
            return Ok(Output::json(
                "{\"ok\":true,\"data\":{\"enabled\":false,\"count\":0,\"entries\":[]}}".into(),
            ));
        }
    };
    let (entries, skipped_malformed) = collect_history(&path, limit)?;
    let mut data = Obj::default()
        .raw("enabled", true)
        .str("path", &path.display().to_string())
        .raw("count", entries.len());
    if skipped_malformed > 0 {
        data = data.raw("skippedMalformed", skipped_malformed);
    }
    data = data.raw("entries", format!("[{}]", entries.join(",")));
    Ok(Output::json(
        Obj::default()
            .raw("ok", true)
            .raw("data", data.build())
            .build(),
    ))
}

fn history_files(path: &Path) -> Vec<PathBuf> {
    let with_suffix = |suffix: &str| {
        let mut name = path.as_os_str().to_owned();
        name.push(suffix);
        PathBuf::from(name)
    };
    let mut files = vec![path.to_path_buf(), with_suffix(".rotating")];
    files.extend((1..=AUDIT_KEEP_ARCHIVES).map(|n| with_suffix(&format!(".{n}"))));
    files
}

fn collect_history(path: &Path, limit: usize) -> Result<(Vec<String>, usize), String> {
    let mut chunks: Vec<Vec<String>> = Vec::new();
    let mut collected = 0;
    let mut skipped_malformed = 0;
    for file in history_files(path) {
        let bytes = match fs::read(&file) {
            Ok(b) => b,
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            Err(e) => {
                return Err(format!("Failed to read audit log {}: {e}", file.display()));
            }
        };
        let mut entries = Vec::new();
        let text = String::from_utf8_lossy(&bytes);
        for line in text.lines().map(str::trim).filter(|l| !l.is_empty()) {
            match json::parse_object(line, "Expected a JSON object") {
                Ok(obj) => entries.push(obj.compact()),
                Err(_) => skipped_malformed += 1,
            }
        }
        let wanted = limit - collected;
        entries.drain(..entries.len().saturating_sub(wanted));
        collected += entries.len();
        chunks.push(entries);
        if collected >= limit {
            break;
        }
    }
    Ok((
        chunks.into_iter().rev().flatten().collect(),
        skipped_malformed,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn history_reads_newest_entries_across_rotation_files_in_order() {
        let dir = env::temp_dir().join(format!("serval-audit-history-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let log = dir.join("audit.jsonl");
        let write = |suffix: &str, body: &[u8]| {
            fs::write(format!("{}{suffix}", log.display()), body).unwrap();
        };
        write("", b"{\"n\":9}\n");
        write(".rotating", b"{\"n\":7}\n{\"n\":8}\n");
        write(
            ".1",
            b"{\"n\":5}\nnot json\n{\"clip\":\"\xe7\x89\n{\"n\":6}\n",
        );
        write(".3", b"{\"n\":1}\n{\"n\":2}\n");
        write(".6", b"{\"n\":0}\n");
        let seqs = |limit| {
            let (entries, skipped) = collect_history(&log, limit).unwrap();
            (entries.join(","), skipped)
        };
        assert_eq!(seqs(0), (String::new(), 0));
        assert_eq!(seqs(1), ("{\"n\":9}".to_string(), 0));
        assert_eq!(seqs(3), ("{\"n\":7},{\"n\":8},{\"n\":9}".to_string(), 0));
        assert_eq!(
            seqs(4),
            ("{\"n\":6},{\"n\":7},{\"n\":8},{\"n\":9}".to_string(), 2)
        );
        assert_eq!(
            seqs(100),
            (
                "{\"n\":1},{\"n\":2},{\"n\":5},{\"n\":6},{\"n\":7},{\"n\":8},{\"n\":9}".to_string(),
                2
            )
        );
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn audit_keep_archives_matches_daemon() {
        let daemon = include_str!("../daemon/audit_log.py");
        let value = daemon
            .lines()
            .find_map(|l| l.strip_prefix("AUDIT_KEEP_ARCHIVES = "))
            .expect("AUDIT_KEEP_ARCHIVES in daemon");
        assert_eq!(value.trim().parse(), Ok(AUDIT_KEEP_ARCHIVES));
    }

    #[test]
    fn audit_log_path_expands_tilde_and_respects_disable() {
        assert_eq!(
            audit_log_path_from_env(Some("~/serval.jsonl"), None, Some("/Users/tester")),
            Some(absolute(PathBuf::from("/Users/tester/serval.jsonl")))
        );
        assert_eq!(
            audit_log_path_from_env(Some("off"), None, Some("/Users/tester")),
            None
        );
        assert_eq!(
            audit_log_path_from_env(Some("   "), None, Some("/Users/tester")),
            None
        );
        assert_eq!(
            audit_log_path_from_env(None, Some("/var/state"), Some("/Users/tester")),
            Some(absolute(PathBuf::from("/var/state/serval/audit.jsonl")))
        );
        let cwd = env::current_dir().unwrap();
        assert_eq!(
            audit_log_path_from_env(Some("rel/audit.jsonl"), None, None),
            Some(cwd.join("rel/audit.jsonl"))
        );
        assert_eq!(
            audit_log_path_from_env(None, Some("state"), None),
            Some(cwd.join("state/serval/audit.jsonl"))
        );
    }
}
