//! Hetzner Cloud's API tokens (ADR-0038, https://docs.hardstaq.com/mainbus/hcloud.html#the-tokens): the keys
//! `<project>_<kind>` of environments/<env>/secrets/hcloud.sops.yaml, as
//! scripts/hcloud-token.py stores them, encrypted to the operator's
//! recipients only, so decrypted with the operator's identities, never with
//! the environment's age key.
//!
//! A verb names the keys it needs and the variable each goes to (need),
//! checked before the lock and any typed code. Right before the playbook,
//! export decrypts the file ONCE (one sops call: one hardware key PIN and
//! touch per run, whatever the number of keys) into this process's memory, picks
//! those keys and sets only them in the playbook's environment: never sops
//! exec-env, which would export every key, never an argument, a file or the
//! frame's own environment; the decrypted text is overwritten once read.
//! sops is a program here, as it is for bash.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use super::{Exit, Run, Step, fail, interrupted};

#[derive(Default)]
pub struct Tokens {
    pub file: String,
    pub identities: String,
    pub sops: String,
    /// (key, variable) pairs this run decrypts.
    pub keys: Vec<(String, String)>,
}

impl Tokens {
    pub fn new(run: &Run) -> Tokens {
        Tokens {
            file: format!("{}/secrets/hcloud.sops.yaml", run.env_dir),
            identities: super::var("OPERATOR_IDENTITIES").unwrap_or_else(|| run.loc.get("identities").to_string()),
            sops: super::var("SOPS").unwrap_or_default(),
            keys: Vec::new(),
        }
    }
}

/// The value of key in sops' dotenv output, one KEY=value line per key (a
/// line break inside a value written as \n): the first line for it.
pub fn dotenv_value<'a>(all: &'a str, key: &str) -> Option<&'a str> {
    all.lines().find_map(|l| l.strip_prefix(key).and_then(|r| r.strip_prefix('=')))
}

/// The shape hcloud-token-set stores: 64 letters and digits.
pub fn token_shaped(v: &str) -> bool {
    v.len() == 64 && v.bytes().all(|b| b.is_ascii_alphanumeric())
}

/// The command that stores a key: --kind only when it is not write.
pub fn token_set_hint(env: &str, key: &str) -> String {
    let (project, kind) = key.split_once('_').unwrap_or((key, key));
    let mut s = format!("mainbus hcloud-token-set -e {env} --project {project}");
    if kind != "write" {
        s.push_str(&format!(" --kind {kind}"));
    }
    s
}

impl Run {
    /// The verb's keys, checked: the file, each key in it, the pinned sops,
    /// the identities. pairs: `key=VARIABLE`.
    pub fn hcloud_need(&mut self, pairs: &[&str]) -> Step {
        let file = self.hcloud.file.clone();
        let text = match std::fs::read_to_string(&file) {
            Ok(t) if Path::new(&file).is_file() => t,
            _ => {
                eprintln!("No Hetzner token for {}: {file} does not exist.", self.env);
                for p in pairs {
                    let key = p.split_once('=').map_or(*p, |(k, _)| k);
                    eprintln!(
                        "Store it first: {} ({}/hcloud.html#the-token-ceremony).",
                        token_set_hint(&self.env, key),
                        crate::DOCS_URL
                    );
                }
                return Err(Exit(1));
            }
        };
        let mut missing = false;
        for p in pairs {
            let (key, var) = p.split_once('=').unwrap_or((p, p));
            if !text.lines().any(|l| l.strip_prefix(key).is_some_and(|r| r.starts_with(':'))) {
                eprintln!(
                    "No Hetzner token {key} in {file}: {} ({}/hcloud.html#the-token-ceremony).",
                    token_set_hint(&self.env, key),
                    crate::DOCS_URL
                );
                missing = true;
            }
            self.hcloud.keys.push((key.to_string(), var.to_string()));
        }
        if missing {
            return Err(Exit(1));
        }
        if self.hcloud.sops.is_empty() {
            self.hcloud.sops = format!("{}/sops", self.loc.get("bin_dir"));
        }
        let sops = PathBuf::from(&self.hcloud.sops);
        if !super::executable(&sops) {
            return fail(format!("No pinned sops at {}: mainbus tools -e {}.", sops.display(), self.env));
        }
        if !Path::new(&self.hcloud.identities).is_file() {
            return fail(format!(
                "No operator identities at {} (OPERATOR_IDENTITIES): {}/hcloud.html#the-token-ceremony.",
                self.hcloud.identities,
                crate::DOCS_URL
            ));
        }
        Ok(())
    }

    /// The one decryption, into the playbook's environment only.
    pub fn hcloud_export(&self, playbook: &mut Command) -> Step {
        // Modules run pipelined (the plays set it), so their arguments never
        // land in a file; keeping remote files would turn pipelining off. On
        // Hetzner Cloud also for a run with no token: the logs bucket's facts
        // play holds the S3 key in a module's arguments.
        if self.provider == "hcloud" {
            playbook.env_remove("ANSIBLE_KEEP_REMOTE_FILES");
        }
        if self.hcloud.keys.is_empty() {
            return Ok(());
        }
        // A signal recorded since the last child: no decryption.
        super::stopped()?;
        let t = &self.hcloud;
        let out = self
            .command(&t.sops)
            .args(["decrypt", "--output-type", "dotenv"])
            .arg(&t.file)
            .env("SOPS_AGE_KEY_FILE", &t.identities)
            .stdin(Stdio::inherit())
            .stderr(Stdio::inherit())
            .output();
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
            for (key, var) in &t.keys {
                let hint = token_set_hint(&self.env, key);
                match dotenv_value(&all, key) {
                    None | Some("") => {
                        found = fail(format!("The token {key} in {} is empty: {hint} --force.", t.file));
                        break;
                    }
                    // Anything else (a hand edit, a line break) is refused
                    // here, never sent: a control character in a header
                    // makes Python's http.client quote the whole value.
                    Some(v) if !token_shaped(v) => {
                        found = fail(format!(
                            "The token {key} in {} is not 64 letters and digits: {hint} --force.",
                            t.file
                        ));
                        break;
                    }
                    Some(v) => {
                        playbook.env(var, v);
                    }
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

    #[test]
    fn dotenv() {
        let all = "cluster_write=AAA\ncluster_read=\ncluster_writer=x\nb=multi\\nline\n";
        assert_eq!(dotenv_value(all, "cluster_write"), Some("AAA"));
        assert_eq!(dotenv_value(all, "cluster_read"), Some(""));
        assert_eq!(dotenv_value(all, "cluster_failover"), None);
        assert_eq!(dotenv_value(all, "b"), Some("multi\\nline"));
    }

    #[test]
    fn shapes() {
        assert!(token_shaped(&"Ab1".repeat(22)[..64]));
        assert!(!token_shaped(&"A".repeat(63)));
        assert!(!token_shaped(&format!("{}\\n", "A".repeat(62))));
    }

    #[test]
    fn hints() {
        assert_eq!(token_set_hint("cloud", "cluster_write"), "mainbus hcloud-token-set -e cloud --project cluster");
        assert_eq!(
            token_set_hint("cloud", "cluster_failover"),
            "mainbus hcloud-token-set -e cloud --project cluster --kind failover"
        );
    }
}
