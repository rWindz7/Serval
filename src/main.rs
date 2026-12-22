mod cli;
mod daemon;
mod doctor;
mod ipc;
mod json;
mod output;
mod paths;

use std::io::{self, ErrorKind, Write};
use std::{env, ffi::OsString, process::ExitCode};

use output::{CliError, Output};

fn run(args: &[String]) -> Output {
    let flags = args
        .iter()
        .take_while(|arg| matches!(arg.as_str(), "--pretty" | "-p"))
        .count();
    let help = include_str!("help.txt").replace("\r\n", "\n");
    let Some((name, args)) = args[flags..].split_first() else {
        let _ = io::stderr().write_all(help.as_bytes());
        std::process::exit(2);
    };
    let output = match name.as_str() {
        "-h" | "--help" | "help" => Output {
            body: help,
            ok: true,
        },
        "-V" | "--version" => Output {
            body: concat!("serval ", env!("CARGO_PKG_VERSION"), "\n").into(),
            ok: true,
        },
        name => cli::run(name, args).unwrap_or_else(|e| e.reply()),
    };
    let indented = (flags > 0)
        .then(|| {
            json::check(&output.body, "{", Some(String::new()))
                .ok()?
                .pretty
        })
        .flatten();
    Output {
        body: indented.map_or(output.body, |body| body + "\n"),
        ok: output.ok,
    }
}

fn main() -> ExitCode {
    let args: Result<Vec<String>, OsString> =
        env::args_os().skip(1).map(OsString::into_string).collect();
    let refusal = |arg: OsString| {
        CliError::from(format!(
            "Argument is not valid UTF-8: {}",
            arg.to_string_lossy()
        ))
    };
    let output = args.map_or_else(|arg| refusal(arg).reply(), |args| run(&args));
    match io::stdout()
        .write_all(output.body.as_bytes())
        .and_then(|()| io::stdout().flush())
    {
        Err(e) if e.kind() != ErrorKind::BrokenPipe => {
            let _ = writeln!(io::stderr(), "Cannot write output: {e}");
            ExitCode::FAILURE
        }
        _ => ExitCode::from(u8::from(!output.ok)),
    }
}

#[cfg(test)]
mod tests {
    use std::fs;

    #[test]
    fn skill_copies_are_equal_files_and_there_are_no_dependencies() {
        let text = |path: &str| {
            fs::read_to_string(format!("{}/{path}", env!("CARGO_MANIFEST_DIR"))).unwrap()
        };
        let read = |path: &str| text(path).replace("\r\n", "\n");
        // The plugin cache of Codex refuses symlinks.
        assert!(fs::symlink_metadata(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/skills/serval/SKILL.md"
        ))
        .unwrap()
        .is_file());
        assert_eq!(read("SKILL.md"), read("skills/serval/SKILL.md"));
        assert_eq!(read("Cargo.toml").matches("dependencies").count(), 1);
        assert!(read("Cargo.toml").contains("[dependencies]\n\n["));
        assert_eq!(read("Cargo.lock").matches("[[package]]").count(), 1);
    }
}
