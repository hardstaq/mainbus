//! Command-line flags as Go's flag package reads them, so the CronJob's
//! arguments, the help text and the exit codes stay what they were:
//! `-name value`, `-name=value`, `--name=value`, a boolean alone (`-dry-run`)
//! or with `=true`/`=false`; parsing stops at the first argument that is not
//! a flag, or after `--`. `-h` and `-help` print the usage and exit 0, an
//! unknown or broken flag prints the error and the usage and exits 2.

use std::collections::BTreeMap;

#[derive(Clone, Debug, PartialEq)]
pub enum Value {
    Str(String),
    Int(i64),
    Bool(bool),
}

struct Flag {
    usage: &'static str,
    default: Value,
}

/// The flags of one program, by name.
pub struct FlagSet {
    program: String,
    flags: BTreeMap<&'static str, Flag>,
}

/// Why parsing stopped: help asked for (exit 0) or a bad argument (exit 2).
/// Both carry the text to print on stderr.
#[derive(Debug, PartialEq)]
pub enum Stop {
    Help(String),
    Error(String),
}

impl FlagSet {
    pub fn new(program: &str) -> Self {
        FlagSet { program: program.to_string(), flags: BTreeMap::new() }
    }

    pub fn string(&mut self, name: &'static str, default: &str, usage: &'static str) {
        self.flags.insert(name, Flag { usage, default: Value::Str(default.to_string()) });
    }

    pub fn int(&mut self, name: &'static str, default: i64, usage: &'static str) {
        self.flags.insert(name, Flag { usage, default: Value::Int(default) });
    }

    pub fn bool(&mut self, name: &'static str, default: bool, usage: &'static str) {
        self.flags.insert(name, Flag { usage, default: Value::Bool(default) });
    }

    /// Go's PrintDefaults, after "Usage of <program>:".
    pub fn usage(&self) -> String {
        let mut out = format!("Usage of {}:\n", self.program);
        for (name, f) in &self.flags {
            let mut line = format!("  -{name}");
            match f.default {
                Value::Str(_) => line.push_str(" string"),
                Value::Int(_) => line.push_str(" int"),
                Value::Bool(_) => {}
            }
            // Go puts a one-letter flag's usage on the same line.
            line.push_str(if line.len() <= 4 { "\t" } else { "\n    \t" });
            line.push_str(&f.usage.replace('\n', "\n    \t"));
            match &f.default {
                Value::Str(s) if !s.is_empty() => line.push_str(&format!(" (default {s:?})")),
                Value::Int(i) if *i != 0 => line.push_str(&format!(" (default {i})")),
                Value::Bool(true) => line.push_str(" (default true)"),
                _ => {}
            }
            out.push_str(&line);
            out.push('\n');
        }
        out
    }

    /// The value of every flag, its default unless an argument set it.
    pub fn parse(&self, args: &[String]) -> Result<BTreeMap<&'static str, Value>, Stop> {
        let mut values: BTreeMap<&'static str, Value> =
            self.flags.iter().map(|(k, f)| (*k, f.default.clone())).collect();
        let fail = |msg: String| Stop::Error(format!("{msg}\n{}", self.usage()));
        let mut i = 0;
        while i < args.len() {
            let s = &args[i];
            if s.len() < 2 || !s.starts_with('-') {
                break;
            }
            let mut name = &s[1..];
            if let Some(rest) = name.strip_prefix('-') {
                if rest.is_empty() {
                    break;
                }
                name = rest;
            }
            if name.is_empty() || name.starts_with('-') || name.starts_with('=') {
                return Err(fail(format!("bad flag syntax: {s}")));
            }
            i += 1;
            let (name, inline) = match name.split_once('=') {
                Some((n, v)) => (n, Some(v.to_string())),
                None => (name, None),
            };
            let Some((&key, flag)) = self.flags.get_key_value(name) else {
                if name == "help" || name == "h" {
                    return Err(Stop::Help(self.usage()));
                }
                return Err(fail(format!("flag provided but not defined: -{name}")));
            };
            let value = match (&flag.default, inline) {
                (Value::Bool(_), None) => Value::Bool(true),
                (Value::Bool(_), Some(v)) => match parse_bool(&v) {
                    Some(b) => Value::Bool(b),
                    None => return Err(fail(format!("invalid boolean value {v:?} for -{name}: parse error"))),
                },
                (other, inline) => {
                    let v = match inline {
                        Some(v) => v,
                        None if i < args.len() => {
                            i += 1;
                            args[i - 1].clone()
                        }
                        None => return Err(fail(format!("flag needs an argument: -{name}"))),
                    };
                    match other {
                        Value::Int(_) => match parse_int(&v) {
                            Some(n) => Value::Int(n),
                            None => {
                                return Err(fail(format!("invalid value {v:?} for flag -{name}: parse error")));
                            }
                        },
                        _ => Value::Str(v),
                    }
                }
            };
            values.insert(key, value);
        }
        Ok(values)
    }
}

/// Go's strconv.ParseBool.
fn parse_bool(s: &str) -> Option<bool> {
    match s {
        "1" | "t" | "T" | "true" | "TRUE" | "True" => Some(true),
        "0" | "f" | "F" | "false" | "FALSE" | "False" => Some(false),
        _ => None,
    }
}

/// Go's strconv.ParseInt(s, 0, 64): a sign, then decimal, 0x, 0o, 0b or a
/// leading 0 for octal, with _ only between digits or after a prefix.
fn parse_int(s: &str) -> Option<i64> {
    let (neg, body) = match s.as_bytes().first() {
        Some(b'-') => (true, &s[1..]),
        Some(b'+') => (false, &s[1..]),
        _ => (false, s),
    };
    let lower = body.to_ascii_lowercase();
    let (radix, digits, prefixed) = if let Some(d) = lower.strip_prefix("0x") {
        (16, d, true)
    } else if let Some(d) = lower.strip_prefix("0o") {
        (8, d, true)
    } else if let Some(d) = lower.strip_prefix("0b") {
        (2, d, true)
    } else if lower.len() > 1 && lower.starts_with('0') {
        (8, &lower[1..], false)
    } else {
        (10, lower.as_str(), false)
    };
    let digits = if prefixed { digits.strip_prefix('_').unwrap_or(digits) } else { digits };
    if digits.is_empty() || digits.starts_with('_') || digits.ends_with('_') || digits.contains("__") {
        return None;
    }
    let digits = digits.replace('_', "");
    if !digits.bytes().all(|c| c.is_ascii_alphanumeric()) {
        return None;
    }
    let n = i128::from_str_radix(&digits, radix).ok()?;
    let n = if neg { -n } else { n };
    i64::try_from(n).ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn set() -> FlagSet {
        let mut f = FlagSet::new("vpn-leavers");
        f.string("authentik-url", "", "authentik's address");
        f.string("groups", "a,b", "groups, comma separated");
        f.int("expiry-days", 0, "days (0: never)");
        f.bool("dry-run", false, "write nothing");
        f
    }

    fn args(a: &[&str]) -> Vec<String> {
        a.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn parses_gos_forms() {
        let v = set()
            .parse(&args(&["--authentik-url=https://auth.x", "-expiry-days", "90", "-dry-run", "rest", "-groups=x"]))
            .unwrap();
        assert_eq!(v["authentik-url"], Value::Str("https://auth.x".into()));
        assert_eq!(v["expiry-days"], Value::Int(90));
        assert_eq!(v["dry-run"], Value::Bool(true));
        // Parsing stopped at "rest".
        assert_eq!(v["groups"], Value::Str("a,b".into()));
        let v = set().parse(&args(&["-dry-run=false", "--", "-authentik-url=x"])).unwrap();
        assert_eq!(v["dry-run"], Value::Bool(false));
        assert_eq!(v["authentik-url"], Value::Str(String::new()));
        assert_eq!(set().parse(&args(&["-expiry-days=0x10"])).unwrap()["expiry-days"], Value::Int(16));
    }

    #[test]
    fn refuses_like_go() {
        let err = |a: &[&str]| match set().parse(&args(a)) {
            Err(Stop::Error(e)) => e.lines().next().unwrap().to_string(),
            other => panic!("{a:?}: {other:?}"),
        };
        assert_eq!(err(&["-nope"]), "flag provided but not defined: -nope");
        assert_eq!(err(&["-expiry-days"]), "flag needs an argument: -expiry-days");
        assert_eq!(err(&["-expiry-days=ten"]), "invalid value \"ten\" for flag -expiry-days: parse error");
        assert_eq!(err(&["-dry-run=maybe"]), "invalid boolean value \"maybe\" for -dry-run: parse error");
        assert_eq!(err(&["---x"]), "bad flag syntax: ---x");
        assert!(matches!(set().parse(&args(&["-h"])), Err(Stop::Help(_))));
        assert!(matches!(set().parse(&args(&["--help"])), Err(Stop::Help(_))));
    }

    #[test]
    fn usage_is_gos() {
        assert_eq!(
            set().usage(),
            "Usage of vpn-leavers:\n  -authentik-url string\n    \tauthentik's address\n  -dry-run\n    \twrite nothing\n  \
             -expiry-days int\n    \tdays (0: never)\n  -groups string\n    \tgroups, comma separated (default \"a,b\")\n"
        );
    }
}
