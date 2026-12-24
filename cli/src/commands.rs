//! Every subcommand of the CLI, each with its flags: the frame's verbs, the
//! commands the CLI runs itself, the resolver's verbs. Each flag keeps the
//! name of the make variable it was (`--force` was FORCE=yes), which the
//! frame and the scripts still read from the environment; tests/drift.rs
//! checks that every command the docs show exists with the flags shown.

/// Whether a command takes the environment (-e/--env): `Required` for every
/// command that changes one, `Optional` for the read commands that fall
/// back to MAINBUS_ENV, `None` for those that read none, `OrDomain` for
/// kubeconfig, which takes either -e <env> (the operator, with the
/// environment's repository) or --domain <domain> (anyone, the installation
/// found by its domain alone), exactly one, never MAINBUS_ENV.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Env {
    None,
    Optional,
    Required,
    OrDomain,
}

/// The flag that stands for -e/--env in a command whose env is `OrDomain`.
pub const DOMAIN_VAR: &str = "DOMAIN";

/// What a flag takes: `Value` a value, `List` a value that may be repeated
/// (joined with commas), `Yes` none (make's VAR=yes).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Value,
    List,
    Yes,
}

/// What a flag's value may be. Each is held to a charset with no shell
/// meaning, so a value is never an option or a command wherever a script
/// or a playbook puts it: `Text` is `[A-Za-z0-9._:/@,+=-]`, `Words` that and
/// a space (a list), `Ident` lower-case letters, digits and `_` (an AWS
/// key's kind), `Digits` a number, `Version` a release's
/// `vX.Y.Z[-alpha.N|-beta.N|-rc.N]`, `Options` a script's options as
/// `Words`, which may start with a dash (the CLI splits them into words and
/// hands each to the script as one argument, but no quote, `$` or `;` gets
/// through either). `Free` is REASON alone.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Grammar {
    Text,
    Words,
    Ident,
    Digits,
    Version,
    Options,
    Free,
}

#[derive(Debug)]
pub struct Flag {
    pub long: &'static str,
    pub var: &'static str,
    pub kind: Kind,
    pub grammar: Grammar,
    pub help: &'static str,
}

impl Flag {
    const fn grammar(mut self, g: Grammar) -> Flag {
        self.grammar = g;
        self
    }
}

fn text_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || "._:/@,+=-".contains(c)
}

fn version(v: &str) -> bool {
    let num = |s: &str| !s.is_empty() && s.chars().all(|c| c.is_ascii_digit());
    let Some(rest) = v.strip_prefix('v') else { return false };
    let (core, pre) = match rest.split_once('-') {
        Some((c, p)) => (c, Some(p)),
        None => (rest, None),
    };
    let parts: Vec<&str> = core.split('.').collect();
    parts.len() == 3
        && parts.iter().all(|p| num(p))
        && pre.is_none_or(|p| p.split_once('.').is_some_and(|(k, n)| matches!(k, "alpha" | "beta" | "rc") && num(n)))
}

/// Whether a value fits its flag's grammar; the message says what would.
pub fn check_value(f: &Flag, value: &str) -> Result<(), String> {
    let ok = match f.grammar {
        Grammar::Free => return Ok(()),
        Grammar::Options => value.chars().all(|c| c == ' ' || text_char(c)),
        _ if value.starts_with('-') => false,
        Grammar::Text => value.chars().all(text_char),
        Grammar::Words => value.chars().all(|c| c == ' ' || text_char(c)),
        Grammar::Ident => {
            !value.is_empty() && value.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
        }
        Grammar::Digits => !value.is_empty() && value.chars().all(|c| c.is_ascii_digit()),
        Grammar::Version => version(value),
    };
    if ok {
        return Ok(());
    }
    let what = match f.grammar {
        Grammar::Text => "letters, digits and ._:/@,+=- (not first)",
        Grammar::Words => "letters, digits, spaces and ._:/@,+=- (not first)",
        Grammar::Ident => "lower-case letters, digits and _",
        Grammar::Digits => "a number",
        Grammar::Version => "vX.Y.Z[-alpha.N|-beta.N|-rc.N]",
        Grammar::Options => "letters, digits, spaces and ._:/@,+=-",
        Grammar::Free => unreachable!(),
    };
    Err(format!("--{} '{value}': the value is {what}, so no script or playbook can read it as more", f.long))
}

/// Where a command runs. `Frame` and `Cli` are the CLI's own work (`mainbus
/// <name> -e <env> --flag value`); `Verb` is a verb of the run frame or the
/// resolver with its arguments as they are, no make target; `Own` the
/// CLI's config file.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Runs {
    /// A verb of the run frame (src/run/), its flags turned into the
    /// frame's arguments: the lock, the Lease, the codes are the frame's.
    Frame,
    /// Run by the CLI itself (src/targets/): the scripts, the playbooks
    /// that take no lock, the suites, the toolchain.
    Cli,
    /// `mainbus run <verb> <args>` as given: env, use, locate, envs, check,
    /// repo.
    Verb,
    /// The CLI's own: `conf` (its config file).
    Own,
}

#[derive(Debug)]
pub struct Command {
    pub name: &'static str,
    pub runs: Runs,
    pub env: Env,
    pub flags: &'static [Flag],
    pub help: &'static str,
    /// A step of other commands (deps-lint, rust-ready...): not in --help,
    /// still a command of its own.
    pub hidden: bool,
}

const fn flag(long: &'static str, var: &'static str, kind: Kind, help: &'static str) -> Flag {
    Flag { long, var, kind, grammar: Grammar::Text, help }
}

const FORCE: Flag = flag("force", "FORCE", Kind::Yes, "skip the typed name and code (never on stage prod)");
const KEEP: Flag = flag("keep", "KEEP", Kind::Yes, "keep what the run made");
const REASON: Flag =
    flag("reason", "REASON", Kind::Value, "why this run goes outside maintenance.window").grammar(Grammar::Free);
const BREAK_LOCK: Flag = flag(
    "break-lock",
    "BREAK_LOCK",
    Kind::Yes,
    "break a stale Lease of another host (asks the environment's name and a code)",
);
const IDENTITIES: Flag =
    flag("operator-identities", "OPERATOR_IDENTITIES", Kind::Value, "the operator's age identities file");

const fn cli(name: &'static str, env: Env, flags: &'static [Flag], help: &'static str) -> Command {
    Command { name, runs: Runs::Cli, env, flags, help, hidden: false }
}

const fn frame(name: &'static str, env: Env, flags: &'static [Flag], help: &'static str) -> Command {
    Command { name, runs: Runs::Frame, env, flags, help, hidden: false }
}

const fn step(name: &'static str, env: Env, help: &'static str) -> Command {
    Command { name, runs: Runs::Cli, env, flags: &[], help, hidden: true }
}

const fn verb(name: &'static str, help: &'static str) -> Command {
    Command { name, runs: Runs::Verb, env: Env::Optional, flags: &[], help, hidden: false }
}

use Env::{None as NoEnv, Optional, Required};

pub const COMMANDS: &[Command] = &[
    // The workstation and the repository's own checks.
    cli(
        "deps",
        NoEnv,
        &[flag("extras", "DEPS_EXTRAS", Kind::Value, "the Python extras, as 'libvirt hcloud'").grammar(Grammar::Words)],
        "install the toolchain",
    ),
    cli(
        "tools",
        Optional,
        &[flag("release", "RELEASE", Kind::Value, "another release's, or newest")],
        "the pinned tools",
    ),
    cli("lint", NoEnv, &[], "yamllint, ansible-lint, cargo fmt and clippy, licences"),
    cli(
        "test",
        NoEnv,
        &[
            flag("suite", "SUITE", Kind::List, "only these suites (repeat or comma list; list lists them)"),
            flag("jobs", "JOBS", Kind::Value, "this many suites at a time").grammar(Grammar::Digits),
        ],
        "every suite of tests/suites.toml",
    ),
    cli("test-list", NoEnv, &[], "each suite: its time, what it covers, its paths"),
    cli("test-snapshot-update", NoEnv, &[], "rewrite tests/render/snapshots.sha256"),
    cli(
        "test-customer-policy",
        NoEnv,
        &[flag("kind-image", "KIND_IMAGE", Kind::Value, "the kind node image")],
        "the customer namespace policies on a throwaway kind cluster",
    ),
    cli("test-customer-network", Required, &[KEEP], "the customer network boundary from real pods"),
    cli(
        "test-public-ingress",
        Required,
        &[flag("remove", "REMOVE", Kind::Yes, "delete the canary application afterwards")],
        "canary.<domain> on the public ingress, checked from the internet",
    ),
    cli("test-fresh-clone-envs", NoEnv, &[], "every registered environment repository from a fresh clone, offline"),
    cli(
        "sizing",
        NoEnv,
        &[
            flag("input", "INPUT", Kind::Value, "the sizing interview, YAML or JSON (else asked)"),
            // ARGS is the script's own options (--json, --audience customer):
            // they start with a dash, and they are split into words, each
            // the script's own argument, so Options: no quote, $, ; or other
            // shell syntax.
            flag("args", "ARGS", Kind::Value, "options for scripts/customer-sizing.py, as --args='--json'")
                .grammar(Grammar::Options),
        ],
        "a customer's starting node size from the sizing interview",
    ),
    cli("cli-install", NoEnv, &[], "build this CLI with the pinned Rust and link it into ~/.local/bin"),
    // An environment's life: the run frame.
    frame("up", Required, &[BREAK_LOCK], "create or converge the environment"),
    frame("down", Required, &[FORCE, BREAK_LOCK], "remove its VMs"),
    frame("stop", Required, &[BREAK_LOCK], "hibernate the database, shut down the VMs in place"),
    frame("start", Required, &[BREAK_LOCK], "boot what stop shut down, wait until healthy"),
    frame(
        "purge",
        Required,
        &[
            flag("delete-age-key", "DELETE_AGE_KEY", Kind::Yes, "delete the age key too"),
            flag(
                "logs-bucket",
                "LOGS_BUCKET",
                Kind::Yes,
                "delete the logs bucket too (Hetzner Cloud, after mainbus down)",
            ),
            flag("logs-bucket-pre", "LOGS_BUCKET_PRE", Kind::Yes, "with --logs-bucket: allow it on stage pre"),
            FORCE,
            BREAK_LOCK,
        ],
        "remove everything of the environment but its age key",
    ),
    frame("status", Optional, &[], "list its VMs"),
    frame("maintain", Required, &[REASON, BREAK_LOCK], "OS updates and RKE2 upgrades, one node at a time"),
    frame(
        "rebuild",
        Required,
        &[flag("node", "NODE", Kind::Value, "the node to rebuild"), FORCE, REASON, BREAK_LOCK],
        "evacuate one node and bring it back as new",
    ),
    frame(
        "drill",
        Required,
        &[
            flag("drill", "DRILL", Kind::Value, "pitr, etcd-restore, all (the default) or health"),
            FORCE,
            KEEP,
            BREAK_LOCK,
        ],
        "release drills",
    ),
    frame(
        "test-full",
        Required,
        &[
            flag("target", "TARGET", Kind::Value, "local only (the default)"),
            KEEP,
            flag("ref", "REF", Kind::Value, "a pushed branch for Flux"),
            FORCE,
            BREAK_LOCK,
        ],
        "the full test cycle from scratch to down, with a report",
    ),
    frame(
        "backup",
        Required,
        &[BREAK_LOCK],
        "make the backups current before a cycle (https://docs.hardstaq.com/mainbus/backups.html#before-the-cycle)",
    ),
    frame(
        "restore",
        Required,
        &[
            flag(
                "from",
                "FROM",
                Kind::Value,
                "the old server name, platform-<id> or <id> (else the only older one with a base backup)",
            ),
            FORCE,
            flag("prod", "PROD", Kind::Yes, "allow it on stage prod (the name and the code are still asked)"),
            BREAK_LOCK,
        ],
        "restore the database and the volumes from the backups (https://docs.hardstaq.com/mainbus/backups.html#restore)",
    ),
    cli("smoke", Optional, &[], "read-only smoke test of a running environment"),
    cli("credentials", Optional, &[], "write its default logins to credentials.md in its .secrets/"),
    cli("ca-key-readers", Optional, &[], "who can read its CA key (read-only)"),
    cli(
        "kubeconfig",
        Env::OrDomain,
        &[
            flag(
                "domain",
                DOMAIN_VAR,
                Kind::Value,
                "the installation's domain, in place of -e: no environment repository needed",
            ),
            flag("ca", "CA", Kind::Value, "with --domain: trust only this CA file (else the system's CAs)"),
            flag("output", "OUTPUT", Kind::Value, "the file (default mainbus-<installation>.kubeconfig here)"),
            flag("force", "FORCE", Kind::Yes, "replace that file if it exists"),
        ],
        "a kubeconfig with your own 24-hour token, signed in from any browser (device code)",
    ),
    // Secrets.
    cli("secrets-init", Required, &[], "tools, keys, the age recipient in .sops.yaml"),
    cli(
        "secret-new",
        Required,
        &[
            flag("file", "FILE", Kind::Value, "clusters/<env>/.../NAME.sops.yaml"),
            flag("namespace", "NAMESPACE", Kind::Value, "the Secret's namespace"),
        ],
        "a new encrypted Secret, opened in nvim, vim or vi",
    ),
    cli(
        "secret-edit",
        Required,
        &[flag("file", "FILE", Kind::Value, "the encrypted Secret")],
        "edit an encrypted Secret in nvim, vim or vi",
    ),
    cli(
        "secret-set",
        Required,
        &[
            flag("file", "FILE", Kind::Value, "the encrypted Secret"),
            flag("namespace", "NAMESPACE", Kind::Value, "the Secret's namespace"),
            flag("name", "NAME", Kind::Value, "the Secret's name"),
            flag("keys", "KEYS", Kind::Value, "'K1 K2=literal'").grammar(Grammar::Words),
            FORCE,
        ],
        "values from hidden prompts, no editor, no plaintext on disk",
    ),
    cli("secret-updatekeys", Required, &[], "re-encrypt every secret to the recipients in .sops.yaml"),
    // Hetzner Cloud.
    cli("hcloud-operator-recipients", Required, &[FORCE, IDENTITIES], "the operator's age recipients into .sops.yaml"),
    cli(
        "hcloud-token-set",
        Required,
        &[
            flag("project", "PROJECT", Kind::Value, "cluster or backup"),
            flag("kind", "KIND", Kind::Value, "write (the default), read or failover"),
            FORCE,
            IDENTITIES,
        ],
        "a Hetzner API token from a hidden prompt",
    ),
    frame("hcloud-smoke", Required, &[IDENTITIES, BREAK_LOCK], "one throwaway Hetzner server, created and deleted"),
    frame("hcloud-sweep", Required, &[IDENTITIES, BREAK_LOCK], "delete what smoke tests left on Hetzner"),
    // AWS (ADR-0046, https://docs.hardstaq.com/mainbus/aws.html).
    cli("aws-bootstrap", Required, &[], "the IAM template to deploy by hand in the AWS console"),
    cli("aws-operator-recipients", Required, &[FORCE, IDENTITIES], "the operator's age recipients into .sops.yaml"),
    cli(
        "aws-key-set",
        Required,
        &[
            flag("kind", "KIND", Kind::Value, "cluster_read, cluster_write, cluster_failover or backup_write")
                .grammar(Grammar::Ident),
            FORCE,
            IDENTITIES,
        ],
        "an AWS access key from two hidden prompts",
    ),
    frame(
        "aws-smoke",
        Required,
        &[IDENTITIES, BREAK_LOCK],
        "identity and DryRun permission probes of every AWS key, creates nothing",
    ),
    // The provider's own (Hetzner Cloud or AWS).
    frame("reserve", Required, &[BREAK_LOCK], "network, firewall, addresses, load balancer"),
    frame("node-image", Required, &[BREAK_LOCK], "the nodes' OS image (snapshot or AMI)"),
    frame(
        "failover",
        Required,
        &[flag("to", "TO", Kind::Value, "the node to move the VPN address to"), BREAK_LOCK],
        "break-glass: move the VPN address",
    ),
    frame("drift", Required, &[BREAK_LOCK], "the provider's objects against the inventory, changes nothing"),
    // The workstation's trust and VPN.
    cli("trust-ca", Required, &[], "trust its CA on this workstation (asks for sudo)"),
    cli("trust-ca-remove", Required, &[], "take its CA off this workstation (asks for sudo)"),
    cli("trust-ca-list", NoEnv, &[], "every MainBus CA trusted here, orphans flagged"),
    frame("vpn-import", Optional, &[], "import its operator VPN peer into NetworkManager"),
    frame("vpn-up", Optional, &[], "bring wg-<env> up, any other environment's down first"),
    frame("vpn-down", Optional, &[], "bring wg-<env> down"),
    // MainBus's image and releases.
    cli(
        "image",
        NoEnv,
        &[
            flag("image", "IMAGE", Kind::Value, "the local tag"),
            flag("ci-job", "CI_JOB", Kind::Yes, "the CI job image instead (platform/ci-runners/job-image)"),
        ],
        "build the image into the local docker",
    ),
    cli(
        "image-oci",
        NoEnv,
        &[
            flag("output", "IMAGE_OCI", Kind::Value, "the OCI layout tar"),
            flag("ci-job", "CI_JOB", Kind::Yes, "the CI job image instead (platform/ci-runners/job-image)"),
        ],
        "the same image as an OCI layout tar",
    ),
    cli("image-check", NoEnv, &[], "build the image and check its digest is the release file's"),
    cli(
        "release-tag",
        NoEnv,
        &[
            flag("version", "VERSION", Kind::Value, "vX.Y.Z[-alpha.N|-beta.N|-rc.N]").grammar(Grammar::Version),
            flag("force-branch", "FORCE_BRANCH", Kind::Yes, "tag outside the release branch"),
        ],
        "annotated tag at HEAD, local only",
    ),
    // The steps other commands run first: no help line of their own.
    step("deps-lint", NoEnv, "uv sync --inexact and the pinned collections, before lint and test"),
    step("rust-ready", NoEnv, "the pinned Rust is there"),
    step("rust-lint", NoEnv, "cargo fmt --check and clippy of rust/ and cli/"),
    step("rust-test", NoEnv, "cargo test of rust/ and cli/"),
    step("secrets-ready", Required, "the pinned sops, the age key and the recipient are there"),
    step("image-builder", NoEnv, "the pinned BuildKit builder, set up under the image builder lock"),
    // The verbs of the frame and the resolver: their arguments as they are.
    verb("env", "print the KUBECONFIG and PATH export lines"),
    verb("use", "this shell's environment for the read verbs: eval \"$(mainbus use <env>)\""),
    verb("locate", "where an environment is (a stable interface for other tools)"),
    verb("envs", "every environment, one line each"),
    verb("check", "an environment repository checked offline"),
    verb("repo", "the registry of environment repositories: repo add <path>, repo list"),
    // The CLI's own: no verb of the frame.
    Command {
        name: "conf",
        runs: Runs::Own,
        env: Env::None,
        flags: &[],
        help: "show | env <name> <dir | remote [ref]> | unset env <name>",
        hidden: false,
    },
];

pub fn find(name: &str) -> Option<&'static Command> {
    COMMANDS.iter().find(|c| c.name == name)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn f(command: &str, long: &str) -> &'static Flag {
        find(command).unwrap().flags.iter().find(|f| f.long == long).unwrap()
    }

    #[test]
    fn values_have_a_grammar() {
        for (c, l, v) in [
            ("rebuild", "node", "hlab-2"),
            ("secret-new", "file", "clusters/hlab/apps/x.sops.yaml"),
            ("test-customer-policy", "kind-image", "kindest/node:v1.37.0@sha256:ab12"),
            ("test", "jobs", "8"),
            ("deps", "extras", "libvirt hcloud"),
            ("secret-set", "keys", "K1 K2=literal"),
            ("release-tag", "version", "v0.1.1"),
            ("release-tag", "version", "v1.2.3-rc.4"),
            ("maintain", "reason", "it's $(late); `x` | y"),
            ("sizing", "args", "--json"),
            ("sizing", "args", "--all --save /srv/op/customer-x.yaml"),
            ("sizing", "args", "--audience customer"),
            ("aws-key-set", "kind", "cluster_failover"),
        ] {
            assert!(check_value(f(c, l), v).is_ok(), "{c} --{l} {v}");
        }
        for (c, l, v) in [
            ("rebuild", "node", "a b"),
            ("rebuild", "node", "a;id"),
            ("rebuild", "node", "$(id)"),
            ("rebuild", "node", "`id`"),
            ("rebuild", "node", "\"x"),
            ("rebuild", "node", "-x"),
            ("test", "jobs", "8;id"),
            ("test", "jobs", ""),
            ("deps", "extras", "a;b"),
            ("release-tag", "version", "1.2.3"),
            ("release-tag", "version", "v1.2"),
            ("release-tag", "version", "v1.2.3-pre.1"),
            ("sizing", "args", "--json; touch /tmp/x"),
            ("sizing", "args", "--save $(id)"),
            ("sizing", "args", "--save `id`"),
            ("sizing", "args", "--save 'a b'"),
            ("sizing", "args", "--json | sh"),
            ("aws-key-set", "kind", "Cluster_read"),
            ("aws-key-set", "kind", "-x"),
            ("aws-key-set", "kind", "a b"),
            ("aws-key-set", "kind", ""),
        ] {
            assert!(check_value(f(c, l), v).is_err(), "{c} --{l} {v}");
        }
    }

    /// The CLI runs its own config file and nothing else of its own: no
    /// other tool is started from here.
    #[test]
    fn the_only_own_command_is_conf() {
        let own: Vec<&str> = COMMANDS.iter().filter(|c| c.runs == Runs::Own).map(|c| c.name).collect();
        assert_eq!(own, ["conf"]);
    }
}
