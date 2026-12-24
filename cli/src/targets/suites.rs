//! tests/suites.toml: the suites of `mainbus test`, in their order. TOML,
//! of which this reads a small subset and nothing else: comments, one table
//! per suite (`[name]`), and in it `seconds` (an integer), `what` and
//! `paths` (basic strings) and `run` (an array of basic strings, one per
//! line). Anything else is refused with its line, never skipped.

use std::path::Path;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Suite {
    pub name: String,
    pub seconds: u32,
    pub what: String,
    pub paths: String,
    pub run: Vec<String>,
}

pub const FILE: &str = "tests/suites.toml";

pub fn load(root: &Path) -> Result<Vec<Suite>, String> {
    let path = root.join(FILE);
    let text = std::fs::read_to_string(&path).map_err(|e| format!("{}: {e}", path.display()))?;
    parse(&text).map_err(|e| format!("{}: {e}", path.display()))
}

fn err(line: usize, msg: impl std::fmt::Display) -> String {
    format!("line {line}: {msg}")
}

/// A basic string, "...", with \" and \\ escapes, and what follows it.
fn string(line: usize, s: &str) -> Result<(String, &str), String> {
    let body = s.strip_prefix('"').ok_or_else(|| err(line, "a value is a string in double quotes"))?;
    let mut out = String::new();
    let mut chars = body.char_indices();
    while let Some((i, c)) = chars.next() {
        match c {
            '"' => return Ok((out, &body[i + 1..])),
            '\\' => match chars.next() {
                Some((_, '"')) => out.push('"'),
                Some((_, '\\')) => out.push('\\'),
                _ => return Err(err(line, "only \\\" and \\\\ are escapes here")),
            },
            c => out.push(c),
        }
    }
    Err(err(line, "unterminated string"))
}

/// What may follow a value: nothing but a comment.
fn end(line: usize, rest: &str) -> Result<(), String> {
    let rest = rest.trim();
    if rest.is_empty() || rest.starts_with('#') { Ok(()) } else { Err(err(line, format!("unexpected {rest:?}"))) }
}

pub fn parse(text: &str) -> Result<Vec<Suite>, String> {
    let mut suites: Vec<Suite> = Vec::new();
    let mut lines = text.lines().enumerate().map(|(i, l)| (i + 1, l));
    let mut seen: Vec<(String, usize)> = Vec::new();
    let check_done = |s: &Suite, keys: &[(String, usize)]| -> Result<(), String> {
        for k in ["seconds", "what", "paths", "run"] {
            if !keys.iter().any(|(name, _)| name == k) {
                return Err(format!("suite {} has no {k}", s.name));
            }
        }
        Ok(())
    };
    while let Some((n, raw)) = lines.next() {
        let l = raw.trim();
        if l.is_empty() || l.starts_with('#') {
            continue;
        }
        if let Some(head) = l.strip_prefix('[') {
            let (name, rest) = head.split_once(']').ok_or_else(|| err(n, "a table header is [name]"))?;
            end(n, rest)?;
            if name.is_empty() || !name.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_') {
                return Err(err(n, format!("a suite is named [a-z0-9_]+, not {name:?}")));
            }
            if suites.iter().any(|s| s.name == name) {
                return Err(err(n, format!("suite {name} twice")));
            }
            if let Some(last) = suites.last() {
                check_done(last, &seen)?;
            }
            seen.clear();
            suites.push(Suite {
                name: name.to_string(),
                seconds: 0,
                what: String::new(),
                paths: String::new(),
                run: Vec::new(),
            });
            continue;
        }
        let Some(suite) = suites.last_mut() else {
            return Err(err(n, "a key before the first [suite]"));
        };
        let (key, value) = l.split_once('=').ok_or_else(|| err(n, "expected key = value"))?;
        let (key, value) = (key.trim(), value.trim_start());
        if seen.iter().any(|(k, _)| k == key) {
            return Err(err(n, format!("{key} twice in suite {}", suite.name)));
        }
        seen.push((key.to_string(), n));
        match key {
            "seconds" => {
                let digits: String = value.chars().take_while(char::is_ascii_digit).collect();
                end(n, &value[digits.len()..])?;
                suite.seconds = digits.parse().map_err(|_| err(n, "seconds is a whole number"))?;
            }
            "what" | "paths" => {
                let (s, rest) = string(n, value)?;
                end(n, rest)?;
                if key == "what" {
                    suite.what = s;
                } else {
                    suite.paths = s;
                }
            }
            "run" => {
                let rest = value.strip_prefix('[').ok_or_else(|| err(n, "run is an array, one string per line"))?;
                end(n, rest)?;
                loop {
                    let Some((m, item)) = lines.next() else { return Err(err(n, "run has no closing ]")) };
                    let item = item.trim();
                    if item.is_empty() || item.starts_with('#') {
                        continue;
                    }
                    if let Some(rest) = item.strip_prefix(']') {
                        end(m, rest)?;
                        break;
                    }
                    let (s, rest) = string(m, item)?;
                    end(m, rest.trim_start().strip_prefix(',').unwrap_or(rest))?;
                    suite.run.push(s);
                }
                if suite.run.is_empty() {
                    return Err(err(n, format!("suite {} runs nothing", suite.name)));
                }
            }
            other => return Err(err(n, format!("unknown key {other} (seconds, what, paths, run)"))),
        }
    }
    if let Some(last) = suites.last() {
        check_done(last, &seen)?;
    }
    if suites.is_empty() {
        return Err("no suite".to_string());
    }
    Ok(suites)
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE: &str = r#"# a comment
[render]
seconds = 100 # rough
what = "every \"template\""
paths = "ansible/ docs/"
run = [
  "rm -rf tests/render/out",
  # a comment
  "uv run python x.py",
]

[bin]
seconds = 2
what = "bin"
paths = "bin/"
run = [
  "true"
]
"#;

    #[test]
    fn reads_the_suites_in_order() {
        let s = parse(SAMPLE).unwrap();
        assert_eq!(s.len(), 2);
        assert_eq!(s[0].name, "render");
        assert_eq!(s[0].seconds, 100);
        assert_eq!(s[0].what, "every \"template\"");
        assert_eq!(s[0].run, ["rm -rf tests/render/out", "uv run python x.py"]);
        assert_eq!(s[1].run, ["true"]);
    }

    #[test]
    fn refuses_what_it_does_not_read() {
        for (bad, want) in [
            (SAMPLE.replace("seconds = 2", "seconds = two"), "line 13"),
            (SAMPLE.replace("seconds = 2\n", ""), "suite bin has no seconds"),
            (SAMPLE.replace("[bin]", "[render]"), "suite render twice"),
            (SAMPLE.replace("[bin]", "[Bin]"), "a suite is named"),
            (SAMPLE.replace("what = \"bin\"", "what = 'bin'"), "double quotes"),
            (SAMPLE.replace("what = \"bin\"", "what = \"bin\"\nwhy = \"x\""), "unknown key why"),
            (SAMPLE.replace("  \"true\"\n]", "  \"true\"\n"), "no closing ]"),
            (SAMPLE.replace("\"true\"", "\"a\\nb\""), "escapes"),
            (format!("seconds = 1\n{SAMPLE}"), "before the first"),
        ] {
            let e = parse(&bad).unwrap_err();
            assert!(e.contains(want), "{want}: {e}");
        }
    }

    #[test]
    fn the_repository_s_file_reads() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        let s = load(root).unwrap();
        assert!(s.len() > 20 && s.iter().any(|x| x.name == "render"));
    }
}
