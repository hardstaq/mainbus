//! The command line, turned into what to run. No parser crate: the table in
//! commands.rs says which flags each command has, and this reads them.

use crate::commands::{self, Command, Env, Kind, Runs};
use crate::config;

/// What the command line asks for.
#[derive(Debug, PartialEq, Eq)]
pub enum Plan {
    /// Text for stdout, exit 0.
    Help(String),
    /// `mainbus --version` (src/version.rs).
    Version,
    /// A command of the frame or the CLI's own (src/targets/), with its
    /// environment and its flags by their make variable (FORCE, NODE).
    Target { name: String, env: Option<String>, values: Vec<(String, String)>, dry_run: bool },
    /// `mainbus run <verb> args...`, the arguments as given, from the
    /// current directory.
    Verb { args: Vec<String>, dry_run: bool },
    /// The config file (src/conf.rs).
    Conf(Conf),
}

#[derive(Debug, PartialEq, Eq)]
pub enum Conf {
    Show,
    Env { name: String, source: String, git_ref: Option<String> },
    Unset { env: String },
}

const CONF_USAGE: &str = "mainbus conf show\n\
    \x20      mainbus conf env <name> <local dir | git remote [ref]>\n\
    \x20      mainbus conf unset env <name>   back to the registry alone\n";

/// A usage error: the message, and whether the command is unknown.
#[derive(Debug, PartialEq, Eq)]
pub struct Usage {
    pub message: String,
    pub unknown: Option<String>,
}

fn usage(message: impl Into<String>) -> Usage {
    Usage { message: message.into(), unknown: None }
}

pub fn overview() -> String {
    let mut s = format!(
        "mainbus: MainBus's command line; the documentation is at {}/.\n\n\
         usage: mainbus [-n] [-e <name>] <command> [-n] [-e <name>] [flags]\n\
         \x20      mainbus <command> --help    its flags\n\n\
         -n, --dry-run      print the command that would run, run nothing (backup, restore:\n\
         \x20                  read the cluster, print what they would change, change nothing)\n\
         -e, --env <name>   the environment, for a command that takes one; also --env=<name>\n\
         -h, --help         this help, or a command's\n\
         --version          the MainBus release of the checkout; alone, with no command\n\n\
         Each goes before the command or after it; -e twice must name the same environment.\n\
         Short options bundle, getopt's way: -ne <name> and -ne<name> are -n -e <name>, -hn is help.\n\n\
         commands:\n",
        crate::DOCS_URL
    );
    for c in commands::COMMANDS.iter().filter(|c| !c.hidden) {
        let env = match c.env {
            Env::Required => " -e <env>",
            Env::Optional => " [-e <env>]",
            Env::OrDomain => " -e <env>|--domain <d>",
            Env::None => "",
        };
        s.push_str(&format!("  {:<36} {}\n", format!("{}{}", c.name, env), c.help));
    }
    s
}

fn command_help(c: &Command) -> String {
    let mut s = format!("mainbus {}: {}\n\n", c.name, c.help);
    if c.name == "conf" {
        s.push_str(&format!("usage: {CONF_USAGE}\nThe file: MAINBUS_CONFIG, else $XDG_CONFIG_HOME/mainbus/config.toml, else ~/.config/mainbus/config.toml; no secret in it, ever.\n"));
        return s;
    }
    if c.runs == Runs::Verb {
        s.push_str(&format!(
            "Runs the verb {} with the arguments as given (-e/--env <name>, before {} or after it,\n\
             becomes its first argument; -ne <name> is -n -e <name>).\n",
            c.name, c.name
        ));
        if c.name == "locate" {
            s.push_str(LOCATE_HELP);
        }
        return s;
    }
    s.push_str(&format!(
        "usage: mainbus [-n] {}{} [flags]\n",
        if c.env == Env::None { "" } else { "[-e <name>] " },
        c.name
    ));
    match c.env {
        Env::Required => s.push_str("  -e, --env <name>      the environment (required)\n"),
        Env::Optional => s.push_str("  -e, --env <name>      the environment (else MAINBUS_ENV, mainbus use)\n"),
        Env::OrDomain => s.push_str("  -e, --env <name>      the environment (the operator's), or --domain instead\n"),
        Env::None => {}
    }
    for f in c.flags {
        let arg = match f.kind {
            Kind::Yes => format!("--{}", f.long),
            Kind::Value | Kind::List => format!("--{} <{}>", f.long, f.long),
        };
        s.push_str(&format!("  {arg:<21} {}\n", f.help));
    }
    s.push_str(if c.env == Env::None {
        "  -n, --dry-run         print what would run, run nothing\n\n\
         -n and -h go before the command or after it, and bundle (-nh is help).\n"
    } else {
        "  -n, --dry-run         print what would run, run nothing\n\n\
         -n, -e and -h go before the command or after it, and bundle getopt's way:\n\
         -ne <name> and -ne<name> are -n -e <name>; -en <name> is -e n, refused.\n"
    });
    if c.name == "kubeconfig" {
        s.push_str(KUBECONFIG_HELP);
    }
    s
}

/// What tools outside MainBus may rely on (scripts/mainbus_locate.py).
const LOCATE_HELP: &str = "\n\
    usage: mainbus locate [<env>] [--json | --sh | --field <f> ...] [--live]\n\
    \x20 --json        every field as one JSON object\n\
    \x20 --sh          every field as locate_<field>=<value>, then one export line\n\
    \x20 --field <f>   one field's value per line, in the order given\n\
    \x20 --live        refuse an example environment\n\n\
    A stable interface: external tools may rely on its fields (their names and meaning),\n\
    on its exit code (0 found, 2 refused) and on the run lock, the file the field `lock`\n\
    names, ${MAINBUS_LOCK_DIR:-/tmp}/mainbus-<env>.lock, held (flock) while a verb\n\
    changes the environment. A field may be added; none is renamed or removed without\n\
    a release note.\n";

const KUBECONFIG_HELP: &str = "\n\
    Exactly one of -e <env> and --domain <domain>.\n\
    Shows a URL and a code: sign in at the installation's authentik from any browser, on any\n\
    device (the OAuth 2.0 device code grant); no browser is needed where this runs. Then writes\n\
    a kubeconfig with your own ID token of the application kubernetes, valid 24 hours and not\n\
    refreshed (run it again then), mode 0600, and says who Kubernetes takes you for\n\
    (oidc:<sub>, oidc:<group>) and until when. Never your default kubeconfig nor the\n\
    environment's .secrets/kubeconfig; an existing file only with --force. Needs curl.\n\
    -e <env>: reads the environment's domain, .secrets/mainbus-ca.crt and the server and CA of\n\
    .secrets/kubeconfig's cluster.\n\
    --domain <domain>: needs only this binary, no checkout or repository: reads the API server,\n\
    its CA and authentik's issuer from https://ui.<domain>/kubectl/cluster (the MainBus UI,\n\
    through the VPN unless the installation made it public), trusting the system's CAs, where\n\
    mainbus-ca is installed, or only --ca <file>; signs in at https://auth.<domain> only.\n\
    https://docs.hardstaq.com/mainbus/cluster-access.html#a-kubeconfig-from-any-browser-mainbus-kubeconfig\n";

/// A value as a flag takes it: no newline or NUL, in any value.
fn plain_value(var: &str, value: &str) -> Result<String, Usage> {
    if value.contains('\n') || value.contains('\0') {
        return Err(usage(format!("{var}: a newline is not allowed in the value")));
    }
    Ok(value.to_string())
}

/// The environment of -e/--env: a name as the resolver takes it, so it is
/// one word of no meaning to the shell.
fn env_name(opt: &str, value: &str) -> Result<String, Usage> {
    if !config::valid_env_name(value) {
        return Err(usage(format!("{opt} '{value}': an environment name is ^[a-z][a-z0-9-]{{0,11}}$")));
    }
    Ok(value.to_string())
}

/// The value of an option: `--flag=value`, or the next argument.
fn take_value<'a>(
    name: &str,
    inline: Option<&'a str>,
    rest: &mut impl Iterator<Item = &'a String>,
) -> Result<&'a str, Usage> {
    let v = match inline {
        Some(v) => v,
        None => rest.next().map(String::as_str).ok_or_else(|| usage(format!("{name} needs a value")))?,
    };
    if v.is_empty() || (inline.is_none() && v.starts_with('-')) {
        return Err(usage(format!("{name} needs a value, not '{v}'")));
    }
    Ok(v)
}

/// The CLI's short options, the only letters a bundle may hold.
const SHORT: &str = "neh";

/// A short option of a bundle: -e with the rest of the word, if any.
#[derive(Debug, PartialEq, Eq)]
enum Short<'a> {
    DryRun,
    Help,
    Env(Option<&'a str>),
}

/// A bundle of short options split getopt's way:
/// `-ne hlab` is -n, then -e taking the next argument; `-nehlab` is -n,
/// then -e taking the rest of the word, as the first letter that takes a
/// value always does. None for what is no bundle: a word, a long option,
/// `-`, one short option alone. Err with the first letter that is none
/// of -n, -e, -h.
fn bundle(a: &str) -> Option<Result<Vec<Short<'_>>, char>> {
    let letters = a.strip_prefix('-').filter(|l| l.chars().count() > 1 && !l.starts_with('-'))?;
    let mut out = Vec::new();
    for (i, c) in letters.char_indices() {
        match c {
            'n' => out.push(Short::DryRun),
            'h' => out.push(Short::Help),
            'e' => {
                let rest = &letters[i + 1..];
                out.push(Short::Env((!rest.is_empty()).then_some(rest)));
                break;
            }
            other => return Some(Err(other)),
        }
    }
    Some(Ok(out))
}

/// Whether an argument asks for help: -h, --help, or a bundle with -h
/// before its -e (`-hn`; `-eh` is -e with the value h).
fn is_help(a: &str) -> bool {
    a == "-h" || a == "--help" || matches!(bundle(a), Some(Ok(s)) if s.contains(&Short::Help))
}

/// An option every command reads the same way, before the command name
/// or after it.
#[derive(Debug, PartialEq, Eq)]
enum Shared {
    DryRun,
    Help,
    Env(String),
}

/// What one argument is to the shared options.
enum Read {
    /// -n/--dry-run, -h/--help, -e/--env <name>, --env=<name>, or a
    /// bundle of the short ones, in their order.
    Options(Vec<Shared>),
    /// A bundle with this letter, which is no short option of the CLI.
    Unknown(char),
    /// Anything else: a word, a long option of the command, `--`.
    Other,
}

/// The shared options of one argument, the value of an -e from the rest
/// of the word or the next argument: the one place -n, -e and -h are
/// read, before the command and after it. `no_env` names a command that
/// takes no environment, for which any -e is refused before its value.
fn read<'a>(a: &'a str, rest: &mut impl Iterator<Item = &'a String>, no_env: Option<&str>) -> Result<Read, Usage> {
    let refuse_env = || match no_env {
        Some(name) => Err(usage(format!("mainbus {name} takes no environment"))),
        None => Ok(()),
    };
    let one = |s: Shared| Ok(Read::Options(vec![s]));
    match a {
        "-n" | "--dry-run" => return one(Shared::DryRun),
        "-h" | "--help" => return one(Shared::Help),
        "-e" | "--env" => {
            refuse_env()?;
            return one(Shared::Env(env_name(a, take_value(a, None, rest)?)?));
        }
        _ => {}
    }
    if let Some(v) = a.strip_prefix("--env=") {
        refuse_env()?;
        return one(Shared::Env(env_name("--env", take_value("--env", Some(v), rest)?)?));
    }
    let shorts = match bundle(a) {
        None => return Ok(Read::Other),
        Some(Err(c)) => return Ok(Read::Unknown(c)),
        Some(Ok(s)) => s,
    };
    let mut out = Vec::new();
    for s in shorts {
        out.push(match s {
            Short::DryRun => Shared::DryRun,
            Short::Help => Shared::Help,
            Short::Env(attached) => {
                refuse_env()?;
                // getopt's meaning kept: `-en hlab` is -e with the value n.
                // A lone option letter is no environment anyone meant.
                if let Some(v) = attached.filter(|v| v.len() == 1 && SHORT.contains(*v)) {
                    let before = &a[1..a.len() - 2];
                    let hint = if v == "e" {
                        String::new()
                    } else {
                        format!("; -{v} and -e together are -{before}{v}e <name>")
                    };
                    return Err(usage(format!(
                        "{a}: -e takes the rest of the word as its value, here '{v}', which is no environment{hint}"
                    )));
                }
                Shared::Env(env_name("-e", take_value("-e", attached, rest)?)?)
            }
        });
    }
    Ok(Read::Options(out))
}

/// The environment given once more: the same value is the same
/// environment; another one is refused, both named.
fn set_env(slot: &mut Option<String>, v: String) -> Result<(), Usage> {
    match slot {
        Some(old) if *old != v => Err(twice(old, &v)),
        _ => {
            *slot = Some(v);
            Ok(())
        }
    }
}

fn twice(a: &str, b: &str) -> Usage {
    usage(format!("the environment is given twice, as '{a}' and as '{b}'"))
}

/// The help of a command by its name, or the overview.
fn help_of(name: Option<&String>) -> Result<Plan, Usage> {
    match name {
        Some(n) => match commands::find(n) {
            Some(c) => Ok(Plan::Help(command_help(c))),
            None => Err(Usage { message: format!("unknown command {n}"), unknown: Some(n.clone()) }),
        },
        None => Ok(Plan::Help(overview())),
    }
}

/// The arguments after the program name.
pub fn parse(args: &[String]) -> Result<Plan, Usage> {
    if args == ["--version"] {
        return Ok(Plan::Version);
    }
    let mut it = args.iter();
    let mut dry_run = false;
    let mut env: Option<String> = None;
    let name = loop {
        let a = match it.next() {
            // `mainbus help <command>` is `mainbus <command> --help`.
            Some(a) if a == "help" => return help_of(it.next()),
            None => return help_of(None),
            Some(a) if !a.starts_with('-') => break a,
            Some(a) => a,
        };
        match read(a, &mut it, None)? {
            Read::Options(opts) => {
                for o in opts {
                    match o {
                        Shared::DryRun => dry_run = true,
                        Shared::Help => return help_of(it.next()),
                        Shared::Env(v) => set_env(&mut env, v)?,
                    }
                }
            }
            Read::Unknown(c) => return Err(usage(format!("unknown option -{c} (mainbus --help)"))),
            Read::Other => return Err(usage(format!("unknown option {a} (mainbus --help)"))),
        }
    };
    let Some(cmd) = commands::find(name) else {
        return Err(Usage {
            message: format!("unknown command {name} (mainbus --help)"),
            unknown: Some(name.to_string()),
        });
    };
    let rest: Vec<String> = it.cloned().collect();
    // A bundle is split only before `--`; -h and --help count anywhere.
    let before_dashes = rest.iter().take_while(|a| *a != "--").count();
    if rest.iter().enumerate().any(|(i, a)| a == "-h" || a == "--help" || (i < before_dashes && is_help(a))) {
        return Ok(Plan::Help(command_help(cmd)));
    }
    if env.is_some() && cmd.env == Env::None {
        return Err(usage(format!("mainbus {} takes no environment", cmd.name)));
    }
    match cmd.runs {
        Runs::Verb => parse_verb(cmd, &rest, dry_run, env),
        Runs::Frame | Runs::Cli => parse_flags(cmd, &rest, dry_run, env),
        Runs::Own => parse_conf(&rest, dry_run),
    }
}

fn parse_conf(rest: &[String], dry_run: bool) -> Result<Plan, Usage> {
    let a: Vec<&str> = rest.iter().map(String::as_str).collect();
    let conf = match a.as_slice() {
        ["show"] | [] => Conf::Show,
        ["env", name, source] => Conf::Env { name: name.to_string(), source: source.to_string(), git_ref: None },
        ["env", name, source, r] => {
            Conf::Env { name: name.to_string(), source: source.to_string(), git_ref: Some(r.to_string()) }
        }
        ["unset", "env", name] => Conf::Unset { env: name.to_string() },
        _ => return Err(usage(format!("usage: {CONF_USAGE}"))),
    };
    if let Conf::Env { source, git_ref, .. } = &conf
        && (source.starts_with('-') || git_ref.as_deref().is_some_and(|r| r.starts_with('-')))
    {
        return Err(usage(format!("usage: {CONF_USAGE}")));
    }
    // conf runs no command to print: it writes the file and clones, so a
    // dry run of it would do what it says it does not.
    if dry_run && conf != Conf::Show {
        return Err(usage("mainbus conf has no dry run: it writes the config file (mainbus conf show reads it)"));
    }
    Ok(Plan::Conf(conf))
}

/// A verb of the frame or the resolver: its arguments as they are, the
/// environment of -e/--env first, as the verb takes it. A bundle of the
/// CLI's short options before `--` is split (its -n goes to the verb as
/// -n, as when given alone); one with another letter is the verb's own.
/// After `--` nothing is the CLI's, -e and --env included. `env` takes the
/// environment and nothing else.
fn parse_verb(cmd: &Command, rest: &[String], dry_run: bool, mut env: Option<String>) -> Result<Plan, Usage> {
    let mut others = Vec::new();
    let mut it = rest.iter();
    let mut dashes = false;
    while let Some(a) = it.next() {
        dashes |= a == "--";
        let ours =
            !dashes && (a == "-e" || a == "--env" || a.starts_with("--env=") || matches!(bundle(a), Some(Ok(_))));
        if !ours {
            others.push(a.clone());
            continue;
        }
        let Read::Options(opts) = read(a, &mut it, None)? else { unreachable!("an option of the CLI's") };
        for o in opts {
            match o {
                Shared::Env(v) => set_env(&mut env, v)?,
                Shared::DryRun => others.push("-n".to_string()),
                Shared::Help => others.push("-h".to_string()),
            }
        }
    }
    // env prints the exports of one environment: a second name or an
    // option would be dropped without a word (`env local -e prod` printed
    // prod's, `env -ne hlab` ran for real), so it is refused.
    if cmd.name == "env" {
        let extra: Vec<&str> = others.iter().skip(usize::from(env.is_none())).map(String::as_str).collect();
        let first_is_option = env.is_none() && others.first().is_some_and(|a| a.starts_with('-'));
        if !extra.is_empty() || first_is_option {
            let what = if first_is_option { others.join(" ") } else { extra.join(" ") };
            return Err(usage(format!(
                "mainbus env takes the environment and nothing else, not '{what}': mainbus env -e <env> (or mainbus -n env -e <env>)"
            )));
        }
    }
    let mut args = vec![cmd.name.to_string()];
    args.extend(env);
    args.extend(others);
    Ok(Plan::Verb { args, dry_run })
}

fn parse_flags(cmd: &Command, rest: &[String], mut dry_run: bool, mut env: Option<String>) -> Result<Plan, Usage> {
    let no_env = (cmd.env == Env::None).then_some(cmd.name);
    let mut values: Vec<(&'static str, Kind, Vec<String>)> = Vec::new();
    let mut it = rest.iter();
    while let Some(a) = it.next() {
        if !a.starts_with('-') {
            let hint = if cmd.env == Env::None {
                String::new()
            } else {
                format!(": the environment is -e/--env, as mainbus {} -e {a}", cmd.name)
            };
            return Err(usage(format!("mainbus {} takes no argument '{a}'{hint}", cmd.name)));
        }
        match read(a, &mut it, no_env)? {
            Read::Options(opts) => {
                for o in opts {
                    match o {
                        Shared::DryRun => dry_run = true,
                        Shared::Help => return Ok(Plan::Help(command_help(cmd))),
                        Shared::Env(v) => set_env(&mut env, v)?,
                    }
                }
                continue;
            }
            Read::Unknown(c) => {
                return Err(usage(format!("mainbus {} has no option -{c} (mainbus {} --help)", cmd.name, cmd.name)));
            }
            Read::Other => {}
        }
        let (opt, inline) = match a.split_once('=') {
            Some((o, v)) if o.starts_with("--") => (o, Some(v)),
            _ => (a.as_str(), None),
        };
        let Some(f) = opt.strip_prefix("--").and_then(|l| cmd.flags.iter().find(|f| f.long == l)) else {
            return Err(usage(format!("mainbus {} has no option {opt} (mainbus {} --help)", cmd.name, cmd.name)));
        };
        let value = match f.kind {
            Kind::Yes => {
                if inline.is_some() {
                    return Err(usage(format!("{opt} takes no value")));
                }
                "yes".to_string()
            }
            Kind::Value | Kind::List => {
                let v = take_value(opt, inline, &mut it)?;
                commands::check_value(f, v).map_err(usage)?;
                v.to_string()
            }
        };
        match values.iter_mut().find(|(v, _, _)| *v == f.var) {
            Some((_, Kind::List, vs)) => vs.push(value),
            Some(_) => return Err(usage(format!("{opt} is given twice"))),
            None => values.push((f.var, f.kind, vec![value])),
        }
    }
    if cmd.env == Env::Required && env.is_none() {
        return Err(usage(format!(
            "mainbus {} needs the environment: mainbus {} -e <env> (there is no default)",
            cmd.name, cmd.name
        )));
    }
    if cmd.env == Env::OrDomain {
        let domain = values.iter().any(|(v, _, _)| *v == commands::DOMAIN_VAR);
        match (env.is_some(), domain) {
            (true, true) => {
                return Err(usage(format!(
                    "mainbus {}: -e <env> or --domain <domain>, not both (--domain is for who has no environment repository)",
                    cmd.name
                )));
            }
            (false, false) => {
                return Err(usage(format!(
                    "mainbus {} needs the environment or the installation's domain: mainbus {} -e <env>, or mainbus {} --domain <domain> (there is no default)",
                    cmd.name, cmd.name, cmd.name
                )));
            }
            (true, false) if values.iter().any(|(v, _, _)| *v == "CA") => {
                return Err(usage(format!(
                    "mainbus {}: --ca goes with --domain; -e <env> trusts the environment's mainbus-ca",
                    cmd.name
                )));
            }
            _ => {}
        }
    }
    let mut vars = Vec::new();
    for (var, _, vs) in values {
        vars.push((var.to_string(), plain_value(var, &vs.join(","))?));
    }
    Ok(Plan::Target { name: cmd.name.to_string(), env, values: vars, dry_run })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(line: &str) -> Result<Plan, Usage> {
        parse(&line.split_whitespace().map(String::from).collect::<Vec<_>>())
    }

    /// The plan of a command: ENV is the environment, every other pair a flag.
    fn make(target: &str, vars: &[(&str, &str)]) -> Plan {
        Plan::Target {
            name: target.into(),
            env: vars.iter().find(|(k, _)| *k == "ENV").map(|(_, v)| v.to_string()),
            values: vars.iter().filter(|(k, _)| *k != "ENV").map(|(k, v)| (k.to_string(), v.to_string())).collect(),
            dry_run: false,
        }
    }

    #[test]
    fn env_short_and_long() {
        assert_eq!(p("up -e hlab").unwrap(), make("up", &[("ENV", "hlab")]));
        assert_eq!(p("up --env hlab").unwrap(), make("up", &[("ENV", "hlab")]));
        assert_eq!(p("up --env=hlab").unwrap(), make("up", &[("ENV", "hlab")]));
        assert_eq!(p("smoke --env local").unwrap(), make("smoke", &[("ENV", "local")]));
    }

    #[test]
    fn a_changing_command_needs_the_environment() {
        let e = p("up").unwrap_err();
        assert!(e.message.contains("needs the environment"), "{}", e.message);
        assert!(p("down --force").is_err());
        // A read command falls back to MAINBUS_ENV, as before.
        assert_eq!(p("smoke").unwrap(), make("smoke", &[]));
        assert_eq!(p("status").unwrap(), make("status", &[]));
    }

    #[test]
    fn a_positional_environment_is_refused_with_the_flag_named() {
        let e = p("up hlab").unwrap_err();
        assert!(e.message.contains("mainbus up -e hlab"), "{}", e.message);
    }

    #[test]
    fn no_environment_where_make_reads_none() {
        assert!(p("lint -e local").unwrap_err().message.contains("takes no environment"));
    }

    #[test]
    fn flags_become_make_variables() {
        assert_eq!(p("test --suite render").unwrap(), make("test", &[("SUITE", "render")]));
        assert_eq!(p("test --suite render --suite bin").unwrap(), make("test", &[("SUITE", "render,bin")]));
        assert_eq!(
            p("test --suite=render,bin --jobs 8").unwrap(),
            make("test", &[("SUITE", "render,bin"), ("JOBS", "8")])
        );
        assert_eq!(
            p("purge -e local --delete-age-key --force").unwrap(),
            make("purge", &[("ENV", "local"), ("DELETE_AGE_KEY", "yes"), ("FORCE", "yes")])
        );
        assert_eq!(
            p("purge -e hlab --logs-bucket --logs-bucket-pre").unwrap(),
            make("purge", &[("ENV", "hlab"), ("LOGS_BUCKET", "yes"), ("LOGS_BUCKET_PRE", "yes")])
        );
        assert_eq!(
            p("purge -e hlab --logs-bucket").unwrap(),
            make("purge", &[("ENV", "hlab"), ("LOGS_BUCKET", "yes")])
        );
        assert_eq!(
            p("rebuild -e hlab --node hlab-2 --reason x").unwrap(),
            make("rebuild", &[("ENV", "hlab"), ("NODE", "hlab-2"), ("REASON", "x")])
        );
        assert_eq!(
            p("drill -e local --drill health").unwrap(),
            make("drill", &[("ENV", "local"), ("DRILL", "health")])
        );
    }

    #[test]
    fn the_logs_bucket_is_an_option_of_purge_and_names_no_bucket() {
        // No other command has it, and no value can name a bucket.
        assert!(p("down -e hlab --logs-bucket").is_err());
        assert!(p("up -e hlab --logs-bucket").is_err());
        assert!(p("purge -e hlab --logs-bucket=foo").is_err());
        assert!(p("purge -e hlab --logs-bucket foo").is_err());
        assert!(p("purge -e hlab --logs-bucket-pre=yes").is_err());
        assert!(p("purge -e hlab --logs-bucket --logs-bucket").is_err());
        assert!(p("purge --logs-bucket").is_err());
        let help = match p("purge --help").unwrap() {
            Plan::Help(h) => h,
            other => panic!("{other:?}"),
        };
        assert!(help.contains("--logs-bucket ") && !help.contains("LOGS_BUCKET"), "{help}");
        assert!(help.contains("--logs-bucket-pre"), "{help}");
        assert!(help.contains("Hetzner Cloud") && help.contains("stage pre"), "{help}");
    }

    #[test]
    fn backup_and_restore() {
        assert_eq!(p("backup -e hlab").unwrap(), make("backup", &[("ENV", "hlab")]));
        assert_eq!(
            p("restore -e hlab --from platform-0a1b2c3d --force --prod").unwrap(),
            make("restore", &[("ENV", "hlab"), ("FROM", "platform-0a1b2c3d"), ("FORCE", "yes"), ("PROD", "yes")])
        );
        for line in ["backup", "restore --force"] {
            let e = p(line).unwrap_err();
            assert!(e.message.contains("needs the environment"), "{line}: {}", e.message);
        }
        assert!(p("restore -e hlab --from").is_err());
        let e = p("restore -e hlab --from 'a;b'").unwrap_err();
        assert!(e.message.contains("so no script or playbook can read it as more"), "{}", e.message);
        // The dry run is the global flag, before the command or after it.
        let dry = Plan::Target { name: "backup".into(), env: Some("hlab".into()), values: vec![], dry_run: true };
        assert_eq!(p("-n backup -e hlab").unwrap(), dry);
        assert_eq!(p("backup -e hlab --dry-run").unwrap(), dry);
        // backup changes no data: it has no --force.
        assert!(p("backup -e hlab --force").is_err());
    }

    #[test]
    fn kubeconfig_takes_exactly_one_of_env_and_domain() {
        assert_eq!(p("kubeconfig -e hlab").unwrap(), make("kubeconfig", &[("ENV", "hlab")]));
        assert_eq!(
            p("kubeconfig --domain acme.example --ca ca.crt --force").unwrap(),
            make("kubeconfig", &[("DOMAIN", "acme.example"), ("CA", "ca.crt"), ("FORCE", "yes")])
        );
        let e = p("kubeconfig").unwrap_err();
        assert!(e.message.contains("-e <env>, or mainbus kubeconfig --domain <domain>"), "{}", e.message);
        let e = p("kubeconfig -e hlab --domain acme.example").unwrap_err();
        assert!(e.message.contains("not both"), "{}", e.message);
        let e = p("kubeconfig -e hlab --ca ca.crt").unwrap_err();
        assert!(e.message.contains("--ca goes with --domain"), "{}", e.message);
        assert!(p("kubeconfig --domain").is_err());
        assert!(p("kubeconfig --domain 'a;b'").is_err());
        let help = match p("kubeconfig --help").unwrap() {
            Plan::Help(h) => h,
            other => panic!("{other:?}"),
        };
        assert!(help.contains("--domain <domain>") && help.contains("Exactly one of -e <env> and --domain"), "{help}");
        assert!(overview().contains("kubeconfig -e <env>|--domain <d>"));
    }

    #[test]
    fn bad_flags_are_refused() {
        assert!(p("up -e hlab --nope").is_err());
        assert!(p("up -e hlab --break-lock=no").is_err());
        assert!(p("rebuild -e hlab --node").is_err());
        assert!(p("rebuild -e hlab --node --force").is_err());
        assert!(p("up -e a -e b").is_err());
        assert!(p("rebuild -e hlab --node a --node b").is_err());
    }

    #[test]
    fn values_are_held_to_their_grammar() {
        let args: Vec<String> =
            ["maintain", "-e", "hlab", "--reason", "it's $(shell id) late"].map(String::from).to_vec();
        assert_eq!(parse(&args).unwrap(), make("maintain", &[("ENV", "hlab"), ("REASON", "it's $(shell id) late")]));
        for node in ["a'b", "a b", "a;id", "$(id)", "`id`", "a\"b", "a|b"] {
            let a: Vec<String> = ["rebuild", "-e", "hlab", "--node", node].map(String::from).to_vec();
            assert!(parse(&a).is_err(), "{node}");
        }
        let a: Vec<String> = ["rebuild", "-e", "hlab", "--node=-x"].map(String::from).to_vec();
        assert!(parse(&a).is_err());
        let newline: Vec<String> = ["maintain", "-e", "hlab", "--reason", "a\nb"].map(String::from).to_vec();
        assert!(parse(&newline).is_err());
    }

    #[test]
    fn the_environment_is_a_name() {
        for e in ["a b", "a;id", "$(id)", "a$b", "`id`", "Hlab", "x' y", "abcdefghijklm"] {
            for cmd in ["up", "use", "status"] {
                let mut a: Vec<String> = cmd.split(' ').map(String::from).collect();
                a.extend(["-e".to_string(), e.to_string()]);
                assert!(parse(&a).is_err(), "{cmd} -e {e:?}");
            }
            let a: Vec<String> = ["up".to_string(), format!("--env={e}")].to_vec();
            assert!(parse(&a).is_err(), "--env={e:?}");
        }
        // A leading '-' through --env=: no option smuggled to the frame.
        assert!(p("up --env=--purge").is_err());
        assert!(p("use --env=--x").is_err());
        assert!(p("up --env=").is_err());
    }

    #[test]
    fn verbs_go_to_the_frame_with_the_environment_first() {
        assert_eq!(p("use -e hlab").unwrap(), Plan::Verb { args: vec!["use".into(), "hlab".into()], dry_run: false });
        assert_eq!(
            p("check --all").unwrap(),
            Plan::Verb { args: vec!["check".into(), "--all".into()], dry_run: false }
        );
        assert_eq!(
            p("repo add ../env").unwrap(),
            Plan::Verb { args: vec!["repo".into(), "add".into(), "../env".into()], dry_run: false }
        );
    }

    #[test]
    fn conf() {
        assert_eq!(p("conf").unwrap(), Plan::Conf(Conf::Show));
        assert_eq!(
            p("conf env hlab git@github.com:acme/env-hlab.git master").unwrap(),
            Plan::Conf(Conf::Env {
                name: "hlab".into(),
                source: "git@github.com:acme/env-hlab.git".into(),
                git_ref: Some("master".into())
            })
        );
        assert_eq!(p("conf unset env hlab").unwrap(), Plan::Conf(Conf::Unset { env: "hlab".into() }));
        assert!(p("conf env hlab").is_err());
        assert!(p("conf env hlab --force").is_err());
        assert!(p("conf frob").is_err());
        // The config file holds environments and nothing else.
        for line in ["conf tool ../x", "conf fetch x", "conf unset x", "conf unset"] {
            assert!(p(line).is_err(), "{line}");
        }
        assert_eq!(CONF_USAGE.lines().count(), 3, "{CONF_USAGE}");
        // conf writes: no dry run of it, but of conf show.
        assert!(p("-n conf env hlab ../env").is_err());
        assert!(p("-n conf unset env hlab").is_err());
        assert_eq!(p("-n conf show").unwrap(), Plan::Conf(Conf::Show));
    }

    fn dry(plan: Plan) -> Plan {
        match plan {
            Plan::Target { name, env, values, .. } => Plan::Target { name, env, values, dry_run: true },
            other => other,
        }
    }

    fn message(line: &str) -> String {
        p(line).unwrap_err().message
    }

    // The environment before the command.

    #[test]
    fn the_environment_before_the_command() {
        let status = make("status", &[("ENV", "local")]);
        assert_eq!(p("status -e local").unwrap(), status);
        assert_eq!(p("-e local status").unwrap(), status);
        assert_eq!(p("--env local status").unwrap(), status);
        assert_eq!(p("--env=local status").unwrap(), status);
        assert_eq!(p("-e hlab down --force").unwrap(), make("down", &[("ENV", "hlab"), ("FORCE", "yes")]));
        assert_eq!(p("-e hlab kubeconfig").unwrap(), make("kubeconfig", &[("ENV", "hlab")]));
        // With -n in any order, before the command or after it.
        for line in ["-n -e local status", "-e local -n status", "-e local status -n", "--dry-run --env=local status"] {
            assert_eq!(p(line).unwrap(), dry(status_local()), "{line}");
        }
    }

    fn status_local() -> Plan {
        make("status", &[("ENV", "local")])
    }

    #[test]
    fn the_environment_before_and_after_the_command() {
        // The same value twice: one environment, accepted.
        assert_eq!(p("-e local status -e local").unwrap(), status_local());
        assert_eq!(p("-e local status --env=local").unwrap(), status_local());
        assert_eq!(p("up -e a -e a").unwrap(), make("up", &[("ENV", "a")]));
        // Two values: refused, both named.
        for line in ["-e local status -e hlab", "-e local -e hlab status", "up -e a -e b", "-e a use -e b"] {
            let m = message(line);
            assert!(m.contains("the environment is given twice"), "{line}: {m}");
        }
        let m = message("-e local status -e hlab");
        assert!(m.contains("'local'") && m.contains("'hlab'"), "{m}");
    }

    #[test]
    fn the_environment_before_a_command_that_takes_none() {
        for cmd in ["lint", "test", "trust-ca-list", "conf show", "conf"] {
            let after = message(&format!("{cmd} -e local"));
            let before = message(&format!("-e local {cmd}"));
            let name = cmd.split(' ').next().unwrap();
            assert_eq!(before, format!("mainbus {name} takes no environment"), "{cmd}");
            if name != "conf" {
                assert_eq!(before, after, "{cmd}");
            }
        }
        // Help still wins, as after the command.
        assert!(matches!(p("-e local lint --help").unwrap(), Plan::Help(_)));
        assert!(
            matches!(p("-e local --help").unwrap(), Plan::Help(h) if h.contains("usage: mainbus [-n] [-e <name>]"))
        );
    }

    #[test]
    fn the_environment_before_the_command_is_held_to_its_name() {
        assert!(message("-e Hlab status").contains("an environment name is"));
        assert!(message("--env=a;id status").contains("an environment name is"));
        assert!(message("-e").contains("-e needs a value"));
        assert!(message("-e -n status").contains("-e needs a value, not '-n'"));
        assert!(message("--env= status").contains("needs a value"));
        assert!(message("-x status").contains("unknown option -x (mainbus --help)"));
    }

    #[test]
    fn the_environment_before_a_verb() {
        let use_hlab = Plan::Verb { args: vec!["use".into(), "hlab".into()], dry_run: false };
        assert_eq!(p("-e hlab use").unwrap(), use_hlab);
        assert_eq!(p("-e hlab use -e hlab").unwrap(), use_hlab);
        assert_eq!(
            p("--env=hlab check --all").unwrap(),
            Plan::Verb { args: vec!["check".into(), "hlab".into(), "--all".into()], dry_run: false }
        );
    }

    /// A verb's arguments after `--` are its own, -e and --env included.
    #[test]
    fn a_verb_takes_no_environment_after_the_double_dash() {
        assert_eq!(
            p("repo add -- -e hlab").unwrap(),
            Plan::Verb { args: ["repo", "add", "--", "-e", "hlab"].map(String::from).to_vec(), dry_run: false }
        );
        assert_eq!(
            p("repo add -- --env=hlab").unwrap(),
            Plan::Verb { args: ["repo", "add", "--", "--env=hlab"].map(String::from).to_vec(), dry_run: false }
        );
        assert_eq!(
            p("locate -e hlab -- --env x").unwrap(),
            Plan::Verb { args: ["locate", "hlab", "--", "--env", "x"].map(String::from).to_vec(), dry_run: false }
        );
    }

    /// env takes one environment and nothing else.
    #[test]
    fn env_refuses_extra_arguments() {
        for line in
            ["env local -e prod", "env -ne hlab", "env -e hlab -n", "env hlab extra", "env -x", "env -e hlab --"]
        {
            assert!(message(line).contains("mainbus env takes the environment and nothing else"), "{line}");
        }
        for (line, args) in
            [("env -e hlab", vec!["env", "hlab"]), ("env hlab", vec!["env", "hlab"]), ("env", vec!["env"])]
        {
            let args = args.into_iter().map(String::from).collect();
            assert_eq!(p(line).unwrap(), Plan::Verb { args, dry_run: false }, "{line}");
        }
        assert_eq!(
            p("-n env -e hlab").unwrap(),
            Plan::Verb { args: ["env", "hlab"].map(String::from).to_vec(), dry_run: true }
        );
    }

    // Short options bundled, getopt's way.

    #[test]
    fn bundled_short_options() {
        let backup = dry(make("backup", &[("ENV", "hlab")]));
        for line in [
            "backup -ne hlab",
            "backup -nehlab",
            "backup -n -e hlab",
            "-ne hlab backup",
            "-nehlab backup",
            "-n -e hlab backup",
            "-n backup -e hlab",
            "-e hlab backup -n",
            "-nne hlab backup",
        ] {
            assert_eq!(p(line).unwrap(), backup, "{line}");
        }
        assert_eq!(p("down -ne hlab --force").unwrap(), dry(make("down", &[("ENV", "hlab"), ("FORCE", "yes")])));
    }

    #[test]
    fn a_bundle_with_help_is_help() {
        for line in ["backup -hn", "backup -nh", "up -e hlab -nh", "backup -hne hlab"] {
            assert!(
                matches!(p(line).unwrap(), Plan::Help(h) if h.starts_with("mainbus backup") || h.starts_with("mainbus up")),
                "{line}"
            );
        }
        assert!(matches!(p("-hn").unwrap(), Plan::Help(h) if h.contains("commands:")));
        assert!(matches!(p("-nh up").unwrap(), Plan::Help(h) if h.starts_with("mainbus up:")));
        // -eh is -e with the value h, not help.
        assert!(!matches!(p("backup -eh"), Ok(Plan::Help(_))));
    }

    #[test]
    fn an_unknown_letter_in_a_bundle_is_named() {
        assert_eq!(message("backup -nx"), "mainbus backup has no option -x (mainbus backup --help)");
        assert_eq!(message("backup -e hlab -nnx"), "mainbus backup has no option -x (mainbus backup --help)");
        assert_eq!(message("-nx backup"), "unknown option -x (mainbus --help)");
        assert_eq!(message("-xn backup"), "unknown option -x (mainbus --help)");
        // A verb's own arguments: a bundle it is not all of ours goes to it as it is.
        assert_eq!(p("check -nx").unwrap(), Plan::Verb { args: vec!["check".into(), "-nx".into()], dry_run: false });
        assert_eq!(
            p("use -ne hlab").unwrap(),
            Plan::Verb { args: vec!["use".into(), "hlab".into(), "-n".into()], dry_run: false }
        );
        assert_eq!(p("use -ne hlab").unwrap(), p("use -n -e hlab").unwrap());
    }

    #[test]
    fn e_takes_the_rest_of_the_word() {
        // getopt's meaning: -en hlab is -e with the value n, refused as
        // no environment meant, with the bundle that was.
        for line in ["backup -en hlab", "-en hlab backup", "use -en hlab", "backup -nen hlab", "-ee x up"] {
            let m = message(line);
            assert!(m.contains("takes the rest of the word"), "{line}: {m}");
        }
        assert!(message("backup -en hlab").contains("-ne <name>"));
        assert!(message("backup -nen hlab").contains("-nne <name>"));
        // A value that is no name is the name's error.
        assert!(message("backup -eHlab").contains("an environment name is"));
        assert!(message("backup -ne-x").contains("an environment name is"));
        assert!(message("backup -ne").contains("-e needs a value"));
        assert!(message("backup -ne --force").contains("-e needs a value, not '--force'"));
    }

    #[test]
    fn nothing_is_split_after_the_double_dash_or_in_a_value() {
        // --node=-x stays one value, refused by its grammar, not split.
        let m = message("rebuild -e hlab --node=-nx");
        assert!(!m.contains("has no option") && !m.contains("takes the rest"), "{m}");
        let m = message("maintain -e hlab --reason -ne");
        assert_eq!(m, "--reason needs a value, not '-ne'");
        assert!(p("maintain -e hlab --reason=-ne").is_ok());
        // A flag command has no `--`, as before; a verb gets what follows as it is.
        assert!(message("backup -e hlab -- -ne x").contains("has no option --"));
        assert_eq!(
            p("check -- -ne hlab").unwrap(),
            Plan::Verb { args: vec!["check".into(), "--".into(), "-ne".into(), "hlab".into()], dry_run: false }
        );
        assert_eq!(message("-- up"), "unknown option -- (mainbus --help)");
    }

    /// mainbus locate and the run lock are what tools outside MainBus may
    /// rely on: its help says so, and where the lock is.
    #[test]
    fn locate_help_names_the_stable_interface() {
        let Plan::Help(h) = p("locate --help").unwrap() else { panic!("no help") };
        for want in
            ["--json", "--field", "--sh", "external tools may rely on", "${MAINBUS_LOCK_DIR:-/tmp}/mainbus-<env>.lock"]
        {
            assert!(h.contains(want), "{want}: {h}");
        }
    }

    #[test]
    fn help_and_dry_run() {
        assert!(matches!(p("").unwrap(), Plan::Help(_)));
        assert!(matches!(p("help up").unwrap(), Plan::Help(h) if h.contains("--break-lock") && !h.contains("make")));
        assert!(matches!(p("up --help").unwrap(), Plan::Help(_)));
        assert!(matches!(p("-n up -e x").unwrap(), Plan::Target { dry_run: true, .. }));
        let e = p("frobnicate").unwrap_err();
        assert_eq!(e.unknown.as_deref(), Some("frobnicate"));
    }
}
