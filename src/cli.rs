use std::fs;
use std::io::{self, Read};

use crate::api_docs;
use crate::api_search;
use crate::audit::{audit_log_path, read_audit_history};
use crate::config::env_nonempty;
use crate::daemon::{log_path, restart_daemon, rpc, rpc_no_spawn, stop_daemon};
use crate::doctor::run_doctor;
use crate::error::CliError;
use crate::json;
use crate::launch::run_launch;
use crate::output::Output;

fn read_stdin_all() -> Result<String, String> {
    let mut s = String::new();
    io::stdin()
        .read_to_string(&mut s)
        .map_err(|e| format!("Failed to read stdin: {e}"))?;
    Ok(without_bom(s))
}

fn next_val<'a>(args: &'a [String], i: &mut usize, flag: &str) -> Result<&'a str, String> {
    *i += 1;
    args.get(*i)
        .map(|s| s.as_str())
        .ok_or_else(|| format!("Missing value for {flag}"))
}

fn parse_number(raw: &str, flag: &str) -> Result<String, String> {
    parse_finite(raw, flag).map(|v| v.to_string())
}

fn parse_finite(raw: &str, flag: &str) -> Result<f64, String> {
    let v: f64 = raw
        .trim()
        .parse()
        .map_err(|_| format!("Invalid number for {flag}: {raw}"))?;
    if !v.is_finite() {
        return Err(format!("Non-finite number for {flag}: {raw}"));
    }
    Ok(if v == 0.0 { 0.0 } else { v })
}

enum Field {
    Str(&'static str),
    Target,
    Num(&'static str),
    U32(&'static str),
    Usize(&'static str),
    I64(&'static str),
    FrameOrTc(&'static str),
    Roi,
    Frames,
    True(&'static [&'static str]),
}

struct Flag(&'static [&'static str], Field);

const OUT: Flag = Flag(&["--out", "-o"], Field::Str("out"));
const TIMELINE: Flag = Flag(&["--timeline"], Field::Str("timeline"));
const MAX_DIM: Flag = Flag(&["--max-dim"], Field::U32("max_dim"));
const QUALITY: Flag = Flag(&["--quality"], Field::U32("quality"));
const FRAMES: Flag = Flag(&["--frames"], Field::Frames);
const TARGET: Flag = Flag(&["--target"], Field::Target);
const SOURCE: Flag = Flag(&["--source"], Field::Str("source"));
const CLIP: Flag = Flag(&["--clip"], Field::Str("clip"));

const INSPECT: &[Flag] = &[
    Flag(&["--window"], Field::Num("window")),
    Flag(&["--max-clips"], Field::Usize("max_clips")),
    Flag(&["--media"], Field::True(&["media"])),
    Flag(&["--markers"], Field::True(&["markers"])),
    Flag(&["--render"], Field::True(&["render"])),
    Flag(&["--all-clips"], Field::True(&["all_clips"])),
    Flag(&["--rich"], Field::True(&["rich"])),
    Flag(&["--edit"], Field::True(&["edit"])),
    Flag(
        &["--include-transcript", "--transcript"],
        Field::True(&["include_transcript"]),
    ),
    Flag(&["--tracks"], Field::Str("tracks")),
    Flag(&["--range"], Field::Str("range")),
    TIMELINE,
    Flag(
        &["--all"],
        Field::True(&["media", "markers", "render", "all_clips"]),
    ),
];
const FRAME: &[Flag] = &[
    OUT,
    Flag(&["--offset"], Field::I64("offset")),
    Flag(&["--tc"], Field::Str("tc")),
    MAX_DIM,
    QUALITY,
    Flag(&["--roi"], Field::Roi),
    TARGET,
    SOURCE,
    CLIP,
    TIMELINE,
];
const THUMBS: &[Flag] = &[
    OUT,
    FRAMES,
    Flag(&["--count"], Field::U32("count")),
    Flag(&["--start"], Field::FrameOrTc("start")),
    Flag(&["--end"], Field::FrameOrTc("end")),
    MAX_DIM,
    QUALITY,
    TARGET,
    SOURCE,
    CLIP,
    TIMELINE,
];
const GRADE: &[Flag] = &[
    TARGET,
    TIMELINE,
    SOURCE,
    Flag(&["--layer"], Field::Usize("layer")),
    Flag(&["--tc", "--timecode"], Field::Str("tc")),
    Flag(&["--track"], Field::Usize("track")),
];
const LUTS: &[Flag] = &[
    Flag(&["--kind"], Field::Str("kind")),
    Flag(&["--read"], Field::Str("read")),
];
const FUSION: &[Flag] = &[TARGET, Flag(&["--comp"], Field::Str("comp")), TIMELINE];
const DIFF: &[Flag] = &[
    Flag(&["--a"], Field::Str("a")),
    Flag(&["--b"], Field::Str("b")),
    FRAMES,
    MAX_DIM,
    QUALITY,
    Flag(&["--out-dir"], Field::Str("out_dir")),
];

fn scan<'a>(
    cmd: &str,
    args: &'a [String],
    mut take: impl FnMut(&'a str, &mut usize) -> Result<bool, CliError>,
) -> Result<(), CliError> {
    let mut i = 0;
    while i < args.len() {
        let arg = args[i].as_str();
        if !take(arg, &mut i)? {
            return Err(format!("Unknown {cmd} flag: {arg}").into());
        }
        i += 1;
    }
    Ok(())
}

fn take_flag(
    table: &[Flag],
    fields: &mut json::Obj,
    args: &[String],
    i: &mut usize,
) -> Result<bool, CliError> {
    let Some(Flag(names, field)) = table.iter().find(|f| f.0.contains(&args[*i].as_str())) else {
        return Ok(false);
    };
    let name = names[0];
    let f = std::mem::take(fields);
    *fields = match field {
        Field::True(keys) => keys.iter().fold(f, |f, k| f.raw(k, true)),
        Field::Str(key) => f.str(key, next_val(args, i, name)?),
        Field::Target => {
            let raw = next_val(args, i, name)?;
            if raw.trim_start().starts_with('{') {
                let obj = json::parse_object(raw, "Target selector must be a JSON object")
                    .map_err(|e| {
                        CliError::new(
                            "INVALID_PARAMS",
                            format!("Target selector is not valid JSON: {e}"),
                            false,
                            None,
                        )
                    })?
                    .compact();
                f.raw("target", obj)
            } else {
                f.str("target", raw)
            }
        }
        Field::Num(key) => f.raw(key, parse_number(next_val(args, i, name)?, name)?),
        Field::U32(key) => f.raw(key, parse_int::<u32>(next_val(args, i, name)?, name)?),
        Field::Usize(key) => f.raw(key, parse_int::<usize>(next_val(args, i, name)?, name)?),
        Field::I64(key) => f.raw(key, parse_int::<i64>(next_val(args, i, name)?, name)?),
        Field::FrameOrTc(key) => {
            let raw = next_val(args, i, name)?;
            match raw.trim().parse::<i64>() {
                Ok(n) => f.raw(key, n),
                Err(_) => f.str(key, raw),
            }
        }
        Field::Roi => {
            let nums = next_val(args, i, name)?
                .split(',')
                .map(|s| parse_number(s, name))
                .collect::<Result<Vec<_>, _>>()?;
            if nums.len() != 4 {
                return Err("--roi expects 4 comma-separated floats: x,y,w,h".into());
            }
            f.raw("roi", format!("[{}]", nums.join(",")))
        }
        Field::Frames => {
            let nums = next_val(args, i, name)?
                .split(',')
                .map(|s| {
                    s.trim()
                        .parse::<i64>()
                        .map(|n| n.to_string())
                        .map_err(|_| format!("Invalid frame offset: {s}"))
                })
                .collect::<Result<Vec<_>, _>>()?;
            f.raw("frames", format!("[{}]", nums.join(",")))
        }
    };
    Ok(true)
}

fn parse_flags(cmd: &str, args: &[String], table: &[Flag]) -> Result<json::Obj, CliError> {
    let mut fields = json::Obj::default();
    scan(cmd, args, |_, i| take_flag(table, &mut fields, args, i))?;
    Ok(fields)
}

fn parse_int<T: std::str::FromStr>(raw: &str, flag: &str) -> Result<T, String> {
    raw.parse::<T>().map_err(|_| format!("Invalid {flag}"))
}

fn audit_args(args: &[String]) -> Result<(json::Obj, Option<usize>), CliError> {
    let mut fields = json::Obj::default();
    let mut history = None;
    scan("audit", args, |arg, i| {
        if arg != "--history" {
            return take_flag(&[TIMELINE], &mut fields, args, i);
        }
        history = Some(match args.get(*i + 1).filter(|n| !n.starts_with("--")) {
            Some(n) => {
                *i += 1;
                n.parse::<usize>()
                    .map_err(|_| format!("Invalid --history count: {n}"))?
            }
            None => 20,
        });
        Ok(true)
    })?;
    Ok((fields, history))
}

/// Windows PowerShell 5.1 starts the UTF-8 files it writes with a byte order mark.
fn without_bom(text: String) -> String {
    text.strip_prefix('\u{feff}')
        .map(str::to_string)
        .unwrap_or(text)
}

fn read_source<'a>(
    cmd: &str,
    args: &'a [String],
    inline: &[&str],
    mut take: impl FnMut(&'a str, &mut usize) -> Result<bool, CliError>,
) -> Result<String, CliError> {
    let mut source = None;
    scan(cmd, args, |arg, i| {
        source = Some(match arg {
            _ if inline.contains(&arg) => next_val(args, i, inline[0])?.to_string(),
            "--file" | "-f" => {
                let p = next_val(args, i, "--file")?;
                without_bom(fs::read_to_string(p).map_err(|e| format!("Cannot read {p}: {e}"))?)
            }
            "--stdin" => read_stdin_all()?,
            _ if !arg.starts_with('-') && source.is_none() => arg.to_string(),
            _ => return take(arg, i),
        });
        Ok(true)
    })?;
    source.map_or_else(|| read_stdin_all().map_err(CliError::from), Ok)
}

fn do_payload(
    args: &[String],
    lut_dir: Option<String>,
    audit_log: Option<String>,
) -> Result<String, CliError> {
    let (mut dry_run, mut snapshot, mut stop_on_error) = (false, false, true);
    let ops_json = read_source("do", args, &["--ops"], |arg, _| {
        match arg {
            "--dry-run" => dry_run = true,
            "--snapshot" => snapshot = true,
            "--continue-on-error" => stop_on_error = false,
            _ => return Ok(false),
        }
        Ok(true)
    })?;
    let trimmed = ops_json.trim();
    if trimmed.is_empty() {
        return Err("Empty ops payload (pass --ops '[...]', --file, or pipe stdin)".into());
    }
    let single_line = json::parse_container(trimmed)
        .map_err(|e| format!("Invalid ops JSON: {e}"))?
        .compact();
    Ok(json::Obj::default()
        .raw("ops", single_line)
        .raw("dry_run", dry_run)
        .raw("snapshot", snapshot)
        .raw("stop_on_error", stop_on_error)
        .opt_str("lutDir", lut_dir)
        .opt_str("auditLog", audit_log)
        .build())
}

fn lut_dir() -> Option<String> {
    env_nonempty("SERVAL_LUT_DIR")
}

fn audit_log() -> Option<String> {
    audit_log_path().map(|p| p.display().to_string())
}

fn diff_payload(args: &[String]) -> Result<String, CliError> {
    let fields = parse_flags("diff", args, DIFF)?;
    if !fields.has("a") {
        return Err("diff requires --a <timelineA>".into());
    }
    if !fields.has("frames") {
        return Err("diff requires --frames <f1,f2,...>".into());
    }
    Ok(fields.build())
}

fn exec_payload(args: &[String], audit_log: Option<String>) -> Result<(String, u64), CliError> {
    let mut timeout = 30.0;
    let src = read_source("exec", args, &["--code", "-c"], |arg, i| {
        if arg != "--timeout" {
            return Ok(false);
        }
        timeout = parse_finite(next_val(args, i, "--timeout")?, "--timeout")?;
        Ok(true)
    })?;
    let payload = json::Obj::default()
        .str("code", &src)
        .raw("timeout", timeout)
        .opt_str("auditLog", audit_log)
        .build();
    Ok((payload, (timeout.ceil() as u64).saturating_add(10)))
}

fn cmd_api(args: &[String]) -> Result<Output, CliError> {
    let mut query: Vec<&str> = Vec::new();
    let mut class_filter = None;
    let mut stub_filter = None;
    let mut limit = None;
    let mut doc = None;
    let mut section = None;
    let mut changelog = false;
    let mut since = None;
    let mut end_of_flags = false;
    scan("api", args, |arg, i| {
        match arg {
            _ if end_of_flags || !arg.starts_with('-') => query.push(arg),
            "--" => end_of_flags = true,
            "--class" | "-c" => class_filter = Some(next_val(args, i, "--class")?),
            "--stub" => {
                let stub = next_val(args, i, "--stub")?;
                stub_filter = Some(api_search::Stub::parse_filter(stub)?);
            }
            "--doc" => doc = Some(api_docs::Doc::parse(next_val(args, i, "--doc")?)?),
            "--section" => section = Some(next_val(args, i, "--section")?),
            "--changelog" => changelog = true,
            "--since" => since = Some(next_val(args, i, "--since")?),
            "--limit" | "-n" => {
                limit = Some(parse_int(next_val(args, i, "--limit")?, "--limit")?);
            }
            _ => return Ok(false),
        }
        Ok(true)
    })?;
    if doc.is_some() && changelog {
        return Err("--doc cannot be combined with --changelog".into());
    }
    let query = query.join(" ");
    if (doc.is_some() || changelog)
        && (!query.trim().is_empty()
            || class_filter.is_some()
            || stub_filter.is_some()
            || limit.is_some())
    {
        return Err(
            "A query, --class, --stub and --limit only apply to a stub search, not to --doc or --changelog"
                .into(),
        );
    }
    if section.is_some() && doc.is_none() {
        return Err("--section requires --doc".into());
    }
    if since.is_some() && !changelog {
        return Err("--since requires --changelog".into());
    }
    let out = if let Some(doc) = doc {
        api_docs::read_doc(doc, section)?
    } else if changelog {
        api_docs::read_changelog(since)?
    } else {
        api_search::search_api(&query, class_filter, stub_filter.flatten(), limit)?
    };
    Ok(Output::Text(format!("{out}\n")))
}

fn cmd_daemon(args: &[String]) -> Result<Output, CliError> {
    let action = args.first().map(|s| s.as_str()).unwrap_or("status");
    let force = matches!(action, "stop" | "restart") && args.get(1).is_some_and(|a| a == "--force");
    if let Some(extra) = args.get(1 + usize::from(force)) {
        return Err(format!("Unknown daemon argument: {extra}").into());
    }
    match action {
        "status" => rpc_no_spawn("ping", "{}", 5).map(Output::Json),
        "start" => rpc("ping", "{}", 10).map(Output::Json),
        "stop" => stop_daemon(force).map(Output::Json),
        "restart" => restart_daemon(force).map(Output::Json),
        "log" => {
            let lp = log_path();
            match fs::read(&lp) {
                Ok(bytes) => Ok(Output::Text(String::from_utf8_lossy(&bytes).into_owned())),
                Err(e) if e.kind() == io::ErrorKind::NotFound => {
                    Ok(Output::Text(format!("(no log yet at {})\n", lp.display())))
                }
                Err(e) => Err(format!("Cannot read {}: {e}", lp.display()).into()),
            }
        }
        other => Err(
            format!("Unknown daemon action: {other} (use status|start|stop|restart|log)").into(),
        ),
    }
}

pub fn run(sub: &str, args: &[String]) -> Result<Output, CliError> {
    let (payload, timeout) = match sub {
        "status" => (parse_flags("status", args, &[])?.build(), 30),
        "doctor" => {
            let flags = parse_flags(
                "doctor",
                args,
                &[Flag(&["--no-probe"], Field::True(&["no_probe"]))],
            )?;
            return Ok(run_doctor(flags.has("no_probe")));
        }
        "launch" => {
            let mut timeout = 60;
            scan("launch", args, |arg, i| {
                if arg != "--timeout" {
                    return Ok(false);
                }
                timeout = parse_int::<u64>(next_val(args, i, "--timeout")?, "--timeout")?;
                Ok(true)
            })?;
            return run_launch(timeout);
        }
        "inspect" => (parse_flags("inspect", args, INSPECT)?.build(), 60),
        "audit" => {
            let (fields, history) = audit_args(args)?;
            if fields.has("timeline") && history.is_some() {
                return Err("--timeline cannot be combined with --history".into());
            }
            if let Some(n) = history {
                return Ok(read_audit_history(n)?);
            }
            (fields.build(), 60)
        }
        "do" => (do_payload(args, lut_dir(), audit_log())?, 300),
        "frame" => (parse_flags("frame", args, FRAME)?.build(), 120),
        "thumbs" => (parse_flags("thumbs", args, THUMBS)?.build(), 120),
        "diff" => (diff_payload(args)?, 180),
        "grade" => (parse_flags("grade", args, GRADE)?.build(), 60),
        "luts" => (
            parse_flags("luts", args, LUTS)?
                .opt_str("lutDir", lut_dir())
                .build(),
            30,
        ),
        "extras" => (parse_flags("extras", args, &[])?.build(), 30),
        "fusion" => (parse_flags("fusion", args, FUSION)?.build(), 60),
        "jobs" => (parse_flags("jobs", args, &[])?.build(), 30),
        "exec" => exec_payload(args, audit_log())?,
        "api" => return cmd_api(args),
        "daemon" => return cmd_daemon(args),
        other => return Err(format!("Unknown command: {other} (run `serval --help`)").into()),
    };
    rpc(sub, &payload, timeout).map(Output::Json)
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
            build(
                "inspect",
                &[
                    "--edit",
                    "--tracks",
                    "V1,A2",
                    "--range",
                    "01:00:00:00..86500"
                ],
                INSPECT
            )
            .unwrap(),
            r#"{"edit":true,"tracks":"V1,A2","range":"01:00:00:00..86500"}"#
        );
        assert_eq!(
            build("frame", &["-o"], FRAME).unwrap_err().message,
            "Missing value for --out"
        );
        assert_eq!(
            build("thumbs", &["--max-dim", "-1"], THUMBS)
                .unwrap_err()
                .message,
            "Invalid --max-dim"
        );
        assert_eq!(
            build(
                "thumbs",
                &["--count", "8", "--start", "10", "--end", "90"],
                THUMBS
            )
            .unwrap(),
            r#"{"count":8,"start":10,"end":90}"#
        );
        assert_eq!(
            build("frame", &["--source", "clip", "--clip", "A 1"], FRAME).unwrap(),
            r#"{"source":"clip","clip":"A 1"}"#
        );
        assert_eq!(
            build("grade", &["--target", "V1:0", "--source", "item"], GRADE).unwrap(),
            r#"{"target":"V1:0","source":"item"}"#
        );
        assert_eq!(
            build("fusion", &["--target", r#" {"ids": ["v1-0"]} "#], FUSION).unwrap(),
            r#"{"target":{"ids":["v1-0"]}}"#
        );
        let bad_target = build("fusion", &["--target", r#"{"ids": ["#], FUSION).unwrap_err();
        assert_eq!(bad_target.code, "INVALID_PARAMS");
        let trailing = build("fusion", &["--target", r#"{"a":1}{"b":2}"#], FUSION).unwrap_err();
        assert_eq!(trailing.code, "INVALID_PARAMS");
        assert_eq!(
            build("luts", &["--kind"], LUTS).unwrap_err().message,
            "Missing value for --kind"
        );
        assert_eq!(
            build("luts", &["--read", "Film/look.dctl"], LUTS).unwrap(),
            r#"{"read":"Film/look.dctl"}"#
        );
        assert_eq!(
            build("inspect", &["--include-transcript"], INSPECT).unwrap(),
            r#"{"include_transcript":true}"#
        );
        assert_eq!(
            build("inspect", &["--transcript"], INSPECT).unwrap(),
            r#"{"include_transcript":true}"#
        );
        assert_eq!(
            build(
                "grade",
                &[
                    "--source",
                    "item",
                    "--layer",
                    "2",
                    "--timecode",
                    "01:00:02:00",
                    "--track",
                    "1"
                ],
                GRADE
            )
            .unwrap(),
            r#"{"source":"item","layer":2,"tc":"01:00:02:00","track":1}"#
        );
        assert_eq!(
            build(
                "thumbs",
                &[
                    "--source",
                    "timeline",
                    "--start",
                    "01:00:01:00",
                    "--end",
                    "01:00:05:00",
                    "--count",
                    "4"
                ],
                THUMBS
            )
            .unwrap(),
            r#"{"source":"timeline","start":"01:00:01:00","end":"01:00:05:00","count":4}"#
        );
        assert_eq!(
            build(
                "thumbs",
                &["--source", "clip", "--clip", "A001.mov", "--count", "3"],
                THUMBS
            )
            .unwrap(),
            r#"{"source":"clip","clip":"A001.mov","count":3}"#
        );
        assert_eq!(
            build("diff", &["--frames", ""], DIFF).unwrap_err().message,
            "Invalid frame offset: "
        );
        let history = |a: &[&str]| audit_args(&args(a)).map(|(_, n)| n);
        assert_eq!(
            history(&["--history", "x"]).unwrap_err().message,
            "Invalid --history count: x"
        );
        assert_eq!(history(&["--history"]), Ok(Some(20)));
        assert_eq!(
            history(&["--history", "5", "--history", "--timeline", "T"]),
            Ok(Some(20))
        );
        assert_eq!(
            build("fusion", &["--target", "V2:0", "--comp", "2"], FUSION).unwrap(),
            r#"{"target":"V2:0","comp":"2"}"#
        );
        assert_eq!(
            build("status", &["x"], &[]).unwrap_err().message,
            "Unknown status flag: x"
        );
        assert_eq!(
            do_payload(&args(&["--ops", r#"[{"op":"save_project"}]"#]), None, None).unwrap(),
            r#"{"ops":[{"op":"save_project"}],"dry_run":false,"snapshot":false,"stop_on_error":true,"lutDir":null,"auditLog":null}"#
        );
        assert_eq!(
            do_payload(
                &args(&["--ops", r#"[{"op":"save_project"}]"#]),
                Some("/tmp/luts".into()),
                Some("/tmp/audit.jsonl".into())
            )
            .unwrap(),
            r#"{"ops":[{"op":"save_project"}],"dry_run":false,"snapshot":false,"stop_on_error":true,"lutDir":"/tmp/luts","auditLog":"/tmp/audit.jsonl"}"#
        );
        assert_eq!(
            exec_payload(
                &args(&["--timeout", "5", "a = \"1\""]),
                Some("/tmp/audit.jsonl".into())
            )
            .unwrap(),
            (
                r#"{"code":"a = \"1\"","timeout":5,"auditLog":"/tmp/audit.jsonl"}"#.to_string(),
                15
            )
        );
        assert_eq!(
            exec_payload(&args(&["--timeout", "0.5", "a"]), None).unwrap(),
            (
                r#"{"code":"a","timeout":0.5,"auditLog":null}"#.to_string(),
                11
            )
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
