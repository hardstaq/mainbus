"""Runs the customer network boundary (platform/customer-namespaces/policy/
network.yaml) on a real installation, from real pods: what a pod in a
customer namespace reaches, and what it does not (README "Network
boundary"). The kind proof of that README shows the policy's semantics on
Calico; this shows them on an installation, its own platform included.

    uv run python tests/customer_layer/network_live.py --env <env> [--keep] [--image <busybox>]
    mainbus test-customer-network -e <env>

Only on an installation whose stage is lab or pre (ADR-0027; read from
environment.yml as bin/mainbus reads it, a missing key is prod). It holds
the environment's host lock (bin/mainbus, MAINBUS_LOCK_DIR or /tmp), so it
never runs beside mainbus up or another run of this host; it does not take
the in-cluster Lease. Run by mainbus test-full, as one of its phases, it runs
under the cycle's lock and Lease, as scripts/smoke.sh does. Every kubectl call names the environment's kubeconfig
(the one bin/mainbus locate names, scripts/mainbus_locate.py), never the
user's default.

What it creates, all labelled mainbus.hardstaq.com/test=network-live, and
deletes at the end unless --keep:

- two customer namespaces, c-netcheck-a and c-netcheck-b, as the namespace
  policy requires them, each with the customer-quota and customer-limits
  the requires-quota and requires-limits policies need (built from
  environment.yml customer_namespaces.quota and .container, as the lab's
  example is);
- busybox pods serving HTTP on 8080 from /tmp (non-root, restricted Pod
  Security), each pinned to another node, and a Service for two of them;
- a control pod of the same kind in a platform namespace (default
  mainbus-monitoring), on the node of the customer client.

Every target the boundary should close is probed from the customer pod and
from the control pod. A platform namespace has NetworkPolicies of its own,
so a target closed to the control pod too proves nothing about the
boundary: the case reports "boundary proven" only where the control pod
reaches the target, and "not proven (closed by its own policy)" otherwise.
Either way the case passes if the customer pod got what it should. The
script exits non-zero on any failed case.

Traefik's vpn entrypoint is open to customer pods (the exception
vpn-entrypoint): the customer pod fetches
authentik's OIDC discovery document as https://auth.<domain>, as a customer
application signing in with authentik would (busybox wget, which does not
validate the certificate).

The customer backup gateway is open to customer pods (the exception
customer-backup-gateway, ADR-0045): its Service on 8080
is an open case, skipped while it has no ready pod; the platform's backup
gateway stays a closed case.

A customer Service may not claim a platform address through externalIPs
(mainbus-customer-services, CVE-2020-8554): a server dry run in
c-netcheck-a with traefik-vpn's ClusterIP, then a node's address, each must
be refused by that policy. Nothing is stored.
"""

import argparse
import fcntl
import getpass
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import yaml

# The resolver (scripts/mainbus_locate.py,
# https://docs.hardstaq.com/mainbus/environments.html).
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import mainbus_locate  # noqa: E402

ROOT = Path(__file__).parents[2]
STAGES_ALLOWED = ("lab", "pre")
TEST_LABEL = {"mainbus.hardstaq.com/test": "network-live"}
NS_A, NS_B = "c-netcheck-a", "c-netcheck-b"
CONTROL = "netcheck-control"
DEFAULT_IMAGE = "docker.io/library/busybox:1.37.0"
# Platform Services the boundary closes to customer pods, as namespace,
# Service, port. A Service the installation does not have is skipped and
# reported; the list is the platform's (README "Network boundary").
PLATFORM_SERVICES = [
    ("mainbus-authentik", "authentik-server", 80),
    ("mainbus-monitoring", "monitoring-prometheus", 9090),
    ("mainbus-monitoring", "monitoring-alertmanager", 9093),
    ("mainbus-monitoring", "loki", 3100),
    ("mainbus-monitoring", "grafana", 80),
    ("mainbus-db", "platform-rw", 5432),
    ("longhorn-system", "longhorn-backend", 9500),
    ("mainbus-forgejo", "forgejo-http", 3000),
    ("mainbus-vaultwarden", "vaultwarden", 80),
    ("mainbus-mail-relay", "mail-relay", 587),
    ("mainbus-backup", "backup-gateway", 8080),
    ("mainbus-ui", "mainbus-ui", 80),
    ("flux-system", "source-controller", 80),
    ("cert-manager", "cert-manager-webhook", 443),
    ("kubevirt", "virt-api", 443),
    ("mainbus-vpn", "wg-portal", 80),
]
# Platform pods probed by their IP, not through a Service: namespace, label
# selector, port, what it is.
PLATFORM_PODS = [
    ("mainbus-authentik", "app.kubernetes.io/component=server", 9000, "authentik server pod IP"),
    ("mainbus-db", "cnpg.io/instanceRole=primary", 5432, "CNPG primary pod IP"),
]
# Platform Services the boundary's exceptions open to customer pods, other
# than Traefik's (open_cases): namespace, Service, port, exception. The
# customer backup gateway (ADR-0045) answers S3 on 8080; the platform's
# backup gateway beside it stays in PLATFORM_SERVICES, closed.
EXCEPTION_SERVICES = [
    ("mainbus-backup", "customer-backup-gateway", 8080, "customer-backup-gateway"),
]
failures = []
counts = {"ok": 0, "proven": 0, "unproven": 0, "skipped": 0}


# --- Pure parts (tests/customer_layer/test_network_live.py) ----------------

def stage_of(env_doc):
    """The installation's stage as bin/mainbus (read_stage) and
    ansible/inventory/group_vars/all.yml read it: a missing key is prod."""
    return (((env_doc or {}).get("all") or {}).get("vars") or {}).get("mainbus_env", {}).get("stage") or "prod"


def stage_refusal(env, stage):
    """None when the stage allows this test, else why it is refused."""
    if stage in STAGES_ALLOWED:
        return None
    return (f"network_live: refused, environment {env} is stage '{stage}' (ADR-0027); "
            "it creates namespaces and pods, so it runs only on lab or pre.")


@dataclass
class Case:
    msg: str
    want: str          # "open" or "closed", from the customer pod
    host: str
    port: int | None   # None: a DNS lookup of host
    paired: bool = False   # also probed from the control pod


def verdict(want, got, control=None, paired=False):
    """(passed, note) for a case. A closed case that is paired is proven
    only if the control pod reaches the same target."""
    if got != want:
        return False, f"want {want}, got {got}"
    if not (paired and want == "closed"):
        return True, got
    if control == "open":
        return True, "closed, boundary proven"
    if control == "closed":
        return True, "closed, not proven (closed by its own policy)"
    return True, f"closed, not proven (control probe: {control})"


def nslookup_addresses(out):
    """The IPv4 answers in busybox nslookup's output: the addresses after the
    first Name line (the lines before it are the server's)."""
    _, sep, answers = out.partition("Name:")
    if not sep:
        return []
    found = []
    for a in re.findall(r"Address(?: \d+)?:\s*([0-9.]+)\b", answers):
        try:
            ipaddress.IPv4Address(a)
        except ValueError:
            continue
        found.append(a)
    return found


def open_cases(vpn, node_ip):
    """What a customer pod reaches outside the customer layer: DNS, Traefik
    (its vpn entrypoint through the exception vpn-entrypoint),
    the API, the internet and the nodes."""
    return [
        Case("DNS through CoreDNS", "open", "kubernetes.default.svc.cluster.local", None),
        Case("Traefik web", "open", "rke2-traefik.kube-system.svc", 80),
        Case("Traefik websecure", "open", "rke2-traefik.kube-system.svc", 443),
        Case(f"Traefik vpn entrypoint (traefik-vpn {vpn}; exception vpn-entrypoint)", "open", vpn, 443),
        Case("Kubernetes API Service", "open", "kubernetes.default.svc", 443),
        Case("internet 1.1.1.1:443", "open", "1.1.1.1", 443),
        Case(f"node kubelet {node_ip}:10250 (documented gap: the nodes are open)", "open", node_ip, 10250),
    ]


def exception_cases(services):
    """The open cases of EXCEPTION_SERVICES that have a ready endpoint here
    (services: a set of (namespace, name)), and the others, to report as
    skipped: an installation without the Service, or before mainbus
    secrets-init made the customer gateway's key (its pods wait for it)."""
    cases, missing = [], []
    for ns, name, port, rule in EXCEPTION_SERVICES:
        if (ns, name) in services:
            cases.append(Case(f"Service {ns}/{name}:{port} (exception {rule})", "open", f"{name}.{ns}.svc", port))
        else:
            missing.append(f"Service {ns}/{name}:{port}")
    return cases, missing


# authentik's application for the API server (platform/authentik/blueprints/
# kubernetes.yaml): on every installation, issuer per provider.
DISCOVERY_APPLICATION = "kubernetes"


def discovery_url(domain):
    return f"https://auth.{domain}/application/o/{DISCOVERY_APPLICATION}/.well-known/openid-configuration"


def discovery_command(url):
    """busybox wget, the probe pods' only HTTPS client. It completes TLS 1.2
    but never validates a certificate (it says so on stderr), so this case
    proves the path and authentik's answer, not the customer's trust in
    mainbus-ca (README "Exceptions")."""
    return ["timeout", "12", "wget", "-q", "-T", "8", "-O", "-", url]


def discovery_issuer(out):
    """The issuer of the first JSON object in the output (wget's stderr note
    may follow it), or None."""
    start = out.find("{")
    if start < 0:
        return None
    try:
        doc, _ = json.JSONDecoder().raw_decode(out[start:])
    except ValueError:
        return None
    return doc.get("issuer") if isinstance(doc, dict) else None


def pick_nodes(nodes_doc):
    """Names of the Ready, schedulable nodes, sorted."""
    names = []
    for n in nodes_doc.get("items", []):
        ready = any(c.get("type") == "Ready" and c.get("status") == "True"
                    for c in n.get("status", {}).get("conditions", []))
        if ready and not n.get("spec", {}).get("unschedulable"):
            names.append(n["metadata"]["name"])
    return sorted(names)


def namespace_doc(name):
    return {"apiVersion": "v1", "kind": "Namespace", "metadata": {
        "name": name,
        "labels": {"mainbus.hardstaq.com/layer": "customer", "pod-security.kubernetes.io/enforce": "baseline",
                   "pod-security.kubernetes.io/warn": "restricted", **TEST_LABEL},
        "annotations": {"kustomize.toolkit.fluxcd.io/prune": "disabled"}}}


def quota_docs(namespace, cn):
    """customer-quota and customer-limits, as platform/forgejo/
    customer-objects/example writes them, from environment.yml's
    customer_namespaces (quota, container)."""
    q, c = cn["quota"], cn["container"]
    return [
        {"apiVersion": "v1", "kind": "ResourceQuota",
         "metadata": {"name": "customer-quota", "namespace": namespace, "labels": TEST_LABEL},
         "spec": {"hard": {"requests.cpu": str(q["cpu"]), "requests.memory": str(q["memory"]),
                           "limits.memory": str(q["memory"]), "requests.storage": str(q["storage"]),
                           "services.loadbalancers": "0", "services.nodeports": "0"}}},
        {"apiVersion": "v1", "kind": "LimitRange",
         "metadata": {"name": "customer-limits", "namespace": namespace, "labels": TEST_LABEL},
         "spec": {"limits": [{"type": "Container",
                              "defaultRequest": {"cpu": str(c["cpu"]), "memory": str(c["memory"])},
                              "default": {"memory": str(c["memory"])}}]}},
    ]


def pod_doc(namespace, name, node, image):
    """busybox httpd on 8080 from /tmp, non-root, Pod Security restricted."""
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {
        "name": name, "namespace": namespace, "labels": {"app": name, **TEST_LABEL}},
        "spec": {
            "nodeName": node,
            "terminationGracePeriodSeconds": 1,
            "automountServiceAccountToken": False,
            "containers": [{
                "name": "c", "image": image,
                "command": ["sh", "-c",
                            "mkdir -p /tmp/www && echo hi > /tmp/www/index.html && exec httpd -f -p 8080 -h /tmp/www"],
                "ports": [{"containerPort": 8080, "name": "http"}],
                "resources": {"requests": {"cpu": "10m", "memory": "16Mi"},
                              "limits": {"cpu": "100m", "memory": "32Mi"}},
                "securityContext": {"allowPrivilegeEscalation": False, "runAsNonRoot": True, "runAsUser": 65534,
                                    "capabilities": {"drop": ["ALL"]},
                                    "seccompProfile": {"type": "RuntimeDefault"}}}]}}


def service_doc(namespace, name):
    return {"apiVersion": "v1", "kind": "Service", "metadata": {
        "name": name, "namespace": namespace, "labels": TEST_LABEL},
        "spec": {"selector": {"app": name}, "ports": [{"port": 8080, "targetPort": 8080}]}}


def external_ip_service_doc(namespace, name, address):
    """A customer Service claiming a platform address through externalIPs
    (CVE-2020-8554), which mainbus-customer-services refuses. Only ever sent
    as a server dry run."""
    doc = service_doc(namespace, name)
    doc["spec"]["externalIPs"] = [address]
    return doc


def external_ip_verdict(code, out):
    """ok and a note: the dry run must be refused by the customer policy, not
    by anything else (RBAC, a typo)."""
    if code == 0:
        return False, "admitted: a customer Service may claim a platform address"
    if "mainbus-customer-services" in out:
        return True, "refused by mainbus-customer-services"
    return False, f"refused, but not by mainbus-customer-services: {out[:160]}"


# The customer's own same-namespace-only policy of
# platform/customer-namespaces/README.md, named as MainBus's: this test
# applies it, not a customer (every policy MainBus creates is mainbus-*).
SAME_NAMESPACE_ONLY_NAME = "mainbus-test-same-namespace-only"
SAME_NAMESPACE_ONLY = {
    "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
    "metadata": {"name": SAME_NAMESPACE_ONLY_NAME, "namespace": NS_B, "labels": TEST_LABEL},
    "spec": {"podSelector": {}, "policyTypes": ["Ingress"], "ingress": [{"from": [{"podSelector": {}}]}]}}


# --- Against the installation ---------------------------------------------

class Cluster:
    def __init__(self, kubeconfig, env):
        self.base = [kubectl_binary(env), "--kubeconfig", str(kubeconfig)]

    def run(self, *args, stdin=None, timeout=60):
        try:
            p = subprocess.run([*self.base, *args], input=stdin, capture_output=True, text=True,
                               timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return 124, "kubectl timed out"
        return p.returncode, (p.stdout + p.stderr).strip()

    def json(self, *args):
        code, out = self.run(*args, "-o", "json")
        if code != 0:
            sys.exit(f"kubectl {' '.join(args)}: {out[:300]}")
        return json.loads(out)

    def apply(self, docs, dry=False):
        body = "\n---\n".join(yaml.safe_dump(d) for d in docs)
        return self.run("apply", "--server-side", "--field-manager=network-live",
                        *(["--dry-run=server"] if dry else []), "-f", "-", stdin=body)

    def probe(self, ns, pod, case):
        """open, closed, or error (kubectl could not run it in the pod)."""
        if case.port is None:
            cmd = ["timeout", "6", "nslookup", case.host]
        else:
            cmd = ["timeout", "4", "nc", "-z", "-w", "3", case.host, str(case.port)]
        code, out = self.run("-n", ns, "exec", pod, "-c", "c", "--", *cmd, timeout=30)
        if code == 0:
            return "open"
        if re.search(r"Error from server|error: |Unable to connect|kubectl timed out", out):
            return f"error ({out[:120]})"
        return "closed"

    def probe_retry(self, ns, pod, case, want):
        """A closed result where open is expected is tried once more, so one
        lost packet does not fail a case."""
        got = self.probe(ns, pod, case)
        if got == "closed" and want == "open":
            got = self.probe(ns, pod, case)
        return got


def kubectl_binary(env):
    """The pinned kubectl of the environment's release, as bin/mainbus finds
    it (scripts/tools-bin.sh)."""
    found = subprocess.run([str(ROOT / "scripts/tools-bin.sh"), env], capture_output=True, text=True)
    pinned = Path(found.stdout.strip() or "/nonexistent") / "kubectl"
    return os.environ.get("MAINBUS_KUBECTL") or (str(pinned) if os.access(pinned, os.X_OK) else "kubectl")


def under_lock_holder(env, path):
    """True in a child of the run holding this environment's lock, as the
    run frame's inside_lock_holder (cli/src/run/lock.rs): the exported
    MAINBUS_LOCK_ENV and MAINBUS_LOCK_PID name it and a live pid, the lock
    file names that pid, and the lock is held (mainbus test-full runs this as
    a phase)."""
    pid = os.environ.get("MAINBUS_LOCK_PID", "")
    if os.environ.get("MAINBUS_LOCK_ENV") != env or not pid.isdigit():
        return False
    try:
        os.kill(int(pid), 0)
        if not path.read_text().startswith(f"pid {pid}, "):
            return False
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def hold_lock(env, verb="test-customer-network"):
    """The host lock of the run frame (cli/src/run/lock.rs): refuse while any run
    holds it, and hold it until this one ends. Under the run that holds it
    (mainbus test-full), run under that one's: None. verb names the holder in
    the lock file (mainbus test-public-ingress shares this lock)."""
    path = Path(os.environ.get("MAINBUS_LOCK_DIR", "/tmp")) / f"mainbus-{env}.lock"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        sys.exit(f"The lock {path} is not a regular file.")
    if under_lock_holder(env, path):
        print(f"Under run {os.environ['MAINBUS_LOCK_PID']}, which holds the lock of {env}.", file=sys.stderr)
        return None
    if not path.exists():
        old = os.umask(0)
        try:
            path.touch(mode=0o666)
        finally:
            os.umask(old)
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"Another mainbus run is changing environment {env}: {path.read_text().strip()}")
    # Who holds it, in bin/mainbus's words, for a run it refuses meanwhile.
    try:
        path.write_text(f"pid {os.getpid()}, mainbus {verb}, by {getpass.getuser()}@{os.uname().nodename}, "
                        f"from {ROOT}, since {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n")
    except OSError:
        print(f"Could not write this run into {path}; the lock holds all the same.", file=sys.stderr)
    return fd


def report(case, ok, note):
    if not ok:
        failures.append(case.msg)
    elif note.endswith("boundary proven"):
        counts["proven"] += 1
    elif "not proven" in note:
        counts["unproven"] += 1
    if ok:
        counts["ok"] += 1
    print(("ok   " if ok else "FAIL ") + f"{case.msg} ({note})", flush=True)


def run_cases(k, client, control, cases):
    """Probes every case from the customer client, and the paired ones from
    the control pod too, in parallel; prints in order."""
    with ThreadPoolExecutor(max_workers=8) as pool:
        mine = [pool.submit(k.probe_retry, client[0], client[1], c, c.want) for c in cases]
        theirs = [pool.submit(k.probe_retry, control[0], control[1], c, "open") if c.paired else None
                  for c in cases]
        for c, m, t in zip(cases, mine, theirs):
            report(c, *verdict(c.want, m.result(), t.result() if t else None, c.paired))


def wait_ready(k, pods, timeout=180):
    for ns, name in pods:
        code, out = k.run("-n", ns, "wait", "--for=condition=Ready", f"pod/{name}", f"--timeout={timeout}s",
                          timeout=timeout + 15)
        if code != 0:
            sys.exit(f"pod {ns}/{name} is not Ready: {out[:300]}")


def cleanup(k, control_ns, wait=True, settle=180, poll=5):
    """Deletes what an earlier or this run made, and only that: an object of
    these names without the test's label is left alone and stops the run.
    With wait, waits for them to go, then reads again every poll seconds
    for up to settle seconds until each read finds nothing, and returns
    (still there, could not be read): both empty when all is gone."""
    objects = (["-n", control_ns, "pod", CONTROL], ["namespace", NS_A], ["namespace", NS_B])
    for what in objects:
        code, out = k.run("get", *what, "-o", "json")
        if code != 0:
            continue
        if json.loads(out)["metadata"].get("labels", {}).get("mainbus.hardstaq.com/test") != "network-live":
            sys.exit(f"{' '.join(what)} exists and was not made by this test: not touching it")
        k.run("delete", *what, "--wait=false")
    if not wait:
        return [], []
    for ns in (NS_A, NS_B):
        k.run("wait", "--for=delete", f"namespace/{ns}", "--timeout=180s", timeout=200)
    k.run("-n", control_ns, "wait", "--for=delete", f"pod/{CONTROL}", "--timeout=60s", timeout=75)
    # Read again rather than trust the waits' exit codes: gone is a read
    # that succeeds and finds nothing.
    deadline = time.monotonic() + settle
    while True:
        left, unread = [], []
        for what in objects:
            name = f"pod {control_ns}/{CONTROL}" if what[0] == "-n" else " ".join(what)
            code, out = k.run("get", *what, "--ignore-not-found", "-o", "name")
            if code != 0:
                unread.append(name)
            elif out.strip():
                left.append(name)
        if not (left or unread) or time.monotonic() >= deadline:
            return left, unread
        time.sleep(poll)


def cleanup_problem(left, unread):
    """The message for what cleanup() returned, or "" when all is gone."""
    return "; ".join(([f"still there after the wait: {', '.join(left)}"] if left else [])
                     + ([f"could not read (so not known to be gone): {', '.join(unread)}"] if unread else []))


def main():
    ap = argparse.ArgumentParser(description="The customer network boundary on a lab or pre installation.")
    ap.add_argument("--env", required=True, help="the environment, by name (bin/mainbus locate)")
    ap.add_argument("--image", default=DEFAULT_IMAGE, help=f"busybox image (default {DEFAULT_IMAGE})")
    ap.add_argument("--control-namespace", default="mainbus-monitoring", help="platform namespace of the control pod")
    ap.add_argument("--keep", action="store_true", help="keep the namespaces and pods")
    args = ap.parse_args()

    try:
        loc = mainbus_locate.locate(args.env, live=True)
    except mainbus_locate.Refused as e:
        sys.exit(str(e))
    env_dir = Path(loc["env_dir"])
    env_doc = yaml.safe_load((env_dir / "inventory/environment.yml").read_text())
    refusal = stage_refusal(args.env, stage_of(env_doc))
    if refusal:
        sys.exit(refusal)
    kubeconfig = Path(loc["kubeconfig"])
    if not kubeconfig.is_file():
        sys.exit(f"{kubeconfig}: no kubeconfig for {args.env}")
    mainbus_env = env_doc["all"]["vars"]["mainbus_env"]
    domain = mainbus_env["domain"]
    _lock = hold_lock(args.env)
    print(f"network_live: environment {args.env}, stage {stage_of(env_doc)}", flush=True)
    k = Cluster(kubeconfig, args.env)
    ctl_ns = args.control_namespace
    if k.run("get", "namespace", ctl_ns)[0] != 0:
        sys.exit(f"control namespace {ctl_ns} does not exist")
    code, out = k.run("version", "-o", "json")
    print("server:", json.loads(out[out.index("{"):]).get("serverVersion", {}).get("gitVersion") if code == 0
          else out[:200], flush=True)
    nodes = pick_nodes(k.json("get", "nodes"))
    if len(nodes) < 2:
        sys.exit(f"needs two Ready, schedulable nodes, found {nodes}")
    node_a, node_b = nodes[0], nodes[1]
    node_a2 = nodes[2] if len(nodes) > 2 else nodes[1]

    problem = cleanup_problem(*cleanup(k, ctl_ns))
    if problem:
        sys.exit(f"what an earlier run made: {problem}")
    try:
        # --- What the test runs in --------------------------------------------
        for ns in (NS_A, NS_B):
            code, out = k.apply([namespace_doc(ns)])
            if code != 0:
                sys.exit(f"namespace {ns}: {out[:300]}")
            code, out = k.apply(quota_docs(ns, mainbus_env["customer_namespaces"]))
            if code != 0:
                sys.exit(f"quota and limits of {ns}: {out[:300]}")
        docs = [pod_doc(NS_A, "nt-a", node_a, args.image), pod_doc(NS_B, "nt-b", node_b, args.image),
                pod_doc(NS_A, "nt-a2", node_a2, args.image), pod_doc(ctl_ns, CONTROL, node_a, args.image),
                service_doc(NS_A, "nt-a2"), service_doc(NS_B, "nt-b")]
        # The requires-quota and requires-limits policies read the quota and
        # limits through an informer, which may not have seen them yet.
        for _ in range(10):
            code, out = k.apply(docs)
            if code == 0 or "customer-quota" not in out and "customer-limits" not in out:
                break
            time.sleep(3)
        if code != 0:
            sys.exit(f"pods and Services: {out[:400]}")
        wait_ready(k, [(NS_A, "nt-a"), (NS_B, "nt-b"), (NS_A, "nt-a2"), (ctl_ns, CONTROL)])
        a, b = k.json("-n", NS_A, "get", "pod", "nt-a"), k.json("-n", NS_B, "get", "pod", "nt-b")
        a_ip, b_ip = a["status"]["podIP"], b["status"]["podIP"]
        print(f"nodes: nt-a and control on {node_a}, nt-b on {node_b}, nt-a2 on {node_a2}", flush=True)
        client, control = (NS_A, "nt-a"), (ctl_ns, CONTROL)

        print("== priority", flush=True)
        pc = k.json("get", "priorityclass", "mainbus-customer")
        got = (a["spec"].get("priorityClassName"), a["spec"].get("priority"))
        ok = got == ("mainbus-customer", pc.get("value"))
        report(Case("a customer pod naming no class gets mainbus-customer", "open", "", None), ok,
               f"{got[0]}, {got[1]}" if ok else f"want mainbus-customer, {pc.get('value')}; got {got}")

        print("== customer to customer", flush=True)
        run_cases(k, client, control, [
            Case("to a pod in another customer namespace, another node", "open", b_ip, 8080),
            Case("to a Service in another customer namespace", "open", f"nt-b.{NS_B}.svc", 8080),
            Case("to its own namespace's Service, another node", "open", "nt-a2", 8080),
        ])

        print("== DNS, ingress, API, internet, nodes", flush=True)
        vpn = k.json("-n", "kube-system", "get", "svc", "traefik-vpn")["spec"]["clusterIP"]
        node_ip = next(x["address"] for x in k.json("get", "node", node_b)["status"]["addresses"]
                       if x["type"] == "InternalIP")
        run_cases(k, client, control, open_cases(vpn, node_ip))
        # A customer Service may not claim a platform address through
        # externalIPs (mainbus-customer-services, CVE-2020-8554): a server
        # dry run, nothing is stored and kube-proxy sees nothing.
        for what, address in (("traefik-vpn's ClusterIP", vpn), ("a node's address", node_ip)):
            code, out = k.apply([external_ip_service_doc(NS_A, "nt-external", address)], dry=True)
            report(Case(f"a customer Service with externalIPs {address} ({what})", "closed", address, None),
                   *external_ip_verdict(code, out))
        # The platform names resolve, inside the cluster, to traefik-vpn,
        # which the exception vpn-entrypoint opens (README "Exceptions"): a
        # customer application reaches
        # authentik by its name, its OIDC discovery document included.
        auth = f"auth.{domain}"
        # The trailing dot keeps the pod's search domains out of it; the exit
        # code is not read, since an empty AAAA answer may set it.
        _, out = k.run("-n", NS_A, "exec", "nt-a", "-c", "c", "--", "timeout", "6", "nslookup", auth + ".",
                       timeout=30)
        answers = nslookup_addresses(out)
        report(Case(f"{auth} resolves in the cluster to traefik-vpn", "open", auth, None), answers == [vpn],
               f"{answers}" if answers == [vpn] else f"want [{vpn}], got {answers or out[:160]}")
        run_cases(k, client, control, [Case(f"{auth}:443 (authentik for a customer application)", "open",
                                            auth, 443)])
        url = discovery_url(domain)
        _, out = k.run("-n", NS_A, "exec", "nt-a", "-c", "c", "--", *discovery_command(url), timeout=30)
        issuer = discovery_issuer(out)
        want_issuer = url.removesuffix(".well-known/openid-configuration")
        report(Case(f"authentik's OIDC discovery document from a customer pod ({url})", "open", auth, 443),
               issuer == want_issuer,
               f"issuer {issuer}" if issuer == want_issuer else f"want issuer {want_issuer}, got {issuer or out[:160]}")

        print("== platform Services and pods", flush=True)
        services = {(s["metadata"]["namespace"], s["metadata"]["name"])
                    for s in k.json("get", "svc", "-A")["items"]}
        cases = []
        for ns, name, port in PLATFORM_SERVICES:
            if (ns, name) not in services:
                counts["skipped"] += 1
                print(f"skip Service {ns}/{name}:{port} (not on this installation)", flush=True)
                continue
            cases.append(Case(f"Service {ns}/{name}:{port}", "closed", f"{name}.{ns}.svc", port, paired=True))
        for ns, selector, port, what in PLATFORM_PODS:
            items = [p for p in k.json("-n", ns, "get", "pods", "-l", selector)["items"]
                     if p.get("status", {}).get("podIP") and p["status"].get("phase") == "Running"]
            if not items:
                counts["skipped"] += 1
                print(f"skip {what} (no running pod {ns} {selector})", flush=True)
                continue
            cases.append(Case(f"{what} {items[0]['status']['podIP']}:{port} directly", "closed",
                              items[0]["status"]["podIP"], port, paired=True))
        run_cases(k, client, control, cases)

        print("== platform Services the exceptions open", flush=True)
        ready = set()
        for ns, name, _port, _rule in EXCEPTION_SERVICES:
            if (ns, name) not in services:
                continue
            slices = k.json("-n", ns, "get", "endpointslices", "-l", f"kubernetes.io/service-name={name}")["items"]
            if any((e.get("conditions") or {}).get("ready") for s in slices for e in s.get("endpoints") or []):
                ready.add((ns, name))
        cases, missing = exception_cases(ready)
        for what in missing:
            counts["skipped"] += 1
            print(f"skip {what} (not on this installation, or no ready pod yet)", flush=True)
        run_cases(k, client, control, cases)

        print("== platform to customer", flush=True)
        run_cases(k, control, client, [Case(f"control pod in {ctl_ns} to a customer pod", "open", a_ip, 8080)])

        print("== the customer's own NetworkPolicy", flush=True)
        code, out = k.apply([SAME_NAMESPACE_ONLY])
        if code != 0:
            sys.exit(f"NetworkPolicy: {out[:300]}")
        probe = Case(f"from {NS_A} to {NS_B} with {NS_B}'s same-namespace-only policy", "closed", b_ip, 8080)
        for _ in range(10):   # Felix needs a moment for a new policy
            if k.probe(*client, probe) == "closed":
                break
            time.sleep(2)
        run_cases(k, client, control, [probe])
        run_cases(k, control, client, [Case(f"from the platform ({ctl_ns}) to {NS_B} with that policy", "closed",
                                            b_ip, 8080)])
        k.run("-n", NS_B, "delete", "networkpolicy", SAME_NAMESPACE_ONLY_NAME)
    finally:
        # Under mainbus test-full (no lock of its own) the next phase is a
        # drill, which must not find the namespaces still Terminating: wait,
        # and fail when they are not gone.
        if not args.keep:
            problem = cleanup_problem(*cleanup(k, ctl_ns, wait=_lock is None))
        if _lock is not None:
            os.close(_lock)
    print(f"== summary: {counts['ok']} ok ({counts['proven']} boundary proven, {counts['unproven']} not proven: "
          f"closed by their own policy), {len(failures)} failed, {counts['skipped']} skipped", flush=True)
    if problem:
        print(f"FAIL cleanup: {problem}; the next phase could find them Terminating", flush=True)
    sys.exit(1 if failures or problem else 0)


if __name__ == "__main__":
    main()
