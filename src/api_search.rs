use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};

use crate::config::{env_nonempty, win_resolve_dir};
use crate::zip_read;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stub {
    Resolve,
    FusionApi,
    Ui,
    Fusion,
}

const STUBS: [Stub; 4] = [Stub::Resolve, Stub::FusionApi, Stub::Ui, Stub::Fusion];

type StubText = (Stub, String);

impl Stub {
    pub fn parse_filter(s: &str) -> Result<Option<Stub>, String> {
        match s {
            "all" => Ok(None),
            "resolve" => Ok(Some(Stub::Resolve)),
            "fusion" => Ok(Some(Stub::Fusion)),
            "ui" => Ok(Some(Stub::Ui)),
            _ => Err(format!(
                "Invalid --stub value: {s} (expected resolve|fusion|ui|all)"
            )),
        }
    }

    fn matches(self, filter: Option<Stub>) -> bool {
        match filter {
            None => true,
            Some(Stub::Fusion) => matches!(self, Stub::FusionApi | Stub::Fusion),
            Some(other) => self == other,
        }
    }

    fn is_python_stub(self) -> bool {
        matches!(self, Stub::Resolve | Stub::FusionApi | Stub::Ui)
    }

    fn label(self) -> &'static str {
        match self {
            Stub::Resolve => "resolve",
            Stub::FusionApi => "fusion-api",
            Stub::Ui => "ui",
            Stub::Fusion => "fusion",
        }
    }

    fn file_name(self) -> &'static str {
        match self {
            Stub::Resolve => "DaVinciResolveScript.pyi",
            Stub::FusionApi => "fusion_api.pyi",
            Stub::Ui => "ui_api.pyi",
            Stub::Fusion => "FusionTools.md",
        }
    }

    fn developer_subdirs(self) -> &'static [&'static str] {
        match self {
            Stub::Resolve => &["Scripting"],
            Stub::FusionApi => &["Fusion", "Scripting"],
            Stub::Ui => &["Scripting", "Fusion"],
            Stub::Fusion => &["Fusion"],
        }
    }

    fn mcp_entry(self) -> Option<&'static str> {
        match self {
            Stub::FusionApi => Some("resources/api/fusion_api.pyi"),
            Stub::Ui => Some("resources/api/ui_api.pyi"),
            Stub::Resolve | Stub::Fusion => None,
        }
    }
}

fn developer_dirs() -> Vec<PathBuf> {
    let mut dirs = vec![
        PathBuf::from("/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer"),
        PathBuf::from("/opt/resolve/Developer"),
    ];
    if cfg!(target_os = "windows") {
        let prog_data = env_nonempty("PROGRAMDATA").unwrap_or_else(|| r"C:\ProgramData".into());
        dirs.insert(
            0,
            PathBuf::from(prog_data)
                .join("Blackmagic Design")
                .join("DaVinci Resolve")
                .join("Support")
                .join("Developer"),
        );
    }
    dirs
}

fn resolve_mcp_path(api_dir: Option<&Path>, override_path: Option<&Path>) -> Option<PathBuf> {
    if override_path.is_some() || api_dir.is_some() {
        return override_path.filter(|p| p.exists()).map(Path::to_path_buf);
    }
    let mut candidates = vec![
        PathBuf::from(
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Applications/ResolveMCP",
        ),
        PathBuf::from("/opt/resolve/bin/ResolveMCP"),
    ];
    if cfg!(target_os = "windows") {
        let win_dir = win_resolve_dir();
        candidates.insert(0, win_dir.join("ResolveMCP").join("ResolveMCP.exe"));
        candidates.insert(0, win_dir.join("ResolveMCP.exe"));
    }
    candidates.into_iter().find(|p| p.exists())
}

fn find_file(api_dir: Option<&Path>, subdirs: &[&str], file: &str) -> Option<PathBuf> {
    match api_dir {
        Some(dir) => Some(dir.join(file)).filter(|p| p.exists()),
        None => developer_dirs()
            .iter()
            .flat_map(|dir| subdirs.iter().map(move |sub| dir.join(sub).join(file)))
            .find(|p| p.exists()),
    }
}

pub fn find_developer_file(subdir: &str, file: &str) -> Option<PathBuf> {
    let api_dir = env_nonempty("SERVAL_API_DIR").map(PathBuf::from);
    find_file(api_dir.as_deref(), &[subdir], file)
}

fn read_stub(
    stub: Stub,
    api_dir: Option<&Path>,
    mcp_path: Option<&Path>,
) -> Result<Option<String>, String> {
    if let Some(path) = find_file(api_dir, stub.developer_subdirs(), stub.file_name()) {
        return fs::read_to_string(&path)
            .map(Some)
            .map_err(|e| format!("Cannot read {}: {e}", path.display()));
    }
    let (Some(entry_name), Some(zip_path)) = (stub.mcp_entry(), mcp_path) else {
        return Ok(None);
    };
    zip_read::read_entry(zip_path, entry_name)?
        .map(String::from_utf8)
        .transpose()
        .map_err(|e| format!("Invalid UTF-8 in {}:{entry_name}: {e}", zip_path.display()))
}

fn searched_places(
    api_dir: Option<&Path>,
    mcp_override: Option<&Path>,
    filter: Option<Stub>,
) -> String {
    let mut places = vec![match api_dir {
        Some(dir) => format!("SERVAL_API_DIR {}", dir.display()),
        None => "the Resolve Developer folder".into(),
    }];
    if STUBS
        .iter()
        .any(|stub| stub.matches(filter) && stub.mcp_entry().is_some())
    {
        match (mcp_override, api_dir) {
            (Some(path), _) => places.push(format!("SERVAL_RESOLVE_MCP {}", path.display())),
            (None, None) => places.push("ResolveMCP".into()),
            (None, Some(_)) => {}
        }
    }
    places.join(" and ")
}

fn load(
    filter: Option<Stub>,
    python_only: bool,
    api_dir: Option<&Path>,
    mcp_override: Option<&Path>,
) -> Result<(Vec<StubText>, Vec<String>), String> {
    let mcp_path = resolve_mcp_path(api_dir, mcp_override);
    let mut stubs = Vec::new();
    let mut skipped = Vec::new();
    for stub in STUBS {
        if !stub.matches(filter) || (python_only && !stub.is_python_stub()) {
            continue;
        }
        match read_stub(stub, api_dir, mcp_path.as_deref()) {
            Ok(Some(text)) => stubs.push((stub, text)),
            Ok(None) => {}
            Err(e) => skipped.push(format!("{}: {e}", stub.label())),
        }
    }
    match (stubs.is_empty(), skipped.is_empty()) {
        (false, _) => Ok((stubs, skipped)),
        (true, false) => Err(skipped.join("; ")),
        (true, true) => Err(format!(
            "No DaVinci Resolve API stub files found (searched {}).",
            searched_places(api_dir, mcp_override, filter)
        )),
    }
}

pub fn search_api(
    query: &str,
    class_filter: Option<&str>,
    filter: Option<Stub>,
    limit: Option<usize>,
) -> Result<String, String> {
    let api_dir = env_nonempty("SERVAL_API_DIR").map(PathBuf::from);
    let mcp = env_nonempty("SERVAL_RESOLVE_MCP").map(PathBuf::from);
    search(
        query,
        class_filter,
        filter,
        limit,
        api_dir.as_deref(),
        mcp.as_deref(),
    )
}

fn search(
    query: &str,
    class_filter: Option<&str>,
    filter: Option<Stub>,
    limit: Option<usize>,
    api_dir: Option<&Path>,
    mcp_override: Option<&Path>,
) -> Result<String, String> {
    let tokens: Vec<String> = query.split_whitespace().map(|t| t.to_lowercase()).collect();
    let python_only = tokens.is_empty() && (class_filter.is_some() || filter != Some(Stub::Fusion));
    let (stubs, skipped) = load(filter, python_only, api_dir, mcp_override)?;

    let result = match class_filter {
        _ if !tokens.is_empty() => {
            let class_lower = class_filter.map(str::to_lowercase);
            Ok(search_lines(
                query,
                &tokens,
                class_lower.as_deref(),
                limit,
                &stubs,
            ))
        }
        Some(class) => class_outline(class, limit, &stubs),
        None => Ok(list_names(limit, &stubs)),
    };
    if skipped.is_empty() {
        return result;
    }
    let note = format!("(skipped unreadable stubs: {})", skipped.join("; "));
    result
        .map(|out| format!("{out}\n{note}"))
        .map_err(|e| format!("{e} {note}"))
}

fn class_outline(class: &str, limit: Option<usize>, stubs: &[StubText]) -> Result<String, String> {
    let want_class = class.to_lowercase();
    let mut empty_fallback = None;
    for (stub, text) in stubs {
        if let Some((block, member_count)) = extract_class_outline_counted(text, &want_class, limit)
        {
            let formatted = format!("[{}] class outline:\n{block}", stub.label());
            if member_count > 0 {
                return Ok(formatted);
            }
            empty_fallback.get_or_insert(formatted);
        }
    }
    empty_fallback.ok_or_else(|| format!("Class not found: {class}"))
}

fn list_names(limit: Option<usize>, stubs: &[StubText]) -> String {
    let mut seen = HashSet::new();
    let mut classes = Vec::new();
    let mut sections = Vec::new();
    for (stub, text) in stubs {
        if stub.is_python_stub() {
            let types = text.lines().filter_map(parse_toplevel_type);
            classes.extend(types.filter_map(|(name, _)| seen.insert(name).then_some(name)));
        } else {
            sections.extend(text.lines().filter_map(heading).filter(|h| !h.is_empty()));
        }
    }
    let mut parts = Vec::new();
    if !classes.is_empty() || sections.is_empty() {
        parts.push(summarize("Classes", "classes", classes, limit));
    }
    if !sections.is_empty() {
        parts.push(summarize("Sections", "sections", sections, limit));
    }
    parts.join("\n")
}

fn heading(line: &str) -> Option<&str> {
    Some(
        line.strip_prefix('#')?
            .trim_start_matches(['#', ' '])
            .trim(),
    )
}

fn summarize(label: &str, noun: &str, mut items: Vec<&str>, limit: Option<usize>) -> String {
    let total = items.len();
    if let Some(max_n) = limit {
        items.truncate(max_n);
    }
    let mut out = format!("{label} ({total}): {}", items.join(", "));
    if total > items.len() {
        out.push_str(&format!(
            "\n... ({} more {noun}; pass --limit to view more)",
            total - items.len()
        ));
    }
    out
}

fn update_docstring_state(trimmed: &str, in_docstring: &mut Option<&'static str>) -> bool {
    if let Some(delim) = *in_docstring {
        if trimmed.contains(delim) {
            *in_docstring = None;
        }
        return true;
    }
    if let Some((delim, rest)) = ["\"\"\"", "'''"]
        .into_iter()
        .find_map(|d| trimmed.strip_prefix(d).map(|rest| (d, rest)))
    {
        if !rest.contains(delim) {
            *in_docstring = Some(delim);
        }
        return true;
    }
    false
}

fn search_lines(
    query: &str,
    tokens: &[String],
    class_lower: Option<&str>,
    limit: Option<usize>,
    stubs: &[StubText],
) -> String {
    let class_exists = class_lower.is_some_and(|want| {
        stubs
            .iter()
            .filter(|(stub, _)| stub.is_python_stub())
            .flat_map(|(_, text)| text.lines().filter_map(parse_toplevel_type))
            .any(|(name, _)| name.eq_ignore_ascii_case(want))
    });
    let mut hits: Vec<(u8, String)> = Vec::new();

    for (stub, text) in stubs {
        let lines: Vec<&str> = text.lines().collect();
        let label = stub.label();
        let mut current_class = "";
        let mut current_class_lc = String::new();
        let mut in_docstring: Option<&'static str> = None;
        let mut owner: Option<usize> = None;
        let mut owner_lower = String::new();
        let mut emitted: HashSet<usize> = HashSet::new();

        for (i, &line) in lines.iter().enumerate() {
            let trimmed = line.trim();
            let in_doc = if stub.is_python_stub() {
                update_docstring_state(trimmed, &mut in_docstring)
            } else {
                false
            };

            if stub.is_python_stub() {
                if !in_doc {
                    if let Some((name, _)) = parse_toplevel_type(line) {
                        current_class = name;
                        current_class_lc = name.to_lowercase();
                    } else if !line.is_empty() && !line.starts_with([' ', '\t', '#', '@']) {
                        current_class = "";
                        current_class_lc.clear();
                    }
                }
            } else if let Some(h) = heading(line) {
                current_class = h;
                current_class_lc = h.to_lowercase();
            }

            if let Some(want_class) = class_lower {
                let in_class = if class_exists && stub.is_python_stub() {
                    current_class_lc == want_class
                } else {
                    current_class_lc.contains(want_class)
                };
                if !in_class {
                    continue;
                }
            }

            if trimmed.is_empty() {
                continue;
            }
            let lower = trimmed.to_lowercase();
            if !in_doc {
                owner = Some(i);
                owner_lower.clone_from(&lower);
            }
            let anchor = owner.unwrap_or(i);
            let in_hit = |tok: &String| lower.contains(tok) || owner_lower.contains(tok);
            if !tokens.iter().any(in_hit)
                || !tokens
                    .iter()
                    .all(|tok| in_hit(tok) || current_class_lc.contains(tok))
                || !emitted.insert(anchor)
            {
                continue;
            }
            let anchor_line = lines[anchor].trim();
            let doc = if anchor != i {
                Some(trimmed)
            } else if stub.is_python_stub() {
                lines
                    .get(i + 1)
                    .map(|l| l.trim())
                    .filter(|l| l.starts_with("\"\"\"") || l.starts_with("'''"))
            } else {
                None
            };
            let mut hit = format!("[{label}:{current_class}:{}] {anchor_line}", anchor + 1);
            if let Some(doc) = doc {
                hit.push_str("\n  ");
                hit.push_str(doc);
            }
            if parse_toplevel_type(lines[anchor])
                .is_some_and(|(_, functional)| functional || anchor_line.contains("(TypedDict"))
            {
                hit.push_str("\n  keys: ");
                hit.push_str(&typed_dict_keys(&lines, anchor).join(", "));
            }
            let rank = match declared_name(lines[anchor]) {
                Some(name) if tokens.contains(&name.to_lowercase()) => 0,
                Some(_) => 1,
                None => 2,
            };
            hits.push((rank, hit));
        }
    }

    let total = hits.len();
    if total == 0 {
        return format!("No matches for \"{query}\".");
    }

    hits.sort_by_key(|&(rank, _)| rank);
    hits.truncate(limit.unwrap_or(30));

    if hits.is_empty() {
        return format!("... ({total} matches; pass --limit N to view)");
    }

    let mut out = hits
        .iter()
        .map(|(_, hit)| hit.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    if total > hits.len() {
        out.push_str(&format!(
            "\n... ({} more matches; pass --limit or --class to narrow)",
            total - hits.len()
        ));
    }
    out
}

fn typed_dict_keys<'a>(lines: &[&'a str], start: usize) -> Vec<&'a str> {
    let mut keys = Vec::new();
    let mut in_docstring: Option<&'static str> = None;
    for line in &lines[start + 1..] {
        if !line.is_empty() && !line.starts_with([' ', '\t']) {
            break;
        }
        let t = line.trim();
        if t.is_empty() || update_docstring_state(t, &mut in_docstring) {
            continue;
        }
        let Some((key, _)) = t.split_once(':') else {
            continue;
        };
        let key = key.trim();
        if is_ident(key) || key.starts_with(['\'', '"']) {
            keys.push(key.trim_matches(['\'', '"']));
        }
    }
    keys
}

fn declared_name(line: &str) -> Option<&str> {
    match line.trim_start().strip_prefix("def ") {
        Some(rest) => rest.split('(').next(),
        None => parse_toplevel_type(line).map(|(name, _)| name),
    }
}

fn parse_toplevel_type(line: &str) -> Option<(&str, bool)> {
    if line.is_empty() || line.starts_with([' ', '\t']) {
        return None;
    }
    if let Some(rest) = line.strip_prefix("class ") {
        let name = rest.split(['(', ':']).next().unwrap_or(rest).trim();
        return is_ident(name).then_some((name, false));
    }
    let (lhs, rhs) = line.split_once('=')?;
    let name = lhs.trim();
    (is_ident(name) && rhs.trim_start().starts_with("TypedDict(")).then_some((name, true))
}

fn is_ident(s: &str) -> bool {
    let mut chars = s.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    (first.is_ascii_alphabetic() || first == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

fn extract_class_outline_counted(
    text: &str,
    want_class_lower: &str,
    limit: Option<usize>,
) -> Option<(String, usize)> {
    let lines: Vec<&str> = text.lines().collect();
    let (start, is_functional_td) = lines.iter().enumerate().find_map(|(idx, line)| {
        parse_toplevel_type(line)
            .filter(|(name, _)| name.to_lowercase() == want_class_lower)
            .map(|(_, is_td)| (idx, is_td))
    })?;

    let mut members: Vec<String> = Vec::new();
    let mut in_docstring: Option<&'static str> = None;
    let mut pending_decorator: Option<&str> = None;
    let mut awaiting_doc: Option<usize> = None;

    for line in &lines[start + 1..] {
        let t = line.trim();
        if in_docstring.is_some() {
            update_docstring_state(t, &mut in_docstring);
            continue;
        }
        if !line.is_empty() && !line.starts_with([' ', '\t']) {
            break;
        }
        if t.is_empty() {
            continue;
        }
        if update_docstring_state(t, &mut in_docstring) {
            if let Some(field) = awaiting_doc.take().and_then(|idx| members.get_mut(idx)) {
                let body = &t[3..];
                let doc = body.strip_suffix(&t[..3]).unwrap_or(body).trim();
                if !doc.is_empty() {
                    field.push_str("  # ");
                    field.push_str(doc);
                }
            }
            continue;
        }
        awaiting_doc = None;
        if t.starts_with('#') {
            continue;
        }
        if !is_functional_td && t.starts_with('@') {
            pending_decorator = Some(t);
            continue;
        }

        let is_quoted = t.starts_with(['\'', '"']);
        let is_member = if is_functional_td {
            is_quoted && t.contains(':')
        } else {
            t.starts_with("def ") || (!is_quoted && t.contains(':'))
        };
        if is_member {
            if let Some(dec) = pending_decorator.take().filter(|_| t.starts_with("def ")) {
                members.push(format!("  {dec} {t}"));
            } else {
                if !t.starts_with("def ") {
                    awaiting_doc = Some(members.len());
                }
                members.push(format!("  {t}"));
            }
        } else {
            pending_decorator = None;
        }
    }

    let total = members.len();
    let shown = limit.map_or(total, |n| total.min(n));

    let mut out = Vec::with_capacity(shown + 2);
    out.push(lines[start].to_string());
    out.extend(members.into_iter().take(shown));
    if total > shown {
        out.push(format!(
            "... ({} more members; pass --limit to view more)",
            total - shown
        ));
    }
    Some((out.join("\n"), total))
}

#[cfg(test)]
fn extract_class_outline(
    text: &str,
    want_class_lower: &str,
    limit: Option<usize>,
) -> Option<String> {
    extract_class_outline_counted(text, want_class_lower, limit).map(|(out, _)| out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    fn run(
        dir: &Path,
        query: &str,
        class: Option<&str>,
        filter: Option<Stub>,
        limit: Option<usize>,
    ) -> Result<String, String> {
        search(query, class, filter, limit, Some(dir), None)
    }

    fn make_temp_stub_dir(pyi: &str, fusion_md: Option<&str>) -> PathBuf {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let dir = loop {
            let id = NEXT.fetch_add(1, Ordering::Relaxed);
            let dir =
                std::env::temp_dir().join(format!("serval-api-test-{}-{id}", std::process::id()));
            match fs::create_dir(&dir) {
                Ok(()) => break dir,
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => panic!("Cannot create {}: {e}", dir.display()),
            }
        };
        fs::write(dir.join("DaVinciResolveScript.pyi"), pyi).unwrap();
        if let Some(md) = fusion_md {
            fs::write(dir.join("FusionTools.md"), md).unwrap();
        }
        dir
    }

    const SAMPLE_PYI: &str = "\
# Top-level comment: should not overwrite current_class
class CDL(TypedDict, total=False):
    # comment with: colon should be skipped
    '''single-line docstring with: colon'''
    NodeIndex: int
    \"\"\"
    multiline docstring with: colon
    \"\"\"
    Slope: str
    Saturation: float

ClipProperties = TypedDict('ClipProperties', {
\t'Alpha mode': str,  # Alpha mode
\t'Bit Depth': str,
})

class TimelineItem:
    def GetStart(self) -> int:
        '''Returns start: frame'''
        ...
    def SetStart(self, frame: int) -> bool:
        ...
    def GetEnd(self) -> int:
        ...
    def ExportFrame(self, offset: int) -> dict:
        ...

class Fusion: ...
";

    const SAMPLE_FUSION: &str = "\
## Blur
- **Glow**: adds glow
## Color
- **Color Corrector**: adjusts color
";

    const SAMPLE_FUSION_API: &str = "\
class Composition(Object):
\t@property
\tdef ActiveTool(self) -> Tool:
\t\t\"\"\"Currently active tool\"\"\"
\t\t...
\t@property
\tdef AutoPos(self) -> bool: ...
\t@AutoPos.setter
\tdef AutoPos(self, value: bool) -> None: ...
\tdef AddTool(self, id: str) -> Tool:
\t\t\"\"\"Adds a tool\"\"\"
\t\t...

class Fusion(Object):
\t@property
\tdef Build(self) -> float:
\t\t\"\"\"The build number of Fusion.
\"\"\"
\t\t...
\tdef GetCurrentComp(self) -> Composition:
\t\t\"\"\"Returns current comp\"\"\"
\t\t...

class Operator(Object):
\tdef SetInput(self, id: str, value: Any, time: float) -> bool:
\t\t\"\"\"Sets an input value\"\"\"
\t\t...
";

    const SAMPLE_UI_API: &str = "\
class UIManager:
\tdef FindWindow(self, id: str = ...) -> UIWidget | None:
\t\t\"\"\"Finds the first window matching an ID\"\"\"
\t\t...
\tdef GetEvent(self, wait: bool = ...) -> dict | None: ...
";

    #[test]
    fn outline_stops_before_typeddict_and_supports_spaces_and_typeddict() {
        let cdl = extract_class_outline(SAMPLE_PYI, "cdl", None).unwrap();
        assert!(cdl.contains("NodeIndex: int"), "{cdl}");
        assert!(cdl.contains("Slope: str"), "{cdl}");
        assert!(cdl.contains("Saturation: float"), "{cdl}");
        assert!(
            !cdl.contains("Alpha mode"),
            "bleed into ClipProperties: {cdl}"
        );
        assert!(!cdl.contains("comment with"), "comment leaked: {cdl}");
        assert!(!cdl.contains("docstring with"), "docstring leaked: {cdl}");

        let cp = extract_class_outline(SAMPLE_PYI, "clipproperties", None).unwrap();
        assert!(cp.contains("'Alpha mode': str"), "{cp}");
        assert!(cp.contains("'Bit Depth': str"), "{cp}");
        assert!(!cp.contains("GetStart"), "bleed into TimelineItem: {cp}");
    }

    #[test]
    fn outline_honors_limit() {
        let out = extract_class_outline(SAMPLE_PYI, "timelineitem", Some(2)).unwrap();
        assert!(out.contains("def GetStart"));
        assert!(out.contains("def SetStart"));
        assert!(!out.contains("def GetEnd"));
        assert!(out.contains("2 more members"));

        let out0 = extract_class_outline(SAMPLE_PYI, "timelineitem", Some(0)).unwrap();
        assert!(out0.contains("class TimelineItem:"));
        assert!(!out0.contains("def GetStart"));
        assert!(out0.contains("4 more members"));
    }

    #[test]
    fn outline_handles_tabs_properties_and_unindented_docstring_close() {
        let comp = extract_class_outline(SAMPLE_FUSION_API, "composition", None).unwrap();
        assert!(
            comp.contains("@property def ActiveTool(self) -> Tool:"),
            "{comp}"
        );
        assert!(
            comp.contains("@AutoPos.setter def AutoPos(self, value: bool) -> None: ..."),
            "{comp}"
        );
        assert!(
            comp.contains("def AddTool(self, id: str) -> Tool:"),
            "{comp}"
        );
        assert!(
            !comp.contains("GetCurrentComp"),
            "bleed into Fusion: {comp}"
        );

        let fusion = extract_class_outline(SAMPLE_FUSION_API, "fusion", None).unwrap();
        assert!(
            fusion.contains("@property def Build(self) -> float:"),
            "{fusion}"
        );
        assert!(
            fusion.contains("def GetCurrentComp(self) -> Composition:"),
            "unindented docstring end cut off class Fusion: {fusion}"
        );
    }

    #[test]
    fn search_validates_stub_and_handles_limit_zero_and_fusion() {
        let dir = make_temp_stub_dir(SAMPLE_PYI, Some(SAMPLE_FUSION));

        assert_eq!(Stub::parse_filter("resolve"), Ok(Some(Stub::Resolve)));
        assert_eq!(Stub::parse_filter("fusion"), Ok(Some(Stub::Fusion)));
        assert_eq!(Stub::parse_filter("ui"), Ok(Some(Stub::Ui)));
        assert_eq!(Stub::parse_filter("all"), Ok(None));
        let err = Stub::parse_filter("bogus").unwrap_err();
        assert!(err.contains("resolve|fusion|ui|all"), "{err}");

        let lim0 = run(&dir, "GetStart", None, Some(Stub::Resolve), Some(0)).unwrap();
        assert!(!lim0.contains("No matches"), "limit 0 lied: {lim0}");
        assert!(lim0.contains("matches; pass --limit"), "{lim0}");

        let fusion_list = run(&dir, "", None, Some(Stub::Fusion), None).unwrap();
        assert!(
            fusion_list.contains("Sections (2): Blur, Color"),
            "{fusion_list}"
        );

        let classes_list = run(&dir, "", None, Some(Stub::Resolve), None).unwrap();
        assert!(classes_list.contains("ClipProperties"), "{classes_list}");
        assert!(classes_list.contains("CDL"), "{classes_list}");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn search_discovers_fusion_api_and_ui_from_dir_and_zip() {
        let dir = make_temp_stub_dir(SAMPLE_PYI, Some(SAMPLE_FUSION));
        fs::write(dir.join("fusion_api.pyi"), SAMPLE_FUSION_API).unwrap();
        fs::write(dir.join("ui_api.pyi"), SAMPLE_UI_API).unwrap();

        let set_input = run(&dir, "SetInput", None, Some(Stub::Fusion), None).unwrap();
        assert!(set_input.contains("[fusion-api:Operator:"), "{set_input}");
        assert!(set_input.contains("def SetInput"), "{set_input}");

        let glow = run(&dir, "Glow", None, Some(Stub::Fusion), None).unwrap();
        assert!(glow.contains("[fusion:Blur:"), "{glow}");

        let ui_hit = run(&dir, "FindWindow", None, Some(Stub::Ui), None).unwrap();
        assert!(ui_hit.contains("[ui:UIManager:"), "{ui_hit}");
        let ui_miss = run(&dir, "SetInput", None, Some(Stub::Ui), None).unwrap();
        assert!(ui_miss.contains("No matches"), "{ui_miss}");

        let comp = run(&dir, "", Some("Composition"), None, None).unwrap();
        assert!(comp.starts_with("[fusion-api] class outline:"), "{comp}");
        assert!(comp.contains("def AddTool"), "{comp}");

        let ui_cls = run(&dir, "", Some("UIManager"), None, None).unwrap();
        assert!(ui_cls.starts_with("[ui] class outline:"), "{ui_cls}");
        assert!(ui_cls.contains("def FindWindow"), "{ui_cls}");

        let fusion_cls = run(&dir, "", Some("Fusion"), None, None).unwrap();
        assert!(
            fusion_cls.starts_with("[fusion-api] class outline:"),
            "{fusion_cls}"
        );
        assert!(fusion_cls.contains("def GetCurrentComp"), "{fusion_cls}");

        let cur_comp = run(
            &dir,
            "GetCurrentComp",
            Some("Fusion"),
            Some(Stub::Fusion),
            None,
        )
        .unwrap();
        assert!(cur_comp.contains("[fusion-api:Fusion:"), "{cur_comp}");

        let zip_dir = make_temp_stub_dir(SAMPLE_PYI, None);
        let zip_path = zip_dir.join("ResolveMCP");
        let zip_bytes = zip_read::test_stored_zip(&[
            ("resources/api/fusion_api.pyi", SAMPLE_FUSION_API.as_bytes()),
            ("resources/api/ui_api.pyi", SAMPLE_UI_API.as_bytes()),
        ]);
        fs::write(&zip_path, zip_bytes).unwrap();

        let search_zip = |query, class| {
            search(query, class, None, None, Some(&zip_dir), Some(&zip_path)).unwrap()
        };
        let from_zip = search_zip("FindWindow", None);
        assert!(from_zip.contains("[ui:UIManager:"), "{from_zip}");
        let from_zip_cls = search_zip("", Some("Composition"));
        assert!(
            from_zip_cls.starts_with("[fusion-api] class outline:"),
            "{from_zip_cls}"
        );

        let _ = fs::remove_dir_all(&dir);
        let _ = fs::remove_dir_all(&zip_dir);
    }

    #[test]
    fn unreadable_stub_is_skipped_and_named() {
        let dir = make_temp_stub_dir(SAMPLE_PYI, None);
        let bad_zip = dir.join("ResolveMCP");
        fs::write(&bad_zip, "not a zip").unwrap();
        let search_bad =
            |query, class, filter| search(query, class, filter, None, Some(&dir), Some(&bad_zip));
        let why = format!("{}: Invalid ZIP archive: file too short", bad_zip.display());
        let note = format!("(skipped unreadable stubs: fusion-api: {why}; ui: {why})");

        let hits = search_bad("GetStart", None, None).unwrap();
        assert!(hits.contains("def GetStart"), "{hits}");
        assert!(hits.ends_with(&format!("\n{note}")), "{hits}");
        for class in [None, Some("CDL")] {
            let listed = search_bad("", class, None).unwrap();
            assert!(listed.ends_with(&note), "{listed}");
        }
        let missing = search_bad("", Some("UIManager"), None).unwrap_err();
        assert_eq!(missing, format!("Class not found: UIManager {note}"));
        let only_bad = search_bad("x", None, Some(Stub::Ui)).unwrap_err();
        assert_eq!(only_bad, format!("ui: {why}"));
        let clean = search_bad("GetStart", None, Some(Stub::Resolve)).unwrap();
        assert!(!clean.contains("skipped"), "{clean}");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn missing_stubs_error_names_only_the_places_searched() {
        let dir = make_temp_stub_dir(SAMPLE_PYI, None);
        let mcp = dir.join("ResolveMCP");
        let missing = |filter, mcp: Option<&Path>| {
            search("x", None, Some(filter), None, Some(&dir), mcp).unwrap_err()
        };

        let ui = missing(Stub::Ui, None);
        assert!(
            ui.contains(&format!("SERVAL_API_DIR {}", dir.display())),
            "{ui}"
        );
        assert!(!ui.contains("MCP") && !ui.contains("Developer"), "{ui}");
        let ui_mcp = missing(Stub::Ui, Some(&mcp));
        assert!(
            ui_mcp.contains(&format!("SERVAL_RESOLVE_MCP {}", mcp.display())),
            "{ui_mcp}"
        );
        fs::remove_file(dir.join("DaVinciResolveScript.pyi")).unwrap();
        let resolve = missing(Stub::Resolve, Some(&mcp));
        assert!(!resolve.contains("MCP"), "{resolve}");

        assert_eq!(
            searched_places(None, None, None),
            "the Resolve Developer folder and ResolveMCP"
        );
        assert_eq!(
            searched_places(None, None, Some(Stub::Resolve)),
            "the Resolve Developer folder"
        );

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn multi_token_query_requires_def_line_match_and_ignores_pyi_comments() {
        let dir = make_temp_stub_dir(SAMPLE_PYI, None);

        let res = run(&dir, "timeline item", None, Some(Stub::Resolve), None).unwrap();
        assert!(res.contains("class TimelineItem:"), "{res}");
        assert!(
            !res.contains("def GetStart"),
            "false-positive def hit: {res}"
        );
        assert!(
            !res.contains("def ExportFrame"),
            "false-positive def hit: {res}"
        );

        let res2 = run(
            &dir,
            "timeline exportframe",
            None,
            Some(Stub::Resolve),
            None,
        )
        .unwrap();
        assert!(res2.contains("def ExportFrame"), "{res2}");
        assert!(!res2.contains("def GetStart"), "{res2}");

        let res3 = run(&dir, "NodeIndex", Some("CDL"), Some(Stub::Resolve), None).unwrap();
        assert!(res3.contains("[resolve:CDL:"), "{res3}");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn multi_token_query_spans_class_member_and_docstring() {
        let pyi = "\
class TransitionOptions(TypedDict, total=False):
\tposition: str
\t\"\"\"Edge of the item: 'start' or 'end'\"\"\"

class TimelineItem:
\tdef SetCDL(self, cdl: CDL) -> bool:
\t\t\"\"\"Sets the CDL.
\t\tKeys: NodeIndex, Slope.
\t\t\"\"\"
\t\t...
";
        let dir = make_temp_stub_dir(pyi, Some(SAMPLE_FUSION));
        let hits = |query| run(&dir, query, None, None, None).unwrap();

        assert_eq!(
            hits("TransitionOptions position"),
            "[resolve:TransitionOptions:2] position: str\n  \"\"\"Edge of the item: 'start' or 'end'\"\"\"",
        );
        assert_eq!(
            hits("SetCDL slope"),
            "[resolve:TimelineItem:6] def SetCDL(self, cdl: CDL) -> bool:\n  Keys: NodeIndex, Slope.",
        );
        assert_eq!(hits("blur adds"), "[fusion:Blur:2] - **Glow**: adds glow");
        assert!(hits("TimelineItem slope position").contains("No matches"));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn exact_definitions_come_before_other_hits() {
        let pyi = "\
class ProjectSettings(TypedDict):
\tname: str

class Resolve:
\tdef GetProject(self) -> Project: ...

class Project:
\tdef GetName(self) -> str: ...
";
        let dir = make_temp_stub_dir(pyi, None);
        let first = |query| run(&dir, query, None, None, Some(1)).unwrap();

        assert!(
            first("project").contains("class Project:"),
            "{}",
            first("project")
        );
        assert!(first("project getname").contains("def GetName"));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn class_filter_is_exact_when_a_stub_defines_the_class() {
        let pyi = "\
class Timeline:
\tdef GetName(self) -> str: ...

class TimelineItem:
\tdef GetName(self) -> str: ...
";
        let dir = make_temp_stub_dir(pyi, Some(SAMPLE_FUSION));
        fs::write(
            dir.join("ui_api.pyi"),
            "class TimelineView:\n\tdef GetName(self): ...\n",
        )
        .unwrap();
        let hits = |query, class| run(&dir, query, Some(class), None, None).unwrap();

        let exact = hits("GetName", "timeline");
        assert_eq!(exact, "[resolve:Timeline:2] def GetName(self) -> str: ...");
        let partial = hits("GetName", "line");
        assert_eq!(partial.lines().count(), 3, "{partial}");
        assert!(hits("Glow", "blu").contains("[fusion:Blur:2]"));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn functional_typed_dict_hits_list_their_keys() {
        let dir = make_temp_stub_dir(SAMPLE_PYI, None);
        let res = run(&dir, "ClipProperties", None, None, None).unwrap();
        assert!(res.ends_with("\n  keys: Alpha mode, Bit Depth"), "{res}");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn docstring_hits_show_the_key_they_document() {
        let pyi = "\
class TransitionOptions(TypedDict, total=False):
\ttype: str
\t\"\"\"Transition type name, e.g. 'Cross Dissolve'\"\"\"
\tposition: str
\t\"\"\"Edge of the item: 'start' or 'end'\"\"\"
\tduration: int | None
";
        let dir = make_temp_stub_dir(pyi, None);

        let res = run(&dir, "edge", None, Some(Stub::Resolve), None).unwrap();
        assert_eq!(
            res,
            "[resolve:TransitionOptions:4] position: str\n  \"\"\"Edge of the item: 'start' or 'end'\"\"\"",
        );

        let res = run(&dir, "transition", None, Some(Stub::Resolve), None).unwrap();
        assert!(
            res.starts_with("[resolve:TransitionOptions:1] class TransitionOptions(TypedDict, total=False):\n  keys: type, position, duration\n"),
            "{res}"
        );
        assert_eq!(res.matches("type: str").count(), 1, "duplicate hit: {res}");

        let outline = extract_class_outline(pyi, "transitionoptions", None).unwrap();
        assert!(
            outline.contains("  position: str  # Edge of the item: 'start' or 'end'\n"),
            "{outline}"
        );
        assert!(outline.ends_with("  duration: int | None"), "{outline}");

        let _ = fs::remove_dir_all(&dir);
    }
}
