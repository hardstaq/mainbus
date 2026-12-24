"""Who can reach the CA's key, offline. Part of mainbus test.

scripts/ca-key-readers.py judges a running cluster's RBAC against
platform/mainbus-ca/key-readers.yaml. This proves, without a cluster:

- the judgement on fixtures: each way to the Secret cert-manager/mainbus-ca
  is found, rules that do not reach it are not, and a subject missing from
  the allowlist fails;
- the repository's own RBAC (every ClusterRole, Role and binding under
  platform/, the vendored KubeVirt and CDI manifests included) adds no
  subject the allowlist lacks;
- kube-prometheus-stack's values keep its three former readers off Secrets
  outside mainbus-monitoring (platform/monitoring-metrics: Grafana's sidecars,
  kube-state-metrics, the Prometheus Operator). The chart's RBAC is rendered
  only by helm-controller, so its values are held here and the rendering is
  checked live by the script;
- the live run audits the cluster it names: the named environment's
  kubeconfig, never a KUBECONFIG of another one in the shell (mainbus use
  exports one), on a stub kubectl in a throwaway HOME and MAINBUS_REPOS.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("ca_key_readers", ROOT / "scripts/ca-key-readers.py")
ckr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ckr)
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class TaggedLoader(yaml.SafeLoader):
    pass


TaggedLoader.add_multi_constructor("!", lambda loader, suffix, node: None)


def cr(name, *rules):
    return {"kind": "ClusterRole", "metadata": {"name": name}, "rules": list(rules)}


def role(ns, name, *rules):
    return {"kind": "Role", "metadata": {"name": name, "namespace": ns}, "rules": list(rules)}


def rule(groups, resources, verbs, names=None):
    r = {"apiGroups": groups, "resources": resources, "verbs": verbs}
    if names:
        r["resourceNames"] = names
    return r


def sa(ns, name):
    return {"kind": "ServiceAccount", "name": name, "namespace": ns}


def crb(name, ref, *subjects):
    return {"kind": "ClusterRoleBinding", "metadata": {"name": name},
            "roleRef": {"kind": "ClusterRole", "name": ref}, "subjects": list(subjects)}


def rb(ns, name, kind, ref, *subjects):
    return {"kind": "RoleBinding", "metadata": {"name": name, "namespace": ns},
            "roleRef": {"kind": kind, "name": ref}, "subjects": list(subjects)}


def ways_of(items, subject):
    return set(ckr.readers(items).get(subject, {}))


# >>> The judgement, on fixtures >>>
SECRETS_READ = rule([""], ["secrets"], ["get", "list", "watch"])
cases = [
    ("get on secrets, cluster-wide", [cr("r", SECRETS_READ), crb("b", "r", sa("x", "y"))], {"read"}),
    ("only watch", [cr("r", rule([""], ["secrets"], ["watch"])), crb("b", "r", sa("x", "y"))], {"read"}),
    ("wildcards", [cr("r", rule(["*"], ["*"], ["*"])), crb("b", "r", sa("x", "y"))],
     {"read", "create pods or workloads", "exec into pods", "mint service account tokens",
      "bind or escalate roles", "nodes/proxy", "impersonate"}),
    ("resourceNames naming the CA's Secret",
     [cr("r", rule([""], ["secrets"], ["get"], ["mainbus-ca"])), crb("b", "r", sa("x", "y"))], {"read"}),
    ("resourceNames naming another Secret",
     [cr("r", rule([""], ["secrets"], ["get"], ["other"])), crb("b", "r", sa("x", "y"))], set()),
    ("create secrets only", [cr("r", rule([""], ["secrets"], ["create"])), crb("b", "r", sa("x", "y"))], set()),
    ("another API group's secrets", [cr("r", rule(["example.com"], ["secrets"], ["get"])),
                                     crb("b", "r", sa("x", "y"))], set()),
    ("a Role in cert-manager", [role("cert-manager", "r", SECRETS_READ),
                                rb("cert-manager", "b", "Role", "r", sa("x", "y"))], {"read"}),
    ("a ClusterRole bound in cert-manager", [cr("r", SECRETS_READ),
                                             rb("cert-manager", "b", "ClusterRole", "r", sa("x", "y"))], {"read"}),
    ("a ClusterRole bound in another namespace", [cr("r", SECRETS_READ),
                                                  rb("c-acme", "b", "ClusterRole", "r", sa("x", "y"))], set()),
    ("a Role of another namespace", [role("c-acme", "r", SECRETS_READ),
                                     rb("c-acme", "b", "Role", "r", sa("x", "y"))], set()),
    # The API server fills in an aggregated ClusterRole's rules; the script
    # reads them as they are.
    ("an aggregated ClusterRole", [dict(cr("agg", SECRETS_READ), aggregationRule={"clusterRoleSelectors": []}),
                                   crb("b", "agg", sa("x", "y"))], {"read"}),
    ("create pods in cert-manager", [cr("r", rule([""], ["pods"], ["create"])),
                                     rb("cert-manager", "b", "ClusterRole", "r", sa("x", "y"))],
     {"create pods or workloads"}),
    ("patch Deployments", [cr("r", rule(["apps"], ["deployments"], ["patch"])), crb("b", "r", sa("x", "y"))],
     {"create pods or workloads"}),
    ("exec", [cr("r", rule([""], ["pods/exec"], ["create"])), crb("b", "r", sa("x", "y"))], {"exec into pods"}),
    ("nodes/proxy", [cr("r", rule([""], ["nodes/proxy"], ["get"])), crb("b", "r", sa("x", "y"))], {"nodes/proxy"}),
    ("impersonate", [cr("r", rule([""], ["serviceaccounts"], ["impersonate"])), crb("b", "r", sa("x", "y"))],
     {"impersonate"}),
    ("bind a ClusterRole", [cr("r", rule(["rbac.authorization.k8s.io"], ["clusterroles"], ["bind"], ["admin"])),
                            crb("b", "r", sa("x", "y"))], {"bind or escalate roles"}),
    # A token rule narrowed to an account cert-manager does not have.
    ("a token for another namespace's account",
     [cr("r", rule([""], ["serviceaccounts/token"], ["create"], ["canal"])), crb("b", "r", sa("x", "y")),
      {"kind": "ServiceAccount", "metadata": {"name": "cert-manager", "namespace": "cert-manager"}}], set()),
    ("a token for cert-manager's account",
     [cr("r", rule([""], ["serviceaccounts/token"], ["create"], ["cert-manager"])), crb("b", "r", sa("x", "y")),
      {"kind": "ServiceAccount", "metadata": {"name": "cert-manager", "namespace": "cert-manager"}}],
     {"mint service account tokens"}),
    ("view-like rules", [cr("r", rule([""], ["configmaps", "pods"], ["get", "list"])),
                         crb("b", "r", sa("x", "y"))], set()),
    ("an unknown role", [crb("b", "missing", sa("x", "y"))], set()),
]
for what, items, want in cases:
    got = ways_of(items, "ServiceAccount x/y")
    check(got == want, f"{what}: {sorted(want) or 'nothing'} (got {sorted(got) or 'nothing'})")

# A RoleBinding's ServiceAccount without a namespace is the binding's.
got = ckr.readers([cr("r", SECRETS_READ), rb("cert-manager", "b", "ClusterRole", "r", {"kind": "ServiceAccount",
                                                                                      "name": "y"})])
check(set(got) == {"ServiceAccount cert-manager/y"}, "a RoleBinding's ServiceAccount defaults to its namespace")
got = ckr.readers([cr("r", SECRETS_READ), crb("b", "r", {"kind": "Group", "name": "oidc:someone"})])
check(set(got) == {"Group oidc:someone"}, "groups are subjects of their own")

allow = {"read": {"ServiceAccount a/reader": "why"}, "indirect": {"ServiceAccount a/maker": "why",
                                                                   "ServiceAccount a/gone": "why"}}
found = {"ServiceAccount a/reader": {"read": ["x"]}, "ServiceAccount a/maker": {"exec into pods": ["x"]},
         "ServiceAccount a/new": {"read": ["ClusterRoleBinding/b"]},
         "ServiceAccount a/sneaky": {"create pods or workloads": ["x"]}}
fails, stale = ckr.judge(found, allow)
check([f[0] for f in fails] == ["ServiceAccount a/new", "ServiceAccount a/sneaky"],
      "a reader or an indirect subject missing from the allowlist fails")
check(ckr.judge({"ServiceAccount a/maker": {"read": ["x"]}}, allow)[0] != [],
      "an indirect subject that gains read fails until it is listed under read")
check(stale == ["ServiceAccount a/gone"], "an allowed subject without access is reported, not failed")
# <<< The judgement <<<

# >>> The allowlist >>>
allowlist = ckr.load_allowlist()
check(set(allowlist) == {"read", "indirect"}, "key-readers.yaml has read and indirect, nothing else")
entries = {**(allowlist.get("read") or {}), **(allowlist.get("indirect") or {})}
check(all(isinstance(v, str) and v.strip() for v in entries.values()), "every allowed subject has a reason")
check(not set(allowlist["read"]) & set(allowlist["indirect"]), "no subject is both read and indirect")
check(all(k.split(" ", 1)[0] in ("ServiceAccount", "User", "Group") for k in entries),
      "every allowed subject is a ServiceAccount, User or Group as the script prints it")
for forbidden in ("Group oidc:mainbus-viewers", "Group system:authenticated", "Group system:unauthenticated",
                  "Group system:serviceaccounts", "ServiceAccount mainbus-monitoring/grafana",
                  "ServiceAccount mainbus-monitoring/kube-state-metrics", "ServiceAccount mainbus-monitoring/monitoring-operator"):
    check(forbidden not in entries, f"{forbidden} is not allowed near the CA's key")
check(not any(k.startswith("Group oidc:customer") or "/c-" in k for k in entries),
      "no customer group or customer namespace account is allowed near the CA's key")
kustomization = yaml.safe_load((ROOT / "platform/mainbus-ca/kustomization.yaml").read_text())
check("key-readers.yaml" not in kustomization["resources"], "the allowlist is not applied as a manifest")
# <<< The allowlist <<<

# >>> The repository's own RBAC >>>
# Roles the repository binds but does not define, as Kubernetes ships them
# (read-relevant rules only).
BUILTIN = [cr("cluster-admin", rule(["*"], ["*"], ["*"])),
           cr("admin", SECRETS_READ, rule([""], ["pods"], ["create"])),
           cr("edit", SECRETS_READ, rule([""], ["pods"], ["create"])),
           cr("view", rule([""], ["configmaps", "pods"], ["get", "list", "watch"]))]
repo = []
for f in sorted((ROOT / "platform").rglob("*.yaml")):
    for doc in yaml.load_all(f.read_text(), Loader=TaggedLoader):
        if isinstance(doc, dict) and doc.get("kind") in ("ClusterRole", "Role", "ClusterRoleBinding", "RoleBinding",
                                                         "ServiceAccount") and "metadata" in doc:
            repo.append(doc)
check(len([d for d in repo if d["kind"].endswith("Binding")]) >= 10,
      f"the repository's bindings were found ({len([d for d in repo if d['kind'].endswith('Binding')])})")
found = ckr.readers(BUILTIN + repo)
fails, _ = ckr.judge(found, allowlist)
check(not fails, "every subject the repository's RBAC lets near the CA's key is in key-readers.yaml"
      + "".join(f"\n       {s} ({how}) via {', '.join(via)}" for s, how, via in fails))
check("Group oidc:mainbus-viewers" not in found, "authentik's viewers (view) cannot reach the CA's key")
# <<< The repository's own RBAC <<<

# >>> kube-prometheus-stack (platform/monitoring-metrics) >>>
hr = next(d for d in yaml.safe_load_all((ROOT / "platform/monitoring-metrics/helmrelease.yaml").read_text())
          if d and d.get("kind") == "HelmRelease")
ns = hr["metadata"]["namespace"]
v = hr["spec"]["values"]
rbac = {(d["kind"], d["metadata"]["name"]): d
        for d in yaml.safe_load_all((ROOT / "platform/monitoring-metrics/rbac.yaml").read_text()) if d}
check("rbac.yaml" in yaml.safe_load((ROOT / "platform/monitoring-metrics/kustomization.yaml").read_text())["resources"],
      "monitoring-metrics applies rbac.yaml")

ksm = v["kube-state-metrics"]
check("secrets" in (ksm.get("collectorsExclude") or []) and "secrets" not in (ksm.get("collectors") or []),
      "kube-state-metrics runs without its secrets collector (no list or watch on Secrets)")

gf = v["grafana"]
check(gf.get("rbac", {}).get("namespaced") is True and not gf["rbac"].get("extraClusterRoleRules"),
      "Grafana's RBAC is namespaced: no ClusterRole")
sidecar_role = rbac.get(("Role", gf["rbac"].get("useExistingRole")))
check(sidecar_role is not None and sidecar_role["metadata"]["namespace"] == ns
      and not ckr.readers([sidecar_role, rb("cert-manager", "b", "Role", sidecar_role["metadata"]["name"],
                                            sa(ns, "grafana"))]),
      "Grafana's sidecars use the Role grafana-sidecar in its namespace, which reads no Secrets")
check(not gf["rbac"].get("namespaces"), "Grafana gets no Role in other namespaces (rbac.namespaces)")
# The customer dashboards' sidecar (ADR-0036) reads ConfigMaps in every
# namespace: the repository's own ClusterRole, no Secrets.
cust_cr = rbac.get(("ClusterRole", "grafana-customer-dashboards"))
check(cust_cr is not None and not ckr.readers([cust_cr, crb("b", "grafana-customer-dashboards", sa(ns, "grafana"))]),
      "the customer dashboards' ClusterRole grafana-customer-dashboards reads no Secrets")
for kind in ("dashboards", "datasources"):
    sc = gf.get("sidecar", {}).get(kind, {})
    check(sc.get("resource") == "configmap" and sc.get("searchNamespace") == ns,
          f"Grafana's {kind} sidecar loads ConfigMaps from {ns} only")
for kind in ("alerts", "plugins", "notifiers"):
    check(not gf.get("sidecar", {}).get(kind, {}).get("enabled"),
          f"Grafana's {kind} sidecar stays off (it would watch Secrets)")

po = v["prometheusOperator"]
for key in ("prometheusInstanceNamespaces", "alertmanagerInstanceNamespaces", "alertmanagerConfigNamespaces",
            "thanosRulerInstanceNamespaces"):
    check(po.get(key) == [ns], f"the Prometheus Operator's {key} is [{ns}]")
check(not po.get("namespaces") and not hr["spec"]["values"].get("prometheusOperator", {}).get(
    "watchReferencedObjectsInAllNamespaces"),
      "the operator still reads monitors and rules in every namespace, Secrets only in its own")
patches = [p for r in hr["spec"].get("postRenderers") or [] for p in r.get("kustomize", {}).get("patches", [])
           if p.get("target", {}).get("kind") == "ClusterRole" and p["target"].get("name") == "monitoring-operator"]
ops = yaml.safe_load(patches[0]["patch"]) if len(patches) == 1 else []
check(ops[:3] == [{"op": "test", "path": "/rules/5/resources", "value": ["configmaps", "secrets"]},
                  {"op": "test", "path": "/rules/5/apiGroups", "value": [""]},
                  {"op": "replace", "path": "/rules/5/resources", "value": ["configmaps"]}],
      "a post-renderer takes Secrets out of the ClusterRole monitoring-operator, after testing the rule it patches")
check(ops[3:] == [{"op": "test", "path": "/rules/4/resources", "value": ["statefulsets"]},
                  {"op": "test", "path": "/rules/4/apiGroups", "value": ["apps"]},
                  {"op": "remove", "path": "/rules/4"}],
      "and StatefulSets, after the Secrets rule so no index shifts")
op_role, op_rb = rbac.get(("Role", "monitoring-operator")), rbac.get(("RoleBinding", "monitoring-operator"))
check(op_role is not None and op_role["metadata"]["namespace"] == ns
      and any(r["resources"] == ["secrets"] for r in op_role["rules"])
      and any(r["resources"] == ["statefulsets"] for r in op_role["rules"])
      and op_rb is not None and op_rb["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role",
                                                      "name": "monitoring-operator"}
      and op_rb["subjects"] == [sa(ns, "monitoring-operator")],
      f"the operator gets Secrets and StatefulSets from the Role monitoring-operator, in {ns} only")
# <<< kube-prometheus-stack <<<

# >>> Which cluster the live run reads >>>
# Logs the KUBECONFIG it was run with, answers an empty List.
STUB_KUBECTL = """#!/usr/bin/env bash
echo "$KUBECONFIG" >>"$STUB_KUBECTL_LOG"
echo '{"apiVersion": "v1", "kind": "List", "items": []}'
"""
ENVIRONMENT = ("---\nall:\n  vars:\n    mainbus_env:\n      release: v0.1.0\n      stage: lab\n"
               "      domain: {name}.example.test\n")
scratch = Path(tempfile.mkdtemp(prefix="mainbus-ca-key-readers-"))
try:
    home, repo, log = scratch / "home", scratch / "repo", scratch / "kubectl.log"
    # The pinned kubectl of the environments' release (the resolver's bin_dir).
    (home / ".cache/mainbus/bin/v0.1.0").mkdir(parents=True)
    (home / ".cache/mainbus/bin/v0.1.0/kubectl").write_text(STUB_KUBECTL)
    (home / ".cache/mainbus/bin/v0.1.0/kubectl").chmod(0o755)
    kubeconfigs = {}
    for name in ("ckra", "ckrb"):
        (repo / "environments" / name / "inventory").mkdir(parents=True)
        (repo / "environments" / name / "inventory/environment.yml").write_text(ENVIRONMENT.format(name=name))
        (repo / "environments" / name / ".secrets").mkdir()
        kubeconfigs[name] = str(repo / "environments" / name / ".secrets/kubeconfig")
        Path(kubeconfigs[name]).write_text("apiVersion: v1\n")

    def audit(*args, **extra):
        log.unlink(missing_ok=True)
        env = {k: v for k, v in os.environ.items() if k not in ("KUBECONFIG", "MAINBUS_ENV", "MAINBUS_ENV_DIR")}
        env.update(HOME=str(home), MAINBUS_REPOS=str(repo), STUB_KUBECTL_LOG=str(log), **extra)
        r = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/ca-key-readers.py"), *args],
                           capture_output=True, text=True, env=env, check=False, timeout=60)
        return r, (log.read_text().split() if log.exists() else [])

    # As after eval "$(bin/mainbus use ckra)": ckra's KUBECONFIG and MAINBUS_ENV.
    shell = {"KUBECONFIG": kubeconfigs["ckra"], "MAINBUS_ENV": "ckra"}
    r, used = audit("ckrb", **shell)
    check(r.returncode == 0 and used == [kubeconfigs["ckrb"]] * 2,
          f"ca-key-readers ckrb in a shell of ckra: both kubectl calls read ckrb's kubeconfig, got {used} "
          f"{r.stderr.strip()[-200:]}")
    check("environment ckrb" in r.stderr, "ca-key-readers says which environment it audits")
    r, used = audit(**shell)
    check(r.returncode == 0 and used == [kubeconfigs["ckra"]] * 2,
          f"ca-key-readers without a name takes MAINBUS_ENV ckra, got {used}")
    r, used = audit(KUBECONFIG=kubeconfigs["ckra"])
    check(r.returncode != 0 and not used and "No environment given" in r.stderr,
          f"ca-key-readers with a KUBECONFIG but no name and no MAINBUS_ENV: refused, kubectl not run {used}")
finally:
    shutil.rmtree(scratch, ignore_errors=True)
# <<< Which cluster the live run reads <<<

if failures:
    print(f"\n{len(failures)} check(s) failed")
    sys.exit(1)
