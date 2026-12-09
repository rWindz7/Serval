const MAX_DEPTH: usize = 128;

pub enum Json<'a> {
    Raw(&'a str),
    Arr(Vec<Json<'a>>),
    Obj(Vec<(&'a str, Json<'a>)>),
}

impl<'a> Json<'a> {
    pub fn get(&self, key: &str) -> Option<&Json<'a>> {
        match self {
            Json::Obj(fields) => fields
                .iter()
                .rev()
                .find(|(k, _)| key_eq(k, key))
                .map(|(_, v)| v),
            _ => None,
        }
    }

    pub fn raw(&self) -> Option<&'a str> {
        match self {
            Json::Raw(s) => Some(s),
            _ => None,
        }
    }

    pub fn is_true(&self) -> bool {
        self.raw() == Some("true")
    }

    pub fn compact(&self) -> String {
        let mut out = String::new();
        self.write(&mut out, None);
        out
    }

    pub fn pretty(&self) -> String {
        let mut out = String::new();
        self.write(&mut out, Some(0));
        out
    }

    fn write(&self, out: &mut String, indent: Option<usize>) {
        match self {
            Json::Raw(s) => out.push_str(s),
            Json::Arr(items) => write_seq(out, indent, ('[', ']'), items, |out, v, ind| {
                v.write(out, ind)
            }),
            Json::Obj(fields) => write_seq(out, indent, ('{', '}'), fields, |out, (k, v), ind| {
                out.push_str(k);
                out.push_str(if ind.is_some() { ": " } else { ":" });
                v.write(out, ind);
            }),
        }
    }
}

fn write_seq<T>(
    out: &mut String,
    indent: Option<usize>,
    (open, close): (char, char),
    items: &[T],
    write_item: impl Fn(&mut String, &T, Option<usize>),
) {
    out.push(open);
    if items.is_empty() {
        out.push(close);
        return;
    }
    let inner = indent.map(|d| d + 1);
    for (i, item) in items.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        if let Some(d) = inner {
            newline(out, d);
        }
        write_item(out, item, inner);
    }
    if let Some(d) = indent {
        newline(out, d);
    }
    out.push(close);
}

fn newline(out: &mut String, depth: usize) {
    out.push('\n');
    for _ in 0..depth {
        out.push_str("  ");
    }
}

pub fn parse(src: &str) -> Result<Json<'_>, String> {
    let mut p = Parser {
        src,
        bytes: src.as_bytes(),
        pos: 0,
        depth: 0,
    };
    let value = p.parse_value()?;
    p.ensure_eof()?;
    Ok(value)
}

pub fn parse_object<'a>(src: &'a str, not_object: &str) -> Result<Json<'a>, String> {
    parse_starting_with(src, b"{", not_object)
}

pub fn parse_container(src: &str) -> Result<Json<'_>, String> {
    parse_starting_with(src, b"{[", "Payload must be a single JSON array or object")
}

fn parse_starting_with<'a>(src: &'a str, open: &[u8], err: &str) -> Result<Json<'a>, String> {
    let first = src
        .bytes()
        .find(|b| !matches!(b, b' ' | b'\t' | b'\n' | b'\r'));
    if !first.is_some_and(|b| open.contains(&b)) {
        return Err(err.into());
    }
    parse(src)
}

#[derive(Default)]
pub struct Obj(Vec<(&'static str, String)>);

impl Obj {
    pub fn raw(mut self, key: &'static str, json: impl std::fmt::Display) -> Self {
        self.0.push((key, json.to_string()));
        self
    }

    pub fn str(self, key: &'static str, value: &str) -> Self {
        self.raw(key, escape(value))
    }

    pub fn opt_str(self, key: &'static str, value: Option<String>) -> Self {
        self.raw(key, value.as_deref().map_or_else(|| "null".into(), escape))
    }

    pub fn has(&self, key: &str) -> bool {
        self.0.iter().any(|(k, _)| *k == key)
    }

    pub fn get(&self, key: &str) -> Option<&str> {
        self.0
            .iter()
            .rev()
            .find(|(k, _)| *k == key)
            .map(|(_, v)| v.as_str())
    }

    pub fn build(&self) -> String {
        let fields: Vec<String> = self
            .0
            .iter()
            .map(|(k, v)| format!("{}:{v}", escape(k)))
            .collect();
        format!("{{{}}}", fields.join(","))
    }
}

pub fn pretty(src: &str) -> Result<String, String> {
    parse(src).map(|v| v.pretty())
}

struct Parser<'a> {
    src: &'a str,
    bytes: &'a [u8],
    pos: usize,
    depth: usize,
}

impl<'a> Parser<'a> {
    fn skip_ws(&mut self) {
        while self.pos < self.bytes.len() {
            match self.bytes[self.pos] {
                b' ' | b'\t' | b'\n' | b'\r' => self.pos += 1,
                _ => break,
            }
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn parse_string(&mut self) -> Result<&'a str, String> {
        let start = self.pos;
        if self.peek() != Some(b'"') {
            return Err(format!("Expected '\"' at byte {}", self.pos));
        }
        self.pos += 1;
        while self.pos < self.bytes.len() {
            let b = self.bytes[self.pos];
            match b {
                b'"' => {
                    self.pos += 1;
                    return Ok(&self.src[start..self.pos]);
                }
                b'\\' => {
                    self.pos += 1;
                    let Some(&esc) = self.bytes.get(self.pos) else {
                        return Err("Unterminated escape sequence in JSON string".into());
                    };
                    match esc {
                        b'"' | b'\\' | b'/' | b'b' | b'f' | b'n' | b'r' | b't' => {
                            self.pos += 1;
                        }
                        b'u' => {
                            self.pos += 1;
                            if self.pos + 4 > self.bytes.len() {
                                return Err(
                                    "Incomplete \\uXXXX escape sequence in JSON string".into()
                                );
                            }
                            for h in &self.bytes[self.pos..self.pos + 4] {
                                if !h.is_ascii_hexdigit() {
                                    return Err(format!(
                                        "Invalid hex digit in \\uXXXX escape at byte {}",
                                        self.pos
                                    ));
                                }
                            }
                            self.pos += 4;
                        }
                        _ => {
                            return Err(format!(
                                "Invalid JSON escape '\\{}' at byte {}",
                                esc as char, self.pos
                            ));
                        }
                    }
                }
                0x00..=0x1F => {
                    return Err(format!(
                        "Unescaped control character 0x{b:02x} in JSON string at byte {}",
                        self.pos
                    ));
                }
                _ => {
                    self.pos += 1;
                }
            }
        }
        Err("Unterminated JSON string".into())
    }

    fn parse_number(&mut self) -> Result<&'a str, String> {
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        match self.peek() {
            Some(b'0') => {
                self.pos += 1;
                if matches!(self.peek(), Some(b'0'..=b'9')) {
                    return Err(format!("Leading zero in JSON number at byte {start}"));
                }
            }
            Some(b'1'..=b'9') => {
                self.pos += 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => return Err(format!("Invalid JSON number at byte {start}")),
        }

        if self.peek() == Some(b'.') {
            self.pos += 1;
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(format!(
                    "Expected digit after decimal point at byte {}",
                    self.pos
                ));
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }

        if matches!(self.peek(), Some(b'e' | b'E')) {
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(format!(
                    "Expected digit in JSON exponent at byte {}",
                    self.pos
                ));
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }

        Ok(&self.src[start..self.pos])
    }

    fn expect_literal(&mut self, lit: &'static str) -> Result<&'static str, String> {
        if self.src[self.pos..].starts_with(lit) {
            self.pos += lit.len();
            Ok(lit)
        } else {
            Err(format!(
                "Invalid JSON token at byte {} (expected {lit})",
                self.pos
            ))
        }
    }

    fn parse_value(&mut self) -> Result<Json<'a>, String> {
        self.skip_ws();
        match self.peek() {
            Some(b'{') => self
                .parse_seq(b'}', |p| {
                    let key = p.parse_string()?;
                    p.skip_ws();
                    if p.peek() != Some(b':') {
                        return Err(format!("Expected ':' after object key at byte {}", p.pos));
                    }
                    p.pos += 1;
                    Ok((key, p.parse_value()?))
                })
                .map(Json::Obj),
            Some(b'[') => self.parse_seq(b']', Self::parse_value).map(Json::Arr),
            Some(b'"') => self.parse_string().map(Json::Raw),
            Some(b't') => self.expect_literal("true").map(Json::Raw),
            Some(b'f') => self.expect_literal("false").map(Json::Raw),
            Some(b'n') => self.expect_literal("null").map(Json::Raw),
            Some(b'-' | b'0'..=b'9') => self.parse_number().map(Json::Raw),
            Some(c) => Err(format!(
                "Unexpected character '{}' (0x{c:02x}) at byte {}",
                c as char, self.pos
            )),
            None => Err("Unexpected end of JSON input".into()),
        }
    }

    fn parse_seq<T>(
        &mut self,
        close: u8,
        mut item: impl FnMut(&mut Self) -> Result<T, String>,
    ) -> Result<Vec<T>, String> {
        if self.depth >= MAX_DEPTH {
            return Err(format!("JSON nesting depth exceeds limit ({MAX_DEPTH})"));
        }
        self.depth += 1;
        self.pos += 1;
        self.skip_ws();
        let mut items = Vec::new();
        if self.peek() == Some(close) {
            self.pos += 1;
            self.depth -= 1;
            return Ok(items);
        }
        loop {
            self.skip_ws();
            items.push(item(self)?);
            self.skip_ws();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(c) if c == close => {
                    self.pos += 1;
                    self.depth -= 1;
                    return Ok(items);
                }
                _ => {
                    let kind = if close == b'}' { "object" } else { "array" };
                    return Err(format!(
                        "Expected ',' or '{}' in JSON {kind} at byte {}",
                        close as char, self.pos
                    ));
                }
            }
        }
    }

    fn ensure_eof(&mut self) -> Result<(), String> {
        self.skip_ws();
        if self.pos != self.bytes.len() {
            return Err(format!(
                "Trailing characters after JSON value at byte {}",
                self.pos
            ));
        }
        Ok(())
    }
}

fn key_eq(raw_quoted: &str, expected: &str) -> bool {
    let inner = &raw_quoted[1..raw_quoted.len() - 1];
    if !inner.contains('\\') {
        return inner == expected;
    }
    let mut decoded = String::with_capacity(inner.len());
    let bytes = inner.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'\\' && i + 1 < bytes.len() {
            i += 1;
            match bytes[i] {
                b'"' => decoded.push('"'),
                b'\\' => decoded.push('\\'),
                b'/' => decoded.push('/'),
                b'b' => decoded.push('\x08'),
                b'f' => decoded.push('\x0c'),
                b'n' => decoded.push('\n'),
                b'r' => decoded.push('\r'),
                b't' => decoded.push('\t'),
                b'u' if i + 4 < bytes.len() => {
                    if let Ok(hex_str) = std::str::from_utf8(&bytes[i + 1..i + 5]) {
                        if let Ok(code) = u32::from_str_radix(hex_str, 16) {
                            if let Some(ch) = char::from_u32(code) {
                                decoded.push(ch);
                            } else {
                                return false;
                            }
                        }
                    }
                    i += 4;
                }
                _ => return false,
            }
            i += 1;
        } else {
            let ch = inner[i..].chars().next().unwrap();
            decoded.push(ch);
            i += ch.len_utf8();
        }
    }
    decoded == expected
}

pub fn escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compact_blocks_frame_injection_and_invalid_json() {
        let compact = |s| parse_container(s).map(|v| v.compact());
        let exploit = r#"[]},"cmd":"exec","args":{"code":"import os"},"_":{"a":0"#;
        assert!(compact(exploit).is_err());

        assert!(compact(r#"{"a":1}{"b":2}"#).is_err());
        assert!(compact(r#"[] trailing"#).is_err());

        assert!(compact("true").is_err());
        assert!(compact("123").is_err());
        assert!(compact("\"hello\"").is_err());

        assert!(compact("[\"line1\nline2\"]").is_err());
        assert!(compact("[\"tab\there\"]").is_err());

        assert!(compact(r#"["\x41"]"#).is_err());
        assert!(compact(r#"["\u123"]"#).is_err());
        assert!(compact(r#"[1, 2,]"#).is_err());
        assert!(compact(r#"{"a": 01}"#).is_err());
        assert!(compact(r#"{"a": +1}"#).is_err());
        assert!(compact(r#"{"a": .5}"#).is_err());
        assert!(compact(r#"{"a": 1.}"#).is_err());
    }

    #[test]
    fn compact_preserves_string_whitespace_and_escapes() {
        let input = "{\n  \"op\": \"exec\",\n  \"code\": \"a  =  1\\n\\t# keep   spaces\",\n  \"nums\": [ -0, 1.25e-3, 42 ]\n}";
        let compacted = parse_container(input).unwrap().compact();
        assert_eq!(
            compacted,
            "{\"op\":\"exec\",\"code\":\"a  =  1\\n\\t# keep   spaces\",\"nums\":[-0,1.25e-3,42]}"
        );

        let pretty = pretty(&compacted).unwrap();
        assert!(pretty.contains("  \"op\": \"exec\""));
        assert_eq!(parse_container(&pretty).unwrap().compact(), compacted);
    }

    #[test]
    fn get_reads_top_level_fields_and_rejects_truncation() {
        let err_resp =
            parse(r#"{"id":1,"ok":false,"error":"failed","errorDetail":{"details":{"ok":true}}}"#)
                .unwrap();
        assert!(!err_resp.get("ok").unwrap().is_true());

        let ok_resp = parse(r#"{"id":1,"ok":true,"data":{"stopping":true,"pid":4242}}"#).unwrap();
        assert!(ok_resp.get("ok").unwrap().is_true());
        assert_eq!(
            ok_resp
                .get("data")
                .and_then(|d| d.get("pid"))
                .and_then(Json::raw),
            Some("4242")
        );

        assert!(parse(r#"{"id":1,"ok":true,"data":{"a":"#).is_err());
    }
}
