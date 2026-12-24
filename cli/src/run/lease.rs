//! The Lease flux-system/mainbus-run of an environment. A
//! second workstation, or a runner elsewhere, does not see this host's
//! lock, so while the environment's cluster answers the run also holds this
//! Lease (coordination.k8s.io), taken with `kubectl create`, which fails if
//! it exists, renewed every MAINBUS_LEASE_RENEW_SECONDS (60) and deleted at
//! exit. Where the cluster does not answer (the first `up`, break-glass with
//! the API down) the host lock is all there is, and the run says so; the
//! renewal takes the Lease as soon as the API answers. A Lease another host
//! renewed in the last 5 minutes refuses the run; an older one refuses it
//! unless BREAK_LOCK=yes and the typed name and code. A Lease left under this host's
//! lock is taken over: holding that lock, no run of this host can still be
//! using it (`stop` leaves one behind, its API gone before the exit could
//! delete it). Which lock a Lease was taken under is its annotation
//! mainbus.hardstaq.com/lock, the machine id and the lock file
//! (lock::lock_key), never the hostname alone: two machines may share a
//! hostname, and a Lease of another machine is never taken over.
//!
//! Everything goes through the pinned kubectl as a program, with short
//! timeouts, so a cluster that does not answer cannot hold the run up. The
//! JSON is written by json_string, bash's few lines; nothing parses JSON:
//! what is read comes back through jsonpath fields.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Duration;

use super::{Exit, Run, Step, clock, fail, interrupted, lock};

/// What a run reads of the Lease, separated by |, which none of them holds.
pub const FIELDS: &str = r#"jsonpath={.spec.holderIdentity}{"|"}{.spec.renewTime}{"|"}{.spec.acquireTime}{"|"}{.metadata.resourceVersion}{"|"}{.metadata.annotations.mainbus\.hardstaq\.com/command}{"|"}{.metadata.annotations.mainbus\.hardstaq\.com/lock}"#;

/// bash's json_string: backslashes, then double quotes, escaped.
pub fn json_string(s: &str) -> String {
    format!("\"{}\"", s.replace('\\', "\\\\").replace('"', "\\\""))
}

/// Who holds the Lease, and since when.
#[derive(Clone, Debug)]
pub struct Holder {
    pub holder: String,
    pub acquired: String,
    pub started: String,
    pub command: String,
    pub checkout: String,
    /// lock::lock_key: the machine and the lock file this run holds.
    pub lock: String,
}

impl Holder {
    /// The Lease as JSON, renewed now; with a resourceVersion for a
    /// replace, which the API server refuses if the Lease changed since it
    /// was read.
    pub fn manifest(&self, version: Option<&str>, renewed: &str) -> String {
        let version = version.map(|v| format!("\"resourceVersion\":{},", json_string(v))).unwrap_or_default();
        format!(
            "{{\"apiVersion\":\"coordination.k8s.io/v1\",\"kind\":\"Lease\",\"metadata\":{{\"name\":\"mainbus-run\",\
             \"namespace\":\"flux-system\",{version}\"annotations\":{{\
             \"mainbus.hardstaq.com/command\":{},\"mainbus.hardstaq.com/started\":{},\
             \"mainbus.hardstaq.com/checkout\":{},\"mainbus.hardstaq.com/lock\":{}}}}},\"spec\":{{\
             \"holderIdentity\":{},\"leaseDurationSeconds\":300,\
             \"acquireTime\":\"{}\",\"renewTime\":\"{renewed}\"}}}}\n",
            json_string(&self.command),
            json_string(&self.started),
            json_string(&self.checkout),
            json_string(&self.lock),
            json_string(&self.holder),
            self.acquired,
        )
    }

    /// The renewal's JSON patch: it tests holder and acquireTime first, so
    /// it never renews another run's Lease.
    pub fn patch(&self, renewed: &str) -> String {
        format!(
            "[{{\"op\":\"test\",\"path\":\"/spec/holderIdentity\",\"value\":{}}},\
             {{\"op\":\"test\",\"path\":\"/spec/acquireTime\",\"value\":\"{}\"}},\
             {{\"op\":\"replace\",\"path\":\"/spec/renewTime\",\"value\":\"{renewed}\"}}]",
            json_string(&self.holder),
            self.acquired
        )
    }
}

fn now_micro() -> String {
    let (s, us) = clock::now();
    clock::micro(s, us)
}

/// One kubectl call's outcome.
struct Out {
    ok: bool,
    stdout: String,
    stderr: String,
    status: Option<std::process::ExitStatus>,
}

/// The Lease's side of one run, shared with its renewal thread.
struct Api {
    kubectl: PathBuf,
    kubeconfig: String,
    resumed: bool,
    env: String,
    cmd: String,
    me: Holder,
}

impl Api {
    /// `timeout 15 kubectl --kubeconfig <it> --request-timeout=5s args`,
    /// fd 9 closed: kubectl has no business holding the host lock.
    fn kubectl(&self, args: &[&str], stdin: Option<&str>) -> Out {
        let mut c = super::child(self.resumed, "sh");
        c.args(["-c", "exec 9<&- && exec \"$@\"", "sh", "timeout", "15"]);
        c.arg(&self.kubectl).arg("--kubeconfig").arg(&self.kubeconfig).arg("--request-timeout=5s").args(args);
        c.stdin(if stdin.is_some() { Stdio::piped() } else { Stdio::null() });
        c.stdout(Stdio::piped()).stderr(Stdio::piped());
        let fail = |e: std::io::Error| Out { ok: false, stdout: String::new(), stderr: e.to_string(), status: None };
        let mut p = match c.spawn() {
            Ok(p) => p,
            Err(e) => return fail(e),
        };
        if let (Some(text), Some(mut w)) = (stdin, p.stdin.take()) {
            let _ = w.write_all(text.as_bytes());
        }
        match p.wait_with_output() {
            Ok(o) => Out {
                ok: o.status.success(),
                stdout: String::from_utf8_lossy(&o.stdout).into_owned(),
                stderr: String::from_utf8_lossy(&o.stderr).into_owned(),
                status: Some(o.status),
            },
            Err(e) => fail(e),
        }
    }

    /// The API answers. At the start (renew false) a kubectl call stopped
    /// by a signal stops the run (interrupted).
    fn ready(&self, renew: bool) -> Step<bool> {
        self.checked(renew, self.kubectl(&["get", "--raw", "/readyz"], None)).map(|o| o.ok)
    }

    fn replace(&self, version: &str, renew: bool) -> Step<bool> {
        let o = self.kubectl(&["replace", "-f", "-"], Some(&self.me.manifest(Some(version), &now_micro())));
        self.checked(renew, o).map(|o| o.ok)
    }

    /// At the start, a call ended by a signal, or one the watcher recorded
    /// meanwhile, ends the run (130, 143 or 129) before anything changes.
    fn checked(&self, renew: bool, o: Out) -> Step<Out> {
        if !renew {
            match o.status {
                Some(st) => interrupted(st)?,
                None => super::stopped()?,
            }
        }
        Ok(o)
    }

    /// Takes the Lease. Start (renew false) refuses the run when another
    /// holds it; the renewal (renew true) warns once and never stops the
    /// run: Ok(false) when it could not.
    fn take(&self, renew: bool, warned: &mut bool, run: Option<&Run>) -> Step<bool> {
        let env = &self.env;
        // A holder without a host says nothing about where its run is.
        if lock::hostname().is_empty() {
            if renew {
                return Ok(false);
            }
            return fail(format!(
                "This host has no hostname (/proc/sys/kernel/hostname): the Lease flux-system/mainbus-run of {env} would not say where this run is. Set one; nothing was changed."
            ));
        }
        let made = self.kubectl(&["create", "-f", "-"], Some(&self.me.manifest(None, &now_micro())));
        let made = self.checked(renew, made)?;
        if made.ok {
            eprintln!("Took the Lease flux-system/mainbus-run of {env} as {}.", self.me.holder);
            return Ok(true);
        }
        let err = made.stderr.trim_end_matches('\n');
        if err.contains("namespaces \"flux-system\" not found") {
            if !renew {
                eprintln!("The cluster of {env} has no flux-system yet: the host lock only.");
            }
            return Ok(true);
        }
        if !err.contains("AlreadyExists") {
            if renew {
                return Ok(false);
            }
            return fail(format!("Could not take the Lease flux-system/mainbus-run of {env}: {err}"));
        }
        let got = self.kubectl(&["-n", "flux-system", "get", "lease", "mainbus-run", "-o", FIELDS], None);
        let got = self.checked(renew, got)?;
        if !got.ok {
            if renew {
                return Ok(false);
            }
            let said = format!("{}{}", got.stdout, got.stderr);
            return fail(format!(
                "Could not read the Lease flux-system/mainbus-run of {env}: {}",
                said.trim_end_matches('\n')
            ));
        }
        let line = got.stdout.lines().next().unwrap_or("");
        let mut f = line.splitn(6, '|');
        let mut next = || f.next().unwrap_or("").to_string();
        let (holder, renewed, acquired, version, command, taken_under) =
            (next(), next(), next(), next(), next(), next());
        if holder == self.me.holder && acquired == self.me.acquired {
            return Ok(true);
        }
        // The age of its last renewal: renewTime, else acquireTime. Neither
        // set or readable: as old as it gets, stale.
        let stamp = if renewed.is_empty() { &acquired } else { &renewed };
        let since = clock::parse(stamp).unwrap_or(0);
        let age = clock::now().0 - since;
        // Taken under the lock this run holds: the same machine, the same
        // lock file. The same hostname alone is not enough.
        if !self.me.lock.is_empty() && taken_under == self.me.lock {
            if self.replace(&version, renew)? {
                eprintln!(
                    "Took over the Lease left by {holder} ({command}, renewed {age}s ago): this run holds this host's lock, so that run has ended."
                );
                return Ok(true);
            }
            if renew {
                return Ok(false);
            }
            return fail(format!(
                "The Lease flux-system/mainbus-run of {env} changed while it was taken over: try again."
            ));
        }
        if renew {
            if !*warned {
                eprintln!(
                    "WARNING: the Lease flux-system/mainbus-run of {env} is held by {holder} ({command}, renewed {age}s ago): another controller may be changing {env}."
                );
            }
            *warned = true;
            return Ok(false);
        }
        if age < 300 {
            eprintln!(
                "Another controller is changing environment {env}: {holder}, {command}, renewed {age}s ago (Lease flux-system/mainbus-run)."
            );
            return fail("Wait for it to finish.");
        }
        eprintln!(
            "The Lease flux-system/mainbus-run of {env} is stale: {holder}, {command}, last renewed {age}s ago (more than 5 minutes)."
        );
        if super::var("BREAK_LOCK").as_deref() != Some("yes") {
            return fail(format!(
                "Its run has probably died. If {holder} is not changing {env} any more: run the same command again, its flags included, with --break-lock added, as mainbus {} -e {env} ... --break-lock (asks to type the environment's name and then a code).",
                self.cmd
            ));
        }
        let run = run.ok_or(Exit(1))?;
        run.confirm_code(
            &format!(
                "mainbus BREAKS the Lease of environment {env} held by {holder} ({command}, renewed {age}s ago): make sure no run of theirs is still going."
            ),
            "",
        )?;
        if !self.replace(&version, false)? {
            return fail("The Lease changed while it was being broken: nothing was done, try again.");
        }
        eprintln!("Broke the Lease of {holder}: this run holds it now.");
        Ok(true)
    }

    /// One renewal: renewTime moves on; when that fails and the API
    /// answers, the Lease is taken again (it is gone after a down and an up,
    /// or was never taken: the first install).
    fn renew(&self, warned: &mut bool) {
        let patch = self.me.patch(&now_micro());
        if self.kubectl(&["-n", "flux-system", "patch", "lease", "mainbus-run", "--type=json", "-p", &patch], None).ok {
            return;
        }
        if !matches!(self.ready(true), Ok(true)) {
            return;
        }
        let _ = self.take(true, warned, None);
    }
}

/// The renewal thread's stop: set under the mutex the thread holds for a
/// whole renewal, so the release never runs beside one.
#[derive(Default)]
struct Stop {
    stopped: Mutex<bool>,
    wake: Condvar,
}

pub struct Lease {
    api: Arc<Api>,
    stop: Arc<Stop>,
}

impl Lease {
    /// Stops the renewal, deletes the Lease if it is still this run's.
    /// Every step may fail (after a down there is no cluster to ask).
    pub fn release(self) {
        if let Ok(mut s) = self.stop.stopped.lock() {
            *s = true;
            self.stop.wake.notify_all();
        }
        let api = &self.api;
        if !Path::new(&api.kubeconfig).is_file() {
            return;
        }
        let got = api.kubectl(
            &[
                "-n",
                "flux-system",
                "get",
                "lease",
                "mainbus-run",
                "-o",
                "jsonpath={.spec.holderIdentity}{\"\\t\"}{.spec.acquireTime}",
            ],
            None,
        );
        if got.ok
            && got.stdout == format!("{}\t{}", api.me.holder, api.me.acquired)
            && api.kubectl(&["-n", "flux-system", "delete", "lease", "mainbus-run"], None).ok
        {
            // stderr may be gone with the terminal (SIGHUP): never a panic.
            let _ = writeln!(std::io::stderr(), "Released the Lease flux-system/mainbus-run of {}.", api.env);
        }
    }
}

/// The release's pinned kubectl when environment.yml names a release; None
/// when bin_dir is empty so Path::new("").join("kubectl") never resolves to
/// a relative ./kubectl in the checkout root.
fn pinned_kubectl(bin_dir: &str) -> Option<PathBuf> {
    (!bin_dir.is_empty()).then(|| Path::new(bin_dir).join("kubectl"))
}

/// kubectl as the Lease and backup verbs find it: MAINBUS_KUBECTL, else the
/// release's pinned one, else the one on PATH.
pub fn kubectl_path(run: &Run) -> Option<PathBuf> {
    let pinned = pinned_kubectl(run.loc.get("bin_dir"));
    super::var("MAINBUS_KUBECTL")
        .map(PathBuf::from)
        .or_else(|| pinned.filter(|p| super::executable(p)))
        .or_else(|| super::which("kubectl"))
}

/// Renewal period in seconds from MAINBUS_LEASE_RENEW_SECONDS: positive
/// integer, else 60 so 0 never spins the renewal thread in a tight loop.
fn renew_interval(raw: Option<&str>) -> u64 {
    raw.and_then(|s| s.parse::<u64>().ok()).filter(|&n| n > 0).unwrap_or(60)
}

impl Run {
    /// The Lease, after the host lock: MAINBUS_KUBECTL, else the release's
    /// pinned kubectl, else one on PATH; none, the host lock only.
    pub fn platform_lock(&mut self) -> Step {
        let Some(kubectl) = kubectl_path(self) else {
            eprintln!("No kubectl (mainbus tools): this run holds the host lock only, no Lease.");
            return Ok(());
        };
        let (secs, _) = clock::now();
        let api = Arc::new(Api {
            kubectl,
            kubeconfig: self.loc.get("kubeconfig").to_string(),
            resumed: self.resumed,
            env: self.env.clone(),
            cmd: self.cmd.clone(),
            me: Holder {
                holder: lock::identity(),
                acquired: now_micro(),
                started: clock::seconds(secs),
                command: format!("mainbus {} {}", self.cmd, self.env),
                checkout: self.root.display().to_string(),
                lock: lock::lock_key(&lock::path(&self.env)),
            },
        });
        let stop = Arc::new(Stop::default());
        self.lease = Some(Lease { api: Arc::clone(&api), stop: Arc::clone(&stop) });
        if Path::new(&api.kubeconfig).is_file() && api.ready(false)? {
            api.take(false, &mut false, Some(self))?;
        } else {
            eprintln!(
                "The cluster of {} does not answer: this run holds the host lock only, no Lease (first install or break-glass); it takes the Lease once the API answers.",
                self.env
            );
        }
        // A signal during these calls stops the run here, before anything
        // changes (the Lease is released at exit).
        super::stopped()?;
        let every = renew_interval(super::var("MAINBUS_LEASE_RENEW_SECONDS").as_deref());
        thread::spawn(move || {
            let mut warned = false;
            let Ok(mut stopped) = stop.stopped.lock() else { return };
            loop {
                let Ok((s, _)) = stop.wake.wait_timeout_while(stopped, Duration::from_secs(every), |s| !*s) else {
                    return;
                };
                stopped = s;
                if *stopped {
                    return;
                }
                api.renew(&mut warned);
            }
        });
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn holder() -> Holder {
        Holder {
            holder: "op@ws".to_string(),
            acquired: "2026-11-25T09:08:07.000042Z".to_string(),
            started: "2026-11-25T09:08:07Z".to_string(),
            command: "mainbus up hlab".to_string(),
            checkout: "/w/main \"bus\"\\x".to_string(),
            lock: "1a98:/tmp/mainbus-hlab.lock".to_string(),
        }
    }

    #[test]
    fn json_string_as_bash() {
        assert_eq!(json_string(r#"a"b\c"#), r#""a\"b\\c""#);
        assert_eq!(json_string(""), "\"\"");
    }

    // What bin/mainbus's lease_manifest printed for these values, byte for
    // byte (bash 5.3, the printf lines of lease_manifest), with the
    // annotation mainbus.hardstaq.com/lock it did not have.
    const BASH_CREATE: &str = concat!(
        r#"{"apiVersion":"coordination.k8s.io/v1","kind":"Lease","metadata":{"name":"mainbus-run","namespace":"flux-system","annotations":{"mainbus.hardstaq.com/command":"mainbus up hlab","mainbus.hardstaq.com/started":"2026-11-25T09:08:07Z","mainbus.hardstaq.com/checkout":"/w/main \"bus\"\\x","mainbus.hardstaq.com/lock":"1a98:/tmp/mainbus-hlab.lock"}},"spec":{"holderIdentity":"op@ws","leaseDurationSeconds":300,"acquireTime":"2026-11-25T09:08:07.000042Z","renewTime":"2026-11-25T09:09:07.000001Z"}}"#,
        "\n"
    );
    const BASH_REPLACE: &str = concat!(
        r#"{"apiVersion":"coordination.k8s.io/v1","kind":"Lease","metadata":{"name":"mainbus-run","namespace":"flux-system","resourceVersion":"7","annotations":{"mainbus.hardstaq.com/command":"mainbus up hlab","mainbus.hardstaq.com/started":"2026-11-25T09:08:07Z","mainbus.hardstaq.com/checkout":"/w/main \"bus\"\\x","mainbus.hardstaq.com/lock":"1a98:/tmp/mainbus-hlab.lock"}},"spec":{"holderIdentity":"op@ws","leaseDurationSeconds":300,"acquireTime":"2026-11-25T09:08:07.000042Z","renewTime":"2026-11-25T09:09:07.000001Z"}}"#,
        "\n"
    );
    const BASH_PATCH: &str = r#"[{"op":"test","path":"/spec/holderIdentity","value":"op@ws"},{"op":"test","path":"/spec/acquireTime","value":"2026-11-25T09:08:07.000042Z"},{"op":"replace","path":"/spec/renewTime","value":"2026-11-25T09:09:07.000001Z"}]"#;

    #[test]
    fn manifest_and_patch_as_bash_wrote_them() {
        let h = holder();
        assert_eq!(h.manifest(None, "2026-11-25T09:09:07.000001Z"), BASH_CREATE);
        assert_eq!(h.manifest(Some("7"), "2026-11-25T09:09:07.000001Z"), BASH_REPLACE);
        assert_eq!(h.patch("2026-11-25T09:09:07.000001Z"), BASH_PATCH);
    }

    #[test]
    fn the_fields_read() {
        assert!(FIELDS.starts_with("jsonpath={.spec.holderIdentity}{\"|\"}"));
        assert!(FIELDS.ends_with(
            r#"{.metadata.annotations.mainbus\.hardstaq\.com/command}{"|"}{.metadata.annotations.mainbus\.hardstaq\.com/lock}"#
        ));
    }

    #[test]
    fn renew_interval_rejects_zero_and_garbage() {
        for raw in [None, Some(""), Some("0"), Some("abc"), Some("-5")] {
            assert_eq!(renew_interval(raw), 60, "{raw:?}");
        }
        assert_eq!(renew_interval(Some("15")), 15);
    }

    #[test]
    fn empty_bin_dir_has_no_pinned_kubectl() {
        assert_eq!(pinned_kubectl(""), None);
        assert_eq!(pinned_kubectl("/opt/mainbus/bin"), Some(PathBuf::from("/opt/mainbus/bin/kubectl")));
    }
}
