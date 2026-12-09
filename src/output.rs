pub enum Output {
    Json(Reply),
    Text(String),
}

impl Output {
    pub fn json(body: String) -> Self {
        Self::Json(Reply { body, ok: true })
    }
}

#[derive(Debug)]
pub struct Reply {
    pub body: String,
    pub ok: bool,
}

impl Reply {
    pub fn new(mut line: String, ok: bool) -> Self {
        if line.ends_with('\n') {
            line.pop();
        }
        Self { body: line, ok }
    }
}
