use std::fs;
use std::io::{self, Read};

use crate::api_search;
use crate::audit::read_audit_history;
use crate::daemon::{log_path, restart_daemon, stop_daemon};
use crate::doctor::run_doctor;
use crate::error::CliError;
use crate::ipc::{rpc_call, Reply};
use crate::json;

pub enum Output {
    Json(Reply),
    Text(String),
}

impl Output {
    pub fn json(body: String) -> Self {
        Self::Json(Reply { body, ok: true })
    }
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
        return Err(format!("Non-finite number for {flag}: {raw}"));
    }
    let normalized = if v == 0.0 { 0.0 } else { v };
    Ok(format!("{normalized}"))
}

enum Field {
    Str(&'static str),
    Num(&'static str),
    U32(&'static str),
    Usize(&'static str),
    I64(&'static str),
    Roi,
    Frames,
    True(&'static [&'static str]),
    OptCount(&'static str, usize),
}

struct Flag(&'static [&'static str], Field);

const OUT: Flag = Flag(&["--out", "-o"], Field::Str("out"));
const TIMELINE: Flag = Flag(&["--timeline"], Field::Str("timeline"));
const MAX_DIM: Flag = Flag(&["--max-dim"], Field::U32("max_dim"));
const QUALITY: Flag = Flag(&["--quality"], Field::U32("quality"));
const FRAMES: Flag = Flag(&["--frames"], Field::Frames);

const INSPECT: &[Flag] = &[
    Flag(&["--window"], Field::Num("window")),
    Flag(&["--max-clips"], Field::Usize("max_clips")),
    Flag(&["--media"], Field::True(&["media"])),
    Flag(&["--markers"], Field::True(&["markers"])),
    Flag(&["--render"], Field::True(&["render"])),
    Flag(&["--all-clips"], Field::True(&["all_clips"])),
    Flag(&["--rich"], Field::True(&["rich"])),
    TIMELINE,
    Flag(
        &["--all"],
        Field::True(&["media", "markers", "render", "all_clips"]),
    ),
];
const AUDIT: &[Flag] = &[
    TIMELINE,
    Flag(&["--history"], Field::OptCount("history", 20)),
];
const FRAME: &[Flag] = &[
    OUT,
    Flag(&["--offset"], Field::I64("offset")),
    Flag(&["--tc"], Field::Str("tc")),
    MAX_DIM,
    QUALITY,
    Flag(&["--roi"], Field::Roi),
    Flag(&["--target"], Field::Str("target")),
    TIMELINE,
];
const THUMBS: &[Flag] = &[OUT, FRAMES, MAX_DIM, QUALITY, TIMELINE];
const DIFF: &[Flag] = &[
    Flag(&["--a"], Field::Str("a")),
    Flag(&["--b"], Field::Str("b")),
    FRAMES,
    MAX_DIM,
    QUALITY,
    Flag(&["--out-dir"], Field::Str("out_dir")),
];

fn parse_flags(cmd: &str, args: &[String], table: &[Flag]) -> Result<json::Obj, String> {
    let mut fields = json::Obj::default();
    let mut i = 0;
    while i < args.len() {
        let arg = args[i].as_str();
        let Some(Flag(names, field)) = table.iter().find(|f| f.0.contains(&arg)) else {
            return Err(format!("Unknown {cmd} flag: {arg}"));
        };
        let name = names[0];
        fields = match field {
            Field::True(keys) => keys.iter().fold(fields, |f, k| f.raw(k, true)),
            Field::OptCount(key, default) => match args.get(i + 1).filter(|n| !n.starts_with("--"))
            {
                Some(n) => {
                    i += 1;
                    let count = n
                        .parse::<usize>()
                        .map_err(|_| format!("Invalid {name} count: {n}"))?;
                    fields.raw(key, count)
                }
                None => fields.raw(key, default),
            },
            Field::Str(key) => fields.str(key, next_val(args, &mut i, name)?),
            Field::Num(key) => fields.raw(key, parse_number(next_val(args, &mut i, name)?, name)?),
            Field::U32(key) => {
                fields.raw(key, parse_int::<u32>(next_val(args, &mut i, name)?, name)?)
            }
            Field::Usize(key) => fields.raw(
                key,
                parse_int::<usize>(next_val(args, &mut i, name)?, name)?,
            ),
            Field::I64(key) => {
                fields.raw(key, parse_int::<i64>(next_val(args, &mut i, name)?, name)?)
            }
            Field::Roi => {
                let nums = next_val(args, &mut i, name)?
                    .split(',')
                    .map(|s| parse_number(s.trim(), name))
                    .collect::<Result<Vec<_>, _>>()?;
                if nums.len() != 4 {
                    return Err("--roi expects 4 comma-separated floats: x,y,w,h".into());
                }
                fields.raw("roi", format!("[{}]", nums.join(",")))
            }
            Field::Frames => {
                let nums = next_val(args, &mut i, name)?
                    .split(',')
                    .map(|s| {
                        s.trim()
                            .parse::<i64>()
                            .map(|n| n.to_string())
                            .map_err(|_| format!("Invalid frame offset: {s}"))
                    })
                    .collect::<Result<Vec<_>, _>>()?;
                fields.raw("frames", format!("[{}]", nums.join(",")))
            }
        };
        i += 1;
    }
    Ok(fields)
}

fn parse_int<T: std::str::FromStr + std::fmt::Display>(raw: &str, flag: &str) -> Result<T, String> {
    raw.parse::<T>().map_err(|_| format!("Invalid {flag}"))
}

pub fn rpc(cmd: &str, args_json: &str, timeout_secs: u64) -> Result<Output, CliError> {
    rpc_call(cmd, args_json, true, timeout_secs).map(Output::Json)
}

fn cmd_audit(args: &[String]) -> Result<Output, CliError> {
    let fields = parse_flags("audit", args, AUDIT)?;
    let history = fields.get("history").and_then(|n| n.parse::<usize>().ok());
    if fields.has("timeline") && history.is_some() {
        return Err("--timeline cannot be combined with --history".into());
    }
    match history {
        Some(n) => Ok(read_audit_history(n)?),
        None => rpc("audit", &fields.build(), 60),
    }
}

fn cmd_do(args: &[String]) -> Result<Output, CliError> {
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
    let single_line = json::parse_container(trimmed)
        .map_err(|e| format!("Invalid ops JSON: {e}"))?
        .compact();
    let payload = format!(
        "{{\"ops\":{single_line},\"dry_run\":{dry_run},\"snapshot\":{snapshot},\"stop_on_error\":{stop_on_error}}}"
    );
    rpc("do", &payload, 300)
}

fn cmd_diff(args: &[String]) -> Result<Output, CliError> {
    let fields = parse_flags("diff", args, DIFF)?;
    if !fields.has("a") {
        return Err("diff requires --a <timelineA>".into());
    }
    if !fields.has("frames") {
        return Err("diff requires --frames <f1,f2,...>".into());
    }
    rpc("diff", &fields.build(), 180)
}

fn cmd_exec(args: &[String]) -> Result<Output, CliError> {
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
    let payload = format!("{{\"code\":{},\"timeout\":{timeout}}}", json::escape(&src));
    rpc("exec", &payload, timeout.saturating_add(10))
}

fn cmd_api(args: &[String]) -> Result<Output, CliError> {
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
        api_search::Stub::parse_filter(&stub_filter)?,
        limit,
    )?;
    Ok(Output::Text(format!("{out}\n")))
}

fn cmd_daemon(args: &[String]) -> Result<Output, CliError> {
    if args.len() > 1 {
        return Err(format!("Unknown daemon argument: {}", args[1]).into());
    }
    let action = args.first().map(|s| s.as_str()).unwrap_or("status");
    match action {
        "status" => rpc_call("ping", "{}", false, 5).map(Output::Json),
        "start" => rpc("ping", "{}", 10),
        "stop" => stop_daemon(),
        "restart" => restart_daemon(),
        "log" => {
            let lp = log_path();
            let content = fs::read_to_string(&lp)
                .unwrap_or_else(|_| format!("(no log yet at {})\n", lp.display()));
            Ok(Output::Text(content))
        }
        other => Err(
            format!("Unknown daemon action: {other} (use status|start|stop|restart|log)").into(),
        ),
    }
}

pub fn run(sub: &str, args: &[String]) -> Result<Output, CliError> {
    match sub {
        "status" => {
            parse_flags("status", args, &[])?;
            rpc("status", "{}", 30)
        }
        "doctor" => {
            let flags = parse_flags(
                "doctor",
                args,
                &[Flag(&["--no-probe"], Field::True(&["no_probe"]))],
            )?;
            Ok(run_doctor(flags.has("no_probe")))
        }
        "inspect" => rpc(
            "inspect",
            &parse_flags("inspect", args, INSPECT)?.build(),
            60,
        ),
        "audit" => cmd_audit(args),
        "do" => cmd_do(args),
        "frame" => rpc("frame", &parse_flags("frame", args, FRAME)?.build(), 120),
        "thumbs" => rpc("thumbs", &parse_flags("thumbs", args, THUMBS)?.build(), 120),
        "diff" => cmd_diff(args),
        "exec" => cmd_exec(args),
        "api" => cmd_api(args),
        "daemon" => cmd_daemon(args),
        other => Err(format!("Unknown command: {other} (run `serval --help`)").into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flag_tables_build_args_in_order_and_keep_error_text() {
        let args = |a: &[&str]| a.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        let build = |cmd, a: &[&str], t| parse_flags(cmd, &args(a), t).map(|f| f.build());
        assert_eq!(
            build(
                "frame",
                &[
                    "-o",
                    "a b.jpg",
                    "--offset",
                    "+5",
                    "--roi",
                    "1,.5,-0.0,2",
                    "--timeline",
                    "T",
                    "--timeline",
                    "U"
                ],
                FRAME
            )
            .unwrap(),
            r#"{"out":"a b.jpg","offset":5,"roi":[1,0.5,0,2],"timeline":"T","timeline":"U"}"#
        );
        assert_eq!(
            build("inspect", &["--all", "--max-clips", "3"], INSPECT).unwrap(),
            r#"{"media":true,"markers":true,"render":true,"all_clips":true,"max_clips":3}"#
        );
        assert_eq!(
            build("frame", &["-o"], FRAME).unwrap_err(),
            "Missing value for --out"
        );
        assert_eq!(
            build("thumbs", &["--max-dim", "-1"], THUMBS).unwrap_err(),
            "Invalid --max-dim"
        );
        assert_eq!(
            build("diff", &["--frames", ""], DIFF).unwrap_err(),
            "Invalid frame offset: "
        );
        assert_eq!(
            build("audit", &["--history", "x"], AUDIT).unwrap_err(),
            "Invalid --history count: x"
        );
        assert_eq!(
            build("status", &["x"], &[]).unwrap_err(),
            "Unknown status flag: x"
        );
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
}
