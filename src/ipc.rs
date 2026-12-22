use std::env;
use std::fs;
use std::io::{self, BufRead, BufReader, Read, Write};
#[cfg(windows)]
use std::net::TcpStream;
#[cfg(unix)]
use std::os::unix::fs::MetadataExt;
#[cfg(unix)]
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::Duration;

use crate::error::CliError;
use crate::json;
use crate::output::Reply;

const MAX_LINE_BYTES: usize = 8 * 1024 * 1024;

const SENT_REQUEST_FIX: &str = "The daemon may still be executing this request; for write commands run `serval inspect` to verify state before deciding whether to retry.";

pub const BUSY_FIX: &str = "Retry when the running command has finished. `serval daemon stop --force` kills the daemon; that can leave the command half done, so run `serval inspect` afterwards.";

#[cfg(unix)]
type Stream = UnixStream;
#[cfg(windows)]
type Stream = TcpStream;

pub struct ClientConn {
    stream: Stream,
    token: Option<String>,
}

fn labelled(e: io::Error, doing: String) -> io::Error {
    io::Error::new(e.kind(), format!("Failed to {doing}: {e}"))
}

#[cfg(unix)]
pub fn uid() -> u32 {
    extern "C" {
        fn getuid() -> u32;
    }
    unsafe { getuid() }
}

#[cfg(unix)]
pub fn connect_endpoint(sock: &Path) -> io::Result<ClientConn> {
    let label = |e| labelled(e, format!("connect to {}", sock.display()));
    let owner = fs::symlink_metadata(sock).map_err(label)?.uid();
    if owner != uid() {
        // Any local user can create a socket in /tmp and wait for our requests there.
        let refused = format!("it belongs to another user (uid {owner})");
        return Err(label(io::Error::new(
            io::ErrorKind::PermissionDenied,
            refused,
        )));
    }
    let stream = UnixStream::connect(sock).map_err(label)?;
    Ok(ClientConn {
        stream,
        token: None,
    })
}

#[cfg(windows)]
pub fn connect_endpoint(endpoint_file: &Path) -> io::Result<ClientConn> {
    let text = fs::read_to_string(endpoint_file)
        .map_err(|e| labelled(e, format!("read endpoint {}", endpoint_file.display())))?;
    let (port, token) = parse_endpoint(&text, endpoint_file)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
    let stream = TcpStream::connect(("127.0.0.1", port))
        .map_err(|e| labelled(e, format!("connect to 127.0.0.1:{port}")))?;
    Ok(ClientConn {
        stream,
        token: Some(token),
    })
}

#[cfg(any(windows, test))]
fn parse_endpoint(text: &str, endpoint_file: &Path) -> Result<(u16, String), String> {
    let endpoint =
        json::parse_object(text, "Endpoint descriptor must be a JSON object").map_err(|e| {
            format!(
                "Invalid endpoint descriptor {}: {e}",
                endpoint_file.display()
            )
        })?;
    let port = endpoint
        .get("port")
        .and_then(json::Json::raw)
        .and_then(|p| p.parse::<u16>().ok())
        .filter(|p| *p > 0)
        .ok_or_else(|| format!("Missing port in endpoint {}", endpoint_file.display()))?;
    let token = endpoint
        .get("token")
        .and_then(json::Json::raw)
        .and_then(|t| t.strip_prefix('"')?.strip_suffix('"'))
        .map(str::to_string)
        .ok_or_else(|| format!("Missing token in endpoint {}", endpoint_file.display()))?;
    Ok((port, token))
}

pub fn call(
    conn: ClientConn,
    cmd: &str,
    args_json: &str,
    timeout_secs: u64,
) -> Result<Reply, CliError> {
    let ClientConn { stream, token } = conn;
    let timeout = Some(Duration::from_secs(timeout_secs));
    let _ = stream.set_read_timeout(timeout);
    let _ = stream.set_write_timeout(timeout);

    let cwd = env::current_dir().ok();
    let cwd = cwd.as_deref().and_then(Path::to_str);
    exchange(stream, &request_line(cmd, args_json, cwd, token.as_deref()))
}

fn request_line(cmd: &str, args_json: &str, cwd: Option<&str>, token: Option<&str>) -> String {
    let mut request = json::Obj::default()
        .raw("id", 1)
        .str("cmd", cmd)
        .raw("args", args_json);
    for (key, value) in [("cwd", cwd), ("token", token)] {
        if let Some(value) = value {
            request = request.str(key, value);
        }
    }
    request.build() + "\n"
}

fn timed_out(e: &io::Error) -> bool {
    matches!(
        e.kind(),
        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
    )
}

fn exchange<S: Read + Write>(mut stream: S, line: &str) -> Result<Reply, CliError> {
    if line.trim_end_matches('\n').len() > MAX_LINE_BYTES {
        return Err(CliError::new(
            "PAYLOAD_TOO_LARGE",
            format!("Request exceeds maximum line size ({MAX_LINE_BYTES} bytes)"),
            false,
            None,
        ));
    }
    if let Err(e) = stream.write_all(line.as_bytes()) {
        if timed_out(&e) {
            return Err(CliError::new(
                "DAEMON_BUSY",
                "The daemon is busy and did not read the request in time; it was not executed"
                    .into(),
                true,
                Some(BUSY_FIX),
            ));
        }
        let mut resp = String::new();
        let _ = BufReader::new(stream).read_line(&mut resp);
        if let Ok(ok) = reply_ok(&resp) {
            return Ok(Reply::new(resp, ok));
        }
        return Err(CliError::new(
            "DAEMON_CONNECTION_FAILED",
            format!("Socket write failed: {e}"),
            false,
            None,
        ));
    }
    let _ = stream.flush();

    let sent =
        |code: &'static str, msg: String| CliError::new(code, msg, false, Some(SENT_REQUEST_FIX));
    let read_failed = |e: io::Error| {
        let code = if timed_out(&e) {
            "DAEMON_TIMEOUT"
        } else {
            "DAEMON_DISCONNECTED"
        };
        sent(code, format!("Socket read failed: {e}"))
    };
    let closed = || {
        sent(
            "DAEMON_DISCONNECTED",
            "Daemon closed connection without replying".into(),
        )
    };
    let mut resp = String::new();
    BufReader::new(stream)
        .read_line(&mut resp)
        .map_err(read_failed)?;
    if resp.is_empty() {
        return Err(closed());
    }
    if !resp.ends_with('\n') {
        return Err(sent(
            "DAEMON_DISCONNECTED",
            "Truncated response from daemon (missing trailing newline)".into(),
        ));
    }
    if resp.trim().is_empty() {
        return Err(closed());
    }
    let ok = reply_ok(&resp).map_err(|e| {
        sent(
            "DAEMON_BAD_RESPONSE",
            format!("Invalid or truncated JSON response from daemon: {e}"),
        )
    })?;
    Ok(Reply::new(resp, ok))
}

fn reply_ok(resp: &str) -> Result<bool, String> {
    let reply = json::parse_object(resp, "RPC response must be a JSON object")?;
    Ok(reply.get("ok").is_some_and(json::Json::is_true))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tcp_pair() -> (std::net::TcpStream, std::net::TcpStream) {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let client = std::net::TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        let (server, _) = listener.accept().unwrap();
        (client, server)
    }

    #[test]
    fn parse_endpoint_reads_port_and_token_and_labels_bad_descriptors() {
        let path = Path::new("endpoint.json");
        assert_eq!(
            parse_endpoint("{\"port\":4567,\"token\":\"abc\"}", path),
            Ok((4567, "abc".to_string()))
        );
        assert_eq!(
            parse_endpoint("[1]", path).unwrap_err(),
            "Invalid endpoint descriptor endpoint.json: Endpoint descriptor must be a JSON object"
        );
        assert_eq!(
            parse_endpoint("{\"port\":0,\"token\":\"abc\"}", path).unwrap_err(),
            "Missing port in endpoint endpoint.json"
        );
        assert_eq!(
            parse_endpoint("{\"port\":4567}", path).unwrap_err(),
            "Missing token in endpoint endpoint.json"
        );
    }

    fn sample_request() -> String {
        request_line("do", "{}", None, None)
    }

    #[test]
    fn request_line_carries_cwd_and_token_only_when_known() {
        assert_eq!(sample_request(), "{\"id\":1,\"cmd\":\"do\",\"args\":{}}\n");
        assert_eq!(
            request_line("ping", "{}", Some(r"C:\a b"), Some("abc")),
            r#"{"id":1,"cmd":"ping","args":{},"cwd":"C:\\a b","token":"abc"}"#.to_owned() + "\n"
        );
    }

    fn assert_error(err: &CliError, code: &str, retryable: bool, fix: bool) {
        assert_eq!(err.code, code, "{}", err.message);
        assert_eq!(err.retryable, retryable);
        assert_eq!(err.fix.is_some_and(|f| f.contains("serval inspect")), fix);
    }

    #[test]
    fn max_line_bytes_matches_daemon() {
        let daemon = include_str!("../daemon/serval_daemon.py");
        let expr = daemon
            .lines()
            .find_map(|l| l.strip_prefix("MAX_LINE_BYTES = "))
            .expect("MAX_LINE_BYTES in daemon");
        let value: usize = expr
            .split('*')
            .map(|n| n.trim().parse::<usize>().unwrap())
            .product();
        assert_eq!(value, MAX_LINE_BYTES);
    }

    #[test]
    fn oversize_request_is_rejected_before_sending() {
        let (client, mut server) = tcp_pair();
        client
            .set_read_timeout(Some(std::time::Duration::from_secs(1)))
            .unwrap();
        let peer = std::thread::spawn(move || {
            let mut received = Vec::new();
            let _ = server.read_to_end(&mut received);
            received.len()
        });
        let line = format!("{}\n", "x".repeat(MAX_LINE_BYTES + 1));
        let err = exchange(client, &line).unwrap_err();
        assert_eq!(peer.join().unwrap(), 0);
        assert_error(&err, "PAYLOAD_TOO_LARGE", false, false);
    }

    #[test]
    fn read_timeout_after_send_is_daemon_timeout() {
        let (client, _server) = tcp_pair();
        client
            .set_read_timeout(Some(std::time::Duration::from_millis(100)))
            .unwrap();
        let err = exchange(client, &sample_request()).unwrap_err();
        assert_error(&err, "DAEMON_TIMEOUT", false, true);
    }

    #[test]
    fn close_after_send_is_daemon_disconnected() {
        let (client, server) = tcp_pair();
        let peer = std::thread::spawn(move || {
            let mut line = String::new();
            std::io::BufReader::new(server)
                .read_line(&mut line)
                .unwrap();
        });
        let err = exchange(client, &sample_request()).unwrap_err();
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
        let reply_out = exchange(client, &sample_request())
            .map_err(|e| e.message)
            .unwrap();
        assert_eq!(reply_out.body, reply.trim_end());
        assert!(!reply_out.ok);
    }

    #[cfg(unix)]
    #[test]
    fn request_the_daemon_never_reads_is_dropped_as_not_executed() {
        let (client, mut server) = UnixStream::pair().unwrap();
        client
            .set_write_timeout(Some(Duration::from_millis(50)))
            .unwrap();
        client
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let started = std::time::Instant::now();
        let err = exchange(client, &format!("{}\n", "x".repeat(1024 * 1024))).unwrap_err();
        assert_error(&err, "DAEMON_BUSY", true, true);
        assert!(started.elapsed() < Duration::from_secs(4));
        let mut partial = Vec::new();
        server.read_to_end(&mut partial).unwrap();
        assert!(!partial.contains(&b'\n'));
    }

    #[cfg(unix)]
    #[test]
    fn call_waits_as_long_to_send_as_to_receive() {
        let (stream, mut server) = UnixStream::pair().unwrap();
        let client = stream.try_clone().unwrap();
        server.write_all(b"{\"ok\":true}\n").unwrap();
        let conn = ClientConn {
            stream,
            token: None,
        };
        assert!(call(conn, "do", "{}", 300).unwrap().ok);
        assert_eq!(
            client.write_timeout().unwrap(),
            Some(Duration::from_secs(300))
        );
    }

    #[cfg(unix)]
    #[test]
    fn socket_of_another_user_is_refused() {
        if uid() != 0 {
            let err = connect_endpoint(Path::new("/")).err().unwrap();
            assert_eq!(err.kind(), io::ErrorKind::PermissionDenied);
            assert_eq!(
                err.to_string(),
                "Failed to connect to /: it belongs to another user (uid 0)"
            );
        }
    }

    #[cfg(unix)]
    #[test]
    fn write_failure_without_reply_is_connection_failed() {
        let (client, server) = std::os::unix::net::UnixStream::pair().unwrap();
        client.shutdown(std::net::Shutdown::Write).unwrap();
        drop(server);
        let err = exchange(client, &sample_request()).unwrap_err();
        assert_error(&err, "DAEMON_CONNECTION_FAILED", false, false);
    }
}
