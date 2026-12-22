use std::io::{self, BufRead, BufReader, ErrorKind, Read, Write};
use std::{env, fs, path::Path, time::Duration};

#[cfg(windows)]
use std::net::TcpStream as Stream;
#[cfg(unix)]
use std::os::unix::{fs::MetadataExt, net::UnixStream as Stream};

use crate::json::{self, object, quote};
use crate::output::{CliError, Output};

pub type Connection = (Stream, Option<String>);

#[cfg(unix)]
unsafe extern "C" {
    pub safe fn getuid() -> u32;
    pub safe fn kill(pid: i32, signal: i32) -> i32;
}

#[cfg(unix)]
pub fn connect(sock: &Path) -> io::Result<Connection> {
    let owner = fs::symlink_metadata(sock)?.uid();
    if owner != getuid() {
        // Any local user can create a socket in /tmp and wait for our requests there.
        return Err(io::Error::new(
            ErrorKind::PermissionDenied,
            format!("it belongs to another user (uid {owner})"),
        ));
    }
    Ok((Stream::connect(sock)?, None))
}

#[cfg(windows)]
pub fn connect(endpoint: &Path) -> io::Result<Connection> {
    let (port, token) =
        parse_endpoint(&fs::read_to_string(endpoint)?).ok_or(ErrorKind::InvalidData)?;
    Ok((Stream::connect(("127.0.0.1", port))?, Some(token)))
}

#[cfg(any(windows, test))]
fn parse_endpoint(text: &str) -> Option<(u16, String)> {
    let port = json::find(text, &["port"])?
        .parse()
        .ok()
        .filter(|port| *port > 0)?;
    Some((port, json::unquote(json::find(text, &["token"])?)?))
}

pub fn request_line(cmd: &str, args: &str, token: Option<&str>) -> String {
    let cwd = env::current_dir().ok();
    let mut fields = vec![
        ("id", "1".into()),
        ("cmd", quote(cmd)),
        ("args", args.into()),
    ];
    fields.extend(
        cwd.as_deref()
            .and_then(Path::to_str)
            .map(|cwd| ("cwd", quote(cwd))),
    );
    fields.extend(token.map(|token| ("token", quote(token))));
    object(fields) + "\n"
}

pub fn call(
    (stream, token): Connection,
    cmd: &str,
    args: &str,
    timeout: Duration,
) -> Result<Output, CliError> {
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));
    exchange(stream, &request_line(cmd, args, token.as_deref()))
}

fn timed_out(e: &io::Error) -> bool {
    matches!(e.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut)
}

fn exchange(mut stream: impl Read + Write, line: &str) -> Result<Output, CliError> {
    let unread = "The daemon is busy and did not read the request in time; it was not executed";
    match stream.write_all(line.as_bytes()) {
        Ok(()) => read_reply(stream),
        Err(e) if timed_out(&e) => Err(CliError::new("DAEMON_BUSY", unread)),
        // A daemon that refuses a request answers without reading all of it.
        Err(e) => read_reply(stream).map_err(|_| {
            CliError::new(
                "DAEMON_CONNECTION_FAILED",
                format!("Socket write failed: {e}"),
            )
        }),
    }
}

pub fn read_reply(stream: impl Read) -> Result<Output, CliError> {
    let mut body = String::new();
    let read = BufReader::with_capacity(1 << 16, stream).read_line(&mut body);
    let checked = json::check(&body, "{", None).map(|json| json.get("ok") == Some("true"));
    let (code, message) = match (read, checked) {
        (Err(e), _) if timed_out(&e) => ("DAEMON_TIMEOUT", format!("Socket read failed: {e}")),
        (Err(e), _) => ("DAEMON_DISCONNECTED", format!("Socket read failed: {e}")),
        _ if !body.ends_with('\n') => (
            "DAEMON_DISCONNECTED",
            "The daemon closed the connection before the end of its reply".into(),
        ),
        (_, Err(e)) => (
            "DAEMON_BAD_RESPONSE",
            format!("Invalid reply from the daemon: {e}"),
        ),
        (_, Ok(ok)) => return Ok(Output { body, ok }),
    };
    Err(CliError::new(code, message))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn requests_and_endpoints() {
        let cwd = quote(env::current_dir().unwrap().to_str().unwrap());
        let line =
            format!(r#"{{"id":1,"cmd":"ping","args":{{}},"cwd":{cwd},"token":"abc"}}"#) + "\n";
        assert_eq!(request_line("ping", "{}", Some("abc")), line);
        assert_eq!(
            parse_endpoint(r#"{"port":4567,"token":"abc"}"#),
            Some((4567, "abc".into()))
        );
        assert_eq!(parse_endpoint(r#"{"port":0,"token":"abc"}"#), None);
    }

    #[cfg(unix)]
    fn outcome(reply: &str, waits: bool, request_size: usize) -> (&'static str, bool) {
        let (client, mut server) = Stream::pair().unwrap();
        client
            .set_read_timeout(Some(Duration::from_millis(50)))
            .unwrap();
        client
            .set_write_timeout(Some(Duration::from_millis(50)))
            .unwrap();
        server.write_all(reply.as_bytes()).unwrap();
        let _server = waits.then_some(server);
        exchange(client, &"x".repeat(request_size))
            .map_or_else(|e| (e.code, e.retryable), |reply| ("reply", reply.ok))
    }

    #[cfg(unix)]
    #[test]
    fn exchange_names_what_went_wrong() {
        for (reply, waits, request_size, expected) in [
            ("", true, 1 << 20, ("DAEMON_BUSY", true)),
            ("", true, 9, ("DAEMON_TIMEOUT", false)),
            ("", false, 9, ("DAEMON_CONNECTION_FAILED", false)),
            ("{\"ok\":true}\n", true, 9, ("reply", true)),
            ("{\"ok\":false}\n", false, 9, ("reply", false)),
            (
                "{\"ok\":true}",
                false,
                9,
                ("DAEMON_CONNECTION_FAILED", false),
            ),
            ("{\"ok\":true\n", true, 9, ("DAEMON_BAD_RESPONSE", false)),
        ] {
            assert_eq!(
                outcome(reply, waits, request_size),
                expected,
                "{reply} {waits} {request_size}"
            );
        }
        for reply in ["", "{\"ok\":true}"] {
            assert_eq!(
                read_reply(reply.as_bytes()).err().unwrap().code,
                "DAEMON_DISCONNECTED"
            );
        }
        let refused = connect(Path::new("/")).err().map(|e| e.kind());
        assert!(getuid() == 0 || refused == Some(ErrorKind::PermissionDenied));
    }
}
