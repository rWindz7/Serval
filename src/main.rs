mod api_docs;
mod api_search;
mod audit;
mod cli;
mod config;
mod daemon;
mod doctor;
mod error;
mod ipc;
mod json;
mod launch;
mod output;
mod zip_read;

use std::env;
use std::ffi::OsString;
use std::io::{self, Write};
use std::process::ExitCode;

use error::CliError;
use output::Output;

const HELP: &str = "\
Serval — Fast CLI & Resident Daemon for DaVinci Resolve 21.2+

USAGE:
  serval [--pretty | -p] <command> [options]
  serval --version

COMMANDS:
  status                                  Check Resolve connection, version, page, project, timeline
  doctor [--no-probe]                     Diagnose Resolve paths, scripting prefs, daemon, and live connectivity
  launch [--timeout SEC]                  Start Resolve if it is not running, then wait until the daemon connects (default 60 s)
  inspect [--window SEC] [--max-clips N] [--all-clips] [--rich] [--edit] [--include-transcript]
          [--tracks V1,A2] [--range A..B] [--media] [--markers] [--render] [--all] [--timeline NAME]
                                          One-shot compact workspace snapshot (includes per-track metadata);
                                          --edit adds source range, speed, fades, clip markers, flags and compound clip contents;
                                          --include-transcript adds clip-mapped spoken words and speakers;
                                          --range takes frames or timecodes and keeps overlapping clips
  audit [--timeline NAME | --history [N]] Read-only conform health check, or tail local JSONL write audit log
  do [--ops JSON | --file PATH | --stdin] [--dry-run] [--snapshot] [--continue-on-error]
                                          Execute (or dry-run preview) a batch of Resolve 21.2 ops in one turn
  frame --out PATH [--offset N | --tc TC] [--max-dim N] [--quality 1-100] [--roi x,y,w,h] [--target SEL] [--timeline NAME]
        [--source timeline|item|clip|photo] [--clip NAME|ID]
                                          Export frame via Resolve 21.2 native ExportFrame (any page)
  thumbs --out PATH [--frames 0,24,48 | --count N [--start F|TC] [--end F|TC]] [--max-dim N] [--quality 1-100]
         [--target SEL] [--source timeline|item|clip|photo] [--clip NAME|ID] [--timeline NAME]
                                          Export labelled thumbnail sheet via native ExportThumbnails
  grade [--target SEL] [--source item|timeline|photo] [--layer N] [--tc TC] [--track N] [--timeline NAME]
                                          Read a node graph (tools, labels, LUTs, CDL) and color management
  luts [--kind lut|dctl|all | --read PATH]
                                          List LUT/DCTL files under Resolve's LUT folder, or read a DCTL source file
  extras                                  List Extras packages (AI models) and their install status
  diff --a TL1 [--b TL2] --frames 0,24,48 [--max-dim N] [--quality 1-100] [--out-dir DIR]
                                          Compare two timelines frame-by-frame (PSNR of JPEGs scaled to --max-dim, default 640; restores active timeline)
  fusion [--target SEL] [--comp NAME|N] [--timeline NAME]
                                          Read Fusion comps (tools, non-default inputs, links, keyframes) on timeline items
  jobs                                    Status of Resolve async jobs (scene cuts, subtitles, transcription,
                                          quick export, smart reframe, slate analysis, clone, render queue)
  exec [--code PY | --file PATH | --stdin] [--timeout SEC]
                                          Run arbitrary Python in resident ResolvePython (zero cold start; timeout 0.5-300 s, default 30)
  api [QUERY] [--class NAME] [--stub resolve|fusion|ui|all] [--limit N]
                                          Pure-Rust local search over Resolve 21.2 API stubs (~4–5 ms)
  api --doc readme|dctl|fusion-ref [--section HEADING]
                                          Heading outline of a Developer doc, or one section of it
  api --changelog [--since VERSION]       Scripting API changelog sections, newest first
  daemon <status|start|stop|restart|log>  Manage resident background daemon
  daemon <stop|restart> --force           Kill the daemon if a running command keeps it from exiting

ENV:
  SERVAL_SOCKET       Unix socket path (default: /tmp/serval-<uid>.sock)
  SERVAL_PID          Daemon PID file path (default: /tmp/serval-<uid>.pid, or <SERVAL_SOCKET>.pid if that is set)
  SERVAL_LOG          Daemon log file path (default: /tmp/serval-<uid>.log)
  SERVAL_PYTHON       Python interpreter for daemon (default: ResolvePython)
  SERVAL_DAEMON       Override path to daemon/serval_daemon.py
  SERVAL_API_DIR      Directory with DaVinciResolveScript.pyi, FusionTools.md and the --doc/--changelog files; replaces all default locations
  SERVAL_RESOLVE_MCP  ResolveMCP binary that api reads the fusion and ui stubs from (default: the installed one)
  SERVAL_LUT_DIR      Override Resolve's LUT folder used by luts and the LUT file ops
  SERVAL_AUDIT_LOG    JSONL write audit log path (default: ~/.local/state/serval/audit.jsonl; 'off' to disable), read on every call
  RESOLVE_SCRIPT_LIB  Override path to fusionscript.so
";

fn json_line(body: String, pretty: bool) -> String {
    let body = if pretty {
        json::pretty(&body).unwrap_or(body)
    } else {
        body
    };
    body + "\n"
}

/// A reader that has seen enough, such as `head`, closes the pipe early. That is not a failure.
fn write_stdout(text: &str) -> bool {
    let mut out = io::stdout().lock();
    match out.write_all(text.as_bytes()).and_then(|()| out.flush()) {
        Err(e) if e.kind() != io::ErrorKind::BrokenPipe => {
            let _ = writeln!(io::stderr(), "Cannot write output: {e}");
            false
        }
        _ => true,
    }
}

fn split_global_flags(args: &[String]) -> (bool, &[String]) {
    let flag_count = args
        .iter()
        .take_while(|a| matches!(a.as_str(), "--pretty" | "-p"))
        .count();
    (flag_count > 0, &args[flag_count..])
}

fn run(args: &[String]) -> Option<(String, bool)> {
    let (pretty, rest) = split_global_flags(args);
    let (sub, args) = rest.split_first()?;
    Some(match sub.as_str() {
        "-h" | "--help" | "help" => (HELP.to_string(), true),
        "-V" | "--version" => (format!("serval {}\n", env!("CARGO_PKG_VERSION")), true),
        _ => match cli::run(sub, args) {
            Ok(Output::Text(text)) => (text, true),
            Ok(Output::Json(reply)) => (json_line(reply.body, pretty), reply.ok),
            Err(err) => (json_line(err.to_json(), pretty), false),
        },
    })
}

fn main() -> ExitCode {
    let args: Result<Vec<String>, OsString> =
        env::args_os().skip(1).map(OsString::into_string).collect();
    let outcome = match args {
        Ok(args) => run(&args),
        Err(arg) => {
            let message = format!("Argument is not valid UTF-8: {}", arg.to_string_lossy());
            Some((json_line(CliError::from(message).to_json(), false), false))
        }
    };
    let Some((text, ok)) = outcome else {
        let _ = io::stderr().write_all(HELP.as_bytes());
        return ExitCode::from(2);
    };
    if write_stdout(&text) && ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::path::PathBuf;

    #[test]
    fn global_flags_stop_at_subcommand() {
        let args: Vec<String> = ["-p", "exec", "--code", "-p"]
            .iter()
            .map(|s| s.to_string())
            .collect();
        let (pretty, rest) = split_global_flags(&args);
        assert!(pretty);
        assert_eq!(rest, &args[1..]);
        let (pretty, _) = split_global_flags(&args[1..]);
        assert!(!pretty);
    }

    #[test]
    fn skills_skill_md_is_regular_file_identical_to_root() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let root_skill = root.join("SKILL.md");
        let plugin_skill = root.join("skills").join("serval").join("SKILL.md");
        let meta = fs::symlink_metadata(&plugin_skill).expect("skills/serval/SKILL.md must exist");
        assert!(
            meta.file_type().is_file(),
            "skills/serval/SKILL.md must be a regular file, not a symlink (Codex plugin cache validation rejects symlinks)"
        );
        let a = fs::read(&root_skill).unwrap();
        let b = fs::read(&plugin_skill).unwrap();
        assert_eq!(
            a, b,
            "SKILL.md and skills/serval/SKILL.md must be byte-identical"
        );
    }

    #[test]
    fn cargo_manifest_declares_no_dependencies() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let manifest = fs::read_to_string(root.join("Cargo.toml")).unwrap();
        let mut in_deps = false;
        let mut offending = Vec::new();
        for raw in manifest.lines() {
            let line = raw.split('#').next().unwrap_or("").trim();
            if line.starts_with('[') {
                let table = line.trim_matches(|c| c == '[' || c == ']');
                let parts: Vec<&str> = table.split('.').collect();
                let names_deps = parts.iter().any(|p| p.ends_with("dependencies"));
                in_deps = names_deps && parts.last().is_some_and(|p| p.ends_with("dependencies"));
                if names_deps && !in_deps {
                    offending.push(line.to_string());
                }
            } else if in_deps && !line.is_empty() {
                offending.push(line.to_string());
            }
        }
        assert!(
            offending.is_empty(),
            "serval ships with zero crate dependencies. Remove from Cargo.toml: {offending:?}"
        );
        let lock = fs::read_to_string(root.join("Cargo.lock")).unwrap();
        assert_eq!(
            lock.matches("[[package]]").count(),
            1,
            "Cargo.lock must list only serval itself (zero crate dependencies)"
        );
    }
}
