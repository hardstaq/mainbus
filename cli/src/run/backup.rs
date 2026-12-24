//! `mainbus backup` and `mainbus restore`: what the backups page
//! (https://docs.hardstaq.com/mainbus/backups.html) does by hand in "Before the cycle" and
//! "Restore", as two
//! verbs of the frame. The frame holds the lock, the Lease, the stage and
//! the typed name and code; the cluster work is scripts/mainbus-backup.py
//! and scripts/mainbus-restore.py, run through uv with the environment's
//! kubeconfig and kubectl, their exit status passed through as test-full's
//! is.
//!
//! The frame forms, as the CLI passes them:
//! - `backup <env> [--dry-run]`
//! - `restore <env> [--from V] [--force] [--prod] [--dry-run]`
//!
//! A dry run takes no lock and asks nothing: the script reads the cluster
//! and prints what it would change.
//!
//! What restore shows before its question is what it restores: the preview
//! writes its choice (the old server, the backup of every claim) to a file in
//! a private directory of this run, and the run after the question refuses
//! at its step 0, with nothing changed, when its own choice differs.
//!
//! Exit status, as the scripts have it: 0 done; 1 a change or a wait failed
//! (rerun it); 2 refused, nothing changed: the frame's own refusals (the
//! lock or the Lease held elsewhere, stage prod without --prod, a name or a
//! code not typed, a preview that refused) are 2 too, so that 1 always says
//! the environment may be changed midway; 129, 130 and 143 after a signal.

use std::fs::DirBuilder;
use std::os::unix::fs::DirBuilderExt;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use super::{Exit, Run, Step, fail};

/// An old server's name as `--from` takes it: `platform-<8 hex>` or the 8
/// hex digits alone, lower case, as the gateway lists them.
pub fn server_name(v: &str) -> bool {
    let id = v.strip_prefix("platform-").unwrap_or(v);
    id.len() == 8 && id.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn need_kubectl(run: &Run) -> Step {
    if super::lease::kubectl_path(run).is_none() {
        return fail(format!("mainbus {}: no kubectl: mainbus tools -e {} installs the pinned one.", run.cmd, run.env));
    }
    Ok(())
}

/// `uv run --quiet python -I <file> --env <env> <args>`, with the
/// environment's kubeconfig, kubectl and stage, and extra_env. Its exit
/// status is the run's.
fn script(run: &Run, file: &str, args: &[String], extra_env: &[(&str, String)]) -> Step {
    super::stopped()?;
    let mut c = run.command("uv");
    c.args(["run", "--quiet", "python", "-I", file, "--env", &run.env]).args(args);
    c.env("KUBECONFIG", run.loc.get("kubeconfig"));
    if let Some(k) = super::lease::kubectl_path(run) {
        c.env("MAINBUS_KUBECTL", k);
    }
    c.env("MAINBUS_STAGE", run.read_stage().stage);
    for (k, v) in extra_env {
        c.env(k, v);
    }
    let st = c.status().map_err(|e| {
        eprintln!("mainbus {}: cannot run uv: {e}", run.cmd);
        Exit(127)
    })?;
    super::interrupted(st)?;
    match super::code(st) {
        0 => Ok(()),
        n => Err(Exit(n)),
    }
}

const BACKUP: &str = "scripts/mainbus-backup.py";
const RESTORE: &str = "scripts/mainbus-restore.py";

/// A step before any change: its failure (the frame's exit 1, or a
/// preview's) is a refusal, exit 2. A signal's status passes through.
fn before_any_change<T>(r: Step<T>) -> Step<T> {
    r.map_err(|e| if e == Exit(1) { Exit(2) } else { e })
}

/// The frame's refusal of a verb's arguments or stage: said, exit 2.
fn refuse<T>(msg: impl std::fmt::Display) -> Step<T> {
    before_any_change(fail(msg))
}

/// A private directory of this run (mode 0700, never an existing one),
/// removed when the run ends: the preview's choice is written there.
struct PlanDir {
    dir: PathBuf,
}

impl PlanDir {
    fn new() -> Step<PlanDir> {
        let base = std::env::temp_dir();
        for _ in 0..8 {
            let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.subsec_nanos());
            let dir = base.join(format!("mainbus-restore-{}-{nanos}", std::process::id()));
            match DirBuilder::new().mode(0o700).create(&dir) {
                Ok(()) => return Ok(PlanDir { dir }),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {}
                Err(e) => {
                    return fail(format!(
                        "mainbus restore: cannot make a private directory under {} for the preview's choice: {e}. Nothing was changed.",
                        base.display()
                    ));
                }
            }
        }
        fail("mainbus restore: cannot make a private directory for the preview's choice. Nothing was changed.")
    }

    fn plan(&self) -> String {
        self.dir.join("plan.json").to_string_lossy().into_owned()
    }
}

impl Drop for PlanDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// `backup <env> [--dry-run]`: no question on any stage, it changes no data.
pub fn backup(run: &mut Run, args: Vec<String>) -> Step {
    let mut dry_run = false;
    for a in args {
        match a.as_str() {
            "--dry-run" => dry_run = true,
            _ => return refuse(format!("Unknown argument to backup: {a}")),
        }
    }
    before_any_change(need_kubectl(run))?;
    if dry_run {
        run.read_only = true;
        return script(run, BACKUP, &["--dry-run".to_string()], &[]);
    }
    before_any_change(run.lock_environment())?;
    script(run, BACKUP, &[], &[])
}

/// `restore <env> [--from V] [--force] [--prod] [--dry-run]`: it deletes
/// the platform database, so the name and the code are asked after a
/// preview, unless --force (never on stage prod, which also needs --prod).
pub fn restore(run: &mut Run, args: Vec<String>) -> Step {
    let (mut from, mut force, mut prod, mut dry_run) = (None, false, false, false);
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--from" => {
                let Some(v) = it.next() else { return refuse("restore: --from needs a value") };
                from = Some(v);
            }
            "--force" => force = true,
            "--prod" => prod = true,
            "--dry-run" => dry_run = true,
            _ => return refuse(format!("Unknown argument to restore: {a}")),
        }
    }
    if let Some(v) = &from
        && !server_name(v)
    {
        return refuse(format!(
            "mainbus restore: --from '{v}' is a server name, platform-<8 hex> or <8 hex> (gateway lsf gateway:db lists them)."
        ));
    }
    let st = run.read_stage();
    if !st.production.is_empty() && !prod && !dry_run {
        return refuse(format!(
            "mainbus restore: refused on {}: it deletes the platform database and replaces data with the backups. Pass --prod to restore there; the name and the code are still asked.",
            st.production
        ));
    }
    run.prod_ignores_force(&st, &mut force);
    before_any_change(need_kubectl(run))?;
    let from_args: Vec<String> = from.map(|v| vec!["--from".to_string(), v]).unwrap_or_default();
    let mut preview = from_args.clone();
    preview.push("--dry-run".to_string());
    // Every call of the script gets it, the preview too: the script refuses
    // stage prod without it.
    let extra: Vec<(&str, String)> = if prod { vec![("MAINBUS_RESTORE_PROD", "yes".to_string())] } else { vec![] };
    if dry_run {
        run.read_only = true;
        return script(run, RESTORE, &preview, &extra);
    }
    before_any_change(run.lock_environment())?;
    if force {
        return script(run, RESTORE, &from_args, &extra);
    }
    // What it will restore, shown before the question; a refusal or a
    // failure here ends the run, nothing asked, with exit 2: a preview
    // changes nothing. The run after the question restores that, or
    // refuses.
    let dir = before_any_change(PlanDir::new())?;
    let plan = dir.plan();
    preview.extend(["--plan-out".to_string(), plan.clone()]);
    before_any_change(script(run, RESTORE, &preview, &extra))?;
    let whom = if st.production.is_empty() { format!("environment {}", run.env) } else { st.production.clone() };
    let headline = format!(
        "mainbus restore DELETES the platform database of {whom}, PURGES its archive in the backup store (gateway:db/platform-<NEW>), and replaces the database, and the data of Forgejo, Vaultwarden and the customer volumes, with the backups listed above."
    );
    before_any_change(run.confirm_destroy(&st, &headline, "mainbus restore"))?;
    let mut real = from_args;
    real.extend(["--plan".to_string(), plan]);
    script(run, RESTORE, &real, &extra)
}

#[cfg(test)]
mod tests {
    use super::{Exit, before_any_change, server_name};

    #[test]
    fn refusals_before_any_change_are_2() {
        assert_eq!(before_any_change::<()>(Err(Exit(1))), Err(Exit(2)));
        for kept in [2, 3, 129, 130, 143] {
            assert_eq!(before_any_change::<()>(Err(Exit(kept))), Err(Exit(kept)), "{kept}");
        }
        assert_eq!(before_any_change(Ok(7)), Ok(7));
    }

    #[test]
    fn server_names() {
        for ok in ["platform-0a1b2c3d", "0a1b2c3d"] {
            assert!(server_name(ok), "{ok}");
        }
        for bad in ["platform-0A1B2C3D", "platform-0a1b2c3", "x", "-x", "0a1b2c3d;id", "", "platform-", "0a1b2c3d0"] {
            assert!(!server_name(bad), "{bad}");
        }
    }
}
