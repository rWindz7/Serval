use std::{collections::BTreeMap, fs, io, str};

use crate::daemon::{self, ask, rpc};
use crate::doctor::{doctor, launch};
use crate::json::{check, find, object, quote, quote_or_null, unquote};
use crate::output::{ensure, CliError, Output};
use crate::paths::{absolute, audit_log_path, env_path, env_text};

/// The commands that go to the daemon or need flags: the name, the seconds to wait for the reply, and the flags as `names:kind`.
/// The first name of a flag is, without its dashes, the field of the request. A kind is one that `parse` or `read_value` knows, or
/// the values to choose from.
const COMMANDS: &str = "\
status 30
doctor 0 --no-probe:yes
launch 0 --timeout:u64
inspect 60 --window:number --max-clips:u64 --media:yes --markers:yes --render:yes --all-clips:yes --all:yes --rich:yes --edit:yes \
    --include-transcript|--transcript:yes --tracks:text --range:text --timeline:text
audit 60 --timeline:text --history:count
do 300 --ops:source --file|-f:file --stdin:stdin --dry-run:yes --snapshot:yes --continue-on-error:yes
frame 120 --out|-o:text --offset:i64 --tc:text --max-dim:u32 --quality:u32 --roi:x,y,w,h --target:target --source:text --clip:text \
    --timeline:text
thumbs 120 --out|-o:text --frames:f1,f2,... --count:u32 --start:position --end:position --max-dim:u32 --quality:u32 --target:target \
    --source:text --clip:text --timeline:text
diff 180 --a:text --b:text --frames:f1,f2,... --max-dim:u32 --quality:u32 --out-dir:text
grade 60 --target:target --timeline:text --source:text --layer:u64 --tc|--timecode:text --track:u64
luts 30 --kind:text --read:text
extras 30
fusion 60 --target:target --comp:text --timeline:text
jobs 30
exec 0 --code|-c:source --file|-f:file --stdin:stdin --timeout:number
api 0 --class|-c:text --stub:resolve|fusion|ui|all --limit|-n:u64 --doc:readme|dctl|fusion-ref --section:text --changelog:yes \
    --since:text
";

type Fields = BTreeMap<String, String>;

fn parse(command: &str, args: &[String]) -> Result<(u64, Fields), CliError> {
    let line = COMMANDS
        .lines()
        .map(str::split_whitespace)
        .find(|line| line.clone().next() == Some(command));
    let mut line = line
        .ok_or_else(|| format!("Unknown command: {command} (run `serval --help`)"))?
        .skip(1);
    let timeout = line
        .next()
        .and_then(|seconds| seconds.parse().ok())
        .unwrap_or_default();
    let flags: Vec<(&str, &str)> = line.filter_map(|flag| flag.split_once(':')).collect();
    let (mut given, mut words, mut only_words) = (Fields::new(), Vec::new(), false);
    let mut args = args.iter().map(String::as_str).peekable();
    while let Some(arg) = args.next() {
        let is_word = only_words || !arg.starts_with('-');
        let known = flags
            .iter()
            .find(|(names, _)| names.split('|').any(|name| name == arg));
        let (field, value) = match (command, known) {
            ("api", _) if is_word || arg == "--" => {
                words.extend(is_word.then_some(arg));
                only_words |= !is_word;
                continue;
            }
            ("do" | "exec", _) if is_word && !given.contains_key("source") => {
                ("--source", arg.into())
            }
            (_, None) => return Err(format!("Unknown {command} flag: {arg}").into()),
            (_, Some(&(names, kind))) => {
                let mut value = || {
                    args.next()
                        .ok_or_else(|| format!("Missing value for {arg}"))
                };
                let name = names.split('|').next().unwrap_or(names);
                match kind {
                    "yes" => (name, "true".into()),
                    "source" => ("--source", value()?.into()),
                    "file" => ("--source", read_source(Some(value()?))?),
                    "stdin" => ("--source", read_source(None)?),
                    "count" => (
                        name,
                        read_value(
                            arg,
                            "u64",
                            args.next_if(|arg| !arg.starts_with("--")).unwrap_or("20"),
                        )?,
                    ),
                    kind => (name, read_value(arg, kind, value()?)?),
                }
            }
        };
        given.insert(field[2..].replace('-', "_"), value);
    }
    let query = words.join(" ");
    given.extend((!query.trim().is_empty()).then(|| ("query".into(), quote(&query))));
    Ok((timeout, given))
}

fn read_value(flag: &str, kind: &str, raw: &str) -> Result<String, CliError> {
    fn whole<T: str::FromStr + ToString>(raw: &str) -> Option<String> {
        raw.parse::<T>().ok().map(|value| value.to_string())
    }
    let number = |raw: &str| {
        raw.trim()
            .parse::<f64>()
            .ok()
            .filter(|value| value.is_finite())
            .map(|value| value.to_string())
    };
    let list = |read: &dyn Fn(&str) -> Option<String>| {
        Some(
            raw.split(',')
                .map(read)
                .collect::<Option<Vec<_>>>()?
                .join(","),
        )
    };
    let value = match kind {
        "target" if raw.trim_start().starts_with('{') => {
            return one_line(raw, "{")
                .map_err(|e| CliError::new("INVALID_PARAMS", format!("Invalid {flag}: {e}")));
        }
        "text" | "target" => Some(quote(raw)),
        "number" => number(raw),
        "u32" => whole::<u32>(raw),
        "u64" => whole::<u64>(raw),
        "i64" => whole::<i64>(raw),
        "position" => whole::<i64>(raw.trim()).or_else(|| Some(quote(raw))),
        "x,y,w,h" => list(&number)
            .filter(|_| raw.split(',').count() == 4)
            .map(|sides| format!("[{sides}]")),
        "f1,f2,..." => {
            list(&|frame| whole::<i64>(frame.trim())).map(|frames| format!("[{frames}]"))
        }
        choices => choices
            .split('|')
            .any(|choice| choice == raw)
            .then(|| quote(raw)),
    };
    value.ok_or_else(|| format!("Invalid {flag} value: {raw} (expected {kind})").into())
}

fn one_line(json: &str, open: &str) -> Result<String, String> {
    check(json, open, None).map(|_| json.replace(['\n', '\r'], " "))
}

/// Windows PowerShell 5.1 starts the UTF-8 files it writes with a byte order mark.
fn read_source(path: Option<&str>) -> Result<String, String> {
    let text = path.map_or_else(|| io::read_to_string(io::stdin()), fs::read_to_string);
    let text = text.map_err(|e| format!("Cannot read {}: {e}", path.unwrap_or("stdin")))?;
    Ok(text
        .strip_prefix('\u{feff}')
        .map(str::to_string)
        .unwrap_or(text))
}

fn api(mut given: Fields) -> Result<Output, CliError> {
    let unfit: &[&str] = match (given.contains_key("doc"), given.contains_key("changelog")) {
        (true, _) => &["changelog", "since", "query", "class", "stub", "limit"],
        (_, true) => &["section", "query", "class", "stub", "limit"],
        _ => &["section", "since"],
    };
    let rule =
        "--section requires --doc and --since requires --changelog, which exclude each other; \
        a query, --class, --stub and --limit only apply to a stub search";
    ensure(!unfit.iter().any(|field| given.contains_key(*field)), rule)?;
    let paths = [("apiDir", "SERVAL_API_DIR"), ("mcp", "SERVAL_RESOLVE_MCP")].into_iter();
    given.extend(
        paths.filter_map(|(field, var)| Some((field.into(), quote(&absolute(env_path(var)?))))),
    );
    let reply = ask("api", &object(given))?;
    let text = find(&reply.body, &["data"])
        .filter(|_| reply.ok)
        .and_then(unquote);
    Ok(text.map_or(reply, |body| Output { body, ok: true }))
}

pub fn run(name: &str, args: &[String]) -> Result<Output, CliError> {
    if name == "daemon" {
        return daemon::command(args);
    }
    let (mut timeout, mut given) = parse(name, args)?;
    let audit_log = || ("auditLog".to_string(), quote_or_null(audit_log_path()));
    let lut_dir = || {
        (
            "lutDir".to_string(),
            quote_or_null(env_text("SERVAL_LUT_DIR")),
        )
    };
    let source = |given: &mut Fields| given.remove("source").map_or_else(|| read_source(None), Ok);
    match name {
        "doctor" => return Ok(doctor(given.contains_key("no_probe"))),
        "launch" => {
            return launch(
                given
                    .get("timeout")
                    .and_then(|seconds| seconds.parse().ok())
                    .unwrap_or(60),
            )
        }
        "api" => return api(given),
        "audit" if given.contains_key("history") => {
            ensure(
                !given.contains_key("timeline"),
                "--timeline cannot be combined with --history",
            )?;
            return ask(
                "history",
                &object([("limit".into(), given["history"].clone()), audit_log()]),
            );
        }
        "inspect" if given.remove("all").is_some() => {
            given.extend(
                ["media", "markers", "render", "all_clips"]
                    .map(|field| (field.into(), "true".into())),
            );
        }
        "diff" => {
            let has_both = given.contains_key("a") && given.contains_key("frames");
            ensure(
                has_both,
                "diff requires --a <timelineA> and --frames <f1,f2,...>",
            )?;
        }
        "luts" => given.extend([lut_dir()]),
        "do" => {
            let ops = one_line(source(&mut given)?.trim(), "[{");
            let ops = ops.map_err(|e| {
                format!("Invalid ops (pass --ops '[...]', --file, or pipe stdin): {e}")
            })?;
            let stop_on_error = given.remove("continue_on_error").is_none();
            given.extend([
                ("ops".into(), ops),
                ("stop_on_error".into(), stop_on_error.to_string()),
                lut_dir(),
                audit_log(),
            ]);
        }
        "exec" => {
            let seconds = given
                .get("timeout")
                .and_then(|seconds| seconds.parse::<f64>().ok())
                .unwrap_or(30.0);
            timeout = (seconds.ceil() as u64).saturating_add(10);
            given = [
                ("code".into(), quote(&source(&mut given)?)),
                ("timeout".into(), seconds.to_string()),
                audit_log(),
            ]
            .into();
        }
        _ => {}
    }
    rpc(name, &object(given), timeout, true)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flags_become_fields() {
        for (line, expected) in [
            ("inspect --window 1.50 --transcript --max-clips 3", r#""include_transcript":true,"max_clips":3,"window":1.5"#),
            ("inspect --all --all-clips --tracks V1", r#""all":true,"all_clips":true,"tracks":"V1""#),
            ("frame -o a.png --offset -3 --roi 0,.5,1,1e0", r#""offset":-3,"out":"a.png","roi":[0,0.5,1,1]"#),
            ("thumbs --start 7 --end 01:00 --frames 1,-2", r#""end":"01:00","frames":[1,-2],"start":7"#),
            ("audit --history --timeline T", r#""history":20,"timeline":"T""#),
            ("api set -n 5 -- --flag", r#""limit":5,"query":"set --flag""#),
            ("frame --quality -1", "Invalid --quality value: -1 (expected u32)"),
            ("frame --roi 1,2,3", "Invalid --roi value: 1,2,3 (expected x,y,w,h)"),
            ("grade --target {1}", "Invalid --target: invalid JSON at byte 1 (must start with { and nest at most 128 levels)"),
            ("diff --frames 1,x", "Invalid --frames value: 1,x (expected f1,f2,...)"),
            ("exec --timeout inf", "Invalid --timeout value: inf (expected number)"),
            ("api --stub x", "Invalid --stub value: x (expected resolve|fusion|ui|all)"),
            ("audit --history x", "Invalid --history value: x (expected u64)"),
            ("luts --kind", "Missing value for --kind"),
            ("jobs now", "Unknown jobs flag: now"),
        ] {
            let args: Vec<String> = line.split(' ').map(String::from).collect();
            let given = parse(&args[0], &args[1..]).map(|(_, given)| object(given).trim_matches(['{', '}']).to_string());
            let got = given.unwrap_or_else(|e| e.message);
            assert_eq!(got, expected, "{line}");
        }
    }
}
