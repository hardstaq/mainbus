//! The CLI's configuration file: where an environment's repository is.
//! TOML, of which this reads a small subset and nothing else: comments,
//! the tables `[env.<name>]`, and in
//! them the keys `source` and `ref` with basic strings ("..."). Anything
//! else is refused with its line, never skipped. No secret is ever in it: a
//! remote with a password or token in its URL is refused.
//!
//! The file is the CLI's: `mainbus conf` rewrites it whole, so comments
//! added by hand are not kept.

use std::collections::BTreeMap;
use std::path::PathBuf;

/// Where an environment repository comes from.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Source {
    /// A directory on this workstation, used as it is.
    Local(PathBuf),
    /// A Git remote, cloned by the CLI, at a ref (else the remote's HEAD).
    Remote { url: String, git_ref: Option<String> },
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Config {
    pub envs: BTreeMap<String, Source>,
}

/// An environment name as the resolver takes it (scripts/mainbus_locate.py,
/// NAME): wg-<name> must fit Linux's 15 characters.
pub fn valid_env_name(name: &str) -> bool {
    let mut cs = name.chars();
    matches!(cs.next(), Some('a'..='z'))
        && name.len() <= 12
        && cs.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-')
}

/// Whether a source as typed is a Git remote: a URL (scheme://) or scp-like
/// (`git@github.com:org/repo.git`, a colon before any slash). Anything else
/// is a local path.
pub fn is_remote(s: &str) -> bool {
    if s.starts_with('-') {
        return false;
    }
    if s.contains("://") {
        return true;
    }
    if s.starts_with(['/', '.', '~']) {
        return false;
    }
    match (s.find(':'), s.find('/')) {
        (Some(c), Some(sl)) => c < sl && c > 0,
        (Some(c), None) => c > 0,
        _ => false,
    }
}

/// A URL as it may be printed: the user part of a scheme:// URL and any
/// query replaced by `***`, since either may be a token.
pub fn redact(url: &str) -> String {
    let (base, query) = match url.split_once('?') {
        Some((b, _)) => (b, "?***"),
        None => (url, ""),
    };
    let base = match base.split_once("://") {
        Some((scheme, rest)) => {
            let (authority, path) = rest.split_at(rest.find('/').unwrap_or(rest.len()));
            match authority.rsplit_once('@') {
                Some((_, host)) => format!("{scheme}://***@{host}{path}"),
                None => base.to_string(),
            }
        }
        None => base.to_string(),
    };
    format!("{base}{query}")
}

/// Refuses a remote that carries a credential: any user part of an http(s)
/// URL (`https://TOKEN@host/...`, `https://user:pass@host/...`), a password
/// in any other URL. The message shows the URL redacted.
pub fn check_no_secret(url: &str) -> Result<(), String> {
    if let Some((scheme, rest)) = url.split_once("://") {
        let authority = rest.split('/').next().unwrap_or("");
        if let Some((user, _)) = authority.rsplit_once('@') {
            let http = scheme.eq_ignore_ascii_case("http") || scheme.eq_ignore_ascii_case("https");
            if http || user.contains(':') {
                return Err(format!(
                    "{}: a credential in the URL is refused (the config holds no secret); use SSH or a credential helper",
                    redact(url)
                ));
            }
        }
    }
    if url.contains('?') {
        return Err(format!("{}: a query in the URL is refused (it may carry a token)", redact(url)));
    }
    Ok(())
}

/// Refuses control characters (newlines, carriage returns, NUL) in a config
/// value so rendering never writes broken TOML and git never sees control bytes.
pub fn check_source_text(label: &str, s: &str) -> Result<(), String> {
    if s.chars().any(char::is_control) {
        return Err(format!("{label}: control characters are not allowed"));
    }
    Ok(())
}

/// Refuses an empty ref, control characters, or a leading '-' that git would
/// read as an option.
pub fn check_git_ref(r: &str) -> Result<(), String> {
    if r.is_empty() {
        return Err("ref: must not be empty".into());
    }
    check_source_text("ref", r)?;
    if r.starts_with('-') {
        return Err(format!("ref {r}: must not start with '-'"));
    }
    Ok(())
}

/// Refuses a local repository path with a ':' in it: MAINBUS_REPOS, which
/// carries it to the resolver, is colon-separated.
pub fn check_no_colon(path: &str) -> Result<(), String> {
    if path.contains(':') {
        return Err(format!(
            "{path}: a ':' in a repository path is refused (MAINBUS_REPOS, which carries it, is colon-separated)"
        ));
    }
    Ok(())
}

fn err(line: usize, msg: impl std::fmt::Display) -> String {
    format!("line {line}: {msg}")
}

/// A basic string, "...", with \" and \\ escapes; what follows it may only
/// be a comment.
fn string(line: usize, s: &str) -> Result<String, String> {
    let body = s.strip_prefix('"').ok_or_else(|| err(line, "a value is a string in double quotes"))?;
    let mut out = String::new();
    let mut chars = body.chars();
    loop {
        match chars.next() {
            None => return Err(err(line, "unterminated string")),
            Some('"') => break,
            Some('\\') => match chars.next() {
                Some('"') => out.push('"'),
                Some('\\') => out.push('\\'),
                _ => return Err(err(line, "only \\\" and \\\\ escapes are read")),
            },
            Some(c) => out.push(c),
        }
    }
    let rest = chars.as_str().trim();
    if !(rest.is_empty() || rest.starts_with('#')) {
        return Err(err(line, format!("unexpected text after the string: {rest}")));
    }
    Ok(out)
}

#[derive(Default)]
struct Table {
    source: Option<String>,
    git_ref: Option<String>,
    line: usize,
}

fn source_of(name: &str, t: Table) -> Result<Source, String> {
    let source = t.source.ok_or_else(|| err(t.line, format!("[{name}] has no source")))?;
    check_source_text("source", &source).map_err(|e| err(t.line, e))?;
    if is_remote(&source) {
        check_no_secret(&source).map_err(|e| err(t.line, e))?;
        if let Some(r) = &t.git_ref {
            check_git_ref(r).map_err(|e| err(t.line, e))?;
        }
        Ok(Source::Remote { url: source, git_ref: t.git_ref })
    } else if t.git_ref.is_some() {
        Err(err(t.line, format!("[{name}]: a ref is for a Git remote; a local directory is used as it is")))
    } else if !source.starts_with('/') {
        Err(err(t.line, format!("[{name}]: a local source is an absolute path ({source})")))
    } else {
        check_no_colon(&source).map_err(|e| err(t.line, e))?;
        Ok(Source::Local(PathBuf::from(source)))
    }
}

pub fn parse(text: &str) -> Result<Config, String> {
    let mut tables: Vec<(String, Table)> = Vec::new();
    for (i, raw) in text.lines().enumerate() {
        let n = i + 1;
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some(head) = line.strip_prefix('[') {
            let (name, rest) = head.split_once(']').ok_or_else(|| err(n, "unterminated table header"))?;
            let rest = rest.trim();
            if !(rest.is_empty() || rest.starts_with('#')) {
                return Err(err(n, "unexpected text after the table header"));
            }
            let name = name.trim();
            let known = name.strip_prefix("env.").is_some_and(valid_env_name);
            if !known {
                return Err(err(
                    n,
                    format!(
                        "unknown table [{name}]: the config file holds [env.<name>] tables only, \
                         <name> matching ^[a-z][a-z0-9-]{{0,11}}$; rename or delete it"
                    ),
                ));
            }
            if tables.iter().any(|(t, _)| t == name) {
                return Err(err(n, format!("[{name}] twice")));
            }
            tables.push((name.to_string(), Table { line: n, ..Table::default() }));
            continue;
        }
        let (key, value) = line.split_once('=').ok_or_else(|| err(n, "expected key = \"value\""))?;
        let Some((table_name, table)) = tables.last_mut() else {
            return Err(err(n, "a key outside a table"));
        };
        let value = string(n, value.trim())?;
        let slot = match key.trim() {
            "source" => &mut table.source,
            "ref" => &mut table.git_ref,
            k => return Err(err(n, format!("unknown key {k} in [{table_name}]: source or ref"))),
        };
        if slot.is_some() {
            return Err(err(n, format!("{} twice in [{table_name}]", key.trim())));
        }
        *slot = Some(value);
    }
    let mut config = Config::default();
    for (name, table) in tables {
        let source = source_of(&name, table)?;
        // Every table is [env.<name>]: no other is read above.
        let env = name.strip_prefix("env.").unwrap_or(&name);
        config.envs.insert(env.to_string(), source);
    }
    Ok(config)
}

fn quoted(s: &str) -> String {
    format!("\"{}\"", s.replace('\\', "\\\\").replace('"', "\\\""))
}

fn render_source(out: &mut String, header: &str, source: &Source) {
    out.push_str(&format!("\n[{header}]\n"));
    match source {
        Source::Local(p) => out.push_str(&format!("source = {}\n", quoted(&p.to_string_lossy()))),
        Source::Remote { url, git_ref } => {
            out.push_str(&format!("source = {}\n", quoted(url)));
            if let Some(r) = git_ref {
                out.push_str(&format!("ref = {}\n", quoted(r)));
            }
        }
    }
}

pub fn render(config: &Config) -> String {
    let mut out = String::from(
        "# The mainbus CLI's configuration (https://docs.hardstaq.com/mainbus/environments.html#choosing-the-environment).\n\
         # Written by mainbus conf; never put a secret here.\n",
    );
    for (name, source) in &config.envs {
        render_source(&mut out, &format!("env.{name}"), source);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_the_tables_and_writes_them_back() {
        let text = "\
# a comment
[env.pre]
source = \"git@example.org:acme/env-pre.git\"  # trailing comment
ref = \"main\"

[env.hlab]
source = \"/srv/op/mainbus-env-hlab\"
";
        let c = parse(text).unwrap();
        assert_eq!(
            c.envs["pre"],
            Source::Remote { url: "git@example.org:acme/env-pre.git".into(), git_ref: Some("main".into()) }
        );
        assert_eq!(c.envs["hlab"], Source::Local("/srv/op/mainbus-env-hlab".into()));
        assert_eq!(parse(&render(&c)).unwrap(), c);
        assert_eq!(parse("").unwrap(), Config::default());
    }

    #[test]
    fn refuses_what_it_does_not_read() {
        for (text, why) in [
            ("source = \"/x\"", "outside a table"),
            ("[tools]\n", "line 1: unknown table [tools]: the config file holds [env.<name>] tables only"),
            ("# x\n[tools]\n", "line 2: unknown table [tools]"),
            ("[tools]\n", "; rename or delete it"),
            ("[env.Bad]\n", "<name> matching ^[a-z][a-z0-9-]{0,11}$"),
            ("[env.Bad]\n", "unknown table"),
            ("[env.waytoolongname]\n", "unknown table"),
            ("[env.a]\nsource = /x\n", "double quotes"),
            ("[env.a]\nsource = \"/x\"\nsource = \"/y\"\n", "twice"),
            ("[env.a]\npath = \"/x\"\n", "unknown key"),
            ("[env.a]\n[env.a]\n", "twice"),
            ("[env.a]\n", "no source"),
            ("[env.a]\nsource = \"/x\"\nref = \"main\"\n", "a ref is for a Git remote"),
            ("[env.a]\nsource = \"rel/dir\"\n", "absolute path"),
            ("[env.a]\nsource = \"/x\" junk\n", "unexpected text"),
            ("[env.a]\nsource = \"https://tok@github.com/x\"\n", "credential"),
            ("[env.hlab]\nsource = \"/a:b\"\n", "colon-separated"),
            ("[env.a]\nsource = \"--upload-pack=cmd:x\"\n", "absolute path"),
            ("[env.a]\nsource = \"https://github.com/hardstaq/x\"\nref = \"\"\n", "must not be empty"),
            ("[env.a]\nsource = \"https://github.com/hardstaq/x\"\nref = \"--detach\"\n", "must not start with '-'"),
            ("[env.a]\nsource = \"/x\ry\"\n", "control characters"),
            ("[env.a]\nsource = \"/x\0y\"\n", "control characters"),
            ("[env.a]\nsource = \"https://github.com/hardstaq/x\"\nref = \"main\r\"\n", "control characters"),
        ] {
            let e = parse(text).unwrap_err();
            assert!(e.contains(why), "{text:?}: {e}");
        }
    }

    #[test]
    fn remote_or_local() {
        for r in ["git@github.com:hardstaq/tool.git", "https://github.com/hardstaq/tool", "ssh://git@h/x", "h:x"] {
            assert!(is_remote(r), "{r}");
        }
        for l in [
            "/opt/tool",
            "./tool",
            "../tool",
            "~/tool",
            "tool",
            "dir/with:colon",
            "--upload-pack=cmd:x",
            "-oProxyCommand=x:y",
        ] {
            assert!(!is_remote(l), "{l}");
        }
    }

    #[test]
    fn no_credential_in_a_remote() {
        assert!(check_no_secret("https://github.com/hardstaq/tool.git").is_ok());
        assert!(check_no_secret("ssh://git@github.com/hardstaq/tool.git").is_ok());
        assert!(check_no_secret("git@github.com:hardstaq/tool.git").is_ok());
        assert!(check_no_secret("https://ghp_x@github.com/hardstaq/tool.git").is_err());
        assert!(check_no_secret("https://u:p@github.com/x").is_err());
        assert!(check_no_secret("ssh://u:p@host/x").is_err());
        assert!(check_no_secret("https://host/x?token=1").is_err());
        // The token never reaches the message.
        for url in ["https://ghp_SECRET@github.com/x/y", "ssh://u:SECRET@host/x", "https://host/x?t=SECRET"] {
            let e = check_no_secret(url).unwrap_err();
            assert!(!e.contains("SECRET"), "{e}");
        }
        assert_eq!(redact("https://ghp_x@github.com/x/y"), "https://***@github.com/x/y");
        assert_eq!(redact("https://h/x?t=1"), "https://h/x?***");
        assert_eq!(redact("git@github.com:x/y.git"), "git@github.com:x/y.git");
    }

    #[test]
    fn env_names_as_the_resolver() {
        assert!(valid_env_name("hlab") && valid_env_name("c-acme-pre"));
        assert!(
            !valid_env_name("Hlab")
                && !valid_env_name("1lab")
                && !valid_env_name("")
                && !valid_env_name("abcdefghijklm")
        );
    }
}
