"""Offline tests of mainbus hcloud-operator-recipients, hcloud-token-set,
hcloud-smoke and hcloud-sweep (https://docs.hardstaq.com/mainbus/hcloud.html). Part of mainbus test.

Never calls the real Hetzner API and never runs real ssh: every case runs
in a throwaway copy of the repository (bin/mainbus, the playbook and its
role, the shared inventory) that is also the environment's data root, with
the hcloud sample as the environment hsample (examples/, tests/README.md
"The samples": a sample's own name is refused by every live verb) in hel1,
where the stub prices a Primary IPv4, and examples/.sops.yaml's rules for
it, the token rule on its placeholder), with throwaway age
keys (one as the operator's identity, one as the environment's key), the
stub API (tests/hcloud_stub/server.py, on 127.0.0.1), a stub ssh, a stub
uv that runs this virtualenv's tools, and its own lock directory and
XDG_RUNTIME_DIR.
The commands run through this checkout's bin/mainbus.

Needs the pinned sops and age-keygen in ~/.cache/mainbus/bin/<release> (mainbus tools);
without them the sops cases are skipped, and said so.

Every case checks that the token never shows: not in the output, the
Ansible log, the stub uv's argument log, the stub ssh's log, the request
bodies the stub saw, nor in clear in any file of the throwaway repository.
"""

import json
import os
import random
import re
import shutil
import string
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/bin"))
import under_test  # noqa: E402

# The one stub Hetzner API of the tests (tests/hcloud_stub/README.md).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hcloud_stub"))
sys.path.insert(0, str(ROOT / "ansible/library"))
from server import Stub, fingerprint  # noqa: E402
from mainbus_hcloud_api import call  # noqa: E402

# The pinned tools of the newest release, which mainbus test exports as
# MAINBUS_BIN (scripts/tools-bin.sh, also when run by hand).
BIN = Path(os.environ.get("MAINBUS_BIN") or subprocess.run(
    [str(ROOT / "scripts/tools-bin.sh")], capture_output=True, text=True).stdout.strip() or "/nonexistent")
SOPS, AGE_KEYGEN = BIN / "sops", BIN / "age-keygen"
VENV_BIN = Path(sys.executable).parent
# The hcloud sample, under a name a live verb takes (scripts/mainbus_locate.py
# refuses an example's), in the scratch repository.
SAMPLE = "hcloud-sample"
SAMPLE_DIR = ROOT / "examples/environments/hcloud-sample"
SAMPLE_SOPS = ROOT / "examples/.sops.yaml"
ENV = "hsample"
TOKEN_FILE = f"environments/{ENV}/secrets/hcloud.sops.yaml"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def new_token():
    return "".join(random.SystemRandom().choice(string.ascii_letters + string.digits) for _ in range(64))


STUB_UV = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$STUB_UV_LOG"
[[ "$1" == run ]] || exit 1
shift
while [[ "$1" == --* ]]; do
  case "$1" in --project|--extra) shift ;; esac
  shift
done
exec "$STUB_VENV_BIN/$1" "${@:2}"
"""

# Logs its arguments; "true" (the wait) succeeds unless STUB_SSH_FAIL; any
# other command prints what a server would.
STUB_SSH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$STUB_SSH_LOG"
[[ -z ${STUB_SSH_FAIL:-} ]] || { echo "ssh: connect to host: Connection refused" >&2; exit 255; }
[[ "${@: -1}" == true ]] && exit 0
echo "Linux 6.8.0-49-generic x86_64"
echo "eth0             UP             203.0.113.7/32"
echo "enp7s0           UP             10.0.1.2/32"
"""


def write_exe(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def cli_args(target, env_name, args):
    """`target -e env --flag value` from the VAR=value words the tests give,
    as make's forwards turned them into mainbus's flags: VAR=yes is --var,
    any other value --var value, ENV the environment."""
    words, env_name = [], env_name
    for a in args:
        var, _, val = a.partition("=")
        if var == "ENV":
            env_name = val
        elif val == "yes" and var in ("FORCE",):
            words.append("--" + var.lower().replace("_", "-"))
        else:
            words += ["--" + var.lower().replace("_", "-"), val]
    return [target, "-e", env_name, *words]


class Scratch:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="mainbus-hcloud-test-"))
        self.repo = self.dir / "repo"
        self.run_dir = self.dir / "run"
        self.run_dir.mkdir(mode=0o700)
        self.lock_dir = self.dir / "lock"
        self.lock_dir.mkdir()
        self.identities = self.dir / "operator-identities.txt"
        self.uv_log, self.ssh_log = self.dir / "uv.log", self.dir / "ssh.log"
        write_exe(self.dir / "path/uv", STUB_UV)
        write_exe(self.dir / "stub-ssh", STUB_SSH)
        self.repo.mkdir()
        under_test.install(self.repo)
        for rel in ("scripts/mainbus_locate.py", "scripts/tools-bin.sh", "ansible.cfg",
                    "ansible/inventory", "ansible/playbooks/hcloud-smoke.yml",
                    "ansible/roles/hcloud_smoke", "ansible/library"):
            src, dst = ROOT / rel, self.repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            (shutil.copytree if src.is_dir() else shutil.copy2)(src, dst)
        # The hcloud sample as hsample, in hel1 (backups in Germany).
        inventory = self.repo / f"environments/{ENV}/inventory"
        shutil.copytree(SAMPLE_DIR / "inventory", inventory)
        text = (inventory / "environment.yml").read_text()
        for a, b in (("location: nbg1", "location: hel1"), ("backup_location: hel1", "backup_location: fsn1")):
            assert a in text, a
            text = text.replace(a, b)
        (inventory / "environment.yml").write_text(text)
        # The samples' rules, named for hsample, the token rule on its placeholder.
        (self.repo / ".sops.yaml").write_text(SAMPLE_SOPS.read_text().replace(SAMPLE, ENV))
        self.set_rule(f"PLACEHOLDER_OPERATOR_RECIPIENT_{ENV}")
        self.operator = self.keygen(self.identities)
        self.env_key = self.keygen(self.repo / f"environments/{ENV}/.secrets/age.key")

    def keygen(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([str(AGE_KEYGEN), "-o", str(path)], check=True, capture_output=True)
        return subprocess.run([str(AGE_KEYGEN), "-y", str(path)], check=True, capture_output=True,
                              text=True).stdout.strip()

    def rules(self):
        return yaml.safe_load((self.repo / ".sops.yaml").read_text())["creation_rules"]

    def rule(self, path):
        """The rule sops takes for path: the first whose path_regex matches."""
        return next(r for r in self.rules() if re.search(r.get("path_regex", "^$"), path))

    def set_rule(self, recipients):
        text = (self.repo / ".sops.yaml").read_text()
        (self.repo / ".sops.yaml").write_text(text.replace(self.rule(TOKEN_FILE)["age"], recipients))

    def env(self, **extra):
        env = dict(os.environ, PATH=f"{self.dir / 'path'}:{os.environ['PATH']}", STUB_UV_LOG=str(self.uv_log),
                   STUB_VENV_BIN=str(VENV_BIN), STUB_SSH_LOG=str(self.ssh_log), XDG_RUNTIME_DIR=str(self.run_dir),
                   # bin/mainbus's Ansible logs go under it: here, where the token search looks.
                   XDG_STATE_HOME=str(self.run_dir),
                   MAINBUS_LOCK_DIR=str(self.lock_dir), MAINBUS_KUBECTL="/bin/false",
                   OPERATOR_IDENTITIES=str(self.identities), SOPS=str(SOPS), ANSIBLE_NO_TARGET_SYSLOG="True",
                   # The throwaway repository is the registered one (scripts/mainbus_locate.py).
                   MAINBUS_REPOS=str(self.repo), **under_test.env())
        for k in ("MAKEFLAGS", "HCLOUD_TOKEN", "SOPS_AGE_KEY", "SOPS_AGE_KEY_FILE", "MAINBUS_LOCK_PID",
                  "MAINBUS_LOCK_ENV", "MAINBUS_ENV", "MAINBUS_ENV_DIR", "MAINBUS_SECRETS_DIR"):
            env.pop(k, None)
        env.update(extra)
        return env

    def make(self, target, *args, stdin="", **env):
        """This checkout's mainbus, from the throwaway repository, as make's
        forwards ran it: VAR=value words become its flags (cli_args)."""
        argv = cli_args(target, ENV, [f"OPERATOR_IDENTITIES={self.identities}", *args])
        return subprocess.run([str(ROOT / "bin/mainbus"), *argv], cwd=self.repo, input=stdin, capture_output=True,
                              text=True, env={**self.env(**env), "MAINBUS_BIN": str(BIN)}, check=False)

    def mainbus(self, verb, stub, *extra, **env):
        args = ["-e", f"hcloud_smoke_endpoint={stub.url}", "-e", f"hcloud_smoke_ssh={self.dir / 'stub-ssh'}",
                "-e", "hcloud_smoke_api_delay=0", "-e", "hcloud_smoke_poll_delay=0",
                "-e", "hcloud_smoke_ssh_delay=0", "-e", "hcloud_smoke_ssh_retries=2", *extra]
        return subprocess.run([str(self.repo / "bin/mainbus"), verb, ENV, *args], capture_output=True,
                              text=True, env=self.env(**env), check=False, timeout=600)

    def decrypt(self, key, identity):
        p = subprocess.run([str(SOPS), "decrypt", "--extract", json.dumps([key]), TOKEN_FILE],
                           capture_output=True, text=True, cwd=self.repo,
                           env={**self.env(), "SOPS_AGE_KEY_FILE": str(identity)}, check=False)
        return p.returncode, p.stdout

    def file_doc(self):
        return yaml.safe_load((self.repo / TOKEN_FILE).read_text())

    def leaks(self, token, *outputs):
        """Where the token shows: outputs, logs, request bodies, clear files."""
        found = [f"output {i}" for i, o in enumerate(outputs) if token in o]
        logs = [*self.run_dir.rglob("*.log"), self.uv_log, self.ssh_log]
        found += [str(p) for p in logs if p.is_file() and token in p.read_text(errors="replace")]
        found += [str(p) for p in self.repo.rglob("*") if p.is_file() and token.encode() in p.read_bytes()]
        return found

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def out(p):
    return p.stdout + p.stderr


def stub_leaks(stub, token):
    return [r for r in stub.log if token in json.dumps(r)]


def stored(s, *tokens):
    """The token rule names the operator, and the cluster token is stored."""
    s.set_rule(s.operator)
    for project, token in zip(("cluster", "backup"), tokens):
        p = s.make("hcloud-token-set", f"PROJECT={project}", stdin=token + "\n")
        if p.returncode != 0:
            raise RuntimeError(out(p))


def test_recipients():
    s = Scratch()
    try:
        p = s.make("hcloud-token-set", "PROJECT=cluster", stdin=new_token() + "\n")
        check(p.returncode != 0 and f"mainbus hcloud-operator-recipients -e {ENV}" in out(p)
              and not (s.repo / TOKEN_FILE).exists(),
              "token-set: refused while the rule holds the placeholder, nothing written")
        # A hardware key's identity stub and its comment line, as its age plugin writes them.
        hw_recipient = "age1yubikey1qwt50d05nh5vutpdzmlg5wn80xq5negm4uj9ghv0snvdd3yysf5yw3rhl3t"
        s.identities.write_text(s.identities.read_text() + f"#    Recipient: {hw_recipient}\nAGE-PLUGIN-HWKEY-1QQQ\n")
        others = [r for r in s.rules() if r != s.rule(TOKEN_FILE)]
        p = s.make("hcloud-operator-recipients")
        check(p.returncode == 0 and s.rule(TOKEN_FILE)["age"] == f"{s.operator},{hw_recipient}"
              and [r for r in s.rules() if r != s.rule(TOKEN_FILE)] == others
              and s.rule(f"clusters/{ENV}/secrets/x/y.sops.yaml")["age"] == f"PLACEHOLDER_AGE_RECIPIENT_{ENV}",
              "recipients: both identities' public lines written over the placeholder, the other rules kept")
        p = s.make("hcloud-operator-recipients")
        check(p.returncode != 0 and "--force" in out(p), "recipients: refused over recipients already set")
        env_key = s.repo / f"environments/{ENV}/.secrets/age.key"
        s.identities.write_text(env_key.read_text())
        p = s.make("hcloud-operator-recipients", "FORCE=yes")
        check(p.returncode != 0 and "environment's recipient" in out(p),
              "recipients: refuses the environment's own key as an operator recipient")
    finally:
        s.cleanup()


def test_token_set():
    s = Scratch()
    cluster, backup = new_token(), new_token()
    try:
        s.set_rule(f"{s.operator},{s.env_key}")
        p = s.make("hcloud-token-set", "PROJECT=cluster", stdin=cluster + "\n")
        check(p.returncode != 0 and "environment's recipient" in out(p) and not (s.repo / TOKEN_FILE).exists(),
              "token-set: refused when the rule also names the environment's key")
        s.set_rule(s.operator)
        for bad, why in ((cluster[:63], "63 characters"), (cluster[:63] + "-", "a dash"), ("", "nothing")):
            p = s.make("hcloud-token-set", "PROJECT=cluster", stdin=bad + "\n")
            check(p.returncode != 0 and not (s.repo / TOKEN_FILE).exists() and (not bad or bad not in out(p)),
                  f"token-set: a token of {why} refused, nothing written, not echoed")
        # An environment without an hcloud section takes no Hetzner token.
        (s.repo / "environments/vmlab/inventory").mkdir(parents=True)
        (s.repo / "environments/vmlab/inventory/environment.yml").write_text(
            "all:\n  vars:\n    mainbus_env:\n      libvirt:\n        uri: qemu:///system\n")
        p = s.make("hcloud-token-set", "ENV=vmlab", "PROJECT=cluster", stdin=cluster + "\n")
        check(p.returncode != 0 and "environment vmlab has no hcloud section" in out(p)
              and not (s.repo / "environments/vmlab/secrets").exists() and cluster not in out(p),
              "token-set: a libvirt environment refused, nothing written")
        p = s.make("hcloud-token-set", "PROJECT=dns", stdin=cluster + "\n")
        check(p.returncode != 0 and "--project must be one of cluster, backup" in out(p),
              "token-set: an unknown project refused")
        p1 = s.make("hcloud-token-set", "PROJECT=cluster", stdin=cluster + "\n")
        doc = s.file_doc()
        recipients = [a["recipient"] for a in doc["sops"]["age"]]
        check(p1.returncode == 0 and [k for k in doc if k != "sops"] == ["cluster_write"]
              and recipients == [s.operator] and doc["cluster_write"].startswith("ENC["),
              "token-set: cluster_write stored, encrypted to the operator's recipient only")
        check(s.decrypt("cluster_write", s.identities) == (0, cluster),
              "token-set: the operator's identity decrypts it to what was entered")
        check(s.decrypt("cluster_write", s.repo / f"environments/{ENV}/.secrets/age.key")[0] != 0,
              "token-set: the environment's age key cannot decrypt it")
        p2 = s.make("hcloud-token-set", "PROJECT=backup", stdin=backup + "\n")
        doc = s.file_doc()
        check(p2.returncode == 0 and sorted(k for k in doc if k != "sops") == ["backup_write", "cluster_write"]
              and s.decrypt("backup_write", s.identities) == (0, backup)
              and s.decrypt("cluster_write", s.identities) == (0, cluster),
              "token-set: the backup project's token added beside the cluster's, which is unchanged")
        p3 = s.make("hcloud-token-set", "PROJECT=cluster", stdin=backup + "\n")
        check(p3.returncode != 0 and "--force" in out(p3) and s.decrypt("cluster_write", s.identities) == (0, cluster),
              "token-set: an existing key is not replaced without --force")
        rotated = new_token()
        p4 = s.make("hcloud-token-set", "PROJECT=cluster", "FORCE=yes", stdin=rotated + "\n")
        check(p4.returncode == 0 and s.decrypt("cluster_write", s.identities) == (0, rotated),
              "token-set: FORCE=yes rotates it")
        p5 = s.make("hcloud-token-set", "PROJECT=backup", "KIND=failover", stdin=backup + "\n")
        check(p5.returncode != 0 and "failover for the cluster project only" in out(p5),
              "token-set: a failover token only for the cluster project")
        leaks = [w for t in (cluster, backup, rotated) for w in s.leaks(t, *(out(x) for x in (p1, p2, p3, p4, p5)))]
        check(not leaks, f"token-set: no token in any output or clear file {leaks or ''}")
    finally:
        s.cleanup()


def test_smoke():
    s = Scratch()
    token = new_token()
    stub = Stub(token).start()
    try:
        p = s.mainbus("hcloud-smoke", stub)
        check(p.returncode != 0 and f"mainbus hcloud-token-set -e {ENV} --project cluster" in out(p)
              and not stub.log, "smoke: a missing token file refused with how to store it, no API call")
        # Both projects' tokens in the file: bin/mainbus decrypts it once and
        # hands the playbook cluster_write only (the stub takes no other).
        backup = new_token()
        stored(s, token, backup)
        missing = Scratch()
        try:
            missing.set_rule(missing.operator)
            backup_only = missing.make("hcloud-token-set", "PROJECT=backup", stdin=new_token() + "\n")
            p = missing.mainbus("hcloud-smoke", stub)
            check(backup_only.returncode == 0 and p.returncode != 0 and "No Hetzner token cluster_write" in out(p)
                  and not stub.log, "smoke: a file without the cluster token refused, no API call")
        finally:
            missing.cleanup()

        # Ansible alone, without bin/mainbus's decrypt: the play stops first.
        p = subprocess.run([str(VENV_BIN / "ansible-playbook"), "-i", "ansible/inventory", "-i",
                            f"environments/{ENV}/inventory", "ansible/playbooks/hcloud-smoke.yml",
                            "-e", f"hcloud_smoke_endpoint={stub.url}"], capture_output=True, text=True,
                           cwd=s.repo, env=s.env(), check=False)
        check(p.returncode != 0 and "HCLOUD_TOKEN is empty" in out(p) and not stub.log,
              "smoke: the playbook without HCLOUD_TOKEN stops with a clear message, no API call")

        p = s.mainbus("hcloud-smoke", stub, "-vvv")
        text = out(p)
        methods = [f"{r['method']} {r['path'].removeprefix('/v1')}" for r in stub.log]
        created = [m for m in methods if m.startswith("POST")]
        check(p.returncode == 0 and created == ["POST /ssh_keys", "POST /networks", "POST /firewalls", "POST /servers"],
              f"smoke: creates SSH key, Network, Firewall and server ({created})")
        check(not stub.left("servers") and not stub.left("networks") and not stub.left("firewalls")
              and not stub.left("ssh_keys") and not stub.left("primary_ips"),
              f"smoke: nothing left in the project afterwards ({stub.left()})")
        bodies = [r["body"] for r in stub.log if r["method"] == "POST"]
        labels_ok = all(b.get("labels", {}).get("mainbus/env") == ENV and b["labels"].get("mainbus/smoke")
                        for b in bodies)
        server = next(b for b in bodies if "server_type" in b)
        check(labels_ok and server["server_type"] == "cx23" and server["location"] == "hel1"
              and server["image"] == "ubuntu-24.04" and server["public_net"] == {"enable_ipv4": True,
                                                                                  "enable_ipv6": False},
              "smoke: every object labelled mainbus/env and mainbus/smoke; cx23 in hel1 from environment.yml")
        check(any(r["method"] == "PUT" and r["path"].startswith("/v1/primary_ips/") and
                  r["body"]["labels"].get("mainbus/env") == ENV for r in stub.log),
              "smoke: the server's Primary IPv4 is labelled too")
        check("Cost estimate: 0.64 cents net" in text and "1 started hour(s) of cx23" in text
              and "Duration:" in text and "passed" in text,
              "smoke: prints the cost estimate in cents (cx23 0.0056 plus IPv4 0.0008, one hour) and the duration")
        check("enp7s0" in text and "uname -srm" in s.ssh_log.read_text(),
              "smoke: ran the command over ssh and shows its answer")
        check(all(r["auth_ok"] for r in stub.log), "smoke: every call carried the token")
        check("AnsiballZ_mainbus_hcloud_api.py" not in text and "<localhost> EXEC" in text,
              "smoke: modules are pipelined (-vvv shows no AnsiballZ file put on disk)")
        leaks = s.leaks(token, text) + stub_leaks(stub, token) + s.leaks(backup, text) + stub_leaks(stub, backup)
        check(not leaks, f"smoke: neither token is in any output (-vvv), log, argument or clear file {leaks or ''}")

        # The SSH key is already in the project (same fingerprint): reused and kept.
        stub.log.clear()
        pub = (s.repo / f"environments/{ENV}/.secrets/id_ed25519.pub").read_text().strip()
        mine = stub.seed("ssh_keys", "operator-key", {}, public_key=pub, fingerprint=fingerprint(pub))
        stub.log.clear()
        p = s.mainbus("hcloud-smoke", stub)
        check(p.returncode == 0 and not [r for r in stub.log if r["method"] == "POST" and r["path"].endswith("/ssh_keys")]
              and stub.left("ssh_keys") == [("ssh_keys", mine)],
              "smoke: an SSH key already in the project is used and kept, not uploaded or deleted")
        stub.objects["ssh_keys"].clear()

        # A failure in the middle: the Firewall create fails; what was made is deleted.
        stub.log.clear()
        stub.fail["POST /firewalls"] = (422, "invalid_input")
        p = s.mainbus("hcloud-smoke", stub)
        deleted = [r["path"] for r in stub.log if r["method"] == "DELETE"]
        check(p.returncode != 0 and "Smoke test failed" in out(p) and "invalid_input" in out(p)
              and any("/networks/" in d for d in deleted) and any("/ssh_keys/" in d for d in deleted)
              and not stub.left("networks") and not stub.left("ssh_keys"),
              "smoke: the Firewall create fails; the Network and SSH key made before are deleted, the run fails")
        check("Cost estimate: 0 cents net, excluding VAT (no server was created)" in out(p),
              "smoke: no server, no cost")
        stub.fail.clear()

        # An answer that quotes the token back: the module registers it as a
        # secret (ansible-core 2.22 no longer censors no_log_values in what a
        # module returns), so it shows nowhere, -vvv included.
        stub.log.clear()
        stub.fail["POST /firewalls"] = (422, "invalid_input", f"token {token} refused")
        p = s.mainbus("hcloud-smoke", stub, "-vvv")
        leaks = s.leaks(token, out(p))
        check(p.returncode != 0 and "invalid_input" in out(p) and not leaks,
              f"smoke: an error that quotes the token fails the run and shows it nowhere {leaks or ''}")
        stub.fail.clear()

        # SSH never answers: the server and everything else are deleted all the same.
        stub.log.clear()
        p = s.mainbus("hcloud-smoke", stub, STUB_SSH_FAIL="1")
        check(p.returncode != 0 and "Wait for SSH" in out(p) and not stub.left()
              and any(r["method"] == "DELETE" and "/servers/" in r["path"] for r in stub.log),
              f"smoke: SSH fails, the server and the rest are deleted, the run fails ({stub.left()})")

        # A redirect is never followed: the token goes to the endpoint only.
        other = Stub(token).start()
        try:
            stub.log.clear()
            stub.redirect["GET /locations"] = f"{other.url}/locations"
            p = s.mainbus("hcloud-smoke", stub)
            check(p.returncode != 0 and "HTTP 302" in out(p) and not other.log
                  and not any(r["method"] == "POST" for r in stub.log),
                  "smoke: a 302 is a failure, not followed; the other host gets no request, nothing created")
        finally:
            other.stop()
            stub.redirect.clear()

        # A lost answer to the server's create: not posted again, the server
        # found by its labels and deleted, its started hour reported.
        stub.log.clear()
        stub.lose["POST /servers"] = 504
        p = s.mainbus("hcloud-smoke", stub)
        posts = [r for r in stub.log if r["method"] == "POST" and r["path"].endswith("/servers")]
        check(p.returncode != 0 and len(posts) == 1 and not stub.left()
              and "Cost estimate: 0.64 cents net" in out(p) and "1 started hour(s) of cx23" in out(p),
              f"smoke: a POST is not retried after a 5xx; the server it made is deleted and costed ({stub.left()})")
        stub.lose.clear()

        # Busy resources: the Primary IP's label answers 409 and the server's
        # delete 423 (its Action still running) once; both retried, all gone.
        stub.log.clear()
        stub.fail["PUT /primary_ips/*"] = (409, "conflict")
        stub.fail["DELETE /servers/*"] = (423, "locked")
        p = s.mainbus("hcloud-smoke", stub)
        calls = [f"{r['method']} {r['path'].removeprefix('/v1')}" for r in stub.log]
        first_get = next((i for i, c in enumerate(calls) if re.fullmatch(r"GET /servers/\d+", c)), len(calls))
        puts = [i for i, c in enumerate(calls) if c.startswith("PUT /primary_ips/")]
        check(p.returncode == 0 and not stub.left() and len(puts) == 2 and puts[0] > first_get
              and sum(c.startswith("DELETE /servers/") for c in calls) == 2,
              f"smoke: 409 on the Primary IP label (after the server runs) and 423 on the delete retried ({calls})")
        stub.fail.clear()

        # Pages: one object per page; the preferred type is on page two.
        stub.log.clear()
        stub.page_size = 1
        p = s.mainbus("hcloud-smoke", stub)
        server = next((r["body"] for r in stub.log if r["method"] == "POST" and r["path"].endswith("/servers")), {})
        check(p.returncode == 0 and server.get("server_type") == "cx23" and not stub.left()
              and any(r["query"].get("page") == "2" for r in stub.log),
              "smoke: lists are read to their last page (cx23 found on page two)")
        stub.page_size = None
        leaks = s.leaks(token, out(p)) + stub_leaks(stub, token)
        check(not leaks, f"smoke: the token is in no output of these runs {leaks or ''}")

        # The deletes fail: the run says so and how to sweep.
        stub.log.clear()
        stub.fail["DELETE /servers/*"] = (403, "forbidden")
        p = s.mainbus("hcloud-smoke", stub)
        check(p.returncode != 0 and f"mainbus hcloud-sweep -e {ENV}" in out(p) and stub.left("servers"),
              "smoke: a failed delete fails the run and names mainbus hcloud-sweep")
        stub.fail.clear()
        leaks = s.leaks(token, out(p)) + stub_leaks(stub, token)
        check(not leaks, f"smoke: the token is in no output of the failing runs {leaks or ''}")

        # The sweep deletes those leftovers, and nothing without both labels.
        foreign = [stub.seed("networks", f"mainbus-{ENV}-smoke-x", {}),
                   stub.seed("networks", "other-env", {"mainbus/env": "prod1", "mainbus/smoke": "1"}),
                   stub.seed("firewalls", "not-a-smoke", {"mainbus/env": ENV})]
        stub.log.clear()
        p = s.mainbus("hcloud-sweep", stub)
        left = [o for _, o in stub.left()]
        check(p.returncode == 0 and sorted(o["id"] for o in left) == sorted(o["id"] for o in foreign),
              f"sweep: deletes the leftovers, keeps the three objects without both labels ({left})")
        check(not any(r["method"] == "POST" for r in stub.log), "sweep: creates nothing")
        # An API that answers more than the selector asked: the label guard refuses.
        stub.ignore_selector = True
        stub.log.clear()
        p = s.mainbus("hcloud-sweep", stub)
        check(p.returncode == 0 and "REFUSED, not deleted" in out(p)
              and not any(r["method"] == "DELETE" for r in stub.log) and len(stub.left()) == 3,
              "sweep: objects the API returns without the labels are refused, never deleted")
        p = s.mainbus("hcloud-smoke", stub)
        check(p.returncode == 0 and len(stub.left()) == 3 and "REFUSED, not deleted" in out(p),
              "smoke: the same guard in its own deletes; only its run's objects go")
        stub.ignore_selector = False
        leaks = s.leaks(token, out(p)) + stub_leaks(stub, token)
        check(not leaks, f"sweep: the token is in no output {leaks or ''}")

        # A wrong token: the API says 401 and the run says so.
        s2 = Scratch()
        try:
            stored(s2, new_token())
            stub.log.clear()
            p = s2.mainbus("hcloud-smoke", stub)
            check(p.returncode != 0 and "HTTP 401" in out(p) and not any(r["method"] == "POST" for r in stub.log),
                  "smoke: a token the API refuses stops it before anything is created")
        finally:
            s2.cleanup()

        # A hand-edited token with a line break: refused before any call.
        s3 = Scratch()
        bad = new_token()[:30] + "\n" + new_token()[:33]
        try:
            s3.set_rule(s3.operator)
            (s3.repo / TOKEN_FILE).parent.mkdir(parents=True, exist_ok=True)
            enc = subprocess.run([str(SOPS), "--config", ".sops.yaml", "encrypt", "--filename-override", TOKEN_FILE,
                                  "--input-type", "json", "--output-type", "yaml", "/dev/stdin"],
                                 input=json.dumps({"cluster_write": bad}), capture_output=True, text=True,
                                 cwd=s3.repo, env=s3.env(), check=True)
            (s3.repo / TOKEN_FILE).write_text(enc.stdout)
            stub.log.clear()
            p = s3.mainbus("hcloud-smoke", stub)
            parts = bad.split("\n")
            check(p.returncode != 0 and "not 64 letters and digits" in out(p) and not stub.log
                  and not any(x in out(p) for x in parts),
                  "smoke: a stored token of the wrong shape refused before any API call, not shown")
        finally:
            s3.cleanup()
    finally:
        stub.stop()
        s.cleanup()

    # The module itself: a header value http.client refuses never shows.
    stub = Stub(new_token()).start()
    try:
        secret = new_token()[:20] + "\n" + new_token()[:20]
        status, doc, why = call(stub.url + "/locations", "GET", None, secret, timeout=5)
        check(status == -1 and why and not any(x in why for x in secret.split("\n")) and not stub.log,
              "module: a token with a line break gives a fixed error, without the token, and no request")
    finally:
        stub.stop()


def check_tokens(data_root, label):
    """In the data root data_root: the rule sops would use for every
    environment's token file (the first whose path_regex matches it) names
    no environment recipient (ADR-0038), and takes path_regex and age only;
    every committed token file is encrypted to no environment's recipient,
    and every hcloud environment's locations are allowed. Returns the
    environments with Hetzner tokens."""
    rules = yaml.safe_load((data_root / ".sops.yaml").read_text())["creation_rules"]
    env_recipients = {r.strip() for rule in rules if rule["path_regex"].startswith("^clusters/")
                      for r in str(rule.get("age", "")).split(",")}
    hcloud = {p.parent.parent.name: yaml.safe_load(p.read_text())["all"]["vars"]["mainbus_env"]["hcloud"]
              for p in data_root.glob("environments/*/inventory/environment.yml")
              if "hcloud" in (yaml.safe_load(p.read_text())["all"]["vars"]["mainbus_env"])}
    envs = sorted(set(hcloud) | {p.parent.parent.name for p in data_root.glob("environments/*/secrets/hcloud.sops.yaml")})
    for env in envs:
        path = f"environments/{env}/secrets/hcloud.sops.yaml"
        rule = next((r for r in rules if re.search(r.get("path_regex", "^$"), path)), None)
        recipients = {r.strip() for r in str((rule or {}).get("age", "")).split(",")}
        check(rule is not None and set(rule) == {"path_regex", "age"} and not recipients & env_recipients,
              f"{label}{path}: the first matching rule ({(rule or {}).get('path_regex')}) names operator "
              "recipients only, never an environment's, every value encrypted")
        # The operator's identities
        # (https://docs.hardstaq.com/mainbus/operator-secrets.html): hardware
        # recipients only, so no private key of the operator's exists in a
        # file. Two are kept, but one is allowed: replacing a hardware key
        # (https://docs.hardstaq.com/mainbus/hcloud.html) leaves one until
        # the new one is added, and that commit must not be blocked.
        # age1tag1 is the format newer versions of the age plugin print.
        check(recipients == {f"PLACEHOLDER_OPERATOR_RECIPIENT_{env}"}
              or (recipients and all(r.startswith(("age1yubikey1", "age1tag1")) for r in recipients)),
              f"{label}{path}: its rule names the placeholder, or hardware key recipients and nothing else "
              f"({len(recipients)} recipient(s))")
    for f in sorted(data_root.glob("environments/*/secrets/hcloud.sops.yaml")):
        doc = yaml.safe_load(f.read_text())
        found = {a["recipient"] for a in (doc.get("sops") or {}).get("age") or []}
        check(bool(found) and not found & env_recipients and all(
            str(v).startswith("ENC[") for k, v in doc.items() if k != "sops"),
              f"{label}{f.relative_to(data_root)}: encrypted, to no environment's recipient")
    for env, h in sorted(hcloud.items()):
        # With or without a release: its onboarding
        # (https://docs.hardstaq.com/mainbus/hcloud.html#the-first-mainbus-up)
        # adds one, and the platform's checks then cover it too.
        check(h["location"] in ("fsn1", "nbg1", "hel1") and h["backup_location"] in ("fsn1", "nbg1", "hel1")
              and (h["location"] == "hel1") != (h["backup_location"] == "hel1"),
              f"{label}environments/{env}: allowed locations, backups in the other country")
    return envs


def test_repository():
    """The ADR-0038 guard, in the samples (examples/, an environment
    repository's template). An environment repository's own is mainbus
    check's (tests/check)."""
    # The samples' data root: its .sops.yaml and every sample's environment.yml and token file.
    envs = check_tokens(SAMPLE_SOPS.parent, "examples/")
    check(SAMPLE in envs, f"sample environments with Hetzner tokens: {envs}")


def main():
    test_repository()
    if not (SOPS.is_file() and AGE_KEYGEN.is_file()):
        print(f"SKIP the sops cases: no pinned sops or age-keygen in {BIN} (mainbus tools)")
    else:
        test_recipients()
        test_token_set()
        test_smoke()
    if failures:
        print(f"\n{len(failures)} failed")
        sys.exit(1)
    print("\nall passed")


if __name__ == "__main__":
    main()
