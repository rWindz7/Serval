use std::cmp::Ordering;
use std::fs;
use std::path::PathBuf;

use crate::api_search::developer_dirs;
use crate::config::env_nonempty;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Doc {
    Readme,
    Dctl,
    FusionRef,
    Changelog,
}

#[derive(Clone, Copy, PartialEq, Eq)]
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
            Doc::Changelog => ("Scripting", "CHANGELOG.md"),
        }
    }

    fn format(self) -> Format {
        match self {
            Doc::Dctl => Format::Underlined,
            _ => Format::Markdown,
        }
    }

    fn read(self) -> Result<String, String> {
        let (subdir, file) = self.rel_path();
        let candidates: Vec<PathBuf> = match env_nonempty("SERVAL_API_DIR") {
            Some(dir) => vec![PathBuf::from(dir).join(file)],
            None => developer_dirs()
                .into_iter()
                .map(|d| d.join(subdir).join(file))
                .collect(),
        };
        let path = candidates
            .iter()
            .find(|p| p.exists())
            .ok_or_else(|| format!("Developer doc not found: {subdir}/{file}"))?;
        fs::read_to_string(path).map_err(|e| format!("Cannot read {}: {e}", path.display()))
    }
}

struct Heading {
    level: usize,
    title: String,
    line: usize,
}

fn headings(lines: &[&str], format: Format) -> Vec<Heading> {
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
                    (level > 0 && !title.is_empty()).then(|| Heading {
                        level,
                        title: title.to_string(),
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
                .then(|| Heading {
                    level: 1,
                    title: title.to_string(),
                    line: i,
                })
            })
            .collect(),
    }
}

fn section_end(hs: &[Heading], idx: usize, total_lines: usize) -> usize {
    hs[idx + 1..]
        .iter()
        .find(|h| h.level <= hs[idx].level)
        .map_or(total_lines, |h| h.line)
}

pub fn read_doc(doc: Doc, section: Option<&str>) -> Result<String, String> {
    render_doc(&doc.read()?, doc.format(), section)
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
    let idx = match hs.iter().position(|h| h.title == want) {
        Some(i) => i,
        None => {
            let lower = want.to_lowercase();
            let found: Vec<usize> = (0..hs.len())
                .filter(|&i| hs[i].title.to_lowercase().contains(&lower))
                .collect();
            match found.as_slice() {
                [] => return Err(format!("Section not found: {want}")),
                [i] => *i,
                many => {
                    let names: Vec<&str> = many.iter().map(|&i| hs[i].title.as_str()).collect();
                    return Err(format!(
                        "Section \"{want}\" matches {} headings: {}",
                        names.len(),
                        names.join(" | ")
                    ));
                }
            }
        }
    };
    let end = section_end(&hs, idx, lines.len());
    Ok(lines[hs[idx].line..end].join("\n").trim_end().to_string())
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
    render_changelog(&Doc::Changelog.read()?, since)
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
            let version = parse_version(&hs[i].title)?;
            let end = section_end(&hs, i, lines.len());
            Some((
                version,
                lines[hs[i].line..end].join("\n").trim_end().to_string(),
            ))
        })
        .filter(|(v, _)| floor.as_ref().map_or(true, |f| cmp_version(v, f).is_ge()))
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

        let paths = render_doc(MD, Format::Markdown, Some("path")).unwrap();
        assert_eq!(paths, "### Paths\nPaths body.");

        let err = render_doc(MD, Format::Markdown, Some("usa")).unwrap_err();
        assert!(err.contains("Usage | Usage notes"), "{err}");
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
