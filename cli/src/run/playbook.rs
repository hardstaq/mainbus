//! A playbook run: the provider's collection checked, the lock taken, the
//! code's ref for this run (MAINBUS_CODE_REF), the Ansible log and its
//! rotation, the one decryption, then `uv run --extra <provider>
//! ansible-playbook` with the inventories, as bin/mainbus ran it (on AWS
//! `uv run ansible-playbook`: no extra).

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use super::{Run, Step, clock, fail};

/// From group_vars/all.yml with its expressions unchanged and only the ref
/// replaced: mainbus_code, so the ConfigMap's mainbus_code_ref, flux_access
/// and the stage rules take it.
const CODE_REF_OVERRIDE: &str = r#"
import json, sys, yaml
with open(sys.argv[1]) as f:
    group = yaml.safe_load(f)
with open(sys.argv[2]) as f:
    env = ((yaml.safe_load(f) or {}).get("all") or {}).get("vars", {}).get("mainbus_env") or {}
ref = sys.argv[3]
if "code" not in env:
    sys.exit(f"MAINBUS_CODE_REF needs the code section in {sys.argv[2]}: every environment names the code"
             " it runs (code.url, code.ref; https://docs.hardstaq.com/mainbus/environments.html#two-sources)")
print(json.dumps({"mainbus_code": dict(group["mainbus_code"], ref=ref)}))
"#;

/// The log files to remove so that keep - 1 stay beside this run's: newest
/// first by modification time, as `find -printf '%T@ %p' | sort -rn | tail
/// -n +keep` chose them.
pub fn rotation(mut files: Vec<(SystemTime, PathBuf)>, keep: usize) -> Vec<PathBuf> {
    files.sort_by(|a, b| b.cmp(a));
    files.into_iter().skip(keep.saturating_sub(1)).map(|(_, p)| p).collect()
}

/// A branch or tag ref as MAINBUS_CODE_REF takes it (before git's own
/// check-ref-format).
pub fn code_ref_shape(r: &str) -> bool {
    let rest = r.strip_prefix("refs/heads/").or_else(|| r.strip_prefix("refs/tags/"));
    rest.is_some_and(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_alphanumeric() || b"._/-".contains(&b)))
}

impl Run {
    /// The collection the provider's modules come from (mainbus deps); checked
    /// before any lock or code, so a run that would be refused asks nothing.
    pub fn need_collection(&self) -> Step {
        // AWS has no collection of its own (ansible/library/mainbus_aws.py),
        // but up.yml imports the libvirt plays too: libvirt's is checked.
        let collection = if self.provider == "hcloud" { "hetzner/hcloud" } else { "community/libvirt" };
        if !Path::new(".collections/ansible_collections").join(collection).is_dir() {
            return fail("The pinned Ansible collections are not installed: run mainbus deps first.");
        }
        Ok(())
    }

    /// A command with no playbook for Hetzner Cloud: refused cleanly, before
    /// the lock and any decryption, with what to use instead.
    pub fn hcloud_playbook(&self, name: &str, instead: &str) -> Step {
        if !Path::new(&format!("ansible/playbooks/{name}")).is_file() {
            return fail(format!(
                "mainbus {} is not available on Hetzner Cloud: {instead}. Nothing was run.",
                self.cmd
            ));
        }
        Ok(())
    }

    /// An AWS playbook (ADR-0046) that is not in this checkout: refused
    /// cleanly, before the lock, the code and any decryption.
    pub fn aws_playbook(&self, name: &str) -> Step {
        let path = format!("ansible/playbooks/{name}");
        if !Path::new(&path).is_file() {
            return fail(format!("mainbus {}: {path} is not in this checkout. Nothing was run.", self.cmd));
        }
        Ok(())
    }

    /// MAINBUS_CODE_REF, or none. Its old name MAINBUS_FLUX_REF is refused.
    fn code_ref_given(&self) -> Step<Option<String>> {
        if super::var("MAINBUS_FLUX_REF").is_some() {
            return fail(
                "MAINBUS_FLUX_REF is gone: set MAINBUS_CODE_REF (the code's ref, refs/heads/<branch> or refs/tags/<tag>).",
            );
        }
        Ok(super::var("MAINBUS_CODE_REF"))
    }

    fn code_ref_check(&self, r: &str) -> Step {
        let git = self.command("git").args(["check-ref-format", r]).status();
        if !code_ref_shape(r) || !git.is_ok_and(|s| s.success()) {
            return fail(format!("MAINBUS_CODE_REF must be refs/heads/<branch> or refs/tags/<tag>: '{r}'"));
        }
        let stage = self.loc.get("stage");
        if stage != "lab" && stage != "pre" {
            return fail(format!(
                "MAINBUS_CODE_REF is for stage lab and pre only; environment {} is stage {stage}: set code.ref in {}/environment.yml instead.",
                self.env, self.inventory
            ));
        }
        Ok(())
    }

    /// Every run's Ansible output also goes to a file under the
    /// resolver's log_dir, one directory per environment keeping its newest
    /// MAINBUS_LOG_KEEP (20) runs, so a run on one environment never rotates
    /// away another's failing log.
    pub fn log_run(&mut self, playbook: &str) {
        let dir = PathBuf::from(self.loc.get("log_dir"));
        let keep = super::var("MAINBUS_LOG_KEEP").and_then(|k| k.parse::<usize>().ok()).unwrap_or(20);
        for d in [dir.parent().unwrap_or(&dir), &dir] {
            if d.is_dir() {
                continue;
            }
            if d.parent().is_some_and(|p| fs::create_dir_all(p).is_err())
                || fs::create_dir(d).is_err()
                || fs::set_permissions(d, fs::Permissions::from_mode(0o700)).is_err()
            {
                return;
            }
        }
        let name = playbook.strip_suffix(".yml").unwrap_or(playbook);
        let path = dir.join(format!("{}-{}-{name}-{}.log", self.env, self.cmd, clock::compact(clock::now().0)));
        eprintln!("Ansible log: {}", path.display());
        self.export("ANSIBLE_LOG_PATH", path.display().to_string());
        let files = fs::read_dir(&dir)
            .map(|rd| {
                rd.filter_map(Result::ok)
                    .filter(|e| e.file_name().to_string_lossy().ends_with(".log"))
                    .filter_map(|e| {
                        let m = fs::symlink_metadata(e.path()).ok()?;
                        m.is_file().then(|| (m.modified().unwrap_or(SystemTime::UNIX_EPOCH), e.path()))
                    })
                    .collect()
            })
            .unwrap_or_default();
        for f in rotation(files, keep) {
            let _ = fs::remove_file(f);
        }
    }

    /// Runs a playbook with the provider's Python extra; takes the lock
    /// unless read_only.
    pub fn playbook(&mut self, name: &str, args: &[String]) -> Step {
        let aws = self.provider == "aws";
        if aws {
            self.aws_playbook(name)?;
        }
        self.need_collection()?;
        if !self.read_only {
            self.lock_environment()?;
        }
        let extra = if self.provider == "hcloud" { "hcloud" } else { "libvirt" };
        let mut flux = Vec::new();
        if let Some(r) = self.code_ref_given()? {
            self.code_ref_check(&r)?;
            let inv = format!("{}/environment.yml", self.inventory);
            flux = vec![
                "-e".to_string(),
                self.python(CODE_REF_OVERRIDE, &["ansible/inventory/group_vars/all.yml", &inv, &r])?,
            ];
            eprintln!(
                "Flux reads the code at {r} (MAINBUS_CODE_REF), not the ref in {}/environment.yml.",
                self.inventory
            );
        }
        self.log_run(name);
        let mut c = self.command("uv");
        // AWS: no Python extra (the module is standard library only).
        let provider_extra: &[&str] = if aws { &[] } else { &["--extra", extra] };
        c.arg("run").args(provider_extra);
        c.args(["ansible-playbook", "-i", "ansible/inventory", "-i", &self.inventory]);
        c.arg(format!("ansible/playbooks/{name}")).args(&flux).args(args);
        self.hcloud_export(&mut c)?;
        self.aws_export(&mut c)?;
        // A signal recorded since the last child: no playbook.
        super::stopped()?;
        self.status(c)
    }

    /// mainbus hcloud-smoke and hcloud-sweep: the smoke role's own module only,
    /// so neither the hcloud extra nor the collection.
    pub fn hcloud_smoke(&mut self, args: &[String]) -> Step {
        self.hcloud_need(&["cluster_write=HCLOUD_TOKEN"])?;
        self.lock_environment()?;
        self.log_run("hcloud-smoke.yml");
        let mut c = self.command("uv");
        c.args(["run", "ansible-playbook", "-i", "ansible/inventory", "-i", &self.inventory]);
        c.arg("ansible/playbooks/hcloud-smoke.yml").args(args);
        self.hcloud_export(&mut c)?;
        self.aws_export(&mut c)?;
        super::stopped()?;
        self.status(c)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn rotation_keeps_the_newest() {
        let at = |s| SystemTime::UNIX_EPOCH + Duration::from_secs(s);
        let files: Vec<_> = (0..25).map(|i| (at(1000 + i), PathBuf::from(format!("old-{i:02}.log")))).collect();
        let gone = rotation(files, 20);
        assert_eq!(gone.len(), 6);
        assert!(gone.contains(&PathBuf::from("old-00.log")) && gone.contains(&PathBuf::from("old-05.log")));
        assert!(!gone.contains(&PathBuf::from("old-06.log")));
        assert!(rotation(vec![(at(1), PathBuf::from("a.log"))], 20).is_empty());
        assert_eq!(rotation(vec![(at(1), PathBuf::from("a.log"))], 1), [PathBuf::from("a.log")]);
    }

    #[test]
    fn code_refs() {
        assert!(code_ref_shape("refs/heads/feature/x"));
        assert!(code_ref_shape("refs/tags/v0.1.0-rc.1"));
        for bad in ["master", "refs/heads/", "refs/remotes/o/x", "refs/heads/a b", "refs/heads/a;b"] {
            assert!(!code_ref_shape(bad), "{bad}");
        }
    }
}
