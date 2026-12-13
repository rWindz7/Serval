use crate::json;

#[derive(Debug, PartialEq, Eq)]
pub struct CliError {
    pub code: &'static str,
    pub message: String,
    pub retryable: bool,
    pub fix: Option<&'static str>,
}

impl CliError {
    pub fn new(
        code: &'static str,
        message: String,
        retryable: bool,
        fix: Option<&'static str>,
    ) -> Self {
        Self {
            code,
            message,
            retryable,
            fix,
        }
    }

    pub fn to_json(&self) -> String {
        let msg = json::escape(&self.message);
        let fix = self
            .fix
            .map(|f| format!(",\"fix\":{}", json::escape(f)))
            .unwrap_or_default();
        format!(
            "{{\"ok\":false,\"error\":{msg},\"errorDetail\":{{\"code\":{},\"message\":{msg},\"retryable\":{}{fix}}}}}",
            json::escape(self.code),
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn client_error_json_carries_error_detail() {
        assert_eq!(
            CliError::from("bad flag").to_json(),
            r#"{"ok":false,"error":"bad flag","errorDetail":{"code":"CLI_ERROR","message":"bad flag","retryable":false}}"#
        );
        let sent = CliError::new("DAEMON_TIMEOUT", "t".into(), false, Some("f"));
        assert_eq!(
            sent.to_json(),
            r#"{"ok":false,"error":"t","errorDetail":{"code":"DAEMON_TIMEOUT","message":"t","retryable":false,"fix":"f"}}"#
        );
    }
}
