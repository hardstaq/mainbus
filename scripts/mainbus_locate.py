"""Where an environment is: the registry of environment repositories and the
resolver every consumer of an environment's files goes through
(https://docs.hardstaq.com/mainbus/environments.html#choosing-the-environment).

    mainbus_locate.py locate [ENV] [--json | --sh | --field F ...] [--live]
    mainbus_locate.py envs
    mainbus_locate.py repo add PATH
    mainbus_locate.py repo list
    mainbus_locate.py use ENV | --none
    mainbus_locate.py trust-list

bin/mainbus runs it for `mainbus locate`, `envs`, `repo` and `use`, and
once per verb for the environment it acts on; the Python scripts import it
(locate()); scripts/trust-ca.sh --list runs trust-list. Standard library and
PyYAML only.

The registry is ~/.config/mainbus/repos: one environment repository per
line, an absolute path, written by `mainbus repo add`. MAINBUS_REPOS (paths
separated by ":") replaces the file when it is set, even to nothing: CI and
the tests. An environment is <repo>/environments/<name>/inventory/
environment.yml, its data root is the repository: .sops.yaml, clusters/ and
environments/ are there, never in the code checkout.

Refused: a name in two repositories; a name that does not match
^[a-z][a-z0-9-]{0,11}$ (the interface wg-<name> must fit Linux's 15
characters; the examples are exempt, they never tunnel); a repository whose
origin is not its environments' flux_sync.url; an example environment for
any live verb (--live). A name that no registered repository has is not
found: the code checkout holds no environment (ADR-0040), so the checkout
of its environment repository is registered first, mainbus repo add <path>.

`locate` is a stable interface: tools outside MainBus (load tests,
simulated users) read it, `--json` or `--field`, and the run lock its field
`lock` names (README.md, "Tools outside MainBus"). FIELDS may grow; a field
is renamed or removed only with a release note. Exit 2 when refused.

Without ENV, locate takes MAINBUS_ENV, which `eval "$(mainbus use <env>)"`
sets for one shell. Only read verbs call it so: bin/mainbus refuses a change
verb without the name before it gets here.
"""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

NAME = re.compile(r"[a-z][a-z0-9-]{0,11}")
# What may be looked up at all: a single path component, so a name never
# leaves environments/.
LOOKUP = re.compile(r"[a-z0-9][a-z0-9-]*")
# A release name (releases/<release>.yaml), as scripts/tools-bin.sh takes it.
RELEASE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?")
CODE_DIR = Path(os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")))
# The fields locate returns, in this order (--json, --sh, envs).
FIELDS = ("name", "repo", "data_root", "env_dir", "inventory", "secrets_dir", "kubeconfig", "ca", "age_key",
          "wg_conf", "wg_iface", "domain", "provider", "stage", "release", "flux_url", "flux_ref", "code_url",
          "code_ref", "code_dir", "bin_dir", "log_dir", "lock", "identities", "example")
# What bin/mainbus exports from --sh, for the scripts and playbooks it runs.
EXPORTS = (("MAINBUS_ENV", "name"), ("MAINBUS_ENV_DIR", "env_dir"), ("MAINBUS_DATA_ROOT", "data_root"),
           ("MAINBUS_SECRETS_DIR", "secrets_dir"), ("MAINBUS_CODE_DIR", "code_dir"))
# The CA trust of this workstation, as scripts/trust-ca.sh writes it: one
# system anchor mainbus-ca-<env>.crt (MAINBUS_TRUST_ANCHORS replaces the
# directory, for the tests) and one entry "MainBus CA (<env>, <domain>)" in
# the user's NSS database. "MainBus CA (<env>)" and "MainBus local CA
# (<env>)" are names it wrote before, mainbus-ca.crt the manual procedure's.
NSS_NICK = re.compile(r"MainBus CA \(([a-z0-9][a-z0-9-]*), ([^()]*)\)")
NSS_OLD_NICK = re.compile(r"MainBus (?:local )?CA \(([a-z0-9][a-z0-9-]*)\)")
ANCHOR_FILE = re.compile(r"mainbus-ca-([a-z0-9][a-z0-9-]*)\.crt")
PEM_CERT = re.compile(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", re.S)


class Refused(Exception):
    pass


def config_dir():
    return Path.home() / ".config/mainbus"


def registry_file():
    return config_dir() / "repos"


def tilde(path):
    home = str(Path.home())
    path = str(path)
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def say(msg):
    print(msg, file=sys.stderr)


def read_registry():
    """The registered repositories, in order, and where the list came from."""
    if "MAINBUS_REPOS" in os.environ:
        entries = [e for e in os.environ["MAINBUS_REPOS"].split(":") if e.strip()]
        source = "MAINBUS_REPOS"
    else:
        path = registry_file()
        try:
            text = path.read_text()
        except FileNotFoundError:
            text = ""
        entries = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
        source = tilde(path)
    for e in entries:
        if not os.path.isabs(os.path.expanduser(e)):
            raise Refused(f"{source}: {e!r} is not an absolute path")
    return [os.path.abspath(os.path.expanduser(e)) for e in entries], source


def env_names(repo):
    """The environments of a repository: environments/*/inventory/environment.yml."""
    root = Path(repo, "environments")
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if (p / "inventory/environment.yml").is_file())


def is_example(repo):
    return os.path.realpath(repo) == os.path.realpath(CODE_DIR / "examples")


def norm_url(url):
    """host/path of a Git URL, whatever its form (scp-like, ssh://, https://),
    without user, port and .git: two spellings of one repository compare equal."""
    rest = re.sub(r"^[a-z][a-z0-9+.-]*://", "", str(url or "").strip())
    rest = re.sub(r"^[^@/]+@", "", rest)
    m = re.match(r"([^/:]+)(?::\d+(?=/))?[:/](.*)$", rest)
    if not m:
        return rest
    path = m[2].strip("/")
    path = path[:-4] if path.endswith(".git") else path
    return f"{m[1].lower()}/{path}"


def git_origin(repo):
    if not os.path.exists(os.path.join(repo, ".git")):
        return ""
    try:
        r = subprocess.run(["git", "-C", repo, "remote", "get-url", "origin"], capture_output=True, text=True,
                           check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def load_env(env_dir):
    path = Path(env_dir, "inventory/environment.yml")
    try:
        doc = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        raise Refused(f"{path}: cannot read it: {e}") from e
    top = doc.get("all") if isinstance(doc, dict) else None
    env = ((top or {}).get("vars") or {}).get("mainbus_env") if isinstance(top, dict) else None
    return env if isinstance(env, dict) else {}


class Registry:
    def __init__(self, repos=None, source=None):
        if repos is None:
            repos, source = read_registry()
        self.repos, self.source = repos, source
        self.missing = [r for r in repos if not os.path.isdir(r)]
        self.where = {}  # name -> [repo, ...]
        seen = set()
        for repo in repos:
            real = os.path.realpath(repo)
            if real in seen or repo in self.missing:
                continue
            seen.add(real)
            for name in env_names(repo):
                self.where.setdefault(name, []).append(repo)

    def problems(self, name, repo, mainbus_env=None):
        """(refusals, warnings) of one environment of one repository."""
        refusals, warnings = [], []
        # By the real path: the same repository named through a symlink
        # (--repo of mainbus check) is not another one.
        others = [r for r in self.where.get(name, []) if os.path.realpath(r) != os.path.realpath(repo)]
        if others:
            refusals.append(f"environment {name} is in more than one registered repository: "
                            f"{', '.join(tilde(r) for r in [repo, *others])}. Names are unique across "
                            "repositories (the lock, wg-<name>, the CA's anchor): rename one")
        if not is_example(repo) and not NAME.fullmatch(name):
            refusals.append(f"environment name {name!r} does not match ^[a-z][a-z0-9-]{{0,11}}$: at most 12 "
                            f"characters, so its interface wg-{name} fits Linux's 15")
        origin = git_origin(repo) if not is_example(repo) else ""
        flux_url = ((mainbus_env if mainbus_env is not None else load_env(Path(repo, "environments", name)))
                    .get("flux_sync") or {}).get("url", "")
        if origin and flux_url and norm_url(origin) != norm_url(flux_url):
            refusals.append(f"environment {name}: {tilde(repo)}'s origin is {origin}, but its flux_sync.url "
                            f"is {flux_url}: Flux would apply another repository than the one changed here")
        return refusals, warnings


def describe(name, repo, env=None):
    """Every field of one environment, as locate returns it."""
    env_dir = Path(repo, "environments", name)
    env = load_env(env_dir) if env is None else env
    secrets = str(env_dir / ".secrets")
    override = os.environ.get("MAINBUS_SECRETS_DIR", "")
    # An override set for another environment (a parent run of bin/mainbus
    # exports it with MAINBUS_ENV) never applies to this one.
    if override and os.environ.get("MAINBUS_ENV", name) == name:
        secrets = os.path.abspath(override)
    flux = env.get("flux_sync") or {}
    code = env.get("code") or {}
    identities = config_dir() / "identities" / f"{Path(repo).name}.txt"
    if not identities.is_file():
        identities = config_dir() / "operator-identities.txt"
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    release = str(env.get("release") or "")
    return {
        "name": name,
        "repo": str(repo),
        "data_root": str(repo),
        "env_dir": str(env_dir),
        "inventory": str(env_dir / "inventory"),
        "secrets_dir": secrets,
        "kubeconfig": f"{secrets}/kubeconfig",
        "ca": f"{secrets}/mainbus-ca.crt",
        "age_key": f"{secrets}/age.key",
        "wg_conf": f"{secrets}/wg-{name}.conf",
        "wg_iface": f"wg-{name}",
        "domain": str(env.get("domain") or ""),
        "provider": "hcloud" if env.get("hcloud") else "aws" if env.get("aws") else "libvirt",
        "stage": str(env.get("stage") or "prod"),
        "release": release,
        "flux_url": str(flux.get("url") or ""),
        "flux_ref": str(flux.get("ref") or ""),
        # The code Flux applies the platform from (environment.yml's code
        # section, required: mainbus up and mainbus check refuse it missing).
        "code_url": str(code.get("url") or ""),
        "code_ref": str(code.get("ref") or ""),
        "code_dir": str(CODE_DIR),
        # The pinned tools of the environment's release (mainbus tools,
        # scripts/tools-bin.sh, mainbus_bin_dir), empty without a release.
        "bin_dir": str(Path.home() / ".cache/mainbus/bin" / release) if RELEASE.fullmatch(release) else "",
        # bin/mainbus's Ansible logs, one directory per environment, under
        # XDG_STATE_HOME (as the drill records and the test-full reports),
        # so they survive a reboot.
        "log_dir": f"{state}/mainbus/logs/{name}",
        "lock": f"{os.environ.get('MAINBUS_LOCK_DIR') or '/tmp'}/mainbus-{name}.lock",
        "identities": str(identities),
        "example": is_example(repo),
    }


def locate(name=None, live=False, registry=None, quiet=False):
    """The environment's fields, or Refused. Without a name, MAINBUS_ENV.
    Warnings go to stderr, unless quiet or a parent run of bin/mainbus said
    them already (it exports MAINBUS_ENV_DIR)."""
    if not name:
        name = os.environ.get("MAINBUS_ENV", "")
        if not name:
            raise Refused("No environment given: name it (mainbus <command> -e <env>, bin/mainbus <verb> <env>), "
                          "or for read verbs set it for this shell with eval \"$(mainbus use <env>)\"")
    if not LOOKUP.fullmatch(name):
        raise Refused(f"Not an environment name: {name!r}")
    reg = registry or Registry()
    repos = reg.where.get(name, [])
    if not repos:
        raise Refused(f"No such environment: {name} (in no repository of {reg.source}"
                      f"{''.join(', ' + tilde(r) for r in reg.repos) or ', none registered'}). The code checkout "
                      "holds no environment: register the checkout of its environment repository with "
                      "mainbus repo add <path> "
                      f"(https://docs.hardstaq.com/mainbus/environments.html#environment-repositories)")
    repo = repos[0]
    env = load_env(Path(repo, "environments", name))
    refusals, warnings = reg.problems(name, repo, env)
    if refusals:
        raise Refused("; ".join(refusals))
    loc = describe(name, repo, env)
    if live and loc["example"]:
        raise Refused(f"environment {name} is an example ({tilde(loc['env_dir'])}): it is never deployed, "
                      "so nothing live runs on it")
    if not quiet and os.environ.get("MAINBUS_ENV_DIR") != loc["env_dir"]:
        for w in warnings:
            say(f"WARNING: {w}.")
    return loc


def shell_value(v):
    if isinstance(v, bool):
        return "1" if v else ""
    return str(v)


def cmd_locate(args):
    explicit = bool(args.env)
    loc = locate(args.env, live=args.live)
    context = os.environ.get("MAINBUS_ENV", "")
    if explicit and context and context != loc["name"] and not os.environ.get("MAINBUS_ENV_DIR"):
        say(f"Note: this shell's environment is {context} (mainbus use), this runs on {loc['name']}, named.")
    if args.json:
        print(json.dumps(loc, indent=2))
    elif args.sh:
        for f in FIELDS:
            print(f"locate_{f}={shlex.quote(shell_value(loc[f]))}")
        print("export " + " ".join(f"{var}={shlex.quote(loc[f])}" for var, f in EXPORTS))
    elif args.field:
        for f in args.field:
            if f not in loc:
                raise Refused(f"no field {f!r}: one of {', '.join(FIELDS)}")
            print(shell_value(loc[f]))
    else:
        width = max(len(f) for f in FIELDS)
        for f in FIELDS:
            print(f"{f:<{width}}  {shell_value(loc[f]) if not isinstance(loc[f], bool) else str(loc[f]).lower()}")


def vpn_state(iface):
    net = Path("/sys/class/net")
    if not net.is_dir():
        return "unknown"
    return "up" if (net / iface).exists() else "down"


def anchors_dir():
    return Path(os.environ.get("MAINBUS_TRUST_ANCHORS") or "/etc/ca-certificates/trust-source/anchors")


def nss_db():
    return Path.home() / ".pki/nssdb"


def pem_bodies(text):
    """The certificates of a PEM text, each its base64 without whitespace,
    sorted: two copies of one certificate compare equal."""
    return sorted(re.sub(r"\s+", "", m) for m in PEM_CERT.findall(text))


def trust_entries():
    """Every MainBus CA this workstation trusts, as (entries, unread). An
    entry is a dict: store (nss or system), entry (its nickname or file
    name), env (None for the manual procedure's mainbus-ca.crt), domain (of
    the current nickname form, else None), old (a name trust-ca.sh no longer
    writes) and certs (pem_bodies). unread maps a store that could not be
    read to why. Read only: certutil -L, and the anchors directory, which
    is world-readable. No NSS database (no cert9.db) is an empty one."""
    entries, unread = [], {}
    db = nss_db()
    exists = (db / "cert9.db").is_file()
    if exists and not shutil.which("certutil"):
        unread["nss"] = "certutil missing (Arch: nss)"
    elif exists:
        def certutil(*args):
            return subprocess.run(["certutil", "-d", f"sql:{db}", "-L", *args], capture_output=True, text=True,
                                  check=False, timeout=30)
        r = certutil()
        if r.returncode != 0:
            unread["nss"] = f"certutil -d sql:{tilde(db)} -L failed: {r.stderr.strip()[-200:]}"
        else:
            # Four header lines, then each nickname, padded, and its trust
            # attributes, one word (C,,).
            nicks = [ln.rstrip().rsplit(None, 1)[0] for ln in r.stdout.splitlines()[4:] if ln.strip()]
            for nick in dict.fromkeys(nicks):
                new, old = NSS_NICK.fullmatch(nick), NSS_OLD_NICK.fullmatch(nick)
                if not (new or old):
                    continue
                pem = certutil("-n", nick, "-a")
                entries.append({"store": "nss", "entry": nick, "env": (new or old)[1],
                                "domain": new[2] if new else None, "old": not new,
                                "certs": pem_bodies(pem.stdout) if pem.returncode == 0 else []})
    anchors = anchors_dir()
    if not anchors.is_dir():
        unread["system"] = f"no {anchors}"
    else:
        for f in sorted(anchors.glob("mainbus-ca*.crt")):
            m = ANCHOR_FILE.fullmatch(f.name)
            if not m and f.name != "mainbus-ca.crt":
                continue
            try:
                certs = pem_bodies(f.read_text())
            except (OSError, UnicodeDecodeError):
                certs = []
            entries.append({"store": "system", "entry": f.name, "env": m[1] if m else None, "domain": None,
                            "old": not m, "certs": certs})
    return entries, unread


def own_ca(loc):
    """The environment's root CA on this workstation (pem_bodies), or None."""
    try:
        return pem_bodies(Path(loc["ca"]).read_text()) or None
    except (OSError, UnicodeDecodeError):
        return None


def entry_state(entry, loc, want):
    """One trusted entry of an environment, against its root (want, from
    own_ca): current; stale (another CA); renamed (a name trust-ca.sh no
    longer writes, or a nickname of another domain); unchecked (no root
    here to compare with)."""
    if entry["old"] or (entry["store"] == "nss" and entry["domain"] != loc["domain"]):
        return "renamed"
    if want is None:
        return "unchecked"
    return "current" if entry["certs"] == want else "stale"


def ca_state(loc, trusted=None):
    """The CA column of envs: yes (the NSS entry and the system anchor hold
    the environment's root); nss-only or system-only (one does, the other
    has nothing or cannot be read); stale (an entry holds another CA, or
    has a name mainbus trust-ca replaces); no (neither has anything); unknown
    (no store could be read, or no root here to compare with)."""
    entries, unread = trust_entries() if trusted is None else trusted
    want = own_ca(loc)
    states = {}
    for store in ("nss", "system"):
        mine = [entry_state(e, loc, want) for e in entries if e["store"] == store and e["env"] == loc["name"]]
        if store in unread:
            states[store] = "unknown"
        elif not mine:
            states[store] = "missing"
        elif "stale" in mine or "renamed" in mine:
            states[store] = "stale"
        elif "unchecked" in mine:
            states[store] = "unknown"
        else:
            states[store] = "current"
    values = set(states.values())
    if "stale" in values:
        return "stale"
    if values == {"current"}:
        return "yes"
    if "current" in values:
        return "nss-only" if states["nss"] == "current" else "system-only"
    return "unknown" if "unknown" in values else "no"


def print_table(head, rows):
    widths = [max(len(r[i]) for r in [head, *rows]) for i in range(len(head))]
    for r in [head, *rows]:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())


def cmd_trust_list(args):
    """Every MainBus CA this workstation trusts (scripts/trust-ca.sh --list),
    against the registry: whose environment it is, whether it holds that
    environment's root, and the orphans, of environments no registered
    repository has. Then each environment's CA
    column of envs. Changes nothing."""
    reg = Registry()
    trusted = entries, unread = trust_entries()
    locs, refused = {}, {}
    for name in sorted(reg.where):
        try:
            locs[name] = locate(name, registry=reg, quiet=True)
        except Refused as e:
            refused[name] = str(e)
    rows, orphans = [], []
    for e in entries:
        env, loc = e["env"], locs.get(e["env"])
        if env is None:
            state = "leftover of the manual procedure: the next mainbus trust-ca removes it"
        elif env in refused:
            state = f"unchecked: the resolver refuses {env} (bin/mainbus locate {env})"
        elif loc is None or loc["example"]:
            why = "an example, never deployed" if loc else "in no registered repository"
            state = f"ORPHAN: {env} is {why}; mainbus trust-ca-remove -e {env}"
            orphans.append(env)
        else:
            s = entry_state(e, loc, own_ca(loc))
            if s == "renamed" and not e["old"]:
                state = f"other domain: {env}'s is {loc['domain'] or 'not set'}; mainbus trust-ca -e {env} replaces it"
            else:
                state = {"current": "current",
                         "stale": f"stale: another CA than {tilde(loc['ca'])}; mainbus trust-ca -e {env}",
                         "renamed": f"old name: mainbus trust-ca -e {env} replaces it",
                         "unchecked": f"unchecked: no {tilde(loc['ca'])} on this workstation"}[s]
        rows.append([e["store"], e["entry"], env or "-", state])
    print(f"MainBus CAs trusted here: NSS database {tilde(nss_db())} (nss: Chromium, Brave, Chrome), "
          f"system anchors {anchors_dir()} (system: curl, Firefox on Arch).")
    if rows:
        print_table(["STORE", "ENTRY", "ENVIRONMENT", "STATE"], rows)
    else:
        print("(none)")
    print()
    envs = [["ENVIRONMENT", "CA"]]
    for name in sorted(set(locs) | set(refused)):
        if name in refused:
            envs.append([name, "unknown: the resolver refuses it"])
        elif not locs[name]["example"]:
            ca = ca_state(locs[name], trusted)
            envs.append([name, ca if ca in ("yes", "unknown") else f"{ca}: mainbus trust-ca -e {name}"])
    print_table(envs[0], envs[1:])
    for store, why in unread.items():
        say(f"Note: the {store} store was not read: {why}.")
    if orphans:
        say(f"{len(set(orphans))} orphan(s), trusted for no environment here: "
            + ", ".join(f"mainbus trust-ca-remove -e {o}" for o in sorted(set(orphans))) + ".")


def cmd_envs(args):
    reg = Registry()
    if args.names:
        # Every registered environment's name, one per line (bin/mainbus
        # vpn-up: the tunnels that may be up).
        for name in sorted(reg.where):
            print(name)
        return
    context = os.environ.get("MAINBUS_ENV", "")
    rows, problems = [], []
    pairs = [(n, r) for n, rs in reg.where.items() for r in rs]
    trusted = trust_entries()
    for name, repo in sorted(pairs):
        try:
            env = load_env(Path(repo, "environments", name))
            loc = describe(name, repo, env)
        except Refused as e:
            problems.append(str(e))
            continue
        refusals, warnings = reg.problems(name, repo, env)
        problems += [f"REFUSED: {p}" for p in refusals] + [f"WARNING: {w}" for w in warnings]
        where = tilde(repo) + (" (example)" if loc["example"] else "")
        rows.append(["*" if name == context else "", name, loc["provider"], loc["stage"], loc["release"] or "-",
                     loc["code_ref"].removeprefix("refs/heads/") or "-", loc["domain"] or "-", where,
                     "yes" if os.path.isfile(loc["kubeconfig"]) else "no",
                     "yes" if os.path.isfile(loc["age_key"]) else "no", vpn_state(loc["wg_iface"]),
                     ca_state(loc, trusted)])
    print_table(["", "NAME", "PROVIDER", "STAGE", "RELEASE", "CODE REF", "DOMAIN", "REPOSITORY", "KUBECONFIG",
                 "AGE KEY", "VPN", "CA"], rows)
    if not rows:
        print(f"(no environment: none registered in {reg.source}; mainbus repo add <path>)")
    for m in reg.missing:
        problems.append(f"WARNING: registered repository {tilde(m)} does not exist ({reg.source})")
    for p in problems:
        say(p)
    if any(p.startswith("REFUSED") for p in problems):
        sys.exit(1)


def cmd_repo_add(args):
    path = os.path.abspath(os.path.expanduser(args.path))
    if not os.path.isdir(path):
        raise Refused(f"{path} is not a directory")
    if os.path.realpath(path) == os.path.realpath(CODE_DIR):
        raise Refused(f"{tilde(path)} is the code checkout, not an environment repository")
    if not os.path.isdir(os.path.join(path, "environments")):
        raise Refused(f"{tilde(path)} has no environments/: not an environment repository "
                      f"(https://docs.hardstaq.com/mainbus/environments.html)")
    file = registry_file()
    try:
        current = [ln.strip() for ln in file.read_text().splitlines()
                   if ln.strip() and not ln.lstrip().startswith("#")]
    except FileNotFoundError:
        current = []
    if os.path.realpath(path) in {os.path.realpath(c) for c in current}:
        print(f"{tilde(path)} is registered already ({tilde(file)}).")
        return
    reg = Registry([*current, path], tilde(file))
    names = env_names(path)
    refusals, warnings = [], []
    for name in names:
        r, w = reg.problems(name, path)
        refusals += r
        warnings += w
    if refusals:
        raise Refused("not registered: " + "; ".join(refusals))
    for w in warnings:
        say(f"WARNING: {w}.")
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = file.with_name(file.name + ".tmp")
    tmp.write_text("".join(f"{r}\n" for r in [*current, path]))
    os.replace(tmp, file)
    print(f"Registered {tilde(path)} in {tilde(file)}: {', '.join(names) or 'no environment yet'}.")
    if "MAINBUS_REPOS" in os.environ:
        say("Note: MAINBUS_REPOS is set in this shell, and replaces the file here.")


def cmd_repo_list(args):
    reg = Registry()
    print(f"Registry: {reg.source}" + (f" (replaces {tilde(registry_file())})" if reg.source == "MAINBUS_REPOS"
                                        else ""))
    for repo in reg.repos:
        if repo in reg.missing:
            print(f"  {tilde(repo)}  (missing)")
        else:
            print(f"  {tilde(repo)}  {', '.join(env_names(repo)) or '(no environment)'}"
                  + ("  (example)" if is_example(repo) else ""))
    if not reg.repos:
        print("  (none: mainbus repo add <path>)")


def cmd_use(args):
    if sys.stdout.isatty():
        say(f"This prints shell code for this shell: eval \"$(mainbus use {'--none' if args.none else args.env})\"")
    added = os.environ.get("MAINBUS_USE_PATH", "")
    path = os.environ.get("PATH", "").split(":")
    if added in path:
        path.remove(added)
    if args.none:
        print("unset MAINBUS_ENV KUBECONFIG MAINBUS_USE_PATH")
        print(f"export PATH={shlex.quote(':'.join(path))}")
        say("This shell has no environment now: read verbs need the name again.")
        return
    if not args.env:
        raise Refused("use needs an environment, or --none")
    # Named here: use is how MAINBUS_ENV gets set, never read from it.
    loc = locate(args.env)
    print(f"export MAINBUS_ENV={shlex.quote(loc['name'])}")
    print(f"export KUBECONFIG={shlex.quote(loc['kubeconfig'])}")
    if not loc["bin_dir"] or loc["bin_dir"] in path:
        print("unset MAINBUS_USE_PATH")
    else:
        path.insert(0, loc["bin_dir"])
        print(f"export MAINBUS_USE_PATH={shlex.quote(loc['bin_dir'])}")
    print(f"export PATH={shlex.quote(':'.join(path))}")
    say(f"This shell: environment {loc['name']} for read verbs (env, envs, locate, status, smoke, credentials, "
        "ca-key-readers) and kubectl. Every verb that changes something still needs the name.")


def main():
    ap = argparse.ArgumentParser(prog="mainbus", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("locate", help="where an environment is")
    p.add_argument("env", nargs="?", default="")
    fmt = p.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true")
    fmt.add_argument("--sh", action="store_true")
    fmt.add_argument("--field", action="append", default=[])
    p.add_argument("--live", action="store_true", help="refuse an example environment")
    p.set_defaults(fn=cmd_locate)
    p = sub.add_parser("envs", help="every environment, one per line")
    p.add_argument("--names", action="store_true", help="only the names")
    p.set_defaults(fn=cmd_envs)
    p = sub.add_parser("repo", help="the registry of environment repositories")
    rs = p.add_subparsers(dest="repo_cmd", required=True)
    a = rs.add_parser("add")
    a.add_argument("path")
    a.set_defaults(fn=cmd_repo_add)
    rs.add_parser("list").set_defaults(fn=cmd_repo_list)
    p = sub.add_parser("use", help='this shell\'s environment for read verbs: eval "$(mainbus use <env>)"')
    p.add_argument("env", nargs="?", default="")
    p.add_argument("--none", action="store_true")
    p.set_defaults(fn=cmd_use)
    p = sub.add_parser("trust-list", help="the MainBus CAs this workstation trusts, against the registry "
                       "(scripts/trust-ca.sh --list)")
    p.set_defaults(fn=cmd_trust_list)
    args = ap.parse_args()
    try:
        args.fn(args)
    except Refused as e:
        say(str(e))
        sys.exit(2)


if __name__ == "__main__":
    main()
