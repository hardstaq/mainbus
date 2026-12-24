//! The run frame (ADR-0043):
//! bin/mainbus's verbs in Rust, reached as the hidden `mainbus run <verb>
//! [environment] [args]`, which takes bin/mainbus's arguments as they are.
//! Its invariants: the host lock
//! (lock.rs), the Lease (lease.rs), the typed codes (confirm.rs), stage
//! prod (stage.rs), one decryption per run (hcloud.rs, aws.rs), the
//! environment by name (here). The playbooks, the resolver and the scripts
//! stay what they are; this starts them.
//!
//! Signals. Once a run holds its lock it ignores SIGINT, SIGTERM and SIGHUP
//! (the re-execution that takes the lock sets that, lock.rs), the way bash
//! defers a trap until its foreground child ends: a Ctrl-C reaches the
//! playbook, which stops, and the frame then releases the Lease and exits
//! 130 (143 for SIGTERM, 129 for SIGHUP, a terminal or SSH session
//! closed). Every child gets the default dispositions back (env
//! --default-signal), so the playbook, scripts/test-full.sh's trap and the
//! code's question all see the signal as they would under bash. A signal
//! that lands while no child of the frame would die of it (between two
//! children, or during a kubectl call, which timeout(1) puts in a process
//! group of its own) is not lost: the frame's watcher (WATCHER), a shell in
//! the frame's process group that traps the three, records it, and the
//! frame stops at its next step with that status (stopped), before the
//! code, the decryption or the playbook. Only a SIGTERM sent to the frame's
//! pid alone, not to its process group, reaches neither: the run then ends
//! when its child ends. A panic still releases the Lease (start).

pub mod aws;
pub mod backup;
pub mod clock;
pub mod confirm;
pub mod hcloud;
pub mod lease;
pub mod locate;
pub mod lock;
pub mod marker;
pub mod playbook;
pub mod stage;
pub mod verbs;
pub mod vpn;

use std::env;
use std::ffi::OsStr;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::panic::{self, AssertUnwindSafe};
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, ExitStatus, Stdio};
use std::sync::atomic::{AtomicI32, Ordering};
use std::thread;

/// The run ends with this exit status; what it had to say is said.
#[derive(Debug, PartialEq, Eq)]
pub struct Exit(pub i32);

pub type Step<T = ()> = Result<T, Exit>;

/// Says msg on stderr and ends the run with status 1.
pub fn fail<T>(msg: impl std::fmt::Display) -> Step<T> {
    eprintln!("{msg}");
    Err(Exit(1))
}

/// The variables a run never hands down: the token variables of the
/// operator's shell (only what this run decrypted reaches a playbook), the
/// lock's hand-over between the two passes (lock.rs), and the Ansible
/// settings of the operator's shell that would defeat what a playbook of this
/// CLI relies on. Every run is a playbook run that may handle a secret (a
/// key on a module's stdin, a token), so none of them is a setting of one
/// command:
/// - ANSIBLE_DEBUG, ANSIBLE_VERBOSITY, ANSIBLE_LOG_VERBOSITY: ansible-core 2.21
///   prints (or logs) a module's arguments, stdin included, and its raw
///   output, whatever no_log says;
/// - ANSIBLE_NO_LOG: true hides what the facts play shows, and a setting that
///   is not the repository's would have a say in what no_log means;
/// - ANSIBLE_ENABLE_TASK_DEBUGGER, ANSIBLE_INJECT_INVOCATION,
///   ANSIBLE_DISPLAY_ARGS_TO_STDOUT: the task's arguments and variables shown
///   to a terminal, or put in each result;
/// - ANSIBLE_RUN_TAGS, ANSIBLE_SKIP_TAGS: ansible-playbook exits 0 having run
///   no task at all (no task of ours carries a tag);
/// - ANSIBLE_CONFIG: names another configuration file in place of the
///   repository's ansible.cfg, where the same settings (tags, no_log,
///   verbosity, roles and library paths) are made;
/// - ANSIBLE_STDOUT_CALLBACK, ANSIBLE_DISPLAY_OK_HOSTS: what the play shows
///   (the logs bucket's facts, which the code is asked after) is not shown.
///
/// ANSIBLE_KEEP_REMOTE_FILES, also a stray setting of this class, is taken
/// out on Hetzner Cloud and AWS only (hcloud.rs, hcloud_export; aws.rs,
/// aws_export).
const NOT_INHERITED: &[&str] = &[
    "HCLOUD_TOKEN",
    "MAINBUS_HCLOUD_FAILOVER_TOKEN",
    // AWS (aws.rs): the keys a run decrypts, and the aws CLI's and the
    // SDKs' credentials, profiles, config files and endpoint of the
    // operator's shell; an AWS playbook loses every AWS_* (aws::strip).
    "MAINBUS_AWS_CLUSTER_READ_ACCESS_KEY_ID",
    "MAINBUS_AWS_CLUSTER_READ_SECRET_ACCESS_KEY",
    "MAINBUS_AWS_CLUSTER_WRITE_ACCESS_KEY_ID",
    "MAINBUS_AWS_CLUSTER_WRITE_SECRET_ACCESS_KEY",
    "MAINBUS_AWS_CLUSTER_FAILOVER_ACCESS_KEY_ID",
    "MAINBUS_AWS_CLUSTER_FAILOVER_SECRET_ACCESS_KEY",
    "MAINBUS_AWS_BACKUP_WRITE_ACCESS_KEY_ID",
    "MAINBUS_AWS_BACKUP_WRITE_SECRET_ACCESS_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_CONFIG_FILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_ENDPOINT_URL",
    lock::FRAME_LOCK,
    "ANSIBLE_DEBUG",
    "ANSIBLE_VERBOSITY",
    "ANSIBLE_LOG_VERBOSITY",
    "ANSIBLE_NO_LOG",
    "ANSIBLE_ENABLE_TASK_DEBUGGER",
    "ANSIBLE_INJECT_INVOCATION",
    "ANSIBLE_DISPLAY_ARGS_TO_STDOUT",
    "ANSIBLE_RUN_TAGS",
    "ANSIBLE_SKIP_TAGS",
    "ANSIBLE_CONFIG",
    "ANSIBLE_STDOUT_CALLBACK",
    "ANSIBLE_DISPLAY_OK_HOSTS",
];

/// A child of the frame: the default signal dispositions back when the
/// frame ignores them (it holds the lock), and none of NOT_INHERITED.
pub fn child(resumed: bool, program: impl AsRef<OsStr>) -> Command {
    let mut c = if resumed {
        let mut c = Command::new("env");
        c.arg("--default-signal=INT,TERM,HUP").arg(program);
        c
    } else {
        Command::new(program)
    };
    for k in NOT_INHERITED {
        c.env_remove(k);
    }
    c
}

/// A child's exit status as the frame's: its code, or 128 and the signal
/// that ended it (130 after a Ctrl-C), as a shell reports it.
pub fn code(status: ExitStatus) -> i32 {
    status.code().or_else(|| status.signal().map(|s| 128 + s)).unwrap_or(1)
}

/// A child that ended on SIGINT, SIGTERM or SIGHUP ends the run the same
/// way: the operator stopped it. So does a signal the watcher recorded
/// meanwhile (stopped).
pub fn interrupted(status: ExitStatus) -> Step {
    match status.signal() {
        Some(s @ (1 | 2 | 15)) => Err(Exit(128 + s)),
        _ => stopped(),
    }
}

/// What the watcher recorded: 128 and the first signal that reached the
/// frame's process group, 0 for none.
static STOPPED: AtomicI32 = AtomicI32::new(0);

/// The watcher: traps SIGINT, SIGTERM and SIGHUP for the frame, which
/// ignores them, and prints each as its exit status; fd 9 closed, so it
/// never holds the lock. cat, which ignores them, ends when the frame does
/// (its stdin is a pipe only the frame holds), and the watcher with it.
/// cat reads the pipe through fd 3: dash (sh on Debian and Ubuntu) gives a
/// background job /dev/null as stdin before `<&0` is read, so cat ended at
/// once and the watcher with it, and every signal between children was
/// lost.
pub const WATCHER: &str = r#"exec 9<&-
trap 'echo 130' INT
trap 'echo 143' TERM
trap 'echo 129' HUP
exec 3<&0
(trap '' INT TERM HUP; exec cat >/dev/null) <&3 &
c=$!
exec 3<&-
echo ready
while kill -0 "$c" 2>/dev/null; do wait "$c"; done"#;

/// Starts the watcher, once the lock is held (the signals ignored), and
/// returns when its traps are set. Without it (no sh) the run goes on as
/// before: a signal between children is then lost.
pub fn watch_signals() {
    let spawned = child(true, "sh")
        .args(["-c", WATCHER, "sh"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn();
    let Ok(mut w) = spawned else { return };
    let Some(out) = w.stdout.take() else { return };
    let mut lines = BufReader::new(out).lines();
    if !matches!(lines.next(), Some(Ok(ref l)) if l == "ready") {
        return;
    }
    // The write end of cat's stdin lives as long as the frame.
    std::mem::forget(w.stdin.take());
    thread::spawn(move || {
        for line in lines.map_while(Result::ok) {
            if let Ok(n) = line.trim().parse::<i32>() {
                let _ = STOPPED.compare_exchange(0, n, Ordering::SeqCst, Ordering::SeqCst);
            }
        }
        let _ = w.wait();
    });
}

/// Ends the run with the recorded signal's status if one came: before the
/// code, the decryption and the playbook, and after every child.
pub fn stopped() -> Step {
    match STOPPED.load(Ordering::SeqCst) {
        0 => Ok(()),
        n => {
            // stderr may be gone with the terminal (SIGHUP): never a panic.
            let _ = writeln!(std::io::stderr(), "Stopped by a signal (exit {n}): nothing more is started.");
            Err(Exit(n))
        }
    }
}

/// A file the frame may run, as bash's `[[ -x ]]` takes it.
pub fn executable(p: &Path) -> bool {
    p.metadata().is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
}

/// The program as `command -v` finds it on PATH.
pub fn which(name: &str) -> Option<PathBuf> {
    env::var_os("PATH").and_then(|p| env::split_paths(&p).map(|d| d.join(name)).find(|f| executable(f)))
}

/// A variable of the frame's environment, unset when empty, as bash's
/// `${VAR:-}` reads it.
pub fn var(name: &str) -> Option<String> {
    env::var(name).ok().filter(|v| !v.is_empty())
}

/// What one run knows once the resolver has answered.
pub struct Run {
    pub root: PathBuf,
    pub cmd: String,
    pub env: String,
    /// The arguments after the environment, as given.
    pub loc: locate::Located,
    pub env_dir: String,
    pub inventory: String,
    pub secrets_dir: String,
    pub data_root: String,
    pub provider: String,
    /// bin/mainbus's own arguments, for the re-execution under the lock.
    pub argv: Vec<String>,
    /// The pass after that re-execution: it holds, or was refused, the
    /// lock, and said already what the first pass said.
    pub resumed: bool,
    pub locked: bool,
    pub read_only: bool,
    /// What every child gets on top of the exports: MAINBUS_LOCK_PID and
    /// MAINBUS_LOCK_ENV once the lock is held, ANSIBLE_LOG_PATH, test-full's
    /// MAINBUS_CODE_REF.
    pub child_env: Vec<(String, String)>,
    pub lease: Option<lease::Lease>,
    pub hcloud: hcloud::Tokens,
}

impl Run {
    /// A child with the resolver's exports and this run's variables.
    pub fn command(&self, program: impl AsRef<OsStr>) -> Command {
        let mut c = child(self.resumed, program);
        c.envs(self.loc.exports.iter().map(|(k, v)| (k, v)));
        c.envs(self.child_env.iter().map(|(k, v)| (k, v)));
        c
    }

    /// Sets a variable for every child from here on.
    pub fn export(&mut self, k: &str, v: impl Into<String>) {
        self.child_env.retain(|(name, _)| name != k);
        self.child_env.push((k.to_string(), v.into()));
    }

    /// Said once: on the first pass, not again on the one under the lock.
    pub fn say(&self, msg: impl std::fmt::Display) {
        if !self.resumed {
            eprintln!("{msg}");
        }
    }

    /// `uv run --quiet python -I -c <code> args`, its stdout; stderr is the
    /// operator's, and a failure ends the run with its status (bash's
    /// `x=$(...)` under set -e).
    pub fn python(&self, program: &str, args: &[&str]) -> Step<String> {
        let out = self
            .command("uv")
            .args(["run", "--quiet", "python", "-I", "-c", program])
            .args(args)
            .stderr(Stdio::inherit())
            .output()
            .map_err(|e| {
                eprintln!("mainbus {}: cannot run uv: {e}", self.cmd);
                Exit(1)
            })?;
        interrupted(out.status)?;
        if !out.status.success() {
            return Err(Exit(code(out.status)));
        }
        let mut s = String::from_utf8_lossy(&out.stdout).into_owned();
        while s.ends_with('\n') {
            s.pop();
        }
        Ok(s)
    }

    /// Runs a child to its end; a failure ends the run with its status.
    pub fn status(&self, mut c: Command) -> Step {
        let st = c.status().map_err(|e| {
            eprintln!("mainbus {}: cannot run {}: {e}", self.cmd, c.get_program().to_string_lossy());
            Exit(127)
        })?;
        interrupted(st)?;
        if st.success() { Ok(()) } else { Err(Exit(code(st))) }
    }
}

/// The resolver, scripts/mainbus_locate.py, in the checkout's Python.
pub fn locate_py(root: &Path) -> Command {
    let mut c = Command::new("uv");
    c.arg("run").arg("--quiet").arg(format!("--project={}", root.display()));
    c.arg("python").arg("-I").arg(root.join("scripts/mainbus_locate.py"));
    c
}

/// The checkout this run belongs to: MAINBUS_ROOT, which bin/mainbus
/// sets to its own, else the one the CLI would run.
fn checkout() -> Result<PathBuf, String> {
    if let Some(r) = var("MAINBUS_ROOT") {
        let root = PathBuf::from(r);
        if root.join("scripts/mainbus_locate.py").is_file() {
            return Ok(root);
        }
        return Err(format!("MAINBUS_ROOT={} has no scripts/mainbus_locate.py", root.display()));
    }
    crate::root::find(None, env::current_dir().ok(), env::current_exe().ok()).map(|(r, _)| r)
}

/// bin/mainbus's header, its usage, as it prints it without a verb.
fn usage(root: &Path) -> String {
    let text = std::fs::read_to_string(root.join("bin/mainbus")).unwrap_or_default();
    let mut out = String::new();
    for line in text.lines().skip(1).take_while(|l| !l.starts_with("set -euo pipefail")) {
        let l = line.strip_prefix('#').unwrap_or(line);
        out.push_str(l.strip_prefix(' ').unwrap_or(l));
        out.push('\n');
    }
    out
}

/// The verbs that change an environment: each needs it by name, and each
/// may take the lock.
pub const CHANGING: &[&str] = &[
    "up",
    "down",
    "stop",
    "start",
    "maintain",
    "rebuild",
    "drill",
    "test-full",
    "backup",
    "restore",
    "hcloud-smoke",
    "hcloud-sweep",
    "aws-smoke",
    "reserve",
    "node-image",
    "failover",
    "drift",
];

/// The read verbs: no lock, and MAINBUS_ENV names the environment when no
/// argument does. (locate, envs, repo, use and check are bin/mainbus's own,
/// in Python, and reach the frame only as `mainbus run` by hand.)
pub const READING: &[&str] = &["status", "env", "vpn-import", "vpn-up", "vpn-down"];

/// `mainbus run <verb> ...`: the exit status of the run.
pub fn main(argv: &[String]) -> ExitCode {
    let status = match start(argv) {
        Ok(()) => 0,
        Err(Exit(n)) => n,
    };
    ExitCode::from(u8::try_from(status).unwrap_or(1))
}

fn start(argv: &[String]) -> Step {
    let root = checkout().or_else(|e| fail(format!("mainbus: {e}")))?;
    // Every Python step runs through uv in the code's own environment.
    if which("uv").is_none() {
        return fail(format!(
            "bin/mainbus needs uv on PATH, and there is none: install it as {}/new-workstation.html says (it goes to ~/.local/bin).",
            crate::DOCS_URL
        ));
    }
    let cmd = argv.first().cloned().unwrap_or_default();
    let rest = argv.get(1..).unwrap_or_default();
    let read_verb = match cmd.as_str() {
        // The resolver's and the check's: from the current directory, so a
        // path given to them is relative to where they run.
        "locate" | "envs" | "repo" | "use" => {
            let err = locate_py(&root).arg(&cmd).args(rest).exec();
            return fail(format!("mainbus {cmd}: cannot run uv: {err}"));
        }
        "check" => {
            let err = Command::new("uv")
                .arg("run")
                .arg("--quiet")
                .arg(format!("--project={}", root.display()))
                .arg("python")
                .arg("-I")
                .arg(root.join("scripts/mainbus_check.py"))
                .args(rest)
                .exec();
            return fail(format!("mainbus check: cannot run uv: {err}"));
        }
        "" => {
            print!("{}", usage(&root));
            return Err(Exit(1));
        }
        c if CHANGING.contains(&c) => false,
        c if READING.contains(&c) => true,
        _ => return fail(format!("Unknown command: {cmd}")),
    };
    env::set_current_dir(&root).or_else(|e| fail(format!("mainbus: cannot enter {}: {e}", root.display())))?;
    let resumed = lock::resumed();

    // The environment, always by name for a verb that changes something:
    // never a default, never MAINBUS_ENV (`mainbus use`), which only the
    // read verbs take, so a shell set to one environment cannot change
    // another by mistake.
    let mut args: Vec<String> = rest.to_vec();
    let mut name = String::new();
    if args.first().is_some_and(|a| !a.starts_with('-')) {
        name = args.remove(0);
    }
    // env prints one environment's exports and reads nothing else: an extra
    // word would be dropped without a word (cli/src/args.rs refuses it too).
    if cmd == "env" && !args.is_empty() {
        return fail(format!("mainbus env takes the environment and nothing else, not '{}'.", args.join(" ")));
    }
    if name.is_empty() && !read_verb {
        eprintln!("mainbus {cmd} needs the environment by name: mainbus {cmd} -e <env>.");
        if let Some(e) = var("MAINBUS_ENV") {
            eprintln!("{}", crate::read_verbs_note(&e));
        }
        return Err(Exit(1));
    }
    // One call: its fields, and the variables exported for what this run
    // starts. Every verb but env is live: an example is refused.
    let mut q = child(resumed, "uv");
    q.arg("run").arg("--quiet").arg(format!("--project={}", root.display()));
    q.arg("python").arg("-I").arg(root.join("scripts/mainbus_locate.py")).arg("locate");
    if !name.is_empty() {
        q.arg(&name);
    }
    q.arg("--sh");
    if cmd != "env" {
        q.arg("--live");
    }
    let out = q.stderr(Stdio::inherit()).output().or_else(|e| fail(format!("mainbus {cmd}: cannot run uv: {e}")))?;
    interrupted(out.status)?;
    if !out.status.success() {
        return Err(Exit(1));
    }
    let loc = locate::parse(&String::from_utf8_lossy(&out.stdout))
        .or_else(|e| fail(format!("mainbus {cmd}: the resolver's answer does not read: {e}")))?;
    // Paths inside this checkout (the examples) stay relative to it; an
    // environment repository's are absolute.
    let rel = |p: &str| -> String {
        let r = root.to_string_lossy();
        if p == r { ".".to_string() } else { p.strip_prefix(&format!("{r}/")).unwrap_or(p).to_string() }
    };
    let mut run = Run {
        env: loc.get("name").to_string(),
        env_dir: rel(loc.get("env_dir")),
        inventory: rel(loc.get("inventory")),
        secrets_dir: rel(loc.get("secrets_dir")),
        data_root: rel(loc.get("data_root")),
        root: root.clone(),
        cmd: cmd.clone(),
        loc,
        provider: String::new(),
        argv: argv.to_vec(),
        resumed,
        locked: false,
        read_only: false,
        child_env: Vec::new(),
        lease: None,
        hcloud: hcloud::Tokens::default(),
    };
    run.hcloud = hcloud::Tokens::new(&run);
    // A panic (a write to a terminal gone with SIGHUP, say) ends the verb
    // but not the frame: the Lease is released all the same.
    let result = panic::catch_unwind(AssertUnwindSafe(|| verbs::dispatch(&mut run, args))).unwrap_or_else(|_| {
        let n = STOPPED.load(Ordering::SeqCst);
        Err(Exit(if n == 0 { 101 } else { n }))
    });
    // At exit, whatever the verb's outcome: the Lease released if it is
    // still this run's; the exit status stays what it was.
    if let Some(l) = run.lease.take() {
        l.release();
    }
    result
}

#[cfg(test)]
mod tests {
    use super::WATCHER;
    use std::io::{BufRead, BufReader};
    use std::path::Path;
    use std::process::{Command, Stdio};

    /// Every Ansible variable of the operator's shell that prints a module's
    /// arguments, hides what a play shows, or makes ansible-playbook run no
    /// task (and still exit 0) is taken out of every child's environment.
    #[test]
    fn ansible_variables_that_defeat_no_log_or_skip_every_task_are_not_inherited() {
        let removed: Vec<String> = super::child(false, "x")
            .get_envs()
            .filter(|(_, v)| v.is_none())
            .map(|(k, _)| k.to_string_lossy().into_owned())
            .collect();
        for k in [
            "ANSIBLE_DEBUG",
            "ANSIBLE_VERBOSITY",
            "ANSIBLE_LOG_VERBOSITY",
            "ANSIBLE_NO_LOG",
            "ANSIBLE_CONFIG",
            "ANSIBLE_RUN_TAGS",
            "ANSIBLE_SKIP_TAGS",
            "ANSIBLE_ENABLE_TASK_DEBUGGER",
            "ANSIBLE_INJECT_INVOCATION",
            "ANSIBLE_DISPLAY_ARGS_TO_STDOUT",
            "ANSIBLE_STDOUT_CALLBACK",
            "ANSIBLE_DISPLAY_OK_HOSTS",
            "HCLOUD_TOKEN",
        ] {
            assert!(removed.iter().any(|r| r == k), "{k} is handed down: {removed:?}");
        }
        // ANSIBLE_LOG_PATH is the run's own (log_run), not the operator's: set after the removal.
        assert!(!removed.iter().any(|r| r == "ANSIBLE_LOG_PATH"));
    }

    /// No child gets an AWS key or profile of the operator's shell: every
    /// MAINBUS_AWS_* a run sets itself (aws.rs), and the aws CLI's own.
    #[test]
    fn aws_variables_are_not_inherited() {
        let removed: Vec<String> = super::child(false, "x")
            .get_envs()
            .filter(|(_, v)| v.is_none())
            .map(|(k, _)| k.to_string_lossy().into_owned())
            .collect();
        let mut want: Vec<String> = super::aws::KINDS
            .iter()
            .flat_map(|k| {
                let (a, b) = super::aws::variables(k);
                [a, b]
            })
            .collect();
        want.extend(
            [
                "AWS_ACCESS_KEY_ID",
                "AWS_SECRET_ACCESS_KEY",
                "AWS_SESSION_TOKEN",
                "AWS_PROFILE",
                "AWS_DEFAULT_PROFILE",
                "AWS_CONFIG_FILE",
                "AWS_SHARED_CREDENTIALS_FILE",
                "AWS_ENDPOINT_URL",
            ]
            .map(String::from),
        );
        for k in &want {
            assert!(removed.contains(k), "{k} is handed down: {removed:?}");
        }
    }

    /// The watcher records a SIGINT under every sh this host has: dash
    /// (sh on Debian and Ubuntu, the CI runners) as well as bash.
    #[test]
    fn watcher_records_a_signal_under_dash_and_bash() {
        let shells: Vec<&str> = ["/bin/sh", "/usr/bin/dash", "/bin/dash", "/usr/bin/bash", "/bin/bash"]
            .into_iter()
            .filter(|s| Path::new(s).exists())
            .collect();
        assert!(!shells.is_empty(), "no sh to run the watcher with");
        for shell in shells {
            let mut w = Command::new(shell)
                .args(["-c", WATCHER, "sh"])
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
                .expect("the watcher starts");
            let mut lines = BufReader::new(w.stdout.take().expect("its stdout")).lines();
            assert_eq!(lines.next().and_then(Result::ok).as_deref(), Some("ready"), "{shell}: ready");
            let killed = Command::new("kill").args(["-INT", &w.id().to_string()]).status().expect("kill runs");
            assert!(killed.success(), "{shell}: the watcher is still there to signal");
            assert_eq!(lines.next().and_then(Result::ok).as_deref(), Some("130"), "{shell}: the SIGINT recorded");
            drop(w.stdin.take());
            let _ = w.wait();
        }
    }
}
