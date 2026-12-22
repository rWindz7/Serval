use std::cmp::Ordering;
use std::fs;

use crate::api_search::find_developer_file;

const MAX_LISTED_MATCHES: usize = 10;

#[derive(Clone, Copy)]
pub enum Doc {
    Readme,
    Dctl,
    FusionRef,
}

enum Format {
    Markdown,
    Underlined,
}

impl Doc {
    pub fn parse(s: &str) -> Result<Doc, String> {
        match s {
            "readme" => Ok(Doc::Readme),
            "dctl" => Ok(Doc::Dctl),
            "fusion-ref" => Ok(Doc::FusionRef),
            _ => Err(format!(
                "Invalid --doc value: {s} (expected readme|dctl|fusion-ref)"
            )),
        }
    }

    fn rel_path(self) -> (&'static str, &'static str) {
        match self {
            Doc::Readme => ("Scripting", "README.md"),
            Doc::Dctl => ("DaVinciCTL", "README.txt"),
            Doc::FusionRef => ("Fusion", "FusionToolReference.md"),
        }
    }

    fn format(self) -> Format {
        match self {
            Doc::Dctl => Format::Underlined,
            _ => Format::Markdown,
        }
    }
}

fn read_dev_file(subdir: &str, file: &str) -> Result<String, String> {
    let path = find_developer_file(subdir, file)
        .ok_or_else(|| format!("Developer doc not found: {subdir}/{file}"))?;
    fs::read_to_string(&path).map_err(|e| format!("Cannot read {}: {e}", path.display()))
}

struct Heading<'a> {
    level: usize,
    title: &'a str,
    line: usize,
}

fn numbered_level(title: &str) -> usize {
    let number = title
        .split_once([')', '.'])
        .map_or("", |(number, _)| number);
    let all = |test: fn(char) -> bool| !number.is_empty() && number.chars().all(test);
    if all(|c| matches!(c, 'I' | 'V' | 'X')) {
        1
    } else if all(|c| c.is_ascii_digit()) {
        2
    } else {
        3
    }
}

fn headings<'a>(lines: &[&'a str], format: Format) -> Vec<Heading<'a>> {
    match format {
        Format::Markdown => {
            let mut in_fence = false;
            lines
                .iter()
                .enumerate()
                .filter_map(|(i, line)| {
                    if line.trim_start().starts_with("```") {
                        in_fence = !in_fence;
                        return None;
                    }
                    if in_fence {
                        return None;
                    }
                    let level = line.chars().take_while(|&c| c == '#').count();
                    let title = line[level..].strip_prefix(' ')?.trim();
                    (level > 0 && !title.is_empty()).then_some(Heading {
                        level,
                        title,
                        line: i,
                    })
                })
                .collect()
        }
        Format::Underlined => lines
            .windows(2)
            .enumerate()
            .filter_map(|(i, pair)| {
                let under = pair[1].trim_end();
                let title = pair[0].trim();
                (under.len() >= 3
                    && under.chars().all(|c| c == '-' || c == '=')
                    && !title.is_empty()
                    && !title.chars().all(|c| c == '-' || c == '='))
                .then_some(Heading {
                    level: numbered_level(title),
                    title,
                    line: i,
                })
            })
            .collect(),
    }
}

fn section_body(lines: &[&str], hs: &[Heading<'_>], idx: usize) -> String {
    let end = hs[idx + 1..]
        .iter()
        .find(|h| h.level <= hs[idx].level)
        .map_or(lines.len(), |h| h.line);
    lines[hs[idx].line..end].join("\n").trim_end().to_string()
}

fn title_with_parent(hs: &[Heading<'_>], idx: usize) -> String {
    let title = hs[idx].title;
    match hs[..idx].iter().rfind(|h| h.level < hs[idx].level) {
        Some(parent) => format!("{} > {title}", parent.title),
        None => title.to_string(),
    }
}

pub fn read_doc(doc: Doc, section: Option<&str>) -> Result<String, String> {
    let (subdir, file) = doc.rel_path();
    render_doc(&read_dev_file(subdir, file)?, doc.format(), section)
}

fn render_doc(text: &str, format: Format, section: Option<&str>) -> Result<String, String> {
    let lines: Vec<&str> = text.lines().collect();
    let hs = headings(&lines, format);
    let Some(want) = section else {
        let base = hs.iter().map(|h| h.level).min().unwrap_or(1);
        return Ok(hs
            .iter()
            .map(|h| format!("{}{}", "  ".repeat(h.level - base), h.title))
            .collect::<Vec<_>>()
            .join("\n"));
    };
    let mut found: Vec<usize> = (0..hs.len())
        .filter(|&i| hs[i].title == want || title_with_parent(&hs, i) == want)
        .collect();
    if found.is_empty() {
        let lower = want.to_lowercase();
        found = (0..hs.len())
            .filter(|&i| hs[i].title.to_lowercase().contains(&lower))
            .collect();
    }
    match found.as_slice() {
        [] => Err(format!("Section not found: {want}")),
        [i] => Ok(section_body(&lines, &hs, *i)),
        many => {
            let mut listed: Vec<String> = many
                .iter()
                .take(MAX_LISTED_MATCHES)
                .map(|&i| title_with_parent(&hs, i))
                .collect();
            if many.len() > listed.len() {
                listed.push(format!("... ({} more)", many.len() - listed.len()));
            }
            Err(format!(
                "Section \"{want}\" matches {} headings: {}. Pass one of them in full; if it repeats, read its parent section.",
                many.len(),
                listed.join(" | ")
            ))
        }
    }
}

fn parse_version(s: &str) -> Option<Vec<u32>> {
    s.split('.').map(|p| p.parse().ok()).collect()
}

fn cmp_version(a: &[u32], b: &[u32]) -> Ordering {
    let n = a.len().max(b.len());
    (0..n)
        .map(|i| a.get(i).unwrap_or(&0).cmp(b.get(i).unwrap_or(&0)))
        .find(|o| o.is_ne())
        .unwrap_or(Ordering::Equal)
}

pub fn read_changelog(since: Option<&str>) -> Result<String, String> {
    render_changelog(&read_dev_file("Scripting", "CHANGELOG.md")?, since)
}

fn render_changelog(text: &str, since: Option<&str>) -> Result<String, String> {
    let floor = since
        .map(|s| parse_version(s).ok_or_else(|| format!("Invalid --since version: {s}")))
        .transpose()?;
    let lines: Vec<&str> = text.lines().collect();
    let hs = headings(&lines, Format::Markdown);
    let mut sections: Vec<(Vec<u32>, String)> = (0..hs.len())
        .filter(|&i| hs[i].level == 2)
        .filter_map(|i| {
            let version = parse_version(hs[i].title)?;
            floor
                .as_ref()
                .map_or(true, |f| cmp_version(&version, f).is_ge())
                .then(|| (version, section_body(&lines, &hs, i)))
        })
        .collect();
    if sections.is_empty() {
        return Err(match since {
            Some(s) => format!("No changelog entries at or after {s}"),
            None => "No version sections found in CHANGELOG.md".into(),
        });
    }
    sections.sort_by(|a, b| cmp_version(&b.0, &a.0));
    Ok(sections
        .into_iter()
        .map(|(_, body)| body)
        .collect::<Vec<_>>()
        .join("\n\n"))
}

#[cfg(test)]
mod tests {
    use super::*;

    const MD: &str = "\
# Guide
Intro text.
## Setup
Setup body.
```sh
# not a heading
```
### Paths
Paths body.
## Usage
Usage body.
## Usage notes
Notes body.
";

    const TXT: &str = "\
A) First part:
--------------
First body.

B) Second part:
---------------
Second body.
";

    const CHANGELOG: &str = "\
# Fixture changelog

## 3.1
- third point one
## 3.0.2
- three oh two
## 2.9
- two nine
";

    #[test]
    fn markdown_outline_skips_fenced_code() {
        let out = render_doc(MD, Format::Markdown, None).unwrap();
        assert_eq!(out, "Guide\n  Setup\n    Paths\n  Usage\n  Usage notes");
    }

    #[test]
    fn section_prefers_exact_then_unique_substring_then_lists_candidates() {
        let setup = render_doc(MD, Format::Markdown, Some("Setup")).unwrap();
        assert!(setup.starts_with("## Setup"), "{setup}");
        assert!(setup.contains("Paths body."), "{setup}");
        assert!(!setup.contains("Usage"), "{setup}");

        let usage = render_doc(MD, Format::Markdown, Some("Usage")).unwrap();
        assert_eq!(usage, "## Usage\nUsage body.");

        let listed = render_doc(MD, Format::Markdown, Some("Guide > Usage")).unwrap();
        assert_eq!(listed, usage);

        let paths = render_doc(MD, Format::Markdown, Some("path")).unwrap();
        assert_eq!(paths, "### Paths\nPaths body.");

        let err = render_doc(MD, Format::Markdown, Some("usa")).unwrap_err();
        assert!(err.contains("Guide > Usage | Guide > Usage notes"), "{err}");
        assert!(render_doc(MD, Format::Markdown, Some("nope")).is_err());
    }

    #[test]
    fn underlined_text_headings() {
        assert_eq!(
            render_doc(TXT, Format::Underlined, None).unwrap(),
            "A) First part:\nB) Second part:"
        );
        let first = render_doc(TXT, Format::Underlined, Some("first")).unwrap();
        assert_eq!(first, "A) First part:\n--------------\nFirst body.");
    }

    #[test]
    fn underlined_text_headings_nest_by_numbering() {
        let txt = "\
II) Types:
----------
Encryption:
-----------
IV) ACES DCTL:
==============
Intro.
1. Adding a File:
-----------------
Adding body.
2. Using (a) File
-----------------
i) Not a part:
--------------
";
        assert_eq!(
            render_doc(txt, Format::Underlined, None).unwrap(),
            "II) Types:\n    Encryption:\nIV) ACES DCTL:\n  1. Adding a File:\n  2. Using (a) File\n    i) Not a part:"
        );
        let aces = render_doc(txt, Format::Underlined, Some("IV) ACES DCTL:")).unwrap();
        assert!(aces.contains("Adding body."), "{aces}");
    }

    #[test]
    fn repeated_section_title_is_ambiguous_and_names_its_parents() {
        let md: String = (1..=12)
            .map(|n| format!("## Tool {n}\n### Tips\nTip {n}.\n"))
            .collect();
        let read = |section| render_doc(&md, Format::Markdown, Some(section));

        for section in ["Tips", "tips"] {
            let err = read(section).unwrap_err();
            assert!(
                err.contains("matches 12 headings: Tool 1 > Tips | Tool 2 > Tips |"),
                "{err}"
            );
            assert!(
                err.contains("Tool 10 > Tips") && !err.contains("Tool 11"),
                "{err}"
            );
            assert!(err.contains("2 more") && err.contains("parent"), "{err}");
        }
        assert!(read("Tool 12").unwrap().ends_with("### Tips\nTip 12."));
    }

    #[test]
    fn changelog_filters_by_version_newest_first() {
        let all = render_changelog(CHANGELOG, None).unwrap();
        assert!(all.starts_with("## 3.1"), "{all}");
        assert!(all.contains("## 2.9"), "{all}");
        let recent = render_changelog(CHANGELOG, Some("3.0")).unwrap();
        assert!(
            recent.contains("## 3.0.2") && !recent.contains("2.9"),
            "{recent}"
        );
        assert!(render_changelog(CHANGELOG, Some("4")).is_err());
        assert!(render_changelog(CHANGELOG, Some("x.y")).is_err());
        let reordered = render_changelog("## 1.0\na\n## 1.2\nb\n", None).unwrap();
        assert!(reordered.starts_with("## 1.2"), "{reordered}");
    }
}
