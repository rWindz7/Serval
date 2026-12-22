use std::fmt::Display;

const MAX_DEPTH: usize = 128;
const ESCAPES: [(char, char); 7] = [
    ('"', '"'),
    ('\\', '\\'),
    ('n', '\n'),
    ('r', '\r'),
    ('t', '\t'),
    ('b', '\x08'),
    ('f', '\x0c'),
];

pub struct Json<'a> {
    src: &'a str,
    pos: usize,
    depth: usize,
    pub pretty: Option<String>,
    fields: Vec<(&'a str, &'a str)>,
}

pub fn check<'a>(src: &'a str, open: &str, pretty: Option<String>) -> Result<Json<'a>, String> {
    let mut json = Json {
        src,
        pos: 0,
        depth: 0,
        pretty,
        fields: Vec::new(),
    };
    let opened = json
        .next()
        .is_some_and(|first| open.as_bytes().contains(&first));
    if opened && json.value().is_some() && json.next().is_none() {
        return Ok(json);
    }
    Err(format!(
        "invalid JSON at byte {} (must start with {open} and nest at most {MAX_DEPTH} levels)",
        json.pos
    ))
}

pub fn find<'a>(src: &'a str, path: &[&str]) -> Option<&'a str> {
    path.iter()
        .try_fold(src, |src, key| check(src, "{", None).ok()?.get(key))
}

impl<'a> Json<'a> {
    pub fn get(&self, key: &str) -> Option<&'a str> {
        self.fields
            .iter()
            .rfind(|(name, _)| *name == key)
            .map(|(_, value)| *value)
    }

    fn next(&mut self) -> Option<u8> {
        let rest = &self.src.as_bytes()[self.pos..];
        self.pos += rest.iter().take_while(|b| b" \t\n\r".contains(b)).count();
        self.src.as_bytes().get(self.pos).copied()
    }

    fn emit(&mut self, text: &str) {
        if let Some(out) = &mut self.pretty {
            out.push_str(text);
        }
    }

    fn new_line(&mut self) {
        self.emit("\n");
        (0..self.depth).for_each(|_| self.emit("  "));
    }

    fn advance(&mut self, count: usize) {
        self.emit(&self.src[self.pos..self.pos + count]);
        self.pos += count;
    }

    fn eat(&mut self, any_of: &[u8]) -> Option<u8> {
        let found = self
            .src
            .as_bytes()
            .get(self.pos)
            .copied()
            .filter(|b| any_of.contains(b))?;
        self.advance(1);
        Some(found)
    }

    fn eat_while(&mut self, wanted: impl Fn(u8) -> bool) -> Option<usize> {
        let count = self.src.as_bytes()[self.pos..]
            .iter()
            .take_while(|b| wanted(**b))
            .count();
        self.advance(count);
        Some(count).filter(|count| *count > 0)
    }

    fn value(&mut self) -> Option<&'a str> {
        let first = self.next()?;
        let start = self.pos;
        match first {
            b'{' => self.items(b'}')?,
            b'[' => self.items(b']')?,
            b'"' => self.string()?,
            b'-' | b'0'..=b'9' => self.number()?,
            _ => {
                let word = ["true", "false", "null"]
                    .into_iter()
                    .find(|word| self.src[start..].starts_with(word))?;
                self.advance(word.len());
            }
        }
        Some(&self.src[start..self.pos])
    }

    fn items(&mut self, close: u8) -> Option<()> {
        self.advance((self.depth < MAX_DEPTH).then_some(1)?);
        self.depth += 1;
        let is_empty = self.next()? == close;
        let mut more = !is_empty;
        while more {
            self.new_line();
            (close == b']' || self.next()? == b'"').then_some(())?;
            let mut value = self.value()?;
            if close == b'}' {
                let key = &value[1..value.len() - 1];
                self.next();
                self.eat(b":")?;
                self.emit(" ");
                value = self.value()?;
                self.fields
                    .extend((self.depth == 1).then_some((key, value)));
            }
            self.next();
            more = self.eat(b",").is_some();
        }
        self.depth -= 1;
        if !is_empty {
            self.new_line();
        }
        self.eat(&[close]).map(drop)
    }

    fn string(&mut self) -> Option<()> {
        self.eat(b"\"")?;
        loop {
            self.eat_while(|b| b >= b' ' && b != b'"' && b != b'\\');
            if self.eat(b"\"\\")? == b'"' {
                return Some(());
            }
            if self.eat(b"\"\\/bfnrtu")? == b'u' {
                (0..4).try_for_each(|_| self.eat(b"0123456789abcdefABCDEF").map(drop))?;
            }
        }
    }

    fn number(&mut self) -> Option<()> {
        let is_digit = |b: u8| b.is_ascii_digit();
        self.eat(b"-");
        if self.eat(b"0").is_none() {
            self.eat_while(is_digit)?;
        }
        if self.eat(b".").is_some() {
            self.eat_while(is_digit)?;
        }
        if self.eat(b"eE").is_some() {
            self.eat(b"+-");
            self.eat_while(is_digit)?;
        }
        Some(())
    }
}

pub fn quote(text: &str) -> String {
    let mut out = String::from("\"");
    for ch in text.chars() {
        match ESCAPES.iter().find(|(_, escaped)| *escaped == ch) {
            Some((letter, _)) => out.extend(['\\', *letter]),
            None if ch < ' ' => out.push_str(&format!("\\u{:04x}", ch as u32)),
            None => out.push(ch),
        }
    }
    out + "\""
}

pub fn quote_or_null(text: Option<impl Display>) -> String {
    text.map_or_else(|| "null".into(), |text| quote(&text.to_string()))
}

/// The text of a checked JSON string, or `None` for any other value. The daemon writes no surrogate pairs.
pub fn unquote(json: &str) -> Option<String> {
    let mut rest = json.strip_prefix('"')?.strip_suffix('"')?;
    let mut out = String::with_capacity(rest.len());
    while let Some((plain, escaped)) = rest.split_once('\\') {
        let kind = escaped.chars().next()?;
        let (digits, after) = escaped[1..].split_at(if kind == 'u' { 4 } else { 0 });
        let named = ESCAPES
            .iter()
            .find(|(letter, _)| *letter == kind)
            .map_or(kind, |(_, ch)| *ch);
        let code = u32::from_str_radix(digits, 16).ok();
        out.push_str(plain);
        out.push(code.map_or(named, |code| char::from_u32(code).unwrap_or('\u{fffd}')));
        rest = after;
    }
    Some(out + rest)
}

pub fn object(fields: impl IntoIterator<Item = (impl Display, String)>) -> String {
    let fields: Vec<String> = fields
        .into_iter()
        .map(|(key, value)| format!("\"{key}\":{value}"))
        .collect();
    format!("{{{}}}", fields.join(","))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn check_reads_fields_indents_and_says_where_it_is_wrong() {
        let src = "{\"a\": [1, {}],\"b\" :{\"a\":\"x\\\"\\n}\"}, \"a\":-0.5e+3}\n";
        let json = check(src, "{", Some(String::new())).unwrap();
        assert_eq!(
            (json.get("a"), json.get("b"), json.get("x")),
            (Some("-0.5e+3"), Some("{\"a\":\"x\\\"\\n}\"}"), None)
        );
        let pretty = "{\n  \"a\": [\n    1,\n    {}\n  ],\n  \"b\": {\n    \"a\": \"x\\\"\\n}\"\n  },\n  \"a\": -0.5e+3\n}";
        assert_eq!(json.pretty.unwrap(), pretty);
        assert_eq!(
            (find(src, &["b", "a"]), find(src, &["a", "b"])),
            (Some(r#""x\"\n}""#), None)
        );
        let deep = |depth| "[".repeat(depth) + &"]".repeat(depth);
        let broken = [
            ("[1]\n{\"id\":2}", 4),
            ("[\"a\nb\"]", 3),
            ("[1,]", 3),
            ("[01]", 2),
            ("[1.]", 3),
            ("[-]", 2),
            (r#"["\x"]"#, 3),
            (r#"["\u00g0"]"#, 6),
            ("[trux]", 1),
            ("[1", 2),
            ("[\"a", 3),
            ("null", 0),
            (&deep(129), 128),
            ("{1:2}", 1),
            ("{\"a\" 1}", 5),
        ];
        for (src, position) in broken {
            let problem = check(src, "[{", None).err().unwrap();
            assert!(
                problem.contains(&format!(" at byte {position} ")),
                "{src}: {problem}"
            );
        }
        assert!(check(&deep(128), "[", None).is_ok());
        assert_eq!(
            unquote(&quote("\u{1}\t\"\\/é")).as_deref(),
            Some("\u{1}\t\"\\/é")
        );
    }
}
