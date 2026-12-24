//! The commands the CLI runs itself (ADR-0043): what the Makefile's recipes
//! did before make was removed, each step a program
//! started with its arguments, no shell between the operator's values and
//! it. The frame's verbs (up, down, ...) are started here too: as `mainbus
//! run <verb>`, this binary again, which holds the lock, the Lease and the
//! codes (src/run/). Scripts, playbooks and the suites stay what they are.
//!
//! Every step runs from the checkout, with ~/.local/bin first on PATH (where
//! uv goes, https://docs.hardstaq.com/mainbus/new-workstation.html), and says on stderr what it runs, as
//! make did. With --dry-run each step is printed instead, and only what
//! reads (the resolver, the pinned tools' directory) runs.

pub mod image;
pub mod kubeconfig;
pub mod suites;
pub mod test;

use std::env;
use std::ffi::OsStr;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Command, ExitStatus, Stdio};

use crate::shell_quote;

/// The command ends with this exit status; what it had to say is said.
#[derive(Debug, PartialEq, Eq)]
pub struct Exit(pub u8);

pub type Step<T = ()> = Result<T, Exit>;

/// Says msg on stderr and ends the command with status 2, as make ended a
/// refused target.
pub fn refuse<T>(msg: impl std::fmt::Display) -> Step<T> {
    eprintln!("{msg}");
    Err(Exit(2))
}

/// A child's exit status as the CLI's: its code, or 128 and the signal.
pub fn code(status: ExitStatus) -> u8 {
    let n = status.code().or_else(|| status.signal().map(|s| 128 + s)).unwrap_or(1);
    u8::try_from(n).ok().filter(|n| *n != 0).unwrap_or(1)
}

/// Where the resolver says the environment is (scripts/mainbus_locate.py,
/// `locate <env> --live --field ...`), what the Makefile's LOCATED held.
#[derive(Debug, Clone, Default)]
pub struct Located {
    pub data_root: String,
    pub secrets_dir: String,
    pub inventory: String,
    pub env_dir: String,
    pub bin_dir: String,
}

const LOCATE_FIELDS: &[&str] = &["data_root", "secrets_dir", "inventory", "env_dir", "bin_dir"];

/// The suites' two inventories: the samples of examples/, never an
/// environment (tests/README.md, "The samples").
pub const TEST_INVENTORY: &[&str] =
    &["-i", "ansible/inventory", "-i", "examples/environments/libvirt-sample/inventory"];
pub const TEST_HCLOUD_INVENTORY: &[&str] =
    &["-i", "ansible/inventory", "-i", "examples/environments/hcloud-sample/inventory"];
pub const TEST_AWS_INVENTORY: &[&str] =
    &["-i", "ansible/inventory", "-i", "examples/environments/aws-sample/inventory"];

/// The pinned Rust's programs, all of which the Rust commands need.
const RUST_TOOLS: &[&str] = &["cargo", "rustc", "rustdoc", "rustfmt", "cargo-fmt", "cargo-clippy", "clippy-driver"];

/// One command of the CLI, as typed.
pub struct Ctx {
    pub root: PathBuf,
    /// Where the CLI was started: a path the operator types (--input,
    /// --output) is relative to it.
    pub cwd: PathBuf,
    pub name: String,
    pub env: Option<String>,
    pub values: Vec<(String, String)>,
    pub dry_run: bool,
    /// MAINBUS_REPOS for the resolver, when the config file names the
    /// environment's repository (src/conf.rs).
    pub repos: Option<String>,
    located: Option<Located>,
    mainbus_bin: Option<String>,
    path: String,
}

impl Ctx {
    pub fn new(
        root: PathBuf,
        cwd: PathBuf,
        name: &str,
        env: Option<String>,
        values: Vec<(String, String)>,
        dry_run: bool,
        repos: Option<String>,
    ) -> Ctx {
        let home = env::var("HOME").unwrap_or_default();
        let path = format!("{home}/.local/bin:{}", env::var("PATH").unwrap_or_default());
        Ctx { root, cwd, name: name.to_string(), env, values, dry_run, repos, located: None, mainbus_bin: None, path }
    }

    /// A flag's value, by its make variable.
    pub fn val(&self, var: &str) -> Option<&str> {
        self.values.iter().find(|(k, _)| k == var).map(|(_, v)| v.as_str())
    }

    pub fn yes(&self, var: &str) -> bool {
        self.val(var) == Some("yes")
    }

    fn env_name(&self) -> &str {
        self.env.as_deref().unwrap_or("")
    }

    /// The program as `command -v` finds it on this command's PATH.
    pub fn which(&self, name: &str) -> Option<PathBuf> {
        env::split_paths(&self.path).map(|d| d.join(name)).find(|f| crate::run::executable(f))
    }

    /// A step: from the checkout, PATH with ~/.local/bin, MAINBUS_REPOS
    /// when the config file names the environment's repository. The
    /// launcher's MAINBUS_ROOT is not handed down: no script reads it, and
    /// a CLI a step starts finds its checkout as this one did.
    pub fn command(&self, program: impl AsRef<OsStr>) -> Command {
        let mut c = Command::new(program);
        c.current_dir(&self.root);
        c.env("PATH", &self.path);
        c.env_remove("MAINBUS_ROOT");
        if let Some(r) = &self.repos {
            c.env("MAINBUS_REPOS", r);
        }
        c
    }

    /// `uv run <args>`, the code's own Python environment.
    pub fn uv(&self, args: &[&str]) -> Command {
        let mut c = self.command("uv");
        c.arg("run").args(args);
        c
    }

    /// A step as a shell reads it back: cd, the variables it sets, the
    /// program and its arguments.
    pub fn line(&self, c: &Command) -> String {
        let mut parts = Vec::new();
        if let Some(d) = c.get_current_dir().filter(|d| *d != self.root) {
            parts.push(format!("cd {} &&", shell_quote(&d.to_string_lossy())));
        }
        for (k, v) in c.get_envs() {
            if k == "PATH" || k == "MAINBUS_ROOT" && v.is_none() {
                continue;
            }
            if let Some(v) = v {
                parts.push(shell_quote(&format!("{}={}", k.to_string_lossy(), v.to_string_lossy())));
            }
        }
        parts.push(shell_quote(&c.get_program().to_string_lossy()));
        parts.extend(c.get_args().map(|a| shell_quote(&a.to_string_lossy())));
        parts.join(" ")
    }

    /// Runs a step to its end, said on stderr first; a failure ends the
    /// command with its status. Under --dry-run only printed.
    pub fn run(&self, c: Command) -> Step {
        self.run_as(c, true)
    }

    /// The same, without saying it (a step whose stdout is the result).
    pub fn run_quiet(&self, c: Command) -> Step {
        self.run_as(c, false)
    }

    fn run_as(&self, mut c: Command, say: bool) -> Step {
        let line = self.line(&c);
        if self.dry_run {
            println!("{line}");
            return Ok(());
        }
        if say {
            eprintln!("{line}");
        }
        let st = c.status().map_err(|e| {
            eprintln!("mainbus {}: cannot run {}: {e}", self.name, c.get_program().to_string_lossy());
            Exit(127)
        })?;
        if st.success() { Ok(()) } else { Err(Exit(code(st))) }
    }

    /// Says a line on stderr, as a recipe's echo did (not under --dry-run,
    /// whose stdout is the steps only).
    pub fn say(&self, msg: impl std::fmt::Display) {
        if !self.dry_run {
            eprintln!("{msg}");
        }
    }

    /// The pinned tools of the newest release (scripts/tools-bin.sh), what
    /// lint, test and Rust use: MAINBUS_BIN when set, as the Makefile took it.
    pub fn mainbus_bin(&mut self) -> String {
        if self.mainbus_bin.is_none() {
            let found = crate::run::var("MAINBUS_BIN").unwrap_or_else(|| {
                self.command(self.root.join("scripts/tools-bin.sh"))
                    .stderr(Stdio::null())
                    .output()
                    .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
                    .unwrap_or_default()
            });
            self.mainbus_bin = Some(found);
        }
        self.mainbus_bin.clone().unwrap_or_default()
    }

    /// The environment's paths, from the resolver, once: an example
    /// environment is refused (--live), as by the Makefile.
    pub fn located(&mut self) -> Step<Located> {
        if let Some(l) = &self.located {
            return Ok(l.clone());
        }
        let Some(env) = self.env.clone() else {
            return refuse(format!("mainbus {} needs the environment: mainbus {} -e <env>", self.name, self.name));
        };
        let mut c = self.command("uv");
        c.arg("run").arg("--quiet").arg(format!("--project={}", self.root.display()));
        c.arg("python").arg("-I").arg(self.root.join("scripts/mainbus_locate.py"));
        c.arg("locate").arg(&env).arg("--live");
        for f in LOCATE_FIELDS {
            c.arg("--field").arg(f);
        }
        let out = c.stderr(Stdio::inherit()).output().map_err(|e| {
            eprintln!("mainbus {}: cannot run uv: {e}", self.name);
            Exit(127)
        })?;
        let text = String::from_utf8_lossy(&out.stdout);
        let lines: Vec<&str> = text.lines().collect();
        if !out.status.success() || lines.len() != LOCATE_FIELDS.len() {
            return refuse(format!("mainbus {}: environment {env} not located (above)", self.name));
        }
        let l = Located {
            data_root: lines[0].to_string(),
            secrets_dir: lines[1].to_string(),
            inventory: lines[2].to_string(),
            env_dir: lines[3].to_string(),
            bin_dir: lines[4].to_string(),
        };
        self.located = Some(l.clone());
        Ok(l)
    }

    /// Fields of the environment from the resolver (`locate <env> --live
    /// --field ...`), one line each, in the order asked.
    pub fn locate_fields(&self, fields: &[&str]) -> Step<Vec<String>> {
        let Some(env) = self.env.clone() else {
            return refuse(format!("mainbus {} needs the environment: mainbus {} -e <env>", self.name, self.name));
        };
        let mut c = self.command("uv");
        c.arg("run").arg("--quiet").arg(format!("--project={}", self.root.display()));
        c.arg("python").arg("-I").arg(self.root.join("scripts/mainbus_locate.py"));
        c.arg("locate").arg(&env).arg("--live");
        for f in fields {
            c.arg("--field").arg(f);
        }
        let out = c.stderr(Stdio::inherit()).output().map_err(|e| {
            eprintln!("mainbus {}: cannot run uv: {e}", self.name);
            Exit(127)
        })?;
        let text = String::from_utf8_lossy(&out.stdout);
        let lines: Vec<String> = text.lines().map(String::from).collect();
        if !out.status.success() || lines.len() != fields.len() {
            return refuse(format!("mainbus {}: environment {env} not located (above)", self.name));
        }
        Ok(lines)
    }

    /// A path the operator typed, against where the CLI was started.
    pub fn typed_path(&self, p: &str) -> String {
        if p.starts_with('/') { p.to_string() } else { self.cwd.join(p).to_string_lossy().into_owned() }
    }

    fn need_uv(&self) -> Step {
        if self.which("uv").is_none() {
            return refuse(format!(
                "mainbus {} needs uv on PATH, and there is none: install it as {}/new-workstation.html says (it goes to ~/.local/bin).",
                self.name,
                crate::DOCS_URL
            ));
        }
        Ok(())
    }

    /// The pinned Ansible collections (requirements.yml) into .collections.
    fn collections(&self) -> Step {
        self.run(self.uv(&["ansible-galaxy", "collection", "install", "-r", "requirements.yml", "-p", ".collections"]))
    }

    /// The step before lint, test and what runs Python of the checkout:
    /// `uv sync --inexact`, which keeps the extras `mainbus deps`
    /// installed, and the collections.
    pub fn deps_lint(&self) -> Step {
        self.need_uv()?;
        let mut c = self.command("uv");
        c.args(["sync", "--inexact"]);
        self.run(c)?;
        self.collections()
    }

    pub fn rust_ready(&mut self) -> Step {
        let bin = self.mainbus_bin();
        for t in RUST_TOOLS {
            if !crate::run::executable(&Path::new(&bin).join(t)) {
                return refuse(format!("No pinned Rust ({t}) in {bin}: mainbus tools --release newest"));
            }
        }
        Ok(())
    }

    /// The pinned cargo in rust/ or cli/: the pinned rustc, rustdoc and
    /// rustfmt by name, the pinned bin first on PATH (cargo-fmt,
    /// cargo-clippy), the crates in ~/.cache/mainbus/cargo, never a
    /// toolchain of PATH.
    pub fn cargo(&mut self, dir: &str, args: &[&str]) -> Command {
        let bin = self.mainbus_bin();
        let home = env::var("HOME").unwrap_or_default();
        let mut c = self.command(Path::new(&bin).join("cargo"));
        c.current_dir(self.root.join(dir));
        c.env("CARGO_HOME", format!("{home}/.cache/mainbus/cargo"));
        c.env("RUSTC", format!("{bin}/rustc"));
        c.env("RUSTDOC", format!("{bin}/rustdoc"));
        c.env("RUSTFMT", format!("{bin}/rustfmt"));
        c.env("PATH", format!("{bin}:{}", self.path));
        c.env("CARGO_TERM_COLOR", "never");
        c.args(args);
        c
    }

    /// The frame (src/run/) with these arguments, this binary as `mainbus
    /// run`: it takes the lock, the Lease and the codes, as bin/mainbus's
    /// verbs did under make. exec: its signals, its exit status, its lock
    /// are the operator's run, as when started by hand.
    pub fn exec_frame(&self, args: &[String], extra: &[(&str, String)]) -> Step {
        let exe = env::current_exe().map_err(|e| {
            eprintln!("mainbus {}: cannot find its own binary: {e}", self.name);
            Exit(1)
        })?;
        let mut c = Command::new(&exe);
        c.arg("run").args(args);
        c.env("PATH", &self.path).env("MAINBUS_ROOT", &self.root);
        if let Some(r) = &self.repos {
            c.env("MAINBUS_REPOS", r);
        }
        for (k, v) in extra {
            c.env(k, v);
        }
        if self.dry_run {
            let mut parts: Vec<String> = Vec::new();
            for (k, v) in c.get_envs() {
                if k != "PATH"
                    && let Some(v) = v
                {
                    parts.push(shell_quote(&format!("{}={}", k.to_string_lossy(), v.to_string_lossy())));
                }
            }
            parts.push(shell_quote(&exe.to_string_lossy()));
            parts.extend(c.get_args().map(|a| shell_quote(&a.to_string_lossy())));
            println!("{}", parts.join(" "));
            return Ok(());
        }
        let err = c.exec();
        eprintln!("mainbus {}: cannot run {}: {err}", self.name, exe.display());
        Err(Exit(127))
    }
}

/// The frame's arguments for one of its commands, from the flags, in the
/// order bin/mainbus's verbs took them under make: purge is `down
/// --purge`, a node, a drill and a failover's node are positional.
pub fn frame_args(name: &str, env: Option<&str>, values: &[(String, String)]) -> Vec<String> {
    let val = |k: &str| values.iter().find(|(n, _)| n == k).map(|(_, v)| v.clone());
    let yes = |k: &str| val(k).as_deref() == Some("yes");
    let mut a = vec![if name == "purge" { "down".to_string() } else { name.to_string() }];
    a.extend(env.map(String::from));
    let flag = |cond: bool, f: &str, a: &mut Vec<String>| {
        if cond {
            a.push(f.to_string());
        }
    };
    match name {
        "down" => flag(yes("FORCE"), "--force", &mut a),
        "purge" => {
            a.push("--purge".to_string());
            flag(yes("DELETE_AGE_KEY"), "--delete-age-key", &mut a);
            flag(yes("LOGS_BUCKET"), "--logs-bucket", &mut a);
            flag(yes("LOGS_BUCKET_PRE"), "--logs-bucket-pre", &mut a);
            flag(yes("FORCE"), "--force", &mut a);
        }
        "maintain" => {
            if let Some(r) = val("REASON") {
                a.extend(["--reason".to_string(), r]);
            }
        }
        "rebuild" => {
            a.extend(val("NODE"));
            flag(yes("FORCE"), "--force", &mut a);
            if let Some(r) = val("REASON") {
                a.extend(["--reason".to_string(), r]);
            }
        }
        "drill" => {
            a.push(val("DRILL").unwrap_or_else(|| "all".to_string()));
            flag(yes("FORCE"), "--force", &mut a);
            flag(yes("KEEP"), "--keep", &mut a);
        }
        "test-full" => {
            a.extend(["--target".to_string(), val("TARGET").unwrap_or_else(|| "local".to_string())]);
            flag(yes("KEEP"), "--keep", &mut a);
            if let Some(r) = val("REF") {
                a.extend(["--ref".to_string(), r]);
            }
            flag(yes("FORCE"), "--force", &mut a);
        }
        "failover" => a.extend(val("TO")),
        "restore" => {
            if let Some(f) = val("FROM") {
                a.extend(["--from".to_string(), f]);
            }
            flag(yes("FORCE"), "--force", &mut a);
            flag(yes("PROD"), "--prod", &mut a);
        }
        _ => {}
    }
    a
}

/// A frame command: its steps first (deps-lint for those that ran it under
/// make), then the frame.
fn frame(ctx: &mut Ctx) -> Step {
    if matches!(ctx.name.as_str(), "test-full" | "hcloud-smoke" | "hcloud-sweep") {
        ctx.deps_lint()?;
    }
    if ctx.name == "rebuild" && ctx.val("NODE").is_none() {
        eprintln!("mainbus rebuild needs the node: mainbus rebuild -e {} --node <node>.", ctx.env_name());
        return Err(Exit(1));
    }
    let mut args = frame_args(&ctx.name, ctx.env.as_deref(), &ctx.values);
    // backup and restore have a dry run of their own: the frame runs, its
    // script reads the cluster and prints what it would change, takes no
    // lock and asks nothing.
    if matches!(ctx.name.as_str(), "backup" | "restore") && ctx.dry_run {
        args.push("--dry-run".into());
        ctx.dry_run = false;
    }
    let mut extra: Vec<(&str, String)> = Vec::new();
    // --break-lock is the frame's BREAK_LOCK=yes (src/run/lease.rs), which
    // it still reads from the environment for the runner of an older
    // checkout.
    if ctx.yes("BREAK_LOCK") {
        extra.push(("BREAK_LOCK", "yes".to_string()));
    }
    if let Some(i) = ctx.val("OPERATOR_IDENTITIES") {
        extra.push(("OPERATOR_IDENTITIES", ctx.typed_path(i)));
    }
    ctx.exec_frame(&args, &extra)
}

/// Runs one command of the table (commands.rs) whose runs is Frame or Cli.
pub fn run(ctx: &mut Ctx) -> Step {
    let env = ctx.env_name().to_string();
    let env_arg: Vec<&str> = if env.is_empty() { vec![] } else { vec![env.as_str()] };
    match ctx.name.clone().as_str() {
        "up" | "down" | "purge" | "stop" | "start" | "status" | "maintain" | "rebuild" | "drill" | "test-full"
        | "backup" | "restore" | "hcloud-smoke" | "hcloud-sweep" | "reserve" | "node-image" | "failover" | "drift"
        | "vpn-import" | "vpn-up" | "vpn-down" => frame(ctx),
        "aws-smoke" => frame(ctx),

        // The toolchain.
        "deps" => {
            ctx.need_uv()?;
            // The flag, else DEPS_EXTRAS exported, as the Makefile's ?= took it.
            let extras = ctx
                .val("DEPS_EXTRAS")
                .map(String::from)
                .or_else(|| crate::run::var("DEPS_EXTRAS"))
                .unwrap_or_else(|| "libvirt hcloud".to_string());
            let mut c = ctx.command("uv");
            c.arg("sync");
            for e in extras.split_whitespace() {
                c.arg("--extra").arg(e);
            }
            ctx.run(c)?;
            ctx.collections()
        }
        "deps-lint" => ctx.deps_lint(),
        "tools" => tools(ctx),
        "rust-ready" => ctx.rust_ready(),
        "rust-lint" => rust_lint(ctx),
        "rust-test" => rust_test(ctx),
        "cli-install" => cli_install(ctx),

        // The repository's own checks.
        "lint" => lint(ctx),
        "test" => test::test(ctx),
        "test-list" => {
            print!("{}", test::list(&suites::load(&ctx.root).or_else(refuse)?));
            Ok(())
        }
        "test-snapshot-update" => {
            ctx.deps_lint()?;
            let bin = ctx.mainbus_bin();
            let mut c = ctx.uv(&["python", "tests/render/snapshot.py", "--update"]);
            c.env("MAINBUS_BIN", bin);
            ctx.run(c)
        }
        "test-customer-policy" => {
            ctx.deps_lint()?;
            let mut c = ctx.uv(&["python", "tests/customer_layer/policy_live.py"]);
            if let Some(i) = ctx.val("KIND_IMAGE") {
                c.arg("--image").arg(i);
            }
            ctx.run(c)
        }
        "test-customer-network" => {
            ctx.deps_lint()?;
            let mut c = ctx.uv(&["python", "tests/customer_layer/network_live.py", "--env", &env]);
            if ctx.yes("KEEP") {
                c.arg("--keep");
            }
            ctx.run(c)
        }
        "test-public-ingress" => {
            ctx.deps_lint()?;
            let mut c = ctx.uv(&["python", "tests/public_ingress/public_ingress_live.py", "--env", &env]);
            if ctx.yes("REMOVE") {
                c.arg("--remove");
            }
            ctx.run(c)
        }
        "test-fresh-clone-envs" => {
            ctx.deps_lint()?;
            let mut c = ctx.uv(&["python", "tests/fresh_clone/test_fresh_clone.py"]);
            c.env("FRESH_CLONE_REAL", "yes");
            ctx.run(c)
        }

        // The read commands: each runs its script.
        "smoke" => {
            ctx.deps_lint()?;
            let mut c = ctx.command("scripts/smoke.sh");
            c.args(&env_arg);
            ctx.run(c)
        }
        "credentials" => {
            let mut c = ctx.command("scripts/credentials.sh");
            c.args(&env_arg);
            ctx.run(c)
        }
        "ca-key-readers" => {
            ctx.deps_lint()?;
            let mut c = ctx.uv(&["python", "scripts/ca-key-readers.py"]);
            c.args(&env_arg);
            ctx.run(c)
        }
        "sizing" => {
            ctx.deps_lint()?;
            let input = ctx.val("INPUT").map(|i| ctx.typed_path(i));
            let mut c = ctx.uv(&["--quiet", "python", "scripts/customer-sizing.py"]);
            c.arg(input.as_deref().unwrap_or("--interactive"));
            // The script's own options, split into words as the shell did.
            c.args(ctx.val("ARGS").unwrap_or("").split_whitespace());
            ctx.run_quiet(c)
        }
        "kubeconfig" => kubeconfig::run(ctx),
        "trust-ca" | "trust-ca-remove" | "trust-ca-list" => {
            let mut c = ctx.command("scripts/trust-ca.sh");
            match ctx.name.as_str() {
                "trust-ca" => c.arg(&env),
                "trust-ca-remove" => c.arg("--remove").arg(&env),
                _ => c.arg("--list"),
            };
            ctx.run(c)
        }

        // Secrets and the Hetzner tokens.
        "secrets-init" => {
            ctx.deps_lint()?;
            let l = ctx.located()?;
            ctx.say(format!("mainbus secrets-init: environment {env}"));
            let mut c = ctx.uv(&["ansible-playbook"]);
            c.arg("-i").arg(ctx.root.join("ansible/inventory")).arg("-i").arg(&l.inventory);
            c.arg("ansible/playbooks/secrets-init.yml");
            ctx.run(c)
        }
        "secrets-ready" => secrets_ready(ctx).map(drop),
        "secret-new" | "secret-edit" | "secret-set" => secret(ctx),
        "secret-updatekeys" => secret_updatekeys(ctx),
        "hcloud-operator-recipients" | "hcloud-token-set" => hcloud_token(ctx),
        "aws-operator-recipients" | "aws-key-set" => aws_key(ctx),
        "aws-bootstrap" => aws_bootstrap(ctx),

        // MainBus's image and its releases.
        "image-builder" | "image" | "image-oci" => image::run(ctx),
        "image-check" => ctx.run(ctx.command("scripts/image-check.sh")),
        "release-tag" => release_tag(ctx),

        other => refuse(format!("mainbus {other}: not a command the CLI runs (mainbus --help)")),
    }
}

/// The pinned binaries of the environment's release into its bin_dir, or
/// without one those of the samples'; --release another's, newest the
/// newest release file's (the ones lint and test use).
fn tools(ctx: &mut Ctx) -> Step {
    ctx.deps_lint()?;
    let inventory: Vec<String> = if ctx.env.is_some() {
        let l = ctx.located()?;
        vec!["-i".into(), ctx.root.join("ansible/inventory").to_string_lossy().into_owned(), "-i".into(), l.inventory]
    } else {
        TEST_INVENTORY.iter().map(|s| s.to_string()).collect()
    };
    let release = match ctx.val("RELEASE") {
        Some("newest") => {
            let bin = ctx.mainbus_bin();
            Some(Path::new(&bin).file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default())
        }
        other => other.map(String::from),
    };
    let mut c = ctx.uv(&["ansible-playbook"]);
    c.args(&inventory).args(["ansible/playbooks/secrets-init.yml", "--tags", "tools"]);
    if let Some(r) = release.filter(|r| !r.is_empty()) {
        c.arg("-e").arg(format!("mainbus_release={r}"));
    }
    ctx.run(c)
}

/// cargo fmt --check fails on any file it would change; clippy on the code
/// and the tests with every warning an error, its default lints only.
pub fn rust_lint(ctx: &mut Ctx) -> Step {
    ctx.rust_ready()?;
    for dir in ["rust", "cli"] {
        let c = ctx.cargo(dir, &["fmt", "--check"]);
        ctx.run(c)?;
        let c = ctx.cargo(dir, &["clippy", "--locked", "--all-targets", "--", "-D", "warnings"]);
        ctx.run(c)?;
    }
    Ok(())
}

fn rust_test(ctx: &mut Ctx) -> Step {
    ctx.rust_ready()?;
    for dir in ["rust", "cli"] {
        let c = ctx.cargo(dir, &["test", "--locked"]);
        ctx.run(c)?;
    }
    Ok(())
}

/// The dependency licence check (scripts/licence_check.py): cargo metadata
/// of rust/ and cli/ with the pinned cargo, after clippy has fetched every
/// crate, and the Python packages of uv.lock in the project's environment.
fn licence_check(ctx: &mut Ctx) -> Step {
    let bin = ctx.mainbus_bin();
    let home = env::var("HOME").unwrap_or_default();
    let mut c = ctx.uv(&["python", "scripts/licence_check.py"]);
    c.env("CARGO", format!("{bin}/cargo"));
    c.env("CARGO_HOME", format!("{home}/.cache/mainbus/cargo"));
    c.env("RUSTC", format!("{bin}/rustc"));
    c.env("PATH", format!("{bin}:{}", ctx.path));
    ctx.run(c)
}

/// yamllint, ansible-lint (its syntax check takes the samples' inventory
/// from ANSIBLE_INVENTORY: some plays name a group only an environment
/// fills), cargo fmt and clippy, and the dependency licence check. No
/// libvirt, no environment.
pub fn lint(ctx: &mut Ctx) -> Step {
    ctx.deps_lint()?;
    rust_lint(ctx)?;
    licence_check(ctx)?;
    ctx.run(ctx.uv(&["yamllint", "."]))?;
    let inventory: Vec<&str> = TEST_INVENTORY.iter().copied().filter(|a| *a != "-i").collect();
    let mut c = ctx.uv(&["ansible-lint"]);
    c.env("ANSIBLE_INVENTORY", inventory.join(","));
    ctx.run(c)
}

/// The CLI, a release build linked as ~/.local/bin/mainbus, so the binary
/// finds this checkout through the link. Another checkout's link is
/// replaced (and named: mainbus outside a checkout then runs this one); a
/// file that is no link is left alone.
fn cli_install(ctx: &mut Ctx) -> Step {
    ctx.rust_ready()?;
    let c = ctx.cargo("cli", &["build", "--release", "--locked"]);
    ctx.run(c)?;
    let home = env::var("HOME").unwrap_or_default();
    let link = PathBuf::from(format!("{home}/.local/bin/mainbus"));
    let target = ctx.root.join("cli/target/release/mainbus");
    let meta = fs::symlink_metadata(&link);
    if meta.as_ref().is_ok_and(|m| !m.file_type().is_symlink()) {
        eprintln!("mainbus cli-install: {} is no symlink; not replaced (move it away first)", link.display());
        return Err(Exit(1));
    }
    if let Ok(old) = fs::read_link(&link)
        && old != target
    {
        eprintln!(
            "mainbus cli-install: replacing the link to {}; mainbus run outside a checkout now runs {}",
            old.display(),
            ctx.root.display()
        );
    }
    if ctx.dry_run {
        println!("ln -sfn {} {}", shell_quote(&target.to_string_lossy()), shell_quote(&link.to_string_lossy()));
        return Ok(());
    }
    let done = link
        .parent()
        .map_or(Ok(()), fs::create_dir_all)
        .and_then(|()| if meta.is_ok() { fs::remove_file(&link) } else { Ok(()) })
        .and_then(|()| std::os::unix::fs::symlink(&target, &link));
    if let Err(e) = done {
        eprintln!("mainbus cli-install: cannot link {}: {e}", link.display());
        return Err(Exit(1));
    }
    println!("mainbus: {} -> {} (mainbus --help)", link.display(), target.display());
    Ok(())
}

/// Whether `.sops.yaml` still contains the placeholder recipient for `env`,
/// checked on identifier boundaries so `PLACEHOLDER_AGE_RECIPIENT_acme-pre`
/// does not falsely match `acme`.
fn has_placeholder(text: &str, env: &str) -> bool {
    let needle = format!("PLACEHOLDER_AGE_RECIPIENT_{env}");
    let bytes = text.as_bytes();
    let is_word = |b: u8| b.is_ascii_alphanumeric() || b == b'-' || b == b'_';
    let mut start = 0;
    while let Some(rel) = text[start..].find(&needle) {
        let pos = start + rel;
        let end = pos + needle.len();
        let before_ok = pos == 0 || !is_word(bytes[pos - 1]);
        let after_ok = end == bytes.len() || !is_word(bytes[end]);
        if before_ok && after_ok {
            return true;
        }
        start = end;
    }
    false
}

/// The pinned sops and the age key of the environment, and its recipient
/// in .sops.yaml (secrets-init writes them): checked before every secret
/// command. The pinned sops is the environment's release's, never one on
/// PATH; SOPS and AGE_KEY exported name others, as the Makefile's ?= took
/// them.
fn secrets_ready(ctx: &mut Ctx) -> Step<(Located, String, String)> {
    let l = ctx.located()?;
    let env = ctx.env_name().to_string();
    let sops = crate::run::var("SOPS").unwrap_or_else(|| format!("{}/sops", l.bin_dir));
    let age_key = crate::run::var("AGE_KEY").unwrap_or_else(|| format!("{}/age.key", l.secrets_dir));
    if !crate::run::executable(Path::new(&sops)) || !Path::new(&age_key).is_file() {
        return refuse(format!("No pinned sops or no age key for {env}: mainbus secrets-init -e {env}"));
    }
    let rules = Path::new(&l.data_root).join(".sops.yaml");
    if fs::read_to_string(&rules).is_ok_and(|t| has_placeholder(&t, &env)) {
        return refuse(format!("{} has no recipient for {env} yet: mainbus secrets-init -e {env}", rules.display()));
    }
    Ok((l, sops, age_key))
}

/// scripts/secret.py (https://docs.hardstaq.com/mainbus/secrets.html) in the environment's data root: the
/// editor is always nvim, vim or vi, sops works in a private TMPDIR, and
/// the result is decrypted and checked before the command succeeds.
fn secret(ctx: &mut Ctx) -> Step {
    let (l, sops, age_key) = secrets_ready(ctx)?;
    let v = |k: &str| ctx.val(k).unwrap_or("").to_string();
    let mut c = ctx.command("uv");
    c.current_dir(&l.data_root);
    c.env("MAINBUS_ENV", ctx.env_name()).env("MAINBUS_ENV_DIR", &l.env_dir).env("SOPS", &sops).env("AGE_KEY", &age_key);
    c.arg("run").arg("--quiet").arg("--project").arg(&ctx.root).arg("python").arg("-I");
    c.arg(ctx.root.join("scripts/secret.py"));
    match ctx.name.as_str() {
        "secret-new" => c.args(["new".to_string(), v("FILE"), v("NAMESPACE")]),
        "secret-edit" => c.args(["edit".to_string(), v("FILE")]),
        _ => {
            c.args(["set".to_string(), v("FILE")]);
            c.args(["--namespace".to_string(), v("NAMESPACE"), "--name".to_string(), v("NAME")]);
            c.args(["--keys".to_string(), v("KEYS")]);
            if ctx.yes("FORCE") {
                c.arg("--force");
            }
            &mut c
        }
    };
    ctx.run_quiet(c)
}

/// Every *.sops.yaml under a directory, sorted, not through symlinks.
fn sops_files(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = fs::read_dir(dir) else { return };
    let mut entries: Vec<_> = entries.flatten().collect();
    entries.sort_by_key(|e| e.file_name());
    for e in entries {
        let Ok(t) = e.file_type() else { continue };
        if t.is_dir() {
            sops_files(&e.path(), out);
        } else if t.is_file() && e.file_name().to_string_lossy().ends_with(".sops.yaml") {
            out.push(e.path());
        }
    }
}

/// Re-encrypts every secret of the environment to the recipients now in
/// .sops.yaml (key rotation, https://docs.hardstaq.com/mainbus/secrets.html); needs a key that decrypts
/// them today. A file that fails does not stop the others; the command
/// fails at the end, as xargs did.
fn secret_updatekeys(ctx: &mut Ctx) -> Step {
    let (l, sops, age_key) = secrets_ready(ctx)?;
    let env = ctx.env_name().to_string();
    ctx.say(format!(
        "mainbus secret-updatekeys: environment {env}, every *.sops.yaml under {}/clusters/{env}",
        l.data_root
    ));
    let data_root = PathBuf::from(&l.data_root);
    let mut files = Vec::new();
    sops_files(&data_root.join("clusters").join(&env), &mut files);
    let mut failed = false;
    for f in files {
        let rel = f.strip_prefix(&data_root).unwrap_or(&f).to_path_buf();
        let mut c = ctx.command(&sops);
        c.current_dir(&data_root).env("SOPS_AGE_KEY_FILE", &age_key);
        c.args(["--config", ".sops.yaml", "updatekeys", "--yes"]).arg(rel);
        failed |= ctx.run(c).is_err();
    }
    if failed { Err(Exit(1)) } else { Ok(()) }
}

/// scripts/hcloud-token.py with the environment's pinned sops: the
/// operator's recipients into .sops.yaml, or one token from a hidden
/// prompt (https://docs.hardstaq.com/mainbus/hcloud.html#the-token-ceremony).
fn hcloud_token(ctx: &mut Ctx) -> Step {
    let l = ctx.located()?;
    let env = ctx.env_name().to_string();
    let mut c = ctx.command("uv");
    // An exported SOPS wins, as it does for the frame (src/run/hcloud.rs).
    c.env("SOPS", crate::run::var("SOPS").unwrap_or_else(|| format!("{}/sops", l.bin_dir)));
    if let Some(i) = ctx.val("OPERATOR_IDENTITIES") {
        c.env("OPERATOR_IDENTITIES", ctx.typed_path(i));
    }
    c.arg("run").arg("--quiet").arg("--project").arg(&ctx.root).arg("python").arg("-I");
    c.arg(ctx.root.join("scripts/hcloud-token.py"));
    if ctx.name == "hcloud-operator-recipients" {
        c.arg("recipients").arg(&env);
    } else {
        c.arg("set").arg(&env).arg(ctx.val("PROJECT").unwrap_or(""));
        c.arg("--kind").arg(ctx.val("KIND").unwrap_or("write"));
    }
    if ctx.yes("FORCE") {
        c.arg("--force");
    }
    ctx.run_quiet(c)
}

/// scripts/aws-key.py with the environment's pinned sops, as hcloud_token:
/// the operator's recipients into .sops.yaml, or one access key from two
/// hidden prompts (https://docs.hardstaq.com/mainbus/aws.html#the-key-ceremony).
fn aws_key(ctx: &mut Ctx) -> Step {
    let l = ctx.located()?;
    let env = ctx.env_name().to_string();
    let mut c = ctx.command("uv");
    c.env("SOPS", crate::run::var("SOPS").unwrap_or_else(|| format!("{}/sops", l.bin_dir)));
    if let Some(i) = ctx.val("OPERATOR_IDENTITIES") {
        c.env("OPERATOR_IDENTITIES", ctx.typed_path(i));
    }
    c.arg("run").arg("--quiet").arg("--project").arg(&ctx.root).arg("python").arg("-I");
    c.arg(ctx.root.join("scripts/aws-key.py"));
    if ctx.name == "aws-operator-recipients" {
        c.arg("recipients").arg(&env);
    } else {
        c.arg("set").arg(&env).arg("--kind").arg(ctx.val("KIND").unwrap_or(""));
    }
    if ctx.yes("FORCE") {
        c.arg("--force");
    }
    ctx.run_quiet(c)
}

/// The IAM template the operator deploys by hand in the CloudFormation console
/// (ADR-0046): rendered into the environment repository, no credential,
/// no AWS call; run as secrets-init is.
fn aws_bootstrap(ctx: &mut Ctx) -> Step {
    let playbook = "ansible/playbooks/aws-bootstrap.yml";
    if !ctx.root.join(playbook).is_file() {
        return refuse(format!("mainbus aws-bootstrap: {playbook} is not in this checkout. Nothing was run."));
    }
    ctx.deps_lint()?;
    let l = ctx.located()?;
    ctx.say(format!("mainbus aws-bootstrap: environment {}", ctx.env_name()));
    let mut c = ctx.uv(&["ansible-playbook"]);
    c.arg("-i").arg(ctx.root.join("ansible/inventory")).arg("-i").arg(&l.inventory);
    c.arg(playbook);
    ctx.run(c)
}

/// An annotated tag at HEAD, locally; pushes nothing (the push is what
/// makes a release, .github/workflows/release.yml). The cheap checks
/// first, then lint and every suite one at a time, then the checks again
/// and the tag.
fn release_tag(ctx: &mut Ctx) -> Step {
    let Some(version) = ctx.val("VERSION").map(String::from) else {
        return refuse("usage: mainbus release-tag --version vX.Y.Z[-alpha.N|-beta.N|-rc.N] [--force-branch]");
    };
    let force: &[&str] = if ctx.yes("FORCE_BRANCH") { &["--force-branch"] } else { &[] };
    let mut c = ctx.uv(&["python", "scripts/release.py", "preflight", &version]);
    c.args(force);
    ctx.run(c)?;
    if lint(ctx).is_err() {
        eprintln!("release-tag: refused: mainbus lint failed, no tag created");
        return Err(Exit(1));
    }
    // The gate is the full run: every suite, one at a time, whatever
    // --suite or --jobs this command line could have had.
    ctx.values.retain(|(k, _)| k != "SUITE" && k != "JOBS");
    if test::test(ctx).is_err() {
        eprintln!("release-tag: refused: mainbus test failed, no tag created");
        return Err(Exit(1));
    }
    let mut c = ctx.uv(&["python", "scripts/release.py", "tag", &version]);
    c.args(force);
    ctx.run(c)
}

/// A lock file shared with other users of the machine, as the frame makes
/// its host lock (src/run/lock.rs): created mode 0666 only when missing,
/// then opened read-only by the shell that holds it, never with O_CREAT on
/// an existing file (fs.protected_regular).
pub fn shared_lock_file(path: &Path) {
    use std::os::unix::fs::OpenOptionsExt;
    if fs::symlink_metadata(path).is_err()
        && fs::OpenOptions::new().write(true).create_new(true).mode(0o666).open(path).is_ok()
    {
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o666));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn v(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
        pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect()
    }

    #[test]
    fn frame_arguments_as_bin_mainbus_took_them() {
        // The arguments, separated by |.
        type Case<'a> = (&'a str, &'a [(&'a str, &'a str)], &'a str);
        let cases: &[Case] = &[
            ("up", &[("BREAK_LOCK", "yes")], "up|lab"),
            ("down", &[("FORCE", "yes")], "down|lab|--force"),
            ("purge", &[("DELETE_AGE_KEY", "yes"), ("FORCE", "yes")], "down|lab|--purge|--delete-age-key|--force"),
            ("purge", &[], "down|lab|--purge"),
            ("purge", &[("LOGS_BUCKET", "yes")], "down|lab|--purge|--logs-bucket"),
            (
                "purge",
                &[("LOGS_BUCKET", "yes"), ("LOGS_BUCKET_PRE", "yes")],
                "down|lab|--purge|--logs-bucket|--logs-bucket-pre",
            ),
            (
                "purge",
                &[("DELETE_AGE_KEY", "yes"), ("LOGS_BUCKET", "yes"), ("LOGS_BUCKET_PRE", "yes"), ("FORCE", "yes")],
                "down|lab|--purge|--delete-age-key|--logs-bucket|--logs-bucket-pre|--force",
            ),
            // Passed as typed: the frame refuses --logs-bucket-pre without --logs-bucket.
            ("purge", &[("LOGS_BUCKET_PRE", "yes")], "down|lab|--purge|--logs-bucket-pre"),
            ("down", &[("LOGS_BUCKET", "yes")], "down|lab"),
            ("maintain", &[("REASON", "late night")], "maintain|lab|--reason|late night"),
            ("rebuild", &[("NODE", "lab-2"), ("FORCE", "yes")], "rebuild|lab|lab-2|--force"),
            ("rebuild", &[], "rebuild|lab"),
            // Without --node, refused before the frame (frame()); the frame
            // takes the --force for no node either (verbs::rebuild).
            ("rebuild", &[("FORCE", "yes")], "rebuild|lab|--force"),
            ("drill", &[], "drill|lab|all"),
            ("drill", &[("DRILL", "pitr"), ("KEEP", "yes")], "drill|lab|pitr|--keep"),
            ("test-full", &[], "test-full|lab|--target|local"),
            (
                "test-full",
                &[("KEEP", "yes"), ("REF", "topic"), ("FORCE", "yes")],
                "test-full|lab|--target|local|--keep|--ref|topic|--force",
            ),
            ("failover", &[("TO", "lab-3")], "failover|lab|lab-3"),
            ("hcloud-smoke", &[("OPERATOR_IDENTITIES", "/x")], "hcloud-smoke|lab"),
            ("backup", &[], "backup|lab"),
            ("restore", &[], "restore|lab"),
            (
                "restore",
                &[("FROM", "platform-0a1b2c3d"), ("FORCE", "yes"), ("PROD", "yes")],
                "restore|lab|--from|platform-0a1b2c3d|--force|--prod",
            ),
            ("aws-smoke", &[("OPERATOR_IDENTITIES", "/x"), ("BREAK_LOCK", "yes")], "aws-smoke|lab"),
        ];
        for (name, values, want) in cases {
            assert_eq!(frame_args(name, Some("lab"), &v(values)), want.split('|').collect::<Vec<_>>(), "{name}");
        }
        assert_eq!(frame_args("status", None, &[]), ["status"]);
    }

    #[test]
    fn placeholder_matches_on_identifier_boundaries() {
        assert!(!has_placeholder("age: PLACEHOLDER_AGE_RECIPIENT_acme-pre\n", "acme"));
        assert!(!has_placeholder("age: PLACEHOLDER_AGE_RECIPIENT_lab2\n", "lab"));
        assert!(!has_placeholder("age: XPLACEHOLDER_AGE_RECIPIENT_acme\n", "acme"));
        assert!(has_placeholder("age: PLACEHOLDER_AGE_RECIPIENT_acme-pre\n", "acme-pre"));
        assert!(has_placeholder("age: PLACEHOLDER_AGE_RECIPIENT_acme,age1xyz\n", "acme"));
        assert!(has_placeholder("age: \"PLACEHOLDER_AGE_RECIPIENT_acme\"\n", "acme"));
        assert!(has_placeholder(
            "age: PLACEHOLDER_AGE_RECIPIENT_acme-pre\nage: PLACEHOLDER_AGE_RECIPIENT_acme\n",
            "acme"
        ));
    }
}
