//! mainbus: see src/lib.rs (ADR-0043).
#![forbid(unsafe_code)]

use std::env;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use mainbus_cli::args::{self, Conf, Plan};
use mainbus_cli::commands::{self, Env};
use mainbus_cli::targets::{self, Ctx, Exit};
use mainbus_cli::{conf, root, run, version};

fn fail(msg: impl std::fmt::Display) -> ExitCode {
    let msg = msg.to_string();
    // The messages that name a command start with mainbus already.
    if msg.starts_with("mainbus ") {
        eprintln!("{msg}");
    } else {
        eprintln!("mainbus: {msg}");
    }
    ExitCode::from(2)
}

fn run_conf(c: Conf, paths: &conf::Paths, get: conf::Getenv, checkout: Option<&Path>) -> Result<String, String> {
    let cwd = env::current_dir().map_err(|e| format!("the current directory: {e}"))?;
    match c {
        Conf::Show => conf::show(paths, get, checkout),
        Conf::Env { name, source, git_ref } => conf::set_env(paths, get, &cwd, &name, &source, git_ref.as_deref()),
        Conf::Unset { env } => conf::unset(paths, &env),
    }
}

/// The environment a run wants, if it wants one: -e/--env of a command, the
/// verb's environment argument; else MAINBUS_ENV only for
/// commands that actually fall back to it.
fn wanted_env(plan: &Plan, get: conf::Getenv) -> Option<String> {
    let from_env = || get("MAINBUS_ENV").filter(|e| !e.is_empty());
    match plan {
        Plan::Target { name, env, .. } => {
            if env.is_some() {
                return env.clone();
            }
            if commands::find(name).is_some_and(|c| c.env == Env::Optional) { from_env() } else { None }
        }
        Plan::Verb { args, .. } => {
            let positional = args.get(1).filter(|a| !a.starts_with('-')).cloned();
            match args.first().map(String::as_str) {
                Some("use") => positional,
                Some("env" | "locate") => positional.or_else(from_env),
                Some("check") => positional.or_else(|| {
                    let whole = args.iter().any(|a| a == "--all" || a == "--repo" || a.starts_with("--repo="));
                    if whole { None } else { from_env() }
                }),
                _ => None,
            }
        }
        Plan::Help(_) | Plan::Version | Plan::Conf(_) => None,
    }
}

/// The frame's own form, `<verb> <environment> [args]`, as bin/mainbus
/// took it before the CLI, and as scripts/test-full.sh's phases still call
/// it: a verb of the frame whose second word is no option. The frame checks
/// it as it checks `mainbus run`.
fn frame_form(argv: &[String]) -> bool {
    argv.len() >= 2
        && (run::CHANGING.contains(&argv[0].as_str()) || run::READING.contains(&argv[0].as_str()))
        && !argv[1].starts_with('-')
}

fn exit(r: Result<(), Exit>) -> ExitCode {
    match r {
        Ok(()) => ExitCode::SUCCESS,
        Err(Exit(n)) => ExitCode::from(n),
    }
}

fn main() -> ExitCode {
    let argv: Vec<String> = env::args().skip(1).collect();
    // The run frame (src/run/), its own arguments as they are; not in
    // --help: the commands below start it.
    if argv.first().is_some_and(|a| a == "run") {
        return run::main(&argv[1..]);
    }
    if frame_form(&argv) {
        return run::main(&argv);
    }
    let plan = args::parse(&argv);
    if let Ok(Plan::Help(text)) = &plan {
        print!("{text}");
        return ExitCode::SUCCESS;
    }
    let plan = match plan {
        Ok(p) => p,
        Err(u) => {
            let code = fail(&u.message);
            // A changing command takes its environment from -e alone, never
            // from a variable: say which one was not read.
            if u.message.contains("needs the environment") {
                if let Some(e) = env::var("MAINBUS_ENV").ok().filter(|e| !e.is_empty()) {
                    eprintln!("{}", mainbus_cli::read_verbs_note(&e));
                }
                if let Some(e) = env::var("ENV").ok().filter(|e| !e.is_empty()) {
                    eprintln!("(ENV={e} from the shell is ignored: the environment is -e <env>.)");
                }
            }
            return code;
        }
    };
    let cwd = env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    // mainbus kubeconfig --domain: anyone's, with this binary alone. No
    // checkout, no config file, no resolver, no toolchain: it reads the
    // installation from its MainBus UI (src/targets/kubeconfig.rs).
    if let Plan::Target { name, env: None, values, dry_run } = &plan
        && commands::find(name).is_some_and(|c| c.env == Env::OrDomain)
        && values.iter().any(|(k, _)| k == commands::DOMAIN_VAR)
    {
        let mut ctx = Ctx::new(cwd.clone(), cwd, name, None, values.clone(), *dry_run, None);
        return exit(targets::run(&mut ctx));
    }
    let get = |k: &str| env::var(k).ok();
    let found =
        root::find(env::var_os("MAINBUS_ROOT").map(PathBuf::from), env::current_dir().ok(), env::current_exe().ok());
    let paths = match conf::Paths::new(&get) {
        Ok(p) => p,
        Err(e) => return fail(e),
    };
    if plan == Plan::Version {
        return match found.and_then(|(root, _)| version::text(&root)) {
            Ok(text) => {
                print!("{text}");
                ExitCode::SUCCESS
            }
            Err(e) => fail(e),
        };
    }
    // A config file that does not read stops every command: running without
    // its entries could pick another repository than the operator set.
    let cfg = match conf::load(&paths) {
        Ok(c) => c,
        Err(e) => return fail(e),
    };
    // conf needs no checkout; every other command does.
    let checkout = found.as_ref().ok().map(|(r, _)| r.clone());
    // Dispatch conf before mainbus_repos: conf never uses MAINBUS_REPOS and
    // must keep working to repair or unset stale config entries even when
    // MAINBUS_ENV points at one.
    if let Plan::Conf(c) = plan {
        return match run_conf(c, &paths, &get, checkout.as_deref()) {
            Ok(out) => {
                print!("{out}");
                ExitCode::SUCCESS
            }
            Err(e) => fail(e),
        };
    }
    let needs_checkout = matches!(plan, Plan::Target { .. } | Plan::Verb { .. });
    match (&found, needs_checkout) {
        (Err(e), true) => return fail(e),
        (Ok((_, Some(note))), true) => eprintln!("{note}"),
        _ => {}
    }
    let wanted = wanted_env(&plan, &get);
    // An environment of the config file reaches the resolver through
    // MAINBUS_REPOS (scripts/mainbus_locate.py): the registry's
    // repositories and the config's. Without one, nothing is set.
    let repos = match conf::mainbus_repos(&cfg, &paths, &get, wanted.as_deref()) {
        Ok((r, warnings)) => {
            for w in warnings {
                eprintln!("{w}");
            }
            r
        }
        Err(e) => return fail(e),
    };
    match plan {
        Plan::Help(_) | Plan::Version | Plan::Conf(_) => unreachable!("handled above"),
        Plan::Target { name, env, values, dry_run } => {
            let root = checkout.expect("checked above");
            let mut ctx = Ctx::new(root, cwd, &name, env, values, dry_run, repos);
            exit(targets::run(&mut ctx))
        }
        // From the current directory: `repo add <path>` and `check --repo`
        // take paths relative to it.
        Plan::Verb { args, dry_run } => {
            let root = checkout.expect("checked above");
            let ctx = Ctx::new(root, cwd, &args[0], None, Vec::new(), dry_run, repos);
            exit(ctx.exec_frame(&args, &[]))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn plan(argv: &[&str]) -> Plan {
        let owned: Vec<String> = argv.iter().map(|s| (*s).to_string()).collect();
        args::parse(&owned).unwrap()
    }

    #[test]
    fn wanted_env_only_reads_mainbus_env_for_commands_that_use_it() {
        let env_set = |k: &str| (k == "MAINBUS_ENV").then(|| "stale".to_string());
        // Commands that do not read MAINBUS_ENV must not fall back to it.
        assert_eq!(wanted_env(&plan(&["lint"]), &env_set), None);
        assert_eq!(wanted_env(&plan(&["use", "--none"]), &env_set), None);
        assert_eq!(wanted_env(&plan(&["envs"]), &env_set), None);
        assert_eq!(wanted_env(&plan(&["repo", "list"]), &env_set), None);
        assert_eq!(wanted_env(&plan(&["repo", "add", "/tmp/r"]), &env_set), None);
        assert_eq!(wanted_env(&plan(&["check", "--all"]), &env_set), None);
        assert_eq!(wanted_env(&plan(&["check", "--repo", "/tmp/r"]), &env_set), None);
        assert_eq!(wanted_env(&plan(&["conf", "show"]), &env_set), None);
        // Commands that do fall back to MAINBUS_ENV still see it, and an explicit arg wins.
        assert_eq!(wanted_env(&plan(&["status"]), &env_set).as_deref(), Some("stale"));
        assert_eq!(wanted_env(&plan(&["status", "-e", "hlab"]), &env_set).as_deref(), Some("hlab"));
        assert_eq!(wanted_env(&plan(&["env"]), &env_set).as_deref(), Some("stale"));
        assert_eq!(wanted_env(&plan(&["locate"]), &env_set).as_deref(), Some("stale"));
        assert_eq!(wanted_env(&plan(&["check"]), &env_set).as_deref(), Some("stale"));
        assert_eq!(wanted_env(&plan(&["use", "-e", "hlab"]), &env_set).as_deref(), Some("hlab"));
        // The environment before the command is the same one.
        assert_eq!(wanted_env(&plan(&["-e", "hlab", "status"]), &env_set).as_deref(), Some("hlab"));
        assert_eq!(wanted_env(&plan(&["-ne", "hlab", "use"]), &env_set).as_deref(), Some("hlab"));
        assert_eq!(wanted_env(&plan(&["--env=hlab", "locate"]), &env_set).as_deref(), Some("hlab"));
    }
}
