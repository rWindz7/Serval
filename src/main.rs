mod api_search;

use std::env;
use std::ffi::OsString;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Write};
#[cfg(windows)]
use std::net::TcpStream;
#[cfg(unix)]
use std::os::fd::AsRawFd;
#[cfg(unix)]
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
#[cfg(unix)]
use std::os::unix::net::UnixStream;
#[cfg(unix)]
use std::os::unix::process::CommandExt;
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};
use std::thread;
use std::time::{Duration, Instant};

#[cfg(unix)]
const DEFAULT_RESOLVE_PYTHONS: &[&str] = &[
    "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Applications/ResolvePython",
    "/opt/resolve/bin/ResolvePython",
];

const MAX_LINE_BYTES: usize = 8 * 1024 * 1024;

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
#[cfg(all(target_os = "linux", not(any(target_arch = "aarch64", target_arch = "arm"))))]
const O_NOFOLLOW: i32 = 0x20000;
#[cfg(all(unix, not(any(target_os = "macos", target_os = "linux"))))]
const O_NOFOLLOW: i32 = 0;

#[cfg(unix)]
extern "C" {
    fn getuid() -> u32;
    fn flock(fd: i32, operation: i32) -> i32;
    fn kill(pid: i32, sig: i32) -> i32;
}

mod json_codec {
    const MAX_DEPTH: usize = 128;

    #[derive(Debug, Default, PartialEq, Eq)]
    pub struct RpcSummary {
        pub ok: Option<bool>,
        pub data_pid: Option<i32>,
        pub endpoint_port: Option<u16>,
        pub endpoint_token: Option<String>,
    }

    enum EmitMode<'a> {
        None,
        Compact(&'a mut String),
        Pretty(&'a mut String),
    }

    struct Parser<'a> {
        src: &'a str,
        bytes: &'a [u8],
        pos: usize,
        depth: usize,
    }

    impl<'a> Parser<'a> {
        fn new(src: &'a str) -> Self {
            Self {
                src,
                bytes: src.as_bytes(),
                pos: 0,
                depth: 0,
            }
        }

        fn skip_ws(&mut self) {
            while self.pos < self.bytes.len() {
                match self.bytes[self.pos] {
                    b' ' | b'\t' | b'\n' | b'\r' => self.pos += 1,
                    _ => break,
                }
            }
        }

        fn peek(&self) -> Option<u8> {
            self.bytes.get(self.pos).copied()
        }

        fn push_indent(buf: &mut String, depth: usize) {
            for _ in 0..depth {
                buf.push_str("  ");
            }
        }

        fn parse_string(&mut self) -> Result<&'a str, String> {
            let start = self.pos;
            if self.peek() != Some(b'"') {
                return Err(format!("Expected '\"' at byte {}", self.pos));
            }
            self.pos += 1;
            while self.pos < self.bytes.len() {
                let b = self.bytes[self.pos];
                match b {
                    b'"' => {
                        self.pos += 1;
                        return Ok(&self.src[start..self.pos]);
                    }
                    b'\\' => {
                        self.pos += 1;
                        let Some(&esc) = self.bytes.get(self.pos) else {
                            return Err("Unterminated escape sequence in JSON string".into());
                        };
                        match esc {
                            b'"' | b'\\' | b'/' | b'b' | b'f' | b'n' | b'r' | b't' => {
                                self.pos += 1;
                            }
                            b'u' => {
                                self.pos += 1;
                                if self.pos + 4 > self.bytes.len() {
                                    return Err(
                                        "Incomplete \\uXXXX escape sequence in JSON string".into(),
                                    );
                                }
                                for h in &self.bytes[self.pos..self.pos + 4] {
                                    if !h.is_ascii_hexdigit() {
                                        return Err(format!(
                                            "Invalid hex digit in \\uXXXX escape at byte {}",
                                            self.pos
                                        ));
                                    }
                                }
                                self.pos += 4;
                            }
                            _ => {
                                return Err(format!(
                                    "Invalid JSON escape '\\{}' at byte {}",
                                    esc as char, self.pos
                                ));
                            }
                        }
                    }
                    0x00..=0x1F => {
                        return Err(format!(
                            "Unescaped control character 0x{b:02x} in JSON string at byte {}",
                            self.pos
                        ));
                    }
                    _ => {
                        self.pos += 1;
                    }
                }
            }
            Err("Unterminated JSON string".into())
        }

        fn parse_number(&mut self) -> Result<&'a str, String> {
            let start = self.pos;
            if self.peek() == Some(b'-') {
                self.pos += 1;
            }
            match self.peek() {
                Some(b'0') => {
                    self.pos += 1;
                    if matches!(self.peek(), Some(b'0'..=b'9')) {
                        return Err(format!("Leading zero in JSON number at byte {start}"));
                    }
                }
                Some(b'1'..=b'9') => {
                    self.pos += 1;
                    while matches!(self.peek(), Some(b'0'..=b'9')) {
                        self.pos += 1;
                    }
                }
                _ => return Err(format!("Invalid JSON number at byte {start}")),
            }

            if self.peek() == Some(b'.') {
                self.pos += 1;
                if !matches!(self.peek(), Some(b'0'..=b'9')) {
                    return Err(format!(
                        "Expected digit after decimal point at byte {}",
                        self.pos
                    ));
                }
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }

            if matches!(self.peek(), Some(b'e' | b'E')) {
                self.pos += 1;
                if matches!(self.peek(), Some(b'+' | b'-')) {
                    self.pos += 1;
                }
                if !matches!(self.peek(), Some(b'0'..=b'9')) {
                    return Err(format!(
                        "Expected digit in JSON exponent at byte {}",
                        self.pos
                    ));
                }
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }

            Ok(&self.src[start..self.pos])
        }

        fn expect_literal(&mut self, lit: &'static str) -> Result<&'static str, String> {
            if self.src[self.pos..].starts_with(lit) {
                self.pos += lit.len();
                Ok(lit)
            } else {
                Err(format!(
                    "Invalid JSON token at byte {} (expected {lit})",
                    self.pos
                ))
            }
        }

        fn parse_value(
            &mut self,
            emit: &mut EmitMode<'_>,
            summary: Option<&mut RpcSummary>,
            in_top_data: bool,
        ) -> Result<(), String> {
            self.skip_ws();
            match self.peek() {
                Some(b'{') => self.parse_object(emit, summary, in_top_data),
                Some(b'[') => self.parse_array(emit),
                Some(b'"') => {
                    let s = self.parse_string()?;
                    match emit {
                        EmitMode::None => {}
                        EmitMode::Compact(out) | EmitMode::Pretty(out) => out.push_str(s),
                    }
                    Ok(())
                }
                Some(b't') => {
                    let lit = self.expect_literal("true")?;
                    match emit {
                        EmitMode::None => {}
                        EmitMode::Compact(out) | EmitMode::Pretty(out) => out.push_str(lit),
                    }
                    Ok(())
                }
                Some(b'f') => {
                    let lit = self.expect_literal("false")?;
                    match emit {
                        EmitMode::None => {}
                        EmitMode::Compact(out) | EmitMode::Pretty(out) => out.push_str(lit),
                    }
                    Ok(())
                }
                Some(b'n') => {
                    let lit = self.expect_literal("null")?;
                    match emit {
                        EmitMode::None => {}
                        EmitMode::Compact(out) | EmitMode::Pretty(out) => out.push_str(lit),
                    }
                    Ok(())
                }
                Some(b'-' | b'0'..=b'9') => {
                    let num = self.parse_number()?;
                    match emit {
                        EmitMode::None => {}
                        EmitMode::Compact(out) | EmitMode::Pretty(out) => out.push_str(num),
                    }
                    Ok(())
                }
                Some(c) => Err(format!(
                    "Unexpected character '{}' (0x{c:02x}) at byte {}",
                    c as char, self.pos
                )),
                None => Err("Unexpected end of JSON input".into()),
            }
        }

        fn parse_object(
            &mut self,
            emit: &mut EmitMode<'_>,
            mut summary: Option<&mut RpcSummary>,
            in_top_data: bool,
        ) -> Result<(), String> {
            if self.depth >= MAX_DEPTH {
                return Err(format!("JSON nesting depth exceeds limit ({MAX_DEPTH})"));
            }
            let obj_depth = self.depth;
            self.depth += 1;
            self.pos += 1;
            self.skip_ws();

            if self.peek() == Some(b'}') {
                self.pos += 1;
                self.depth -= 1;
                match emit {
                    EmitMode::None => {}
                    EmitMode::Compact(out) | EmitMode::Pretty(out) => out.push_str("{}"),
                }
                return Ok(());
            }

            match emit {
                EmitMode::None => {}
                EmitMode::Compact(out) => out.push('{'),
                EmitMode::Pretty(out) => out.push_str("{\n"),
            }

            let mut first = true;
            loop {
                self.skip_ws();
                if !first {
                    match emit {
                        EmitMode::None => {}
                        EmitMode::Compact(out) => out.push(','),
                        EmitMode::Pretty(out) => out.push_str(",\n"),
                    }
                }
                first = false;

                if let EmitMode::Pretty(out) = emit {
                    Self::push_indent(out, self.depth);
                }

                let key = self.parse_string()?;
                match emit {
                    EmitMode::None => {}
                    EmitMode::Compact(out) => {
                        out.push_str(key);
                        out.push(':');
                    }
                    EmitMode::Pretty(out) => {
                        out.push_str(key);
                        out.push_str(": ");
                    }
                }

                self.skip_ws();
                if self.peek() != Some(b':') {
                    return Err(format!("Expected ':' after object key at byte {}", self.pos));
                }
                self.pos += 1;
                self.skip_ws();

                let is_top_ok = obj_depth == 0 && summary.is_some() && json_key_eq(key, "ok");
                let is_top_data = obj_depth == 0 && summary.is_some() && json_key_eq(key, "data");
                let is_data_pid = in_top_data && summary.is_some() && json_key_eq(key, "pid");
                let is_top_port = obj_depth == 0 && summary.is_some() && json_key_eq(key, "port");
                let is_top_token = obj_depth == 0 && summary.is_some() && json_key_eq(key, "token");

                let val_start = self.pos;
                if is_top_data {
                    self.parse_value(emit, summary.as_deref_mut(), true)?;
                } else {
                    self.parse_value(emit, None, false)?;
                }
                let val_raw = self.src[val_start..self.pos].trim();

                if is_top_ok {
                    if let Some(s) = summary.as_deref_mut() {
                        s.ok = match val_raw {
                            "true" => Some(true),
                            "false" => Some(false),
                            _ => None,
                        };
                    }
                } else if is_data_pid {
                    if let Some(s) = summary.as_deref_mut() {
                        if let Ok(pid) = val_raw.parse::<i32>() {
                            if pid > 1 {
                                s.data_pid = Some(pid);
                            }
                        }
                    }
                } else if is_top_port {
                    if let Some(s) = summary.as_deref_mut() {
                        if let Ok(port) = val_raw.parse::<u16>() {
                            if port > 0 {
                                s.endpoint_port = Some(port);
                            }
                        }
                    }
                } else if is_top_token {
                    if let Some(s) = summary.as_deref_mut() {
                        if val_raw.len() >= 2 && val_raw.starts_with('"') && val_raw.ends_with('"') {
                            s.endpoint_token = Some(val_raw[1..val_raw.len() - 1].to_string());
                        }
                    }
                }

                self.skip_ws();
                match self.peek() {
                    Some(b',') => {
                        self.pos += 1;
                    }
                    Some(b'}') => {
                        self.pos += 1;
                        self.depth -= 1;
                        match emit {
                            EmitMode::None => {}
                            EmitMode::Compact(out) => out.push('}'),
                            EmitMode::Pretty(out) => {
                                out.push('\n');
                                Self::push_indent(out, self.depth);
                                out.push('}');
                            }
                        }
                        return Ok(());
                    }
                    _ => {
                        return Err(format!(
                            "Expected ',' or '}}' in JSON object at byte {}",
                            self.pos
                        ));
                    }
                }
            }
        }

        fn parse_array(&mut self, emit: &mut EmitMode<'_>) -> Result<(), String> {
            if self.depth >= MAX_DEPTH {
                return Err(format!("JSON nesting depth exceeds limit ({MAX_DEPTH})"));
            }
            self.depth += 1;
            self.pos += 1;
            self.skip_ws();

            if self.peek() == Some(b']') {
                self.pos += 1;
                self.depth -= 1;
                match emit {
                    EmitMode::None => {}
                    EmitMode::Compact(out) | EmitMode::Pretty(out) => out.push_str("[]"),
                }
                return Ok(());
            }

            match emit {
                EmitMode::None => {}
                EmitMode::Compact(out) => out.push('['),
                EmitMode::Pretty(out) => out.push_str("[\n"),
            }

            let mut first = true;
            loop {
                self.skip_ws();
                if !first {
                    match emit {
                        EmitMode::None => {}
                        EmitMode::Compact(out) => out.push(','),
                        EmitMode::Pretty(out) => out.push_str(",\n"),
                    }
                }
                first = false;

                if let EmitMode::Pretty(out) = emit {
                    Self::push_indent(out, self.depth);
                }

                self.parse_value(emit, None, false)?;
                self.skip_ws();
                match self.peek() {
                    Some(b',') => {
                        self.pos += 1;
                    }
                    Some(b']') => {
                        self.pos += 1;
                        self.depth -= 1;
                        match emit {
                            EmitMode::None => {}
                            EmitMode::Compact(out) => out.push(']'),
                            EmitMode::Pretty(out) => {
                                out.push('\n');
                                Self::push_indent(out, self.depth);
                                out.push(']');
                            }
                        }
                        return Ok(());
                    }
                    _ => {
                        return Err(format!(
                            "Expected ',' or ']' in JSON array at byte {}",
                            self.pos
                        ));
                    }
                }
            }
        }

        fn ensure_eof(&mut self) -> Result<(), String> {
            self.skip_ws();
            if self.pos != self.bytes.len() {
                return Err(format!(
                    "Trailing characters after JSON value at byte {}",
                    self.pos
                ));
            }
            Ok(())
        }
    }

    fn json_key_eq(raw_quoted: &str, expected: &str) -> bool {
        let inner = &raw_quoted[1..raw_quoted.len() - 1];
        if !inner.contains('\\') {
            return inner == expected;
        }
        let mut decoded = String::with_capacity(inner.len());
        let bytes = inner.as_bytes();
        let mut i = 0;
        while i < bytes.len() {
            if bytes[i] == b'\\' && i + 1 < bytes.len() {
                i += 1;
                match bytes[i] {
                    b'"' => decoded.push('"'),
                    b'\\' => decoded.push('\\'),
                    b'/' => decoded.push('/'),
                    b'b' => decoded.push('\x08'),
                    b'f' => decoded.push('\x0c'),
                    b'n' => decoded.push('\n'),
                    b'r' => decoded.push('\r'),
                    b't' => decoded.push('\t'),
                    b'u' if i + 4 < bytes.len() => {
                        if let Ok(hex_str) = std::str::from_utf8(&bytes[i + 1..i + 5]) {
                            if let Ok(code) = u32::from_str_radix(hex_str, 16) {
                                if let Some(ch) = char::from_u32(code) {
                                    decoded.push(ch);
                                } else {
                                    return false;
                                }
                            }
                        }
                        i += 4;
                    }
                    _ => return false,
                }
                i += 1;
            } else {
                let ch = inner[i..].chars().next().unwrap();
                decoded.push(ch);
                i += ch.len_utf8();
            }
        }
        decoded == expected
    }

    pub fn compact_container(input: &str) -> Result<String, String> {
        let mut p = Parser::new(input);
        p.skip_ws();
        if !matches!(p.peek(), Some(b'{' | b'[')) {
            return Err("Payload must be a single JSON array or object".into());
        }
        let mut out = String::with_capacity(input.len());
        p.parse_value(&mut EmitMode::Compact(&mut out), None, false)?;
        p.ensure_eof()?;
        Ok(out)
    }

    pub fn compact_object(input: &str) -> Result<String, String> {
        let mut p = Parser::new(input);
        p.skip_ws();
        if p.peek() != Some(b'{') {
            return Err("Expected a JSON object".into());
        }
        let mut out = String::with_capacity(input.len());
        p.parse_value(&mut EmitMode::Compact(&mut out), None, false)?;
        p.ensure_eof()?;
        Ok(out)
    }

    pub fn pretty_format(input: &str) -> Result<String, String> {
        let mut p = Parser::new(input);
        let mut out = String::with_capacity(input.len() + input.len() / 2);
        p.parse_value(&mut EmitMode::Pretty(&mut out), None, false)?;
        p.ensure_eof()?;
        Ok(out)
    }

    pub fn inspect_rpc_response(input: &str) -> Result<RpcSummary, String> {
        let mut p = Parser::new(input);
        p.skip_ws();
        if p.peek() != Some(b'{') {
            return Err("RPC response must be a JSON object".into());
        }
        let mut summary = RpcSummary::default();
        p.parse_value(&mut EmitMode::None, Some(&mut summary), false)?;
        p.ensure_eof()?;
        Ok(summary)
    }
}

#[cfg(unix)]
fn current_uid() -> u32 {
    unsafe { getuid() }
}

#[cfg(windows)]
fn windows_state_dir() -> PathBuf {
    env::var("LOCALAPPDATA")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(env::temp_dir)
        .join("serval")
}

fn socket_path() -> PathBuf {
    if let Ok(p) = env::var("SERVAL_SOCKET") {
        let t = p.trim();
        if !t.is_empty() {
            return PathBuf::from(t);
        }
    }
    #[cfg(unix)]
    {
        PathBuf::from(format!("/tmp/serval-{}.sock", current_uid()))
    }
    #[cfg(windows)]
    {
        windows_state_dir().join("serval.endpoint")
    }
}

fn pid_path() -> PathBuf {
    if let Ok(p) = env::var("SERVAL_PID") {
        let t = p.trim();
        if !t.is_empty() {
            return PathBuf::from(t);
        }
    }
    #[cfg(unix)]
    {
        PathBuf::from(format!("/tmp/serval-{}.pid", current_uid()))
    }
    #[cfg(windows)]
    {
        windows_state_dir().join("serval.pid")
    }
}

fn log_path() -> PathBuf {
    if let Ok(p) = env::var("SERVAL_LOG") {
        let t = p.trim();
        if !t.is_empty() {
            return PathBuf::from(t);
        }
    }
    #[cfg(unix)]
    {
        PathBuf::from(format!("/tmp/serval-{}.log", current_uid()))
    }
    #[cfg(windows)]
    {
        windows_state_dir().join("serval.log")
    }
}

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

fn audit_log_path() -> Option<PathBuf> {
    let audit_env = env::var("SERVAL_AUDIT_LOG").ok();
    let state_override = if cfg!(target_os = "windows") {
        env::var("LOCALAPPDATA").ok()
    } else {
        env::var("XDG_STATE_HOME").ok()
    };
    let home = env::var("HOME")
        .ok()
        .or_else(|| env::var("USERPROFILE").ok());
    audit_log_path_from_env(audit_env.as_deref(), state_override.as_deref(), home.as_deref())
}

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

fn run_doctor(no_probe: bool, pretty: bool) -> Result<(String, bool), String> {
    let t0 = Instant::now();
    let python = find_python();
    let python_exists = command_exists(&python);
    let daemon_res = find_daemon_script();
    let (daemon_path, daemon_exists) = match &daemon_res {
        Ok(p) => (p.display().to_string(), true),
        Err(e) => (e.clone(), false),
    };

    let mut stub_candidates: Vec<PathBuf> = vec![
        PathBuf::from("/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/DaVinciResolveScript.pyi"),
        PathBuf::from("/opt/resolve/Developer/Scripting/DaVinciResolveScript.pyi"),
    ];
    if cfg!(target_os = "windows") {
        let prog_data = env::var("PROGRAMDATA").unwrap_or_else(|_| r"C:\ProgramData".into());
        stub_candidates.insert(
            0,
            PathBuf::from(prog_data)
                .join("Blackmagic Design")
                .join("DaVinci Resolve")
                .join("Support")
                .join("Developer")
                .join("Scripting")
                .join("DaVinciResolveScript.pyi"),
        );
    }
    let api_stub = if let Some(custom_dir) = api_search::resolve_api_dir_from_env() {
        let candidate = custom_dir.join("DaVinciResolveScript.pyi");
        candidate.exists().then_some(candidate)
    } else {
        stub_candidates.into_iter().find(|p| p.exists())
    };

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
    let fusionscript_lib = env::var("RESOLVE_SCRIPT_LIB")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .filter(|p| p.exists())
        .or_else(|| lib_candidates.into_iter().find(|p| p.exists()));

    let resolve_running = check_resolve_process();
    let scripting_mode = read_scripting_mode();
    let audit_path = audit_log_path();
    let mock_dvr_active = env::var("SERVAL_MOCK_DVR")
        .ok()
        .is_some_and(|v| !v.trim().is_empty());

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
        "{\"skipped\":true}".to_string()
    } else {
        let tp = Instant::now();
        let spawn_daemon_if_missing = true;
        match rpc_call("status", "{}", false, spawn_daemon_if_missing, 10) {
            Ok((resp, ok)) => {
                let ms = tp.elapsed().as_secs_f64() * 1000.0;
                match json_codec::compact_object(&resp) {
                    Ok(valid_resp) => {
                        if !ok {
                            issues.push(
                                "Live probe returned ok=false (see liveProbe.response for details)."
                                    .into(),
                            );
                        }
                        format!(
                            "{{\"ok\":{},\"latencyMs\":{:.2},\"response\":{}}}",
                            ok, ms, valid_resp
                        )
                    }
                    Err(e) => {
                        issues.push(format!("Live probe returned invalid JSON: {e}"));
                        format!(
                            "{{\"ok\":false,\"latencyMs\":{:.2},\"error\":{}}}",
                            ms,
                            json_escape(&format!("Invalid probe JSON: {e}"))
                        )
                    }
                }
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

    let issues_json = issues
        .iter()
        .map(|s| json_escape(s))
        .collect::<Vec<_>>()
        .join(",");

    let opt_str = |o: Option<String>| -> String {
        match o {
            Some(v) => json_escape(&v),
            None => "null".into(),
        }
    };

    let total_ms = t0.elapsed().as_secs_f64() * 1000.0;
    let out = format!(
        "{{\"ok\":true,\"ms\":{:.2},\"data\":{{\"version\":{},\"platform\":{},\"python\":{{\"path\":{},\"exists\":{}}},\"daemonScript\":{{\"path\":{},\"exists\":{}}},\"socket\":{{\"path\":{},\"exists\":{},\"mode\":{},\"daemonAlive\":{}}},\"apiStub\":{},\"fusionscriptLib\":{},\"auditLog\":{},\"resolveProcessRunning\":{},\"scriptingMode\":{},\"liveProbe\":{},\"issues\":[{}]}}}}",
        total_ms,
        json_escape(env!("CARGO_PKG_VERSION")),
        json_escape(&format!("{}-{}", env::consts::OS, env::consts::ARCH)),
        json_escape(&python),
        python_exists,
        json_escape(&daemon_path),
        daemon_exists,
        json_escape(&sock.display().to_string()),
        sock_exists,
        opt_str(sock_mode),
        daemon_alive,
        opt_str(api_stub.map(|p| p.display().to_string())),
        opt_str(fusionscript_lib.map(|p| p.display().to_string())),
        opt_str(audit_path.map(|p| p.display().to_string())),
        resolve_running,
        opt_str(scripting_mode),
        probe_json,
        issues_json,
    );
    let rendered = if pretty {
        json_codec::pretty_format(&out)?
    } else {
        out
    };
    Ok((format!("{rendered}\n"), true))
}

fn read_audit_history(limit: usize, pretty: bool) -> Result<(String, bool), String> {
    let path = match audit_log_path() {
        Some(p) => p,
        None => {
            let out = "{\"ok\":true,\"data\":{\"enabled\":false,\"count\":0,\"entries\":[]}}";
            let rendered = if pretty {
                json_codec::pretty_format(out)?
            } else {
                out.to_string()
            };
            return Ok((format!("{rendered}\n"), true));
        }
    };
    let text = match fs::read_to_string(&path) {
        Ok(t) => t,
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            let out = format!(
                "{{\"ok\":true,\"data\":{{\"enabled\":true,\"path\":{},\"count\":0,\"entries\":[]}}}}",
                json_escape(&path.display().to_string())
            );
            let rendered = if pretty {
                json_codec::pretty_format(&out)?
            } else {
                out
            };
            return Ok((format!("{rendered}\n"), true));
        }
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
        match json_codec::compact_object(trimmed) {
            Ok(obj) => valid_entries.push(obj),
            Err(_) => skipped_malformed += 1,
        }
    }

    let start = valid_entries.len().saturating_sub(limit);
    let tail = &valid_entries[start..];
    let skipped_field = if skipped_malformed > 0 {
        format!(",\"skippedMalformed\":{skipped_malformed}")
    } else {
        String::new()
    };
    let out = format!(
        "{{\"ok\":true,\"data\":{{\"enabled\":true,\"path\":{},\"count\":{}{},\"entries\":[{}]}}}}",
        json_escape(&path.display().to_string()),
        tail.len(),
        skipped_field,
        tail.join(",")
    );
    let rendered = if pretty {
        json_codec::pretty_format(&out)?
    } else {
        out
    };
    Ok((format!("{rendered}\n"), true))
}

fn find_daemon_script() -> Result<PathBuf, String> {
    if let Ok(p) = env::var("SERVAL_DAEMON") {
        let t = p.trim();
        if !t.is_empty() {
            let pb = PathBuf::from(t);
            if pb.is_file() {
                return Ok(pb);
            }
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

fn find_python() -> String {
    if let Ok(p) = env::var("SERVAL_PYTHON") {
        let t = p.trim();
        if !t.is_empty() {
            return t.to_string();
        }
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
            PathBuf::from(r"C:\Program Files\Blackmagic Design\DaVinci Resolve\ResolvePython\ResolvePython.exe"),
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

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn lock_path_for(sock: &Path) -> PathBuf {
    let mut os = OsString::from(sock.as_os_str());
    os.push(".lock");
    PathBuf::from(os)
}

#[cfg(unix)]
struct ClientConn {
    stream: UnixStream,
    token: Option<String>,
}

#[cfg(windows)]
struct ClientConn {
    stream: TcpStream,
    token: Option<String>,
}

#[cfg(unix)]
fn connect_endpoint(sock: &Path) -> Result<ClientConn, String> {
    let stream = UnixStream::connect(sock)
        .map_err(|e| format!("Failed to connect to {}: {e}", sock.display()))?;
    Ok(ClientConn {
        stream,
        token: None,
    })
}

#[cfg(windows)]
fn connect_endpoint(endpoint_file: &Path) -> Result<ClientConn, String> {
    let text = fs::read_to_string(endpoint_file)
        .map_err(|e| format!("Failed to read endpoint {}: {e}", endpoint_file.display()))?;
    let summary = json_codec::inspect_rpc_response(&text)
        .map_err(|e| format!("Invalid endpoint descriptor {}: {e}", endpoint_file.display()))?;
    let port = summary
        .endpoint_port
        .ok_or_else(|| format!("Missing port in endpoint {}", endpoint_file.display()))?;
    let token = summary
        .endpoint_token
        .ok_or_else(|| format!("Missing token in endpoint {}", endpoint_file.display()))?;
    let stream = TcpStream::connect(("127.0.0.1", port))
        .map_err(|e| format!("Failed to connect to 127.0.0.1:{port}: {e}"))?;
    Ok(ClientConn {
        stream,
        token: Some(token),
    })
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
        if let Some(parent) = lock_path.parent() {
            if !parent.as_os_str().is_empty() {
                let _ = fs::create_dir_all(parent);
            }
        }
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
        if let Some(parent) = lock_path.parent() {
            if !parent.as_os_str().is_empty() {
                let _ = fs::create_dir_all(parent);
            }
        }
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
    if let Some(parent) = log.parent() {
        if !parent.as_os_str().is_empty() {
            let _ = fs::create_dir_all(parent);
        }
    }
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

fn connect_or_spawn(auto_spawn: bool) -> Result<ClientConn, CliError> {
    let sock = socket_path();
    if let Ok(conn) = connect_endpoint(&sock) {
        return Ok(conn);
    }
    if !auto_spawn {
        return Err(CliError::new(
            "DAEMON_NOT_RUNNING",
            format!("Serval daemon is not running at {}", sock.display()),
            true,
            None,
        ));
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
    let custom_name = env::var("SERVAL_DAEMON")
        .ok()
        .and_then(|p| {
            Path::new(p.trim())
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

fn stop_daemon(pretty: bool) -> Result<(String, bool), CliError> {
    let sock = socket_path();
    let pid_file = pid_path();
    let pid_from_file = read_pid_file(&pid_file);

    match rpc_call("shutdown", "{}", pretty, false, 5) {
        Ok((resp, ok)) => {
            let pid = json_codec::inspect_rpc_response(&resp)
                .ok()
                .and_then(|s| s.data_pid)
                .or(pid_from_file);
            if let Some(p) = pid {
                if !wait_for_exit(p, Duration::from_secs(3)) && is_serval_daemon_process(p) {
                    terminate_process(p);
                    if !wait_for_exit(p, Duration::from_secs(2)) && is_serval_daemon_process(p) {
                        return Err(format!(
                            "Serval daemon (pid {p}) did not exit after shutdown and terminate"
                        )
                        .into());
                    }
                }
                cleanup_stopped_daemon_files(&sock, &pid_file, p);
            }
            Ok((resp, ok))
        }
        Err(rpc_err) => {
            if let Some(p) = pid_from_file {
                if is_serval_daemon_process(p) {
                    terminate_process(p);
                    if wait_for_exit(p, Duration::from_secs(3)) || !is_serval_daemon_process(p) {
                        cleanup_stopped_daemon_files(&sock, &pid_file, p);
                        let out = format!(
                            "{{\"ok\":true,\"data\":{{\"stopping\":true,\"pid\":{p},\"escalated\":\"SIGTERM\",\"exited\":true}}}}"
                        );
                        let rendered = if pretty {
                            json_codec::pretty_format(&out)?
                        } else {
                            out
                        };
                        return Ok((format!("{rendered}\n"), true));
                    }
                    return Err(format!(
                        "Serval daemon (pid {p}) did not exit after terminate (RPC error: {rpc_err})"
                    )
                    .into());
                }
                cleanup_stopped_daemon_files(&sock, &pid_file, p);
            }
            Err(rpc_err)
        }
    }
}

fn restart_daemon(pretty: bool) -> Result<(String, bool), CliError> {
    let sock = socket_path();
    let pid_file = pid_path();
    let pid_from_file = read_pid_file(&pid_file);
    let has_running =
        connect_endpoint(&sock).is_ok() || pid_from_file.is_some_and(is_serval_daemon_process);
    if has_running {
        if let Err(e) = stop_daemon(false) {
            if connect_endpoint(&sock).is_ok()
                || read_pid_file(&pid_file).is_some_and(is_serval_daemon_process)
            {
                return Err(e);
            }
        }
    } else if let Some(stale_pid) = pid_from_file {
        cleanup_stopped_daemon_files(&sock, &pid_file, stale_pid);
    }
    rpc_call("ping", "{}", pretty, true, 10)
}

fn rpc_call(
    cmd: &str,
    args_json: &str,
    pretty: bool,
    auto_spawn: bool,
    timeout_secs: u64,
) -> Result<(String, bool), CliError> {
    let ClientConn { stream, token } = connect_or_spawn(auto_spawn)?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(timeout_secs)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(10)));

    let token_field = match token {
        Some(t) => format!(",\"token\":{}", json_escape(&t)),
        None => String::new(),
    };
    let line = format!(
        "{{\"id\":1,\"cmd\":{},\"pretty\":{},\"args\":{}{}}}\n",
        json_escape(cmd),
        if pretty { "true" } else { "false" },
        args_json,
        token_field
    );
    exchange(stream, &line, pretty)
}

fn exchange<S: Read + Write>(
    mut stream: S,
    line: &str,
    pretty: bool,
) -> Result<(String, bool), CliError> {
    if line.trim_end_matches('\n').len() > MAX_LINE_BYTES {
        return Err(CliError::new(
            "PAYLOAD_TOO_LARGE",
            format!("Request exceeds maximum line size ({MAX_LINE_BYTES} bytes)"),
            false,
            None,
        ));
    }
    if let Err(e) = stream.write_all(line.as_bytes()) {
        let mut resp = String::new();
        let _ = BufReader::new(stream).read_line(&mut resp);
        if let Ok(summary) = json_codec::inspect_rpc_response(&resp) {
            return Ok((resp, summary.ok == Some(true)));
        }
        return Err(CliError::new(
            "DAEMON_CONNECTION_FAILED",
            format!("Socket write failed: {e}"),
            false,
            None,
        ));
    }
    let _ = stream.flush();

    let sent = |code: &'static str, msg: String| CliError::new(code, msg, false, Some(SENT_REQUEST_FIX));
    let read_failed = |e: io::Error| {
        let code = match e.kind() {
            io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut => "DAEMON_TIMEOUT",
            _ => "DAEMON_DISCONNECTED",
        };
        sent(code, format!("Socket read failed: {e}"))
    };
    let closed = || sent("DAEMON_DISCONNECTED", "Daemon closed connection without replying".into());
    let mut reader = BufReader::new(stream);
    let mut resp = String::new();
    if pretty {
        reader.read_to_string(&mut resp).map_err(read_failed)?;
    } else {
        reader.read_line(&mut resp).map_err(read_failed)?;
        if resp.is_empty() {
            return Err(closed());
        }
        if !resp.ends_with('\n') {
            return Err(sent(
                "DAEMON_DISCONNECTED",
                "Truncated response from daemon (missing trailing newline)".into(),
            ));
        }
    }
    if resp.trim().is_empty() {
        return Err(closed());
    }
    let summary = json_codec::inspect_rpc_response(&resp).map_err(|e| {
        sent(
            "DAEMON_BAD_RESPONSE",
            format!("Invalid or truncated JSON response from daemon: {e}"),
        )
    })?;
    let ok = summary.ok == Some(true);
    Ok((resp, ok))
}

const SENT_REQUEST_FIX: &str = "The daemon may still be executing this request; for write commands run `serval inspect` to verify state before deciding whether to retry.";

struct CliError {
    code: &'static str,
    message: String,
    retryable: bool,
    fix: Option<&'static str>,
}

impl CliError {
    fn new(code: &'static str, message: String, retryable: bool, fix: Option<&'static str>) -> Self {
        Self {
            code,
            message,
            retryable,
            fix,
        }
    }

    fn to_json(&self) -> String {
        let msg = json_escape(&self.message);
        let fix = self
            .fix
            .map(|f| format!(",\"fix\":{}", json_escape(f)))
            .unwrap_or_default();
        format!(
            "{{\"ok\":false,\"error\":{msg},\"errorDetail\":{{\"code\":{},\"message\":{msg},\"retryable\":{}{fix}}}}}",
            json_escape(self.code),
            self.retryable
        )
    }
}

impl From<String> for CliError {
    fn from(message: String) -> Self {
        Self::new("CLI_ERROR", message, false, None)
    }
}

impl From<&str> for CliError {
    fn from(message: &str) -> Self {
        Self::from(message.to_string())
    }
}

impl std::fmt::Display for CliError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

fn print_err_json(err: &CliError, pretty: bool) {
    let compact = err.to_json();
    if pretty {
        if let Ok(p) = json_codec::pretty_format(&compact) {
            println!("{p}");
            return;
        }
    }
    println!("{compact}");
}

fn print_help() {
    eprintln!(
        "\
Serval — Fast CLI & Resident Daemon for DaVinci Resolve 21.2+

USAGE:
  serval [--pretty | -p] <command> [options]

COMMANDS:
  status                                  Check Resolve connection, version, page, project, timeline
  doctor [--no-probe]                     Diagnose Resolve paths, scripting prefs, daemon, and live connectivity
  inspect [--window SEC] [--max-clips N] [--all-clips] [--rich] [--media] [--markers] [--render] [--all] [--timeline NAME]
                                          One-shot compact workspace snapshot (includes per-track metadata)
  audit [--timeline NAME | --history [N]] Read-only conform health check, or tail local JSONL write audit log
  do [--ops JSON | --file PATH | --stdin] [--dry-run] [--snapshot] [--continue-on-error]
                                          Execute (or dry-run preview) a batch of Resolve 21.2 ops in one turn
  frame --out PATH [--offset N | --tc TC] [--max-dim N] [--quality 1-100] [--roi x,y,w,h] [--target SEL] [--timeline NAME]
                                          Export frame via Resolve 21.2 native ExportFrame (any page)
  thumbs --out PATH --frames 0,24,48 [--max-dim N] [--quality 1-100] [--timeline NAME]
                                          Export labelled thumbnail sheet via native ExportThumbnails
  diff --a TL1 [--b TL2] --frames 0,24,48 [--max-dim N] [--quality 1-100] [--out-dir DIR]
                                          Compare two timelines frame-by-frame (ExportFrame + PSNR, restores active timeline)
  exec [--code PY | --file PATH | --stdin] [--timeout SEC]
                                          Run arbitrary Python in resident ResolvePython (zero cold start)
  api [QUERY] [--class NAME] [--stub resolve|fusion|all] [--limit N]
                                          Pure-Rust local search over Resolve 21.2 API stubs (~4–5 ms)
  daemon <status|start|stop|restart|log>  Manage resident background daemon

ENV:
  SERVAL_SOCKET       Unix socket path (default: /tmp/serval-<uid>.sock)
  SERVAL_PID          Daemon PID file path (default: /tmp/serval-<uid>.pid)
  SERVAL_LOG          Daemon log file path (default: /tmp/serval-<uid>.log)
  SERVAL_PYTHON       Python interpreter for daemon (default: ResolvePython)
  SERVAL_DAEMON       Override path to daemon/serval_daemon.py
  SERVAL_API_DIR      Override directory containing DaVinciResolveScript.pyi / FusionTools.md
  SERVAL_AUDIT_LOG    JSONL write audit log path (default: ~/.local/state/serval/audit.jsonl; 'off' to disable)
  RESOLVE_SCRIPT_LIB  Override path to fusionscript.so"
    );
}

fn read_stdin_all() -> Result<String, String> {
    let mut s = String::new();
    io::stdin()
        .read_to_string(&mut s)
        .map_err(|e| format!("Failed to read stdin: {e}"))?;
    Ok(s)
}

fn next_val<'a>(args: &'a [String], i: &mut usize, flag: &str) -> Result<&'a str, String> {
    *i += 1;
    args.get(*i)
        .map(|s| s.as_str())
        .ok_or_else(|| format!("Missing value for {flag}"))
}

fn parse_number(raw: &str, flag: &str) -> Result<String, String> {
    let v: f64 = raw
        .trim()
        .parse()
        .map_err(|_| format!("Invalid number for {flag}: {raw}"))?;
    if !v.is_finite() {
        return Err(format!("Non-finite number for {flag}: {raw}").into());
    }
    let normalized = if v == 0.0 { 0.0 } else { v };
    Ok(format!("{normalized}"))
}

fn cmd_doctor(args: &[String], pretty: bool) -> Result<(String, bool), CliError> {
    let mut no_probe = false;
    for a in args {
        match a.as_str() {
            "--no-probe" => no_probe = true,
            other => return Err(format!("Unknown doctor flag: {other}").into()),
        }
    }
    Ok(run_doctor(no_probe, pretty)?)
}

fn cmd_inspect(args: &[String], pretty: bool) -> Result<(String, bool), CliError> {
    let mut fields: Vec<String> = Vec::new();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--window" => {
                let v = parse_number(next_val(args, &mut i, "--window")?, "--window")?;
                fields.push(format!("\"window\":{v}"));
            }
            "--max-clips" => {
                let v = next_val(args, &mut i, "--max-clips")?
                    .parse::<usize>()
                    .map_err(|_| "Invalid --max-clips")?;
                fields.push(format!("\"max_clips\":{v}"));
            }
            "--media" => fields.push("\"media\":true".into()),
            "--markers" => fields.push("\"markers\":true".into()),
            "--render" => fields.push("\"render\":true".into()),
            "--all-clips" => fields.push("\"all_clips\":true".into()),
            "--rich" => fields.push("\"rich\":true".into()),
            "--timeline" => {
                let v = next_val(args, &mut i, "--timeline")?;
                fields.push(format!("\"timeline\":{}", json_escape(v)));
            }
            "--all" => {
                fields.push("\"media\":true".into());
                fields.push("\"markers\":true".into());
                fields.push("\"render\":true".into());
                fields.push("\"all_clips\":true".into());
            }
            other => return Err(format!("Unknown inspect flag: {other}").into()),
        }
        i += 1;
    }
    rpc_call("inspect", &format!("{{{}}}", fields.join(",")), pretty, true, 60)
}

fn cmd_audit(args: &[String], pretty: bool) -> Result<(String, bool), CliError> {
    let mut fields: Vec<String> = Vec::new();
    let mut has_timeline = false;
    let mut history_limit: Option<usize> = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--timeline" => {
                let v = next_val(args, &mut i, "--timeline")?;
                has_timeline = true;
                fields.push(format!("\"timeline\":{}", json_escape(v)));
            }
            "--history" => {
                if let Some(next) = args.get(i + 1) {
                    if next.starts_with("--") {
                        history_limit = Some(20);
                    } else {
                        let n = next
                            .parse::<usize>()
                            .map_err(|_| format!("Invalid --history count: {next}"))?;
                        i += 1;
                        history_limit = Some(n);
                    }
                } else {
                    history_limit = Some(20);
                }
            }
            other => return Err(format!("Unknown audit flag: {other}").into()),
        }
        i += 1;
    }
    if has_timeline && history_limit.is_some() {
        return Err("--timeline cannot be combined with --history".into());
    }
    if let Some(n) = history_limit {
        Ok(read_audit_history(n, pretty)?)
    } else {
        rpc_call("audit", &format!("{{{}}}", fields.join(",")), pretty, true, 60)
    }
}

fn cmd_do(args: &[String], pretty: bool) -> Result<(String, bool), CliError> {
    let mut ops_raw: Option<String> = None;
    let mut snapshot = false;
    let mut dry_run = false;
    let mut stop_on_error = true;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--ops" => ops_raw = Some(next_val(args, &mut i, "--ops")?.to_string()),
            "--file" | "-f" => {
                let p = next_val(args, &mut i, "--file")?;
                ops_raw = Some(fs::read_to_string(p).map_err(|e| format!("Cannot read {p}: {e}"))?);
            }
            "--stdin" => ops_raw = Some(read_stdin_all()?),
            "--dry-run" => dry_run = true,
            "--snapshot" => snapshot = true,
            "--continue-on-error" => stop_on_error = false,
            other if !other.starts_with('-') && ops_raw.is_none() => {
                ops_raw = Some(other.to_string());
            }
            other => return Err(format!("Unknown do flag: {other}").into()),
        }
        i += 1;
    }
    let ops_json = match ops_raw {
        Some(s) => s,
        None => read_stdin_all()?,
    };
    let trimmed = ops_json.trim();
    if trimmed.is_empty() {
        return Err("Empty ops payload (pass --ops '[...]', --file, or pipe stdin)".into());
    }
    let single_line = json_codec::compact_container(trimmed)
        .map_err(|e| format!("Invalid ops JSON: {e}"))?;
    let payload = format!(
        "{{\"ops\":{single_line},\"dry_run\":{dry_run},\"snapshot\":{snapshot},\"stop_on_error\":{stop_on_error}}}"
    );
    rpc_call("do", &payload, pretty, true, 300)
}

fn cmd_frame(args: &[String], pretty: bool) -> Result<(String, bool), CliError> {
    let mut fields: Vec<String> = Vec::new();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--out" | "-o" => {
                let v = next_val(args, &mut i, "--out")?;
                fields.push(format!("\"out\":{}", json_escape(v)));
            }
            "--offset" => {
                let v = next_val(args, &mut i, "--offset")?
                    .parse::<i64>()
                    .map_err(|_| "Invalid --offset")?;
                fields.push(format!("\"offset\":{v}"));
            }
            "--tc" => {
                let v = next_val(args, &mut i, "--tc")?;
                fields.push(format!("\"tc\":{}", json_escape(v)));
            }
            "--max-dim" => {
                let v = next_val(args, &mut i, "--max-dim")?
                    .parse::<u32>()
                    .map_err(|_| "Invalid --max-dim")?;
                fields.push(format!("\"max_dim\":{v}"));
            }
            "--quality" => {
                let v = next_val(args, &mut i, "--quality")?
                    .parse::<u32>()
                    .map_err(|_| "Invalid --quality")?;
                fields.push(format!("\"quality\":{v}"));
            }
            "--roi" => {
                let raw = next_val(args, &mut i, "--roi")?;
                let nums: Result<Vec<String>, String> = raw
                    .split(',')
                    .map(|s| parse_number(s.trim(), "--roi"))
                    .collect();
                let nums = nums?;
                if nums.len() != 4 {
                    return Err("--roi expects 4 comma-separated floats: x,y,w,h".into());
                }
                fields.push(format!("\"roi\":[{}]", nums.join(",")));
            }
            "--target" => {
                let v = next_val(args, &mut i, "--target")?;
                fields.push(format!("\"target\":{}", json_escape(v)));
            }
            "--timeline" => {
                let v = next_val(args, &mut i, "--timeline")?;
                fields.push(format!("\"timeline\":{}", json_escape(v)));
            }
            other => return Err(format!("Unknown frame flag: {other}").into()),
        }
        i += 1;
    }
    rpc_call("frame", &format!("{{{}}}", fields.join(",")), pretty, true, 120)
}

fn cmd_thumbs(args: &[String], pretty: bool) -> Result<(String, bool), CliError> {
    let mut fields: Vec<String> = Vec::new();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--out" | "-o" => {
                let v = next_val(args, &mut i, "--out")?;
                fields.push(format!("\"out\":{}", json_escape(v)));
            }
            "--frames" => {
                let raw = next_val(args, &mut i, "--frames")?;
                let nums: Result<Vec<String>, String> = raw
                    .split(',')
                    .map(|s| {
                        s.trim()
                            .parse::<i64>()
                            .map(|n| n.to_string())
                            .map_err(|_| format!("Invalid frame offset: {s}"))
                    })
                    .collect();
                fields.push(format!("\"frames\":[{}]", nums?.join(",")));
            }
            "--max-dim" => {
                let v = next_val(args, &mut i, "--max-dim")?
                    .parse::<u32>()
                    .map_err(|_| "Invalid --max-dim")?;
                fields.push(format!("\"max_dim\":{v}"));
            }
            "--quality" => {
                let v = next_val(args, &mut i, "--quality")?
                    .parse::<u32>()
                    .map_err(|_| "Invalid --quality")?;
                fields.push(format!("\"quality\":{v}"));
            }
            "--timeline" => {
                let v = next_val(args, &mut i, "--timeline")?;
                fields.push(format!("\"timeline\":{}", json_escape(v)));
            }
            other => return Err(format!("Unknown thumbs flag: {other}").into()),
        }
        i += 1;
    }
    rpc_call("thumbs", &format!("{{{}}}", fields.join(",")), pretty, true, 120)
}

fn cmd_diff(args: &[String], pretty: bool) -> Result<(String, bool), CliError> {
    let mut fields: Vec<String> = Vec::new();
    let mut has_a = false;
    let mut has_frames = false;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--a" => {
                let v = next_val(args, &mut i, "--a")?;
                has_a = true;
                fields.push(format!("\"a\":{}", json_escape(v)));
            }
            "--b" => {
                let v = next_val(args, &mut i, "--b")?;
                fields.push(format!("\"b\":{}", json_escape(v)));
            }
            "--frames" => {
                let raw = next_val(args, &mut i, "--frames")?;
                let nums: Result<Vec<String>, String> = raw
                    .split(',')
                    .map(|s| {
                        s.trim()
                            .parse::<i64>()
                            .map(|n| n.to_string())
                            .map_err(|_| format!("Invalid frame offset: {s}"))
                    })
                    .collect();
                let nums = nums?;
                if nums.is_empty() {
                    return Err("--frames requires at least one frame offset".into());
                }
                has_frames = true;
                fields.push(format!("\"frames\":[{}]", nums.join(",")));
            }
            "--max-dim" => {
                let v = next_val(args, &mut i, "--max-dim")?
                    .parse::<u32>()
                    .map_err(|_| "Invalid --max-dim")?;
                fields.push(format!("\"max_dim\":{v}"));
            }
            "--quality" => {
                let v = next_val(args, &mut i, "--quality")?
                    .parse::<u32>()
                    .map_err(|_| "Invalid --quality")?;
                fields.push(format!("\"quality\":{v}"));
            }
            "--out-dir" => {
                let v = next_val(args, &mut i, "--out-dir")?;
                fields.push(format!("\"out_dir\":{}", json_escape(v)));
            }
            other => return Err(format!("Unknown diff flag: {other}").into()),
        }
        i += 1;
    }
    if !has_a {
        return Err("diff requires --a <timelineA>".into());
    }
    if !has_frames {
        return Err("diff requires --frames <f1,f2,...>".into());
    }
    rpc_call("diff", &format!("{{{}}}", fields.join(",")), pretty, true, 180)
}

fn cmd_exec(args: &[String], pretty: bool) -> Result<(String, bool), CliError> {
    let mut code: Option<String> = None;
    let mut timeout: u64 = 30;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--code" | "-c" => code = Some(next_val(args, &mut i, "--code")?.to_string()),
            "--file" | "-f" => {
                let p = next_val(args, &mut i, "--file")?;
                code = Some(fs::read_to_string(p).map_err(|e| format!("Cannot read {p}: {e}"))?);
            }
            "--stdin" => code = Some(read_stdin_all()?),
            "--timeout" => {
                timeout = next_val(args, &mut i, "--timeout")?
                    .parse::<u64>()
                    .map_err(|_| "Invalid --timeout")?;
            }
            other if !other.starts_with('-') && code.is_none() => {
                code = Some(other.to_string());
            }
            other => return Err(format!("Unknown exec flag: {other}").into()),
        }
        i += 1;
    }
    let src = match code {
        Some(s) => s,
        None => read_stdin_all()?,
    };
    let payload = format!("{{\"code\":{},\"timeout\":{timeout}}}", json_escape(&src));
    rpc_call("exec", &payload, pretty, true, timeout.saturating_add(10))
}

fn cmd_api(args: &[String]) -> Result<(String, bool), CliError> {
    let mut query_parts: Vec<String> = Vec::new();
    let mut class_filter: Option<String> = None;
    let mut stub_filter = "all".to_string();
    let mut limit: Option<usize> = None;
    let mut end_of_flags = false;
    let mut i = 0;
    while i < args.len() {
        let arg = args[i].as_str();
        if end_of_flags {
            query_parts.push(arg.to_string());
            i += 1;
            continue;
        }
        match arg {
            "--" => end_of_flags = true,
            "--class" | "-c" => {
                class_filter = Some(next_val(args, &mut i, "--class")?.to_string());
            }
            "--stub" => {
                stub_filter = next_val(args, &mut i, "--stub")?.to_string();
            }
            "--limit" | "-n" => {
                let n = next_val(args, &mut i, "--limit")?
                    .parse::<usize>()
                    .map_err(|_| "Invalid --limit")?;
                limit = Some(n);
            }
            other if other.starts_with('-') => {
                return Err(format!("Unknown api flag: {other}").into());
            }
            other => query_parts.push(other.to_string()),
        }
        i += 1;
    }
    let out = api_search::search_api(
        &query_parts.join(" "),
        class_filter.as_deref(),
        &stub_filter,
        limit,
    )?;
    Ok((format!("{out}\n"), true))
}

fn cmd_daemon(args: &[String], pretty: bool) -> Result<(String, bool), CliError> {
    if args.len() > 1 {
        return Err(format!("Unknown daemon argument: {}", args[1]).into());
    }
    let action = args.first().map(|s| s.as_str()).unwrap_or("status");
    match action {
        "status" => rpc_call("ping", "{}", pretty, false, 5),
        "start" => rpc_call("ping", "{}", pretty, true, 10),
        "stop" => stop_daemon(pretty),
        "restart" => restart_daemon(pretty),
        "log" => {
            let lp = log_path();
            let content = fs::read_to_string(&lp)
                .unwrap_or_else(|_| format!("(no log yet at {})\n", lp.display()));
            Ok((content, true))
        }
        other => Err(format!(
            "Unknown daemon action: {other} (use status|start|stop|restart|log)"
        )
        .into()),
    }
}

fn split_global_flags(args: &[String]) -> (bool, &[String]) {
    let flag_count = args
        .iter()
        .take_while(|a| matches!(a.as_str(), "--pretty" | "-p"))
        .count();
    (flag_count > 0, &args[flag_count..])
}

fn main() -> ExitCode {
    let raw_args: Vec<String> = env::args().skip(1).collect();
    if raw_args.is_empty() {
        print_help();
        return ExitCode::from(2);
    }

    let (pretty, rest) = split_global_flags(&raw_args);

    if rest.is_empty() || matches!(rest[0].as_str(), "-h" | "--help" | "help") {
        print_help();
        return ExitCode::SUCCESS;
    }

    let sub = rest[0].as_str();
    let args = &rest[1..];

    let result: Result<(String, bool), CliError> = match sub {
        "status" => {
            if let Some(extra) = args.first() {
                Err(format!("Unknown status flag: {extra}").into())
            } else {
                rpc_call("status", "{}", pretty, true, 30)
            }
        }
        "doctor" => cmd_doctor(args, pretty),
        "inspect" => cmd_inspect(args, pretty),
        "audit" => cmd_audit(args, pretty),
        "do" => cmd_do(args, pretty),
        "frame" => cmd_frame(args, pretty),
        "thumbs" => cmd_thumbs(args, pretty),
        "diff" => cmd_diff(args, pretty),
        "exec" => cmd_exec(args, pretty),
        "api" => cmd_api(args),
        "daemon" => cmd_daemon(args, pretty),
        other => Err(format!("Unknown command: {other} (run `serval --help`)").into()),
    };

    match result {
        Ok((text, ok)) => {
            print!("{text}");
            if ok {
                ExitCode::SUCCESS
            } else {
                ExitCode::FAILURE
            }
        }
        Err(err) => {
            print_err_json(&err, pretty);
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use std::io::{BufRead, Read, Write};

    fn tcp_pair() -> (std::net::TcpStream, std::net::TcpStream) {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let client = std::net::TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        let (server, _) = listener.accept().unwrap();
        (client, server)
    }

    fn request_line() -> String {
        "{\"id\":1,\"cmd\":\"do\",\"pretty\":false,\"args\":{}}\n".to_string()
    }

    fn assert_error(err: &super::CliError, code: &str, retryable: bool, fix: bool) {
        assert_eq!(err.code, code, "{}", err.message);
        assert_eq!(err.retryable, retryable);
        assert_eq!(err.fix.is_some_and(|f| f.contains("serval inspect")), fix);
    }

    #[test]
    fn client_error_json_carries_error_detail() {
        assert_eq!(
            super::CliError::from("bad flag").to_json(),
            r#"{"ok":false,"error":"bad flag","errorDetail":{"code":"CLI_ERROR","message":"bad flag","retryable":false}}"#
        );
        let sent = super::CliError::new("DAEMON_TIMEOUT", "t".into(), false, Some("f"));
        assert_eq!(
            sent.to_json(),
            r#"{"ok":false,"error":"t","errorDetail":{"code":"DAEMON_TIMEOUT","message":"t","retryable":false,"fix":"f"}}"#
        );
    }

    #[test]
    fn max_line_bytes_matches_daemon() {
        let daemon = include_str!("../daemon/serval_daemon.py");
        let expr = daemon
            .lines()
            .find_map(|l| l.strip_prefix("MAX_LINE_BYTES = "))
            .expect("MAX_LINE_BYTES in daemon");
        let value: usize = expr.split('*').map(|n| n.trim().parse::<usize>().unwrap()).product();
        assert_eq!(value, super::MAX_LINE_BYTES);
    }

    #[test]
    fn missing_daemon_is_daemon_not_running() {
        std::env::set_var("SERVAL_SOCKET", std::env::temp_dir().join("serval-test-missing.sock"));
        let err = super::rpc_call("ping", "{}", false, false, 1).unwrap_err();
        assert_error(&err, "DAEMON_NOT_RUNNING", true, false);
    }

    #[test]
    fn oversize_request_is_rejected_before_sending() {
        let (client, mut server) = tcp_pair();
        client.set_read_timeout(Some(std::time::Duration::from_secs(1))).unwrap();
        let peer = std::thread::spawn(move || {
            let mut received = Vec::new();
            let _ = server.read_to_end(&mut received);
            received.len()
        });
        let line = format!("{}\n", "x".repeat(super::MAX_LINE_BYTES + 1));
        let err = super::exchange(client, &line, false).unwrap_err();
        assert_eq!(peer.join().unwrap(), 0);
        assert_error(&err, "PAYLOAD_TOO_LARGE", false, false);
    }

    #[test]
    fn read_timeout_after_send_is_daemon_timeout() {
        let (client, _server) = tcp_pair();
        client.set_read_timeout(Some(std::time::Duration::from_millis(100))).unwrap();
        let err = super::exchange(client, &request_line(), false).unwrap_err();
        assert_error(&err, "DAEMON_TIMEOUT", false, true);
    }

    #[test]
    fn close_after_send_is_daemon_disconnected() {
        let (client, server) = tcp_pair();
        let peer = std::thread::spawn(move || {
            let mut line = String::new();
            std::io::BufReader::new(server).read_line(&mut line).unwrap();
        });
        let err = super::exchange(client, &request_line(), false).unwrap_err();
        peer.join().unwrap();
        assert_error(&err, "DAEMON_DISCONNECTED", false, true);
    }

    #[cfg(unix)]
    #[test]
    fn write_failure_returns_daemon_reply_when_one_arrived() {
        let (client, mut server) = std::os::unix::net::UnixStream::pair().unwrap();
        let reply = "{\"id\":null,\"ok\":false,\"error\":\"too big\",\"errorDetail\":{\"code\":\"PAYLOAD_TOO_LARGE\",\"message\":\"too big\",\"retryable\":false}}\n";
        server.write_all(reply.as_bytes()).unwrap();
        drop(server);
        let (resp, ok) = super::exchange(client, &request_line(), false).map_err(|e| e.message).unwrap();
        assert_eq!(resp, reply);
        assert!(!ok);
    }

    #[cfg(unix)]
    #[test]
    fn write_failure_without_reply_is_connection_failed() {
        let (client, server) = std::os::unix::net::UnixStream::pair().unwrap();
        drop(server);
        let err = super::exchange(client, &request_line(), false).unwrap_err();
        assert_error(&err, "DAEMON_CONNECTION_FAILED", false, false);
    }
    #[test]
    fn global_flags_stop_at_subcommand() {
        let args: Vec<String> = ["-p", "exec", "--code", "-p"].iter().map(|s| s.to_string()).collect();
        let (pretty, rest) = super::split_global_flags(&args);
        assert!(pretty);
        assert_eq!(rest, &args[1..]);
        let (pretty, _) = super::split_global_flags(&args[1..]);
        assert!(!pretty);
    }

    use super::*;

    #[test]
    fn json_compact_blocks_frame_injection_and_invalid_json() {
        let exploit = r#"[]},"cmd":"exec","args":{"code":"import os"},"_":{"a":0"#;
        assert!(json_codec::compact_container(exploit).is_err());

        assert!(json_codec::compact_container(r#"{"a":1}{"b":2}"#).is_err());
        assert!(json_codec::compact_container(r#"[] trailing"#).is_err());

        assert!(json_codec::compact_container("true").is_err());
        assert!(json_codec::compact_container("123").is_err());
        assert!(json_codec::compact_container("\"hello\"").is_err());

        assert!(json_codec::compact_container("[\"line1\nline2\"]").is_err());
        assert!(json_codec::compact_container("[\"tab\there\"]").is_err());

        assert!(json_codec::compact_container(r#"["\x41"]"#).is_err());
        assert!(json_codec::compact_container(r#"["\u123"]"#).is_err());
        assert!(json_codec::compact_container(r#"[1, 2,]"#).is_err());
        assert!(json_codec::compact_container(r#"{"a": 01}"#).is_err());
        assert!(json_codec::compact_container(r#"{"a": +1}"#).is_err());
        assert!(json_codec::compact_container(r#"{"a": .5}"#).is_err());
        assert!(json_codec::compact_container(r#"{"a": 1.}"#).is_err());
    }

    #[test]
    fn json_compact_preserves_string_whitespace_and_escapes() {
        let input = "{\n  \"op\": \"exec\",\n  \"code\": \"a  =  1\\n\\t# keep   spaces\",\n  \"nums\": [ -0, 1.25e-3, 42 ]\n}";
        let compacted = json_codec::compact_container(input).unwrap();
        assert_eq!(
            compacted,
            "{\"op\":\"exec\",\"code\":\"a  =  1\\n\\t# keep   spaces\",\"nums\":[-0,1.25e-3,42]}"
        );

        let pretty = json_codec::pretty_format(&compacted).unwrap();
        assert!(pretty.contains("  \"op\": \"exec\""));
        assert_eq!(json_codec::compact_container(&pretty).unwrap(), compacted);
    }

    #[test]
    fn rpc_response_inspector_ignores_nested_ok_and_rejects_truncation() {
        let err_resp = r#"{"id":1,"ok":false,"error":"failed","errorDetail":{"details":{"ok":true}}}"#;
        let summary = json_codec::inspect_rpc_response(err_resp).unwrap();
        assert_eq!(summary.ok, Some(false));

        let ok_resp = r#"{"id":1,"ok":true,"data":{"stopping":true,"pid":4242}}"#;
        let summary2 = json_codec::inspect_rpc_response(ok_resp).unwrap();
        assert_eq!(summary2.ok, Some(true));
        assert_eq!(summary2.data_pid, Some(4242));

        assert!(json_codec::inspect_rpc_response(r#"{"id":1,"ok":true,"data":{"a":"#).is_err());
    }

    #[test]
    fn parse_number_rejects_non_finite_and_canonicalizes() {
        assert_eq!(parse_number("12.5", "--window").unwrap(), "12.5");
        assert_eq!(parse_number("+5", "--window").unwrap(), "5");
        assert_eq!(parse_number(".5", "--roi").unwrap(), "0.5");
        assert_eq!(parse_number("1.", "--roi").unwrap(), "1");
        assert_eq!(parse_number("-0.0", "--roi").unwrap(), "0");
        assert!(parse_number("NaN", "--window").is_err());
        assert!(parse_number("inf", "--window").is_err());
        assert!(parse_number("-inf", "--window").is_err());
        assert!(parse_number("infinity", "--window").is_err());
    }

    #[test]
    fn audit_log_path_expands_tilde_and_respects_disable() {
        assert_eq!(
            audit_log_path_from_env(Some("~/serval.jsonl"), None, Some("/Users/tester")),
            Some(PathBuf::from("/Users/tester/serval.jsonl"))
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
            Some(PathBuf::from("/var/state/serval/audit.jsonl"))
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

    #[test]
    fn scripting_mode_parser_enforces_delimiter() {
        let cfg = "System.Scripting.ModeExtra = 0\nSystem.Scripting.Mode = 1\n";
        assert_eq!(parse_scripting_mode_text(cfg), Some("Local (1)".into()));
        assert_eq!(
            parse_scripting_mode_text("System.Scripting.Mode=0\n"),
            Some("None (0)".into())
        );
        assert_eq!(parse_scripting_mode_text("System.Scripting.ModeFoo = 1"), None);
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
        assert!(!is_serval_daemon_cmdline("python3 -c import time; time.sleep(30)", ""));
        assert!(!is_serval_daemon_cmdline("vim daemon/serval_daemon.py", ""));
        assert!(!is_serval_daemon_cmdline("/usr/bin/ssh --socket foo", ""));
    }

    #[test]
    fn skills_skill_md_is_regular_file_identical_to_root() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let root_skill = root.join("SKILL.md");
        let plugin_skill = root.join("skills").join("serval").join("SKILL.md");
        let meta = fs::symlink_metadata(&plugin_skill)
            .expect("skills/serval/SKILL.md must exist");
        assert!(
            meta.file_type().is_file(),
            "skills/serval/SKILL.md must be a regular file, not a symlink (Codex plugin cache validation rejects symlinks)"
        );
        let a = fs::read(&root_skill).unwrap();
        let b = fs::read(&plugin_skill).unwrap();
        assert_eq!(a, b, "SKILL.md and skills/serval/SKILL.md must be byte-identical");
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
                in_deps = names_deps && parts.last().map_or(false, |p| p.ends_with("dependencies"));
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
