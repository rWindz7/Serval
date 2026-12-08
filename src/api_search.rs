use std::fs;
use std::path::{Path, PathBuf};

fn default_stub_paths() -> Vec<(&'static str, PathBuf)> {
    let mut paths: Vec<(&'static str, PathBuf)> = vec![
        (
            "resolve",
            PathBuf::from("/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/DaVinciResolveScript.pyi"),
        ),
        (
            "resolve",
            PathBuf::from("/opt/resolve/Developer/Scripting/DaVinciResolveScript.pyi"),
        ),
        (
            "fusion",
            PathBuf::from("/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Fusion/FusionTools.md"),
        ),
        (
            "fusion",
            PathBuf::from("/opt/resolve/Developer/Fusion/FusionTools.md"),
        ),
    ];
    if cfg!(target_os = "windows") {
        let prog_data = std::env::var("PROGRAMDATA").unwrap_or_else(|_| r"C:\ProgramData".into());
        let dev = PathBuf::from(prog_data)
            .join("Blackmagic Design")
            .join("DaVinci Resolve")
            .join("Support")
            .join("Developer");
        paths.insert(0, ("resolve", dev.join("Scripting").join("DaVinciResolveScript.pyi")));
        paths.insert(1, ("fusion", dev.join("Fusion").join("FusionTools.md")));
    }
    paths
}

pub fn resolve_api_dir_from_env() -> Option<PathBuf> {
    std::env::var("SERVAL_API_DIR")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
}

pub fn search_api(
    query: &str,
    class_filter: Option<&str>,
    stub_filter: &str,
    limit: Option<usize>,
) -> Result<String, String> {
    let custom_dir = resolve_api_dir_from_env();
    search_api_with_dir(query, class_filter, stub_filter, limit, custom_dir.as_deref())
}

fn search_api_with_dir(
    query: &str,
    class_filter: Option<&str>,
    stub_filter: &str,
    limit: Option<usize>,
    custom_dir: Option<&Path>,
) -> Result<String, String> {
    if !matches!(stub_filter, "all" | "resolve" | "fusion") {
        return Err(format!(
            "Invalid --stub value: {stub_filter} (expected resolve|fusion|all)"
        ));
    }

    let mut sources: Vec<(&str, PathBuf)> = Vec::new();

    if let Some(dir) = custom_dir {
        let p = dir.join("DaVinciResolveScript.pyi");
        if p.exists() && (stub_filter == "all" || stub_filter == "resolve") {
            sources.push(("resolve", p));
        }
        let f = dir.join("FusionTools.md");
        if f.exists() && (stub_filter == "all" || stub_filter == "fusion") {
            sources.push(("fusion", f));
        }
    } else {
        for (name, path) in default_stub_paths() {
            if (stub_filter == "all" || stub_filter == name) && path.exists() {
                sources.push((name, path));
            }
        }
    }

    if sources.is_empty() {
        return Err(
            "No DaVinci Resolve API stub files found (checked Developer/Scripting/DaVinciResolveScript.pyi)."
                .into(),
        );
    }

    let tokens: Vec<String> = query
        .split_whitespace()
        .map(|t| t.to_lowercase())
        .filter(|t| !t.is_empty())
        .collect();
    let class_lower = class_filter.map(|c| c.to_lowercase());

    // Exact class dump when query is empty and --class is specified.
    if tokens.is_empty() {
        if let Some(want_class) = &class_lower {
            for (src_name, path) in &sources {
                if *src_name != "resolve" {
                    continue;
                }
                let text = fs::read_to_string(path).map_err(|e| e.to_string())?;
                if let Some(block) = extract_class_outline(&text, want_class, limit) {
                    return Ok(format!("[{src_name}] class outline:\n{block}"));
                }
            }
            return Err(format!("Class not found: {}", class_filter.unwrap_or("")));
        }

        // If only fusion stub is requested, list markdown section headings.
        if stub_filter == "fusion" {
            let mut sections = Vec::new();
            for (src_name, path) in &sources {
                if *src_name != "fusion" {
                    continue;
                }
                let text = fs::read_to_string(path).map_err(|e| e.to_string())?;
                for line in text.lines() {
                    if let Some(rest) = line.strip_prefix('#') {
                        let heading = rest.trim_start_matches(['#', ' ']).trim();
                        if !heading.is_empty() {
                            sections.push(heading.to_string());
                        }
                    }
                }
            }
            let total = sections.len();
            if let Some(max_n) = limit {
                sections.truncate(max_n);
            }
            if total > sections.len() {
                return Ok(format!(
                    "Sections ({total}): {}\n... ({} more sections; pass --limit to view more)",
                    sections.join(", "),
                    total - sections.len()
                ));
            }
            return Ok(format!("Sections ({total}): {}", sections.join(", ")));
        }

        // List all top-level classes and TypedDict declarations in resolve stub.
        let mut classes = Vec::new();
        for (src_name, path) in &sources {
            if *src_name != "resolve" {
                continue;
            }
            let text = fs::read_to_string(path).map_err(|e| e.to_string())?;
            for line in text.lines() {
                if let Some((cname, _)) = parse_toplevel_type_name(line) {
                    classes.push(cname.to_string());
                }
            }
        }
        let total = classes.len();
        if let Some(max_n) = limit {
            classes.truncate(max_n);
        }
        if total > classes.len() {
            return Ok(format!(
                "Classes ({total}): {}\n... ({} more classes; pass --limit to view more)",
                classes.join(", "),
                total - classes.len()
            ));
        }
        return Ok(format!("Classes ({total}): {}", classes.join(", ")));
    }

    let mut def_hits: Vec<String> = Vec::new();
    let mut other_hits: Vec<String> = Vec::new();

    for (src_name, path) in &sources {
        let text = fs::read_to_string(path).map_err(|e| e.to_string())?;
        let lines: Vec<&str> = text.lines().collect();
        let mut current_class = String::new();

        for (i, line) in lines.iter().enumerate() {
            if *src_name == "resolve" {
                if let Some((cname, _)) = parse_toplevel_type_name(line) {
                    current_class = cname.to_string();
                } else if !line.is_empty()
                    && !line.starts_with([' ', '\t'])
                    && !line.starts_with('#')
                    && !line.starts_with('@')
                {
                    current_class.clear();
                }
            } else if *src_name == "fusion" {
                if let Some(rest) = line.strip_prefix('#') {
                    current_class = rest.trim_start_matches(['#', ' ']).trim().to_string();
                }
            }

            if let Some(want_class) = &class_lower {
                if !current_class.to_lowercase().contains(want_class) {
                    continue;
                }
            }

            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let lower = trimmed.to_lowercase();
            let is_def = trimmed.starts_with("def ")
                || (*src_name == "resolve" && parse_toplevel_type_name(line).is_some());
            let class_lc = current_class.to_lowercase();

            // Multi-token queries can span class name + def line, but must match at least one token on the def line.
            let matched = if is_def && tokens.len() > 1 {
                tokens.iter().all(|tok| lower.contains(tok) || class_lc.contains(tok))
                    && tokens.iter().any(|tok| lower.contains(tok))
            } else {
                tokens.iter().all(|tok| lower.contains(tok))
            };
            if !matched {
                continue;
            }

            if is_def {
                let doc = lines
                    .get(i + 1)
                    .map(|l| l.trim())
                    .filter(|l| l.starts_with("\"\"\"") || l.starts_with("'''"))
                    .unwrap_or("");
                let snippet = if doc.is_empty() {
                    format!("[{src_name}:{current_class}:{}] {trimmed}", i + 1)
                } else {
                    format!("[{src_name}:{current_class}:{}] {trimmed}\n  {doc}", i + 1)
                };
                def_hits.push(snippet);
            } else {
                other_hits.push(format!("[{src_name}:{current_class}:{}] {trimmed}", i + 1));
            }
        }
    }

    let total = def_hits.len() + other_hits.len();
    if total == 0 {
        return Ok(format!("No matches for \"{query}\"."));
    }

    let effective_limit = limit.unwrap_or(30);
    let mut hits = def_hits;
    hits.extend(other_hits);
    hits.truncate(effective_limit);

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

/// Parses a top-level Python `class Name...:` or functional `Name = TypedDict(...)` declaration.
/// Returns `(name, is_functional_typeddict)`.
fn parse_toplevel_type_name(line: &str) -> Option<(&str, bool)> {
    if line.is_empty() || line.starts_with([' ', '\t']) {
        return None;
    }
    if let Some(rest) = line.strip_prefix("class ") {
        let name = rest.split(['(', ':']).next().unwrap_or(rest).trim();
        if !name.is_empty() && is_ident(name) {
            return Some((name, false));
        }
        return None;
    }
    if let Some((lhs, rhs)) = line.split_once('=') {
        let name = lhs.trim();
        let rhs = rhs.trim_start();
        if is_ident(name) && rhs.starts_with("TypedDict(") {
            return Some((name, true));
        }
    }
    None
}

fn is_ident(s: &str) -> bool {
    let mut chars = s.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    (first.is_ascii_alphabetic() || first == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

fn extract_class_outline(text: &str, want_class_lower: &str, limit: Option<usize>) -> Option<String> {
    let lines: Vec<&str> = text.lines().collect();
    let (start, is_functional_td) = lines.iter().enumerate().find_map(|(idx, line)| {
        parse_toplevel_type_name(line).and_then(|(name, is_td)| {
            if name.to_lowercase() == want_class_lower {
                Some((idx, is_td))
            } else {
                None
            }
        })
    })?;

    let mut members = Vec::new();
    let mut in_docstring: Option<&str> = None;

    for line in &lines[start + 1..] {
        // Stop at any non-empty unindented line (next class, TypedDict, assignment, closing `})`, etc.)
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
        if let Some(rest) = t.strip_prefix("\"\"\"") {
            if !rest.contains("\"\"\"") {
                in_docstring = Some("\"\"\"");
            }
            continue;
        }
        if let Some(rest) = t.strip_prefix("'''") {
            if !rest.contains("'''") {
                in_docstring = Some("'''");
            }
            continue;
        }
        if t.starts_with('#') {
            continue;
        }

        if is_functional_td {
            if (t.starts_with('\'') || t.starts_with('"')) && t.contains(':') {
                members.push(format!("  {t}"));
            }
        } else if t.starts_with("def ")
            || (!t.starts_with('"') && !t.starts_with('\'') && t.contains(':'))
        {
            members.push(format!("  {t}"));
        }
    }

    let total = members.len();
    let shown = match limit {
        Some(n) => total.min(n),
        None => total,
    };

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

    fn make_temp_stub_dir(pyi: &str, fusion_md: Option<&str>) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "serval-api-test-{}-{nanos}",
            std::process::id()
        ));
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
        assert!(!cdl.contains("Alpha mode"), "bleed into ClipProperties: {cdl}");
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

        let bad_stub = search_api_with_dir("GetStart", None, "bogus", None, Some(&dir));
        assert!(bad_stub.is_err());

        let lim0 = search_api_with_dir("GetStart", None, "resolve", Some(0), Some(&dir)).unwrap();
        assert!(!lim0.contains("No matches"), "limit 0 lied: {lim0}");
        assert!(lim0.contains("matches; pass --limit"), "{lim0}");

        let fusion_list = search_api_with_dir("", None, "fusion", None, Some(&dir)).unwrap();
        assert!(fusion_list.contains("Sections (2): Blur, Color"), "{fusion_list}");

        let classes_list = search_api_with_dir("", None, "resolve", None, Some(&dir)).unwrap();
        assert!(classes_list.contains("ClipProperties"), "{classes_list}");
        assert!(classes_list.contains("CDL"), "{classes_list}");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn multi_token_query_requires_def_line_match_and_ignores_pyi_comments() {
        let dir = make_temp_stub_dir(SAMPLE_PYI, None);

        // "timeline item" matches class name TimelineItem, but NONE of GetStart/SetStart/GetEnd/ExportFrame contain "timeline" or "item"!
        let res = search_api_with_dir("timeline item", None, "resolve", None, Some(&dir)).unwrap();
        assert!(res.contains("class TimelineItem:"), "{res}");
        assert!(!res.contains("def GetStart"), "false-positive def hit: {res}");
        assert!(!res.contains("def ExportFrame"), "false-positive def hit: {res}");

        // "timeline exportframe" spans class TimelineItem + def ExportFrame -> should match ExportFrame!
        let res2 = search_api_with_dir("timeline exportframe", None, "resolve", None, Some(&dir)).unwrap();
        assert!(res2.contains("def ExportFrame"), "{res2}");
        assert!(!res2.contains("def GetStart"), "{res2}");

        // Top-level `#` comment in .pyi must NOT corrupt current_class
        let res3 = search_api_with_dir("NodeIndex", Some("CDL"), "resolve", None, Some(&dir)).unwrap();
        assert!(res3.contains("[resolve:CDL:"), "{res3}");

        let _ = fs::remove_dir_all(&dir);
    }
}
