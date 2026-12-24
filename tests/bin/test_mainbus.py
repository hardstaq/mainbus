"""Offline tests of bin/mainbus: its arguments, status and one run at a time
(the host lock and the Lease). Part of mainbus test.

bin/mainbus starts the CLI's run frame (cli/src/run/), the one built here
(tests/bin/under_test.py). Never runs a real playbook, a real virsh or kubectl, or meets a real run:
each case copies bin/mainbus into a throwaway repository (an empty
environment "local", an environment "lab" with only a libvirt section, an
empty collections directory), puts a stub uv first on PATH that logs its
arguments (and runs only `uv run python`), a stub virsh, and a stub kubectl
(MAINBUS_KUBECTL) that keeps one Lease in a file, and gives the script its
own MAINBUS_LOCK_DIR and XDG_RUNTIME_DIR, so the lock it takes or is refused
is a throwaway one, never the lock of a real run on this machine.
"""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import under_test  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
failures = []

STUB_UV = """#!/usr/bin/env bash
# `uv run [--flags] python ...` runs the test's own Python (it has pyyaml),
# unlogged: bin/mainbus reads environment.yml with it (the stage, the
# provider). Everything else, the playbooks, is logged and only does what
# the case asks.
args=("$@")
if [[ "$1" == run ]]; then
  shift
  while [[ "$1" == --* ]]; do shift; done
  if [[ "$1" == python ]]; then shift; exec "$STUB_PYTHON" "$@"; fi
fi
# mainbus purge --logs-bucket names a marker file to each of its two playbooks
# (an extra var, JSON): the real ones write it only when the facts, or the
# delete, were done. The stub writes it the same way, and ansible-playbook's own
# way of running nothing is modelled: with STUB_UV_NO_TASK (a word of the call,
# "logs-bucket.yml", "down.yml" or "playbooks/" for both), or an
# ANSIBLE_RUN_TAGS or ANSIBLE_SKIP_TAGS handed to it, it exits 0 having run no
# task, so it writes nothing. The marker argument is taken out of the logged
# call, so the other cases read the calls as before; it is logged on its own.
marker=""
kept=()
for a in "${args[@]}"; do
  if [[ $a == '{"mainbus_purge_logs_marker"'* ]]; then
    marker=$("$STUB_PYTHON" -c 'import json,sys; print(json.loads(sys.argv[1])["mainbus_purge_logs_marker"])' "$a")
    unset 'kept[${#kept[@]}-1]'
    printf '%s\\n' "$marker" >>"$STUB_UV_LOG.markers"
  else
    kept+=("$a")
  fi
done
args=("${kept[@]}")
# The Lease is copied before the call is logged: a case that signals the
# run once it sees the call must find the copy, whatever the timing.
lease=${STUB_KUBE_STATE:-/nonexistent}/lease.json
if [[ -f $lease ]]; then cp "$lease" "$STUB_KUBE_STATE/lease-seen.json"; fi
printf '%s\\n' "${args[*]}" >>"$STUB_UV_LOG"
if [[ -n ${STUB_UV_DROP_LEASE:-} ]]; then rm -f "$lease"; fi
if [[ -n ${STUB_UV_SLEEP:-} ]]; then sleep "$STUB_UV_SLEEP"; fi
if [[ -f $lease ]]; then cp "$lease" "$STUB_KUBE_STATE/lease-after.json"; fi
if [[ -n ${STUB_UV_PRINT:-} ]]; then cat "$STUB_UV_PRINT"; fi
# What the playbook got, one line per run (the hcloud cases): every variable
# of its environment whose value has a token's shape (64 letters and
# digits), whatever its name, so a key exported under any name shows, and
# whether HCLOUD_TOKEN or MAINBUS_HCLOUD_FAILOVER_TOKEN is set at all.
if [[ -n ${STUB_UV_ENV_LOG:-} ]]; then
  printf 'run set=%s%s %s\\n' "${HCLOUD_TOKEN+HCLOUD_TOKEN,}" "${MAINBUS_HCLOUD_FAILOVER_TOKEN+MAINBUS_HCLOUD_FAILOVER_TOKEN,}" \\
    "$(env | grep -E '^[A-Za-z_][A-Za-z0-9_]*=[A-Za-z0-9]{64}$' | sort | tr '\\n' ' ')" >>"$STUB_UV_ENV_LOG"
  # And whether the operator's ANSIBLE_KEEP_REMOTE_FILES reached it: kept
  # remote files would write a module's arguments, a key included, to disk.
  printf 'keep=%s\\n' "${ANSIBLE_KEEP_REMOTE_FILES-unset}" >>"$STUB_UV_ENV_LOG.keep"
  # And which of the Ansible variables a test watches reached it, one line per run.
  printf '%s\\n' "$(env | grep -E "^(${STUB_UV_WATCH:-NONE})=" | sort | tr '\\n' ' ')" >>"$STUB_UV_ENV_LOG.seen"
fi
if [[ -n ${STUB_UV_FAIL:-} && "$*" == *"$STUB_UV_FAIL"* ]]; then exit 1; fi
no_task=""
if [[ -n ${STUB_UV_NO_TASK:-} && "$*" == *"$STUB_UV_NO_TASK"* ]]; then no_task=1; fi
if [[ -n $marker && -z $no_task && -z ${ANSIBLE_RUN_TAGS:-} && -z ${ANSIBLE_SKIP_TAGS:-} ]]; then
  environment=${STUB_MARKER_ENV:-$(sed -n 's#.* -i environments/\\([^/]*\\)/inventory.*#\\1#p' <<<"$*")}
  if [[ "$*" == *playbooks/logs-bucket.yml* ]]; then
    phase=facts; state=${STUB_MARKER_FACTS_STATE:-present}; bucket=${STUB_MARKER_FACTS_BUCKET:-the-logs-bucket}
  else
    phase=delete; state=${STUB_MARKER_DELETE_STATE:-deleted}; bucket=${STUB_MARKER_DELETE_BUCKET:-the-logs-bucket}
  fi
  printf 'mainbus-logs-bucket-marker 1\\nphase=%s\\nenvironment=%s\\nbucket=%s\\nstate=%s\\n' \\
    "${STUB_MARKER_PHASE:-$phase}" "$environment" "$bucket" "$state" >"$marker"
fi
exit 0
"""

# A stub kubectl: logs its arguments, answers only while the file "up" is in
# STUB_KUBE_STATE, and keeps the one Lease flux-system/mainbus-run in
# lease.json with what the API server does that matters here: create fails
# if it exists, replace fails on another resourceVersion, a JSON patch's
# test op fails on another value.
STUB_KUBECTL = r"""#!PYTHON
import json, os, re, sys
state = os.environ["STUB_KUBE_STATE"]
with open(os.environ["STUB_KUBECTL_LOG"], "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
args, i = [], 1
while i < len(sys.argv):
    a = sys.argv[i]
    if a in ("--kubeconfig", "-n"):
        i += 2
        continue
    if not a.startswith("--request-timeout"):
        args.append(a)
    i += 1
path = os.path.join(state, "lease.json")
def fail(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)
def load():
    return json.load(open(path)) if os.path.exists(path) else None
def save(obj, version):
    obj["metadata"]["resourceVersion"] = str(version)
    json.dump(obj, open(path, "w"))
def field(obj, expr):
    for key in re.split(r"(?<!\\)\.", expr.lstrip(".")):
        obj = (obj or {}).get(key.replace("\\.", "."))
    return "" if obj is None else str(obj)
if not os.path.exists(os.path.join(state, "up")):
    fail("Unable to connect to the server: dial tcp 10.77.0.10:6443: connect: no route to host")
NOT_FOUND = 'Error from server (NotFound): leases.coordination.k8s.io "mainbus-run" not found'
cur = load()
if args[:3] == ["get", "--raw", "/readyz"]:
    if os.environ.get("STUB_KUBECTL_READYZ_SLEEP"):
        import time
        open(os.path.join(state, "readyz-asked"), "a").write("x")
        time.sleep(float(os.environ["STUB_KUBECTL_READYZ_SLEEP"]))
    print("ok")
elif args[0] == "create":
    if os.path.exists(os.path.join(state, "no-namespace")):
        fail('Error from server (NotFound): error when creating "STDIN": namespaces "flux-system" not found')
    if cur:
        fail('Error from server (AlreadyExists): error when creating "STDIN": '
             'leases.coordination.k8s.io "mainbus-run" already exists')
    save(json.load(sys.stdin), 1)
elif args[0] == "get":
    if not cur:
        fail(NOT_FOUND)
    tmpl = next(a for a in args if a.startswith("jsonpath="))[len("jsonpath="):]
    out = ""
    for tok in re.findall(r"\{([^}]*)\}", tmpl):
        out += tok[1:-1].replace("\\t", "\t") if tok.startswith('"') else field(cur, tok)
    print(out, end="")
elif args[0] == "replace":
    new = json.load(sys.stdin)
    if not cur:
        fail(NOT_FOUND)
    if new["metadata"].get("resourceVersion") != cur["metadata"]["resourceVersion"]:
        fail("Error from server (Conflict): the object has been modified")
    save(new, int(cur["metadata"]["resourceVersion"]) + 1)
elif args[0] == "patch":
    if not cur:
        fail(NOT_FOUND)
    for op in json.loads(args[args.index("-p") + 1]):
        keys = op["path"].strip("/").split("/")
        if op["op"] == "test" and field(cur, ".".join(keys)) != op["value"]:
            fail("The request is invalid: the server rejected our request due to an error in our request")
        if op["op"] == "replace":
            cur[keys[0]][keys[1]] = op["value"]
    save(cur, int(cur["metadata"]["resourceVersion"]) + 1)
    open(os.path.join(state, "renewed"), "a").write("x")
elif args[0] == "delete":
    if not cur:
        fail(NOT_FOUND)
    os.remove(path)
else:
    fail("stub kubectl: unexpected " + " ".join(args))
"""

# A stub virsh: logs its arguments, lists VMs of two environments and one
# that is not MainBus's at all.
STUB_VIRSH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$STUB_VIRSH_LOG"
cat <<'LIST'
 Id   Name             State
---------------------------------
 1    lab-node-1       running
 -    mainbus-node-1   shut off
 -    lab-node-2       shut off
 -    xlab-node-3      shut off
LIST
"""

# A stub sops for the hcloud cases: logs SOPS_AGE_KEY_FILE and its arguments
# (one line per call, so the test counts the decryptions: one per run, one
# hardware key PIN and touch), and prints the file STUB_SOPS_DOTENV as a
# decryption to dotenv would. The real sops is the hcloud_smoke suite's.
STUB_SOPS = """#!/usr/bin/env bash
printf 'SOPS_AGE_KEY_FILE=%s %s\\n' "${SOPS_AGE_KEY_FILE-}" "$*" >>"$STUB_SOPS_LOG"
if [[ -n ${STUB_SOPS_FAIL:-} ]]; then echo "Failed to get the data key required to decrypt the SOPS file." >&2; exit 128; fi
cat "$STUB_SOPS_DOTENV"
"""

# Fake tokens, 64 letters and digits each, one per key of the token file.
HCLOUD_TOKENS = {k: (p * 64)[:64] for k, p in (("cluster_write", "Wr1te"), ("cluster_read", "Re4d"),
                                                ("cluster_failover", "Fa1l0ver"), ("backup_write", "Back0p"))}

# Every down.yml run states both permissions of the logs bucket, false unless the
# flag was given: an extra var beats a stray group_vars or inventory entry, which
# would otherwise supply the value (mainbus purge --logs-bucket deletes a bucket).
NO_LOGS = " -e mainbus_purge_logs_bucket=false -e mainbus_purge_logs_bucket_pre=false"
FACTS_PRE = " -e mainbus_purge_logs_bucket_pre="


CLOUD_ENVIRONMENT = """---
all:
  vars:
    mainbus_env:
      stage: lab
      hcloud:
        location: hel1
  children:
    hypervisor:
      hosts:
        localhost:
"""

# The scratch "local", stage lab as the real one: without a stage it would
# be prod, where --force is ignored.
LOCAL_ENVIRONMENT = """---
all:
  vars:
    mainbus_env:
      stage: lab
"""

# A production installation (ADR-0027): the destructive verbs always ask
# their code, naming PRODUCTION and the domain.
PROD_ENVIRONMENT = """---
all:
  vars:
    mainbus_env:
      release: v0.1.0
      stage: prod
      domain: shop.example.test
      libvirt:
        uri: qemu:///prod-test
        vm_prefix: prod-
"""

LAB_ENVIRONMENT = """---
all:
  vars:
    mainbus_env:
      release: v0.1.0
      stage: lab
      libvirt:
        uri: qemu:///lab-test
        vm_prefix: lab-
"""

# A stub nmcli: logs its arguments and keeps NetworkManager's connections in
# a JSON file, {name: {"active": bool, "file": path, "settings": {...}}}, for
# the calls bin/mainbus's vpn verbs make. A second import of the same name
# adds a second connection, as NetworkManager does (counted in "copies").
STUB_NMCLI = r"""#!PYTHON
import json, os, sys
state = os.environ["STUB_NM_STATE"]
with open(os.environ["STUB_NM_LOG"], "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
conns = json.load(open(state)) if os.path.exists(state) else {}
a = sys.argv[1:]
def save():
    json.dump(conns, open(state, "w"))
def need(name):
    if name not in conns:
        sys.exit(f"Error: unknown connection '{name}'.")
    return conns[name]
if a[:4] in (["-g", "NAME", "connection", "show"],):
    for name, c in conns.items():
        if "--active" not in a or c["active"]:
            print(name)
elif a[:4] == ["connection", "import", "type", "wireguard"] and a[4] == "file":
    name = os.path.basename(a[5]).removesuffix(".conf")
    if not os.path.isfile(a[5]):
        sys.exit("Error: failed to import: no such file")
    old = conns.get(name)
    # STUB_NM_IMPORT_UP: NetworkManager activates the imported connection.
    conns[name] = {"active": os.environ.get("STUB_NM_IMPORT_UP") == "yes", "file": a[5], "settings": {},
                   "copies": (old or {}).get("copies", 0) + 1}
    save()
    print(f"Connection '{name}' successfully added.")
elif a[:3] == ["connection", "delete", "id"]:
    need(a[3])
    del conns[a[3]]
    save()
elif a[:3] == ["connection", "modify", "id"]:
    c = need(a[3])
    c["settings"].update(dict(zip(a[4::2], a[5::2])))
    save()
elif a[:3] in (["connection", "up", "id"], ["connection", "down", "id"]):
    need(a[3])["active"] = a[1] == "up"
    save()
else:
    sys.exit("stub nmcli: unexpected " + " ".join(a))
"""


def vpn_environment(s, name, domain):
    inv = s.repo / "environments" / name / "inventory"
    inv.mkdir(parents=True)
    (inv / "environment.yml").write_text(f"---\nall:\n  vars:\n    mainbus_env:\n      domain: {domain}\n")
    return s.repo / "environments" / name / ".secrets" / f"wg-{name}.conf"


def vpn_cases(s):
    """mainbus vpn-import, vpn-up and vpn-down: NetworkManager's connection
    wg-<env> from the client file mainbus up writes, on a stub nmcli; no lock."""
    nm_state, nm_log = s.dir / "nm.json", s.dir / "nm.log"
    stub = s.stub_dir / "nmcli"
    stub.write_text(STUB_NMCLI.replace("#!PYTHON", "#!" + sys.executable, 1))
    stub.chmod(0o755)
    nm = {"STUB_NM_STATE": str(nm_state), "STUB_NM_LOG": str(nm_log)}

    def conns():
        return json.loads(nm_state.read_text()) if nm_state.exists() else {}

    one = vpn_environment(s, "vpnone", "one.example.test")
    two = vpn_environment(s, "vpntwo", "two.example.test")
    three = vpn_environment(s, "vpnthree", "three.example.test")
    long_name = vpn_environment(s, "averylongname", "long.example.test")
    # Someone else's WireGuard connection, up: never MainBus's to touch.
    nm_state.write_text(json.dumps({"wg-home": {"active": True, "file": "", "settings": {}}}))

    r = s.mainbus("vpn-import", "vpnone", **nm)
    check(r.returncode == 1 and "No VPN client file for vpnone" in r.stderr and "mainbus up -e vpnone" in r.stderr
          and list(conns()) == ["wg-home"],
          f"vpn-import without the client file mainbus up writes is refused, nothing imported {r.stderr.strip()[-200:]}")
    for f in (one, two, three, long_name):
        f.parent.mkdir(parents=True)
        f.write_text("[Interface]\n")
    r = s.mainbus("vpn-import", "vpnone", **nm)
    c = conns().get("wg-vpnone", {})
    check(r.returncode == 0 and c.get("file") == str(one) and not c.get("active")
          and c.get("settings") == {"ipv4.dns-search": "~one.example.test", "connection.autoconnect": "no"}
          and "mainbus vpn-up -e vpnone" in r.stdout,
          f"vpn-import: wg-vpnone from .secrets/wg-vpnone.conf, split DNS for its domain, no autoconnect {c}")
    r = s.mainbus("vpn-import", "vpnone", **nm)
    check(r.returncode == 0 and conns()["wg-vpnone"]["copies"] == 1,
          "vpn-import again replaces the earlier import of the same name, never a second copy")
    r = s.mainbus("vpn-up", "vpntwo", **nm)
    check(r.returncode == 1 and "mainbus vpn-import -e vpntwo first" in r.stderr,
          f"vpn-up before vpn-import is refused {r.stderr.strip()[-200:]}")
    s.mainbus("vpn-import", "vpntwo", **nm)
    r = s.mainbus("vpn-up", "vpnone", **nm)
    check(r.returncode == 0 and conns()["wg-vpnone"]["active"], "vpn-up brings wg-vpnone up")
    r = s.mainbus("vpn-up", "vpntwo", **nm)
    now = conns()
    check(r.returncode == 0 and now["wg-vpntwo"]["active"] and not now["wg-vpnone"]["active"]
          and now["wg-home"]["active"] and "Bringing wg-vpnone down first: one MainBus tunnel at a time" in r.stderr,
          f"vpn-up brings another environment's tunnel down first, and nothing that is not MainBus's "
          f"{ {k: v['active'] for k, v in now.items()} }")
    # One tunnel at a time: an import that
    # NetworkManager activates is brought down again, and vpn-up brings down
    # every other environment's tunnel, naming each, even two up at once.
    r = s.mainbus("vpn-import", "vpnthree", **nm, STUB_NM_IMPORT_UP="yes")
    now = conns()
    check(r.returncode == 0 and not now["wg-vpnthree"]["active"] and now["wg-vpntwo"]["active"]
          and "bringing it down: only vpn-up brings a tunnel up" in r.stderr,
          f"vpn-import leaves its tunnel down when NetworkManager brought it up on import "
          f"{ {k: v['active'] for k, v in now.items()} }")
    now["wg-vpnone"]["active"] = True
    nm_state.write_text(json.dumps(now))
    r = s.mainbus("vpn-up", "vpnthree", **nm)
    now = conns()
    up = sorted(k for k, v in now.items() if v["active"])
    check(r.returncode == 0 and up == ["wg-home", "wg-vpnthree"]
          and "Bringing wg-vpnone down first" in r.stderr and "Bringing wg-vpntwo down first" in r.stderr,
          f"vpn-up leaves exactly one MainBus tunnel up, naming each one it brought down {up} "
          f"{r.stderr.strip()[-300:]}")
    r = s.mainbus("vpn-down", "vpntwo", **nm)
    check(r.returncode == 0 and not conns()["wg-vpntwo"]["active"], "vpn-down brings wg-vpntwo down")
    r = s.mainbus("vpn-down", "vpntwo", **nm)
    check(r.returncode == 0 and "wg-vpntwo is not up" in r.stdout, "vpn-down of a tunnel that is down says so")
    r = s.mainbus("vpn-down", **nm, MAINBUS_ENV="vpntwo")
    check(r.returncode == 0 and "wg-vpntwo is not up" in r.stdout,
          f"the vpn verbs are read verbs: MAINBUS_ENV (mainbus use) names the environment {r.stderr.strip()[-200:]}")
    nm_log.unlink(missing_ok=True)
    r = s.mainbus("vpn-import", "averylongname", **nm)
    check(r.returncode == 1 and "so its interface wg-averylongname fits Linux's 15" in r.stderr
          and not nm_log.exists(),
          f"an environment whose wg-<env> exceeds 15 characters is refused before nmcli {r.stderr.strip()[-200:]}")
    log = nm_log.read_text() if nm_log.exists() else ""
    vpn_part = (ROOT / "cli/src/run/vpn.rs").read_text()
    check(not list(s.run_dir.glob("mainbus-vpn*.lock"))
          and not any(w in vpn_part for w in ("lock_environment(", "playbook(", "hcloud_need("))
          and "sudo" not in vpn_part and "sudo" not in log,
          "the vpn verbs take no lock, run no playbook, and never call sudo (nmcli asks itself)")
    check(all(s.planned(v, "-e", "vpntwo") == [v, "vpntwo"] and s.planned(v) == [v]
              for v in ("vpn-import", "vpn-up", "vpn-down")),
          "mainbus vpn-import, vpn-up and vpn-down -e <env> run the frame's verb with the environment, or MAINBUS_ENV")


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class Scratch:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="mainbus-cli-test-"))
        self.repo = self.dir / "repo"
        under_test.install(self.repo)
        (self.repo / "scripts").mkdir()
        shutil.copy2(ROOT / "scripts/test-full.sh", self.repo / "scripts/test-full.sh")
        shutil.copy2(ROOT / "scripts/tools-bin.sh", self.repo / "scripts/tools-bin.sh")
        shutil.copy2(ROOT / "scripts/mainbus_locate.py", self.repo / "scripts/mainbus_locate.py")
        (self.repo / "ansible/inventory/group_vars").mkdir(parents=True)
        shutil.copy2(ROOT / "ansible/inventory/group_vars/all.yml", self.repo / "ansible/inventory/group_vars/all.yml")
        (self.repo / "environments/local/inventory").mkdir(parents=True)
        (self.repo / "environments/local/inventory/environment.yml").write_text(LOCAL_ENVIRONMENT)
        (self.repo / ".collections/ansible_collections/community/libvirt").mkdir(parents=True)
        self.stub_dir = self.dir / "stub"
        self.stub_dir.mkdir()
        (self.stub_dir / "uv").write_text(STUB_UV)
        (self.stub_dir / "uv").chmod(0o755)
        (self.stub_dir / "virsh").write_text(STUB_VIRSH)
        (self.stub_dir / "virsh").chmod(0o755)
        self.kubectl = self.dir / "kubectl"
        self.kubectl.write_text(STUB_KUBECTL.replace("#!PYTHON", "#!" + sys.executable, 1))
        self.kubectl.chmod(0o755)
        self.kubectl_log = self.dir / "kubectl.log"
        self.kube = self.dir / "kube"
        self.kube.mkdir()
        self.virsh_log = self.dir / "virsh.log"
        (self.repo / "environments/lab/inventory").mkdir(parents=True)
        (self.repo / "environments/lab/inventory/environment.yml").write_text(LAB_ENVIRONMENT)
        self.run_dir = self.dir / "run"
        self.run_dir.mkdir(mode=0o700)
        self.state_dir = self.dir / "state"
        self.log = self.dir / "uv.log"
        self.lock = self.run_dir / "mainbus-local.lock"

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if k not in ("MAINBUS_LOCK_PID", "MAINBUS_LOCK_ENV", "MAINBUS_FLUX_REF", "MAINBUS_CODE_REF", "BREAK_LOCK",
                            "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")}
        env.update(PATH=f"{self.stub_dir}:{os.environ['PATH']}", XDG_RUNTIME_DIR=str(self.run_dir),
                   MAINBUS_LOCK_DIR=str(self.run_dir), XDG_STATE_HOME=str(self.state_dir),
                   MAINBUS_KUBECTL=str(self.kubectl), STUB_KUBECTL_LOG=str(self.kubectl_log),
                   STUB_KUBE_STATE=str(self.kube),
                   STUB_UV_LOG=str(self.log), STUB_VIRSH_LOG=str(self.virsh_log), STUB_PYTHON=sys.executable,
                   # The throwaway repository is the one registered: never
                   # the workstation's registry.
                   MAINBUS_REPOS=str(self.repo), HOME=str(self.dir / "home"), **under_test.env())
        for k in ("MAINBUS_ENV", "MAINBUS_ENV_DIR", "MAINBUS_DATA_ROOT", "MAINBUS_SECRETS_DIR", "MAINBUS_CODE_DIR",
                  "MAINBUS_USE_PATH", "OPERATOR_IDENTITIES"):
            env.pop(k, None)
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def calls(self):
        """What uv ran, but the resolver: bin/mainbus asks it once per run
        (scripts/mainbus_locate.py), and it runs no playbook."""
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [ln for ln in lines if "scripts/mainbus_locate.py " not in ln]

    def kubectl_calls(self):
        return self.kubectl_log.read_text().splitlines() if self.kubectl_log.exists() else []

    def planned(self, *args, **extra):
        """The frame's arguments `bin/mainbus -n <command> ...` would run
        (its dry run): what the CLI makes of its flags. None if it runs no
        frame."""
        r = subprocess.run([str(self.repo / "bin/mainbus"), "-n", *args], capture_output=True, text=True,
                           env=self.env(**extra), check=False, timeout=120)
        words = shlex.split(r.stdout) if r.returncode == 0 and r.stdout.count("\n") == 1 else []
        return words[words.index("run") + 1:] if "run" in words else None

    def mainbus(self, *args, stdin="", **extra):
        self.log.unlink(missing_ok=True)
        self.kubectl_log.unlink(missing_ok=True)
        return subprocess.run([str(self.repo / "bin/mainbus"), *args], capture_output=True, text=True,
                              env=self.env(**extra), check=False, timeout=120, input=stdin)

    def start(self, *args, program=None, **extra):
        """Starts a run in the background, in its own process group, its
        output dropped (a killed run's orphaned playbook keeps it open)."""
        self.log.unlink(missing_ok=True)
        return subprocess.Popen([*(program or [str(self.repo / "bin/mainbus")]), *args], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.env(**extra),
                                start_new_session=True)

    def wait_for_playbook(self):
        deadline = time.time() + 60
        while time.time() < deadline and not any("ansible-playbook" in c for c in self.calls()):
            time.sleep(0.1)

    def wait_unlocked(self, lock):
        deadline = time.time() + 60
        while time.time() < deadline and subprocess.run(["flock", "--nonblock", str(lock), "true"],
                                                        check=False).returncode != 0:
            time.sleep(0.1)

    def mainbus_confirmed(self, *args, answer=None, name=None, **extra):
        """Runs bin/mainbus and answers its two questions: the environment's
        name (args[1], or the given name), then the code it shows (answer
        None) or the given answer. A run that ends at the name never shows a
        code. Returns (returncode, the code shown, stderr)."""
        self.log.unlink(missing_ok=True)
        self.kubectl_log.unlink(missing_ok=True)
        p = subprocess.Popen([str(self.repo / "bin/mainbus"), *args], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env(**extra))
        seen, code, named = [], None, False
        for line in p.stderr:
            seen.append(line)
            if not named and "Type the environment's name to continue:" in line:
                named = True
                p.stdin.write((args[1] if name is None else name) + "\n")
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
        return p.returncode, code, "".join(seen) + rest

def lease_cases(s):
    """The Lease flux-system/mainbus-run (decision 10b): environment "lease"
    has a kubeconfig, the stub kubectl answers while s.kube/up exists."""
    import getpass
    me = f"{getpass.getuser()}@{os.uname().nodename}"
    (s.repo / "environments/lease/inventory").mkdir(parents=True)
    (s.repo / "environments/lease/inventory/environment.yml").write_text("---\n")
    (s.repo / "environments/lease/.secrets").mkdir(parents=True)
    (s.repo / "environments/lease/.secrets/kubeconfig").write_text("stub\n")
    lease, seen, after, up = (s.kube / "lease.json", s.kube / "lease-seen.json", s.kube / "lease-after.json",
                              s.kube / "up")

    # What this host's lock covers, as a run records it in the Lease
    # (cli/src/run/lock.rs, lock_key): the machine id and the lock file.
    machine_id = next((Path(f).read_text().strip() for f in ("/etc/machine-id", "/var/lib/dbus/machine-id")
                       if Path(f).is_file() and re.fullmatch(r"[0-9a-f]{32}", Path(f).read_text().strip())), "")
    this_lock = f"{machine_id}:{(s.run_dir / 'mainbus-lease.lock').resolve()}" if machine_id else ""

    def reset(api_up=True, held=None):
        for f in s.kube.iterdir():
            f.unlink()
        if api_up:
            up.write_text("")
        if held:
            holder, age, command, *taken_under = held
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(time.time() - age))
            notes = {"mainbus.hardstaq.com/command": command}
            if taken_under:
                notes["mainbus.hardstaq.com/lock"] = taken_under[0]
            lease.write_text(json.dumps({
                "apiVersion": "coordination.k8s.io/v1", "kind": "Lease",
                "metadata": {"name": "mainbus-run", "namespace": "flux-system", "resourceVersion": "7",
                             "annotations": notes},
                "spec": {"holderIdentity": holder, "acquireTime": stamp, "renewTime": stamp,
                         "leaseDurationSeconds": 300}}))

    def ran(name="up.yml"):
        return any(c.endswith(f"ansible/playbooks/{name}") for c in s.calls())

    reset(api_up=False)
    r = s.mainbus("up", "lease")
    check(r.returncode == 0 and ran() and "does not answer: this run holds the host lock only, no Lease" in r.stderr
          and s.kubectl_calls() and not any(" create " in c or " patch " in c for c in s.kubectl_calls())
          and not lease.exists(),
          f"the cluster does not answer: the run goes on with the host lock only and says so {r.stderr.strip()[-300:]}")

    reset()
    r = s.mainbus("up", "lease")
    got = json.loads(seen.read_text()) if seen.exists() else {}
    notes = got.get("metadata", {}).get("annotations", {})
    check(r.returncode == 0 and ran() and got.get("spec", {}).get("holderIdentity") == me
          and got["spec"].get("leaseDurationSeconds") == 300
          and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", got["spec"].get("renewTime", "")) is not None
          and notes.get("mainbus.hardstaq.com/command") == "mainbus up lease"
          and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", notes.get("mainbus.hardstaq.com/started", ""))
          and notes.get("mainbus.hardstaq.com/checkout") == str(s.repo)
          and any(c.endswith("create -f -") for c in s.kubectl_calls()),
          f"the cluster answers: the playbook runs holding a Lease created with kubectl create, holder {me},"
          f" the command and start time in annotations {got} {r.stderr.strip()[-300:]}")
    check(not lease.exists() and "Released the Lease flux-system/mainbus-run of lease." in r.stderr,
          "the Lease is deleted at exit")

    reset()
    r = s.mainbus("up", "lease", STUB_UV_FAIL="up.yml")
    check(r.returncode == 1 and not lease.exists(), f"a failed run exits 1 and still deletes its Lease (exit {r.returncode})")

    reset(held=("owner@elsewhere", 30, "mainbus maintain lease"))
    before = lease.read_text()
    r = s.mainbus("up", "lease")
    check(r.returncode == 1 and not ran() and lease.read_text() == before
          and re.search(r"Another controller is changing environment lease: owner@elsewhere, mainbus maintain lease, "
                        r"renewed (29|30|31)s ago", r.stderr) is not None,
          f"a Lease another host renewed 30 s ago refuses the run with holder, command and age {r.stderr.strip()[-300:]}")
    reset(held=("owner@elsewhere", 30, "mainbus maintain lease"))
    held = json.loads(lease.read_text())
    del held["spec"]["renewTime"]
    lease.write_text(json.dumps(held))
    r = s.mainbus("up", "lease")
    check(r.returncode == 1 and not ran()
          and re.search(r"Another controller is changing environment lease: owner@elsewhere, mainbus maintain lease, "
                        r"renewed (29|30|31)s ago", r.stderr) is not None,
          f"a Lease without renewTime is aged by its acquireTime, its other fields read as they are {r.stderr.strip()[-300:]}")
    r = s.mainbus("status", "lab")
    check(not s.kubectl_calls(), "status takes no lock and asks the cluster nothing")
    s.virsh_log.unlink(missing_ok=True)

    reset(held=("owner@elsewhere", 600, "mainbus maintain lease"))
    before = lease.read_text()
    r = s.mainbus("up", "lease")
    check(r.returncode == 1 and not ran() and lease.read_text() == before and "is stale" in r.stderr
          and "mainbus up -e lease ... --break-lock" in r.stderr and "its flags included" in r.stderr
          and "Type " not in r.stderr,
          f"a stale Lease (10 min) of another host refuses the run without BREAK_LOCK {r.stderr.strip()[-300:]}")
    rc, code, err = s.mainbus_confirmed("up", "lease", answer="WRONG", BREAK_LOCK="yes")
    check(rc == 1 and code is not None and not ran() and lease.read_text() == before
          and "This question cannot be skipped." in err,
          f"BREAK_LOCK=yes asks a code that cannot be skipped; a wrong answer changes nothing {err.strip()[-300:]}")
    rc, code, err = s.mainbus_confirmed("up", "lease", name="other", BREAK_LOCK="yes")
    check(rc == 1 and code is None and not ran() and lease.read_text() == before
          and "This question cannot be skipped." in err and "not the name of environment lease" in err,
          f"BREAK_LOCK=yes asks the environment's name first: a wrong one stops the run, no code, nothing changed"
          f" {err.strip()[-300:]}")
    rc, code, err = s.mainbus_confirmed("up", "lease", BREAK_LOCK="yes")
    got = json.loads(seen.read_text()) if seen.exists() else {}
    check(rc == 0 and ran() and got.get("spec", {}).get("holderIdentity") == me
          and got["metadata"].get("resourceVersion") == "8" and not lease.exists()
          and any(c.endswith("replace -f -") for c in s.kubectl_calls()),
          f"BREAK_LOCK=yes with the code replaces the stale Lease (on its resourceVersion), runs, releases it {err.strip()[-300:]}")

    if this_lock:
        reset(held=(f"someone@{os.uname().nodename}", 20, "mainbus stop lease", this_lock))
        r = s.mainbus("up", "lease")
        got = json.loads(seen.read_text()) if seen.exists() else {}
        check(r.returncode == 0 and ran() and got.get("spec", {}).get("holderIdentity") == me
              and got["metadata"]["annotations"].get("mainbus.hardstaq.com/lock") == this_lock
              and "Took over the Lease left by someone@" in r.stderr and not lease.exists(),
              f"a Lease left under this host's lock (a stop) is taken over: this run holds that lock {r.stderr.strip()[-300:]}")
    else:
        print("SKIP: no machine id on this host: the takeover of a Lease left under its lock is not checked")
    # The same hostname is not the same machine: a Lease of another machine
    # id, or of another lock file, or one that says neither (an older run),
    # is another host's.
    for under, what in ((f"{'0' * 32}:{(s.run_dir / 'mainbus-lease.lock').resolve()}", "another machine id"),
                        (f"{machine_id}:/elsewhere/mainbus-lease.lock", "another lock file"),
                        (None, "no lock annotation")):
        reset(held=(f"someone@{os.uname().nodename}", 20, "mainbus up lease", *([under] if under else [])))
        before = lease.read_text()
        r = s.mainbus("up", "lease")
        check(r.returncode == 1 and not ran() and lease.read_text() == before
              and "Another controller is changing environment lease: someone@" in r.stderr,
              f"a fresh Lease of this hostname but {what} is never taken over {r.stderr.strip()[-300:]}")

    reset()
    (s.kube / "no-namespace").write_text("")
    r = s.mainbus("up", "lease")
    check(r.returncode == 0 and ran() and "has no flux-system yet" in r.stderr,
          "a cluster without flux-system yet: the host lock only")

    # Renewal every MAINBUS_LEASE_RENEW_SECONDS, with a JSON patch that tests
    # holder and acquireTime first; a Lease gone meanwhile (a down and an up
    # under test-full) is taken again.
    reset()
    r = s.mainbus("up", "lease", MAINBUS_LEASE_RENEW_SECONDS="1", STUB_UV_SLEEP="3")
    patches = [c for c in s.kubectl_calls() if " patch lease mainbus-run --type=json -p " in c]
    check(r.returncode == 0 and patches and '"op":"test","path":"/spec/holderIdentity"' in patches[0]
          and '"op":"test","path":"/spec/acquireTime"' in patches[0]
          and '"op":"replace","path":"/spec/renewTime"' in patches[0] and (s.kube / "renewed").exists(),
          f"the Lease is renewed in the background while the run lasts ({len(patches)} renewals)")
    n = len(s.kubectl_calls())
    time.sleep(2.5)
    check(len(s.kubectl_calls()) == n, "the renewal stops with the run")
    reset()
    r = s.mainbus("up", "lease", MAINBUS_LEASE_RENEW_SECONDS="1", STUB_UV_SLEEP="4", STUB_UV_DROP_LEASE="1")
    got = json.loads(after.read_text()) if after.exists() else {}
    check(r.returncode == 0 and got.get("spec", {}).get("holderIdentity") == me and not lease.exists(),
          f"a Lease that disappears during the run is taken again by the renewal {r.stderr.strip()[-300:]}")

    # A Ctrl-C while the playbook runs: the playbook stops, the run exits
    # 130 and still releases its Lease.
    reset()
    p = s.start("up", "lease", STUB_UV_SLEEP="5")
    s.wait_for_playbook()
    os.killpg(p.pid, signal.SIGINT)
    rc = p.wait(timeout=60)
    check(rc == 130 and not lease.exists() and (s.kube / "lease-seen.json").exists(),
          f"a Ctrl-C during the playbook: the run exits 130 and releases its Lease (exit {rc})")

    # A Ctrl-C during the /readyz call (kubectl runs under timeout, in a
    # process group of its own, so the signal reaches only the frame and its
    # watcher): the run stops with 130 before the playbook, its Lease
    # released.
    reset()
    p = s.start("up", "lease", STUB_KUBECTL_READYZ_SLEEP="2")
    deadline = time.time() + 60
    while time.time() < deadline and not (s.kube / "readyz-asked").exists():
        time.sleep(0.05)
    time.sleep(0.3)
    os.killpg(p.pid, signal.SIGINT)
    rc = p.wait(timeout=60)
    check(rc == 130 and not ran() and not lease.exists(),
          f"a Ctrl-C during the Lease's /readyz check: exit 130, no playbook, no Lease left (exit {rc}, {s.calls()})")

    # SIGHUP (the terminal or the SSH session closed) during the playbook:
    # the playbook ends, the run exits 129 and releases its Lease.
    reset()
    p = s.start("up", "lease", STUB_UV_SLEEP="5")
    s.wait_for_playbook()
    os.killpg(p.pid, signal.SIGHUP)
    rc = p.wait(timeout=60)
    check(rc == 129 and not lease.exists() and (s.kube / "lease-seen.json").exists(),
          f"a SIGHUP during the playbook: the run exits 129 and releases its Lease (exit {rc})")

    # A child of the holder (test-full runs up as one) takes neither lock.
    reset()
    holder_lock = s.run_dir / "mainbus-lease.lock"
    holder = subprocess.Popen(["bash", "-c", f'exec 9<>"{holder_lock}"; flock 9; '
                               f'echo "pid $$, mainbus test-full, from x, since y" >"{holder_lock}"; echo held; exec sleep 60'],
                              stdout=subprocess.PIPE, text=True)
    try:
        holder.stdout.readline()
        r = s.mainbus("up", "lease", MAINBUS_LOCK_ENV="lease", MAINBUS_LOCK_PID=str(holder.pid))
        check(r.returncode == 0 and ran() and "Under run " in r.stderr and not s.kubectl_calls(),
              f"a child of the lock holder runs under its lock: no flock, no Lease {r.stderr.strip()[-300:]}")
        r = s.mainbus("up", "lease", MAINBUS_LOCK_ENV="lease", MAINBUS_LOCK_PID="1")
        check(r.returncode == 1 and not ran() and "Another mainbus run is changing environment lease" in r.stderr,
              "variables naming another pid than the lock file's do not get past the lock")
    finally:
        holder.kill()
        holder.wait()


def frame_cases(s):
    """The lock lives as long as the run's children (ADR-0043, amendment,
    invariant 2): a frame killed with SIGKILL while its playbook runs
    leaves the lock held by that playbook, so a second run is refused until
    the playbook has ended."""
    p = s.start("up", "local", STUB_UV_SLEEP="4")
    s.wait_for_playbook()
    p.kill()
    p.wait(timeout=30)
    r = s.mainbus("up", "local")
    check(r.returncode == 1 and not s.calls() and "Another mainbus run is changing environment local: pid " in r.stderr,
          f"a SIGKILLed run's playbook still holds the lock: a second run is refused {r.stderr.strip()[-300:]}")
    s.wait_unlocked(s.lock)
    r = s.mainbus("up", "local")
    check(r.returncode == 0 and s.calls(), f"once that playbook has ended the next run goes on {r.stderr.strip()[-300:]}")
    # A Ctrl-C at the environment's name ends the run, 130, nothing run and no code made.
    s.log.unlink(missing_ok=True)
    q = subprocess.Popen([str(s.repo / "bin/mainbus"), "down", "local"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE, text=True, env=s.env(), start_new_session=True)
    seen_q = []
    for line in q.stderr:
        seen_q.append(line)
        if "Type the environment's name to continue:" in line:
            break
    os.killpg(q.pid, signal.SIGINT)
    try:
        rc = q.wait(timeout=30)
    except subprocess.TimeoutExpired:
        os.killpg(q.pid, signal.SIGKILL)
        rc = q.wait()
    seen_q.append(q.stderr.read())
    check(rc == 130 and not s.calls() and not re.search(r"Type [A-Z]{5} to continue", "".join(seen_q)),
          f"a Ctrl-C at the environment's name: exit 130, no code shown, nothing runs (exit {rc})")
    # A Ctrl-C at the typed code's question ends the run, 130, nothing run.
    s.log.unlink(missing_ok=True)
    q = subprocess.Popen([str(s.repo / "bin/mainbus"), "down", "local"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE, text=True, env=s.env(), start_new_session=True)
    asked, code, named = False, None, False
    for line in q.stderr:
        if not named and "Type the environment's name to continue:" in line:
            named = True
            q.stdin.write("local\n")
            q.stdin.flush()
            continue
        m = re.search(r"Type ([A-Z]+) to continue:", line)
        if m:
            asked, code = True, m.group(1)
            break
    # While the question waits, the code is in no process's command line,
    # which every user of the machine can read (ps, /proc/<pid>/cmdline).
    shown = []
    for proc in Path("/proc").iterdir():
        try:
            if proc.name.isdigit() and code and code.encode() in (proc / "cmdline").read_bytes():
                shown.append(proc.name)
        except OSError:
            pass
    check(asked and not shown, f"the typed code is in no command line while the question waits ({shown})")
    os.killpg(q.pid, signal.SIGINT)
    try:
        rc = q.wait(timeout=30)
    except subprocess.TimeoutExpired:
        os.killpg(q.pid, signal.SIGKILL)
        rc = q.wait()
    q.stderr.read()
    check(asked and rc == 130 and not s.calls(), f"a Ctrl-C at the code's question: exit 130, nothing runs (exit {rc})")


def hcloud_cases(s):
    """The provider from the environment (ADR-0038): environment "cloud" has
    an hcloud section and a token file whose keys a stub sops decrypts. Each
    verb decrypts with ONE sops call only the keys it needs,
    and they reach only the playbook's environment."""
    cloud = s.repo / "environments/cloud"
    (cloud / "inventory").mkdir(parents=True)
    (cloud / "inventory/environment.yml").write_text(CLOUD_ENVIRONMENT)
    (cloud / "secrets").mkdir()
    token_file = cloud / "secrets/hcloud.sops.yaml"

    def store(*keys):
        token_file.write_text("".join(f"{k}: ENC[AES256_GCM,data:x,type:str]\n" for k in keys)
                              + "sops:\n    version: 3.13.3\n")
        dotenv.write_text("".join(f"{k}={HCLOUD_TOKENS[k]}\n" for k in keys))

    dotenv, sops_log, env_log = s.dir / "hcloud.env", s.dir / "sops.log", s.dir / "uv-env.log"
    keep_log = s.dir / "uv-env.log.keep"
    identities = s.dir / "operator-identities.txt"
    identities.write_text("# Recipient: age1yubikey1qfake\nAGE-PLUGIN-HWKEY-1FAKE\n")
    sops = s.dir / "sops"
    sops.write_text(STUB_SOPS)
    sops.chmod(0o755)
    store(*HCLOUD_TOKENS)
    hetzner = s.repo / ".collections/ansible_collections/hetzner/hcloud"
    hetzner.mkdir(parents=True)
    playbooks = s.repo / "ansible/playbooks"
    playbooks.mkdir(parents=True, exist_ok=True)
    later = ("05-reserve.yml", "07-node-image.yml", "failover.yml", "drift.yml", "hcloud-status.yml")
    for name in later:
        (playbooks / name).write_text("---\n")
    names = {v: k for k, v in HCLOUD_TOKENS.items()}
    hcloud_env = dict(SOPS=str(sops), OPERATOR_IDENTITIES=str(identities), STUB_SOPS_LOG=str(sops_log),
                      STUB_SOPS_DOTENV=str(dotenv), STUB_UV_ENV_LOG=str(env_log))

    def run(*args, typed=None, **extra):
        """typed: None runs without answering; "CODE" types the code shown
        back, anything else is typed as the answer."""
        sops_log.unlink(missing_ok=True)
        env_log.unlink(missing_ok=True)
        keep_log.unlink(missing_ok=True)
        Path(str(env_log) + ".seen").unlink(missing_ok=True)
        Path(str(s.log) + ".markers").unlink(missing_ok=True)
        if typed is not None:
            rc, _, err = s.mainbus_confirmed(*args, answer=None if typed == "CODE" else typed, **(hcloud_env | extra))
            r = subprocess.CompletedProcess(args, rc, "", err)
        else:
            r = s.mainbus(*args, **(hcloud_env | extra))
        sops_calls = sops_log.read_text().splitlines() if sops_log.exists() else []
        # Per run of the playbook: each variable holding a token's shape,
        # named by the key whose value it holds, and the token variables set
        # at all (an inherited or empty one included).
        got = []
        for line in (env_log.read_text().splitlines() if env_log.exists() else []):
            m = re.fullmatch(r"run set=(\S*) ?(.*)", line)
            pairs = dict(p.split("=", 1) for p in m[2].split())
            got.append({var: names.get(v, "?") for var, v in pairs.items()}
                       | {"set": sorted(filter(None, m[1].split(",")))})
        shown = [k for k, v in HCLOUD_TOKENS.items()
                 if v in r.stdout + r.stderr + "".join(s.calls()) + "".join(sops_calls)]
        return r, sops_calls, got, shown

    def ran_playbooks():
        return [c for c in s.calls() if "ansible-playbook" in c]

    decrypt = [f"SOPS_AGE_KEY_FILE={identities} decrypt --output-type dotenv environments/cloud/secrets/hcloud.sops.yaml"]

    # Which keys each verb gets (keys of
    # scripts/hcloud-token.py): the Write token as HCLOUD_TOKEN, for up and
    # rebuild also the servers' failover token; the Read token for status
    # and drift; none for maintain. Every one with a single decryption.
    table = [
        (("up", "cloud"), "up.yml", {"HCLOUD_TOKEN": "cluster_write",
                                     "MAINBUS_HCLOUD_FAILOVER_TOKEN": "cluster_failover"}),
        (("rebuild", "cloud", "cloud-node-2", "--force"), "rebuild.yml -e mainbus_rebuild_node=cloud-node-2",
         {"HCLOUD_TOKEN": "cluster_write", "MAINBUS_HCLOUD_FAILOVER_TOKEN": "cluster_failover"}),
        # The confirmation hcloud_teardown needs before it lifts any
        # protection, set only after the typed code or with --force.
        (("down", "cloud", "--force"), "down.yml"+NO_LOGS+" -e mainbus_down_confirmed=true", {"HCLOUD_TOKEN": "cluster_write"}),
        (("down", "cloud", "--purge", "--force"), "down.yml -e mainbus_purge=true"+NO_LOGS+" -e mainbus_down_confirmed=true",
         {"HCLOUD_TOKEN": "cluster_write"}),
        (("reserve", "cloud"), "05-reserve.yml", {"HCLOUD_TOKEN": "cluster_write"}),
        (("node-image", "cloud"), "07-node-image.yml", {"HCLOUD_TOKEN": "cluster_write"}),
        (("failover", "cloud"), "failover.yml", {"HCLOUD_TOKEN": "cluster_write"}),
        (("failover", "cloud", "cloud-node-3"), "failover.yml -e mainbus_failover_to=cloud-node-3",
         {"HCLOUD_TOKEN": "cluster_write"}),
        (("drift", "cloud"), "drift.yml", {"HCLOUD_TOKEN": "cluster_read"}),
        (("status", "cloud"), "hcloud-status.yml", {"HCLOUD_TOKEN": "cluster_read"}),
        (("hcloud-smoke", "cloud"), "hcloud-smoke.yml", {"HCLOUD_TOKEN": "cluster_write"}),
        (("maintain", "cloud"), "50-maintain.yml", {}),
    ]
    for args, tail, want in table:
        # A token in the operator's own shell never reaches a verb: only
        # what bin/mainbus decrypted for it.
        r, sops_calls, got, shown = run(*args, HCLOUD_TOKEN="inherited", MAINBUS_HCLOUD_FAILOVER_TOKEN="inherited")
        calls = [c for c in s.calls() if "ansible-playbook" in c]
        extra = "run ansible-playbook " if args[0] == "hcloud-smoke" else "run --extra hcloud ansible-playbook "
        check(r.returncode == 0 and len(calls) == 1 and calls[0].startswith(extra + "-i ansible/inventory "
                                                                            "-i environments/cloud/inventory ")
              and calls[0].endswith(f"ansible/playbooks/{tail}"),
              f"hcloud {' '.join(args)}: runs {tail} with {extra.split(' ansible')[0]} {calls} {r.stderr.strip()[-300:]}")
        check(sops_calls == (decrypt if want else []),
              f"hcloud {' '.join(args)}: {'one decryption of the whole file' if want else 'no decryption'} {sops_calls}")
        check(got == [want | {"set": sorted(want)}],
              f"hcloud {' '.join(args)}: the playbook's environment holds exactly {sorted(want.items()) or 'no token'} {got}")
        check(not shown, f"hcloud {' '.join(args)}: no token in its output, uv's or sops' arguments {shown}")
    # The Ansible variables of the operator's shell that print a module's arguments (the logs-store key
    # reaches one on its stdin) or run no task never reach a playbook of any run, whatever the verb.
    stray = {"ANSIBLE_DEBUG": "1", "ANSIBLE_VERBOSITY": "5", "ANSIBLE_LOG_VERBOSITY": "5", "ANSIBLE_NO_LOG": "false",
             "ANSIBLE_CONFIG": "/nonexistent/ansible.cfg", "ANSIBLE_RUN_TAGS": "foo", "ANSIBLE_SKIP_TAGS": "untagged",
             "ANSIBLE_ENABLE_TASK_DEBUGGER": "True", "ANSIBLE_INJECT_INVOCATION": "True",
             "ANSIBLE_DISPLAY_ARGS_TO_STDOUT": "True", "ANSIBLE_STDOUT_CALLBACK": "null",
             "ANSIBLE_DISPLAY_OK_HOSTS": "false"}
    watch = "|".join(stray)
    seen_log = Path(str(env_log) + ".seen")
    for args, _, _ in table:
        r, _, _, _ = run(*args, STUB_UV_WATCH=watch, **stray)
        seen = seen_log.read_text().splitlines() if seen_log.exists() else []
        check(r.returncode == 0 and seen == [""],
              f"hcloud {' '.join(args)}: none of {sorted(stray)} reaches the playbook {seen} {r.stderr.strip()[-200:]}")
    deployment = [run(verb, "cloud") for verb in ("reserve", "node-image", "up")]
    check(all(r.returncode == 0 for r, _, _, _ in deployment) and sum(len(c) for _, c, _, _ in deployment) == 3,
          "a deployment (reserve, node-image, up) is three decryptions: at most three hardware key PINs and touches")
    r, _, _, _ = run("status", "cloud")
    check(not (s.run_dir / "mainbus-cloud.lock").exists() or "status" not in (s.run_dir / "mainbus-cloud.lock").read_text(),
          "hcloud status takes no lock")

    # stop and start: refused, Hetzner bills stopped servers.
    for verb in ("stop", "start"):
        r, sops_calls, got, _ = run(verb, "cloud")
        check(r.returncode == 1 and not ran_playbooks() and not sops_calls and "Hetzner bills stopped servers" in r.stderr,
              f"hcloud {verb}: refused before anything runs or is decrypted {r.stderr.strip()[-200:]}")

    # The new verbs on a libvirt environment: refused.
    for verb in ("reserve", "node-image", "failover", "drift", "hcloud-smoke", "hcloud-sweep"):
        r, sops_calls, _, _ = run(verb, "lab")
        check(r.returncode == 1 and not ran_playbooks() and not sops_calls and "only on Hetzner Cloud" in r.stderr,
              f"{verb} on a libvirt environment: refused {r.stderr.strip()[-200:]}")

    # A command Hetzner Cloud does not have: refused cleanly, with what to
    # use instead, before any decryption (no PIN or touch spent on it).
    for args, name, instead in ((("failover", "cloud"), "failover.yml", "assign the Floating IP in the Hetzner Console"),
                                (("drift", "cloud"), "drift.yml", "run mainbus reserve again"),
                                (("status", "cloud"), "hcloud-status.yml", "use kubectl get nodes")):
        (playbooks / name).rename(s.dir / name)
        try:
            r, sops_calls, _, _ = run(*args)
            check(r.returncode == 1 and not ran_playbooks() and not sops_calls
                  and f"mainbus {args[0]} is not available on Hetzner Cloud: " in r.stderr and instead in r.stderr,
                  f"hcloud {args[0]} without {name}: refused, nothing decrypted {r.stderr.strip()[-200:]}")
        finally:
            (s.dir / name).rename(playbooks / name)

    # Every verb that changes the environment says which one, and its
    # provider, once it holds the lock.
    r, _, _, _ = run("reserve", "cloud")
    check(r.returncode == 0 and "mainbus reserve: environment cloud, provider hcloud." in r.stderr,
          f"a changing verb names the environment and the provider it acts on {r.stderr.strip()[-200:]}")

    r, sops_calls, _, _ = run("failover", "cloud", "node;x")
    check(r.returncode == 1 and not ran_playbooks() and not sops_calls and "not a node name" in r.stderr,
          f"failover with a target that is not a host name: refused {r.stderr.strip()[-200:]}")

    # down without --force: the code is asked before the decryption, so a
    # refused one costs no PIN or touch.
    r, sops_calls, _, _ = run("down", "cloud", typed="WRONG")
    check(r.returncode == 1 and not ran_playbooks() and not sops_calls and "Not confirmed" in r.stderr,
          f"hcloud down with a wrong code: nothing decrypted, nothing runs {r.stderr.strip()[-200:]}")
    r, sops_calls, got, _ = run("down", "cloud", typed="CODE")
    check(r.returncode == 0 and sops_calls == decrypt and got == [{"HCLOUD_TOKEN": "cluster_write", "set": ["HCLOUD_TOKEN"]}],
          f"hcloud down with the code typed back: one decryption, the Write token {sops_calls} {got}")
    check([c for c in ran_playbooks() if c.endswith("down.yml"+NO_LOGS+" -e mainbus_down_confirmed=true")] == ran_playbooks()
          and len(ran_playbooks()) == 1,
          f"hcloud down with the code typed back: the playbook is told it was confirmed {ran_playbooks()}")

    # A key the verb needs is not stored: refused before the lock, the code
    # and the decryption, with the command that stores it.
    store("cluster_write", "backup_write")
    r, sops_calls, _, _ = run("up", "cloud")
    check(r.returncode == 1 and not ran_playbooks() and not sops_calls
          and "No Hetzner token cluster_failover in environments/cloud/secrets/hcloud.sops.yaml" in r.stderr
          and "mainbus hcloud-token-set -e cloud --project cluster --kind failover" in r.stderr,
          f"hcloud up without cluster_failover: refused with how to store it {r.stderr.strip()[-300:]}")
    r, sops_calls, _, _ = run("drift", "cloud")
    check(r.returncode == 1 and not sops_calls and "mainbus hcloud-token-set -e cloud --project cluster --kind read" in r.stderr,
          f"hcloud drift without cluster_read: refused {r.stderr.strip()[-200:]}")
    r, sops_calls, got, _ = run("reserve", "cloud")
    check(r.returncode == 0 and sops_calls == decrypt and got == [{"HCLOUD_TOKEN": "cluster_write", "set": ["HCLOUD_TOKEN"]}],
          f"hcloud reserve needs only cluster_write {got}")
    store(*HCLOUD_TOKENS)

    # A stored value of the wrong shape: refused, not shown, nothing runs.
    dotenv.write_text(f"cluster_write={HCLOUD_TOKENS['cluster_write'][:40]}\\n{HCLOUD_TOKENS['cluster_write'][40:]}\n"
                      f"cluster_failover={HCLOUD_TOKENS['cluster_failover']}\n")
    r, sops_calls, _, _ = run("up", "cloud")
    check(r.returncode == 1 and not ran_playbooks() and "cluster_write" in r.stderr and "not 64 letters and digits" in r.stderr
          and HCLOUD_TOKENS["cluster_write"][:40] not in r.stderr,
          f"hcloud up with a token of the wrong shape: refused, not shown {r.stderr.strip()[-200:]}")
    store(*HCLOUD_TOKENS)
    r, sops_calls, _, _ = run("up", "cloud", STUB_SOPS_FAIL="1")
    check(r.returncode == 1 and not ran_playbooks() and len(sops_calls) == 1 and "Could not decrypt" in r.stderr,
          f"hcloud up when sops cannot decrypt: nothing runs {r.stderr.strip()[-200:]}")
    r, sops_calls, _, _ = run("up", "cloud", OPERATOR_IDENTITIES=str(s.dir / "none.txt"))
    check(r.returncode == 1 and not ran_playbooks() and not sops_calls and "No operator identities" in r.stderr,
          f"hcloud up without the identities file: refused {r.stderr.strip()[-200:]}")

    # The collection the provider plays use, from mainbus deps.
    hetzner.rename(s.dir / "hcloud-collection")
    try:
        r, sops_calls, _, _ = run("up", "cloud")
        check(r.returncode == 1 and not ran_playbooks() and not sops_calls and "mainbus deps" in r.stderr,
              f"hcloud up without the hetzner.hcloud collection: refused {r.stderr.strip()[-200:]}")
        # Before the typed code: a run that would be refused never asks for it.
        for args in (("down", "cloud"), ("rebuild", "cloud", "cloud-node-2")):
            r, sops_calls, _, _ = run(*args)
            check(r.returncode == 1 and not ran_playbooks() and not sops_calls and "mainbus deps" in r.stderr
                  and "Type " not in r.stderr,
                  f"hcloud {args[0]} without the collection: refused before the code {r.stderr.strip()[-200:]}")
    finally:
        (s.dir / "hcloud-collection").rename(hetzner)

    logs_bucket_cases(s, run, ran_playbooks, decrypt, keep_log, token_file)

    # One provider per environment.
    (s.repo / "environments/both/inventory").mkdir(parents=True)
    (s.repo / "environments/both/inventory/environment.yml").write_text(
        LAB_ENVIRONMENT + "      hcloud:\n        location: hel1\n")
    r, sops_calls, _, _ = run("up", "both")
    check(r.returncode == 1 and not ran_playbooks() and "both a libvirt and an hcloud section" in r.stderr,
          f"an environment with both providers: refused {r.stderr.strip()[-200:]}")

    # libvirt stays as it was: its extra, no decryption, no token.
    r, sops_calls, got, _ = run("up", "lab", HCLOUD_TOKEN="inherited")
    calls = [c for c in s.calls() if "ansible-playbook" in c]
    check(r.returncode == 0 and calls and calls[0].startswith("run --extra libvirt ansible-playbook ")
          and not sops_calls and got == [{"set": []}],
          f"libvirt up: --extra libvirt, nothing decrypted, no Hetzner token in its environment {calls} {got}")

    r, _, _, _ = run("up", "lab", STUB_UV_WATCH=watch, **stray)
    seen = seen_log.read_text().splitlines() if seen_log.exists() else []
    check(r.returncode == 0 and seen == [""],
          f"libvirt up: none of {sorted(stray)} reaches the playbook either {seen} {r.stderr.strip()[-200:]}")

    code = under_test.frame_source()
    # One decryption call per provider module (hcloud.rs, and aws.rs since
    # ADR-0046), and none anywhere else.
    decrypts = {f.name: f.read_text().count('"decrypt", "--output-type", "dotenv"')
                for f in sorted((under_test.ROOT / "cli/src/run").glob("*.rs"))}
    decrypts = {k: v for k, v in decrypts.items() if v}
    check("exec-env" not in code and "--extract" not in code
          and code.count('"decrypt"') == code.count('"decrypt", "--output-type", "dotenv"')
          and decrypts == {"aws.rs": 1, "hcloud.rs": 1},
          f"the frame never runs sops exec-env (it exports every key) nor one --extract per key; one decryption per provider module {decrypts}")
    for args, frame in ((("reserve", "-e", "cloud"), ["reserve", "cloud"]),
                        (("node-image", "-e", "cloud"), ["node-image", "cloud"]),
                        (("drift", "-e", "cloud"), ["drift", "cloud"]),
                        (("failover", "-e", "cloud"), ["failover", "cloud"]),
                        (("failover", "-e", "cloud", "--to", "cloud-2"), ["failover", "cloud", "cloud-2"])):
        got = s.planned(*args)
        check(got == frame and f"\n  {args[0]} " in subprocess.run([str(s.repo / "bin/mainbus"), "--help"],
                                                                  capture_output=True, text=True,
                                                                  env=s.env()).stdout,
              f"mainbus {' '.join(args)}: runs the frame's {' '.join(frame)}, and a help line {got}")


def logs_bucket_cases(s, run, ran_playbooks, decrypt, keep_log, token_file):
    """mainbus purge --logs-bucket
    (https://docs.hardstaq.com/mainbus/hcloud.html#mainbus-down-and-mainbus-purge):
    the facts playbook runs under the lock before the typed code, with no
    Hetzner token and no kept remote files; then the code, never skipped;
    then down.yml with the one decryption. Every refusal of the CLI runs
    nothing, takes no lock, decrypts nothing and asks nothing."""
    for name, stage in (("cloudpre", "pre"), ("cloudprod", "prod"), ("cloudnostage", None)):
        d = s.repo / f"environments/{name}"
        (d / "inventory").mkdir(parents=True)
        body = CLOUD_ENVIRONMENT.replace("      stage: lab\n", f"      stage: {stage}\n" if stage else "")
        (d / "inventory/environment.yml").write_text(body)
        (d / "secrets").mkdir()
        (d / "secrets/hcloud.sops.yaml").write_text(token_file.read_text())
    keep = {"ANSIBLE_KEEP_REMOTE_FILES": "1", "HCLOUD_TOKEN": "inherited"}
    facts_end = "ansible/playbooks/logs-bucket.yml"

    def lock_text(env):
        """What the environment's lock file says (it stays after a run; a run
        that takes the lock writes who holds it)."""
        lock = s.run_dir / f"mainbus-{env}.lock"
        return lock.read_text() if lock.exists() else None

    # The code typed back: the facts, then down.yml, one decryption.
    r, sops_calls, got, shown = run("down", "cloud", "--purge", "--logs-bucket", typed="CODE", **keep)
    calls = ran_playbooks()
    check(r.returncode == 0 and len(calls) == 2 and calls[0].endswith(facts_end + FACTS_PRE + "false")
          and calls[1].endswith("ansible/playbooks/down.yml -e mainbus_purge=true -e mainbus_purge_logs_bucket=true"
                                " -e mainbus_purge_logs_bucket_pre=false -e mainbus_down_confirmed=true"),
          f"purge --logs-bucket with the code: logs-bucket.yml, then down.yml with the options and the confirmation {calls} {r.stderr.strip()[-300:]}")
    check(calls and "-i environments/cloud/inventory " in calls[0] and calls[0].endswith(facts_end + FACTS_PRE + "false"),
          f"purge --logs-bucket: the facts playbook has only the pre permission, stated false (no stage flag, no code) {calls}")
    check(sops_calls == decrypt, f"purge --logs-bucket: ONE decryption for the whole run (one hardware key PIN and touch) {sops_calls}")
    check(got == [{"set": []}, {"HCLOUD_TOKEN": "cluster_write", "set": ["HCLOUD_TOKEN"]}],
          f"purge --logs-bucket: the facts playbook has no token at all, down.yml the Write token {got}")
    kept = keep_log.read_text().splitlines() if keep_log.exists() else []
    check(kept == ["keep=unset", "keep=unset"],
          f"purge --logs-bucket: ANSIBLE_KEEP_REMOTE_FILES reaches neither playbook, the facts one included {kept}")
    check(not shown, "purge --logs-bucket: no token in its output")
    check("THE LOGS BUCKET shown above, every object in it (never the backup bucket)" in r.stderr
          and "This question cannot be skipped." in r.stderr and "To skip this question" not in r.stderr,
          f"purge --logs-bucket: the code names the bucket, and cannot be skipped {r.stderr.strip()[-400:]}")

    # The pre flag goes on to the facts and to down.yml, after the option.
    r, sops_calls, got, _ = run("down", "cloudpre", "--purge", "--logs-bucket", "--logs-bucket-pre", typed="CODE")
    calls = ran_playbooks()
    check(r.returncode == 0 and len(calls) == 2
          and calls[0].endswith(f"{facts_end} -e mainbus_purge_logs_bucket_pre=true")
          and calls[1].endswith("down.yml -e mainbus_purge=true -e mainbus_purge_logs_bucket=true"
                                " -e mainbus_purge_logs_bucket_pre=true -e mainbus_down_confirmed=true")
          and len(sops_calls) == 1,
          f"purge --logs-bucket --logs-bucket-pre on stage pre runs {calls} {r.stderr.strip()[-300:]}")
    r, sops_calls, got, _ = run("down", "cloud", "--purge", "--delete-age-key", "--logs-bucket", typed="CODE")
    calls = ran_playbooks()
    check(r.returncode == 0 and len(calls) == 2 and "-e mainbus_purge_age_key=true -e mainbus_purge_logs_bucket=true" in calls[1]
          and "THE AGE KEY AND THE LOGS BUCKET" in r.stderr,
          f"purge --delete-age-key --logs-bucket: both are asked, the code says both {calls} {r.stderr.strip()[-300:]}")

    # A wrong code: the facts were shown, nothing else ran, nothing decrypted.
    r, sops_calls, got, _ = run("down", "cloud", "--purge", "--logs-bucket", typed="WRONG")
    calls = ran_playbooks()
    check(r.returncode == 1 and len(calls) == 1 and calls[0].endswith(facts_end + FACTS_PRE + "false") and not sops_calls
          and "Not confirmed" in r.stderr,
          f"purge --logs-bucket with a wrong code: only the facts ran, nothing decrypted {calls} {r.stderr.strip()[-200:]}")

    # The facts fail (a refusal of the store, a key that does not decrypt): no question, no down.yml, no decryption.
    r, sops_calls, got, _ = run("down", "cloud", "--purge", "--logs-bucket", typed="CODE", STUB_UV_FAIL="logs-bucket.yml")
    calls = ran_playbooks()
    check(r.returncode == 1 and len(calls) == 1 and calls[0].endswith(facts_end + FACTS_PRE + "false") and not sops_calls
          and "Type " not in r.stderr,
          f"purge --logs-bucket with failing facts: no question, no down.yml, nothing decrypted {calls} {r.stderr.strip()[-200:]}")

    # Positive evidence, not an exit code: ansible-playbook exits 0 having run no
    # task (an inherited ANSIBLE_RUN_TAGS or ANSIBLE_SKIP_TAGS, no host in the
    # hypervisor group), and then nothing was shown and nothing was deleted. Each
    # playbook is handed a marker file in a private directory of this run, and
    # only the facts tasks and only the completed delete write it; the CLI asks
    # for the code only after the first, and reports the purge done only after
    # the second.
    seen_log = Path(str(keep_log)[:-len(".keep")] + ".seen")
    markers_log = Path(str(s.log) + ".markers")
    no_task = "mainbus purge --logs-bucket: the playbook ran no task on the logs bucket"
    r, sops_calls, _, _ = run("down", "cloud", "--purge", "--logs-bucket", typed="CODE")
    marks = markers_log.read_text().splitlines() if markers_log.exists() else []
    check(r.returncode == 0 and len(marks) == 2 and marks[0] != marks[1]
          and Path(marks[0]).parent == Path(marks[1]).parent and not Path(marks[0]).parent.exists()
          and "DELETED the logs bucket the-logs-bucket" in r.stderr,
          f"purge --logs-bucket: a marker file of its own for each playbook, in a directory of this run that is gone "
          f"after it, and the closing text says what happened to the bucket {marks} {r.stderr.strip()[-300:]}")
    r, sops_calls, _, _ = run("down", "cloud", "--purge", "--logs-bucket", typed="CODE", STUB_MARKER_DELETE_STATE="absent")
    check(r.returncode == 0 and "The logs bucket the-logs-bucket was already absent" in r.stderr
          and "DELETED the logs bucket" not in r.stderr,
          f"purge --logs-bucket of a bucket that was absent says so {r.stderr.strip()[-300:]}")
    r, sops_calls, _, _ = run("down", "cloud", "--purge", "--logs-bucket", typed="CODE", STUB_UV_NO_TASK="logs-bucket.yml")
    calls = ran_playbooks()
    check(r.returncode == 1 and len(calls) == 1 and not sops_calls and "Type " not in r.stderr and no_task in r.stderr
          and "Nothing was deleted" in r.stderr and "DELETED the logs bucket" not in r.stderr,
          f"purge --logs-bucket whose facts playbook ran no task (exit 0, no marker): refused, no code asked, "
          f"nothing decrypted {calls} {r.stderr.strip()[-300:]}")
    r, sops_calls, _, _ = run("down", "cloud", "--purge", "--logs-bucket", typed="CODE", STUB_UV_NO_TASK="down.yml")
    check(r.returncode == 1 and len(ran_playbooks()) == 2 and no_task in r.stderr
          and "DELETED the logs bucket" not in r.stderr and "was already absent" not in r.stderr,
          f"purge --logs-bucket whose down.yml ran no task (exit 0, no marker): not reported done {r.stderr.strip()[-300:]}")
    # An inherited ANSIBLE_SKIP_TAGS or ANSIBLE_RUN_TAGS (which a real ansible-playbook obeys, and then
    # runs nothing) never reaches either playbook, and so does not stop the run; and were one to reach it,
    # the missing marker above would refuse the run.
    tags = {"ANSIBLE_SKIP_TAGS": "untagged", "ANSIBLE_RUN_TAGS": "foo", "STUB_UV_WATCH": "ANSIBLE_(SKIP|RUN)_TAGS"}
    r, sops_calls, _, _ = run("down", "cloud", "--purge", "--logs-bucket", typed="CODE", **tags)
    seen = seen_log.read_text().splitlines() if seen_log.exists() else []
    check(r.returncode == 0 and seen == ["", ""] and "DELETED the logs bucket the-logs-bucket" in r.stderr,
          f"purge --logs-bucket with ANSIBLE_SKIP_TAGS and ANSIBLE_RUN_TAGS in the environment: neither reaches a "
          f"playbook, so both run their tasks {seen} {r.stderr.strip()[-300:]}")
    # A marker that does not say this environment, this bucket, or this phase and a state it may have:
    # refused, the same as no marker. The facts' marker is checked before the code, the delete's before "done".
    bad = [
        ({"STUB_MARKER_ENV": "other"}, 1, "names environment other, not cloud"),
        ({"STUB_MARKER_FACTS_STATE": "maybe"}, 1, "state maybe"),
        ({"STUB_MARKER_PHASE": "delete"}, 1, "is not the facts' marker"),
        ({"STUB_MARKER_PHASE": "facts"}, 2, "is not the delete's marker"),
        ({"STUB_MARKER_DELETE_STATE": "present"}, 2, "state present"),
        ({"STUB_MARKER_DELETE_BUCKET": "another-bucket"}, 2, "names bucket another-bucket, not the-logs-bucket"),
    ]
    for extra, ran, why in bad:
        r, sops_calls, _, _ = run("down", "cloud", "--purge", "--logs-bucket", typed="CODE", **extra)
        check(r.returncode == 1 and len(ran_playbooks()) == ran and why in r.stderr
              and "DELETED the logs bucket" not in r.stderr and ("Type " not in r.stderr) == (ran == 1),
              f"purge --logs-bucket with a marker that is wrong {extra}: refused ({why}), "
              f"{'no code asked' if ran == 1 else 'not reported done'} {r.stderr.strip()[-300:]}")

    # Every refusal of the CLI: before the lock, the code and the decryption.
    refusals = [
        (("down", "cloud", "--logs-bucket"), "cloud", "--logs-bucket only goes with --purge"),
        (("down", "cloud", "--purge", "--logs-bucket-pre"), "cloud", "--logs-bucket-pre only goes with --logs-bucket"),
        (("down", "cloud", "--purge", "--logs-bucket", "--force"), "cloud", "--force does not go with --logs-bucket"),
        (("down", "local", "--purge", "--logs-bucket"), "local", "Hetzner Cloud only"),
        (("down", "lab", "--purge", "--logs-bucket"), "lab", "Hetzner Cloud only"),
        (("down", "cloudprod", "--purge", "--logs-bucket"), "cloudprod", "refused on stage prod"),
        (("down", "cloudprod", "--purge", "--logs-bucket", "--logs-bucket-pre"), "cloudprod", "refused on stage prod"),
        (("down", "cloudnostage", "--purge", "--logs-bucket", "--logs-bucket-pre"), "cloudnostage", "refused on stage prod"),
        (("down", "cloudpre", "--purge", "--logs-bucket"), "cloudpre", "also needs --logs-bucket-pre"),
    ]
    for args, env, why in refusals:
        before = lock_text(env)
        r, sops_calls, _, _ = run(*args, typed="CODE")
        check(r.returncode == 1 and not ran_playbooks() and not sops_calls and why in r.stderr and "Type " not in r.stderr
              and lock_text(env) == before,
              f"{' '.join(args)}: refused before the lock, the code and the decryption ({why}) {r.stderr.strip()[-300:]}")

    # What else is as it was: plain purge and libvirt do not know the option.
    r, sops_calls, _, _ = run("down", "cloud", "--purge", "--force")
    check(r.returncode == 0 and [c for c in ran_playbooks()] and len(ran_playbooks()) == 1
          and ran_playbooks()[0].endswith("down.yml -e mainbus_purge=true"+NO_LOGS+" -e mainbus_down_confirmed=true"),
          f"a plain hcloud purge: one playbook, no logs bucket {ran_playbooks()}")
    r = s.mainbus("down", "lab", "--purge", "--force")
    check(r.returncode == 0 and len(ran_playbooks()) == 1 and ran_playbooks()[0].endswith("down.yml -e mainbus_purge=true"+NO_LOGS),
          f"a libvirt purge: one playbook, both permissions stated false {ran_playbooks()}")
    # Both permissions are stated on every run, flag or not, libvirt included: an extra var beats a group_vars
    # or inventory entry, which would otherwise turn the delete on (or make a plain down stop) by itself.
    for args, want in ((("down", "cloud", "--force"), "down.yml" + NO_LOGS + " -e mainbus_down_confirmed=true"),
                       (("down", "cloud", "--purge", "--force"),
                        "down.yml -e mainbus_purge=true" + NO_LOGS + " -e mainbus_down_confirmed=true"),
                       (("purge", "-e", "cloud", "--force"),
                        "down.yml -e mainbus_purge=true" + NO_LOGS + " -e mainbus_down_confirmed=true"),
                       (("down", "lab", "--force"), "down.yml" + NO_LOGS),
                       (("purge", "-e", "lab", "--force"), "down.yml -e mainbus_purge=true" + NO_LOGS)):
        r = run(*args)[0] if "cloud" in args else s.mainbus(*args)
        check(r.returncode == 0 and len(ran_playbooks()) == 1 and ran_playbooks()[0].endswith(want)
              and ran_playbooks()[0].count("mainbus_purge_logs_bucket=true") == 0
              and ran_playbooks()[0].count("mainbus_purge_logs_bucket_pre=true") == 0,
              f"{' '.join(args)}: both permissions of the logs bucket stated false {ran_playbooks()} {r.stderr.strip()[-200:]}")
    r, sops_calls, _, _ = run("down", "cloud", "--purge", "--logs-bucket", typed="CODE")
    check(r.returncode == 0 and ran_playbooks()[-1].count("mainbus_purge_logs_bucket=true") == 1
          and ran_playbooks()[-1].count("mainbus_purge_logs_bucket_pre=false") == 1
          and ran_playbooks()[-1].count("mainbus_purge_logs_bucket_pre=true") == 0,
          f"--logs-bucket alone: the permission true, the pre permission stated false {ran_playbooks()}")
    for args, want in ((("purge", "-e", "cloud", "--logs-bucket", "--logs-bucket-pre"),
                        ["down", "cloud", "--purge", "--logs-bucket", "--logs-bucket-pre"]),
                       (("purge", "-e", "cloud", "--logs-bucket"), ["down", "cloud", "--purge", "--logs-bucket"]),
                       (("purge", "-e", "cloud", "--delete-age-key", "--logs-bucket", "--force"),
                        ["down", "cloud", "--purge", "--delete-age-key", "--logs-bucket", "--force"]),
                       (("purge", "-e", "cloud"), ["down", "cloud", "--purge"])):
        got = s.planned(*args)
        check(got == want, f"mainbus {' '.join(args)}: runs the frame's {' '.join(want)} {got}")
    help_text = subprocess.run([str(s.repo / "bin/mainbus"), "purge", "--help"], capture_output=True, text=True,
                               env=s.env()).stdout
    check("--logs-bucket " in help_text and "--logs-bucket-pre" in help_text, "purge --help lists both options")


def prod_cases(s):
    """Stage prod (ADR-0027): down, purge and rebuild ignore --force and
    name PRODUCTION and the domain; deleting the age key also needs
    MAINBUS_CONFIRM_PROD=<env>; maintain and rebuild pass a reason for
    working outside the maintenance window (ADR-0032) to the preflight."""
    (s.repo / "environments/prodenv/inventory").mkdir(parents=True)
    (s.repo / "environments/prodenv/inventory/environment.yml").write_text(PROD_ENVIRONMENT)
    lock = s.run_dir / "mainbus-prodenv.lock"

    def playbooks():
        return [c for c in s.calls() if "ansible-playbook" in c]

    r = s.mainbus("down", "prodenv", "--force")
    check(r.returncode == 1 and not playbooks() and "Not confirmed" in r.stderr
          and "--force is ignored on PRODUCTION environment prodenv (shop.example.test)" in r.stderr
          and "mainbus down DESTROYS PRODUCTION environment prodenv (shop.example.test): its VMs" in r.stderr
          and "This question cannot be skipped." in r.stderr and "To skip this question" not in r.stderr,
          f"down --force on prod still asks the code, naming PRODUCTION and the domain {r.stderr.strip()[-400:]}")
    rc, code, err = s.mainbus_confirmed("down", "prodenv", "--force", name="shop")
    check(rc == 1 and code is None and not playbooks() and "not the name of environment prodenv" in err
          and "--force is ignored on PRODUCTION" in err,
          f"down --force on prod asks the environment's name too: a wrong one stops the run {err.strip()[-300:]}")
    rc, code, err = s.mainbus_confirmed("down", "prodenv", "--force")
    check(rc == 0 and code is not None and len(playbooks()) == 1 and playbooks()[0].endswith("ansible/playbooks/down.yml"+NO_LOGS),
          f"down on prod with the code typed back runs down.yml {playbooks()} {err.strip()[-200:]}")
    lock.unlink(missing_ok=True)
    for confirm in (None, "other", "PRODENV"):
        extra = {} if confirm is None else {"MAINBUS_CONFIRM_PROD": confirm}
        r = s.mainbus("down", "prodenv", "--purge", "--delete-age-key", "--force", **extra)
        check(r.returncode == 1 and not playbooks() and "Type " not in r.stderr and not lock.exists()
              and "MAINBUS_CONFIRM_PROD=prodenv mainbus purge -e prodenv --delete-age-key" in r.stderr,
              f"purge DELETE_AGE_KEY on prod with MAINBUS_CONFIRM_PROD={confirm}: refused before the lock and the code"
              f" {r.stderr.strip()[-300:]}")
    r = s.mainbus("down", "prodenv", "--purge", "--delete-age-key", "--force", MAINBUS_CONFIRM_PROD="prodenv")
    check(r.returncode == 1 and not playbooks() and "Not confirmed" in r.stderr and "AND THE AGE KEY" in r.stderr,
          f"purge DELETE_AGE_KEY on prod with MAINBUS_CONFIRM_PROD still asks the code {r.stderr.strip()[-300:]}")
    rc, code, err = s.mainbus_confirmed("down", "prodenv", "--purge", "--delete-age-key", MAINBUS_CONFIRM_PROD="prodenv")
    check(rc == 0 and code is not None and len(playbooks()) == 1
          and playbooks()[0].endswith("down.yml -e mainbus_purge=true -e mainbus_purge_age_key=true"+NO_LOGS),
          f"purge DELETE_AGE_KEY on prod with MAINBUS_CONFIRM_PROD and the code runs {playbooks()} {err.strip()[-200:]}")
    r = s.mainbus("down", "local", "--purge", "--delete-age-key", "--force")
    check(r.returncode == 0 and "MAINBUS_CONFIRM_PROD" not in r.stderr, "the lab needs no MAINBUS_CONFIRM_PROD")

    r = s.mainbus("rebuild", "prodenv", "prod-node-2", "--force")
    check(r.returncode == 1 and not playbooks() and "Not confirmed" in r.stderr
          and "--force is ignored on PRODUCTION" in r.stderr
          and "mainbus rebuild DESTROYS node prod-node-2 of PRODUCTION environment prodenv (shop.example.test)" in r.stderr
          and "This question cannot be skipped." in r.stderr,
          f"rebuild --force on prod still asks the code {r.stderr.strip()[-300:]}")
    rc, code, err = s.mainbus_confirmed("rebuild", "prodenv", "prod-node-2", "--reason", 'disk "sdb" failing',
                                        "-e", "mainbus_prod_accept_storage_replicas=true")
    check(rc == 0 and code is not None and len(playbooks()) == 1
          and playbooks()[0].endswith('rebuild.yml -e mainbus_rebuild_node=prod-node-2'
                                      ' -e {"mainbus_maintenance_reason":"disk \\"sdb\\" failing"}'
                                      ' -e mainbus_prod_accept_storage_replicas=true'),
          f"rebuild on prod with the code passes the reason as JSON and the -e flags {playbooks()} {err.strip()[-200:]}")
    for args in (("--reason",), ("--reason", "two\nlines"), ("--reason", "  "), ("-e",)):
        r = s.mainbus("rebuild", "local", "mainbus-node-2", "--force", *args)
        check(r.returncode == 1 and not playbooks(), f"rebuild {' '.join(args)!r}: refused {r.stderr.strip()[-200:]}")
    r = s.mainbus("maintain", "prodenv", "--reason", "CVE-2026-0001")
    check(r.returncode == 0 and len(playbooks()) == 1
          and playbooks()[0].endswith('50-maintain.yml -e {"mainbus_maintenance_reason":"CVE-2026-0001"}'),
          f"maintain --reason passes the reason to the preflight {playbooks()}")
    r = s.mainbus("maintain", "prodenv", "--reason", "a\tb")
    check(r.returncode == 1 and not playbooks(), "maintain --reason with a control character: refused")
    r = s.mainbus("maintain", "local", "-e", "x=1")
    check(r.returncode == 0 and playbooks() and playbooks()[0].endswith("50-maintain.yml -e x=1"),
          f"maintain passes its other arguments to the playbook as before {playbooks()}")


def code_ref_cases(s):
    """MAINBUS_CODE_REF (ADR-0040): the code's ref for one run, on stage lab
    and pre only, a branch or a tag, as mainbus_code; an environment
    without a code section is refused (the single-source mode is gone), and
    so is the old name MAINBUS_FLUX_REF."""
    two = s.repo / "environments/twosrc/inventory"
    two.mkdir(parents=True)
    (two / "environment.yml").write_text(LAB_ENVIRONMENT.replace("libvirt:", "code:\n        url: ssh://git@github.com/"
                                                                 "hardstaq/mainbus.git\n        ref: refs/heads/master\n"
                                                                 "      libvirt:", 1))
    (s.repo / "environments/prodenv/inventory").mkdir(parents=True, exist_ok=True)
    (s.repo / "environments/prodenv/inventory/environment.yml").write_text(PROD_ENVIRONMENT)
    groups = yaml.safe_load((ROOT / "ansible/inventory/group_vars/all.yml").read_text())

    def sent():
        out = []
        for c in s.calls():
            if "ansible-playbook" in c:
                m = re.search(r" -e (\{.*\}\})", c)
                out.append(json.loads(m.group(1)) if m else None)
        return out

    r = s.mainbus("maintain", "twosrc", MAINBUS_CODE_REF="refs/heads/feature/x")
    check(r.returncode == 0 and sent() == [{"mainbus_code": dict(groups["mainbus_code"], ref="refs/heads/feature/x")}]
          and "Flux reads the code at refs/heads/feature/x (MAINBUS_CODE_REF)" in r.stderr,
          f"MAINBUS_CODE_REF, a branch: mainbus_code with that branch {sent()} {r.stderr.strip()[-300:]}")
    r = s.mainbus("maintain", "twosrc", MAINBUS_CODE_REF="refs/tags/v0.1.0-rc.1")
    check(r.returncode == 0 and sent() == [{"mainbus_code": dict(groups["mainbus_code"], ref="refs/tags/v0.1.0-rc.1")}],
          f"MAINBUS_CODE_REF on two sources: mainbus_code with that tag, the rest as group_vars has it {sent()}"
          f" {r.stderr.strip()[-300:]}")
    for env, extra, says in (
            ("local", {"MAINBUS_CODE_REF": "refs/heads/feature/x"}, "MAINBUS_CODE_REF needs the code section"),
            ("twosrc", {"MAINBUS_CODE_REF": "master"}, "must be refs/heads/<branch> or refs/tags/<tag>"),
            ("twosrc", {"MAINBUS_CODE_REF": "refs/heads/a..b"}, "must be refs/heads/<branch> or refs/tags/<tag>"),
            ("twosrc", {"MAINBUS_FLUX_REF": "refs/heads/x"}, "MAINBUS_FLUX_REF is gone: set MAINBUS_CODE_REF"),
            ("prodenv", {"MAINBUS_CODE_REF": "refs/tags/v0.1.0"}, "is for stage lab and pre only")):
        r = s.mainbus("maintain", env, **extra)
        check(r.returncode != 0 and not sent() and says in r.stderr,
              f"{env} with {extra}: refused, nothing runs ({says}) {r.stderr.strip()[-300:]}")


def locate_cases(s):
    """Where an environment is (scripts/mainbus_locate.py,
    https://docs.hardstaq.com/mainbus/environments.html#choosing-the-environment):
    the registry, its refusals, a name no
    registered repository has, and which verbs take MAINBUS_ENV. Every repository here is a
    throwaway one; the registry file is under the test's own HOME."""
    data = s.dir / "data"

    def environment(repo, name, body=LAB_ENVIRONMENT):
        inv = repo / "environments" / name / "inventory"
        inv.mkdir(parents=True, exist_ok=True)
        (inv / "environment.yml").write_text(body)
        return repo / "environments" / name

    def playbooks():
        return [c for c in s.calls() if "ansible-playbook" in c]

    # An environment repository outside the code checkout: its inventory,
    # secrets and clusters/ are there, the code's ansible/inventory stays.
    outside = environment(data, "outside")
    (outside / ".secrets").mkdir()
    (outside / ".secrets/age.key").write_text("fake\n")
    r = s.mainbus("down", "outside", "--purge", "--force", MAINBUS_REPOS=str(data))
    check(r.returncode == 0 and playbooks() and playbooks()[0].startswith(
        f"run --extra libvirt ansible-playbook -i ansible/inventory -i {outside}/inventory ")
          and f"KEPT the age key {outside}/.secrets/age.key." in r.stdout
          and f"every *.sops.yaml under {data}/clusters/outside/" in r.stdout and "WARNING" not in r.stderr,
          f"a data root outside the code dir: its inventory and age key from there {playbooks()} {r.stderr[-300:]}")
    r = s.mainbus("locate", "outside", "--json", MAINBUS_REPOS=str(data))
    got = json.loads(r.stdout) if r.returncode == 0 else {}
    check(got.get("data_root") == str(data) and got.get("code_dir") == str(s.repo)
          and got.get("kubeconfig") == f"{outside}/.secrets/kubeconfig" and "legacy" not in got
          and got.get("stage") == "lab" and got.get("provider") == "libvirt" and got.get("release") == "v0.1.0",
          f"locate --json: the data root is the environment repository, the code dir this checkout {got}")
    r = s.mainbus("locate", "outside", "--sh", MAINBUS_REPOS=str(data))
    check(r.returncode == 0 and f"export MAINBUS_ENV=outside MAINBUS_ENV_DIR={outside} MAINBUS_DATA_ROOT={data} "
          f"MAINBUS_SECRETS_DIR={outside}/.secrets MAINBUS_CODE_DIR={s.repo}" in r.stdout,
          f"locate --sh exports the five variables bin/mainbus passes on {r.stdout[-400:]}")
    # The stable interface tools outside MainBus read (README.md, "Tools
    # outside MainBus"; mainbus locate --help): these fields, in this order,
    # the lock where the run lock is. A field may be added here; none is
    # renamed or removed without a release note.
    stable = ["name", "repo", "data_root", "env_dir", "inventory", "secrets_dir", "kubeconfig", "ca", "age_key",
              "wg_conf", "wg_iface", "domain", "provider", "stage", "release", "flux_url", "flux_ref", "code_url",
              "code_ref", "code_dir", "bin_dir", "log_dir", "lock", "identities", "example"]
    check(list(got) == stable and got.get("lock") == f"{s.run_dir}/mainbus-outside.lock"
          and got.get("example") is False,
          f"locate --json: the stable fields, in order, the run lock in MAINBUS_LOCK_DIR {list(got)}")
    r = s.mainbus("locate", "outside", "--field", "stage", "--field", "lock", MAINBUS_REPOS=str(data))
    check(r.returncode == 0 and r.stdout == f"lab\n{s.run_dir}/mainbus-outside.lock\n",
          f"locate --field: one value per line, in the order asked {r.stdout!r} {r.stderr[-200:]}")
    r = s.mainbus("locate", "outside", "--sh", MAINBUS_REPOS=str(data))
    check(r.returncode == 0 and r.stdout.splitlines()[:len(stable)] == [
              ln for ln in r.stdout.splitlines() if ln.startswith("locate_")]
          and [ln.split("=", 1)[0] for ln in r.stdout.splitlines()[:len(stable)]] == [f"locate_{f}" for f in stable],
          f"locate --sh: locate_<field>=<value>, the stable fields in order {r.stdout[:300]}")
    r = s.mainbus("locate", "nowhere", "--json", MAINBUS_REPOS=str(data))
    check(r.returncode == 2 and r.stdout == "", f"locate of an unknown environment: exit 2, nothing on stdout {r}")
    r = s.mainbus("env", "outside", MAINBUS_REPOS=str(data))
    bin_v = s.dir / "home/.cache/mainbus/bin/v0.1.0"
    check(r.stdout == f"export KUBECONFIG={outside}/.secrets/kubeconfig\nexport PATH={bin_v}:$PATH\n",
          f"env of an environment repository prints its kubeconfig {r.stdout!r}")

    # A name in two registered repositories: refused, nothing runs.
    twin = s.dir / "twin"
    environment(data, "twin")
    environment(twin, "twin")
    r = s.mainbus("up", "twin", MAINBUS_REPOS=f"{data}:{twin}")
    check(r.returncode == 1 and not playbooks() and "in more than one registered repository" in r.stderr,
          f"a duplicate name across repositories is refused {r.stderr[-300:]}")
    r = s.mainbus("up", "outside", MAINBUS_REPOS=f"{data}:{twin}")
    check(r.returncode == 0 and playbooks(), "the duplicate refuses only that name")
    r = s.mainbus("envs", MAINBUS_REPOS=f"{data}:{twin}")
    check(r.returncode == 1 and "REFUSED: environment twin" in r.stderr and "outside" in r.stdout,
          f"envs lists every environment and fails on the duplicate {r.stdout[-300:]} {r.stderr[-300:]}")

    # 13 characters: wg-<name> would not fit Linux's 15; 12 do.
    environment(data, "abcdefghijklm")
    environment(data, "abcdefghijkl")
    r = s.mainbus("up", "abcdefghijklm", MAINBUS_REPOS=str(data))
    check(r.returncode == 1 and not playbooks() and "does not match ^[a-z][a-z0-9-]{0,11}$" in r.stderr,
          f"a 13-character name is refused {r.stderr[-200:]}")
    r = s.mainbus("up", "abcdefghijkl", MAINBUS_REPOS=str(data))
    check(r.returncode == 0 and playbooks(), f"a 12-character name runs {r.stderr[-200:]}")

    # No environment: every changing verb refuses, MAINBUS_ENV or not, the
    # CLI before the frame starts, the frame when started as `run`; the read
    # verbs take MAINBUS_ENV.
    for args in (("up",), ("down", "--force"), ("maintain",), ("drill",), ("test-full", "--force")):
        r = s.mainbus(*args)
        check(r.returncode == 2 and not playbooks()
              and f"mainbus {args[0]} needs the environment: mainbus {args[0]} -e <env>" in r.stderr,
              f"{' '.join(args)} without an environment is refused {r.stderr[-200:]}")
        r = s.mainbus(*args, MAINBUS_ENV="lab")
        check(r.returncode == 2 and not playbooks() and "MAINBUS_ENV=lab (mainbus use) is for the read verbs only"
              in r.stderr, f"{args[0]} refuses MAINBUS_ENV: a change always names its environment {r.stderr[-200:]}")
        r = s.mainbus("run", *args, MAINBUS_ENV="lab")
        check(r.returncode == 1 and not playbooks()
              and f"mainbus {args[0]} needs the environment by name: mainbus {args[0]} -e <env>" in r.stderr
              and "MAINBUS_ENV=lab (mainbus use) is for the read verbs only" in r.stderr,
              f"run {' '.join(args)} without an environment is refused by the frame too {r.stderr[-200:]}")
    s.virsh_log.unlink(missing_ok=True)
    r = s.mainbus("status", MAINBUS_ENV="lab")
    virsh = s.virsh_log.read_text().splitlines() if s.virsh_log.exists() else []
    check(r.returncode == 0 and virsh == ["--connect qemu:///lab-test list --all"],
          f"status takes MAINBUS_ENV {virsh} {r.stderr[-200:]}")
    r = s.mainbus("env", MAINBUS_ENV="lab")
    check(r.returncode == 0 and r.stdout == f"export KUBECONFIG={s.repo}/environments/lab/.secrets/kubeconfig\n"
          f"export PATH={bin_v}:$PATH\n",
          f"env takes MAINBUS_ENV {r.stdout!r}")
    r = s.mainbus("status")
    check(r.returncode == 1 and "No environment given" in r.stderr, f"status with neither is refused {r.stderr[-200:]}")
    r = s.mainbus("locate", "local", "--field", "name", MAINBUS_ENV="lab")
    check(r.returncode == 0 and r.stdout == "local\n" and "this shell's environment is lab" in r.stderr,
          f"a name other than MAINBUS_ENV wins, with a notice {r.stderr[-200:]}")

    # mainbus use: shell code for eval, for this shell only.
    r = s.mainbus("use", "lab", PATH=f"{s.stub_dir}:/usr/bin:/bin")
    home = s.dir / "home"
    check(r.returncode == 0 and "export MAINBUS_ENV=lab\n" in r.stdout
          and f"export KUBECONFIG={s.repo}/environments/lab/.secrets/kubeconfig\n" in r.stdout
          and f"export MAINBUS_USE_PATH={home}/.cache/mainbus/bin/v0.1.0\n" in r.stdout
          and f"export PATH={home}/.cache/mainbus/bin/v0.1.0:{s.stub_dir}:/usr/bin:/bin\n" in r.stdout,
          f"use prints the exports of MAINBUS_ENV, KUBECONFIG and the tools' PATH {r.stdout!r}")
    r = s.mainbus("use", "--none", MAINBUS_USE_PATH=f"{home}/.cache/mainbus/bin/v0.1.0",
                  PATH=f"{home}/.cache/mainbus/bin/v0.1.0:{s.stub_dir}:/usr/bin:/bin")
    check(r.returncode == 0 and "unset MAINBUS_ENV KUBECONFIG MAINBUS_USE_PATH\n" in r.stdout
          and f"export PATH={s.stub_dir}:/usr/bin:/bin\n" in r.stdout,
          f"use --none clears them, and only the PATH entry use added {r.stdout!r}")

    # A name no registered repository has is not found, even when the code
    # checkout holds an environments/<name> (the legacy location, removed
    # with the environments, ADR-0040): the error names repo add.
    r = s.mainbus("up", "local", MAINBUS_REPOS="")
    check(r.returncode == 1 and not playbooks() and "No such environment: local" in r.stderr
          and "none registered" in r.stderr and "mainbus repo add <path>" in r.stderr and "legacy" not in r.stderr,
          f"an unregistered name is refused, pointing to mainbus repo add {r.stderr[-300:]}")
    r = s.mainbus("envs", MAINBUS_REPOS=str(data))
    check("outside" in r.stdout and " local " not in r.stdout and "legacy" not in r.stdout + r.stderr,
          f"envs lists the registered repositories' environments only {r.stdout[-300:]}")

    # origin and flux_sync.url: a repository whose origin is not the URL
    # Flux reads is refused, the code repository's URL too (every
    # environment has left it, ADR-0040).
    git = s.dir / "gitrepo"
    environment(git, "mismatch", LAB_ENVIRONMENT + "      flux_sync:\n        url: ssh://git@github.com/acme/other.git\n")
    environment(git, "transit", LAB_ENVIRONMENT + "      flux_sync:\n        url: ssh://git@github.com/hardstaq/mainbus.git\n")
    environment(git, "same", LAB_ENVIRONMENT + "      flux_sync:\n        url: ssh://git@github.com/acme/mainbus-env-acme.git\n")
    subprocess.run(["git", "init", "-q", str(git)], check=True)
    subprocess.run(["git", "-C", str(git), "remote", "add", "origin", "git@github.com:acme/mainbus-env-acme.git"],
                   check=True)
    r = s.mainbus("up", "mismatch", MAINBUS_REPOS=str(git))
    check(r.returncode == 1 and not playbooks() and "but its flux_sync.url is ssh://git@github.com/acme/other.git"
          in r.stderr, f"origin and flux_sync.url differ: refused {r.stderr[-300:]}")
    r = s.mainbus("up", "transit", MAINBUS_REPOS=str(git))
    check(r.returncode == 1 and not playbooks()
          and "but its flux_sync.url is ssh://git@github.com/hardstaq/mainbus.git" in r.stderr,
          f"flux_sync.url on the code repository: refused like any other repository {r.stderr[-300:]}")
    r = s.mainbus("up", "same", MAINBUS_REPOS=str(git))
    check(r.returncode == 0 and playbooks() and "WARNING" not in r.stderr,
          f"origin and flux_sync.url the same repository, spelt differently: runs {r.stderr[-300:]}")

    # The examples: never deployed, so refused for every live verb.
    examples = s.repo / "examples"
    environment(examples, "libvirt-sample")
    r = s.mainbus("up", "libvirt-sample", MAINBUS_REPOS=str(examples))
    check(r.returncode == 1 and not playbooks() and "is an example" in r.stderr,
          f"an example environment is refused for a live verb {r.stderr[-200:]}")
    r = s.mainbus("locate", "libvirt-sample", "--field", "example", MAINBUS_REPOS=str(examples))
    check(r.returncode == 0 and r.stdout == "1\n", f"locate shows an example, its long name exempt {r.stderr[-200:]}")

    # repo add and repo list: the file under ~/.config/mainbus.
    registry = home / ".config/mainbus/repos"
    r = s.mainbus("repo", "add", str(data), MAINBUS_REPOS=None)
    check(r.returncode == 2 and "more than one" not in r.stderr and "does not match" in r.stderr
          and not registry.exists(), f"repo add refuses a repository with a 13-character name {r.stderr[-200:]}")
    shutil.rmtree(data / "environments/abcdefghijklm")
    r = s.mainbus("repo", "add", str(data), MAINBUS_REPOS=None)
    check(r.returncode == 0 and registry.read_text() == f"{data}\n",
          f"repo add writes the absolute path into ~/.config/mainbus/repos {r.stdout} {r.stderr[-200:]}")
    r = s.mainbus("repo", "add", str(data), MAINBUS_REPOS=None)
    check(r.returncode == 0 and "registered already" in r.stdout and registry.read_text() == f"{data}\n",
          "repo add of a registered repository changes nothing")
    r = s.mainbus("repo", "add", str(twin), MAINBUS_REPOS=None)
    check(r.returncode == 2 and "in more than one registered repository" in r.stderr
          and registry.read_text() == f"{data}\n", f"repo add refuses a duplicate name {r.stderr[-200:]}")
    r = s.mainbus("repo", "add", str(s.repo), MAINBUS_REPOS=None)
    check(r.returncode == 2 and "is the code checkout" in r.stderr, "repo add refuses the code checkout")
    r = s.mainbus("repo", "list", MAINBUS_REPOS=None)
    check(r.returncode == 0 and str(data).replace(str(home), "~") in r.stdout and "outside" in r.stdout
          and "Legacy" not in r.stdout, f"repo list names each repository and its environments {r.stdout}")
    r = s.mainbus("up", "outside", MAINBUS_REPOS=None)
    check(r.returncode == 0 and playbooks(), "a registered repository resolves without MAINBUS_REPOS")
    registry.unlink()
    s.virsh_log.unlink(missing_ok=True)


def make_cases(s):
    """MainBus has no make targets: the Makefile only says which mainbus command to run,
    for every target, and runs nothing; mainbus itself still ignores an ENV
    exported in the shell."""
    def make(*args, **extra):
        s.log.unlink(missing_ok=True)
        env = s.env(**extra)
        env.pop("MAKEFLAGS", None)
        return subprocess.run(["make", "--no-print-directory", "-f", str(ROOT / "Makefile"), "-C", str(s.repo), *args],
                              capture_output=True, text=True, env=env, check=False, timeout=120)

    # Only where make is installed: a workstation needs it no more
    # (https://docs.hardstaq.com/mainbus/new-workstation.html).
    have_make = shutil.which("make") is not None
    if not have_make:
        print("SKIP the Makefile stub's checks: no make on PATH (a workstation needs it no more)")
    for target in ("up", "down", "purge", "rebuild", "drill", "reserve", "trust-ca", "trust-ca-remove",
                   "secret-set") if have_make else ():
        r = make(target, "ENV=lab", "FORCE=yes")
        check(r.returncode == 2 and "MainBus has no make targets" in r.stderr and f"run bin/mainbus {target} -e lab instead" in r.stderr
              and "Nothing ran." in r.stderr and not s.calls(),
              f"make {target} ENV=lab says the mainbus command and runs nothing {r.stderr[-200:]}")
    r = s.mainbus("down", "--force", ENV="lab")
    check(r.returncode == 2 and "(ENV=lab from the shell is ignored:" in r.stderr and not s.calls(),
          f"mainbus ignores an ENV exported in the shell, and says so {r.stderr[-200:]}")
    suites = (ROOT / "tests/suites.toml").read_text()
    targets = (ROOT / "cli/src/targets/mod.rs").read_text()
    check('"uv run ansible-playbook $TEST_INVENTORY tests/render/render.yml ' in suites
          and '"rm -rf tests/render/out",' in suites and "environments/lab" not in suites
          and 'pub const TEST_INVENTORY: &[&str] =\n    &["-i", "ansible/inventory", "-i", '
              '"examples/environments/libvirt-sample/inventory"];' in targets,
          "mainbus test renders its fixed inventory, the samples', on a clean output, never the environment's")


def main():
    s = Scratch()
    holder = None
    try:
        r = s.mainbus("down", "local", "--purge", "--delete-age-key", "--force")
        calls = s.calls()
        check(r.returncode == 0 and len(calls) == 1
              and calls[0].endswith("ansible/playbooks/down.yml -e mainbus_purge=true -e mainbus_purge_age_key=true"+NO_LOGS)
              and calls[0].startswith("run --extra libvirt ansible-playbook -i ansible/inventory "
                                      "-i environments/local/inventory "),
              "down --purge --delete-age-key runs down.yml with both purge variables" + ("" if r.returncode == 0 else f" {calls}"))
        r = s.mainbus("purge", "-e", "local", "--delete-age-key", "--force")
        calls = s.calls()
        check(r.returncode == 0 and len(calls) == 1
              and calls[0].endswith("ansible/playbooks/down.yml -e mainbus_purge=true -e mainbus_purge_age_key=true"+NO_LOGS),
              f"mainbus purge -e local --delete-age-key --force runs the same, through the CLI {calls} {r.stderr[-300:]}")
        check(s.lock.is_file() and f"from {s.repo}" in s.lock.read_text()
              and re.match(r"pid \d+, mainbus down, by [^@ ]+@\S+, from ", s.lock.read_text()) is not None
              and (s.lock.stat().st_mode & 0o777) == 0o666,
              "the lock is taken in this test's own MAINBUS_LOCK_DIR, mode 0666, naming pid, user and host")
        script = under_test.frame_source()
        check('"MAINBUS_LOCK_DIR"' in script and '"/tmp"' in script and 'exec 9<"$1"' in script
              and "9>" not in script and "XDG_RUNTIME_DIR" not in script and ".create(true)" not in script,
              "the lock is host-wide in /tmp, opened read-only (fs.protected_regular), not per user")
        launcher = "\n".join(ln for ln in (ROOT / "bin/mainbus").read_text().splitlines()
                              if not ln.lstrip().startswith("#"))
        check(not any(w in launcher for w in ("flock", "9<", "kubectl", "sops", "read ", "Lease", "HCLOUD_TOKEN"))
              and 'exec "$bin" "$@"' in launcher,
              "bin/mainbus holds no lock, Lease, code or decryption of its own: it starts the frame")
        smoke = (ROOT / "scripts/smoke.sh").read_text()
        check('LOCK="${MAINBUS_LOCK_DIR:-/tmp}/mainbus-$ENV_NAME.lock"' in smoke
              and 'flock --nonblock 8 8<"$LOCK"' in smoke,
              "scripts/smoke.sh looks for the same lock, opened read-only")

        # Every run's Ansible output also goes to a rotated file that
        # survives a reboot, not on the runtime tmpfs.
        logs = s.state_dir / "mainbus" / "logs" / "local"
        check(logs.is_dir() and (logs.stat().st_mode & 0o777) == 0o700
              and (logs.parent.stat().st_mode & 0o777) == 0o700
              and re.search(rf"Ansible log: {re.escape(str(logs))}/local-down-down-\d{{8}}T\d{{6}}Z\.log", r.stderr)
              and not (s.run_dir / "mainbus").exists(),
              "a run names its Ansible log under XDG_STATE_HOME/mainbus/logs/<env>, mode 0700, none under XDG_RUNTIME_DIR")
        for i in range(25):
            f = logs / f"old-{i:02d}.log"
            f.write_text("")
            os.utime(f, (1000 + i, 1000 + i))
        other = logs.parent / "lab"
        other.mkdir(mode=0o700)
        for i in range(3):
            (other / f"lab-{i}.log").write_text("")
        s.mainbus("down", "local", "--force")
        left = sorted(f.name for f in logs.glob("*.log"))
        check(len(left) == 19 and "old-24.log" in left and "old-00.log" not in left,
              f"older Ansible logs are dropped, the newest 19 kept before this run's ({len(left)} left)")
        check(len(list(other.glob("*.log"))) == 3,
              "the rotation of one environment's logs leaves another environment's alone")

        r = s.mainbus("down", "local", "--purge", "--force")
        calls = s.calls()
        check(r.returncode == 0 and len(calls) == 1 and calls[0].endswith("down.yml -e mainbus_purge=true"+NO_LOGS),
              "down --purge runs down.yml with mainbus_purge only" + ("" if r.returncode == 0 else f" {calls}"))

        # What happened to the age key is said once, by bin/mainbus, as the
        # last lines of the run (the stub playbook removes nothing).
        age_key = s.repo / "environments/local/.secrets/age.key"
        age_key.parent.mkdir(parents=True, exist_ok=True)
        age_key.write_text("fake\n")
        r = s.mainbus("down", "local", "--purge", "--force")
        tail = r.stdout.strip().splitlines()
        check(r.returncode == 0 and len(tail) >= 2 and tail[0].startswith("KEPT the age key ")
              and "--delete-age-key" in tail[-1],
              f"down --purge ends saying the age key was KEPT and how to delete it {tail}")
        age_key.unlink()
        r = s.mainbus("down", "local", "--purge", "--delete-age-key", "--force")
        said = [ln for ln in r.stderr.strip().splitlines()
                if not ln.startswith(("Ansible log: ", "The cluster of ", "mainbus down: environment "))]
        check(r.returncode == 0 and said[:1] == [
            "DELETED the age key environments/local/.secrets/age.key (or there was none)."],
              f"down --purge --delete-age-key ends saying the age key was DELETED {r.stderr.strip()}")
        r = s.mainbus("down", "local", "--force")
        check(r.returncode == 0 and "age key" not in r.stdout + r.stderr, "down without --purge says nothing of the age key")
        teardown = (ROOT / "ansible/roles/env_teardown/tasks/main.yml").read_text()
        check("KEPT" not in teardown and "DELETED" not in teardown,
              "env_teardown does not repeat the age key message bin/mainbus prints")

        r = s.mainbus("down", "local", "--delete-age-key", "--force")
        check(r.returncode != 0 and not s.calls() and "--delete-age-key only goes with --purge" in r.stderr,
              "down --delete-age-key without --purge is refused, nothing runs")

        # mainbus down destroys the environment: without --force it asks for a
        # random code of five unambiguous capitals and runs nothing unless the
        # same code is typed back.
        r = s.mainbus("down", "local")
        check(r.returncode == 1 and not s.calls() and "Not confirmed" in r.stderr,
              f"down without --force and no answer is refused, nothing runs {r.stderr.strip()[-200:]}")
        r = s.mainbus("down", "local", "--purge")
        check(r.returncode == 1 and not s.calls(), "down --purge without --force and no answer is refused")
        rc, code, err = s.mainbus_confirmed("down", "local", answer="WRONG")
        check(rc == 1 and code is not None and not s.calls() and "Not confirmed" in err,
              f"down with a wrong answer is refused, nothing runs {err.strip()[-200:]}")
        rc, code, err = s.mainbus_confirmed("down", "local", answer=(code or "").lower())
        check(rc == 1 and not s.calls(), "the answer is case sensitive: the code in lower case is refused")
        # The environment's name comes first, typed: a wrong one ends the run
        # before any code is made, no second try, nothing runs.
        for typed in ("", "   ", "hlab", "LOCAL", "Local", "local2", "mainbus down"):
            rc, code, err = s.mainbus_confirmed("down", "local", name=typed)
            check(rc == 1 and code is None and not s.calls() and "not the name of environment local" in err
                  and "The run was stopped and nothing was changed." in err
                  and "Type the environment's name to continue:" in err
                  and not re.search(r"Type [A-Z]{5} to continue", err),
                  f"down with the name {typed!r}: stopped before the code, nothing runs {err.strip()[-200:]}")
        rc, code, err = s.mainbus_confirmed("down", "local", name="  local  ")
        check(rc == 0 and code is not None and len(s.calls()) == 1, f"the name's surrounding blanks are dropped {err.strip()[-200:]}")
        r = s.mainbus("down", "local", stdin="local\n")
        check(r.returncode == 1 and not s.calls() and "Not confirmed" in r.stderr,
              f"a piped name alone: the code is asked next and its end of input is a refusal {r.stderr.strip()[-200:]}")
        r = s.mainbus("down", "local", stdin="ACDEF\n")
        check(r.returncode == 1 and not s.calls() and "not the name of environment local" in r.stderr
              and not re.search(r"Type [A-Z]{5} to continue", r.stderr),
              f"a wrapper that still sends only the code is stopped at the name {r.stderr.strip()[-200:]}")
        r = s.mainbus("down", "local", "--force")
        check(r.returncode == 0 and "Type " not in r.stderr and len(s.calls()) == 1,
              f"down --force below prod asks neither the name nor the code {r.stderr.strip()[-200:]}")
        rc, code, err = s.mainbus_confirmed("down", "local")
        calls = s.calls()
        check(rc == 0 and len(calls) == 1 and calls[0].endswith("ansible/playbooks/down.yml"+NO_LOGS),
              f"down with the code typed back runs down.yml {calls} {err.strip()[-200:]}")
        codes = {s.mainbus_confirmed("down", "local", answer="x")[1] for _ in range(8)}
        check(all(c and re.fullmatch(r"[ACDEFHJKMNPRTUVWXY]{5}", c) for c in codes) and len(codes) > 1,
              f"the code is five capitals without look-alikes (B G I L O Q S Z), new each time {sorted(codes)}")
        r = s.mainbus("down", "local", "--force", "--purge")
        calls = s.calls()
        check(r.returncode == 0 and len(calls) == 1 and calls[0].endswith("down.yml -e mainbus_purge=true"+NO_LOGS),
              f"--force may come before --purge {calls}")
        check(s.planned("down", "-e", "local") == ["down", "local"]
              and s.planned("down", "-e", "local", "--force") == ["down", "local", "--force"]
              and s.planned("purge", "-e", "local") == ["down", "local", "--purge"]
              and s.planned("purge", "-e", "local", "--delete-age-key", "--force")
              == ["down", "local", "--purge", "--delete-age-key", "--force"],
              "mainbus down and purge pass --force only with --force")

        # rebuild destroys one node's VM and disks: the same typed code as
        # down, --force to skip it, and the node passed to the playbook.
        r = s.mainbus("rebuild", "local")
        check(r.returncode != 0 and not s.calls() and "rebuild needs a node" in r.stderr,
              f"rebuild without a node is refused, nothing runs {r.stderr.strip()[-200:]}")
        for args in (("rebuild", "local", "--force"), ("rebuild", "-e", "local", "--force")):
            r = s.mainbus(*args)
            check(r.returncode == 1 and not s.calls() and "rebuild needs" in r.stderr and "--node <node>" in r.stderr
                  and "not a node name" not in r.stderr,
                  f"{' '.join(args)}: a missing node, not --force as a bad node name {r.stderr.strip()[-200:]}")
        # down takes its flags only: an -e of the operator's could set the
        # purge or the age key's deletion past the prod guard and the question.
        for extra in (("-e", "mainbus_purge=true"), ("-e", "mainbus_purge_age_key=true"), ("--yes",)):
            r = s.mainbus("down", "local", "--force", *extra)
            check(r.returncode == 1 and not s.calls() and f"Unknown argument to down: {extra[0]}" in r.stderr,
                  f"down {' '.join(extra)} is refused, nothing runs {r.stderr.strip()[-200:]}")
        r = s.mainbus("rebuild", "local", "mainbus-node-2;x", "--force")
        check(r.returncode != 0 and not s.calls() and "not a node name" in r.stderr,
              f"rebuild with a name that is not a host name is refused {r.stderr.strip()[-200:]}")
        r = s.mainbus("rebuild", "local", "mainbus-node-2")
        check(r.returncode == 1 and not s.calls() and "Not confirmed" in r.stderr
              and "mainbus-node-2" in r.stderr,
              f"rebuild without --force and no answer is refused, nothing runs {r.stderr.strip()[-200:]}")
        rc, code, err = s.mainbus_confirmed("rebuild", "local", "mainbus-node-2", answer="WRONG")
        check(rc == 1 and code is not None and not s.calls(), "rebuild with a wrong answer is refused")
        rc, code, err = s.mainbus_confirmed("rebuild", "local", "mainbus-node-2")
        calls = s.calls()
        check(rc == 0 and len(calls) == 1
              and calls[0].endswith("ansible/playbooks/rebuild.yml -e mainbus_rebuild_node=mainbus-node-2"),
              f"rebuild with the code typed back runs rebuild.yml for that node {calls} {err.strip()[-200:]}")
        r = s.mainbus("rebuild", "local", "mainbus-node-3", "--force")
        calls = s.calls()
        check(r.returncode == 0 and len(calls) == 1
              and calls[0].endswith("rebuild.yml -e mainbus_rebuild_node=mainbus-node-3"),
              f"rebuild --force runs without asking {calls}")
        got = s.planned("rebuild", "-e", "local", "--node", "mainbus-node-2", "--force", "--reason", "it's $(late)")
        check(got == ["rebuild", "local", "mainbus-node-2", "--force", "--reason", "it's $(late)"]
              and s.planned("rebuild", "-e", "local", "--node", "mainbus-node-2")
              == ["rebuild", "local", "mainbus-node-2"],
              f"mainbus rebuild passes --node, --force only with --force, and --reason as one argument {got}")
        got = s.planned("maintain", "-e", "local", "--reason", "it's $(late); `x`")
        check(got == ["maintain", "local", "--reason", "it's $(late); `x`"] and s.planned("maintain", "-e", "local")
              == ["maintain", "local"], f"mainbus maintain passes --reason as one argument {got}")

        # drill (https://docs.hardstaq.com/mainbus/drills.html): the
        # stages per drill, read from environment.yml the way group_vars
        # reads it (no key is prod).
        for name, stage in (("drilllab", "lab"), ("drillpre", "pre"), ("drillprod", "prod")):
            (s.repo / f"environments/{name}/inventory").mkdir(parents=True)
            (s.repo / f"environments/{name}/inventory/environment.yml").write_text(
                f"---\nall:\n  vars:\n    mainbus_env:\n      release: v0.1.0\n      stage: {stage}\n")
        # No stage key: prod.
        (s.repo / "environments/drillnone/inventory").mkdir(parents=True)
        (s.repo / "environments/drillnone/inventory/environment.yml").write_text(
            "---\nall:\n  vars:\n    mainbus_env:\n      release: v0.1.0\n")
        for env, drill in (("drillprod", "etcd-restore"), ("drillprod", "all"), ("drillnone", "etcd-restore")):
            r = s.mainbus("drill", env, drill, "--force")
            check(r.returncode == 1 and "drill.yml" not in "".join(s.calls())
                  and f"drill {drill} runs only on lab or pre" in r.stderr
                  and (env != "drillprod" or not (s.run_dir / f"mainbus-{env}.lock").exists())
                  and "'prod'" in r.stderr,
                  f"drill {drill} on {env} (stage prod, or no stage) is refused, nothing runs {r.stderr.strip()[-200:]}")
        r = s.mainbus("drill", "drilllab", "pitr")
        calls = s.calls()
        check(r.returncode == 0 and len([c for c in calls if "ansible-playbook" in c]) == 1 and "Type " not in r.stderr
              and calls[-1].endswith("ansible/playbooks/drill.yml -e mainbus_drill=pitr")
              and calls[-1].startswith("run --extra libvirt ansible-playbook -i ansible/inventory "
                                       "-i environments/drilllab/inventory "),
              f"drill pitr on lab runs drill.yml without asking for a code {calls} {r.stderr.strip()[-200:]}")
        check((s.run_dir / "mainbus-drilllab.lock").is_file()
              and "mainbus drill" in (s.run_dir / "mainbus-drilllab.lock").read_text(),
              "drill takes the environment's lock")
        r = s.mainbus("drill", "drillpre", "etcd-restore")
        check(r.returncode == 1 and "drill.yml" not in "".join(s.calls()) and "Not confirmed" in r.stderr
              and "STOPS RKE2 on every server" in r.stderr,
              f"drill etcd-restore without --force and no answer is refused, nothing runs {r.stderr.strip()[-200:]}")
        rc, code, err = s.mainbus_confirmed("drill", "drillpre", "all")
        calls = s.calls()
        check(rc == 0 and code is not None and calls[-1].endswith("drill.yml -e mainbus_drill=all"),
              f"drill all on pre with the code typed back runs drill.yml {calls} {err.strip()[-200:]}")
        r = s.mainbus("drill", "drilllab", "etcd-restore", "--force", "--keep")
        calls = s.calls()
        check(r.returncode == 0 and calls[-1].endswith(
            "drill.yml -e mainbus_drill=etcd-restore -e release_drill_keep=true"),
              f"drill --force runs without asking, --keep keeps a failed PITR copy {calls}")
        # health: no drill, only the checks, so no code; still lab or pre
        # only, still under the lock.
        r = s.mainbus("drill", "drillpre", "health")
        calls = s.calls()
        check(r.returncode == 0 and "Type " not in r.stderr and calls
              and calls[-1].endswith("ansible/playbooks/drill.yml -e mainbus_drill=health")
              and "mainbus drill" in (s.run_dir / "mainbus-drillpre.lock").read_text(),
              f"drill health on pre runs drill.yml under the lock without asking for a code {calls}"
              f" {r.stderr.strip()[-200:]}")
        r = s.mainbus("drill", "drillprod", "health")
        calls = s.calls()
        check(r.returncode == 0 and "Type " not in r.stderr and calls
              and calls[-1].endswith("ansible/playbooks/drill.yml -e mainbus_drill=health"),
              f"drill health on prod only checks: it runs without a code {calls} {r.stderr.strip()[-200:]}")
        # The -e flags that accept a prod clause reach the preflight, before
        # the verb's own -e, which so cannot be overridden.
        r = s.mainbus("drill", "drillprod", "health", "-e", "mainbus_prod_accept_firewall_off=true",
                      "-e", "mainbus_drill=all")
        calls = s.calls()
        check(r.returncode == 0 and calls and calls[-1].endswith(
            "drill.yml -e mainbus_prod_accept_firewall_off=true -e mainbus_drill=all -e mainbus_drill=health"),
              f"drill health on prod passes -e to drill.yml, its own mainbus_drill last {calls}")
        # pitr on prod (the quarterly restore test): always the code, which
        # --force does not skip, and the playbook told it was typed.
        r = s.mainbus("drill", "drillprod", "pitr", "--force")
        check(r.returncode == 1 and "drill.yml" not in "".join(s.calls()) and "Not confirmed" in r.stderr
              and "--force is ignored on PRODUCTION environment drillprod" in r.stderr
              and "This question cannot be skipped." in r.stderr,
              f"drill pitr on prod asks the code even with --force {r.stderr.strip()[-300:]}")
        rc, code, err = s.mainbus_confirmed("drill", "drillprod", "pitr")
        calls = s.calls()
        check(rc == 0 and code is not None and "mainbus drill pitr on PRODUCTION environment drillprod" in err
              and calls[-1].endswith("drill.yml -e mainbus_drill=pitr -e release_drill_prod_confirmed=true"),
              f"drill pitr on prod with the code typed back runs, confirmed {calls} {err.strip()[-200:]}")
        rc, code, err = s.mainbus_confirmed("drill", "drillprod", "pitr", "-e", "mainbus_prod_accept_storage_replicas=true")
        calls = s.calls()
        check(rc == 0 and code is not None and calls[-1].endswith(
            "drill.yml -e mainbus_prod_accept_storage_replicas=true -e mainbus_drill=pitr"
            " -e release_drill_prod_confirmed=true"),
              f"drill pitr on prod passes -e to drill.yml (the quarterly restore test) {calls} {err.strip()[-200:]}")
        r = s.mainbus("drill", "drilllab", "pitr")
        check(r.returncode == 0 and "release_drill_prod_confirmed" not in "".join(s.calls()),
              "drill pitr on the lab is not told it was confirmed")
        for args, says in ((("drilllab",), "drill needs one of pitr, etcd-restore, all, health"),
                           (("drilllab", "restore"), "drill needs one of pitr, etcd-restore, all, health"),
                           (("drilllab", "pitr", "--yes"), "Unknown argument to drill: --yes"),
                           (("drilllab", "pitr", "-e"), "drill: -e needs a value")):
            r = s.mainbus("drill", *args)
            check(r.returncode == 1 and "drill.yml" not in "".join(s.calls()) and says in r.stderr,
                  f"drill {' '.join(args)} is refused: {says} {r.stderr.strip()[-200:]}")
        check(s.planned("drill", "-e", "drilllab") == ["drill", "drilllab", "all"]
              and s.planned("drill", "-e", "drilllab", "--drill", "pitr", "--force", "--keep")
              == ["drill", "drilllab", "pitr", "--force", "--keep"],
              "mainbus drill passes --drill (all by default), --force only with --force, --keep only with --keep")

        frame_cases(s)
        lease_cases(s)
        vpn_cases(s)
        hcloud_cases(s)
        prod_cases(s)
        code_ref_cases(s)
        locate_cases(s)
        make_cases(s)

        r = s.mainbus("down", "local", "--force")
        check(r.returncode == 0 and "mainbus down: environment local, provider libvirt." in r.stderr,
              f"down names the environment and provider it acts on {r.stderr.strip()[-200:]}")
        r = s.mainbus("env", "local")
        check(r.returncode == 0 and r.stdout == f"export KUBECONFIG={s.repo}/environments/local/.secrets/kubeconfig\n"
              and "No kubeconfig for local yet" in r.stderr and "No release in " in r.stderr,
              f"env prints only the export line on stdout, and warns on stderr without a kubeconfig {r.stdout!r}")
        r = s.mainbus("env", "lab", HOME=str(s.dir / "home"))
        check(r.returncode == 0 and r.stdout.splitlines() == [
                  f"export KUBECONFIG={s.repo}/environments/lab/.secrets/kubeconfig",
                  f"export PATH={s.dir}/home/.cache/mainbus/bin/v0.1.0:$PATH"]
              and "mainbus tools -e lab" in r.stderr,
              f"env also puts the pinned tools of the environment's release first on PATH {r.stdout!r}")

        r = s.mainbus("up", "nosuchenv")
        check(r.returncode == 1 and not s.calls() and r.stderr.startswith("No such environment: nosuchenv"),
              "up of an environment that does not exist exits 1, nothing runs")

        # status reads the environment's libvirt URI and VM prefix from its
        # environment.yml and lists only its VMs.
        r = s.mainbus("status", "lab")
        virsh = s.virsh_log.read_text().splitlines() if s.virsh_log.exists() else []
        names = [ln.split()[1] for ln in r.stdout.splitlines()[2:] if ln.strip()]
        check(r.returncode == 0 and virsh == ["--connect qemu:///lab-test list --all"],
              f"status lab asks virsh at the environment's URI {virsh} {r.stderr.strip()}")
        check(r.stdout.startswith(" Id   Name") and names == ["lab-node-1", "lab-node-2"],
              f"status lab lists the header and only the VMs with its prefix {names}")

        s.virsh_log.unlink(missing_ok=True)
        r = s.mainbus("status", "local")
        check(r.returncode != 0 and not s.virsh_log.exists() and "no libvirt section" in r.stderr,
              f"status of an environment without libvirt says so, virsh is not run {r.stderr.strip()}")

        # A second run while the lock is held: flock in the background holds
        # this test's lock file until it is killed.
        holder = subprocess.Popen(["flock", str(s.lock), "-c", "echo held; exec sleep 60"],
                                  stdout=subprocess.PIPE, text=True)
        check(holder.stdout.readline().strip() == "held", "a background process holds the test lock")
        r = s.mainbus("up", "local")
        check(r.returncode == 1 and not s.calls()
              and r.stderr.startswith("Another mainbus run is changing environment local: "),
              "up while another run holds the lock is refused, nothing runs")
        r = s.mainbus("down", "local")
        check(r.returncode == 1 and not s.calls() and "Type " not in r.stderr
              and r.stderr.startswith("Another mainbus run is changing environment local: "),
              "down while another run holds the lock is refused before asking for the code")
        r = s.mainbus("rebuild", "local", "mainbus-node-2")
        check(r.returncode == 1 and not s.calls() and "Type " not in r.stderr
              and r.stderr.startswith("Another mainbus run is changing environment local: "),
              "rebuild while another run holds the lock is refused before asking for the code")
        drill_holder = subprocess.Popen(["flock", str(s.run_dir / "mainbus-drilllab.lock"), "-c",
                                         "echo held; exec sleep 60"], stdout=subprocess.PIPE, text=True)
        try:
            drill_holder.stdout.readline()
            r = s.mainbus("drill", "drilllab", "etcd-restore")
            check(r.returncode == 1 and "drill.yml" not in "".join(s.calls()) and "Type " not in r.stderr
                  and r.stderr.startswith("Another mainbus run is changing environment drilllab: "),
                  "drill while another run holds the lock is refused before asking for the code")
        finally:
            drill_holder.kill()
            drill_holder.wait()
    finally:
        if holder:
            holder.kill()
            holder.wait()
        shutil.rmtree(s.dir, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} bin/mainbus check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
