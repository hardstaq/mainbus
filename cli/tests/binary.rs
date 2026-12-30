//! The built binary on a throwaway checkout: stub scripts and a stub uv
//! that print what reached them, so what the operator types arrives in the
//! step exactly as typed. Never the repository's scripts, never an
//! environment.

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

/// Prints its arguments, one per line in brackets, and where it ran.
const STUB: &str = "#!/bin/sh\nprintf '%s' \"$(basename \"$0\")\"; for a in \"$@\"; do printf ' [%s]' \"$a\"; done; printf ' from %s\\n' \"$PWD\"\n";

struct Checkout(PathBuf);

fn exe(path: &Path, text: &str) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, text).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

impl Checkout {
    fn new(name: &str) -> Checkout {
        let dir = std::env::temp_dir().join(format!("mainbus-cli-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("cli")).unwrap();
        fs::write(dir.join("cli/Cargo.toml"), "").unwrap();
        exe(&dir.join("bin/mainbus"), "#!/bin/sh\nexit 99\n");
        exe(&dir.join("scripts/credentials.sh"), STUB);
        exe(&dir.join("scripts/trust-ca.sh"), "#!/bin/sh\nexit 3\n");
        exe(&dir.join("scripts/collections.sh"), "#!/bin/sh\nexit 0\n");
        exe(&dir.join("stub/uv"), STUB);
        fs::write(dir.join("scripts/mainbus_locate.py"), "").unwrap();
        Checkout(dir.canonicalize().unwrap())
    }

    fn run(&self, cwd: &Path, args: &[&str]) -> Output {
        self.command(cwd, args).output().unwrap()
    }

    fn command(&self, cwd: &Path, args: &[&str]) -> Command {
        let mut c = Command::new(env!("CARGO_BIN_EXE_mainbus"));
        c.args(args)
            .current_dir(cwd)
            .env("MAINBUS_ROOT", &self.0)
            .env("PATH", format!("{}:/usr/bin:/bin", self.0.join("stub").display()))
            // Never the workstation's config file, registry or caches.
            .env("HOME", self.0.join("home"))
            .env("MAINBUS_CONFIG", self.0.join("home/config.toml"))
            .env_remove("XDG_CONFIG_HOME")
            .env_remove("XDG_CACHE_HOME")
            .env_remove("XDG_DATA_HOME")
            .env_remove("MAINBUS_REPOS")
            .env_remove("MAINBUS_ENV")
            .env_remove("MAINBUS_BIN");
        c
    }

    fn exe(&self) -> String {
        Path::new(env!("CARGO_BIN_EXE_mainbus")).canonicalize().unwrap().display().to_string()
    }
}

impl Drop for Checkout {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn stdout(o: &Output) -> String {
    String::from_utf8_lossy(&o.stdout).into_owned()
}

fn stderr(o: &Output) -> String {
    String::from_utf8_lossy(&o.stderr).into_owned()
}

#[test]
fn a_command_runs_its_script_from_the_checkout_with_the_environment() {
    let c = Checkout::new("credentials");
    let elsewhere = std::env::temp_dir().canonicalize().unwrap();
    let o = c.run(&elsewhere, &["credentials", "-e", "hlab"]);
    assert!(o.status.success(), "{}", stderr(&o));
    assert_eq!(stdout(&o), format!("credentials.sh [hlab] from {}\n", c.0.display()));
    // Said on stderr first, as make echoed its recipe.
    assert!(stderr(&o).contains("scripts/credentials.sh hlab"), "{}", stderr(&o));
}

#[test]
fn a_step_s_failure_is_mainbus_s() {
    let c = Checkout::new("fail");
    let o = c.run(&c.0, &["trust-ca", "-e", "hlab"]);
    assert_eq!(o.status.code(), Some(3), "{}", stderr(&o));
}

#[test]
fn dry_run_prints_and_runs_nothing() {
    let c = Checkout::new("dry");
    let o = c.run(&c.0, &["-n", "credentials", "-e", "local"]);
    assert!(o.status.success());
    assert_eq!(stdout(&o), "scripts/credentials.sh local\n");
    let o = c.run(&c.0, &["-n", "up", "-e", "hlab"]);
    assert_eq!(stdout(&o), format!("MAINBUS_ROOT={} {} run up hlab\n", c.0.display(), c.exe()));
    // The environment before the command, and the short options bundled:
    // the same line.
    for args in
        [&["-e", "hlab", "-n", "up"][..], &["-ne", "hlab", "up"], &["up", "-nehlab"], &["--env=hlab", "up", "-n"]]
    {
        let o = c.run(&c.0, args);
        assert_eq!(stdout(&o), format!("MAINBUS_ROOT={} {} run up hlab\n", c.0.display(), c.exe()), "{args:?}");
    }
    let o = c.run(&c.0, &["down", "--dry-run", "-e", "hlab", "--force", "--break-lock"]);
    assert_eq!(
        stdout(&o),
        format!("BREAK_LOCK=yes MAINBUS_ROOT={} {} run down hlab --force\n", c.0.display(), c.exe())
    );
}

#[test]
fn a_value_reaches_the_frame_as_one_argument() {
    let c = Checkout::new("value");
    let reason = "it's late $(echo EXPANDED) $HOME # not a comment";
    let o = c.run(&c.0, &["-n", "maintain", "--env", "hlab", "--reason", reason]);
    assert!(o.status.success(), "{}", stderr(&o));
    assert!(stdout(&o).ends_with(&format!(" run maintain hlab --reason '{}'\n", reason.replace('\'', "'\\''"))));
}

#[test]
fn verbs_run_in_the_frame_from_the_current_directory() {
    let c = Checkout::new("verb");
    let elsewhere = std::env::temp_dir().canonicalize().unwrap();
    let o = c.run(&elsewhere, &["use", "-e", "hlab"]);
    assert!(o.status.success(), "{}", stderr(&o));
    let want = format!(
        "uv [run] [--quiet] [--project={0}] [python] [-I] [{0}/scripts/mainbus_locate.py] [use] [hlab] from {1}\n",
        c.0.display(),
        elsewhere.display()
    );
    assert_eq!(stdout(&o), want);
}

#[test]
fn the_frame_s_own_form_reaches_the_frame() {
    let c = Checkout::new("frame-form");
    // No uv on this PATH: the frame says so, which the CLI's parser never would.
    let o = Command::new(env!("CARGO_BIN_EXE_mainbus"))
        .args(["up", "hlab"])
        .env("MAINBUS_ROOT", &c.0)
        .env("PATH", "/nonexistent")
        .output()
        .unwrap();
    assert_eq!(o.status.code(), Some(1));
    assert!(stderr(&o).contains("needs uv on PATH"), "{}", stderr(&o));
    assert!(stderr(&o).contains("https://docs.hardstaq.com/mainbus/new-workstation.html"), "{}", stderr(&o));
}

#[test]
fn refusals_exit_2_and_run_nothing() {
    let c = Checkout::new("refuse");
    for args in [
        &["up"][..],
        &["purge", "hlab"],
        &["lint", "-e", "x"],
        &["up", "-e", "x", "--nope"],
        &["frob"],
        &["-e", "x", "lint"],
        &["-e", "x", "up", "-e", "y"],
        &["up", "-nx"],
        &["up", "-en", "x"],
    ] {
        let o = c.run(&c.0, args);
        assert_eq!(o.status.code(), Some(2), "{args:?}");
        assert_eq!(stdout(&o), "", "{args:?}");
    }
}

#[test]
fn an_environment_of_the_config_file_reaches_the_frame_through_mainbus_repos() {
    let c = Checkout::new("repos");
    let repo = c.0.join("env-hlab");
    fs::create_dir_all(repo.join("environments/hlab/inventory")).unwrap();
    fs::write(repo.join("environments/hlab/inventory/environment.yml"), "all: {}\n").unwrap();
    let o = c.run(&c.0, &["-n", "up", "-e", "hlab"]);
    assert!(!stdout(&o).contains("MAINBUS_REPOS"), "{}", stdout(&o));
    let o = c.run(&c.0, &["conf", "env", "hlab", "env-hlab"]);
    assert!(o.status.success(), "{}", stderr(&o));
    let o = c.run(&c.0, &["-n", "up", "-e", "hlab"]);
    assert!(stdout(&o).contains(&format!("MAINBUS_REPOS={} ", repo.display())), "{}", stdout(&o));
    let o = c.run(&c.0, &["credentials", "-e", "hlab"]);
    assert!(stderr(&o).contains(&format!("MAINBUS_REPOS={} scripts/credentials.sh", repo.display())), "{}", stderr(&o));
}

#[test]
fn a_config_file_that_does_not_read_stops_every_command() {
    let c = Checkout::new("badconf");
    fs::create_dir_all(c.0.join("home")).unwrap();
    fs::write(c.0.join("home/config.toml"), "[tools]\n").unwrap();
    let o = c.run(&c.0, &["credentials", "-e", "hlab"]);
    assert_eq!(o.status.code(), Some(2));
    assert!(stderr(&o).contains("line 1: unknown table"), "{}", stderr(&o));
    assert_eq!(stdout(&o), "");
}

#[test]
fn conf_has_no_dry_run_and_writes_nothing_under_one() {
    let c = Checkout::new("conf-dry");
    let repo = c.0.join("env-hlab");
    fs::create_dir_all(repo.join("environments/hlab/inventory")).unwrap();
    fs::write(repo.join("environments/hlab/inventory/environment.yml"), "all: {}\n").unwrap();
    let o = c.run(&c.0, &["-n", "conf", "env", "hlab", "env-hlab"]);
    assert_eq!(o.status.code(), Some(2), "{}", stdout(&o));
    assert!(!c.0.join("home/config.toml").exists());
    let o = c.run(&c.0, &["-n", "conf", "env", "hlab", "file:///nowhere/env.git"]);
    assert_eq!(o.status.code(), Some(2));
    assert!(!c.0.join("home/.local/share/mainbus").exists());
    assert!(c.run(&c.0, &["-n", "conf", "show"]).status.success());
}

#[test]
fn an_environment_that_is_no_name_runs_nothing() {
    let c = Checkout::new("envname");
    for args in [&["down", "-e", "prod --purge"][..], &["up", "--env=x;id"], &["use", "-e", "$(id)"]] {
        let o = c.run(&c.0, args);
        assert_eq!(o.status.code(), Some(2), "{args:?}");
        assert_eq!(stdout(&o), "", "{args:?}");
    }
}

#[test]
fn deps_takes_its_extras_from_the_flag_alone() {
    let c = Checkout::new("deps-extras");
    let o = c.run(&c.0, &["-n", "deps", "--extras", "hcloud"]);
    assert_eq!(stdout(&o).lines().next(), Some("uv sync --extra hcloud"), "{}", stderr(&o));
    let o = c.command(&c.0, &["-n", "deps"]).env("DEPS_EXTRAS", "libvirt").output().unwrap();
    assert_eq!(stdout(&o).lines().next(), Some("uv sync --extra libvirt --extra hcloud"), "the shell's is not read");
}

#[test]
fn stale_config_entry_with_mainbus_env_does_not_block_recovery_or_unrelated_commands() {
    let c = Checkout::new("stale-conf");
    let valid = c.0.join("env-valid");
    fs::create_dir_all(valid.join("environments/stale/inventory")).unwrap();
    fs::write(valid.join("environments/stale/inventory/environment.yml"), "all: {}\n").unwrap();
    let cfg = c.0.join("home/config.toml");
    fs::create_dir_all(cfg.parent().unwrap()).unwrap();
    let stale_toml = "[env.stale]\nsource = \"/nonexistent/mainbus-env-stale\"\n";
    fs::write(&cfg, stale_toml).unwrap();

    // conf show succeeds without spurious mainbus_repos warnings on stderr.
    let o = c.command(&c.0, &["conf", "show"]).env("MAINBUS_ENV", "stale").output().unwrap();
    assert!(o.status.success(), "{}", stderr(&o));
    assert!(!stderr(&o).contains("left out of this run"), "{}", stderr(&o));

    // use --none and -n lint do not read MAINBUS_ENV, so stale does not block them.
    let o = c.command(&c.0, &["use", "--none"]).env("MAINBUS_ENV", "stale").output().unwrap();
    assert!(o.status.success(), "{}", stderr(&o));
    for tool in ["cargo", "rustc", "rustdoc", "rustfmt", "cargo-fmt", "cargo-clippy", "clippy-driver"] {
        exe(&c.0.join("stub").join(tool), "#!/bin/sh\nexit 0\n");
    }
    let o = c
        .command(&c.0, &["-n", "lint"])
        .env("MAINBUS_ENV", "stale")
        .env("MAINBUS_BIN", c.0.join("stub"))
        .output()
        .unwrap();
    assert!(o.status.success(), "{}", stderr(&o));

    // status is Env::Optional and falls back to MAINBUS_ENV=stale, so it still refuses with exit 2.
    let o = c.command(&c.0, &["-n", "status"]).env("MAINBUS_ENV", "stale").output().unwrap();
    assert_eq!(o.status.code(), Some(2), "{}", stdout(&o));
    assert!(stderr(&o).contains("environment stale"), "{}", stderr(&o));

    // Recovery via conf env succeeds even while MAINBUS_ENV=stale is exported.
    let o = c.command(&c.0, &["conf", "env", "stale", "env-valid"]).env("MAINBUS_ENV", "stale").output().unwrap();
    assert!(o.status.success(), "{}", stderr(&o));

    // Recovery via conf unset succeeds too when stale again.
    fs::write(&cfg, stale_toml).unwrap();
    let o = c.command(&c.0, &["conf", "unset", "env", "stale"]).env("MAINBUS_ENV", "stale").output().unwrap();
    assert!(o.status.success(), "{}", stderr(&o));
}

#[test]
fn test_isolates_mainbus_config_from_workstation() {
    let c = Checkout::new("test-config");
    let repo = c.0.join("env-hlab");
    fs::create_dir_all(repo.join("environments/hlab/inventory")).unwrap();
    fs::write(repo.join("environments/hlab/inventory/environment.yml"), "all: {}\n").unwrap();
    fs::create_dir_all(c.0.join("tests")).unwrap();
    fs::write(
        c.0.join("tests/suites.toml"),
        "[probe]\nseconds = 1\nwhat = \"probe\"\npaths = \"tests/\"\nrun = [\n  \"\\\"$MAINBUS\\\" -n credentials -e local\",\n]\n",
    )
    .unwrap();
    let o = c.run(&c.0, &["conf", "env", "hlab", "env-hlab"]);
    assert!(o.status.success(), "{}", stderr(&o));
    // Outside `mainbus test`, credentials sees MAINBUS_REPOS from config.toml.
    let o = c.run(&c.0, &["-n", "credentials", "-e", "local"]);
    assert!(stdout(&o).contains("MAINBUS_REPOS="), "{}", stdout(&o));
    // Inside `mainbus test`, MAINBUS_CONFIG=/dev/null isolates the child from config.toml.
    let o = c.command(&c.0, &["test", "--suite", "probe"]).env("MAINBUS_BIN", c.0.join("stub")).output().unwrap();
    assert!(o.status.success(), "stdout:\n{}\nstderr:\n{}", stdout(&o), stderr(&o));
    assert!(stdout(&o).contains("\nscripts/credentials.sh local\n"), "{}", stdout(&o));
    assert!(!stdout(&o).contains("MAINBUS_REPOS="), "{}", stdout(&o));
}

#[test]
fn version_names_a_release_only_at_its_tag() {
    let c = Checkout::new("version");
    exe(&c.0.join("scripts/tools-bin.sh"), "#!/bin/sh\necho /x/bin/v0.3.0\n");
    let version = || {
        let o = c.run(&c.0, &["--version"]);
        assert!(o.status.success(), "{}", stderr(&o));
        stdout(&o)
    };
    assert_eq!(version(), "mainbus v0.3.0, from a copy without its Git history\n");
    let git = |args: &[&str]| {
        let mut all = vec!["-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"];
        all.extend(["-c", "tag.gpgsign=false", "-C", c.0.to_str().unwrap()]);
        all.extend(args);
        let o = Command::new("git").args(all).env("HOME", c.0.join("home")).output().unwrap();
        assert!(o.status.success(), "{}", stderr(&o));
        stdout(&o).trim().to_string()
    };
    git(&["init", "-q"]);
    git(&["add", "-A"]);
    git(&["commit", "-qm", "one"]);
    let commit = git(&["rev-parse", "--short=8", "HEAD"]);
    assert_eq!(version(), format!("mainbus v0.3.0, not a release: commit {commit}\n"));
    git(&["tag", "-a", "-m", "v0.2.0", "v0.2.0"]);
    assert_eq!(version(), "mainbus v0.2.0\n");
    fs::write(c.0.join("cli/Cargo.toml"), "changed\n").unwrap();
    assert_eq!(version(), "mainbus v0.2.0, with local changes\n");
    // Alone only: no command takes it.
    let o = c.run(&c.0, &["--version", "up"]);
    assert_eq!((o.status.code(), stdout(&o)), (Some(2), String::new()));
}
