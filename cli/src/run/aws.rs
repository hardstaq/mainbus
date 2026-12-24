//! AWS's access keys (ADR-0046, https://docs.hardstaq.com/mainbus/aws.html#the-keys): the keys `<kind>` of
//! environments/<env>/secrets/aws.sops.yaml, one IAM user's key each, as
//! scripts/aws-key.py stores them (`<ACCESS_KEY_ID>:<SECRET>`), encrypted to
//! the operator's recipients only, so decrypted with the operator's
//! identities (the operator's hardware keys), never with the environment's age key.
//!
//! The verb table (kinds) says which kinds a verb needs; aws_need checks
//! them before the lock and any typed code. Right before the playbook,
//! aws_export decrypts the file ONCE (one sops call: one hardware key PIN
//! and touch per run, whatever the number of kinds) into this process's memory,
//! checks each value's shape, and sets only the two variables of each kind
//! the verb needs in the playbook's environment: never sops exec-env, never
//! an argument, a file or the frame's own environment; the decrypted text is
//! overwritten once read. Every AWS_* and MAINBUS_AWS_* variable of the
//! operator's shell is taken out of the playbook's and sops' environment, so
//! no aws CLI profile, endpoint or credential of the workstation is ever
//! used (mod.rs NOT_INHERITED names the usual ones for every child).
//!
//! The kinds live in the verb table, not in a field of Run, so the
//! decryption and the checks always agree on what a verb gets.

use std::ffi::OsStr;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use super::{Exit, Run, Step, fail, interrupted};

/// Every kind a key may be stored under, in the order the docs give them.
pub const KINDS: &[&str] = &["cluster_read", "cluster_write", "cluster_failover", "backup_write"];

/// The kinds each verb gets (ADR-0046, the CLI table): the Write key for
/// every verb that changes AWS objects, with the backup key for up (it
/// converges the backup bucket); the Read key for status and drift; the
/// Failover key for failover; every kind for aws-smoke; none for the rest
/// (maintain, drill). `down` is purge as well.
pub fn kinds(cmd: &str) -> &'static [&'static str] {
    match cmd {
        "reserve" | "node-image" | "down" => &["cluster_write"],
        "up" => &["cluster_write", "backup_write"],
        "status" | "drift" => &["cluster_read"],
        "failover" => &["cluster_failover"],
        "aws-smoke" => KINDS,
        _ => &[],
    }
}

/// What one run's decryption needs.
#[derive(Default, Debug)]
pub struct Keys {
    pub file: String,
    pub identities: String,
    pub sops: String,
    pub kinds: Vec<String>,
}

impl Keys {
    pub fn new(run: &Run, kinds: &[&str]) -> Keys {
        Keys {
            file: format!("{}/secrets/aws.sops.yaml", run.env_dir),
            identities: super::var("OPERATOR_IDENTITIES").unwrap_or_else(|| run.loc.get("identities").to_string()),
            sops: super::var("SOPS").unwrap_or_else(|| format!("{}/sops", run.loc.get("bin_dir"))),
            kinds: kinds.iter().map(|k| (*k).to_string()).collect(),
        }
    }
}

/// The value of key in sops' dotenv output: the first `key=` line.
pub fn dotenv_value<'a>(all: &'a str, key: &str) -> Option<&'a str> {
    all.lines().find_map(|l| l.strip_prefix(key).and_then(|r| r.strip_prefix('=')))
}

/// The shape aws-key-set stores: `AKIA` and 16 upper-case letters or
/// digits, a colon, 40 of [A-Za-z0-9/+]. Split into the two halves.
pub fn key_split(v: &str) -> Option<(&str, &str)> {
    let (id, secret) = v.split_once(':')?;
    let id_ok = id.len() == 20
        && id.starts_with("AKIA")
        && id[4..].bytes().all(|b| b.is_ascii_uppercase() || b.is_ascii_digit());
    let secret_ok = secret.len() == 40 && secret.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'/' || b == b'+');
    (id_ok && secret_ok).then_some((id, secret))
}

/// The two variables of a kind in a playbook's environment.
pub fn variables(kind: &str) -> (String, String) {
    let k = kind.to_ascii_uppercase();
    (format!("MAINBUS_AWS_{k}_ACCESS_KEY_ID"), format!("MAINBUS_AWS_{k}_SECRET_ACCESS_KEY"))
}

/// The command that stores a kind's key.
pub fn key_set_hint(env: &str, kind: &str) -> String {
    format!("mainbus aws-key-set -e {env} --kind {kind}")
}

/// A variable no child of an AWS run inherits from the operator's shell:
/// every AWS_* (the aws CLI's and the SDKs' credentials, profiles, config
/// files, endpoints, IMDS settings) and every MAINBUS_AWS_*.
pub fn stray(name: &OsStr) -> bool {
    let n = name.as_encoded_bytes();
    n.starts_with(b"AWS_") || n.starts_with(b"MAINBUS_AWS_")
}

/// Takes every stray variable of this process's environment out of c's.
pub fn strip(c: &mut Command) {
    for (k, _) in std::env::vars_os() {
        if stray(&k) {
            c.env_remove(k);
        }
    }
}

impl Run {
    /// The verb's kinds, checked before the lock and any code: the file,
    /// each `<kind>:` key in it, the pinned sops, the identities.
    pub fn aws_need(&self, kinds: &[&str]) -> Step {
        let t = Keys::new(self, kinds);
        let text = match std::fs::read_to_string(&t.file) {
            Ok(text) if Path::new(&t.file).is_file() => text,
            _ => {
                eprintln!("No AWS key for {}: {} does not exist.", self.env, t.file);
                for k in kinds {
                    eprintln!(
                        "Store it first: {} ({}/aws.html#the-key-ceremony).",
                        key_set_hint(&self.env, k),
                        crate::DOCS_URL
                    );
                }
                return Err(Exit(1));
            }
        };
        let mut missing = false;
        for k in kinds {
            if !text.lines().any(|l| l.strip_prefix(k).is_some_and(|r| r.starts_with(':'))) {
                eprintln!(
                    "No AWS key {k} in {}: {} ({}/aws.html#the-key-ceremony).",
                    t.file,
                    key_set_hint(&self.env, k),
                    crate::DOCS_URL
                );
                missing = true;
            }
        }
        if missing {
            return Err(Exit(1));
        }
        let sops = PathBuf::from(&t.sops);
        if !super::executable(&sops) {
            return fail(format!("No pinned sops at {}: mainbus tools -e {}.", sops.display(), self.env));
        }
        if !Path::new(&t.identities).is_file() {
            return fail(format!(
                "No operator identities at {} (OPERATOR_IDENTITIES): {}/aws.html#the-key-ceremony.",
                t.identities,
                crate::DOCS_URL
            ));
        }
        Ok(())
    }

    /// The one decryption, into the playbook's environment only. Every
    /// playbook loses the operator's AWS_* and MAINBUS_AWS_* variables,
    /// whatever the provider; only an AWS run decrypts.
    pub fn aws_export(&self, playbook: &mut Command) -> Step {
        strip(playbook);
        if self.provider != "aws" {
            return Ok(());
        }
        // Modules run pipelined (the plays set it): kept remote files would
        // write a module's arguments to disk.
        playbook.env_remove("ANSIBLE_KEEP_REMOTE_FILES");
        let t = Keys::new(self, kinds(&self.cmd));
        if t.kinds.is_empty() {
            return Ok(());
        }
        // A signal recorded since the last child: no decryption.
        super::stopped()?;
        let mut sops = self.command(&t.sops);
        strip(&mut sops);
        // One call, every key: what the playbook gets is picked below.
        sops.args(["decrypt", "--output-type", "dotenv"]).arg(&t.file);
        let out =
            sops.env("SOPS_AGE_KEY_FILE", &t.identities).stdin(Stdio::inherit()).stderr(Stdio::inherit()).output();
        let out = match out {
            Ok(o) => o,
            Err(e) => return fail(format!("Could not decrypt {} with {}: {e}", t.file, t.identities)),
        };
        let mut bytes = out.stdout;
        let result = if let Err(stop) = interrupted(out.status) {
            Err(stop)
        } else if out.status.success() {
            let all = String::from_utf8_lossy(&bytes);
            let mut found = Ok(());
            for kind in &t.kinds {
                let hint = key_set_hint(&self.env, kind);
                match dotenv_value(&all, kind) {
                    None | Some("") => {
                        found = fail(format!("The AWS key {kind} in {} is empty: {hint} --force.", t.file));
                        break;
                    }
                    Some(v) => match key_split(v) {
                        // Anything else (a hand edit, a line break) is
                        // refused here, never sent and never shown.
                        None => {
                            found = fail(format!(
                                "The AWS key {kind} in {} is not <access key id>:<secret access key> (AKIA and 16 upper-case letters or digits, a colon, 40 of A-Za-z0-9/+): {hint} --force.",
                                t.file
                            ));
                            break;
                        }
                        Some((id, secret)) => {
                            let (id_var, secret_var) = variables(kind);
                            playbook.env(id_var, id).env(secret_var, secret);
                        }
                    },
                }
            }
            found
        } else {
            fail(format!("Could not decrypt {} with {} (sops says why above).", t.file, t.identities))
        };
        bytes.fill(0);
        result
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ID: &str = "AKIAABCDEFGHIJ012345";
    const SECRET: &str = "abcdefghij/KLMNOPQRST+uvwxyz0123456789AB";

    #[test]
    fn dotenv() {
        let all = format!("cluster_write={ID}:{SECRET}\ncluster_read=\ncluster_writer=x\n");
        assert_eq!(dotenv_value(&all, "cluster_write"), Some(format!("{ID}:{SECRET}").as_str()));
        assert_eq!(dotenv_value(&all, "cluster_read"), Some(""));
        assert_eq!(dotenv_value(&all, "cluster_failover"), None);
    }

    #[test]
    fn shapes() {
        assert_eq!(SECRET.len(), 40);
        assert_eq!(key_split(&format!("{ID}:{SECRET}")), Some((ID, SECRET)));
        for bad in [
            format!("{ID}{SECRET}"),
            format!("ASIAABCDEFGHIJ012345:{SECRET}"),
            format!("AKIAabcdefghij012345:{SECRET}"),
            format!("AKIAABCDEFGHIJ01234:{SECRET}"),
            format!("{ID}:{}", &SECRET[1..]),
            format!("{ID}:{}=", &SECRET[1..]),
            format!("{ID}:{}\\n", &SECRET[2..]),
            format!("{ID}:{SECRET}:x"),
            String::new(),
        ] {
            assert_eq!(key_split(&bad), None, "{bad}");
        }
    }

    #[test]
    fn hints_and_variables() {
        assert_eq!(key_set_hint("alab", "cluster_failover"), "mainbus aws-key-set -e alab --kind cluster_failover");
        assert_eq!(
            variables("backup_write"),
            (
                "MAINBUS_AWS_BACKUP_WRITE_ACCESS_KEY_ID".to_string(),
                "MAINBUS_AWS_BACKUP_WRITE_SECRET_ACCESS_KEY".to_string()
            )
        );
        for k in KINDS {
            let (a, b) = variables(k);
            assert!(stray(OsStr::new(&a)) && stray(OsStr::new(&b)), "{a} {b}");
        }
        assert!(stray(OsStr::new("AWS_PROFILE")) && stray(OsStr::new("AWS_ENDPOINT_URL_S3")));
        assert!(!stray(OsStr::new("MAINBUS_ENV")) && !stray(OsStr::new("XAWS_PROFILE")));
    }

    #[test]
    fn the_verb_table() {
        assert_eq!(kinds("up"), ["cluster_write", "backup_write"]);
        for v in ["reserve", "node-image", "down"] {
            assert_eq!(kinds(v), ["cluster_write"], "{v}");
        }
        assert_eq!(kinds("status"), ["cluster_read"]);
        assert_eq!(kinds("drift"), ["cluster_read"]);
        assert_eq!(kinds("failover"), ["cluster_failover"]);
        assert_eq!(kinds("aws-smoke"), KINDS);
        for v in ["maintain", "drill", "rebuild", "stop", "start", "test-full", "hcloud-smoke"] {
            assert!(kinds(v).is_empty(), "{v}");
        }
    }
}
