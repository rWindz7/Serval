use std::process::{Command, Stdio};
use std::thread::sleep;
use std::time::{Duration, Instant};

use crate::config::win_resolve_dir;
use crate::daemon::rpc;
use crate::doctor::check_resolve_process;
use crate::error::CliError;
use crate::json::Obj;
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
    cmd.spawn()
        .map(drop)
        .map_err(|e| format!("Cannot launch Resolve: {e}"))
}

struct LaunchResult {
    already_running: bool,
    launched: bool,
    connected: bool,
}

fn launch_and_wait(
    running: bool,
    start: impl FnOnce() -> Result<(), String>,
    mut connected: impl FnMut(Duration) -> bool,
    timeout: Duration,
    interval: Duration,
) -> Result<LaunchResult, String> {
    if !running {
        start()?;
    }
    let deadline = Instant::now() + timeout;
    let ok = loop {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if connected(remaining) {
            break timeout.is_zero() || Instant::now() <= deadline;
        }
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            break false;
        }
        sleep(interval.min(left));
        if Instant::now() >= deadline {
            break false;
        }
    };
    Ok(LaunchResult {
        already_running: running,
        launched: !running,
        connected: ok,
    })
}

pub fn run_launch(timeout_secs: u64) -> Result<Output, CliError> {
    let t0 = Instant::now();
    let r = launch_and_wait(
        check_resolve_process(),
        start_resolve,
        |remaining| {
            let cap = remaining.as_secs().clamp(1, 10);
            rpc("status", "{}", cap).is_ok_and(|reply| reply.ok)
        },
        Duration::from_secs(timeout_secs),
        Duration::from_secs(1),
    )?;
    let ms = t0.elapsed().as_secs_f64() * 1000.0;
    Ok(Output::Json(Reply {
        body: Obj::default()
            .raw("ok", r.connected)
            .raw("alreadyRunning", r.already_running)
            .raw("launched", r.launched)
            .raw("connected", r.connected)
            .raw("ms", format!("{ms:.2}"))
            .build(),
        ok: r.connected,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    const TICK: Duration = Duration::from_millis(1);

    #[test]
    fn running_resolve_is_never_launched() {
        let r = launch_and_wait(
            true,
            || panic!("must not launch"),
            |_| true,
            Duration::ZERO,
            TICK,
        )
        .unwrap();
        assert!(r.already_running && !r.launched && r.connected);
    }

    #[test]
    fn launches_then_polls_until_connected_or_timeout() {
        let mut started = false;
        let mut probes = 0;
        let r = launch_and_wait(
            false,
            || {
                started = true;
                Ok(())
            },
            |_| {
                probes += 1;
                probes == 3
            },
            Duration::from_secs(5),
            TICK,
        )
        .unwrap();
        assert!(started && r.launched && !r.already_running && r.connected);
        assert_eq!(probes, 3);

        let r =
            launch_and_wait(true, || Ok(()), |_| false, Duration::from_millis(5), TICK).unwrap();
        assert!(!r.connected);

        let err = launch_and_wait(false, || Err("boom".into()), |_| true, TICK, TICK);
        assert!(err.is_err());
    }

    #[test]
    fn delayed_probe_past_timeout_reports_not_connected() {
        let timeout = Duration::from_millis(25);
        let r = launch_and_wait(
            true,
            || panic!("must not launch"),
            |remaining| {
                assert!(remaining <= timeout);
                sleep(Duration::from_millis(60));
                true
            },
            timeout,
            TICK,
        )
        .unwrap();
        assert!(r.already_running && !r.launched && !r.connected);
    }
}
