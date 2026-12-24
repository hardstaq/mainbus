//! The resolver's answer (scripts/mainbus_locate.py locate --sh): its
//! fields and the variables the run exports for what it starts. The
//! resolver stays Python; this reads the shell words it prints.

use std::collections::HashMap;

/// One `locate --sh`: `locate_<field>=<word>` lines, then one `export
/// A=<word> B=<word>` line.
#[derive(Debug, Default)]
pub struct Located {
    fields: HashMap<String, String>,
    pub exports: Vec<(String, String)>,
}

impl Located {
    /// A field, empty when the resolver gave none.
    pub fn get(&self, field: &str) -> &str {
        self.fields.get(field).map_or("", String::as_str)
    }
}

/// The words of one line as a POSIX shell splits them, for what
/// Python's shlex.quote writes: bare words, '...' and the '"'"' it puts
/// for a quote inside one.
pub fn words(line: &str) -> Result<Vec<String>, String> {
    let mut out = Vec::new();
    let mut word: Option<String> = None;
    let mut chars = line.chars();
    while let Some(c) = chars.next() {
        match c {
            ' ' | '\t' => {
                if let Some(w) = word.take() {
                    out.push(w);
                }
            }
            '\'' => {
                let w = word.get_or_insert_with(String::new);
                loop {
                    match chars.next() {
                        Some('\'') => break,
                        Some(c) => w.push(c),
                        None => return Err(format!("an unclosed ' in {line:?}")),
                    }
                }
            }
            '"' => {
                let w = word.get_or_insert_with(String::new);
                loop {
                    match chars.next() {
                        Some('"') => break,
                        Some('\\') => match chars.next() {
                            Some(c @ ('"' | '\\' | '$' | '`')) => w.push(c),
                            Some(c) => {
                                w.push('\\');
                                w.push(c);
                            }
                            None => return Err(format!("an unclosed \" in {line:?}")),
                        },
                        Some(c) => w.push(c),
                        None => return Err(format!("an unclosed \" in {line:?}")),
                    }
                }
            }
            '\\' => {
                let w = word.get_or_insert_with(String::new);
                if let Some(c) = chars.next() {
                    w.push(c);
                }
            }
            c => word.get_or_insert_with(String::new).push(c),
        }
    }
    out.extend(word);
    Ok(out)
}

pub fn parse(text: &str) -> Result<Located, String> {
    let mut loc = Located::default();
    for line in text.lines().filter(|l| !l.trim().is_empty()) {
        let ws = words(line)?;
        let (exported, assignments) = match ws.split_first() {
            Some((first, rest)) if first == "export" => (true, rest),
            _ => (false, &ws[..]),
        };
        for a in assignments {
            let (k, v) = a.split_once('=').ok_or_else(|| format!("not an assignment: {a:?}"))?;
            if exported {
                loc.exports.push((k.to_string(), v.to_string()));
            } else if let Some(field) = k.strip_prefix("locate_") {
                loc.fields.insert(field.to_string(), v.to_string());
            } else {
                return Err(format!("not a locate_ field: {a:?}"));
            }
        }
    }
    if loc.get("name").is_empty() {
        return Err("the resolver named no environment".to_string());
    }
    Ok(loc)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shell_words() {
        assert_eq!(words("a 'b c' d").unwrap(), ["a", "b c", "d"]);
        assert_eq!(words("x='it'\"'\"'s'").unwrap(), ["x=it's"]);
        assert_eq!(words("x=''").unwrap(), ["x="]);
        assert_eq!(words("x=\"a\\\"b\"").unwrap(), ["x=a\"b"]);
        assert!(words("x='open").is_err());
    }

    #[test]
    fn located() {
        let loc = parse(
            "locate_name=lab\nlocate_domain=''\nlocate_env_dir='/tmp/a b/environments/lab'\n\
             export MAINBUS_ENV=lab MAINBUS_ENV_DIR='/tmp/a b/environments/lab'\n",
        )
        .unwrap();
        assert_eq!(loc.get("name"), "lab");
        assert_eq!(loc.get("domain"), "");
        assert_eq!(loc.get("missing"), "");
        assert_eq!(loc.get("env_dir"), "/tmp/a b/environments/lab");
        assert_eq!(
            loc.exports,
            [
                ("MAINBUS_ENV".to_string(), "lab".to_string()),
                ("MAINBUS_ENV_DIR".to_string(), "/tmp/a b/environments/lab".to_string())
            ]
        );
        assert!(parse("locate_domain=x\n").is_err());
        assert!(parse("name=x\n").is_err());
    }
}
