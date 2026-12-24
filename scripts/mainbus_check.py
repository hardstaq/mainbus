"""mainbus check: an environment repository's environments, checked offline
with this code checkout
(https://docs.hardstaq.com/mainbus/environments.html#checking-an-environment-repository).
bin/mainbus runs it for `mainbus check`.

    mainbus_check.py [--repo DIR] [--all | --unique | ENV ...] [--keep]

--repo DIR checks DIR's environments: those named, or every one. Without
--repo each named environment is found through the registry
(scripts/mainbus_locate.py), MAINBUS_ENV when none is named (a read verb);
--all without --repo checks every environment of every registered
repository. For each environment:

- names: the resolver's refusals (a name in two registered repositories,
  one that does not match ^[a-z][a-z0-9-]{0,11}$, an origin that is not
  flux_sync.url);
- the stage rules: the Git refs its stage may run (mainbus_code_problems:
  code.ref per stage, flux_sync.ref a branch) and what stage prod may not
  run with (mainbus_stage_problems), as mainbus up judges them; and a warning
  when this checkout is not at code.ref as Flux reads it (a branch as
  origin has it, last fetched; a tag's commit), or has uncommitted changes
  to the code;
- the render: tests/render/render.yml with throwaway keys (no key of the
  environment is read), into a temporary directory;
- tests/render/validate.py --data-root <repo> --env-only on those renders,
  and tests/render/snapshot.py --data-root <repo> --env-only (the builds of
  clusters/<env>, compared with their stored hashes only inside this
  checkout);
- the platform build: clusters/<env>/platform.yaml's Kustomization
  platform built against this checkout's layouts/, and every Flux
  Kustomization it applies against platform/, as kustomize-controller
  builds them (tests/render/flux_build.py), then substituted strictly
  with the environment's rendered ConfigMap mainbus-environment, as Flux
  substitutes them (tests/render/effective.py, scripts/flux_subst.py): a
  ${...} left without a value, or YAML that no longer parses, fails here
  as it would fail in Flux;
- the sizing section (ADR-0044): what mainbus up refuses and warns about
  in environment.yml's optional sizing (mainbus_sizing_judgement,
  ansible/filter_plugins/mainbus_sizing.py), and a top-level key the code
  does not read (mainbus_env_key_problems);
- SOPS: every *.sops.yaml of clusters/<env>/ and environments/<env>/secrets/
  is encrypted (its metadata and values, never decrypted) to exactly the
  recipients of the .sops.yaml rule that matches it; the Hetzner Cloud token
  rule names the operator's recipients only, never an environment's key;
- the key material: the repository's .gitignore ignores
  environments/<env>/.secrets/ and the key patterns, git tracks nothing
  there, and no file git would commit holds a private key.

--all adds the uniqueness pass across every registered repository and the
checked ones: no name in two repositories (wg-<env>, the lock, the CA anchor),
and what mainbus_cross_env_problems judges, the pass mainbus up's preflight
runs for its own environment: domain, vpn.endpoint, the backup endpoint
with its bucket, the Hetzner projects; on one libvirt.uri also the network
name, bridge and node range, the pools' names and directories, VM names,
MACs and vm_prefix prefixes. Never the cluster's service, pod and VPN peer
ranges, which may repeat (ADR-0040, decision 3). --unique runs that pass
alone.

Nothing live: no libvirt, no cluster, no network, no decryption. Exit 0 when
every check passed, 1 when one failed, 2 when the arguments are refused.
"""

import argparse
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

CODE_DIR = Path(__file__).resolve().parents[1]
RENDER = CODE_DIR / "tests/render"
# The throwaway values render.yml takes in place of the environment's keys
# (it generates the rest into its output: age key, deploy keys, a CA).
RENDER_EXTRA = ["-e", "mainbus_ssh_public_key=ssh-ed25519 AAAATEST mainbus-check", "-e", "mainbus_rke2_token=CHECKTOKEN"]
# What only a key holds: never in a file git would commit (the same
# patterns as tests/render/validate.py, "Key material"). An age secret key
# is AGE-SECRET-KEY-1... (X25519) or, the default of age-keygen since age
# 1.4.0, AGE-SECRET-KEY-PQ-1... (post-quantum hybrid).
KEY_MARKERS = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|AGE-SECRET-KEY-(?:PQ-)?1[0-9A-Z]{20,}")
KEY_NAMES = re.compile(r"(^|/)(id_(rsa|ecdsa|ed25519)[^/]*|age\.key[^/]*|rke2-token[^/]*|credentials\.md|wg-[^/]*\.conf)$"
                       r"|\.(key|pem|age|p12|pfx|jks|keystore|plain|dec)$")
# Paths an environment's .gitignore must ignore, as git sees them.
IGNORED = ("environments/{env}/.secrets/age.key", "environments/{env}/.secrets/root-ca.key.age",
           "environments/{env}/.secrets/kubeconfig", "environments/{env}/.secrets/x",
           "x/id_ed25519", "a/age.key", "a/rke2-token", "a/tls.key", "a/credentials.md", "a/wg-{env}.conf")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


LOC = load("mainbus_locate", CODE_DIR / "scripts/mainbus_locate.py")
FILTERS = load("mainbus_env", CODE_DIR / "ansible/filter_plugins/mainbus_env.py")
SIZING = load("mainbus_sizing", CODE_DIR / "ansible/filter_plugins/mainbus_sizing.py")
_FLUX_BUILD = None


def flux_build():
    """tests/render/flux_build.py, loaded when first needed (it finds the
    pinned kubectl: MAINBUS_BIN, else scripts/tools-bin.sh)."""
    global _FLUX_BUILD
    if _FLUX_BUILD is None:
        _FLUX_BUILD = load("flux_build", RENDER / "flux_build.py")
    return _FLUX_BUILD


class Report:
    def __init__(self):
        self.failed, self.passed, self.warned = [], 0, []

    def check(self, cond, msg):
        if cond:
            self.passed += 1
        else:
            self.failed.append(msg)
        print(("ok   " if cond else "FAIL ") + msg, flush=True)

    def skip(self, msg):
        print("skip " + msg, flush=True)

    def warn(self, msg):
        self.warned.append(msg)
        print("WARN " + msg, flush=True)

    @staticmethod
    def head(msg):
        print(f"\n== {msg}", flush=True)


def refuse(msg):
    """Arguments refused: the message, exit 2."""
    print(msg, file=sys.stderr)
    sys.exit(2)


def tilde(p):
    return LOC.tilde(p)


def run(args, **kw):
    env = dict(os.environ, ANSIBLE_NO_TARGET_SYSLOG="True", MAINBUS_CODE_DIR=str(CODE_DIR))
    env.pop("MAKEFLAGS", None)
    return subprocess.run([str(a) for a in args], cwd=CODE_DIR, env=env, capture_output=True, text=True, **kw)


def tail(p, n=3000):
    return (p.stdout + p.stderr)[-n:]


# The provider (ADR-0038, ADR-0046): from which section environment.yml
# has; libvirt without hcloud or aws.
CLOUD_PROVIDERS = ("hcloud", "aws")


def provider_of(e):
    return next((p for p in CLOUD_PROVIDERS if p in e), "libvirt")


# >>> The stage rules >>>
def stage_problems(name, e):
    """What mainbus up refuses in environment.yml's stage and refs."""
    f = f"environments/{name}/inventory/environment.yml"
    stage = e.get("stage", "prod")
    release = e.get("release")
    rel = CODE_DIR / "releases" / f"{release}.yaml"
    status = str((yaml.safe_load(rel.read_text()) or {}).get("status") or "") if rel.is_file() else ""
    code = e.get("code") if isinstance(e.get("code"), dict) else {}
    out = [f"{f} lacks {k}: every environment names the code Flux applies the platform from (two sources, "
           f"https://docs.hardstaq.com/mainbus/environments.html#two-sources; examples/ has the section)"
           for k in ("code.url", "code.ref") if not code.get(k.split(".")[1])]
    out += FILTERS.mainbus_code_problems(e, f, stage, code.get("ref", ""), status)
    if release:
        out += FILTERS.mainbus_stage_problems(e, f, stage, provider_of(e), "virtualization" in e, {})
        out += FILTERS.mainbus_maintenance_problems(e, f)
    return out


def sizing_judgement(name, e):
    """What mainbus up refuses and warns about in environment.yml's sizing
    section and its top-level keys: (problems, warnings)."""
    f = f"environments/{name}/inventory/environment.yml"
    j = SIZING.judgement(e, f, e.get("stage", "prod"), str(CODE_DIR), provider_of(e))
    return FILTERS.mainbus_env_key_problems(e, f) + j["problems"], j["warnings"]


def substitution_problems(repo, name, rendered):
    """What Flux applies for the environment, built and substituted
    strictly with its rendered ConfigMap (tests/render/effective.py):
    ([problem], builds)."""
    cm = Path(rendered) / "mainbus-environment.yaml"
    if not cm.is_file():
        return [f"no rendered ConfigMap mainbus-environment at {cm}"], 0
    fb = flux_build()
    if not os.access(fb.KUBECTL, os.X_OK):
        return [f"kubectl not found at {fb.KUBECTL}: run mainbus tools in {tilde(CODE_DIR)}"], 0
    eff = load("effective", RENDER / "effective.py")
    try:
        return [], len(eff.effective(repo, name, eff.configmap_values(cm), code_root=CODE_DIR))
    except (eff.EffectiveError, OSError, ValueError) as e:
        return [str(e)[-1200:]], 0


def git(*args, where=CODE_DIR):
    r = subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True, check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


# What Ansible and Flux run of a code checkout: a change there that is in
# no commit is code Flux never reads.
CODE_PATHS = ("ansible", "platform", "layouts", "bin", "cli", "scripts", "Makefile")


def code_ref_warnings(e, where=CODE_DIR):
    """Warnings when this checkout is not the code the environment's
    code.ref names, as Flux reads it: the check judges the environment with
    this code, mainbus up runs Ansible with it. A branch is compared with
    origin's, refs/remotes/origin/<branch> as last fetched (nothing is
    fetched), never the local branch, which may hold unpushed commits; a
    tag with its commit (an annotated tag peeled). Uncommitted changes to
    tracked files of the code are said too. Warnings on every stage: the
    stage rules judge code.ref itself, and do not yet hold the checkout to
    it (https://docs.hardstaq.com/mainbus/environments.html#which-code-each-stage-runs)."""
    ref = str((e.get("code") or {}).get("ref") or "")
    if not ref:
        return []
    out = []
    at = tilde(where)
    head = git("rev-parse", "HEAD", where=where)
    branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ""
    if branch:
        tracking = f"refs/remotes/origin/{branch}"
        want = git("rev-parse", "--verify", "-q", f"{tracking}^{{commit}}", where=where)
        if not want:
            out.append(f"code.ref {ref}: this checkout ({at}) has no {tracking}, the branch as origin has it (not "
                       f"fetched, or no remote origin; mainbus check fetches nothing): checked with its HEAD "
                       f"{head[:12]}, not known to be the code Flux reads (git fetch origin)")
        elif want != head:
            ahead = int(git("rev-list", "--count", f"{want}..{head}", where=where) or 0) if head else 0
            behind = int(git("rev-list", "--count", f"{head}..{want}", where=where) or 0) if head else 0
            why = (f"; {ahead} commit(s) ahead of origin's, not pushed: Ansible and Flux would run different code"
                   if ahead and not behind else f"; {behind} commit(s) behind origin's (git pull)"
                   if behind and not ahead else "")
            out.append(f"this checkout ({at}) is at {head[:12]}, code.ref {ref} at {want[:12]} on origin ({tracking},"
                       f" as last fetched): checked with other code than Flux reads (check out code.ref for the "
                       f"verdict that counts){why}")
    else:
        want = git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}", where=where)
        if not want:
            out.append(f"code.ref {ref} is not in this checkout ({at}): checked with its HEAD {head[:12]}, not with "
                       "the code the environment names")
        elif want != head:
            out.append(f"this checkout ({at}) is at {head[:12]}, code.ref {ref} at {want[:12]}: checked with other "
                       "code than the environment names (check out code.ref for the verdict that counts)")
    # Changes to tracked files, staged or not, against HEAD. Untracked
    # files are left out: a leftover there is not a change of the code.
    files = git("diff", "--name-only", "HEAD", "--", *CODE_PATHS, where=where).splitlines()
    if files:
        more = f" and {len(files) - 5} more" if len(files) > 5 else ""
        out.append(f"this checkout ({at}) has uncommitted changes to tracked files of the code ({', '.join(files[:5])}"
                   f"{more}): Ansible runs them, Flux reads only what is pushed")
    return out
# <<< The stage rules <<<


# >>> SOPS >>>
def sops_rules(repo):
    f = Path(repo, ".sops.yaml")
    try:
        doc = yaml.safe_load(f.read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        return None, f"{f.name} cannot be read: {e}"
    rules = doc.get("creation_rules") if isinstance(doc, dict) else None
    if not isinstance(rules, list):
        return None, f"{f.name} has no creation_rules list"
    return [r for r in rules if isinstance(r, dict)], ""


def rule_for(rules, rel):
    """The rule sops uses for a file: the first whose path_regex matches it."""
    return next((r for r in rules if r.get("path_regex") and re.search(r["path_regex"], rel)), None)


def rule_recipients(rule):
    age = (rule or {}).get("age", "")
    items = age if isinstance(age, list) else str(age).split(",")
    return [str(r).strip() for r in items if str(r).strip()]


def _leaves(node):
    if isinstance(node, dict):
        for v in node.values():
            yield from _leaves(v)
    elif isinstance(node, list):
        for v in node:
            yield from _leaves(v)
    else:
        yield node


def sops_file_problems(path, rel, rule):
    """What is wrong with one SOPS file, from its metadata and its values'
    form only: it is never decrypted."""
    try:
        doc = yaml.safe_load(Path(path).read_text())
    except (OSError, yaml.YAMLError) as e:
        return [f"{rel} does not parse ({e.__class__.__name__})"]
    meta = doc.get("sops") if isinstance(doc, dict) else None
    if not isinstance(meta, dict) or not meta.get("mac") or not isinstance(meta.get("age"), list):
        return [f"{rel} is not encrypted by sops (no sops metadata with mac and age recipients)"]
    out = []
    if rule is None:
        return [f"{rel}: no creation rule of .sops.yaml matches it, so sops updatekeys and a new file would not know "
                "its recipients"]
    want = rule_recipients(rule)
    got = sorted({str(a.get("recipient", "")) for a in meta["age"] if isinstance(a, dict)})
    if any(r.startswith("PLACEHOLDER_") for r in want):
        out.append(f"{rel} is encrypted, but its rule ({rule.get('path_regex')}) still names a placeholder "
                   f"{want}: write the recipients into .sops.yaml (mainbus secrets-init, mainbus hcloud-operator-recipients,"
                   " mainbus aws-operator-recipients)")
    elif got != sorted(set(want)):
        out.append(f"{rel} is encrypted to {got}, its rule ({rule.get('path_regex')}) names {sorted(set(want))}: "
                   "run mainbus secret-updatekeys -e <env>, or fix the rule")
    others = [k for k in ("pgp", "kms", "gcp_kms", "azure_kv", "hc_vault", "key_groups") if meta.get(k)]
    if others:
        out.append(f"{rel} has keys besides age recipients ({others}): MainBus encrypts to age recipients only")
    if (meta.get("encrypted_regex") or None) != (rule.get("encrypted_regex") or None):
        out.append(f"{rel} was encrypted with encrypted_regex {meta.get('encrypted_regex')!r}, its rule says "
                   f"{rule.get('encrypted_regex')!r}")
    regex = meta.get("encrypted_regex")
    values = [v for k, v in doc.items() if k != "sops" and (not regex or re.search(regex, str(k)))]
    plain = [v for v in _leaves(values) if not (isinstance(v, str) and v.startswith("ENC["))]
    if plain:
        out.append(f"{rel} has {len(plain)} value(s) in clear where its rule encrypts them")
    return out


# The provider credentials only the operator's hardware keys decrypt, never an
# environment's key (ADR-0038, ADR-0046): provider -> (the file under
# environments/<env>/secrets/, what it holds, its page, its ADR, the
# command that writes the rule's recipients, what the file is called).
OPERATOR_FILES = {
    "hcloud": ("hcloud.sops.yaml", "the Hetzner Cloud tokens", "https://docs.hardstaq.com/mainbus/hcloud.html", "ADR-0038",
               "mainbus hcloud-operator-recipients", "the token file"),
    "aws": ("aws.sops.yaml", "the AWS access keys", "https://docs.hardstaq.com/mainbus/aws.html", "ADR-0046",
            "mainbus aws-operator-recipients", "the key file"),
}


def sops_problems(repo, name, provider):
    """Every SOPS problem of one environment of a repository: its files and
    its rules (the Hetzner Cloud token rule and the AWS key rule
    operator-only)."""
    repo = Path(repo)
    rules, err = sops_rules(repo)
    if rules is None:
        return [err], 0
    out = []
    cluster_rules = [r for r in rules if str(r.get("path_regex", "")).startswith(f"^clusters/{name}/")]
    cluster_keys = set()
    if (repo / "clusters" / name).is_dir():
        if len(cluster_rules) != 1:
            out.append(f".sops.yaml has {len(cluster_rules)} creation rules for clusters/{name}/, not one")
        for r in cluster_rules:
            keys = rule_recipients(r)
            cluster_keys |= set(keys)
            if r.get("encrypted_regex") != "^(data|stringData)$":
                out.append(f".sops.yaml rule for clusters/{name}/ encrypts {r.get('encrypted_regex')!r}, not only "
                           "data and stringData (^(data|stringData)$)")
            if not (keys == [f"PLACEHOLDER_AGE_RECIPIENT_{name}"] or keys and all(k.startswith("age1") for k in keys)):
                out.append(f".sops.yaml rule for clusters/{name}/ names {keys}: age recipients, or the placeholder "
                           f"PLACEHOLDER_AGE_RECIPIENT_{name} until mainbus secrets-init")
    # Every environment's cluster key of this repository: an operator rule
    # names none of them.
    every_cluster_key = {k for r in rules if str(r.get("path_regex", "")).startswith("^clusters/")
                         for k in rule_recipients(r) if not k.startswith("PLACEHOLDER_")}
    for kind, (fname, what, page, adr, command, called) in OPERATOR_FILES.items():
        token = f"environments/{name}/secrets/{fname}"
        if not (provider == kind or (repo / token).is_file()):
            continue
        rule = rule_for(rules, token)
        keys = rule_recipients(rule)
        if rule is None:
            out.append(f".sops.yaml has no rule for {token}: {what} are encrypted to the "
                       f"operator's recipients only ({page}), with a rule ^environments/"
                       f"{name}/secrets/{fname.replace('.', chr(92) + '.')}$")
        else:
            if str(rule.get("path_regex", "")).startswith("^clusters/") or rule in cluster_rules:
                out.append(f"{token} falls under the cluster rule {rule.get('path_regex')}: it needs its own rule, "
                           "first, with the operator's recipients only")
            shared = sorted(set(keys) & (every_cluster_key | cluster_keys - {f"PLACEHOLDER_AGE_RECIPIENT_{name}"}))
            if shared or any(k.startswith("PLACEHOLDER_AGE_RECIPIENT_") for k in keys):
                out.append(f"the rule for {token} names an environment's key {shared or keys}: the cluster holds that "
                           f"key, and must never decrypt {what} ({adr}). Operator recipients only "
                           f"({command})")
            if not keys or not all(k == f"PLACEHOLDER_OPERATOR_RECIPIENT_{name}" or k.startswith("age1")
                                   for k in keys):
                out.append(f"the rule for {token} names {keys}: the operator's age recipients, or the placeholder "
                           f"PLACEHOLDER_OPERATOR_RECIPIENT_{name}")
            if rule.get("encrypted_regex"):
                out.append(f"the rule for {token} has encrypted_regex {rule['encrypted_regex']!r}: every value of "
                           f"{called} is encrypted, so it has none")
    files = sorted((repo / "clusters" / name).rglob("*.sops.yaml")) if (repo / "clusters" / name).is_dir() else []
    secrets = repo / "environments" / name / "secrets"
    files += sorted(secrets.rglob("*.sops.yaml")) if secrets.is_dir() else []
    for f in files:
        rel = f.relative_to(repo).as_posix()
        out += sops_file_problems(f, rel, rule_for(rules, rel))
    return out, len(files)
# <<< SOPS <<<


# >>> Key material >>>
def is_git(repo):
    r = subprocess.run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                       check=False)
    return r.returncode == 0 and Path(r.stdout.strip()).resolve() == Path(repo).resolve()


def ignore_problems(repo, names):
    """The key-material ignores of one repository and its environments: its
    own .gitignore, alone (as a fresh clone has it), ignores every
    environment's .secrets/ and the key patterns; git tracks nothing there;
    no file git would commit holds a private key or has a key's name. Never
    reads a file under environments/*/.secrets/."""
    repo = Path(repo)
    out = []
    gi = repo / ".gitignore"
    paths = [p.format(env=n) for n in names for p in IGNORED]
    # A git that reads nothing but the copied .gitignore: no global or
    # system config, no core.excludesFile (nor its default
    # ~/.config/git/ignore), no init template's info/exclude, so the
    # operator's own ignores cannot hide one the repository lacks.
    bare = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["git", "init", "-q", "--template=", tmp], check=True, env=bare)
        if gi.is_file():
            shutil.copy2(gi, Path(tmp) / ".gitignore")
        missing = sorted({p for p in paths if subprocess.run(
            ["git", "-c", f"core.excludesFile={os.devnull}", "check-ignore", "-q", "--no-index", p],
            cwd=tmp, env=bare).returncode != 0})
    if missing:
        out.append(f"{'.gitignore' if gi.is_file() else 'no .gitignore'}: it does not ignore {missing}; copy the "
                   "code's examples/.gitignore (environments/*/.secrets/ and the key patterns)")
    if is_git(repo):
        r = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                           capture_output=True, check=False)
        seen = [f for f in r.stdout.decode().split("\0") if f]
        secret = [f for f in seen if re.match(r"environments/[^/]+/\.secrets/", f)]
        if secret:
            out.append(f"git sees files under .secrets/ (tracked or not ignored): {secret[:10]}: remove them from "
                       "the index (git rm --cached), never commit a key")
        named = [f for f in seen if f not in secret and KEY_NAMES.search(f)]
        if named:
            out.append(f"files git would commit have a key's name: {named[:10]}")
        held = []
        for f in seen:
            p = repo / f
            if f in secret or not p.is_file() or p.stat().st_size > 2_000_000:
                continue
            if KEY_MARKERS.search(p.read_bytes().decode("utf-8", "replace")):
                held.append(f)
        if held:
            out.append(f"files git would commit hold a private key or an age secret key: {held[:10]}")
    return out
# <<< Key material <<<


# >>> The render, validate.py and the builds >>>
def render(env_dir, dest):
    bindir = Path(sys.executable).parent
    dest.mkdir(parents=True, exist_ok=True)
    return run([bindir / "ansible-playbook", "-i", "ansible/inventory", "-i", Path(env_dir) / "inventory",
                "tests/render/render.yml", *RENDER_EXTRA, "-e", f"render_out={dest}"], timeout=1800)


def platform_problems(repo, name, e):
    """The environment's Flux wiring built against this checkout:
    clusters/<env>/platform.yaml's Kustomization platform on layouts/, and
    every Flux Kustomization it applies on platform/ (components appended,
    as kustomize-controller builds them)."""
    fb = flux_build()
    out, built = [], 0
    if not os.access(fb.KUBECTL, os.X_OK):
        return [f"kubectl not found at {fb.KUBECTL}: run mainbus tools in {tilde(CODE_DIR)}"], 0
    doc = fb.platform_doc(repo, name)
    if "code" in e and doc is None:
        out.append(f"clusters/{name}/platform.yaml with the Kustomization platform is missing: an environment with a "
                   "code section applies its layout through it (examples/clusters/<sample>/platform.yaml)")
    if doc is not None:
        spec = doc.get("spec") or {}
        provider = provider_of(e)
        want_path = f"./layouts/{provider}"
        want_comps = ["../components/vms"] if "virtualization" in e else []
        if spec.get("path") != want_path or list(spec.get("components") or []) != want_comps:
            out.append(f"clusters/{name}/platform.yaml applies {spec.get('path')} with {spec.get('components') or []}:"
                       f" {name} on {provider} applies {want_path} with {want_comps}")
        path = CODE_DIR / str(spec.get("path", "")).removeprefix("./")
        if not (path / "kustomization.yaml").is_file():
            out.append(f"clusters/{name}/platform.yaml applies {spec.get('path')}, which this checkout has not")
        else:
            r = fb.flux_kustomize(path, list(spec.get("components") or []), tree=CODE_DIR / "layouts")
            built += 1
            if r.returncode != 0 or not r.stdout.strip():
                out.append(f"the Kustomization platform ({spec.get('path')}) does not build: {r.stderr.strip()[-800:]}")
    # The one Flux variable in the layouts' components: the alert receiver's
    # Component, the key environment.yml's alerting has
    # (https://docs.hardstaq.com/mainbus/alerts.html#receivers;
    # mainbus_alerting_receiver).
    receiver = "discord" if isinstance(e.get("alerting"), dict) and "discord" in e["alerting"] else "webhook"
    kustomizations = fb.flux_kustomizations(repo, name, values={"alerting_receiver": receiver})
    if not kustomizations:
        out.append(f"{name} applies no Flux Kustomization on platform/")
    for ks, path, comps in kustomizations:
        r = fb.flux_kustomize(CODE_DIR / path, comps)
        built += 1
        if r.returncode != 0 or not r.stdout.strip():
            out.append(f"the Flux Kustomization {ks} ({path}{' with ' + str(comps) if comps else ''}) does not build: "
                       f"{r.stderr.strip()[-800:]}")
    return out, built


def validate(repo, out, label):
    """validate.py --env-only on the data root with one set of renders:
    (passed, its line)."""
    r = run([sys.executable, RENDER / "validate.py", "--data-root", repo, "--out", out, "--env-only"], timeout=1800)
    lines = r.stdout.splitlines()
    failed = [ln[5:] for ln in lines if ln.startswith("FAIL ")]
    passed = sum(1 for ln in lines if ln.startswith("ok   "))
    crashed = r.returncode != 0 and not failed
    return (r.returncode == 0 and not failed,
            f"tests/render/validate.py --env-only on {label}: {passed} checks passed"
            + (f", {len(failed)} failed" if failed else "") + "".join(f"\n     FAIL {f}" for f in failed)
            + (f"\n{tail(r)}" if crashed else ""))


def snapshot(repo):
    """snapshot.py --env-only on the data root: (passed, its line)."""
    r = run([sys.executable, RENDER / "snapshot.py", "--data-root", repo, "--env-only"], timeout=1800)
    failed = [ln[5:] for ln in r.stdout.splitlines() if ln.startswith("FAIL ")]
    return (r.returncode == 0, "tests/render/snapshot.py --env-only: every clusters/<env> builds"
            + (" as its stored hash" if Path(repo).resolve().is_relative_to(CODE_DIR) else "")
            + ("" if r.returncode == 0 else ": " + ("; ".join(failed) or tail(r))))
# <<< The render, validate.py and the builds <<<


# >>> Uniqueness >>>
def uniqueness(reg, checked, report, everything=False):
    """The pass across repositories: names, and mainbus_cross_env_problems
    for every checked environment (every pair with everything)."""
    report.head("uniqueness across the registered repositories")
    where = {}
    for name, repos in reg.where.items():
        for r in repos:
            where.setdefault(name, [])
            if os.path.realpath(r) not in [os.path.realpath(x) for x in where[name]]:
                where[name].append(r)
    names = sorted({n for _, n in checked})
    dup = {n: rs for n, rs in where.items() if len(rs) > 1 and (everything or n in names)}
    report.check(not dup, "no environment name is in two repositories (the lock, wg-<env>, the CA's anchor)"
                 + "".join(f"\n     {n}: {', '.join(tilde(r) for r in rs)}" for n, rs in sorted(dup.items())))
    first = checked[0][0] if checked else str(LOC.CODE_DIR)
    docs = FILTERS.mainbus_registry_env_docs(Path(first) / "environments", reg.repos)
    for repo, name in checked:
        docs[name] = yaml.safe_load(Path(repo, "environments", name, "inventory/environment.yml").read_text()) or {}
    problems = []
    for n in (sorted(docs) if everything else names):
        for p in FILTERS.mainbus_cross_env_problems(docs, n):
            if p not in problems:
                problems.append(p)
    repos_of = {n: ", ".join(tilde(r) for r in rs) for n, rs in where.items()}
    for repo, name in checked:
        repos_of.setdefault(name, tilde(repo))
    print(f"     {len(docs)} environments: " + ", ".join(f"{n} ({repos_of.get(n, '?')})" for n in sorted(docs)))
    for p in problems:
        report.check(False, p)
    if not problems:
        report.check(True, f"no two of them share a domain, VPN endpoint, backup or logs bucket, Hetzner project or, on one "
                           f"libvirt, a network, bridge, node range, pool, VM name, MAC or VM prefix (checked: "
                           f"{', '.join(names) if not everything else 'every pair'}; the cluster ranges may repeat)")
    return problems
# <<< Uniqueness <<<


def targets(args, reg):
    """[(repo, [names])] to check, or refused (exit 2)."""
    if args.repo:
        repo = os.path.abspath(os.path.expanduser(args.repo))
        if not Path(repo, "environments").is_dir():
            refuse(f"mainbus check: {tilde(repo)} has no environments/: not an environment repository")
        have = LOC.env_names(repo)
        unknown = [n for n in args.envs if n not in have]
        if unknown:
            refuse(f"mainbus check: {tilde(repo)} has no environment {', '.join(unknown)} "
                             f"(it has {', '.join(have) or 'none'})")
        return [(repo, list(args.envs) or have)]
    if args.all or args.unique:
        if reg.missing:
            refuse(f"mainbus check: registered repositories missing: {', '.join(reg.missing)}")
        if not reg.repos:
            refuse(f"mainbus check --all: no repository registered ({reg.source}); name one with --repo")
        return [(r, LOC.env_names(r)) for r in reg.repos if LOC.env_names(r)]
    names = list(args.envs) or ([os.environ["MAINBUS_ENV"]] if os.environ.get("MAINBUS_ENV") else [])
    if not names:
        refuse("mainbus check needs an environment, --repo DIR or --all (or MAINBUS_ENV, mainbus use)")
    out = {}
    for n in names:
        try:
            loc = LOC.locate(n, registry=reg, quiet=True)
        except LOC.Refused as e:
            refuse(f"mainbus check: {e}")
        out.setdefault(loc["repo"], []).append(n)
    return list(out.items())


def check_repo(repo, names, reg, work, report):
    """Every check of the named environments of one repository."""
    repo = str(repo)
    example = LOC.is_example(repo)
    envs = {n: LOC.load_env(Path(repo, "environments", n)) for n in names}
    renders, skipped_render = {}, {}
    for n, e in envs.items():
        if not e.get("release"):
            skipped_render[n] = "no release: no platform yet"
        elif provider_of(e) in CLOUD_PROVIDERS and not Path(repo, "environments", n, "inventory/provider.yml").is_file():
            skipped_render[n] = "no provider.yml yet (mainbus reserve writes it): its files only"
    libvirt = [n for n in names if n not in skipped_render and provider_of(envs[n]) == "libvirt"]
    clouds = [n for n in names if n not in skipped_render and provider_of(envs[n]) in CLOUD_PROVIDERS]
    # One validate.py run per libvirt render (it checks one at OUT), the
    # hcloud and aws renders under the first's (OUT/<env>).
    outs = [work / f"out-{n}" for n in libvirt] or [work / "out"]
    dest = {n: outs[i] for i, n in enumerate(libvirt)}
    dest.update({n: outs[0] / n for n in clouds})
    for o in outs:
        o.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {n: pool.submit(render, Path(repo, "environments", n), d) for n, d in dest.items()}
        renders = {n: f.result() for n, f in futures.items()}

    for n in names:
        e = envs[n]
        report.head(f"{n} ({tilde(repo)}/environments/{n})")
        provider = provider_of(e)
        refusals, warnings = reg.problems(n, repo, e)
        report.check(not refusals, f"{n}: the resolver takes its name and repository"
                     + (f" ({'; '.join(refusals)})" if refusals else "" if not example else " (an example)"))
        for w in warnings:
            report.warn(w)
        p = stage_problems(n, e)
        report.check(not p, f"{n}: its stage ({e.get('stage', 'prod')}) and Git refs as mainbus up judges them"
                     + (f" {p}" if p else f" (code.ref {(e.get('code') or {}).get('ref')})"))
        for w in code_ref_warnings(e):
            report.warn(w)
        if n in skipped_render:
            report.skip(f"{n}: not rendered: {skipped_render[n]}")
        else:
            r = renders[n]
            report.check(r.returncode == 0, f"{n}: tests/render/render.yml renders it with throwaway keys"
                         + ("" if r.returncode == 0 else "\n" + tail(r)))
        p, built = platform_problems(repo, n, e) if e.get("release") else ([], 0)
        if e.get("release"):
            report.check(not p, f"{n}: its Flux wiring builds against {tilde(CODE_DIR)}'s layouts/ and platform/ "
                         f"({built} builds)" + "".join(f"\n     {x}" for x in p))
        p, w = sizing_judgement(n, e)
        report.check(not p, f"{n}: its sizing section and top-level keys as mainbus up judges them (ADR-0044)"
                     + "".join(f"\n     {x}" for x in p))
        for x in w:
            report.warn(x)
        if e.get("release") and n not in skipped_render and renders[n].returncode == 0:
            p, built = substitution_problems(repo, n, dest[n])
            report.check(not p, f"{n}: what Flux applies substitutes strictly with its rendered ConfigMap "
                         f"({built} builds)" + "".join(f"\n     {x}" for x in p))
        p, count = sops_problems(repo, n, provider)
        report.check(not p, f"{n}: its {count} SOPS file(s) are encrypted to their rules' recipients, the Hetzner "
                     "Cloud token rule and the AWS key rule (if any) to the operator's only"
                     + "".join(f"\n     {x}" for x in p))
    report.head(f"{tilde(repo)}: the repository")
    p = ignore_problems(repo, names)
    report.check(not p, f"{tilde(repo)}: .gitignore keeps the key material out of Git (environments/*/.secrets/ and "
                 "the key patterns), and git sees no key" + "".join(f"\n     {x}" for x in p))
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = []
        for o in outs:
            label = (f"{tilde(repo)} with {o.name.removeprefix('out-')}'s render" if o.name != "out"
                     else f"{tilde(repo)}" + (" with the cloud renders" if clouds else ", no render"))
            jobs.append(pool.submit(validate, repo, o, label))
        jobs.append(pool.submit(snapshot, repo))
        for fut in jobs:
            report.check(*fut.result())


def main():
    cli = argparse.ArgumentParser(prog="mainbus check", description="Check environment repositories offline.")
    cli.add_argument("--repo", help="the environment repository to check (default: through the registry)")
    pick = cli.add_mutually_exclusive_group()
    pick.add_argument("--all", action="store_true", help="every environment, and the uniqueness pass")
    pick.add_argument("--unique", action="store_true", help="only the uniqueness pass")
    cli.add_argument("--keep", action="store_true", help="keep the renders and print where")
    cli.add_argument("envs", nargs="*", metavar="ENV")
    args = cli.parse_args()
    if args.envs and (args.all or args.unique):
        cli.error("ENV and --all/--unique exclude each other: --all checks every environment")
    try:
        repos, source = LOC.read_registry()
    except LOC.Refused as e:
        refuse(f"mainbus check: {e}")
    reg0 = LOC.Registry(repos, source)
    chosen = targets(args, reg0)
    # The registry with the checked repositories in it: a name they share
    # with a registered one is found.
    extra = [r for r, _ in chosen if os.path.realpath(r) not in {os.path.realpath(x) for x in repos}
             and Path(r).resolve() != LOC.CODE_DIR.resolve()]
    reg = LOC.Registry(repos + extra, source)
    report = Report()
    checked = [(r, n) for r, ns in chosen for n in ns]
    print(f"mainbus check with the code at {tilde(CODE_DIR)} ({git('rev-parse', '--short=12', 'HEAD') or 'no git'}), "
          f"the registry {source}{': ' + ', '.join(tilde(r) for r in repos) if repos else ' (empty)'}")
    # Without --repo, --all and --unique refuse them (targets); here their
    # environments are left out of the name and uniqueness checks.
    if reg.missing:
        report.warn(f"registered repositories missing, their environments not compared: "
                    f"{', '.join(tilde(r) for r in reg.missing)} (in {source}: restore them or remove them from it)")
    work = Path(tempfile.mkdtemp(prefix="mainbus-check-"))
    try:
        if not args.unique:
            for i, (repo, names) in enumerate(chosen):
                check_repo(repo, names, reg, work / str(i), report)
        if args.all or args.unique:
            uniqueness(reg, checked, report, everything=not args.repo)
    finally:
        if args.keep:
            print(f"\nthe renders are kept in {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    print(f"\nmainbus check: {len(checked)} environment(s), {report.passed} checks passed, "
          f"{len(report.failed)} failed, {len(report.warned)} warning(s)")
    sys.exit(1 if report.failed else 0)


if __name__ == "__main__":
    main()
