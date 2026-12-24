#!/usr/bin/env python3
"""Who can read the platform CA's key, the Secret cert-manager/mainbus-ca.
Read-only: two kubectl get calls, nothing is written to the cluster.

    uv run python scripts/ca-key-readers.py [ENV]        (mainbus ca-key-readers -e ...)
    uv run python scripts/ca-key-readers.py --from FILE  (a saved kubectl get -o json)

Walks every ClusterRoleBinding and every RoleBinding in cert-manager, takes
the rules of the role each one binds (aggregated ClusterRoles as the API
server filled them in) and lists each subject that can:

- read the Secret: get, list or watch on secrets in cert-manager (also *,
  and resourceNames that leave mainbus-ca in);
- reach it another way: create pods or workloads in cert-manager (mount the
  Secret), exec or attach into its pods, mint a token for one of its service
  accounts, nodes/proxy (the kubelet's exec), impersonate, or bind and
  escalate roles.

Each subject must be in platform/mainbus-ca/key-readers.yaml, under read or
indirect, with the reason it needs that. A subject that is not, fails the
check (exit 1): either the new reader is trimmed, or the operator adds it with
its reason. Allowed subjects that no longer have access are listed so the
allowlist can shrink; they do not fail it. Who can sign with the CA through
cert-manager (a Certificate naming the ClusterIssuer) is a different
question; see platform/mainbus-ca/README.md.

ENV has no default: without it, MAINBUS_ENV (eval "$(bin/mainbus use <env>)").
Its kubeconfig is always the one bin/mainbus locate names: a KUBECONFIG in
the shell (mainbus use exports one) is ignored, so the cluster audited is the
one named. kubectl is the pinned one of its release (the resolver's bin_dir,
~/.cache/mainbus/bin/<release>), or the one on PATH. Run it with a
cluster-admin kubeconfig (it lists RBAC).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

# The resolver (scripts/mainbus_locate.py,
# https://docs.hardstaq.com/mainbus/environments.html): run with python
# -I, so its directory is put on the path by hand.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import mainbus_locate  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST = ROOT / "platform/mainbus-ca/key-readers.yaml"
NAMESPACE = "cert-manager"
SECRET = "mainbus-ca"

READ_VERBS = {"get", "list", "watch"}
WORKLOADS = {
    "": {"pods", "replicationcontrollers"},
    "apps": {"deployments", "daemonsets", "statefulsets", "replicasets"},
    "batch": {"jobs", "cronjobs"},
}
WRITE_VERBS = {"create", "update", "patch"}


def _has(values, *wanted):
    values = set(values or [])
    return "*" in values or bool(values & set(wanted))


def _grants(rule, groups, resources, verbs, names=None):
    """Whether one PolicyRule allows any of verbs on any of resources, for one
    of names when given (None: any name; resourceNames then do not narrow)."""
    if not _has(rule.get("apiGroups"), *groups):
        return False
    if not _has(rule.get("resources"), *resources):
        return False
    if not _has(rule.get("verbs"), *verbs):
        return False
    only = rule.get("resourceNames")
    return not only or names is None or bool(set(only) & set(names))


def ways(rule, cluster_wide, accounts=None):
    """What one rule lets its subject do to the CA's key: a set of words.
    accounts: the service accounts of cert-manager (None: unknown, so a
    token rule narrowed by resourceNames still counts)."""
    found = set()
    if _grants(rule, [""], ["secrets"], READ_VERBS, [SECRET]):
        found.add("read")
    for group, kinds in WORKLOADS.items():
        if _grants(rule, [group], kinds, WRITE_VERBS if group else {"create"}):
            found.add("create pods or workloads")
    if _grants(rule, [""], ["pods/exec", "pods/attach"], {"create", "get"}) \
            or _grants(rule, [""], ["pods/ephemeralcontainers"], {"update", "patch"}):
        found.add("exec into pods")
    if _grants(rule, [""], ["serviceaccounts/token"], {"create"}, accounts):
        found.add("mint service account tokens")
    if _grants(rule, ["rbac.authorization.k8s.io"], ["roles", "clusterroles"], {"bind", "escalate"}):
        found.add("bind or escalate roles")
    if cluster_wide:
        if _grants(rule, [""], ["nodes/proxy"], {"get", "create"}):
            found.add("nodes/proxy")
        if _grants(rule, ["", "authentication.k8s.io"], ["users", "groups", "serviceaccounts", "uids",
                                                          "userextras/*"], {"impersonate"}):
            found.add("impersonate")
    return found


def subject_name(s, binding_ns):
    if s["kind"] == "ServiceAccount":
        return f"ServiceAccount {s.get('namespace') or binding_ns}/{s['name']}"
    return f"{s['kind']} {s['name']}"


def readers(items):
    """{subject: {way: [binding, ...]}} from ClusterRoles, ClusterRoleBindings,
    and the Roles, RoleBindings and ServiceAccounts of cert-manager (others
    are ignored)."""
    roles = {}
    accounts = sorted(o["metadata"]["name"] for o in items if o["kind"] == "ServiceAccount"
                      and o["metadata"].get("namespace") == NAMESPACE) or None
    for o in items:
        m = o["metadata"]
        if o["kind"] == "ClusterRole":
            roles[("ClusterRole", m["name"])] = o.get("rules") or []
        elif o["kind"] == "Role" and m.get("namespace") == NAMESPACE:
            roles[("Role", m["name"])] = o.get("rules") or []
    found = {}
    for b in items:
        m = b["metadata"]
        if b["kind"] == "ClusterRoleBinding":
            cluster_wide, where = True, f"ClusterRoleBinding/{m['name']}"
        elif b["kind"] == "RoleBinding" and m.get("namespace") == NAMESPACE:
            cluster_wide, where = False, f"RoleBinding/{NAMESPACE}/{m['name']}"
        else:
            continue
        ref = b["roleRef"]
        rules = roles.get((ref["kind"], ref["name"]), [])
        got = set().union(*(ways(r, cluster_wide, accounts) for r in rules)) if rules else set()
        for s in b.get("subjects") or []:
            entry = found.setdefault(subject_name(s, m.get("namespace")), {})
            for w in got:
                entry.setdefault(w, []).append(f"{where} ({ref['kind']}/{ref['name']})")
    return {k: v for k, v in found.items() if v}


def judge(found, allow):
    """(failures, stale): subjects not allowed for what they can do, and
    allowed subjects that can no longer do it."""
    read_ok = allow.get("read") or {}
    indirect_ok = allow.get("indirect") or {}
    failures = []
    for subject, how in sorted(found.items()):
        if "read" in how:
            if subject not in read_ok:
                failures.append((subject, "read", how["read"]))
        elif subject not in read_ok and subject not in indirect_ok:
            failures.append((subject, ", ".join(sorted(how)), sorted({b for v in how.values() for b in v})))
    stale = sorted(s for s in read_ok if "read" not in found.get(s, {}))
    stale += sorted(s for s in indirect_ok if s not in found)
    return failures, stale


def load_allowlist(path=ALLOWLIST):
    return yaml.safe_load(Path(path).read_text())


def kubectl_items(env):
    # Always the named environment's kubeconfig, never a KUBECONFIG from the
    # shell: mainbus use exports one, and an audit of the wrong cluster
    # reported under this name would be a false pass (as smoke.sh does).
    try:
        loc = mainbus_locate.locate(env or None, live=True)
    except mainbus_locate.Refused as e:
        sys.exit(str(e))
    # The pinned kubectl of the environment's release (the resolver's bin_dir).
    kubectl = Path(loc["bin_dir"] or "/nonexistent") / "kubectl"
    kubectl = str(kubectl) if os.access(kubectl, os.X_OK) else shutil.which("kubectl")
    if not kubectl:
        sys.exit("kubectl not found: run mainbus tools")
    run_env = dict(os.environ, KUBECONFIG=loc["kubeconfig"])
    print(f"ca-key-readers: environment {loc['name']} ({loc['kubeconfig']})", file=sys.stderr)
    items = []
    for args in (["get", "clusterroles,clusterrolebindings"],
                 ["-n", NAMESPACE, "get", "roles,rolebindings,serviceaccounts"]):
        out = subprocess.run([kubectl, *args, "-o", "json"], env=run_env,
                             check=True, capture_output=True, text=True).stdout
        items += json.loads(out)["items"]
    return items


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("env", nargs="?", default="")
    p.add_argument("--from", dest="source", help="kubectl get -o json output (a List), instead of the cluster")
    a = p.parse_args()
    items = json.loads(Path(a.source).read_text())["items"] if a.source else kubectl_items(a.env)
    allow = load_allowlist()
    found = readers(items)
    failures, stale = judge(found, allow)
    for subject, how in sorted(found.items()):
        kind = "read    " if "read" in how else "indirect"
        mark = "FAIL" if any(f[0] == subject for f in failures) else "ok  "
        print(f"{mark} {kind} {subject}: {', '.join(sorted(how))}")
    for subject, how, via in failures:
        print(f"\nnot in {ALLOWLIST.relative_to(ROOT)}: {subject} ({how})")
        for v in via:
            print(f"    via {v}")
    for s in stale:
        print(f"\nallowed but no longer has access (remove it from the allowlist): {s}")
    print(f"\n{len(found)} subjects, {len(failures)} not allowed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
