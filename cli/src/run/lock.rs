//! The host lock: one run at a time per environment, from whichever
//! checkout, worktree or Unix user of this machine
//! (https://docs.hardstaq.com/mainbus/local-environment.html#one-run-at-a-time): two
//! overlapping runs can destroy each other's VMs.
//!
//! `${MAINBUS_LOCK_DIR:-/tmp}/mainbus-<env>.lock`, shared with the CI
//! runner of another user: created mode 0666 only when missing, then opened
//! read-only, never with O_CREAT on an existing file (fs.protected_regular
//! refuses that in a sticky directory for a file another user created);
//! flock(2), non-blocking. Any user of the machine can hold it: it guards
//! against mistakes, not against the machine's users.
//!
//! The lock lives as long as the run's children. bash's `exec 9<` hands
//! the locked descriptor to ansible-playbook and every script a run starts,
//! so a killed bin/mainbus leaves its lock held until its playbook ends.
//! Rust opens files close-on-exec, so a lock of the frame's own File would
//! end with the frame and let a second run start beside an orphaned
//! playbook. The frame therefore takes the lock the way bash does: it runs
//! itself again under RELOCK, a shell that opens the lock as fd 9, takes it
//! and execs this binary with the same arguments and pid. fd 9 is then an
//! inherited, locked open file description that every child gets too
//! (Rust's Command closes no descriptor it did not open), and the second
//! pass checks that fd 9 is the lock and that the lock is held before it
//! goes on. No unsafe, no crate.

use std::env;
use std::fs::{self, File, OpenOptions, TryLockError};
use std::io::Write;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;

use super::{Run, Step, clock, fail};

/// How the first pass tells the second which lock it went for: `<pid>:<path>`,
/// and `busy:<pid>:<path>` when RELOCK found it held. The pid is the run's
/// own (exec keeps it), so a value inherited from another run means nothing.
pub const FRAME_LOCK: &str = "MAINBUS_FRAME_LOCK";

/// $1 the lock, then the program and its arguments. SIGINT, SIGTERM and
/// SIGHUP are ignored from here on (mod.rs, "Signals"): ignored, they are
/// inherited across the exec, and each child gets them back.
pub const RELOCK: &str = r#"exec 9<"$1" || exit 1
shift
flock --nonblock 9 || MAINBUS_FRAME_LOCK="busy:$MAINBUS_FRAME_LOCK"
trap '' INT TERM HUP
exec "$@""#;

pub fn path(env: &str) -> PathBuf {
    let dir = super::var("MAINBUS_LOCK_DIR").unwrap_or_else(|| "/tmp".to_string());
    Path::new(&dir).join(format!("mainbus-{env}.lock"))
}

fn pid() -> u32 {
    std::process::id()
}

/// This process is the second pass, after RELOCK.
pub fn resumed() -> bool {
    let Ok(v) = env::var(FRAME_LOCK) else { return false };
    v.strip_prefix("busy:").unwrap_or(&v).starts_with(&format!("{}:", pid()))
}

/// The lock is held by someone: a fresh open file description cannot take
/// it. A file that does not open counts as held, as bash's `! (exec 8<
/// && flock --nonblock 8)` has it.
pub fn held(lock: &Path) -> bool {
    match File::open(lock) {
        Ok(f) => matches!(f.try_lock(), Err(TryLockError::WouldBlock)),
        Err(_) => true,
    }
}

/// True in a child of the run holding this environment's lock: the
/// variables it exported name this environment and a live pid, the lock
/// file names that pid, and the lock is held.
pub fn inside_lock_holder(env: &str, lock: &Path) -> Option<String> {
    let holder = super::var("MAINBUS_LOCK_PID")?;
    if super::var("MAINBUS_LOCK_ENV").as_deref() != Some(env)
        || !holder.bytes().all(|b| b.is_ascii_digit())
        || holder == pid().to_string()
        || !Path::new(&format!("/proc/{holder}")).exists()
    {
        return None;
    }
    let text = fs::read_to_string(lock).ok()?;
    let named = text.lines().any(|l| l.starts_with(&format!("pid {holder}, ")));
    (named && held(lock)).then_some(holder)
}

/// The line a held lock file says, for the run it refuses.
pub fn holder_line(pid: u32, cmd: &str, who: &str, root: &Path, since: i64) -> String {
    format!("pid {pid}, mainbus {cmd}, by {who}, from {}, since {}\n", root.display(), clock::seconds(since))
}

/// user@host, as `$(id -un)@$(uname -n)`.
pub fn identity() -> String {
    let user = Command::new("id")
        .arg("-un")
        .output()
        .ok()
        .filter(|o| o.status.success())
        .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
        .unwrap_or_else(|| "unknown".to_string());
    format!("{user}@{}", hostname())
}

/// This host's systemd machine id (/etc/machine-id, else dbus's copy):
/// 32 hex digits, unique per installation where the hostname need not be.
/// Empty when there is none.
pub fn machine_id() -> String {
    ["/etc/machine-id", "/var/lib/dbus/machine-id"]
        .iter()
        .filter_map(|f| fs::read_to_string(f).ok())
        .map(|s| s.trim().to_string())
        .find(|s| s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit()))
        .unwrap_or_default()
}

/// What this host's lock covers, as the Lease records it: the machine id
/// and the lock file, `<machine-id>:<path>`. A Lease with the same value was
/// taken under this very lock, which this run now holds; empty (no machine
/// id) matches nothing.
pub fn lock_key(lock: &Path) -> String {
    let id = machine_id();
    if id.is_empty() {
        return String::new();
    }
    let path = fs::canonicalize(lock).unwrap_or_else(|_| lock.to_path_buf());
    format!("{id}:{}", path.display())
}

pub fn hostname() -> String {
    fs::read_to_string("/proc/sys/kernel/hostname").map(|h| h.trim().to_string()).unwrap_or_default()
}

/// The lock file is the one fd 9 holds: the same inode, a regular file.
fn fd9_is(lock: &Path) -> bool {
    match (fs::metadata("/proc/self/fd/9"), fs::symlink_metadata(lock)) {
        (Ok(fd), Ok(file)) => file.is_file() && fd.dev() == file.dev() && fd.ino() == file.ino(),
        _ => false,
    }
}

impl Run {
    /// Takes the environment's host lock (and the Lease, lease.rs), once
    /// per run; a child of the run that holds it takes neither.
    pub fn lock_environment(&mut self) -> Step {
        if self.locked {
            return Ok(());
        }
        self.locked = true;
        let lock = path(&self.env);
        let me = format!("{}:{}", pid(), lock.display());
        match env::var(FRAME_LOCK) {
            Ok(v) if v == format!("busy:{me}") => {
                let text = fs::read_to_string(&lock).unwrap_or_default();
                eprintln!("Another mainbus run is changing environment {}: {}", self.env, text.trim_end_matches('\n'));
                return fail(format!("Wait for it to finish (lock: {}).", lock.display()));
            }
            Ok(v) if v == me => return self.locked_by_fd9(&lock),
            _ => {}
        }
        if let Some(holder) = inside_lock_holder(&self.env, &lock) {
            eprintln!("Under run {holder}, which holds the lock of {}.", self.env);
            return Ok(());
        }
        let meta = fs::symlink_metadata(&lock);
        if meta.as_ref().is_ok_and(|m| !m.is_file()) {
            return fail(format!(
                "The lock {} is not a regular file. Remove it if no mainbus run is going on.",
                lock.display()
            ));
        }
        // Created only when missing (O_EXCL), mode 0666 whatever the umask.
        if meta.is_err() && OpenOptions::new().write(true).create_new(true).mode(0o666).open(&lock).is_ok() {
            let _ = fs::set_permissions(&lock, fs::Permissions::from_mode(0o666));
        }
        if File::open(&lock).is_err() {
            return fail(format!("Cannot open the lock {}.", lock.display()));
        }
        let exe =
            env::current_exe().or_else(|e| fail(format!("mainbus {}: cannot find its own binary: {e}", self.cmd)))?;
        let mut again = super::child(false, "sh");
        again.arg("-c").arg(RELOCK).arg("sh").arg(&lock).arg(exe).arg("run").args(&self.argv);
        again.env(FRAME_LOCK, &me).env("MAINBUS_ROOT", &self.root);
        // The second pass's resolver call is quiet: these say it ran.
        again.envs(self.loc.exports.iter().map(|(k, v)| (k, v)));
        let err = again.exec();
        fail(format!("mainbus {}: cannot take the lock {}: {err}", self.cmd, lock.display()))
    }

    /// The second pass: RELOCK took the lock on fd 9.
    fn locked_by_fd9(&mut self, lock: &Path) -> Step {
        if !fd9_is(lock) || !held(lock) {
            return fail(format!(
                "mainbus {}: fd 9 does not hold the lock {}: refused, nothing was changed.",
                self.cmd,
                lock.display()
            ));
        }
        // From here a signal between two children is recorded, not lost.
        super::watch_signals();
        if fs::metadata(lock).is_ok_and(|m| fs::metadata("/proc/self").is_ok_and(|p| p.uid() == m.uid())) {
            let _ = fs::set_permissions(lock, fs::Permissions::from_mode(0o666));
        }
        // Which environment this run changes, said once, before anything
        // changes: a run on the wrong one is the mistake to catch early.
        let provider = if self.provider.is_empty() { String::new() } else { format!(", provider {}", self.provider) };
        eprintln!("mainbus {}: environment {}{provider}.", self.cmd, self.env);
        // Written without creating the file (protected_regular).
        let line = holder_line(pid(), &self.cmd, &identity(), &self.root, clock::now().0);
        let wrote =
            OpenOptions::new().write(true).truncate(true).open(lock).and_then(|mut f| f.write_all(line.as_bytes()));
        if wrote.is_err() {
            eprintln!("Could not write this run into {} (not writable); the lock holds all the same.", lock.display());
        }
        // What this run starts (scripts/smoke.sh in a drill, the phases of
        // test-full) knows the lock is its own.
        self.export("MAINBUS_LOCK_PID", pid().to_string());
        let env = self.env.clone();
        self.export("MAINBUS_LOCK_ENV", env);
        self.platform_lock()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_holder_line() {
        assert_eq!(
            holder_line(42, "up", "op@ws", Path::new("/w/mainbus"), 1_795_597_687),
            "pid 42, mainbus up, by op@ws, from /w/mainbus, since 2026-11-25T09:08:07Z\n"
        );
    }

    #[test]
    fn relock_takes_fd_9_read_only() {
        assert!(RELOCK.starts_with("exec 9<\"$1\" "));
        assert!(RELOCK.contains("flock --nonblock 9"));
        assert_eq!(RELOCK.matches("9<").count(), 1, "fd 9 opened once, read-only");
    }

    #[test]
    fn held_by_another_description() {
        let dir = std::env::temp_dir().join(format!("mainbus-lock-test-{}", pid()));
        let _ = fs::create_dir_all(&dir);
        let f = dir.join("mainbus-x.lock");
        fs::write(&f, "").unwrap();
        assert!(!held(&f));
        let mine = File::open(&f).unwrap();
        mine.try_lock().unwrap();
        assert!(held(&f));
        drop(mine);
        assert!(!held(&f));
        assert!(held(&dir.join("missing.lock")));
        let _ = fs::remove_dir_all(&dir);
    }
}
