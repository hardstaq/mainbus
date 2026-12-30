"""Offline tests of the scripts that read a running environment from the
workstation, for both providers: scripts/credentials.sh (mainbus credentials)
and scripts/smoke.sh (mainbus smoke). Part of mainbus test.

Each case copies the script, bin/mainbus, the resolver
(scripts/mainbus_locate.py) and scripts/tools-bin.sh into a throwaway
repository with an environment of each provider, registered through
MAINBUS_REPOS, and points HOME at a throwaway directory whose
~/.cache/mainbus/bin/<release> holds a stub sops, kubectl, ssh and uv: no
real secret is decrypted, no cluster or node is reached, and the lock the
smoke looks for is a throwaway one (MAINBUS_LOCK_DIR). The resolver runs on
this test's own Python, through a stub uv first on PATH.
"""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import under_test  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
failures = []

# Decrypts nothing: every value is the same marker.
STUB_SOPS = """#!/usr/bin/env bash
echo stub-value
"""

# The nodes of STUB_NODES ("name internal [external]" per line), the only
# reads the smoke needs before its node checks, and the pods of STUB_PODS
# (the JSON of `get pods -A -o json`) when set; anything else fails, as an
# API that refuses would. The address list is answered for the jsonpath the
# smoke sends: the ExternalIP part only when it asks for it. The two calls
# of its wg-portal users check, when STUB_WGP_USERS is set: kubectl exec into
# the pod for the admin's name (printenv) and for files/api.sh run with the
# arguments GET /user/all, answered as the script does, the body and on the
# last line the HTTP status (STUB_WGP_STATUS, 200 by default). Every such call
# is logged, whole, to STUB_KUBECTL_LOG. Alertmanager's pod is there when
# STUB_ALERTS is set: that text is what amtool prints in it, and any other
# program is not in its image (distroless: alertmanager and amtool only).
STUB_KUBECTL = r"""#!PYTHON
import os, sys
args = [a for a in sys.argv[1:] if not a.startswith("--request-timeout")]
nodes = [line.split() for line in os.environ.get("STUB_NODES", "").splitlines() if line.strip()]
jsonpath = next((a for a in args if a.startswith("jsonpath=")), "")
if args[:3] == ["get", "--raw", "/readyz"]:
    print("ok")
elif "mainbus-environment" in args and "json" in args:
    print('{"data": {}}')
elif args[:2] == ["get", "nodes"] and "--no-headers" in args:
    for n in nodes:
        print(f"{n[0]} Ready <none> 1d v1.36.5+rke2r1")
elif args == ["get", "pods", "-A", "-o", "json"] and os.environ.get("STUB_PODS"):
    print(os.environ["STUB_PODS"])
elif args[:2] == ["get", "nodes"] and jsonpath:
    for n in nodes:
        external = n[2] if len(n) > 2 else ""
        print(f"{external} {n[1]}" if "ExternalIP" in jsonpath else n[1])
elif args[:2] == ["get", "namespaces"] and "STUB_NS" in os.environ:
    print(os.environ["STUB_NS"])
elif args[:3] == ["get", "rolebindings", "-A"] and "STUB_RBS" in os.environ:
    print(os.environ["STUB_RBS"])
elif args[:2] == ["auth", "can-i"] and "STUB_CAN" in os.environ:
    # "<group> <what was asked>" to its answer, "no" for any other.
    import json
    asked = " ".join(args[2:args.index("--as")])
    print(json.loads(os.environ["STUB_CAN"]).get(args[args.index("--as-group") + 1] + " " + asked, "no"))
elif args[:5] == ["-n", "mainbus-vpn", "exec", "deploy/wg-portal", "-c"] and "STUB_WGP_USERS" in os.environ:
    with open(os.environ["STUB_KUBECTL_LOG"], "a") as log:
        log.write(repr(args) + "\n")
    if args[5:] == ["wg-portal", "--", "printenv", "WG_PORTAL_CORE_ADMIN_USER"]:
        print(os.environ["STUB_WGP_ADMIN"])
    elif args[5:7] == ["wg-portal", "--"] and args[7:9] == ["bash", "-c"] and args[10:] == ["api", "GET", "/user/all"]:
        print(os.environ["STUB_WGP_USERS"])
        print(os.environ.get("STUB_WGP_STATUS", "200"), end="")
    else:
        sys.exit(1)
elif args == ["-n", "mainbus-monitoring", "get", "pods", "-l", "app.kubernetes.io/name=alertmanager", "-o", "name"] \
        and "STUB_ALERTS" in os.environ:
    print("pod/alertmanager-0")
elif args[:6] == ["-n", "mainbus-monitoring", "exec", "alertmanager-0", "-c", "alertmanager"] and "STUB_ALERTS" in os.environ:
    if args[6:8] != ["--", "amtool"]:
        sys.exit(127)
    print(os.environ["STUB_ALERTS"], end="")
else:
    sys.exit(1)
"""

# Logs the address it was asked to reach; reaches nothing.
STUB_SSH = """#!/usr/bin/env bash
for a in "$@"; do case $a in root@*) echo "${a#root@}" >>"$STUB_SSH_LOG" ;; esac; done
exit 1
"""

STUB_FAIL = """#!/usr/bin/env bash
exit 1
"""

# `uv run [--flags] python ...`, as bin/mainbus runs the resolver, on the
# test's own Python (it has PyYAML); anything else fails.
STUB_UV_PYTHON = """#!/usr/bin/env bash
[[ $1 == run ]] || exit 1
shift
while [[ $1 == --* ]]; do shift; done
[[ $1 == python ]] || exit 1
shift
exec "$STUB_PYTHON" "$@"
"""

ENVIRONMENT = """---
all:
  vars:
    mainbus_env:
      release: v9.9.9
      stage: lab
      domain: {domain}
"""


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class Scratch:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="mainbus-env-scripts-"))
        self.repo = self.dir / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        shutil.copy2(ROOT / "scripts/credentials.sh", self.repo / "scripts/credentials.sh")
        shutil.copy2(ROOT / "scripts/smoke.sh", self.repo / "scripts/smoke.sh")
        shutil.copy2(ROOT / "scripts/tools-bin.sh", self.repo / "scripts/tools-bin.sh")
        shutil.copy2(ROOT / "scripts/mainbus_locate.py", self.repo / "scripts/mainbus_locate.py")
        # The script the smoke runs in the wg-portal pod (its users check).
        api_sh = self.repo / "ansible/roles/vpn_operator_peer/files/api.sh"
        api_sh.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "ansible/roles/vpn_operator_peer/files/api.sh", api_sh)
        under_test.install(self.repo)
        self.stub_uv = self.dir / "uv-python"
        self.stub_uv.mkdir()
        (self.stub_uv / "uv").write_text(STUB_UV_PYTHON)
        (self.stub_uv / "uv").chmod(0o755)
        (self.repo / "ansible/inventory/group_vars").mkdir(parents=True)
        shutil.copy2(ROOT / "ansible/inventory/group_vars/all.yml", self.repo / "ansible/inventory/group_vars/all.yml")
        self.home = self.dir / "home"
        # The pinned tools of the environments' release (scripts/tools-bin.sh).
        self.bin = self.home / ".cache/mainbus/bin/v9.9.9"
        self.bin.mkdir(parents=True)
        for name, body in (("sops", STUB_SOPS), ("ssh", STUB_SSH), ("uv", STUB_FAIL),
                           ("kubectl", STUB_KUBECTL.replace("#!PYTHON", "#!" + sys.executable, 1))):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.ssh_log = self.dir / "ssh.log"
        self.kubectl_log = self.dir / "kubectl.log"
        self.lock_dir = self.dir / "lock"
        self.lock_dir.mkdir()

    def environment(self, name, domain, server=None):
        inv = self.repo / "environments" / name / "inventory"
        inv.mkdir(parents=True)
        (inv / "environment.yml").write_text(ENVIRONMENT.format(domain=domain))
        secrets = self.repo / "environments" / name / ".secrets"
        secrets.mkdir()
        (secrets / "age.key").write_text("# stub, no key\n")
        if server:
            (secrets / "kubeconfig").write_text(
                f"apiVersion: v1\nclusters:\n- cluster:\n    server: {server}\n  name: default\n")
        for f in ("forgejo/forgejo-admin", "authentik/authentik-config", "vaultwarden/vaultwarden-admin"):
            path = self.repo / "clusters" / name / "secrets" / f"{f}.sops.yaml"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("stub: true\n")
        return secrets

    def run(self, script, *args, **extra):
        env = {k: v for k, v in os.environ.items()
               if k not in ("KUBECONFIG", "MAINBUS_LOCK_PID", "MAINBUS_LOCK_ENV", "MAINBUS_ENV", "MAINBUS_ENV_DIR",
                            "MAINBUS_SECRETS_DIR")}
        env.update(HOME=str(self.home), MAINBUS_LOCK_DIR=str(self.lock_dir), STUB_SSH_LOG=str(self.ssh_log),
                   MAINBUS_REPOS=str(self.repo), STUB_PYTHON=sys.executable,
                   STUB_KUBECTL_LOG=str(self.kubectl_log),
                   PATH=f"{self.stub_uv}:{os.environ['PATH']}", **under_test.env())
        env.update(extra)
        return subprocess.run([str(self.repo / "scripts" / script), *args], capture_output=True, text=True,
                              env=env, check=False, timeout=120)


def credentials_cases(s):
    # The API row is the kubeconfig's own server, as mainbus up wrote it: the
    # Load Balancer's IPv4 on hcloud, the VIP on libvirt. api.<domain> has
    # no DNS answer on hcloud (neither the VPN's CoreDNS nor Hetzner's).
    for name, domain, server in (("cloud", "cloud.example.test", "https://203.0.113.10:6443"),
                                 ("lab", "lab.example.test", "https://10.77.0.10:6443")):
        secrets = s.environment(name, domain, server)
        r = s.run("credentials.sh", name)
        out = secrets / "credentials.md"
        text = out.read_text() if out.exists() else ""
        check(r.returncode == 0 and f"mainbus credentials: environment {name}" in r.stderr,
              f"credentials {name}: names the environment it writes for {r.stderr.strip()[-200:]}")
        row = next((ln for ln in text.splitlines() if ln.startswith("| Kubernetes")), "")
        check(server in row and f"api.{domain}" not in text,
              f"credentials {name}: the API row is the kubeconfig's server {server}, not api.<domain> {row!r}")
        check(f"https://auth.{domain}" in text and (out.stat().st_mode & 0o777) == 0o600,
              f"credentials {name}: the web hosts under its domain, the file mode 0600")
    secrets = s.environment("fresh", "fresh.example.test")
    r = s.run("credentials.sh", "fresh")
    text = (secrets / "credentials.md").read_text() if (secrets / "credentials.md").exists() else ""
    check(r.returncode == 0 and "(no kubeconfig yet: mainbus up -e fresh)" in text,
          "credentials of an environment without a kubeconfig says mainbus up writes it")
    # The VPN: the environment's own client file and connection, through
    # mainbus's vpn commands, no sudo for NetworkManager.
    vpn = text[text.find("VPN ("):text.find("Check: ")]
    check(f"`{secrets}/wg-fresh.conf` (not created yet: mainbus up creates it)" in vpn
          and all(f"mainbus {v} -e fresh" in vpn for v in ("vpn-import", "vpn-up", "vpn-down"))
          and "nmcli" not in vpn and "wg-operator" not in vpn
          and "sudo resolvectl domain wg-fresh '~fresh.example.test'" in vpn,
          f"credentials: the VPN is wg-<env>, brought up with mainbus vpn-import, vpn-up and vpn-down {vpn!r}")
    r = s.run("credentials.sh", "nosuchenv")
    check(r.returncode == 1 and "No such environment: nosuchenv" in r.stderr,
          f"credentials of an environment that does not exist: refused {r.stderr.strip()[-200:]}")


def smoke_cases(s):
    # SSH reaches each node at its ExternalIP where it has one (hcloud: the
    # public address; the private InternalIP is not routed to the
    # workstation), else at its InternalIP (libvirt).
    for name, nodes, want in (
            ("cloud", "node-1 10.0.1.11 198.51.100.11\nnode-2 10.0.1.12 198.51.100.12\n",
             ["198.51.100.11", "198.51.100.12"]),
            ("lab", "node-1 10.77.0.11\nnode-2 10.77.0.12\n", ["10.77.0.11", "10.77.0.12"])):
        if not (s.repo / "environments" / name).exists():
            s.environment(name, f"{name}.example.test", "https://192.0.2.1:6443")
        s.ssh_log.unlink(missing_ok=True)
        r = s.run("smoke.sh", name, STUB_NODES=nodes)
        reached = sorted(set(s.ssh_log.read_text().split())) if s.ssh_log.exists() else []
        check(r.stdout.startswith(f"smoke: environment {name}\n"),
              f"smoke {name}: says which environment it reads {r.stdout[:80]!r}")
        check(reached == want, f"smoke {name}: SSH to {want}, got {reached}")


def oom_pod(ns, name, finished):
    return {"metadata": {"namespace": ns, "name": name},
            "status": {"containerStatuses": [{"name": "c", "restartCount": 1,
                                              "lastState": {"terminated": {"reason": "OOMKilled",
                                                                           "finishedAt": finished}}}]}}


def smoke_oom_cases(s):
    # An OOM kill of the last hour fails the smoke, as a restart of the last
    # hour warns; an older one, on a pod that has run since, only warns: the
    # pod's lastState keeps it for as long as the pod lives, so without
    # the hour one of last week would keep the smoke red until the pod is
    # replaced.
    now = time.time()
    stamp = lambda ago: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - ago))
    pods = {"items": [oom_pod("mainbus-a", "recent", stamp(600)), oom_pod("mainbus-b", "old", stamp(7200))]}
    if not (s.repo / "environments" / "lab").exists():
        s.environment("lab", "lab.example.test", "https://192.0.2.1:6443")
    r = s.run("smoke.sh", "lab", STUB_NODES="node-1 10.77.0.11\n", STUB_PODS=json.dumps(pods))
    check(re.search(r"^FAIL OOMKilled mainbus-a/recent c$", r.stdout, re.M) is not None,
          f"smoke: an OOM kill of the last hour fails {r.stdout[-600:]!r}")
    check(re.search(r"^WARN OOMKilled mainbus-b/old c, over an hour ago", r.stdout, re.M) is not None,
          f"smoke: an OOM kill of over an hour ago warns {r.stdout[-600:]!r}")
    check(re.search(r"^FAIL OOMKilled mainbus-b/old", r.stdout, re.M) is None,
          f"smoke: an OOM kill of over an hour ago does not fail {r.stdout[-600:]!r}")


def rolebinding(ns, name, group, role, annotations=None):
    md = {"namespace": ns, "name": name}
    if annotations:
        md["annotations"] = annotations
    return {"metadata": md, "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": role},
            "subjects": [{"apiGroup": "rbac.authorization.k8s.io", "kind": "Group", "name": group}]}


def smoke_team_access_cases(s):
    # Every customer namespace has the developers' and the
    # viewers' RoleBinding of its team-access.yaml (or, said by an annotation
    # on the viewers', only the viewers': developers kept out on purpose), and
    # the SubjectAccessReviews as the two groups answer as the design says.
    if not (s.repo / "environments" / "lab").exists():
        s.environment("lab", "lab.example.test", "https://192.0.2.1:6443")
    DEV, VIEW, ADMIN = "oidc:customer-developers", "oidc:customer-viewers", "oidc:customer-admins"
    excl = {"mainbus.hardstaq.com/developers": "excluded"}
    names = lambda *n: json.dumps({"items": [{"metadata": {"name": x}} for x in n]})
    good = [rolebinding("c-example", "customer-admins", ADMIN, "admin"),
            rolebinding("c-example", "customer-developers-edit", DEV, "edit"),
            rolebinding("c-example", "customer-viewers-view", VIEW, "view"),
            rolebinding("c-ro", "customer-developers-view", DEV, "view"),
            rolebinding("c-ro", "customer-viewers-view", VIEW, "view"),
            rolebinding("c-hr", "customer-viewers-view", VIEW, "view", excl),
            # Another namespace's binding, and a platform one, count for nothing here.
            rolebinding("mainbus-x", "x", DEV, "edit")]
    # The reviews that answer yes; any other answers no.
    can = {f"{DEV} create deployments.apps -n c-example": "yes", f"{DEV} get secrets -n c-example": "yes",
           f"{DEV} list namespaces": "yes", f"{VIEW} list namespaces": "yes", f"{VIEW} get pods -n c-example": "yes"}
    nodes = "node-1 10.77.0.11\n"

    def run(namespaces, bindings, answers):
        env = {"STUB_NODES": nodes, "STUB_CAN": json.dumps(answers)}
        if namespaces is not None:
            env.update(STUB_NS=namespaces, STUB_RBS=json.dumps({"items": bindings}))
        return s.run("smoke.sh", "lab", **env)

    r = run(names("c-example", "c-ro", "c-hr"), good, can)
    out = r.stdout
    for want in ("ok   namespace c-example has the developers' (edit) and the viewers' binding",
                 "ok   namespace c-ro has the developers' (view) and the viewers' binding",
                 "ok   namespace c-hr keeps developers out on purpose (its viewers' binding says so)",
                 "ok   a developer creates Deployments in c-example", "ok   a developer reads Secrets in c-example",
                 "ok   a developer creates no RoleBinding in c-example", "ok   a developer changes no quota in c-example",
                 "ok   a developer creates no Deployment in mainbus-forgejo", "ok   a developer reads no Secret in kube-system",
                 "ok   a developer creates no namespace", "ok   a developer reads no Secret cluster-wide",
                 "ok   a developer lists namespaces", "ok   a viewer lists namespaces",
                 "ok   a viewer reads Pods in c-example", "ok   a viewer reads no Secret in c-example",
                 "ok   a viewer opens no shell (pods/exec) in c-example", "ok   a viewer creates no Deployment in c-example"):
        check(want in out.splitlines(), f"smoke team access: {want[5:]}")
    team_lines = re.findall(r"^(?:FAIL|WARN) (?:namespace c-\S+ (?:has|keeps)|a developer|a viewer|no customer namespace).*$", out, re.M)
    check(not team_lines, f"smoke team access: nothing fails or warns when every binding is there {team_lines}")

    # The probes follow the design: the reviews as the developers' group ask what the lab stage will ask.
    r = run(names("c-old", "c-half", "c-example"),
            [rolebinding("c-old", "customer-admins", ADMIN, "admin"),
             rolebinding("c-half", "customer-viewers-view", VIEW, "view"),
             rolebinding("c-example", "customer-developers-edit", DEV, "edit"),
             rolebinding("c-example", "customer-viewers-view", VIEW, "view")], can)
    check("FAIL namespace c-old has no customer-viewers-view binding (team-access.yaml): the repository Job adds the "
          "file where it is missing and never reads one that exists, so put the binding back there"
          in r.stdout.splitlines(),
          f"smoke team access: a namespace made before team-access.yaml fails {r.stdout[-600:]!r}")
    check("FAIL namespace c-half has no developers' binding (customer-developers-edit or -view): team-access.yaml is "
          "missing" in r.stdout.splitlines(),
          "smoke team access: viewers only, without the annotation that says it is meant, fails")
    # An annotation on a binding of another group does not excuse the missing developers' binding.
    r = run(names("c-x"), [rolebinding("c-x", "customer-viewers-view", VIEW, "view"),
                           rolebinding("c-x", "other", "oidc:customer-lab", "view", excl)], can)
    check("FAIL namespace c-x has no developers' binding" in r.stdout and "keeps developers out" not in r.stdout,
          "smoke team access: the annotation counts on the viewers' binding only")
    # An edit binding that names the viewers, or a view one for a hand-made group, is not the developers'.
    r = run(names("c-y"), [rolebinding("c-y", "customer-developers-edit", "oidc:customer-devs", "edit"),
                           rolebinding("c-y", "customer-viewers-view", VIEW, "view")], can)
    check("FAIL namespace c-y has no developers' binding" in r.stdout,
          "smoke team access: only a binding of customer-developers is the developers'")
    # A review that answers wrong fails: a developer who can read a platform Secret.
    wrong = dict(can)
    wrong[f"{DEV} get secrets -n kube-system"] = "yes"
    wrong[f"{VIEW} get secrets -n c-example"] = "yes"
    r = run(names("c-example"), [b for b in good if b["metadata"]["namespace"] == "c-example"], wrong)
    check(re.search(r"^FAIL a developer reads no Secret in kube-system \(answer: yes\)$", r.stdout, re.M) is not None
          and re.search(r"^FAIL a viewer reads no Secret in c-example \(answer: yes\)$", r.stdout, re.M) is not None,
          f"smoke team access: a developer who reads a platform Secret, a viewer who reads Secrets, fail {r.stdout[-500:]!r}")
    # A binding stored before mainbus-customer-binding-subjects, naming everybody, still applies: FAIL, by name.
    broad = [rolebinding("c-example", "customer-developers-edit", DEV, "edit"),
             rolebinding("c-example", "customer-viewers-view", VIEW, "view"),
             rolebinding("c-example", "all", "system:authenticated", "view"),
             rolebinding("c-example", "ops", "oidc:mainbus-vpn-users", "edit"),
             rolebinding("c-example", "other-ns-sas", "system:serviceaccounts:c-shop", "view"),
             rolebinding("c-example", "platform-sas", "system:serviceaccounts:mainbus-vpn", "view"),
             rolebinding("mainbus-x", "platform-binding", "system:authenticated", "view")]
    r = run(names("c-example"), broad, can)
    lines = r.stdout.splitlines()
    check("FAIL RoleBinding c-example/all names system:authenticated; delete it (the policy refuses it from now on)" in lines
          and "FAIL RoleBinding c-example/ops names oidc:mainbus-vpn-users; delete it (the policy refuses it from now on)"
          in lines and "FAIL RoleBinding c-example/platform-sas names system:serviceaccounts:mainbus-vpn; delete it "
          "(the policy refuses it from now on)" in lines
          and not [ln for ln in lines if "other-ns-sas" in ln or "platform-binding" in ln],
          f"smoke team access: stored bindings naming everybody, the operator's groups or a platform namespace's service "
          f"accounts fail by name; another customer namespace's service accounts and a platform namespace's binding do not")
    check("ok   no RoleBinding in a customer namespace names a system: group or user or an oidc:mainbus-* group"
          in run(names("c-example"), good, can).stdout.splitlines(),
          "smoke team access: no such binding passes")
    # No listing: a FAIL, never a pass.
    r = run(None, [], can)
    check("FAIL could not list the customer namespaces and their RoleBindings" in r.stdout.splitlines(),
          "smoke team access: a failed list is a FAIL")


def wgp_user(identifier, sources):
    # What GET /user/all of wg-portal v2.4.0 answers per user (models.User):
    # no password and no API token in a list; AuthSources is the sources of
    # the user's Authentications.
    return {"Identifier": identifier, "Email": identifier if "@" in identifier else "", "AuthSources": sources,
            "IsAdmin": identifier == "mainbus-admin", "Disabled": False, "Locked": False, "PeerCount": 1}


def smoke_wgp_users_cases(s):
    # No wg-portal user but the local admin has a "db" authentication: users
    # born from a sign-in through authentik are "oauth" only; a user made in
    # the form is "db", and one who later signs in through authentik has both.
    if not (s.repo / "environments" / "lab").exists():
        s.environment("lab", "lab.example.test", "https://192.0.2.1:6443")
    admin = wgp_user("mainbus-admin", ["db"])
    alice = wgp_user("alice@example.test", ["oauth"])
    bob = wgp_user("bob@example.test", ["oauth"])
    carol = wgp_user("carol@example.test", ["db"])
    dave = wgp_user("dave@example.test", ["db", "oauth"])
    nodes = "node-1 10.77.0.11\n"

    def run(users, status="200"):
        s.kubectl_log.unlink(missing_ok=True)
        return s.run("smoke.sh", "lab", STUB_NODES=nodes, STUB_WGP_ADMIN="mainbus-admin",
                     STUB_WGP_USERS=json.dumps(users), STUB_WGP_STATUS=status)

    r = run([admin, alice, bob])
    check(re.search(r"^ok   no wg-portal user but the local admin \(mainbus-admin\) has a local password$", r.stdout, re.M)
          is not None and "FAIL wg-portal user" not in r.stdout,
          f"smoke: only the local admin is db: passes {r.stdout[-700:]!r}")
    calls = [ast.literal_eval(ln) for ln in s.kubectl_log.read_text().splitlines()] if s.kubectl_log.exists() else []
    api_sh = (ROOT / "ansible/roles/vpn_operator_peer/files/api.sh").read_text().rstrip("\n")
    # The calls: the admin's name from the pod's environment, then
    # files/api.sh itself run in the pod with GET /user/all. Nothing else is
    # on the command line: the admin's API token is read by the script from
    # the pod's own environment (WG_PORTAL_CORE_ADMIN_API_TOKEN).
    head = ["-n", "mainbus-vpn", "exec", "deploy/wg-portal", "-c", "wg-portal", "--"]
    check(calls == [head + ["printenv", "WG_PORTAL_CORE_ADMIN_USER"],
                    head + ["bash", "-c", api_sh, "api", "GET", "/user/all"]]
          and "WG_PORTAL_CORE_ADMIN_API_TOKEN" in api_sh,
          f"smoke: the users come from files/api.sh run in the wg-portal pod (GET /user/all), the token never on the command line {str(calls)[:300]}")

    r = run([admin, alice, carol, dave, bob])
    fails = re.findall(r"^FAIL wg-portal user (\S+) has a local \(db\) authentication", r.stdout, re.M)
    check(fails == ["carol@example.test", "dave@example.test"] and r.returncode == 1,
          f"smoke: a user other than the admin with a db source fails, by name (also one who has oauth too) {fails} {r.returncode}")
    check("alice@example.test" not in "".join(l for l in r.stdout.splitlines() if "wg-portal user" in l)
          and "mainbus-admin has" not in r.stdout,
          "smoke: an oauth-only user and the local admin are not named")

    r = run([admin, alice], status="401")
    check(re.search(r"^FAIL wg-portal's users could not be read through its API \(admin 'mainbus-admin', HTTP '401'\)$",
                    r.stdout, re.M) is not None,
          f"smoke: an API that refuses fails the check, it does not pass it {r.stdout[-500:]!r}")


def smoke_alerts_cases(s):
    # The firing alerts are asked of amtool in Alertmanager's pod, whose image
    # has no wget; an answer that cannot be read is a warning, never "ok".
    if not (s.repo / "environments" / "lab").exists():
        s.environment("lab", "lab.example.test", "https://192.0.2.1:6443")
    none = "ok   no alert firing besides Watchdog"

    def run(answer):
        out = s.run("smoke.sh", "lab", STUB_NODES="node-1 10.77.0.11\n", STUB_ALERTS=answer).stdout
        return out.split("== Alerts\n")[-1].splitlines()

    watchdog = {"labels": {"alertname": "Watchdog", "severity": "none"}}
    down = {"labels": {"alertname": "NodeDown", "namespace": "x", "severity": "critical"}}
    for answer in ([], [watchdog]):
        out = run(json.dumps(answer))
        check(none in out, f"smoke alerts: {len(answer)} alerts, none but Watchdog, passes {out}")
    out = run(json.dumps([watchdog, down, down]))
    check(none not in out and any(re.fullmatch(r"WARN firing: 2 NodeDown x critical", ln) for ln in out),
          f"smoke alerts: a firing alert warns, counted {out}")
    for answer in ("", "null", "Error: connection refused"):
        out = run(answer)
        check(none not in out and "WARN Alertmanager's alerts not read (amtool in pod alertmanager-0)" in out,
              f"smoke alerts: the answer {answer!r} warns, it does not pass {out}")


def main():
    s = Scratch()
    try:
        credentials_cases(s)
        smoke_cases(s)
        smoke_oom_cases(s)
        smoke_wgp_users_cases(s)
        smoke_alerts_cases(s)
        smoke_team_access_cases(s)
    finally:
        shutil.rmtree(s.dir, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} check(s) of the environment scripts failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
