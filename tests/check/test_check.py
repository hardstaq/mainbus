"""mainbus check (scripts/mainbus_check.py,
https://docs.hardstaq.com/mainbus/environments.html#checking-an-environment-repository).
Part of mainbus test.

Three runs of bin/mainbus check, side by side, each with its own registry
(MAINBUS_REPOS, never the workstation's):

- the samples: `mainbus check --repo examples --all`, every check of the
  three samples and the uniqueness pass, passes;
- an environment repository outside this checkout: examples/ copied into a
  temporary directory, its samples renamed lvsample, hcsample and awssample
  (a real repository's names: the examples' long names are exempt only
  where they are the code's examples; awssample keeps the aws sample's
  buckets, mainbus<env> without the hyphens), passes, render, validate.py
  and the builds included;
- a second repository outside the checkout with one hcloud environment,
  hcother, a copy of hcsample with its own Hetzner projects, VPN endpoint
  and bucket but hcsample's domain and the same cluster ranges: `--all`
  fails on the domain alone (ADR-0040: the service, pod and VPN peer ranges
  may repeat).

Then the checks' own judgements, on throwaway files: SOPS metadata (fake,
nothing is encrypted or decrypted; the Hetzner token rule and the AWS key
rule each operator-only), the provider of each section, the key-material
ignores (a global git
ignore hides none), the stage rules, the warning when the code checkout
is not code.ref as Flux reads it (a clone of a fake origin), the
uniqueness on one libvirt, a
registered repository through a symlink, missing, or a relative entry (the
preflight's judgement of the registry), and the refusals of the arguments.
"""

import contextlib
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/bin"))
import under_test  # noqa: E402

# This checkout's bin/mainbus (tests/bin/under_test.py).
MAINBUS, MAINBUS_ENV_EXTRA = under_test.checkout_command()
EXAMPLES = ROOT / "examples"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def env(**extra):
    e = {k: v for k, v in os.environ.items()
         if k not in ("MAINBUS_ENV", "MAINBUS_ENV_DIR", "MAINBUS_DATA_ROOT", "MAINBUS_SECRETS_DIR", "MAKEFLAGS")}
    e.update(extra)
    return e


def mainbus_check(*args, repos):
    return subprocess.run([*MAINBUS, "check", *map(str, args)], capture_output=True, text=True, cwd=ROOT,
                          env=env(MAINBUS_REPOS=":".join(map(str, repos)), **MAINBUS_ENV_EXTRA), timeout=1800, check=False)


def renamed_copy(dest, names):
    """examples/ copied to dest with its environments renamed, every
    mention of their names with them (domains, buckets, projects, rules)."""
    shutil.copytree(EXAMPLES, dest)
    for old, new in names.items():
        for top in ("environments", "clusters"):
            (dest / top / old).rename(dest / top / new)
    for f in dest.rglob("*"):
        if f.is_file():
            text = f.read_text()
            for old, new in names.items():
                text = text.replace(old, new)
            f.write_text(text)
    return dest


def failed_lines(p):
    return [ln for ln in p.stdout.splitlines() if ln.startswith("FAIL ")]


def tail(p):
    return "\n" + (p.stdout + p.stderr)[-3000:]


def runs(tmp):
    a = renamed_copy(tmp / "mainbus-env-a", {"libvirt-sample": "lvsample", "hcloud-sample": "hcsample",
                                             "aws-sample": "awssample"})
    # b: one hcloud environment, hcsample's copy under its own name, with
    # its own projects, bucket and VPN endpoint, and hcsample's domain.
    b = tmp / "mainbus-env-b"
    (b / "environments").mkdir(parents=True)
    shutil.copytree(a / "environments/hcsample", b / "environments/hcother")
    shutil.copytree(a / "clusters/hcsample", b / "clusters/hcother")
    (b / "environments/hcother/inventory/provider.yml").unlink()
    for f in [*b.rglob("*.yml"), *b.rglob("*.yaml")]:
        f.write_text(f.read_text().replace("hcsample", "hcother"))
    efile = b / "environments/hcother/inventory/environment.yml"
    text = efile.read_text()
    text = text.replace("domain: hcother.mainbus.test", "domain: hcsample.mainbus.test")
    text = re.sub(r"endpoint: 203\.0\.113\.20:51821", "endpoint: 203.0.113.21:51821", text)
    # The buckets are mainbus<env> and mainbus<env>logs without hyphens
    # (https://docs.hardstaq.com/mainbus/naming.html), so the sample's
    # name is not in them to rename: hcother gets its own here, the
    # backups' and Loki's.
    text = re.sub(r"bucket: mainbus[a-z0-9]+?(logs)?\n", lambda m: f"bucket: mainbushcother{m.group(1) or ''}\n",
                  text)
    efile.write_text(text)
    shutil.copy2(a / ".gitignore", b / ".gitignore")
    (b / ".sops.yaml").write_text(
        "---\ncreation_rules:\n"
        "  - path_regex: ^clusters/hcother/.*\\.sops\\.yaml$\n    encrypted_regex: ^(data|stringData)$\n"
        "    age: PLACEHOLDER_AGE_RECIPIENT_hcother\n"
        "  - path_regex: ^environments/hcother/secrets/hcloud\\.sops\\.yaml$\n"
        "    age: PLACEHOLDER_OPERATOR_RECIPIENT_hcother\n")
    ea = yaml.safe_load((a / "environments/hcsample/inventory/environment.yml").read_text())["all"]["vars"]["mainbus_env"]
    eb = yaml.safe_load(efile.read_text())["all"]["vars"]["mainbus_env"]
    check(ea["domain"] == eb["domain"] and ea["network"].get("service_cidr") == eb["network"].get("service_cidr")
          and ea["network"].get("pod_cidr") == eb["network"].get("pod_cidr")
          and ea["vpn"]["peer_cidr"] == eb["vpn"]["peer_cidr"] and ea["vpn"]["endpoint"] != eb["vpn"]["endpoint"]
          and ea["hcloud"]["projects"] != eb["hcloud"]["projects"]
          and ea["backup_store"]["bucket"] != eb["backup_store"]["bucket"],
          "the second repository's hcother shares hcsample's domain and cluster ranges, not its projects, VPN "
          "endpoint or bucket")

    with ThreadPoolExecutor(max_workers=3) as pool:
        samples = pool.submit(mainbus_check, "--repo", "examples", "--all", repos=[EXAMPLES])
        outside = pool.submit(mainbus_check, "--repo", a, "--all", repos=[a])
        dup = pool.submit(mainbus_check, "--repo", b, "--all", repos=[a, b])
        samples, outside, dup = samples.result(), outside.result(), dup.result()

    print(samples.stdout)
    check(samples.returncode == 0 and not failed_lines(samples) and " 0 failed" in samples.stdout,
          "mainbus check --repo examples --all passes" + ("" if samples.returncode == 0 else tail(samples)))
    for name in ("libvirt-sample", "hcloud-sample", "aws-sample"):
        check(f"ok   {name}: tests/render/render.yml renders it with throwaway keys" in samples.stdout
              and f"ok   {name}: its Flux wiring builds against" in samples.stdout,
              f"the samples' check renders {name} and builds its Flux wiring")
    check(re.search(r"ok   tests/render/validate\.py --env-only on .*examples with libvirt-sample's render: "
                    r"[1-9][0-9]{2,} checks passed", samples.stdout) is not None
          and "ok   tests/render/snapshot.py --env-only: every clusters/<env> builds as its stored hash" in samples.stdout,
          "the samples' check runs validate.py --env-only on their renders and compares their builds' hashes")
    check("== uniqueness across the registered repositories" in samples.stdout,
          "--all runs the uniqueness pass")

    check(outside.returncode == 0 and not failed_lines(outside),
          f"mainbus check --all passes on an environment repository outside this checkout ({a.name})"
          + ("" if outside.returncode == 0 else tail(outside)))
    check(re.search(r"ok   tests/render/validate\.py --env-only on .*mainbus-env-a with lvsample's render"
                    r": [1-9][0-9]{2,} checks passed", outside.stdout) is not None
          and "ok   hcsample: tests/render/render.yml renders it with throwaway keys" in outside.stdout
          and "ok   awssample: tests/render/render.yml renders it with throwaway keys" in outside.stdout
          and "ok   awssample: its Flux wiring builds against" in outside.stdout
          and "ok   tests/render/snapshot.py --env-only: every clusters/<env> builds" in outside.stdout,
          "outside the checkout too it renders the three, validates them and builds clusters/<env>"
          + ("" if outside.returncode == 0 else tail(outside)))

    fails = failed_lines(dup)
    dup_ok = (dup.returncode == 1 and len(fails) == 1 and "share the domain hcsample.mainbus.test" in fails[0]
              and "Environments hcother and hcsample" in fails[0])
    check(dup_ok, "a duplicate domain in another registered repository fails --all, and only it"
          + ("" if dup_ok else tail(dup)))
    check(not re.search(r"share the (network range|service|pod|peer)", dup.stdout),
          "the same service, pod and VPN peer ranges in two repositories are no problem (ADR-0040, decision 3)")
    check("skip hcother: not rendered: no provider.yml yet" in dup.stdout
          and re.search(r"ok   tests/render/validate\.py --env-only on .*mainbus-env-b, no render", dup.stdout),
          "an hcloud environment without provider.yml is checked by its files, validate.py with no libvirt render")
    return a, b


def judgements(tmp, a):
    mc = load("mainbus_check", ROOT / "scripts/mainbus_check.py")

    # SOPS: fake metadata, values that look encrypted or not.
    repo = tmp / "sops"
    (repo / "clusters/acme/secrets/x").mkdir(parents=True)
    (repo / "environments/acme/secrets").mkdir(parents=True)
    cluster_key, operator_key = "age1" + "c" * 58, "age1yubikey1" + "o" * 50

    def rules(token_keys, regex=None):
        token = {"path_regex": r"^environments/acme/secrets/hcloud\.sops\.yaml$", "age": token_keys}
        if regex:
            token["encrypted_regex"] = regex
        (repo / ".sops.yaml").write_text(yaml.safe_dump({"creation_rules": [
            {"path_regex": r"^clusters/acme/.*\.sops\.yaml$", "encrypted_regex": "^(data|stringData)$",
             "age": cluster_key}, token]}))

    def secret(path, recipients, value="ENC[AES256_GCM,data:x,iv:y,tag:z,type:str]", regex="^(data|stringData)$"):
        meta = {"age": [{"recipient": r, "enc": "x"} for r in recipients], "mac": "ENC[x]",
                "lastmodified": "2026-11-17T00:00:00Z", "version": "3.13.3"}
        if regex:
            meta["encrypted_regex"] = regex
        body = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "s"}, "stringData": {"k": value}}
        if not regex:
            body = {"token": value}
        path.write_text(yaml.safe_dump({**body, "sops": meta}))

    rules(operator_key)
    secret(repo / "clusters/acme/secrets/x/s.sops.yaml", [cluster_key])
    secret(repo / "environments/acme/secrets/hcloud.sops.yaml", [operator_key], regex=None)
    p, n = mc.sops_problems(repo, "acme", "hcloud")
    check(not p and n == 2, f"SOPS: files encrypted to their rules' recipients, the token to the operator only {p}")
    secret(repo / "clusters/acme/secrets/x/s.sops.yaml", [cluster_key], value="hunter2")
    p, _ = mc.sops_problems(repo, "acme", "hcloud")
    check(any("in clear" in x for x in p), f"SOPS: a value in clear is found {p}")
    secret(repo / "clusters/acme/secrets/x/s.sops.yaml", [operator_key])
    p, _ = mc.sops_problems(repo, "acme", "hcloud")
    check(any("mainbus secret-updatekeys" in x for x in p), f"SOPS: recipients other than the rule's are found {p}")
    secret(repo / "clusters/acme/secrets/x/s.sops.yaml", [cluster_key])
    (repo / "clusters/acme/secrets/x/plain.sops.yaml").write_text("apiVersion: v1\nkind: Secret\nstringData: {k: v}\n")
    p, _ = mc.sops_problems(repo, "acme", "hcloud")
    check(any("not encrypted by sops" in x for x in p), f"SOPS: a .sops.yaml file without metadata is found {p}")
    (repo / "clusters/acme/secrets/x/plain.sops.yaml").unlink()
    rules(f"{operator_key},{cluster_key}")
    secret(repo / "environments/acme/secrets/hcloud.sops.yaml", [operator_key, cluster_key], regex=None)
    p, _ = mc.sops_problems(repo, "acme", "hcloud")
    check(any("must never decrypt the Hetzner Cloud tokens" in x for x in p),
          f"SOPS: the token rule with the environment's key is refused (operator-only) {p}")
    rules(operator_key, regex="^token$")
    p, _ = mc.sops_problems(repo, "acme", "hcloud")
    check(any("every value of the token file is encrypted" in x for x in p),
          f"SOPS: the token rule encrypts every value (no encrypted_regex) {p}")
    (repo / ".sops.yaml").write_text(yaml.safe_dump({"creation_rules": [
        {"path_regex": r"^clusters/acme/.*\.sops\.yaml$", "encrypted_regex": "^(data|stringData)$",
         "age": cluster_key}]}))
    p, _ = mc.sops_problems(repo, "acme", "hcloud")
    check(any("has no rule for environments/acme/secrets/hcloud.sops.yaml" in x for x in p),
          f"SOPS: an hcloud environment without the token rule is found {p}")

    # The AWS access keys (ADR-0046): the same rule, operator-only, for
    # environments/<env>/secrets/aws.sops.yaml.
    for f in (repo / "environments/acme/secrets").glob("*.sops.yaml"):
        f.unlink()

    def aws_rules(key_recipients, regex=None, first=None):
        rule = {"path_regex": r"^environments/acme/secrets/aws\.sops\.yaml$", "age": key_recipients}
        if regex:
            rule["encrypted_regex"] = regex
        (repo / ".sops.yaml").write_text(yaml.safe_dump({"creation_rules": [
            *([first] if first else []),
            {"path_regex": r"^clusters/acme/.*\.sops\.yaml$", "encrypted_regex": "^(data|stringData)$",
             "age": cluster_key}, rule]}))

    aws_rules(operator_key)
    secret(repo / "environments/acme/secrets/aws.sops.yaml", [operator_key], regex=None)
    p, n = mc.sops_problems(repo, "acme", "aws")
    check(not p and n == 2, f"SOPS: on aws the keys file encrypted to the operator only passes {p}")
    aws_rules("PLACEHOLDER_OPERATOR_RECIPIENT_acme")
    (repo / "environments/acme/secrets/aws.sops.yaml").unlink()
    p, n = mc.sops_problems(repo, "acme", "aws")
    check(not p and n == 1, f"SOPS: on aws the operator placeholder passes until the keys are set {p}")
    aws_rules(f"{operator_key},{cluster_key}")
    secret(repo / "environments/acme/secrets/aws.sops.yaml", [operator_key, cluster_key], regex=None)
    p, _ = mc.sops_problems(repo, "acme", "aws")
    check(any("must never decrypt the AWS access keys (ADR-0046)" in x and "mainbus aws-operator-recipients" in x
              for x in p), f"SOPS: the AWS key rule with the environment's key is refused (operator-only) {p}")
    aws_rules("PLACEHOLDER_AGE_RECIPIENT_acme")
    p, _ = mc.sops_problems(repo, "acme", "aws")
    check(any("names an environment's key" in x for x in p),
          f"SOPS: the AWS key rule naming the environment's placeholder is refused {p}")
    (repo / "environments/acme/secrets/aws.sops.yaml").unlink()
    aws_rules(operator_key, regex="^cluster_write$")
    p, _ = mc.sops_problems(repo, "acme", "aws")
    check(any("every value of the key file is encrypted" in x for x in p),
          f"SOPS: the AWS key rule encrypts every value (no encrypted_regex) {p}")
    aws_rules(operator_key, first={"path_regex": r"^environments/acme/secrets/.*$", "age": cluster_key})
    p, _ = mc.sops_problems(repo, "acme", "aws")
    check(any("names an environment's key" in x for x in p),
          f"SOPS: a broader rule first, with the environment's key, catches the AWS keys file and is refused {p}")
    (repo / ".sops.yaml").write_text(yaml.safe_dump({"creation_rules": [
        {"path_regex": r"^clusters/acme/.*\.sops\.yaml$", "encrypted_regex": "^(data|stringData)$",
         "age": cluster_key}]}))
    p, _ = mc.sops_problems(repo, "acme", "aws")
    check(any("has no rule for environments/acme/secrets/aws.sops.yaml" in x
              and "^environments/acme/secrets/aws\\.sops\\.yaml$" in x for x in p),
          f"SOPS: an aws environment without the key rule is found, the rule to add named {p}")
    p, _ = mc.sops_problems(repo, "acme", "libvirt")
    check(p == [], f"SOPS: a libvirt environment needs neither provider rule {p}")
    check([mc.provider_of(x) for x in ({"libvirt": {}}, {"hcloud": {}}, {"aws": {}})] == ["libvirt", "hcloud", "aws"],
          "the provider of each section: libvirt, hcloud, aws")

    # The key-material ignores.
    check(mc.ignore_problems(a, ["lvsample", "hcsample", "awssample"]) == [],
          "the template's .gitignore ignores every key path")
    keys = tmp / "keys"
    (keys / "environments/acme/.secrets").mkdir(parents=True)
    (keys / ".gitignore").write_text("*.key\n")
    p = mc.ignore_problems(keys, ["acme"])
    check(any("environments/acme/.secrets/kubeconfig" in x for x in p),
          f"a .gitignore without environments/*/.secrets/ is found {p}")
    shutil.copy2(EXAMPLES / ".gitignore", keys / ".gitignore")
    subprocess.run(["git", "init", "-q", str(keys)], check=True)
    (keys / "notes.txt").write_text("-----BEGIN " + "OPENSSH PRIVATE KEY-----\nAAAA\n")
    (keys / "environments/acme/.secrets/age.key").write_text("never read\n")
    p = mc.ignore_problems(keys, ["acme"])
    check(len(p) == 1 and "hold a private key" in p[0] and "notes.txt" in p[0],
          f"a file git would commit holding a private key is found, the ignored .secrets/ not read {p}")
    # age secret keys, the classic X25519 one and the post-quantum hybrid
    # one that age-keygen 1.4.0 makes by default (AGE-SECRET-KEY-PQ-1...,
    # 58 Bech32 characters after the 1). Split, so this file holds none.
    (keys / "notes.txt").unlink()
    bech32 = "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L" * 2
    (keys / "classic.txt").write_text("AGE-SECRET-KEY-" + "1" + bech32[:58] + "\n")
    (keys / "pq.txt").write_text("# public key: age1pq1...\n" + "AGE-SECRET-KEY-" + "PQ-1" + bech32[:58] + "\n")
    (keys / "plugin.txt").write_text("AGE-PLUGIN-HWKEY-1" + bech32[:52] + "\n")
    p = mc.ignore_problems(keys, ["acme"])
    check(len(p) == 1 and "classic.txt" in p[0] and "pq.txt" in p[0] and "plugin.txt" not in p[0],
          f"files holding a classic or a post-quantum age secret key are found, a plugin identity is not {p}")
    for f in ("classic.txt", "pq.txt", "plugin.txt"):
        (keys / f).unlink()
    subprocess.run(["git", "-C", str(keys), "add", "-f", "environments/acme/.secrets/age.key"], check=True)
    p = mc.ignore_problems(keys, ["acme"])
    check(any("under .secrets/" in x for x in p), f"a tracked file under .secrets/ is found {p}")
    # The operator's global git config ignores every key path: the
    # repository's missing .gitignore is still found.
    bare = tmp / "no-gitignore"
    (bare / "environments/acme").mkdir(parents=True)
    (tmp / "global-ignore").write_text("environments/*/.secrets/\nid_*\nage.key\nrke2-token\n*.key\ncredentials.md\n"
                                       "wg-*.conf\n")
    (tmp / "global-gitconfig").write_text(f"[core]\n\texcludesFile = {tmp / 'global-ignore'}\n")
    saved = os.environ.get("GIT_CONFIG_GLOBAL")
    os.environ["GIT_CONFIG_GLOBAL"] = str(tmp / "global-gitconfig")
    try:
        subprocess.run(["git", "init", "-q", str(tmp / "probe")], check=True)
        masked = subprocess.run(["git", "-C", str(tmp / "probe"), "check-ignore", "-q", "--no-index",
                                 "environments/acme/.secrets/kubeconfig"], check=False).returncode == 0
        p = mc.ignore_problems(bare, ["acme"])
    finally:
        if saved is None:
            os.environ.pop("GIT_CONFIG_GLOBAL")
        else:
            os.environ["GIT_CONFIG_GLOBAL"] = saved
    check(masked and len(p) == 1 and p[0].startswith("no .gitignore") and "environments/acme/.secrets/kubeconfig" in p[0],
          f"a global core.excludesFile does not hide a repository without .gitignore (git honours it: {masked}) {p}")

    # The stage rules, as mainbus up judges them.
    e = yaml.safe_load((a / "environments/lvsample/inventory/environment.yml").read_text())["all"]["vars"]["mainbus_env"]
    check(mc.stage_problems("lvsample", e) == [], "the stage rules pass the sample (lab on a branch)")
    e_pre = {**e, "stage": "pre"}
    check(any("a pre environment runs its release's tag" in x for x in mc.stage_problems("lvsample", e_pre)),
          "the stage rules refuse a pre environment on a branch")

    code_ref(tmp, mc)

    # Uniqueness on one libvirt: the node range is compared there, never
    # the cluster ranges.
    lv = yaml.safe_load((a / "environments/lvsample/inventory/environment.yml").read_text())
    twin = yaml.safe_load(yaml.safe_dump(lv))
    te = twin["all"]["vars"]["mainbus_env"]
    te.update(domain="twin.mainbus.test")
    p = mc.FILTERS.mainbus_cross_env_problems({"lvsample": lv, "twin": twin}, "twin")
    what = {x.split(" share the ")[1].split(" ")[0] for x in p}
    check({"network", "bridge", "pool", "MAC"} <= what and not any("service" in x or "pod" in x for x in p),
          f"on one libvirt a copy shares the network, bridge, node range, pools and MACs ({sorted(what)})")
    te["libvirt"]["uri"] = "qemu+ssh://elsewhere/system"
    p = mc.FILTERS.mainbus_cross_env_problems({"lvsample": lv, "twin": twin}, "twin")
    check(not any("network range" in x for x in p), f"on another libvirt the node range may repeat {p}")

    # A name in two registered repositories.
    c = tmp / "mainbus-env-c"
    shutil.copytree(a / "environments/lvsample", c / "environments/lvsample")
    reg = mc.LOC.Registry([str(a), str(c)], "test")
    rep = mc.Report()
    with contextlib.redirect_stdout(io.StringIO()):
        mc.uniqueness(reg, [(str(c), "lvsample")], rep)
    check(any("two repositories" in x and "lvsample" in x for x in rep.failed),
          f"the uniqueness pass finds a name in two repositories {rep.failed[:1]}")

    # The registered repository named through a symlink (--repo) is the
    # same one, not a second.
    link = tmp / "link-to-a"
    link.symlink_to(a)
    refusals, _ = mc.LOC.Registry([str(a)], "test").problems("lvsample", str(link))
    check(refusals == [], f"a registered repository named through a symlink is not another repository {refusals}")
    refusals, _ = mc.LOC.Registry([str(link)], "test").problems("lvsample", str(a))
    check(refusals == [], f"nor is the repository registered through a symlink {refusals}")

    # A registered repository that does not exist: said by --repo with
    # --unique (the uniqueness pass leaves it out), not refused.
    gone = tmp / "mainbus-env-gone"
    r = mainbus_check("--repo", a, "--unique", repos=[a, gone])
    warned = r.returncode == 0 and re.search(r"WARN registered repositories missing, their environments not "
                                             r"compared: .*mainbus-env-gone", r.stdout) is not None
    check(warned, "a missing registered repository is a warning of --repo with --unique" + ("" if warned else tail(r)))

    # mainbus up's preflight on the registry (mainbus_registry_judgement): a
    # relative entry is a problem, not an exception in the templating; a
    # missing repository a warning.
    saved = os.environ.get("MAINBUS_REPOS")
    os.environ["MAINBUS_REPOS"] = f"relative/mainbus-env-x:{a}"
    try:
        j = mc.FILTERS.mainbus_registry_judgement(None)
        docs = mc.FILTERS.mainbus_registry_env_docs(a / "environments", None)
    finally:
        if saved is None:
            os.environ.pop("MAINBUS_REPOS")
        else:
            os.environ["MAINBUS_REPOS"] = saved
    check(len(j["problems"]) == 1 and "'relative/mainbus-env-x' is not an absolute path" in j["problems"][0]
          and j["warnings"] == [] and {"lvsample", "hcsample"} <= set(docs),
          f"a relative registry entry is the preflight's problem, the uniqueness pass still reads its own {j}")
    j = mc.FILTERS.mainbus_registry_judgement([str(a), str(gone)])
    check(j["problems"] == [] and len(j["warnings"]) == 1 and str(gone) in j["warnings"][0],
          f"a missing registered repository is the preflight's warning {j}")
    check(mc.FILTERS.mainbus_registry_judgement([str(a)]) == {"problems": [], "warnings": []},
          "a registry of existing repositories is neither")

    # The arguments.
    r = mainbus_check("--repo", a, "nosuch", repos=[])
    check(r.returncode == 2 and "has no environment nosuch" in r.stderr, f"an unknown environment is refused {r.stderr}")
    r = mainbus_check("--repo", a, "--all", "lvsample", repos=[])
    check(r.returncode == 2 and "exclude each other" in r.stderr, f"ENV with --all is refused {r.stderr[-200:]}")
    r = mainbus_check(repos=[])
    check(r.returncode == 2 and "needs an environment" in r.stderr, f"no environment is refused {r.stderr[-200:]}")


def code_ref(tmp, mc):
    """The warning when the code checkout is not code.ref as Flux reads it:
    a clone of a fake origin (a bare repository), nothing fetched by the
    check."""
    genv = env(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    origin, code = tmp / "code-origin.git", tmp / "code"

    def g(*args, where=code):
        return subprocess.run(["git", "-C", str(where), *args], env=genv, capture_output=True, text=True,
                              check=True).stdout.strip()

    def commit(msg):
        g("commit", "-q", "--no-verify", "--no-gpg-sign", "-m", msg)
        return g("rev-parse", "HEAD")

    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], env=genv, check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(code)], env=genv, check=True, capture_output=True)
    g("switch", "-q", "-c", "master")
    for f in ("ansible/site.yml", "platform/x.yaml", "scripts/run.sh", "notes/today.md"):
        (code / f).parent.mkdir(parents=True, exist_ok=True)
        (code / f).write_text("one\n")
    g("add", "-A")
    first = commit("one")
    g("push", "-q", "origin", "master")
    lab = {"stage": "lab", "code": {"ref": "refs/heads/master"}}

    def warns(e=lab):
        return mc.code_ref_warnings(e, where=code)

    w = warns()
    check(w == [], f"code.ref: a checkout at origin's branch, nothing uncommitted, is no warning {w}")
    check(mc.code_ref_warnings({"stage": "lab"}, where=code) == [], "code.ref: an environment without a code section (refused by the stage rules): no warning")

    (code / "ansible/site.yml").write_text("two\n")
    g("add", "-A")
    second = commit("two")
    w = warns()
    check(len(w) == 1 and f"at {second[:12]}" in w[0] and f"at {first[:12]} on origin (refs/remotes/origin/master"
          in w[0] and "1 commit(s) ahead of origin's, not pushed" in w[0],
          f"code.ref: the local branch ahead of origin's (unpushed commits) is a warning, compared with origin {w}")
    g("push", "-q", "origin", "master")
    check(warns() == [], "code.ref: once pushed (origin's ref updated by the push) no warning")

    # origin moved on: refs/remotes/origin/master is what was last fetched.
    other = tmp / "code-other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], env=genv, check=True, capture_output=True)
    (other / "platform/x.yaml").write_text("three\n")
    g("commit", "-q", "--no-verify", "--no-gpg-sign", "-am", "three", where=other)
    g("push", "-q", "origin", "master", where=other)
    check(warns() == [], "code.ref: nothing is fetched, origin's branch is the one last fetched")
    g("fetch", "-q", "origin")
    w = warns()
    check(len(w) == 1 and f"at {second[:12]}, code.ref refs/heads/master at" in w[0]
          and "1 commit(s) behind origin's" in w[0] and "ahead" not in w[0],
          f"code.ref: once fetched, a checkout behind origin's branch is a warning {w}")
    g("merge", "-q", "--ff-only", "origin/master")

    g("branch", "feature")
    w = warns({"stage": "lab", "code": {"ref": "refs/heads/feature"}})
    check(len(w) == 1 and "has no refs/remotes/origin/feature" in w[0] and "git fetch origin" in w[0],
          f"code.ref: a branch origin has not (as last fetched) is said, the local branch not taken for it {w}")

    (code / "ansible/site.yml").write_text("dirty\n")
    (code / "scripts/run.sh").write_text("staged\n")
    g("add", "scripts/run.sh")
    (code / "ansible/untracked.yml").write_text("x\n")
    (code / "notes/today.md").write_text("not code\n")
    w = warns()
    check(len(w) == 1 and "uncommitted changes" in w[0] and "ansible/site.yml" in w[0] and "scripts/run.sh" in w[0]
          and "untracked" not in w[0] and "notes/today.md" not in w[0],
          f"code.ref: uncommitted changes to tracked code files, staged or not, are a warning; untracked files and "
          f"files outside the code are not {w}")
    g("checkout", "-q", "HEAD", "--", "ansible/site.yml", "scripts/run.sh")
    (code / "ansible/untracked.yml").unlink()
    g("checkout", "-q", "--", "notes/today.md")
    check(warns() == [], "code.ref: a clean checkout again no warning")

    # A tag: the commit of an annotated tag (peeled), not the tag object.
    tagged = g("rev-parse", "HEAD")
    g("tag", "-a", "-m", "r", "v1.2.3")
    pre = {"stage": "pre", "release": "v1.2.3", "code": {"ref": "refs/tags/v1.2.3"}}
    w = warns(pre)
    check(w == [], f"code.ref: a checkout at an annotated tag's commit is no warning {w}")
    (code / "ansible/site.yml").write_text("four\n")
    g("add", "-A")
    commit("four")
    w = warns(pre)
    check(len(w) == 1 and f"code.ref refs/tags/v1.2.3 at {tagged[:12]}" in w[0],
          f"code.ref: a checkout past the tag is compared with the tag's commit {w}")
    w = warns({"stage": "pre", "release": "v1.2.3", "code": {"ref": "refs/tags/v9.9.9"}})
    check(len(w) == 1 and "is not in this checkout" in w[0], f"code.ref: a tag not in the checkout is said {w}")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mainbus-check-test-"))
    try:
        a, _ = runs(tmp)
        judgements(tmp, a)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
