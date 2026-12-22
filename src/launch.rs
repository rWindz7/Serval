use std::process::{Command, Stdio};
use std::thread::sleep;
use std::time::{Duration, Instant};

use crate::config::win_resolve_dir;
use crate::daemon::{detach, rpc};
use crate::doctor::check_resolve_process;
use crate::error::CliError;
use crate::json::{self, Obj};
use crate::output::{Output, Reply};

fn start_resolve() -> Result<(), String> {
    let mut cmd = if cfg!(target_os = "macos") {
        let mut c = Command::new("open");
        c.args(["-a", "DaVinci Resolve"]);
        c
    } else if cfg!(target_os = "windows") {
        Command::new(win_resolve_dir().join("Resolve.exe"))
    } else {
        Command::new("/opt/resolve/bin/resolve")
    };
    cmd.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    if cfg!(target_os = "macos") {
        let status = cmd
            .status()
            .map_err(|e| format!("Cannot launch Resolve: {e}"))?;
        return status
            .success()
            .then_some(())
            .ok_or_else(|| format!("`open -a \"DaVinci Resolve\"` exited with {status}"));
    }
    detach(&mut cmd);
    cmd.spawn()
        .map(drop)
        .map_err(|e| format!("Cannot launch Resolve: {e}"))
}

struct Failure {
    reply: String,
    permanent: bool,
}

/// `None` means connected; otherwise the reply to the last probe.
fn launch_and_wait(
    running: bool,
    start: impl FnOnce() -> Result<(), String>,
    mut probe: impl FnMut(Duration) -> Result<(), Failure>,
    timeout: Duration,
    interval: Duration,
) -> Result<Option<String>, CliError> {
    let deadline = Instant::now()
        .checked_add(timeout)
        .ok_or("Invalid --timeout")?;
    if !running {
        start()?;
    }
    loop {
        let failure = match probe(deadline.saturating_duration_since(Instant::now())) {
            Ok(()) if timeout.is_zero() || Instant::now() <= deadline => return Ok(None),
            Ok(()) => {
                let late = "Resolve answered, but not before the --timeout".into();
                return Ok(Some(
                    CliError::new("DAEMON_TIMEOUT", late, true, None).to_json(),
                ));
            }
            Err(failure) => failure,
        };
        if !failure.permanent {
            sleep(interval.min(deadline.saturating_duration_since(Instant::now())));
        }
        if failure.permanent || Instant::now() >= deadline {
            return Ok(Some(failure.reply));
        }
    }
}

fn probe_status(remaining: Duration) -> Result<(), Failure> {
    match rpc("status", "{}", remaining.as_secs().clamp(1, 10)) {
        Ok(reply) if reply.ok => Ok(()),
        Ok(reply) => Err(Failure {
            reply: reply.body,
            permanent: false,
        }),
        Err(e) => Err(Failure {
            reply: e.to_json(),
            permanent: e.code == "DAEMON_SPAWN_FAILED",
        }),
    }
}

pub fn run_launch(timeout_secs: u64) -> Result<Output, CliError> {
    let t0 = Instant::now();
    let running = check_resolve_process();
    let failure = launch_and_wait(
        running,
        start_resolve,
        probe_status,
        Duration::from_secs(timeout_secs),
        Duration::from_secs(1),
    )?;
    let ms = t0.elapsed().as_secs_f64() * 1000.0;
    let connected = failure.is_none();
    let mut body = Obj::default()
        .raw("ok", connected)
        .raw("alreadyRunning", running)
        .raw("launched", !running)
        .raw("connected", connected)
        .raw("ms", format!("{ms:.2}"));
    if let Some(reply) = failure.as_deref().and_then(|r| json::parse(r).ok()) {
        for key in ["error", "errorDetail"] {
            if let Some(value) = reply.get(key) {
                body = body.raw(key, value.compact());
            }
        }
    }
    Ok(Output::Json(Reply {
        body: body.build(),
        ok: connected,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    const TICK: Duration = Duration::from_millis(1);

    fn failed(reply: &str, permanent: bool) -> Result<(), Failure> {
        Err(Failure {
            reply: reply.into(),
            permanent,
        })
    }

    #[test]
    fn running_resolve_is_never_launched() {
        let failure = launch_and_wait(
            true,
            || panic!("must not launch"),
            |_| Ok(()),
            Duration::ZERO,
            TICK,
        );
        assert_eq!(failure, Ok(None));
    }

    #[test]
    fn launches_then_polls_until_connected_or_timeout() {
        let mut started = false;
        let mut probes = 0;
        let failure = launch_and_wait(
            false,
            || {
                started = true;
                Ok(())
            },
            |_| {
                probes += 1;
                if probes == 3 {
                    Ok(())
                } else {
                    failed("not yet", false)
                }
            },
            Duration::from_secs(5),
            TICK,
        );
        assert_eq!(failure, Ok(None));
        assert!(started);
        assert_eq!(probes, 3);

        let mut probes = 0;
        let failure = launch_and_wait(
            true,
            || Ok(()),
            |_| {
                probes += 1;
                failed(&format!("probe {probes}"), false)
            },
            Duration::from_millis(20),
            TICK,
        );
        assert!(probes > 1);
        assert_eq!(failure, Ok(Some(format!("probe {probes}"))));

        let err = launch_and_wait(false, || Err("boom".into()), |_| Ok(()), TICK, TICK);
        assert_eq!(err.unwrap_err().message, "boom");
    }

    #[test]
    fn permanent_failure_ends_the_wait_and_a_bad_timeout_prevents_the_launch() {
        let failure = launch_and_wait(
            true,
            || Ok(()),
            |_| failed("no python", true),
            Duration::from_secs(60),
            Duration::from_secs(60),
        );
        assert_eq!(failure, Ok(Some("no python".into())));

        let err = launch_and_wait(
            false,
            || panic!("must not launch"),
            |_| Ok(()),
            Duration::from_secs(u64::MAX),
            TICK,
        );
        assert_eq!(err.unwrap_err().message, "Invalid --timeout");
    }

    #[test]
    fn delayed_probe_past_timeout_reports_not_connected() {
        let timeout = Duration::from_millis(25);
        let failure = launch_and_wait(
            true,
            || panic!("must not launch"),
            |remaining| {
                assert!(remaining <= timeout);
                sleep(Duration::from_millis(60));
                Ok(())
            },
            timeout,
            TICK,
        );
        assert!(failure.unwrap().unwrap().contains("DAEMON_TIMEOUT"));
    }
}
