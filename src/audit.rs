use std::env;
use std::fs;
use std::io;
use std::path::PathBuf;

use crate::json::{self, Obj};
use crate::output::Output;

fn expand_tilde_with_home(raw: &str, home: Option<&str>) -> PathBuf {
    if let Some(h) = home.filter(|s| !s.trim().is_empty()) {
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
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .or_else(|| {
            home.filter(|h| !h.trim().is_empty()).map(|h| {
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
        env::var("LOCALAPPDATA").ok()
    } else {
        env::var("XDG_STATE_HOME").ok()
    };
    let home = env::var("HOME")
        .ok()
        .or_else(|| env::var("USERPROFILE").ok());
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
    let text = match fs::read_to_string(&path) {
        Ok(t) => t,
        Err(e) if e.kind() == io::ErrorKind::NotFound => String::new(),
        Err(e) => {
            return Err(format!("Failed to read audit log {}: {e}", path.display()));
        }
    };

    let mut valid_entries: Vec<String> = Vec::new();
    let mut skipped_malformed: usize = 0;
    for raw_line in text.lines() {
        let trimmed = raw_line.trim();
        if trimmed.is_empty() {
            continue;
        }
        match json::parse_object(trimmed, "Expected a JSON object") {
            Ok(obj) => valid_entries.push(obj.compact()),
            Err(_) => skipped_malformed += 1,
        }
    }

    let tail = &valid_entries[valid_entries.len().saturating_sub(limit)..];
    let mut data = Obj::default()
        .raw("enabled", true)
        .str("path", &path.display().to_string())
        .raw("count", tail.len());
    if skipped_malformed > 0 {
        data = data.raw("skippedMalformed", skipped_malformed);
    }
    data = data.raw("entries", format!("[{}]", tail.join(",")));
    Ok(Output::json(
        Obj::default()
            .raw("ok", true)
            .raw("data", data.build())
            .build(),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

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
