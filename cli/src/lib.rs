//! The mainbus CLI (ADR-0043): MainBus's only entry point, its commands
//! with flags (commands, args). Two parts run them: the run frame every
//! changing verb runs in (run, `mainbus run <verb>`): the host lock, the
//! Lease, the typed codes, the one decryption per run, in one place
//! whichever way a run was started; and targets, which run the rest (the
//! scripts, the suites, the toolchain, the image) that make ran before it
//! was removed. bin/mainbus builds the binary and starts it. Its own config
//! file says where environment repositories are (conf, config).
//! The library holds everything but the exec, for the tests.
#![forbid(unsafe_code)]

pub mod args;
pub mod commands;
pub mod conf;
pub mod config;
pub mod root;
pub mod run;
pub mod targets;
pub mod version;

/// The documentation's address, for the links a message gives: a page is
/// `{DOCS_URL}/<page>.html` (the same constant as bin/mainbus and
/// scripts/mainbus_docs.py, which also makes a heading's anchor).
pub const DOCS_URL: &str = "https://docs.hardstaq.com/mainbus";

/// Why MAINBUS_ENV did not name the environment of a changing command.
pub fn read_verbs_note(env: &str) -> String {
    format!(
        "MAINBUS_ENV={env} (mainbus use) is for the read verbs only: status, env, locate, envs, vpn-import, vpn-up, vpn-down, smoke, credentials."
    )
}

/// An argument as a POSIX shell reads it back, for --dry-run.
pub fn shell_quote(s: &str) -> String {
    let safe = !s.is_empty() && s.chars().all(|c| c.is_ascii_alphanumeric() || "-_./=:,@+%".contains(c));
    if safe { s.to_string() } else { format!("'{}'", s.replace('\'', "'\\''")) }
}

#[cfg(test)]
mod tests {
    #[test]
    fn shell_quote() {
        assert_eq!(super::shell_quote("ENV=hlab"), "ENV=hlab");
        assert_eq!(super::shell_quote("REASON=it's late"), "'REASON=it'\\''s late'");
        assert_eq!(super::shell_quote(""), "''");
    }
}
