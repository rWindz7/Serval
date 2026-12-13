use std::fs;
use std::path::{Path, PathBuf};

use crate::config::env_nonempty;

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Stub {
    Resolve,
    Fusion,
}

const STUBS: [Stub; 2] = [Stub::Resolve, Stub::Fusion];

impl Stub {
    pub fn parse_filter(s: &str) -> Result<Option<Stub>, String> {
        match s {
            "all" => Ok(None),
            "resolve" => Ok(Some(Stub::Resolve)),
            "fusion" => Ok(Some(Stub::Fusion)),
            _ => Err(format!(
                "Invalid --stub value: {s} (expected resolve|fusion|all)"
            )),
        }
    }

    fn label(self) -> &'static str {
        match self {
            Stub::Resolve => "resolve",
            Stub::Fusion => "fusion",
        }
    }

    fn file_name(self) -> &'static str {
        match self {
            Stub::Resolve => "DaVinciResolveScript.pyi",
            Stub::Fusion => "FusionTools.md",
        }
    }

    fn developer_subdir(self) -> &'static str {
        match self {
            Stub::Resolve => "Scripting",
            Stub::Fusion => "Fusion",
        }
    }
}

fn developer_dirs() -> Vec<PathBuf> {
    let mut dirs = vec![
        PathBuf::from("/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer"),
        PathBuf::from("/opt/resolve/Developer"),
    ];
    if cfg!(target_os = "windows") {
        let prog_data = std::env::var("PROGRAMDATA").unwrap_or_else(|_| r"C:\ProgramData".into());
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

fn developer_files_in(custom_dir: Option<&Path>, subdir: &str, file: &str) -> Vec<PathBuf> {
    match custom_dir {
        Some(dir) => vec![dir.join(file)],
        None => developer_dirs()
            .into_iter()
            .map(|d| d.join(subdir).join(file))
            .collect(),
    }
}

pub fn find_developer_file(subdir: &str, file: &str) -> Option<PathBuf> {
    let custom = env_nonempty("SERVAL_API_DIR").map(PathBuf::from);
    developer_files_in(custom.as_deref(), subdir, file)
        .into_iter()
        .find(|p| p.exists())
}

pub fn stub_sources(filter: Option<Stub>) -> Vec<(Stub, PathBuf)> {
    sources_in(
        env_nonempty("SERVAL_API_DIR").map(PathBuf::from).as_deref(),
        filter,
    )
}

fn sources_in(custom_dir: Option<&Path>, filter: Option<Stub>) -> Vec<(Stub, PathBuf)> {
    STUBS
        .into_iter()
        .filter(|s| filter.map_or(true, |f| f == *s))
        .flat_map(|s| {
            developer_files_in(custom_dir, s.developer_subdir(), s.file_name())
                .into_iter()
                .filter(|p| p.exists())
                .map(move |p| (s, p))
        })
        .collect()
}

pub fn search_api(
    query: &str,
    class_filter: Option<&str>,
    filter: Option<Stub>,
    limit: Option<usize>,
) -> Result<String, String> {
    search(query, class_filter, filter, limit, &stub_sources(filter))
}

fn search(
    query: &str,
    class_filter: Option<&str>,
    filter: Option<Stub>,
    limit: Option<usize>,
    sources: &[(Stub, PathBuf)],
) -> Result<String, String> {
    if sources.is_empty() {
        return Err(
            "No DaVinci Resolve API stub files found (checked Developer/Scripting/DaVinciResolveScript.pyi)."
                .into(),
        );
    }

    let tokens: Vec<String> = query.split_whitespace().map(|t| t.to_lowercase()).collect();

    if !tokens.is_empty() {
        let class_lower = class_filter.map(str::to_lowercase);
        return search_lines(query, &tokens, class_lower.as_deref(), limit, sources);
    }
    if let Some(raw_class) = class_filter {
        let want_class = raw_class.to_lowercase();
        for text in texts(sources, Stub::Resolve) {
            if let Some(block) = extract_class_outline(&text?, &want_class, limit) {
                return Ok(format!("[resolve] class outline:\n{block}"));
            }
        }
        return Err(format!("Class not found: {raw_class}"));
    }
    if filter == Some(Stub::Fusion) {
        let mut sections = Vec::new();
        for text in texts(sources, Stub::Fusion) {
            sections.extend(
                text?
                    .lines()
                    .filter_map(heading)
                    .filter(|h| !h.is_empty())
                    .map(str::to_string),
            );
        }
        return Ok(summarize("Sections", "sections", sections, limit));
    }
    let mut classes = Vec::new();
    for text in texts(sources, Stub::Resolve) {
        classes.extend(
            text?
                .lines()
                .filter_map(parse_toplevel_type)
                .map(|(name, _)| name.to_string()),
        );
    }
    Ok(summarize("Classes", "classes", classes, limit))
}

fn texts(
    sources: &[(Stub, PathBuf)],
    stub: Stub,
) -> impl Iterator<Item = Result<String, String>> + '_ {
    sources
        .iter()
        .filter(move |(s, _)| *s == stub)
        .map(|(_, path)| fs::read_to_string(path).map_err(|e| e.to_string()))
}

fn heading(line: &str) -> Option<&str> {
    Some(
        line.strip_prefix('#')?
            .trim_start_matches(['#', ' '])
            .trim(),
    )
}

fn summarize(label: &str, noun: &str, mut items: Vec<String>, limit: Option<usize>) -> String {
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

fn search_lines(
    query: &str,
    tokens: &[String],
    class_lower: Option<&str>,
    limit: Option<usize>,
    sources: &[(Stub, PathBuf)],
) -> Result<String, String> {
    let mut def_hits: Vec<String> = Vec::new();
    let mut other_hits: Vec<String> = Vec::new();

    for (stub, path) in sources {
        let text = fs::read_to_string(path).map_err(|e| e.to_string())?;
        let lines: Vec<&str> = text.lines().collect();
        let label = stub.label();
        let mut current_class = "";
        let mut current_class_lc = String::new();

        for (i, &line) in lines.iter().enumerate() {
            let mut is_type_decl = false;
            match stub {
                Stub::Resolve => {
                    if let Some((name, _)) = parse_toplevel_type(line) {
                        current_class = name;
                        current_class_lc = name.to_lowercase();
                        is_type_decl = true;
                    } else if !line.is_empty() && !line.starts_with([' ', '\t', '#', '@']) {
                        current_class = "";
                        current_class_lc.clear();
                    }
                }
                Stub::Fusion => {
                    if let Some(h) = heading(line) {
                        current_class = h;
                        current_class_lc = h.to_lowercase();
                    }
                }
            }

            if let Some(want_class) = class_lower {
                if !current_class_lc.contains(want_class) {
                    continue;
                }
            }

            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let lower = trimmed.to_lowercase();
            let is_def = is_type_decl || trimmed.starts_with("def ");

            let matched = if is_def && tokens.len() > 1 {
                def_line_matches(tokens, &lower, &current_class_lc)
            } else {
                tokens.iter().all(|tok| lower.contains(tok))
            };
            if !matched {
                continue;
            }

            let mut hit = format!("[{label}:{current_class}:{}] {trimmed}", i + 1);
            if is_def {
                if let Some(doc) = lines
                    .get(i + 1)
                    .map(|l| l.trim())
                    .filter(|l| l.starts_with("\"\"\"") || l.starts_with("'''"))
                {
                    hit.push_str("\n  ");
                    hit.push_str(doc);
                }
                def_hits.push(hit);
            } else {
                other_hits.push(hit);
            }
        }
    }

    let total = def_hits.len() + other_hits.len();
    if total == 0 {
        return Ok(format!("No matches for \"{query}\"."));
    }

    let mut hits = def_hits;
    hits.extend(other_hits);
    hits.truncate(limit.unwrap_or(30));

    if hits.is_empty() {
        return Ok(format!("... ({total} matches; pass --limit N to view)"));
    }

    let mut out = hits.join("\n");
    if total > hits.len() {
        out.push_str(&format!(
            "\n... ({} more matches; pass --limit or --class to narrow)",
            total - hits.len()
        ));
    }
    Ok(out)
}

fn def_line_matches(tokens: &[String], def_line_lower: &str, class_lower: &str) -> bool {
    tokens
        .iter()
        .all(|tok| def_line_lower.contains(tok.as_str()) || class_lower.contains(tok.as_str()))
        && tokens
            .iter()
            .any(|tok| def_line_lower.contains(tok.as_str()))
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

fn extract_class_outline(
    text: &str,
    want_class_lower: &str,
    limit: Option<usize>,
) -> Option<String> {
    let lines: Vec<&str> = text.lines().collect();
    let (start, is_functional_td) = lines.iter().enumerate().find_map(|(idx, line)| {
        parse_toplevel_type(line)
            .filter(|(name, _)| name.to_lowercase() == want_class_lower)
            .map(|(_, is_td)| (idx, is_td))
    })?;

    let mut members = Vec::new();
    let mut in_docstring: Option<&str> = None;

    for line in &lines[start + 1..] {
        if !line.is_empty() && !line.starts_with([' ', '\t']) {
            break;
        }
        let t = line.trim();
        if t.is_empty() {
            continue;
        }
        if let Some(delim) = in_docstring {
            if t.contains(delim) {
                in_docstring = None;
            }
            continue;
        }
        if let Some((delim, rest)) = ["\"\"\"", "'''"]
            .into_iter()
            .find_map(|d| t.strip_prefix(d).map(|rest| (d, rest)))
        {
            if !rest.contains(delim) {
                in_docstring = Some(delim);
            }
            continue;
        }
        if t.starts_with('#') {
            continue;
        }

        let is_quoted = t.starts_with(['\'', '"']);
        let is_member = if is_functional_td {
            is_quoted && t.contains(':')
        } else {
            t.starts_with("def ") || (!is_quoted && t.contains(':'))
        };
        if is_member {
            members.push(format!("  {t}"));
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
    Some(out.join("\n"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn run(
        dir: &Path,
        query: &str,
        class: Option<&str>,
        filter: Option<Stub>,
        limit: Option<usize>,
    ) -> Result<String, String> {
        search(query, class, filter, limit, &sources_in(Some(dir), filter))
    }

    fn make_temp_stub_dir(pyi: &str, fusion_md: Option<&str>) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir =
            std::env::temp_dir().join(format!("serval-api-test-{}-{nanos}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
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
";

    const SAMPLE_FUSION: &str = "\
## Blur
- **Glow**: adds glow
## Color
- **Color Corrector**: adjusts color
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
    fn search_validates_stub_and_handles_limit_zero_and_fusion() {
        let dir = make_temp_stub_dir(SAMPLE_PYI, Some(SAMPLE_FUSION));

        assert!(Stub::parse_filter("bogus").is_err());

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
}
