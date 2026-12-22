use crate::json::{object, quote};

pub struct Output {
    pub body: String,
    pub ok: bool,
}

pub struct CliError {
    pub code: &'static str,
    pub message: String,
    pub retryable: bool,
    pub fix: Option<&'static str>,
}

impl CliError {
    pub fn new(code: &'static str, message: impl Into<String>) -> Self {
        let (retryable, fix) = match code {
            "DAEMON_NOT_RUNNING" => (true, None),
            "DAEMON_BUSY" => (true, Some("Retry when the running command has finished. `serval daemon stop --force` kills the daemon; \
                that can leave the command half done, so run `serval inspect` afterwards.")),
            "DAEMON_TIMEOUT" | "DAEMON_DISCONNECTED" | "DAEMON_BAD_RESPONSE" => (false, Some("The daemon may still be executing \
                this request; for write commands run `serval inspect` to verify state before deciding whether to retry.")),
            _ => (false, None),
        };
        Self {
            code,
            message: message.into(),
            retryable,
            fix,
        }
    }

    pub fn reply(&self) -> Output {
        let message = quote(&self.message);
        let mut detail = vec![
            ("code", quote(self.code)),
            ("message", message.clone()),
            ("retryable", self.retryable.to_string()),
        ];
        detail.extend(self.fix.map(|fix| ("fix", quote(fix))));
        let body = object([
            ("ok", "false".into()),
            ("error", message),
            ("errorDetail", object(detail)),
        ]) + "\n";
        Output { body, ok: false }
    }
}

impl<T: Into<String>> From<T> for CliError {
    fn from(message: T) -> Self {
        Self::new("CLI_ERROR", message)
    }
}

pub fn ensure(valid: bool, problem: impl Into<CliError>) -> Result<(), CliError> {
    if valid {
        Ok(())
    } else {
        Err(problem.into())
    }
}
