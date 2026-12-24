"""Offline tests of the CLI's AWS wiring (ADR-0046, https://docs.hardstaq.com/mainbus/aws.html): the verbs'
keys, playbooks and refusals in the run frame (cli/src/run/aws.rs, verbs.rs,
playbook.rs), the commands aws-key-set, aws-operator-recipients,
aws-bootstrap and aws-smoke (cli/src/commands.rs, targets/mod.rs), and
scripts/aws-key.py with the real pinned sops. Part of mainbus test (suite
aws_cli).

Never calls AWS, never runs a real playbook: each case runs bin/mainbus (the
frame built from this checkout, tests/bin/under_test.py) in a throwaway
repository with an environment "acloud" that has an aws section, a stub uv
that runs this virtualenv's Python for the resolver and logs every
ansible-playbook call with the MAINBUS_AWS_* and AWS_* variables it got, a
stub sops that counts its calls and prints a dotenv decryption of fake keys,
and its own lock directory and XDG_RUNTIME_DIR. The keys are fixed fake
constants; every case checks that none shows in an output or an argument.

The aws-key.py cases need the pinned sops and age-keygen
(~/.cache/mainbus/bin/<release>, mainbus tools); without them they are
skipped, and said so.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/bin"))
import under_test  # noqa: E402

failures = []

ENV = "acloud"
KINDS = ("cluster_read", "cluster_write", "cluster_failover", "backup_write")
# Fake keys of the right shape (AKIA + 16, 40 of [A-Za-z0-9/+]), one per kind.
KEYS = {
    "cluster_read": ("AKIAREAD000000000001", "ReadReadReadReadReadReadReadReadRead/+01"),
    "cluster_write": ("AKIAWRITE00000000002", "WriteWriteWriteWriteWriteWriteWrite/+002"),
    "cluster_failover": ("AKIAFAIL000000000003", "FailFailFailFailFailFailFailFailFail/+03"),
    "backup_write": ("AKIABACKUP0000000004", "BackupBackupBackupBackupBackupBackup/+04"),
}
assert all(re.fullmatch(r"AKIA[A-Z0-9]{16}", i) and re.fullmatch(r"[A-Za-z0-9/+]{40}", s) for i, s in KEYS.values())


def variables(kind):
    k = kind.upper()
    return f"MAINBUS_AWS_{k}_ACCESS_KEY_ID", f"MAINBUS_AWS_{k}_SECRET_ACCESS_KEY"


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


AWS_ENVIRONMENT = """---
all:
  vars:
    mainbus_env:
      stage: lab
      aws:
        account_id: "123456789012"
        region: eu-central-1
        zone_id: euc1-az2
  children:
    hypervisor:
      hosts:
        localhost:
"""

LAB_ENVIRONMENT = """---
all:
  vars:
    mainbus_env:
      stage: lab
      libvirt:
        uri: qemu:///lab-test
        vm_prefix: lab-
"""

# `uv run [--flags] python ...` runs this virtualenv's Python (it has
# pyyaml): the resolver, the frame's provider and stage reads, aws-key.py.
# Every other call (ansible-playbook) is logged as one JSON line: its
# arguments, every AWS_* and MAINBUS_AWS_* variable it got with its value,
# and ANSIBLE_KEEP_REMOTE_FILES.
STUB_UV = r"""#!PYTHON
import json, os, sys
args = sys.argv[1:]
rest = args[1:] if args[:1] == ["run"] else args
i = 0
while i < len(rest) and rest[i].startswith("--"):
    i += 2 if rest[i] in ("--project", "--extra", "--group") else 1
if args[:1] == ["run"] and rest[i:i + 1] == ["python"]:
    os.execv(sys.executable, [sys.executable, *rest[i + 1:]])
env = {k: v for k, v in os.environ.items() if k.startswith(("AWS_", "MAINBUS_AWS_"))}
with open(os.environ["STUB_UV_LOG"], "a") as f:
    f.write(json.dumps({"args": " ".join(args), "env": env,
                        "keep": os.environ.get("ANSIBLE_KEEP_REMOTE_FILES")}) + "\n")
"""

# Logs SOPS_AGE_KEY_FILE, its arguments and the AWS_* names it got, one line
# per call; prints STUB_SOPS_DOTENV as a decryption to dotenv would.
STUB_SOPS = """#!/usr/bin/env bash
printf 'SOPS_AGE_KEY_FILE=%s %s|%s\\n' "${SOPS_AGE_KEY_FILE-}" "$*" "$(env | grep -oE '^(AWS|MAINBUS_AWS)_[A-Z_]*' | sort | tr '\\n' ' ')" >>"$STUB_SOPS_LOG"
if [[ -n ${STUB_SOPS_FAIL:-} ]]; then echo "Failed to get the data key required to decrypt the SOPS file." >&2; exit 128; fi
cat "$STUB_SOPS_DOTENV"
"""

# The playbooks the AWS verbs run (ADR-0046), and those every provider shares.
PLAYBOOKS = ("up.yml", "05-aws-reserve.yml", "07-aws-node-image.yml", "aws-down.yml", "aws-status.yml",
             "aws-drift.yml", "aws-failover.yml", "aws-smoke.yml", "50-maintain.yml", "drill.yml",
             "aws-bootstrap.yml")


def write_exe(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


class Scratch:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="mainbus-aws-cli-test-"))
        self.repo = self.dir / "repo"
        under_test.install(self.repo)
        for rel in ("scripts/mainbus_locate.py", "scripts/aws-key.py"):
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, self.repo / rel)
        self.playbooks = self.repo / "ansible/playbooks"
        self.playbooks.mkdir(parents=True)
        for name in PLAYBOOKS:
            (self.playbooks / name).write_text("---\n")
        self.environment(ENV, AWS_ENVIRONMENT)
        self.environment("lab", LAB_ENVIRONMENT)
        self.secrets = self.repo / f"environments/{ENV}/secrets"
        self.secrets.mkdir()
        self.key_file = self.secrets / "aws.sops.yaml"
        self.stub_dir = self.dir / "stub"
        write_exe(self.stub_dir / "uv", STUB_UV.replace("#!PYTHON", "#!" + sys.executable, 1))
        self.sops = self.dir / "sops"
        write_exe(self.sops, STUB_SOPS)
        self.identities = self.dir / "operator-identities.txt"
        self.identities.write_text("# Recipient: age1yubikey1qfake\nAGE-PLUGIN-HWKEY-1FAKE\n")
        self.run_dir = self.dir / "run"
        self.run_dir.mkdir(mode=0o700)
        self.log, self.sops_log, self.dotenv = self.dir / "uv.log", self.dir / "sops.log", self.dir / "aws.env"
        self.store(*KINDS)
        # mainbus deps' collections: up.yml imports the libvirt plays on aws too.
        self.collection = self.repo / ".collections/ansible_collections/community/libvirt"
        self.collection.mkdir(parents=True)

    def environment(self, name, body):
        inv = self.repo / f"environments/{name}/inventory"
        inv.mkdir(parents=True, exist_ok=True)
        (inv / "environment.yml").write_text(body)

    def store(self, *kinds, dotenv=None):
        """The key file holds these kinds; the stub sops decrypts them."""
        self.key_file.write_text("".join(f"{k}: ENC[AES256_GCM,data:x,type:str]\n" for k in kinds)
                                 + "sops:\n    version: 3.13.3\n")
        self.dotenv.write_text(dotenv if dotenv is not None
                               else "".join(f"{k}={KEYS[k][0]}:{KEYS[k][1]}\n" for k in kinds))

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("AWS_", "MAINBUS_AWS_", "MAINBUS_LOCK_", "ANSIBLE_"))
               and k not in ("MAINBUS_CODE_REF", "MAINBUS_FLUX_REF", "BREAK_LOCK", "MAINBUS_ENV", "MAINBUS_ENV_DIR",
                             "MAINBUS_DATA_ROOT", "MAINBUS_SECRETS_DIR", "MAINBUS_CODE_DIR", "MAINBUS_USE_PATH",
                             "OPERATOR_IDENTITIES", "SOPS", "SOPS_AGE_KEY", "SOPS_AGE_KEY_FILE", "MAKEFLAGS")}
        env.update(PATH=f"{self.stub_dir}:{os.environ['PATH']}", XDG_RUNTIME_DIR=str(self.run_dir),
                   MAINBUS_LOCK_DIR=str(self.run_dir), XDG_STATE_HOME=str(self.dir / "state"),
                   MAINBUS_KUBECTL="/bin/false", MAINBUS_REPOS=str(self.repo), HOME=str(self.dir / "home"),
                   STUB_UV_LOG=str(self.log), STUB_SOPS_LOG=str(self.sops_log), STUB_SOPS_DOTENV=str(self.dotenv),
                   SOPS=str(self.sops), OPERATOR_IDENTITIES=str(self.identities), **under_test.env())
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def reset(self):
        for f in (self.log, self.sops_log):
            f.unlink(missing_ok=True)
        for f in self.run_dir.glob("mainbus-*.lock"):
            f.unlink()

    def mainbus(self, *args, stdin="", **extra):
        self.reset()
        return subprocess.run([str(self.repo / "bin/mainbus"), *args], capture_output=True, text=True,
                              env=self.env(**extra), check=False, timeout=120, input=stdin)

    def confirmed(self, *args, answer=None, **extra):
        """Answers the name, then the code shown (or answer)."""
        self.reset()
        p = subprocess.Popen([str(self.repo / "bin/mainbus"), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=self.env(**extra))
        seen, code = [], None
        for line in p.stderr:
            seen.append(line)
            if "Type the environment's name to continue:" in line:
                p.stdin.write(args[1] + "\n")
                p.stdin.flush()
                continue
            m = re.search(r"Type ([A-Z]+) to continue", line)
            if m:
                code = m.group(1)
                break
        if code is None:
            p.kill()
        else:
            p.stdin.write((code if answer is None else answer) + "\n")
            p.stdin.flush()
        p.stdin.close()
        rest = p.stderr.read()
        p.stdout.read()
        p.wait(timeout=120)
        return subprocess.CompletedProcess(args, p.returncode, "", "".join(seen) + rest)

    def planned(self, *args):
        """What `bin/mainbus -n` prints: the frame's or the step's line."""
        self.reset()
        return subprocess.run([str(self.repo / "bin/mainbus"), "-n", *args], capture_output=True, text=True,
                              env=self.env(), check=False, timeout=120)

    def playbook_runs(self):
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [json.loads(ln) for ln in lines]

    def sops_calls(self):
        return self.sops_log.read_text().splitlines() if self.sops_log.exists() else []

    def locked(self):
        return (self.run_dir / f"mainbus-{ENV}.lock").exists()

    def shown(self, r):
        """Any fake key in the run's output, a playbook's arguments or sops'."""
        text = r.stdout + r.stderr + "".join(run["args"] for run in self.playbook_runs()) + "".join(self.sops_calls())
        return [k for k, (i, s) in KEYS.items() if i in text or s in text]


PREFIX = f"run ansible-playbook -i ansible/inventory -i environments/{ENV}/inventory ansible/playbooks/"

# The verb table (ADR-0046, cli/src/run/aws.rs): arguments, the playbook and
# its extra vars, the kinds the playbook gets.
TABLE = [
    (("up", ENV), "up.yml", ("cluster_write", "backup_write")),
    (("reserve", ENV), "05-aws-reserve.yml", ("cluster_write",)),
    (("node-image", ENV), "07-aws-node-image.yml", ("cluster_write",)),
    (("down", ENV, "--force"), "aws-down.yml -e mainbus_down_confirmed=true", ("cluster_write",)),
    (("down", ENV, "--purge", "--force"), "aws-down.yml -e mainbus_purge=true -e mainbus_down_confirmed=true",
     ("cluster_write",)),
    (("down", ENV, "--purge", "--delete-age-key", "--force"),
     "aws-down.yml -e mainbus_purge=true -e mainbus_purge_age_key=true -e mainbus_down_confirmed=true",
     ("cluster_write",)),
    (("status", ENV), "aws-status.yml", ("cluster_read",)),
    (("drift", ENV), "aws-drift.yml", ("cluster_read",)),
    (("failover", ENV), "aws-failover.yml", ("cluster_failover",)),
    (("failover", ENV, "mainbus-node-2"), "aws-failover.yml -e mainbus_failover_to=mainbus-node-2",
     ("cluster_failover",)),
    (("aws-smoke", ENV), "aws-smoke.yml", KINDS),
    (("maintain", ENV), "50-maintain.yml", ()),
    (("drill", ENV, "health"), "drill.yml -e mainbus_drill=health", ()),
]
READ_ONLY = ("status", "drift", "aws-smoke")
# What the operator's shell may hold: none of it reaches a playbook or sops.
INHERITED = {"AWS_PROFILE": "operator", "AWS_ACCESS_KEY_ID": "AKIAOPERATOR00000000", "AWS_SECRET_ACCESS_KEY": "x",
             "AWS_ENDPOINT_URL_S3": "http://169.254.0.1", "AWS_EC2_METADATA_DISABLED": "true",
             "MAINBUS_AWS_CLUSTER_WRITE_ACCESS_KEY_ID": "AKIAINHERITED0000000", "MAINBUS_AWS_ANYTHING": "x",
             "ANSIBLE_KEEP_REMOTE_FILES": "1"}


def frame_cases(s):
    decrypt = f"SOPS_AGE_KEY_FILE={s.identities} decrypt --output-type dotenv environments/{ENV}/secrets/aws.sops.yaml|"
    for args, tail, kinds in TABLE:
        name = " ".join(args)
        r = s.mainbus(*args, **INHERITED)
        runs = s.playbook_runs()
        check(r.returncode == 0 and len(runs) == 1 and runs[0]["args"] == PREFIX + tail,
              f"aws {name}: runs {tail} with no extra {[x['args'] for x in runs]} {r.stderr[-300:]}")
        want = {v: val for k in kinds for v, val in zip(variables(k), KEYS[k])}
        got = runs[0]["env"] if runs else None
        check(got == want, f"aws {name}: the playbook gets exactly the variables of {list(kinds) or 'no kind'}, "
                           f"no AWS_* or MAINBUS_AWS_* of the shell {sorted(got or {})}")
        check(bool(runs) and runs[0]["keep"] is None, f"aws {name}: ANSIBLE_KEEP_REMOTE_FILES is taken out")
        calls = s.sops_calls()
        check(calls == ([decrypt] if kinds else []),
              f"aws {name}: {'one decryption, no AWS_* in sops' if kinds else 'no decryption'} {calls}")
        check(not s.shown(r), f"aws {name}: no key in its output or any argument {s.shown(r)}")
        check(s.locked() == (args[0] not in READ_ONLY), f"aws {name}: "
              + ("takes no lock" if args[0] in READ_ONLY else "takes the lock"))
    code = "\n".join(ln for ln in (ROOT / "cli/src/run/aws.rs").read_text().splitlines()
                     if not ln.lstrip().startswith("//"))
    check("exec-env" not in code and "--extract" not in code and code.count('"decrypt"') == 1
          and code.count('"decrypt", "--output-type", "dotenv"') == 1,
          "cli/src/run/aws.rs: one sops decrypt to dotenv, never exec-env (it exports every key) nor one --extract per key")
    r = s.mainbus("reserve", ENV)
    check(r.returncode == 0 and f"mainbus reserve: environment {ENV}, provider aws." in r.stderr,
          f"a changing verb names the environment and the provider aws {r.stderr[-200:]}")

    # The code of down: asked before the decryption, so a refused one costs
    # no PIN or touch; typed back, the playbook is told it was confirmed.
    r = s.confirmed("down", ENV, answer="WRONG")
    check(r.returncode == 1 and not s.playbook_runs() and not s.sops_calls() and "Not confirmed" in r.stderr
          and "its EC2 instances and their EBS volumes" in r.stderr,
          f"aws down with a wrong code: nothing decrypted, nothing runs {r.stderr[-300:]}")
    r = s.confirmed("down", ENV, "--purge")
    runs = s.playbook_runs()
    check(r.returncode == 0 and [x["args"] for x in runs]
          == [PREFIX + "aws-down.yml -e mainbus_purge=true -e mainbus_down_confirmed=true"]
          and s.sops_calls() == [decrypt] and "(the age key and the buckets are kept)" in r.stderr
          and "MainBus never deletes a bucket on AWS" in r.stderr,
          f"aws purge with the code typed back: confirmed, one decryption, buckets kept {r.stderr[-300:]}")


def refusal_cases(s):
    def refused(args, says, **extra):
        r = s.mainbus(*args, **extra)
        name = " ".join(args)
        ok = r.returncode != 0 and not s.playbook_runs() and not s.sops_calls() and not s.locked()
        check(ok and all(w in r.stderr for w in says),
              f"aws {name}: refused before the lock and any decryption, saying {says} {r.stderr[-300:]}")
        return r

    s.collection.rmdir()
    refused(("up", ENV), ["run mainbus deps first"])
    s.collection.mkdir()

    absent = "is not available on AWS: "
    for args in (("stop", ENV), ("start", ENV), ("rebuild", ENV, "mainbus-node-1", "--force"),
                 ("test-full", ENV, "--force"), ("down", ENV, "--purge", "--logs-bucket", "--force"),
                 ("down", ENV, "--purge", "--logs-bucket", "--logs-bucket-pre")):
        refused(args, [absent, "Nothing was changed."])
    # mainbus backup and mainbus restore: refused with the backup
    # verbs' own exit status for a refusal with nothing changed, 2.
    for args in (("backup", ENV), ("backup", ENV, "--dry-run"), ("restore", ENV, "--force"),
                 ("restore", ENV, "--from", "platform-0a1b2c3d", "--prod", "--dry-run")):
        r = refused(args, [absent, "Nothing was changed.", "backups.html"])
        check(r.returncode == 2, f"aws {' '.join(args)}: exit 2, as the backup verbs' refusals {r.returncode}")
    for verb in ("hcloud-smoke", "hcloud-sweep"):
        refused((verb, ENV), ["only on Hetzner Cloud"])
    refused(("aws-smoke", "lab"), ["mainbus aws-smoke runs only on AWS, and environment lab has no aws section "
                                   "(ADR-0046)."])
    refused(("failover", ENV, "node;x"), ["not a node name"])

    # A kind the verb needs is not stored, or no file at all: the command
    # that stores it.
    s.store("cluster_write")
    refused(("up", ENV), ["No AWS key backup_write in environments/acloud/secrets/aws.sops.yaml",
                          "mainbus aws-key-set -e acloud --kind backup_write"])
    refused(("aws-smoke", ENV), ["mainbus aws-key-set -e acloud --kind cluster_read",
                                 "mainbus aws-key-set -e acloud --kind cluster_failover"])
    r = s.mainbus("reserve", ENV)
    runs = s.playbook_runs()
    check(r.returncode == 0 and len(s.sops_calls()) == 1 and len(runs) == 1
          and sorted(runs[0]["env"]) == sorted(variables("cluster_write")),
          f"aws reserve needs only cluster_write {r.stderr[-200:]}")
    s.key_file.unlink()
    refused(("status", ENV), ["No AWS key for acloud", "mainbus aws-key-set -e acloud --kind cluster_read"])
    s.store(*KINDS)
    refused(("up", ENV), ["No pinned sops at"], SOPS=str(s.dir / "no-sops"))
    refused(("up", ENV), ["No operator identities at"], OPERATOR_IDENTITIES=str(s.dir / "none.txt"))

    # A playbook that is not in the checkout: before the code too.
    for args, name in ((("status", ENV), "aws-status.yml"), (("down", ENV), "aws-down.yml"),
                       (("reserve", ENV), "05-aws-reserve.yml"), (("aws-smoke", ENV), "aws-smoke.yml")):
        (s.playbooks / name).rename(s.dir / name)
        try:
            r = refused(args, [f"ansible/playbooks/{name} is not in this checkout. Nothing was run."])
            check("Type " not in r.stderr, f"aws {args[0]} without {name}: no question asked")
        finally:
            (s.dir / name).rename(s.playbooks / name)

    # A stored value of the wrong shape: refused naming the kind, not shown.
    i, sec = KEYS["cluster_write"]
    for bad in (f"{i}{sec}", f"{i}:{sec[:39]}", f"{i.lower()}:{sec}", f"{i}:{sec[:30]}\\n{sec[30:]}", ""):
        s.store(*KINDS, dotenv=f"cluster_write={bad}\nbackup_write={KEYS['backup_write'][0]}:{KEYS['backup_write'][1]}\n")
        r = s.mainbus("up", ENV)
        check(r.returncode == 1 and not s.playbook_runs() and len(s.sops_calls()) == 1
              and "The AWS key cluster_write" in r.stderr and "mainbus aws-key-set -e acloud --kind cluster_write --force"
              in r.stderr and not s.shown(r) and (not bad or bad[:20] not in r.stderr),
              f"aws up with cluster_write {bad[:6]}...: refused, not shown {r.stderr[-200:]}")
    s.store(*KINDS)
    r = s.mainbus("up", ENV, STUB_SOPS_FAIL="1")
    check(r.returncode == 1 and not s.playbook_runs() and len(s.sops_calls()) == 1 and "Could not decrypt" in r.stderr,
          f"aws up when sops cannot decrypt: nothing runs {r.stderr[-200:]}")

    # One provider per environment: the message lists the three.
    for other in ("      hcloud:\n        location: hel1\n", "      libvirt:\n        uri: qemu:///x\n"):
        s.environment("abroken", AWS_ENVIRONMENT.replace("  children:", other + "  children:"))
        r = s.mainbus("up", "abroken")
        check(r.returncode == 1 and not s.playbook_runs() and "more than one provider section" in r.stderr
              and "libvirt, hcloud or aws (ADR-0038, ADR-0046)" in r.stderr,
              f"an environment with an aws and another provider section: refused {r.stderr[-200:]}")

    # libvirt stays as it was: its extra, no decryption, no AWS variable.
    (s.repo / ".collections/ansible_collections/community/libvirt").mkdir(parents=True, exist_ok=True)
    r = s.mainbus("up", "lab", **INHERITED)
    runs = s.playbook_runs()
    check(r.returncode == 0 and runs and runs[0]["args"].startswith("run --extra libvirt ansible-playbook ")
          and runs[0]["env"] == {} and not s.sops_calls(),
          f"libvirt up: --extra libvirt, nothing decrypted, no AWS_* or MAINBUS_AWS_* reaches it {runs}")


def command_cases(s):
    """The CLI's commands: the frame's arguments, the scripts' lines, the
    flags' grammar and the help."""
    r = s.planned("aws-smoke", "-e", ENV, "--operator-identities", "/x/ids.txt", "--break-lock")
    words = shlex.split(r.stdout) if r.returncode == 0 else []
    check(words[words.index("run") + 1:] == ["aws-smoke", ENV] if "run" in words else False,
          f"mainbus aws-smoke -e {ENV}: the frame's aws-smoke {r.stdout} {r.stderr[-200:]}")
    check("OPERATOR_IDENTITIES=/x/ids.txt" in r.stdout and "BREAK_LOCK=yes" in r.stdout,
          f"mainbus aws-smoke: --operator-identities and --break-lock reach the frame {r.stdout}")
    r = s.planned("aws-key-set", "-e", ENV, "--kind", "cluster_failover", "--force")
    check(r.returncode == 0 and r.stdout.rstrip().endswith(
        f"scripts/aws-key.py set {ENV} --kind cluster_failover --force") and "SOPS=" in r.stdout,
          f"mainbus aws-key-set: scripts/aws-key.py set with the kind and the pinned sops {r.stdout} {r.stderr[-200:]}")
    r = s.planned("aws-operator-recipients", "-e", ENV)
    check(r.returncode == 0 and r.stdout.rstrip().endswith(f"scripts/aws-key.py recipients {ENV}"),
          f"mainbus aws-operator-recipients: scripts/aws-key.py recipients {r.stdout} {r.stderr[-200:]}")
    for bad in ("Cluster_Read", "a;b", "-x"):
        r = s.planned("aws-key-set", "-e", ENV, "--kind", bad)
        check(r.returncode != 0 and "aws-key.py" not in r.stdout, f"mainbus aws-key-set --kind {bad!r}: refused")
    r = s.planned("aws-bootstrap", "-e", ENV)
    lines = r.stdout.splitlines()
    check(r.returncode == 0 and lines and lines[-1].startswith("uv run ansible-playbook -i ")
          and lines[-1].endswith(f"environments/{ENV}/inventory ansible/playbooks/aws-bootstrap.yml"),
          f"mainbus aws-bootstrap: the playbook with the shared and the environment's inventory {lines[-1:]}")
    (s.playbooks / "aws-bootstrap.yml").rename(s.dir / "aws-bootstrap.yml")
    try:
        r = s.planned("aws-bootstrap", "-e", ENV)
        check(r.returncode != 0 and "ansible/playbooks/aws-bootstrap.yml is not in this checkout" in r.stderr,
              f"mainbus aws-bootstrap without its playbook: refused {r.stderr[-200:]}")
    finally:
        (s.dir / "aws-bootstrap.yml").rename(s.playbooks / "aws-bootstrap.yml")
    help_text = subprocess.run([str(s.repo / "bin/mainbus"), "--help"], capture_output=True, text=True,
                               env=s.env(), check=False).stdout
    check(all(f"\n  {c} " in help_text for c in ("aws-key-set", "aws-operator-recipients", "aws-bootstrap",
                                                  "aws-smoke")),
          "mainbus --help lists the four AWS commands")
    r = s.mainbus("locate", ENV, "--field", "provider")
    check(r.returncode == 0 and r.stdout.strip() == "aws", f"locate: provider aws {r.stdout} {r.stderr[-200:]}")


# The aws-key.py cases: the real pinned sops, throwaway age X25519 keys.
BIN = under_test.tools_bin()
SOPS, AGE_KEYGEN = BIN / "sops", BIN / "age-keygen"
KEY_ENV = "akeys"
KEY_FILE = f"environments/{KEY_ENV}/secrets/aws.sops.yaml"

SOPS_RULES = f"""creation_rules:
  - path_regex: ^clusters/{KEY_ENV}/.*\\.sops\\.yaml$
    encrypted_regex: ^(data|stringData)$
    age: PLACEHOLDER_AGE_RECIPIENT_{KEY_ENV}
  - path_regex: ^environments/{KEY_ENV}/secrets/aws\\.sops\\.yaml$
    age: PLACEHOLDER_OPERATOR_RECIPIENT_{KEY_ENV}
"""

# Logs its arguments, then runs the pinned sops: the key never in argv.
SOPS_WRAPPER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$STUB_SOPS_LOG"
exec "$REAL_SOPS" "$@"
"""


def key_cases(s):
    if not (SOPS.is_file() and AGE_KEYGEN.is_file()):
        print(f"skip aws-key.py cases: no pinned sops or age-keygen in {BIN} (mainbus tools)")
        return
    repo = s.dir / "keys"
    (repo / f"environments/{KEY_ENV}/inventory").mkdir(parents=True)
    (repo / f"environments/{KEY_ENV}/inventory/environment.yml").write_text(AWS_ENVIRONMENT)
    (repo / "environments/vmlab/inventory").mkdir(parents=True)
    (repo / "environments/vmlab/inventory/environment.yml").write_text(LAB_ENVIRONMENT)
    (repo / ".sops.yaml").write_text(SOPS_RULES)
    ids = s.dir / "operator-x25519.txt"
    env_key = repo / f"environments/{KEY_ENV}/.secrets/age.key"

    def keygen(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([str(AGE_KEYGEN), "-o", str(path)], check=True, capture_output=True)
        return subprocess.run([str(AGE_KEYGEN), "-y", str(path)], check=True, capture_output=True,
                              text=True).stdout.strip()

    operator, environment = keygen(ids), keygen(env_key)
    wrapper = s.dir / "sops-wrapper"
    write_exe(wrapper, SOPS_WRAPPER)
    outputs = []

    def mainbus(*args, stdin="", identities=ids):
        r = subprocess.run([str(s.repo / "bin/mainbus"), *args, "-e", KEY_ENV], cwd=repo, input=stdin,
                           capture_output=True, text=True, timeout=120, check=False,
                           env=s.env(MAINBUS_REPOS=str(repo), SOPS=str(wrapper), REAL_SOPS=str(SOPS),
                                     OPERATOR_IDENTITIES=str(identities), AWS_PROFILE="operator"))
        outputs.append(r.stdout + r.stderr)
        return r

    def rule():
        rules = yaml.safe_load((repo / ".sops.yaml").read_text())["creation_rules"]
        return next(x for x in rules if re.search(x["path_regex"], KEY_FILE))

    def set_rule(recipients):
        text = (repo / ".sops.yaml").read_text()
        (repo / ".sops.yaml").write_text(text.replace(rule()["age"], recipients))

    def decrypt(kind, identity):
        p = subprocess.run([str(SOPS), "decrypt", "--extract", json.dumps([kind]), KEY_FILE], capture_output=True,
                           text=True, cwd=repo, env={**s.env(), "SOPS_AGE_KEY_FILE": str(identity)}, check=False)
        return p.returncode, p.stdout

    def stored():
        doc = yaml.safe_load((repo / KEY_FILE).read_text())
        return doc, sorted(k for k in doc if k != "sops")

    def line(kind):
        return f"{KEYS[kind][0]}\n{KEYS[kind][1]}\n"

    r = mainbus("aws-key-set", "--kind", "cluster_write", stdin=line("cluster_write"))
    check(r.returncode != 0 and f"mainbus aws-operator-recipients -e {KEY_ENV}" in r.stderr
          and not (repo / KEY_FILE).exists(), f"aws-key-set: refused while the rule holds the placeholder {r.stderr[-200:]}")
    r = mainbus("aws-operator-recipients", identities=env_key)
    check(r.returncode != 0 and "environment's recipient" in r.stderr
          and rule()["age"] == f"PLACEHOLDER_OPERATOR_RECIPIENT_{KEY_ENV}",
          f"aws-operator-recipients: the environment's own key refused {r.stderr[-200:]}")
    r = mainbus("aws-operator-recipients")
    clusters = yaml.safe_load((repo / ".sops.yaml").read_text())["creation_rules"][0]
    check(r.returncode == 0 and rule()["age"] == operator and clusters["age"] == f"PLACEHOLDER_AGE_RECIPIENT_{KEY_ENV}"
          and "1 operator recipient(s)" in r.stdout,
          f"aws-operator-recipients: the operator's recipient over the placeholder, the other rule kept {r.stderr[-200:]}")
    r = mainbus("aws-operator-recipients")
    check(r.returncode != 0 and "--force" in r.stderr, "aws-operator-recipients: refused over recipients already set")
    r = mainbus("aws-operator-recipients", "--force")
    check(r.returncode == 0 and rule()["age"] == operator, f"aws-operator-recipients --force: written again {r.stderr[-200:]}")

    set_rule(f"{operator},{environment}")
    r = mainbus("aws-key-set", "--kind", "cluster_write", stdin=line("cluster_write"))
    check(r.returncode != 0 and "environment's recipient" in r.stderr and not (repo / KEY_FILE).exists(),
          "aws-key-set: refused when the rule also names the environment's key")
    set_rule(operator)
    i, sec = KEYS["cluster_write"]
    for bad, why in ((f"{i[:19]}\n{sec}\n", "a 19-character id"), (f"{i.lower()}\n{sec}\n", "a lower-case id"),
                     (f"ASIA{i[4:]}\n{sec}\n", "a temporary key's id"), (f"{i}\n{sec[:39]}\n", "a 39-character secret"),
                     (f"{i}\n{sec[:39]}=\n", "a secret with ="), (f"{i}:{sec}\n", "both on one line"), ("", "nothing")):
        r = mainbus("aws-key-set", "--kind", "cluster_write", stdin=bad)
        check(r.returncode != 0 and not (repo / KEY_FILE).exists(), f"aws-key-set: {why} refused, nothing written")
    r = mainbus("aws-key-set", "--kind", "cluster_admin", stdin=line("cluster_write"))
    check(r.returncode != 0 and "--kind must be one of cluster_read, cluster_write, cluster_failover, backup_write"
          in r.stderr, "aws-key-set: an unknown kind refused")
    r = subprocess.run([str(s.repo / "bin/mainbus"), "aws-key-set", "-e", "vmlab", "--kind", "cluster_write"], cwd=repo,
                       input=line("cluster_write"), capture_output=True, text=True, timeout=120, check=False,
                       env=s.env(MAINBUS_REPOS=str(repo), SOPS=str(wrapper), REAL_SOPS=str(SOPS),
                                 OPERATOR_IDENTITIES=str(ids)))
    outputs.append(r.stdout + r.stderr)
    check(r.returncode != 0 and "environment vmlab has no aws section" in r.stderr
          and not (repo / "environments/vmlab/secrets").exists(), "aws-key-set: a libvirt environment refused")

    sops_log = s.sops_log
    sops_log.unlink(missing_ok=True)
    r = mainbus("aws-key-set", "--kind", "cluster_write", stdin=line("cluster_write"))
    doc, keys = stored()
    check(r.returncode == 0 and keys == ["cluster_write"] and [a["recipient"] for a in doc["sops"]["age"]] == [operator]
          and doc["cluster_write"].startswith("ENC[") and "20 + 40 characters" in r.stderr
          and r.stdout.startswith("ok: ") and "1 operator recipient(s)" in r.stdout,
          f"aws-key-set: the first key encrypted from stdin to the operator only {r.stderr[-300:]}")
    check(len(s.sops_calls()) == 1 and s.sops_calls()[0].split()[2] == "encrypt",
          f"aws-key-set: the first key is one sops encrypt {s.sops_calls()}")
    check(decrypt("cluster_write", ids) == (0, f"{i}:{sec}"), "aws-key-set: the operator decrypts <id>:<secret>")
    check(decrypt("cluster_write", env_key)[0] != 0, "aws-key-set: the environment's age key cannot decrypt it")
    sops_log.unlink(missing_ok=True)
    r = mainbus("aws-key-set", "--kind", "backup_write", stdin=line("backup_write"))
    doc, keys = stored()
    b = KEYS["backup_write"]
    check(r.returncode == 0 and keys == ["backup_write", "cluster_write"]
          and decrypt("backup_write", ids) == (0, f"{b[0]}:{b[1]}") and decrypt("cluster_write", ids) == (0, f"{i}:{sec}"),
          f"aws-key-set: a second kind added beside the first, which is unchanged {r.stderr[-300:]}")
    check(len(s.sops_calls()) == 1 and " set --value-stdin " in s.sops_calls()[0],
          f"aws-key-set: a later key is one sops set --value-stdin {s.sops_calls()}")
    r = mainbus("aws-key-set", "--kind", "cluster_write", stdin=line("cluster_read"))
    check(r.returncode != 0 and "--force" in r.stderr and decrypt("cluster_write", ids) == (0, f"{i}:{sec}"),
          "aws-key-set: an existing kind is not replaced without --force")
    r = mainbus("aws-key-set", "--kind", "cluster_write", "--force", stdin=line("cluster_read"))
    rd = KEYS["cluster_read"]
    check(r.returncode == 0 and decrypt("cluster_write", ids) == (0, f"{rd[0]}:{rd[1]}"),
          f"aws-key-set --force: rotates it {r.stderr[-200:]}")

    secrets = [x for pair in KEYS.values() for x in pair]
    argv = "".join(s.sops_calls()) + (s.log.read_text() if s.log.exists() else "")
    clear = [str(p) for p in repo.rglob("*") if p.is_file() and any(x.encode() in p.read_bytes() for x in secrets)]
    check(not [x for x in secrets if any(x in o for o in outputs) or x in argv] and not clear,
          f"aws-key-set: no key in any output, argument or file in clear {clear}")


def main():
    s = Scratch()
    try:
        frame_cases(s)
        refusal_cases(s)
        command_cases(s)
        key_cases(s)
    finally:
        shutil.rmtree(s.dir, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} aws_cli check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
