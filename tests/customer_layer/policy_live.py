"""Runs the customer namespace policies (platform/customer-namespaces/policy)
on a real API server: a throwaway kind cluster, never an installation. What
mainbus test cannot do offline: evaluate the ValidatingAdmissionPolicies' CEL
and the identity's RBAC as Kubernetes does.

    uv run python tests/customer_layer/policy_live.py [--image kindest/node:<v>] [--keep]

Needs kind, docker (or podman) and helm on the workstation, and mainbus test's
render first (tests/render/out/mainbus-environment.yaml, whose values Flux
would substitute). Creates the kind cluster mainbus-policy, installs
cert-manager's CRDs only (from the chart the release file pins, checked
against its chart_digest; no controller runs) and the ClusterNetworkPolicy
CRD of RKE2's rke2-canal chart (likewise; kind's own CNI enforces no policy,
so the network boundary is only checked to be a valid object here; its
semantics are in platform/customer-namespaces/README.md), CloudNativePG's and
the Barman Cloud plugin's CRDs (from the charts the release file pins, checked
against their chart_digest; no operator or plugin runs) and the VolumeSnapshot
CRDs RKE2 installs (tests/customer_layer/fixtures/volumesnapshot-crds.yaml,
each part checked against its sha256; no snapshot-controller runs), applies the
policies (and, as a server dry run, the SMTP egress block of
platform/mail-relay/egress, likewise only as a valid object) and the
example namespace of platform/forgejo/customer-objects as the
identity customer-objects, then checks each case below is allowed or
refused. Deletes the cluster at the end unless --keep. Every kubectl call
names its context, so no other cluster is touched.
"""

import argparse
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]
CLUSTER = "mainbus-policy"
CTX = f"kind-{CLUSTER}"
SA = "system:serviceaccount:flux-system:customer-objects"
CERT_MANAGER = "system:serviceaccount:cert-manager:cert-manager"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg, flush=True)


def kubectl(*args, stdin=None, as_user=None):
    """as_user: a user name, or (user, group) for an authentik user as the API
    server sees it."""
    who = ([] if not as_user else ["--as", as_user] if isinstance(as_user, str)
           else ["--as", as_user[0], "--as-group", as_user[1]])
    cmd = ["kubectl", "--context", CTX, *who, *args]
    p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, check=False)
    return p.returncode, (p.stdout + p.stderr).strip()


def substitute(text, values):
    return re.sub(r"(?<!\$)\$\{([_A-Za-z][_A-Za-z0-9]*)\}", lambda m: values[m.group(1)], text)


def apply(docs, as_user=None, dry=True, manager="policy-live"):
    body = "\n---\n".join(yaml.safe_dump(d) for d in docs)
    return kubectl("apply", "--server-side", f"--field-manager={manager}", *(["--dry-run=server"] if dry else []),
                   "-f", "-", stdin=body, as_user=as_user)


def case(want, msg, docs, as_user=None, dry=True, needle=None):
    code, out = apply(docs, as_user=as_user, dry=dry)
    ok = (code == 0) if want == "allow" else (code != 0 and (needle is None or needle in out))
    check(ok, f"{want}: {msg}" + ("" if ok else f" ({out[:300]})"))


def cert_manager_objects(release):
    """cert-manager's CRDs and the ClusterRoles its chart aggregates into
    view, edit and admin (what a customer admin may do with certificates),
    rendered from the chart the render's release file pins (mainbus_release)
    (certificates.cert_manager) after checking the archive's sha256 against
    chart_digest. No controller, webhook or approver runs."""
    entry = yaml.safe_load((ROOT / "releases" / f"{release}.yaml").read_text())[
        "certificates"]["cert_manager"]
    url = f"{entry['chart'].rstrip('/')}/charts/cert-manager-{entry['chart_version']}.tgz"
    # The chart host refuses urllib's default User-Agent.
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "mainbus-policy-live"}),
                                timeout=60) as r:
        data = r.read()
    if hashlib.sha256(data).hexdigest() != entry["chart_digest"]:
        sys.exit(f"{url}: sha256 is not chart_digest {entry['chart_digest']}")
    with tempfile.TemporaryDirectory() as d:
        tgz = Path(d) / "cert-manager.tgz"
        tgz.write_bytes(data)
        out = subprocess.run(["helm", "template", "cert-manager", str(tgz), "-n", "cert-manager",
                              "--set", "crds.enabled=true"], capture_output=True, text=True, check=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d and (
        d.get("kind") == "CustomResourceDefinition" or d.get("kind") == "ClusterRole"
        and any(k.startswith("rbac.authorization.k8s.io/aggregate-to-") for k in d["metadata"].get("labels", {})))]
    return ("\n---\n".join(yaml.safe_dump(d) for d in docs),
            sorted(f"{d['kind']}/{d['metadata']['name']}" for d in docs))


def chart_archive(entry):
    """The archive of a chart the release file pins, checked against its
    chart_digest. helm pull finds it in the repository's index."""
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(["helm", "pull", entry["chart_name"], "--repo", entry["chart"], "--version",
                        entry["chart_version"], "-d", d], capture_output=True, text=True, check=True)
        data = next(Path(d).glob("*.tgz")).read_bytes()
    if hashlib.sha256(data).hexdigest() != entry["chart_digest"]:
        sys.exit(f"{entry['chart_name']} {entry['chart_version']}: sha256 is not chart_digest {entry['chart_digest']}")
    return data


def network_policy_crds(release):
    """The ClusterNetworkPolicy CRD (policy.networking.k8s.io) of the
    rke2-canal chart the release file pins (networking.canal), which the
    network boundary is an object of."""
    entry = yaml.safe_load((ROOT / "releases" / f"{release}.yaml").read_text())[
        "networking"]["canal"]
    with tarfile.open(fileobj=io.BytesIO(chart_archive(entry)), mode="r:gz") as t:
        crds = [c for m in t.getmembers() if m.isfile() and Path(m.name).name.startswith("policy.networking.k8s.io_")
                for c in yaml.safe_load_all(t.extractfile(m).read().decode()) if c]
    return "\n---\n".join(yaml.safe_dump(c) for c in crds), sorted(c["metadata"]["name"] for c in crds)


def database_crds(release):
    """CloudNativePG's and the Barman Cloud plugin's CRDs, rendered from the
    charts the release file pins (db.cloudnative_pg, db.barman_cloud), each
    archive checked against its chart_digest. No operator or plugin runs."""
    db = yaml.safe_load((ROOT / "releases" / f"{release}.yaml").read_text())["db"]
    crds = []
    for entry, name in ((db["cloudnative_pg"], "cloudnative-pg"), (db["barman_cloud"], "plugin-barman-cloud")):
        entry = {"chart_name": name, **entry}
        with tempfile.TemporaryDirectory() as d:
            tgz = Path(d) / f"{name}.tgz"
            tgz.write_bytes(chart_archive(entry))
            out = subprocess.run(["helm", "template", name, str(tgz), "-n", "cnpg-system"], capture_output=True,
                                 text=True, check=True).stdout
        crds += [c for c in yaml.safe_load_all(out) if c and c.get("kind") == "CustomResourceDefinition"]
    return "\n---\n".join(yaml.safe_dump(c) for c in crds), sorted(c["metadata"]["name"] for c in crds)


SNAPSHOT_CRDS = ROOT / "tests/customer_layer/fixtures/volumesnapshot-crds.yaml"


def snapshot_parts(text):
    """The vendored fixture's parts (each an upstream file, from its "---" to
    the next) and the sha256 its header lists for them, in order."""
    head, sep, body = text.partition("\n---\n")
    sums = re.findall(r"^# sha256: ([0-9a-f]{64})$", head, re.M)
    parts = [("---\n" + p) for p in body.split("\n---\n")] if sep else []
    parts = [p + "\n" for p in parts[:-1]] + parts[-1:]
    return parts, sums


def snapshot_crds(path=SNAPSHOT_CRDS):
    """The VolumeSnapshot CRDs RKE2 installs, from the vendored fixture, each
    part checked against its sha256. Returns the text and the CRDs' names."""
    parts, sums = snapshot_parts(path.read_text())
    got = [hashlib.sha256(p.encode()).hexdigest() for p in parts]
    if not sums or got != sums:
        sys.exit(f"{path}: the parts' sha256 {got} are not the header's {sums}")
    names = sorted(d["metadata"]["name"] for p in parts for d in yaml.safe_load_all(p) if d)
    return "".join(parts), names


def flux_install(release):
    """The Flux Operator's manifest the release file pins (gitops), checked
    against its sha256, and a FluxInstance with the components and cluster
    settings of ansible/roles/flux/templates/flux-instance.yaml.j2 but no
    sync. The operator installs Flux's CRDs and the roles it aggregates into
    admin (flux-edit-flux-system), as on an installation; the controllers
    need not become ready for the cases below."""
    gitops = yaml.safe_load((ROOT / "releases" / f"{release}.yaml").read_text())["gitops"]
    with urllib.request.urlopen(urllib.request.Request(gitops["flux_operator_manifest_url"],
                                                       headers={"User-Agent": "mainbus-policy-live"}),
                                timeout=60) as r:
        data = r.read()
    if hashlib.sha256(data).hexdigest() != gitops["flux_operator_manifest_sha256"]:
        sys.exit(f"{gitops['flux_operator_manifest_url']}: sha256 is not {gitops['flux_operator_manifest_sha256']}")
    tpl = (ROOT / "ansible/roles/flux/templates/flux-instance.yaml.j2").read_text()
    inst = yaml.safe_load(re.sub(r"\{\{[^}]*\}\}", "x", tpl))
    inst["spec"].pop("sync", None)
    inst["spec"].pop("kustomize", None)
    inst["spec"]["distribution"]["version"] = gitops["flux"].removeprefix("v")
    return data.decode(), inst


def ns(name, labels=None, annotations=None):
    md = {"name": name}
    if labels is not None:
        md["labels"] = labels
    if annotations is not None:
        md["annotations"] = annotations
    return {"apiVersion": "v1", "kind": "Namespace", "metadata": md}


GOOD_LABELS = {"mainbus.hardstaq.com/layer": "customer", "pod-security.kubernetes.io/enforce": "baseline",
               "pod-security.kubernetes.io/warn": "restricted"}
GOOD_ANN = {"kustomize.toolkit.fluxcd.io/prune": "disabled"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", help="kind node image (default: kind's)")
    ap.add_argument("--keep", action="store_true", help="keep the kind cluster")
    args = ap.parse_args()

    values = yaml.safe_load((ROOT / "tests/render/out/mainbus-environment.yaml").read_text())["data"]
    dom = values["mainbus_domain"]
    policy = substitute(subprocess.run(["kubectl", "kustomize", str(ROOT / "platform/customer-namespaces/policy")],
                                       capture_output=True, text=True, check=True).stdout, values)
    # By kind, the first of each: access.yaml's RoleBinding (files in sorted order);
    # team-access.yaml's two come as their own list.
    example = {}
    for f in sorted((ROOT / "platform/forgejo/customer-objects/example").glob("*.yaml")):
        for d in yaml.safe_load_all(substitute(f.read_text(), values)):
            if d and f.name != "team-access.yaml":
                example.setdefault(d["kind"], d)
    team_access = [d for d in yaml.safe_load_all(substitute(
        (ROOT / "platform/forgejo/customer-objects/example/team-access.yaml").read_text(), values)) if d]

    existing = subprocess.run(["kind", "get", "clusters"], capture_output=True, text=True, check=True).stdout.split()
    if CLUSTER not in existing:
        subprocess.run(["kind", "create", "cluster", "--name", CLUSTER, *(["--image", args.image] if args.image else []),
                        "--wait", "120s"], check=True)
    try:
        code, out = kubectl("version", "-o", "json")
        print("server:", json.loads(out[out.index("{"):]).get("serverVersion", {}).get("gitVersion") if code == 0 else out)
        kubectl("create", "namespace", "flux-system")
        cm_docs, cm_names = cert_manager_objects(values["mainbus_release"])
        code, out = kubectl("apply", "--server-side", "-f", "-", stdin=cm_docs)
        check(code == 0 and sum(n.startswith("CustomResourceDefinition/") for n in cm_names) == 6
              and "ClusterRole/cert-manager-edit" in cm_names,
              f"cert-manager's CRDs and aggregated roles apply ({out[-300:] if code else cm_names})")
        np_docs, np_names = network_policy_crds(values["mainbus_release"])
        code, out = kubectl("apply", "--server-side", "-f", "-", stdin=np_docs)
        check(code == 0 and np_names == ["clusternetworkpolicies.policy.networking.k8s.io"],
              f"rke2-canal's ClusterNetworkPolicy CRD applies ({out[-300:] if code else np_names})")
        db_docs, db_names = database_crds(values["mainbus_release"])
        code, out = kubectl("apply", "--server-side", "-f", "-", stdin=db_docs)
        check(code == 0 and {"clusters.postgresql.cnpg.io", "backups.postgresql.cnpg.io",
                             "scheduledbackups.postgresql.cnpg.io", "poolers.postgresql.cnpg.io",
                             "databases.postgresql.cnpg.io", "objectstores.barmancloud.cnpg.io"} <= set(db_names),
              f"CloudNativePG's and the Barman Cloud plugin's CRDs apply ({out[-300:] if code else db_names})")
        vs_docs, vs_names = snapshot_crds()
        code, out = kubectl("apply", "--server-side", "-f", "-", stdin=vs_docs)
        check(code == 0 and vs_names == ["volumesnapshotclasses.snapshot.storage.k8s.io",
                                         "volumesnapshotcontents.snapshot.storage.k8s.io",
                                         "volumesnapshots.snapshot.storage.k8s.io"],
              f"the VolumeSnapshot CRDs apply ({out[-300:] if code else vs_names})")
        fo_docs, fi = flux_install(values["mainbus_release"])
        code, out = kubectl("apply", "--server-side", "-f", "-", stdin=fo_docs)
        check(code == 0, f"the pinned Flux Operator applies ({out[-300:] if code else 'applied'})")
        code, out = kubectl("-n", "flux-system", "rollout", "status", "deployment/flux-operator", "--timeout=300s")
        check(code == 0, "the Flux Operator runs" + (f" ({out[-200:]})" if code else ""))
        # The operator's own CRDs are established before it accepts a FluxInstance.
        kubectl("wait", "--for=condition=Established", "--timeout=60s", "crd", "--all")
        code, out = kubectl("apply", "--server-side", "-f", "-", stdin=yaml.safe_dump(fi))
        check(code == 0, f"the FluxInstance applies ({out[-300:] if code else fi['spec']['components']})")
        flux_crds = ["kustomizations.kustomize.toolkit.fluxcd.io", "helmreleases.helm.toolkit.fluxcd.io",
                     "alerts.notification.toolkit.fluxcd.io", "receivers.notification.toolkit.fluxcd.io",
                     "gitrepositories.source.toolkit.fluxcd.io"]
        for _ in range(120):
            code, _out = kubectl("get", "crd", *flux_crds)
            code2, _out = kubectl("get", "clusterrole", "flux-edit-flux-system")
            if code == 0 and code2 == 0:
                break
            time.sleep(2)
        check(code == 0 and code2 == 0, "the operator installs Flux's CRDs and flux-edit-flux-system")
        code, out = kubectl("wait", "--for=condition=Established", "--timeout=60s", "crd", "--all")
        check(code == 0, "the CRDs are established" + (f" ({out[-200:]})" if code else ""))
        code, out = kubectl("apply", "--server-side", "-f", "-", stdin=policy)
        check(code == 0, f"the policies apply ({out[-300:] if code else 'applied'})")
        # The groups' cluster-wide right, the namespace list (platform/cluster-access).
        rbac = subprocess.run(["kubectl", "kustomize", str(ROOT / "platform/cluster-access")], capture_output=True,
                              text=True, check=False)
        rbac_yaml = rbac.stdout if rbac.returncode == 0 else (ROOT / "platform/cluster-access/rbac.yaml").read_text()
        code, out = kubectl("apply", "--server-side", "-f", "-", stdin=rbac_yaml)
        check(code == 0, f"the cluster access RBAC applies ({out[-300:] if code else 'applied'})")
        # The SMTP egress block (platform/mail-relay/egress), the tier's other
        # ClusterNetworkPolicy: a valid object of rke2-canal's CRD (its CEL
        # included). kind's CNI enforces nothing; its decisions are mainbus test's.
        smtp = subprocess.run(["kubectl", "kustomize", str(ROOT / "platform/mail-relay/egress")],
                              capture_output=True, text=True, check=True).stdout
        code, out = kubectl("apply", "--server-side", "--dry-run=server", "-f", "-", stdin=smtp)
        check(code == 0 and "mainbus-smtp-egress" in out,
              f"the SMTP egress block is a valid ClusterNetworkPolicy ({out[-300:]})")
        # The policies' type checking, and the admission plugin's informer.
        for _ in range(30):
            code, out = kubectl("get", "validatingadmissionpolicies", "-o", "json")
            items = json.loads(out)["items"] if code == 0 else []
            if items and all(i.get("status", {}).get("observedGeneration") for i in items):
                break
            time.sleep(1)
        # The type checker does not know the ResourceList fields (maps of
        # quantities): ResourceQuota spec.hard, LimitRange default and
        # defaultRequest. Those warnings are expected; the cases below show
        # the expressions work at admission. Any other warning fails.
        warnings = [(i["metadata"]["name"], w["fieldRef"], f)
                    for i in items for w in (i.get("status", {}).get("typeChecking") or {}).get("expressionWarnings", [])
                    for f in re.findall(r"undefined field '([^']+)'", w["warning"]) or ["?"]]
        unexpected = sorted({w for w in warnings if w[2] not in ("hard", "default", "defaultRequest")})
        check(not unexpected, f"the policies type-check, ResourceList fields aside {unexpected or ''}")
        time.sleep(3)

        # --- The identity creates the lab's example: everything allowed. ----
        ex = [example["Namespace"], example["ResourceQuota"], example["LimitRange"], example["RoleBinding"]]
        case("allow", "the identity creates the example namespace, its quota, limits and access", ex[:1],
             as_user=SA, dry=False)
        case("allow", "... and the rest", ex[1:], as_user=SA, dry=False)
        case("allow", "... and its team access: edit for customer-developers, view for customer-viewers", team_access,
             as_user=SA, dry=False)
        target = example["Namespace"]["metadata"]["name"]

        # --- Namespaces --------------------------------------------------------
        case("allow", "the operator creates a platform namespace without labels", [ns("mainbus-test")])
        case("deny", "a platform namespace labelled as the customer layer",
             [ns("mainbus-test", GOOD_LABELS, GOOD_ANN)], needle="mainbus-customer-namespace")
        for bad in ("c-mainbus-x", "c-vpn", "c-kube-system", "c-auth", "c-", "c-Bad", "c-" + "a" * 41, "c-x-"):
            case("deny", f"namespace {bad!r}", [ns(bad, GOOD_LABELS, GOOD_ANN)], as_user=SA)
        case("deny", "the identity creates a namespace outside c-*", [ns("app", GOOD_LABELS, GOOD_ANN)], as_user=SA)
        case("deny", "a customer namespace without the customer label",
             [ns("c-nolabel", {k: v for k, v in GOOD_LABELS.items() if "layer" not in k}, GOOD_ANN)])
        case("deny", "a customer namespace with Pod Security privileged",
             [ns("c-priv", {**GOOD_LABELS, "pod-security.kubernetes.io/enforce": "privileged"}, GOOD_ANN)])
        case("deny", "a customer namespace without restricted warnings",
             [ns("c-nowarn", {k: v for k, v in GOOD_LABELS.items() if "warn" not in k}, GOOD_ANN)])
        case("deny", "a customer namespace Flux may prune", [ns("c-prune", GOOD_LABELS)], as_user=SA)
        case("allow", "a valid customer namespace c-shop-2", [ns("c-shop-2", GOOD_LABELS, GOOD_ANN)], as_user=SA)
        case("deny", "the identity labels kube-system", [ns("kube-system", {"x": "y"})], as_user=SA)
        code, out = kubectl("delete", "namespace", target, "--dry-run=server", as_user=SA)
        check(code != 0 and "forbidden" in out, f"deny: the identity deletes a customer namespace ({out[:160]})")

        # --- Quota and limits ---------------------------------------------------
        q = example["ResourceQuota"]
        hard = q["spec"]["hard"]

        def quota(**over):
            d = json.loads(json.dumps(q))
            d["spec"]["hard"] = {k: v for k, v in {**hard, **over}.items() if v is not None}
            return d

        case("allow", "the quota at the ceiling", [quota(**{"requests.cpu": values["customer_max_quota_cpu"],
                                                            "requests.storage": values["customer_max_quota_storage"]})],
             as_user=SA)
        case("deny", "requests.cpu above the ceiling", [quota(**{"requests.cpu": "1000"})], as_user=SA,
             needle="ceiling")
        case("deny", "limits.memory above the ceiling", [quota(**{"limits.memory": "1Ti"})], as_user=SA)
        case("deny", "requests.storage above the ceiling", [quota(**{"requests.storage": "100Ti"})], as_user=SA)
        case("deny", "a LoadBalancer Service allowed", [quota(**{"services.loadbalancers": "1"})], as_user=SA)
        case("deny", "the quota without requests.storage", [quota(**{"requests.storage": None})], as_user=SA)
        other = quota()
        other["metadata"]["name"] = "more"
        case("deny", "a second quota", [other], as_user=SA)
        scoped = quota()
        scoped["spec"]["scopes"] = ["NotBestEffort"]
        case("deny", "a scoped quota", [scoped], as_user=SA)
        lr = json.loads(json.dumps(example["LimitRange"]))
        lr["spec"]["limits"][0].pop("defaultRequest")
        case("deny", "a LimitRange without default requests", [lr], as_user=SA)
        dq = quota()
        dq["metadata"]["namespace"] = "default"
        case("deny", "the identity writes a quota into a platform namespace", [dq], as_user=SA)
        kubectl("create", "rolebinding", "probe", "-n", "default", "--clusterrole=view", "--group=x")
        code, out = kubectl("delete", "rolebinding", "probe", "-n", "default", "--dry-run=server", as_user=SA)
        check(code != 0, f"deny: the identity deletes a RoleBinding in a platform namespace ({out[:160]})")

        # --- RoleBindings ---------------------------------------------------------
        rb = example["RoleBinding"]

        def binding(group="oidc:customer-devs", role="admin", kind="Group", name="devs"):
            d = json.loads(json.dumps(rb))
            d["metadata"]["name"] = name
            d["subjects"] = [{"apiGroup": "rbac.authorization.k8s.io", "kind": kind, "name": group}]
            d["roleRef"]["name"] = role
            return d

        DEV, VIEWERS = "oidc:customer-developers", "oidc:customer-viewers"
        case("allow", "admin for oidc:customer-devs", [binding()], as_user=SA)
        case("allow", "admin for oidc:customer-admins", [binding("oidc:customer-admins", name="a")], as_user=SA)
        case("deny", "admin for oidc:mainbus-admins", [binding("oidc:mainbus-admins")], as_user=SA)
        case("deny", "admin for an authentik group without the prefix", [binding("customer-devs")], as_user=SA)
        case("deny", "cluster-admin for a customer group", [binding(role="cluster-admin")], as_user=SA)
        case("deny", "cluster-admin for oidc:customer-developers", [binding(DEV, "cluster-admin")], as_user=SA)
        case("deny", "cluster-admin for oidc:customer-admins", [binding("oidc:customer-admins", "cluster-admin")],
             as_user=SA)
        # edit only for customer-developers, view for it and customer-viewers, admin for neither.
        case("deny", "edit for another customer group", [binding(role="edit")], as_user=SA)
        case("deny", "edit for oidc:customer-admins", [binding("oidc:customer-admins", "edit")], as_user=SA)
        case("deny", "edit for oidc:customer-viewers", [binding(VIEWERS, "edit", name="customer-viewers-edit")],
             as_user=SA)
        case("allow", "edit for oidc:customer-developers", [binding(DEV, "edit", name="customer-developers-edit")],
             as_user=SA)
        case("allow", "view for oidc:customer-developers", [binding(DEV, "view", name="customer-developers-view")],
             as_user=SA)
        case("allow", "view for oidc:customer-viewers", [binding(VIEWERS, "view", name="customer-viewers-view")],
             as_user=SA)
        case("deny", "view for another customer group", [binding(role="view")], as_user=SA)
        case("deny", "view for oidc:mainbus-viewers", [binding("oidc:mainbus-viewers", "view")], as_user=SA)
        case("deny", "admin for oidc:customer-developers", [binding(DEV, "admin", name="dev-admin")], as_user=SA)
        case("deny", "admin for oidc:customer-viewers", [binding(VIEWERS, "admin", name="viewers-admin")], as_user=SA)
        two_groups = binding(DEV, "view", name="both")
        two_groups["subjects"].append({"apiGroup": "rbac.authorization.k8s.io", "kind": "Group", "name": VIEWERS})
        case("allow", "view for both groups in one binding", [two_groups], as_user=SA)
        two_groups["roleRef"]["name"] = "edit"
        case("deny", "edit for developers and viewers in one binding", [two_groups], as_user=SA)
        # A binding is not editable in its role (roleRef is immutable), so the
        # name carries it: the read-only variant is another name for view.
        for name, role in (("customer-developers-edit", "edit"), ("customer-developers-view", "view")):
            case("allow", f"{name}: {role} for oidc:customer-developers (as team-access.yaml writes it)",
                 [binding(DEV, role, name=name)], as_user=SA)
        sab = binding()
        sab["subjects"] = [{"kind": "ServiceAccount", "name": "default", "namespace": target}]
        case("deny", "admin for a service account", [sab], as_user=SA)
        sab_edit = binding(DEV, "edit", name="sa-edit")
        sab_edit["subjects"] = sab["subjects"]
        case("deny", "edit for a service account", [sab_edit], as_user=SA)

        # --- Workloads need the quota and limits ----------------------------------
        pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "p", "namespace": target},
               "spec": {"containers": [{"name": "c", "image": "registry.k8s.io/pause:3.10"}]}}
        case("allow", "a pod in the example namespace", [pod])
        kubectl("apply", "-f", "-", stdin=yaml.safe_dump(ns("c-empty", GOOD_LABELS, GOOD_ANN)))
        bare = json.loads(json.dumps(pod))
        bare["metadata"]["namespace"] = "c-empty"
        case("deny", "a pod in a customer namespace without quota", [bare], needle="no params found")
        pvc = {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": "d", "namespace": "c-empty"},
               "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}}
        case("deny", "a volume claim in a customer namespace without quota", [pvc])
        eq = quota()
        eq["metadata"]["namespace"] = "c-empty"
        kubectl("apply", "-f", "-", stdin=yaml.safe_dump(eq))
        time.sleep(2)
        case("deny", "a pod with the quota but without limits", [bare], needle="requires-limits")
        priv = json.loads(json.dumps(pod))
        priv["spec"]["containers"][0]["securityContext"] = {"privileged": True}
        case("deny", "a privileged pod (Pod Security baseline)", [priv], needle="baseline")

        # --- A customer admin (authentik group customer-admins) in its namespace -------
        alice = ("oidc:alice", "oidc:customer-admins")
        case("allow", "a customer admin runs a pod in its namespace", [pod], as_user=alice)
        case("deny", "a customer admin raises its own quota", [quota(**{"requests.cpu": "3"})], as_user=alice,
             needle="forbidden")
        case("deny", "a customer admin changes its LimitRange", [example["LimitRange"]], as_user=alice,
             needle="forbidden")
        case("deny", "a customer admin relabels its namespace (Pod Security)",
             [ns(target, {**GOOD_LABELS, "pod-security.kubernetes.io/enforce": "privileged"}, GOOD_ANN)],
             as_user=alice, needle="forbidden")
        case("deny", "a customer admin runs a pod in another customer namespace",
             [{**pod, "metadata": {"name": "p", "namespace": "c-shop-2"}}], as_user=alice, needle="forbidden")
        app_sa = {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
                  "metadata": {"name": "app", "namespace": target},
                  "subjects": [{"kind": "ServiceAccount", "name": "default", "namespace": target}],
                  "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "edit"}}
        case("allow", "a customer admin gives its application's service account edit", [app_sa], as_user=alice)

        # --- Who a binding may name (bindings.yaml), whoever writes it -----------------
        def hand(group, role="edit", kind="Group", name="hand", namespace=target):
            return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
                    "metadata": {"name": name, "namespace": namespace},
                    "subjects": [{"apiGroup": "rbac.authorization.k8s.io", "kind": kind, "name": group}],
                    "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": role}}

        broad = ["system:authenticated", "system:unauthenticated", "system:serviceaccounts",
                 "system:serviceaccounts:mainbus-monitoring", "system:serviceaccounts:kube-system",
                 "system:serviceaccounts:flux-system", "system:masters", "system:nodes",
                 "oidc:mainbus-admins", "oidc:mainbus-viewers", "oidc:mainbus-vpn-users"]
        for group in broad:
            case("deny", f"a customer admin binds edit to {group}", [hand(group)], as_user=alice,
                 needle="mainbus-customer-binding-subjects")
            case("deny", f"... the operator binds view to {group}", [hand(group, "view")],
                 needle="mainbus-customer-binding-subjects")
            case("deny", f"... the customer repository binds view to {group}", [hand(group, "view")], as_user=SA)
        case("deny", "a customer admin binds edit to the user system:anonymous", [hand("system:anonymous", kind="User")],
             as_user=alice, needle="mainbus-customer-binding-subjects")
        case("deny", "a customer admin binds edit to oidc:mainbus-admins as a User",
             [hand("oidc:mainbus-admins", kind="User")], as_user=alice, needle="mainbus-customer-binding-subjects")
        two_subjects = hand("oidc:customer-lab-dev")
        two_subjects["subjects"].append({"apiGroup": "rbac.authorization.k8s.io", "kind": "Group",
                                         "name": "system:authenticated"})
        case("deny", "a customer admin binds a good group and system:authenticated in one binding", [two_subjects],
             as_user=alice, needle="mainbus-customer-binding-subjects")
        # What stays possible: a contractor's hand-made group, an application's service
        # account, another customer namespace's service accounts, the customer's own groups and users.
        case("allow", "a customer admin binds edit to its own group oidc:customer-lab-dev", [hand("oidc:customer-lab-dev")],
             as_user=alice)
        case("allow", "a customer admin binds view to the group of another customer namespace's service accounts",
             [hand("system:serviceaccounts:c-shop-2", "view")], as_user=alice)
        case("allow", "a customer admin binds edit to a user (an authentik subject)",
             [hand("0123abcd", kind="User")], as_user=alice)
        case("allow", "a customer admin binds edit to a ServiceAccount",
             [{**hand("default"), "subjects": [{"kind": "ServiceAccount", "name": "default", "namespace": target}]}],
             as_user=alice)
        case("deny", "a customer admin binds view to system:serviceaccounts:c- (no namespace)",
             [hand("system:serviceaccounts:c-", "view")], as_user=alice, needle="mainbus-customer-binding-subjects")
        case("allow", "a platform namespace's binding to system:authenticated (outside customer namespaces)",
             [hand("system:authenticated", "view", namespace="default")])
        # An update is judged like a create: a stored binding cannot grow a broad subject.
        case("allow", "a customer admin stores a binding for its group", [hand("oidc:customer-lab-dev", name="stored")],
             as_user=alice, dry=False)
        case("deny", "... and turns it into system:authenticated (an update)",
             [hand("system:authenticated", name="stored")], as_user=alice, needle="mainbus-customer-binding-subjects")
        code, out = kubectl("-n", target, "delete", "rolebinding", "stored", "--wait=false", as_user=alice)
        check(code == 0, f"allow: a customer admin deletes a binding ({out[:160]})")

        # --- Developers and viewers (team-access.yaml, platform/cluster-access) --------------
        # The groups as the API server sees them: oidc:<group> from the token's groups claim.
        dev_p, view_p = ("oidc:dev1", DEV), ("oidc:viewer1", VIEWERS)

        def can(user, verb, resource, namespace=None, sub=None):
            args = ["auth", "can-i", verb, resource, *(["-n", namespace] if namespace else ["--all-namespaces"]),
                    *([f"--subresource={sub}"] if sub else [])]
            code, out = kubectl(*args, as_user=user)
            return code == 0 and out.splitlines()[0].split(" ")[0] == "yes"

        # edit in the namespace whose team-access.yaml says can deploy.
        check(can(dev_p, "create", "deployments.apps", target), "a developer creates a Deployment in a customer namespace")
        check(can(dev_p, "get", "secrets", target), "a developer reads Secrets in a namespace open to developers")
        check(can(dev_p, "create", "pods", target, "exec"), "a developer execs into a pod there")
        check(can(dev_p, "create", "kustomizations.kustomize.toolkit.fluxcd.io", target),
              "a developer creates a Flux Kustomization there (Flux's edit role aggregates into edit)")
        check(can(dev_p, "create", "helmreleases.helm.toolkit.fluxcd.io", target), "... and a HelmRelease")
        check(not can(dev_p, "create", "rolebindings.rbac.authorization.k8s.io", target),
              "a developer creates no RoleBinding (edit has none)")
        check(not can(dev_p, "create", "resourcequotas", target), "a developer changes no quota")
        check(not can(dev_p, "update", "limitranges", target), "a developer changes no LimitRange")
        check(not can(dev_p, "create", "namespaces"), "a developer creates no namespace")
        check(not can(dev_p, "get", "secrets", "default"), "a developer reads no Secret in a platform namespace")
        check(not can(dev_p, "get", "pods", "default"), "a developer reads no Pod in a platform namespace")
        check(not can(dev_p, "get", "pods", "kube-system"), "a developer reads no Pod in kube-system")
        check(not can(dev_p, "get", "secrets"), "a developer reads no Secret cluster-wide")
        check(not can(dev_p, "list", "pods"), "a developer lists no Pods cluster-wide")
        # A namespace without the binding of its own, c-shop-2, shows nothing.
        check(not can(dev_p, "get", "pods", "c-shop-2"), "a developer reads nothing in a namespace without team-access.yaml")
        # The namespace list: the three customer groups, cluster-wide, and nothing more.
        for who, label in ((dev_p, "a developer"), (view_p, "a viewer"), (("oidc:alice", "oidc:customer-admins"),
                                                                           "a customer admin")):
            for verb in ("get", "list", "watch"):
                check(can(who, verb, "namespaces"), f"{label} may {verb} namespaces")
            for verb in ("create", "update", "patch", "delete"):
                check(not can(who, verb, "namespaces"), f"{label} may not {verb} namespaces")
        check(not can(("oidc:nobody", "oidc:mainbus-vpn-users"), "list", "namespaces"),
              "somebody only in mainbus-vpn-users lists no namespace")
        # The viewer: view in the namespace, no Secrets, no exec.
        check(can(view_p, "get", "pods", target), "a viewer reads Pods in a customer namespace")
        check(can(view_p, "get", "pods", target, "log"), "... and their logs")
        check(can(view_p, "get", "configmaps", target), "... and ConfigMaps")
        check(not can(view_p, "get", "secrets", target), "a viewer reads no Secret")
        check(not can(view_p, "list", "secrets", target), "a viewer lists no Secret")
        check(not can(view_p, "create", "pods", target, "exec"), "a viewer execs nowhere")
        check(not can(view_p, "create", "deployments.apps", target), "a viewer creates nothing")
        check(not can(view_p, "get", "pods", "default"), "a viewer reads nothing in a platform namespace")
        # "Developers: read only" (view for customer-developers, decision 3): applied as the UI writes it.
        ro = [ns("c-readonly", GOOD_LABELS, GOOD_ANN), {**json.loads(json.dumps(example["RoleBinding"])),
              "metadata": {"name": "customer-admins", "namespace": "c-readonly"}}]
        for b in team_access:
            b = json.loads(json.dumps(b))
            b["metadata"]["namespace"] = "c-readonly"
            if b["metadata"]["name"] == "customer-developers-edit":
                b["metadata"]["name"], b["roleRef"]["name"] = "customer-developers-view", "view"
            ro.append(b)
        case("allow", "the read-only variant of team-access.yaml applies", ro, as_user=SA, dry=False)
        check(can(dev_p, "get", "pods", "c-readonly"), "a developer reads Pods in a read-only namespace")
        check(not can(dev_p, "get", "secrets", "c-readonly"), "... but no Secret (decision 3)")
        check(not can(dev_p, "create", "deployments.apps", "c-readonly"), "... and creates nothing")
        check(not can(dev_p, "create", "pods", "c-readonly", "exec"), "... and execs nowhere")
        # A namespace the operator keeps developers out of (decision 10): only the viewers' binding.
        # The file says so on the viewers' binding, which is what mainbus smoke reads.
        hr = [ns("c-hr", GOOD_LABELS, GOOD_ANN)] + [
            {**json.loads(json.dumps(b)), "metadata": {**b["metadata"], "namespace": "c-hr",
                                                      "annotations": {"mainbus.hardstaq.com/developers": "excluded"}}}
            for b in team_access if b["metadata"]["name"] == "customer-viewers-view"]
        case("allow", "a team-access.yaml with the viewers' binding alone applies", hr, as_user=SA, dry=False)
        check(not can(dev_p, "get", "pods", "c-hr") and not can(dev_p, "get", "secrets", "c-hr"),
              "developers read nothing in the namespace the operator keeps them out of")
        check(can(view_p, "get", "pods", "c-hr"), "... while viewers still read it")

        # --- Services (service.yaml): no externalIPs, CVE-2020-8554 ------------------
        def service(external=None, namespace=target, name="web", kind=None):
            spec = {"selector": {"app": "web"}, "ports": [{"port": 80, "targetPort": 8080}]}
            if external is not None:
                spec["externalIPs"] = external
            if kind is not None:
                spec["type"] = kind
            return {"apiVersion": "v1", "kind": "Service", "metadata": {"name": name, "namespace": namespace},
                    "spec": spec}

        platform_ip = ["10.43.0.44"]   # traefik-vpn's ClusterIP on the lab
        case("allow", "a customer admin creates a ClusterIP Service", [service()], as_user=alice)
        case("deny", "a customer Service with externalIPs (a platform address)", [service(platform_ip)],
             as_user=alice, needle="mainbus-customer-services")
        case("deny", "... created by the operator", [service(platform_ip)], needle="mainbus-customer-services")
        case("allow", "a customer admin stores a Service without externalIPs", [service(name="stored")],
             as_user=alice, dry=False)
        case("deny", "... and adds externalIPs to it (an update)", [service(platform_ip, name="stored")],
             as_user=alice, needle="mainbus-customer-services")
        case("allow", "a platform Service with externalIPs (outside customer namespaces)",
             [service(platform_ip, namespace="default")])
        # Refused by the policy itself, not only by the quota (which stops
        # them only while customer-quota exists).
        case("allow", "a customer admin creates an ExternalName Service",
             [{"apiVersion": "v1", "kind": "Service", "metadata": {"name": "ext", "namespace": target},
               "spec": {"type": "ExternalName", "externalName": "example.org"}}], as_user=alice)
        for kind in ("LoadBalancer", "NodePort"):
            case("deny", f"a customer Service of type {kind}", [service(kind=kind)], as_user=alice,
                 needle="mainbus-customer-services")
        case("deny", "... and turns a stored one into a NodePort (an update)", [service(name="stored", kind="NodePort")],
             as_user=alice, needle="mainbus-customer-services")
        # The other half of the CVE: status.loadBalancer.ingress, written
        # through the status subresource, which the admin role cannot write.
        # (can-i reads "services/status" as the Service named status, so the
        # subresource goes in its own flag.)
        for verb in ("update", "patch"):
            code, out = kubectl("auth", "can-i", verb, "services", "--subresource=status", "-n", target,
                                as_user=alice)
            # "no", or "no - <reason>"; kubectl's stderr follows stdout in out.
            check(code != 0 and (out.splitlines() or [""])[0].split(" ")[0] == "no",
                  f"deny: a customer admin may not {verb} services/status ({out[:160]})")
        kubectl("-n", target, "delete", "service", "stored", "--wait=false")

        # --- Priority (priority.yaml) ------------------------------------------------
        def created(doc, as_user=None):
            """The pod as the API server would store it (server dry run)."""
            code, out = kubectl("create", "--dry-run=server", "-o", "json", "-f", "-", stdin=json.dumps(doc),
                                as_user=as_user)
            # stdout first; Pod Security's restricted warnings follow it on stderr.
            return code, (json.JSONDecoder().raw_decode(out[out.index("{"):])[0] if code == 0 else out)

        code, got = created(pod, as_user=alice)
        gs = got.get("spec", {}) if code == 0 else {}
        check(code == 0 and gs.get("priorityClassName") == "mainbus-customer" and gs.get("priority") == -1000
              and gs.get("preemptionPolicy") == "Never",
              f"mutate: a customer pod naming no class runs at mainbus-customer, -1000, never preempting "
              f"({gs.get('priorityClassName'), gs.get('priority'), gs.get('preemptionPolicy')} {'' if code == 0 else got})")
        named = json.loads(json.dumps(pod))
        named["spec"]["priorityClassName"] = "mainbus-customer"
        code, got = created(named, as_user=alice)
        check(code == 0 and got["spec"].get("priority") == -1000, f"allow: a customer pod naming mainbus-customer "
              f"({got if code else got['spec'].get('priority')})")
        kubectl("apply", "-f", "-", stdin=yaml.safe_dump(
            {"apiVersion": "scheduling.k8s.io/v1", "kind": "PriorityClass", "metadata": {"name": "mainbus-platform-test"},
             "value": 1000}))
        for cls in ("system-cluster-critical", "system-node-critical", "mainbus-platform-test"):
            other = json.loads(json.dumps(pod))
            other["spec"]["priorityClassName"] = cls
            case("deny", f"a customer pod naming {cls}", [other], as_user=alice, needle="mainbus-customer")
            case("deny", f"... created by the operator", [other], needle="mainbus-customer")
        plat = json.loads(json.dumps(pod))
        plat["metadata"]["namespace"] = "default"
        code, got = created(plat)
        check(code == 0 and "priorityClassName" not in got["spec"] and got["spec"].get("priority") == 0,
              f"allow: a platform pod keeps priority 0 and no class ({got if code else got['spec'].get('priority')})")
        plat["spec"]["priorityClassName"] = "mainbus-platform-test"
        code, got = created(plat)
        check(code == 0 and got["spec"].get("priority") == 1000,
              f"allow: a platform pod names a platform class ({got if code else got['spec'].get('priority')})")
        # A controller's pods: a Deployment's ReplicaSet creates them, as
        # kube-controller-manager, without a class in the template.
        dep = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "prio", "namespace": target},
               "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "prio"}},
                        "template": {"metadata": {"labels": {"app": "prio"}}, "spec": pod["spec"]}}}
        code, out = apply([dep], as_user=alice, dry=False)
        prio = None
        for _ in range(60):
            code, out = kubectl("-n", target, "get", "pods", "-l", "app=prio", "-o", "json")
            items = json.loads(out)["items"] if code == 0 else []
            if items:
                prio = (items[0]["spec"].get("priorityClassName"), items[0]["spec"].get("priority"))
                break
            time.sleep(1)
        check(prio == ("mainbus-customer", -1000), f"mutate: a Deployment's pod in a customer namespace runs at "
              f"mainbus-customer ({prio})")
        kubectl("-n", target, "delete", "deployment", "prio", "--wait=false")

        # --- Ingresses --------------------------------------------------------------
        def ingress(host="app.example.org", entry=None, namespace=target, tls=None, default=False, hostless=False):
            rule = {"http": {"paths": [{"path": "/", "pathType": "Prefix",
                                        "backend": {"service": {"name": "s", "port": {"number": 80}}}}]}}
            if not hostless:
                rule["host"] = host
            spec = {"rules": [rule]}
            if tls:
                spec["tls"] = [{"hosts": tls, "secretName": "t"}]
            if default:
                spec["defaultBackend"] = {"service": {"name": "s", "port": {"number": 80}}}
            md = {"name": "i", "namespace": namespace}
            if entry:
                md["annotations"] = {"traefik.ingress.kubernetes.io/router.entrypoints": entry}
            return {"apiVersion": "networking.k8s.io/v1", "kind": "Ingress", "metadata": md, "spec": spec}

        case("allow", "an Ingress without entrypoints", [ingress()])
        for e in ("websecure", "vpn", "websecure,vpn"):
            case("allow", f"an Ingress on {e}", [ingress(entry=e)])
        case("deny", "an Ingress on web", [ingress(entry="web")])
        case("deny", "an Ingress on traefik", [ingress(entry="traefik")])
        case("deny", f"an Ingress for auth.{dom}", [ingress(host=values["authentik_host"])], needle="platform hostname")
        case("deny", f"an Ingress for api.{dom}", [ingress(host=f"api.{dom}")])
        case("deny", f"an Ingress for ssh.git.{dom}, kept back", [ingress(host=f"ssh.git.{dom}")])
        case("deny", f"an Ingress for *.{dom}", [ingress(host=f"*.{dom}")])
        case("allow", f"an Ingress for shop.{dom}", [ingress(host=f"shop.{dom}")])
        case("deny", f"a TLS host git.{dom}", [ingress(tls=[values["forgejo_host"]])])
        case("deny", "a rule without a host", [ingress(hostless=True)])
        case("deny", "a default backend", [ingress(default=True)])
        # VPN-only names under int.<domain> (ADR-0026, Corrections).
        internal = f"int.{dom}"
        case("allow", f"an Ingress for shop.{internal} on vpn", [ingress(host=f"shop.{internal}", entry="vpn")])
        case("allow", f"... for a.b.{internal} on vpn", [ingress(host=f"a.b.{internal}", entry="vpn")])
        case("allow", f"... for *.{internal} on vpn", [ingress(host=f"*.{internal}", entry="vpn")])
        two = ingress(entry="websecure")
        two["spec"]["rules"].append({**two["spec"]["rules"][0], "host": f"shop.{internal}"})
        case("deny", f"a public Ingress with a second rule for shop.{internal}", [two], needle="VPN-only")
        for e in (None, "websecure", "websecure,vpn", "vpn,websecure"):
            case("deny", f"an Ingress for shop.{internal} on {e or 'no named entrypoint (both)'}",
                 [ingress(host=f"shop.{internal}", entry=e)], needle="VPN-only")
        case("deny", f"an Ingress for {internal} itself on websecure", [ingress(host=internal, entry="websecure")],
             needle="VPN-only")
        case("deny", f"an Ingress for *.{internal} on websecure", [ingress(host=f"*.{internal}", entry="websecure")],
             needle="VPN-only")
        case("allow", "a VPN-only Ingress on the customer's own domain (not under int.)",
             [ingress(host="intranet.example.org", entry="vpn")])
        case("allow", f"a public Ingress for shop.int-x.{dom} (not under int.)",
             [ingress(host=f"shop.int-x.{dom}", entry="websecure")])
        case("allow", f"an Ingress for auth.{dom} outside customer namespaces",
             [ingress(host=values["authentik_host"], namespace="default")])

        # --- Certificates and CertificateRequests (certificates.yaml) ---------------
        # cert-manager's controller, which ingress-shim and the issuing
        # controller run as. Here it needs RBAC to reach admission at all.
        kubectl("create", "clusterrolebinding", "cert-manager-probe", "--clusterrole=cluster-admin",
                "--serviceaccount=cert-manager:cert-manager")
        host = {k: values[f"{k}_host"] for k in ("authentik", "forgejo", "mainbus_ui")}

        def cert(names=(f"shop.{dom}",), issuer="mainbus-ca", kind="ClusterIssuer", namespace=target, **spec):
            ref = {"name": issuer, "group": "cert-manager.io"}
            if kind:
                ref["kind"] = kind
            s = {"secretName": "shop-tls", "issuerRef": ref, **spec}
            if names:
                s["dnsNames"] = list(names)
            return {"apiVersion": "cert-manager.io/v1", "kind": "Certificate",
                    "metadata": {"name": "shop", "namespace": namespace}, "spec": s}

        case("allow", f"a customer admin: mainbus-ca for shop.{dom}", [cert()], as_user=alice)
        case("allow", f"... for *.shop.{dom} and {dom} itself", [cert((f"*.shop.{dom}", dom))], as_user=alice)
        # VPN-only names (ADR-0026, Corrections): one wildcard covers them.
        case("allow", f"... for *.int.{dom} and int.{dom}", [cert((f"*.int.{dom}", f"int.{dom}"))], as_user=alice)
        case("allow", "... with server and client auth",
             [cert(usages=["digital signature", "key encipherment", "server auth", "client auth"])], as_user=alice)
        case("allow", "... its own Issuer, for any name, as a CA, with an IP",
             [cert(("www.example.org",), "own", "Issuer", isCA=True, ipAddresses=["10.0.0.1"])], as_user=alice)
        case("allow", "... its own Issuer, kind left out", [cert(("www.example.org",), "own", None)], as_user=alice)
        for h in host.values():
            case("deny", f"mainbus-ca for {h}", [cert((f"shop.{dom}", h))], as_user=alice, needle="platform hostname")
        case("deny", f"mainbus-ca for api.{dom}", [cert((f"api.{dom}",))], as_user=alice, needle="platform hostname")
        case("deny", f"mainbus-ca for *.git.{dom} (covers ssh.git)", [cert((f"*.git.{dom}",))], as_user=alice,
             needle="platform hostname")
        case("deny", f"mainbus-ca for *.{dom}", [cert((f"*.{dom}",))], as_user=alice, needle="platform hostname")
        case("deny", "mainbus-ca for an upper case platform host", [cert((host["authentik"].upper(),))],
             as_user=alice, needle="platform hostname")
        case("deny", "mainbus-ca for a platform host with a trailing dot", [cert((host["authentik"] + ".",))],
             as_user=alice, needle="platform hostname")
        case("deny", "mainbus-ca with a platform host as common name only", [cert((), commonName=host["authentik"])],
             as_user=alice, needle="platform hostname")
        case("deny", "mainbus-ca for a name outside the domain", [cert(("www.example.org",))], as_user=alice,
             needle="under the installation's domain")
        case("deny", f"mainbus-ca for sh*p.{dom}", [cert((f"sh*p.{dom}",))], as_user=alice, needle="wildcard")
        case("deny", "mainbus-ca with an IP SAN", [cert(ipAddresses=["10.43.0.44"])], as_user=alice,
             needle="DNS names only")
        case("deny", "mainbus-ca with a URI SAN", [cert(uris=[f"spiffe://{dom}/x"])], as_user=alice,
             needle="DNS names only")
        case("deny", "mainbus-ca with an email SAN", [cert(emailAddresses=[f"admin@{dom}"])], as_user=alice,
             needle="DNS names only")
        case("deny", "mainbus-ca with a literal subject", [cert(literalSubject=f"CN={host['authentik']}")],
             as_user=alice, needle="DNS names only")
        case("deny", "mainbus-ca as a CA", [cert(isCA=True)], as_user=alice, needle="not a CA")
        case("deny", "mainbus-ca with cert sign", [cert(usages=["digital signature", "cert sign"])], as_user=alice,
             needle="not a CA")
        case("deny", f"its own Issuer for {host['authentik']} (Traefik would serve it for authentik)",
             [cert((f"shop.{dom}", host["authentik"]), "own", "Issuer")], as_user=alice, needle="platform hostname")
        case("deny", f"its own Issuer, kind left out, for *.{dom}", [cert((f"*.{dom}",), "own", None)],
             as_user=alice, needle="platform hostname")
        case("deny", "its own Issuer with a platform host as common name only",
             [cert((), "own", "Issuer", commonName=host["authentik"].upper())], as_user=alice,
             needle="platform hostname")
        case("deny", "another ClusterIssuer", [cert(issuer="letsencrypt")], as_user=alice,
             needle="only ClusterIssuer")
        ext = cert()
        ext["spec"]["issuerRef"]["group"] = "awspca.cert-manager.io"
        case("deny", "an external issuer group", [ext], as_user=alice, needle="group cert-manager.io")
        case("deny", f"cert-manager itself (ingress-shim) for {host['authentik']}", [cert((host["authentik"],))],
             as_user=CERT_MANAGER, needle="platform hostname")
        case("allow", f"cert-manager itself for shop.{dom}", [cert()], as_user=CERT_MANAGER)
        case("allow", f"mainbus-ca for {host['authentik']} outside customer namespaces",
             [cert((host["authentik"],), namespace="default")])
        case("allow", f"a customer admin keeps a Certificate for shop.{dom}", [cert()], as_user=alice, dry=False)
        case("deny", f"... and changes it to {host['authentik']}", [cert((host["authentik"],))], as_user=alice,
             needle="platform hostname")

        # A Certificate made before the policy existed is not judged again
        # until it is written. mainbus smoke re-judges each one with a server
        # dry run of its own unchanged object (an UPDATE): the same command
        # here, on one created while the binding was away.
        old = cert((host["authentik"],), "own", "Issuer")
        old["metadata"]["name"] = "old"
        code, out = kubectl("delete", "validatingadmissionpolicybinding", "mainbus-customer-certificates")
        check(code == 0, f"the certificate policy's binding is removed for a moment ({out[:160]})")
        time.sleep(3)
        case("allow", f"... meanwhile, its own Issuer for {host['authentik']} is stored", [old], as_user=alice,
             dry=False)
        code, out = kubectl("apply", "--server-side", "-f", "-", stdin=policy)
        check(code == 0, f"the binding is back ({out[-200:] if code else 'applied'})")
        time.sleep(3)
        code, out = kubectl("-n", target, "get", "certificate", "old", "-o", "json")
        code, out = kubectl("replace", "--dry-run=server", "-f", "-", stdin=out if code == 0 else "")
        check(code != 0 and "platform hostname" in out,
              f"deny: the stored Certificate, replaced unchanged with a server dry run (mainbus smoke) ({out[:200]})")
        code, out = kubectl("-n", target, "get", "certificate", "shop", "-o", "json")
        code, out = kubectl("replace", "--dry-run=server", "-f", "-", stdin=out if code == 0 else "")
        check(code == 0, f"allow: the same dry run on the Certificate for shop.{dom} ({out[:200]})")

        def creq(issuer="mainbus-ca", kind="ClusterIssuer"):
            ref = {"name": issuer, "group": "cert-manager.io"}
            if kind:
                ref["kind"] = kind
            # Any bytes: no cert-manager webhook runs here to parse them.
            return {"apiVersion": "cert-manager.io/v1", "kind": "CertificateRequest",
                    "metadata": {"name": "r", "namespace": target},
                    "spec": {"issuerRef": ref, "request": "TUFJTkJVUw=="}}

        case("deny", "a customer admin's CertificateRequest for mainbus-ca", [creq()], as_user=alice,
             needle="create a Certificate")
        case("deny", "the operator's CertificateRequest for mainbus-ca in a customer namespace", [creq()],
             needle="create a Certificate")
        case("allow", "a customer admin's CertificateRequest for its own Issuer", [creq("own", "Issuer")],
             as_user=alice)
        case("allow", "... kind left out", [creq("own", None)], as_user=alice)
        case("allow", "cert-manager's CertificateRequest for mainbus-ca", [creq()], as_user=CERT_MANAGER)
        own = {"apiVersion": "cert-manager.io/v1", "kind": "Issuer", "metadata": {"name": "own", "namespace": target},
               "spec": {"ca": {"secretName": "own-ca"}}}
        case("allow", "a customer admin creates its own CA Issuer", [own], as_user=alice)

        # --- Dashboards (dashboards.yaml) -------------------------------------------
        def dash(uid=f"{target}-orders", namespace=target, folder=None, key="orders.json", body=None, binary=False,
                 label=True):
            text = body if body is not None else json.dumps({
                "uid": uid, "title": "Orders", "panels": [{"type": "timeseries", "datasource": {
                    "type": "prometheus", "uid": "prometheus"}, "targets": [{"expr": "up"}]}]}, indent=1)
            md = {"name": "orders", "namespace": namespace}
            if label:
                md["labels"] = {"mainbus.hardstaq.com/dashboard": "true"}
            if folder is not None:
                md["annotations"] = {"grafana_folder": folder}
            d = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": md, "data": {key: text}}
            if binary:
                d["binaryData"] = {"more.json": "e30="}
            return d

        case("allow", f"a customer admin's dashboard with uid {target}-orders", [dash()], as_user=alice)
        case("allow", "... in a subfolder Shop", [dash(folder="Shop")], as_user=alice)
        case("allow", "... with a datasource variable and Grafana's own datasource",
             [dash(body=json.dumps({"uid": f"{target}-x", "panels": [{"datasource": {"uid": "${datasource}"}},
                                                                    {"datasource": {"uid": "-- Grafana --"}}]}))],
             as_user=alice)
        case("allow", "... without a uid, or an empty one", [dash(body='{"title": "x", "uid": ""}')], as_user=alice)
        for bad in ("mainbus-nodes", "efa86fd1d0c121a26444b636a3f509a8", "c-shop-2-orders", "orders"):
            case("deny", f"a dashboard with uid {bad}", [dash(uid=bad)], as_user=alice, needle="starts with")
        case("deny", "a platform uid nested and spaced oddly",
             [dash(body='{"uid":"' + target + '-x","panels":[{"uid"\n :\t"mainbus-nodes"}]}')], as_user=alice,
             needle="starts with")
        case("deny", "a uid key spelled with an escape",
             [dash(body='{"\\u0075id": "mainbus-nodes"}')], as_user=alice, needle="without escapes")
        case("allow", "other escapes (Go's \\u003c in a query, an umlaut)",
             [dash(body='{"uid": "' + target + '-x", "title": "Gr\\u00fc\\u00dfe", "expr": "a \\u003c 1"}')],
             as_user=alice)
        case("deny", "a key ending in .url (the sidecar would fetch it)",
             [dash(key="orders.json.url", body="http://example.org/d.json")], as_user=alice, needle=".json")
        case("deny", "binaryData", [dash(binary=True)], as_user=alice, needle="binaryData")
        for bad in ("/tmp/dashboards/MainBus", "../mainbus-monitoring", "a/b", ".hidden", "x" * 65):
            case("deny", f"grafana_folder {bad[:20]!r}", [dash(folder=bad)], as_user=alice, needle="folder name")
        case("allow", "an unlabelled ConfigMap with anything in it",
             [dash(uid="mainbus-nodes", key="x.url", folder="/etc", label=False)], as_user=alice)
        case("allow", "the platform's own dashboard outside customer namespaces",
             [dash(uid="mainbus-nodes", namespace="default")])
        big = json.dumps({"uid": f"{target}-big", "panels": [
            {"id": i, "title": f"Panel {i}", "datasource": {"type": "prometheus", "uid": "prometheus"},
             "targets": [{"expr": "sum(rate(http_requests_total[5m])) by (code)", "refId": "A"}]}
            for i in range(3500)]}, indent=1)
        case("allow", f"a dashboard of {len(big) // 1024} KiB within CEL's cost budget", [dash(body=big)],
             as_user=alice)
        case("deny", "... and with one platform uid at its end",
             [dash(body=big[:-1] + ', "x": {"uid": "mainbus-nodes"}}')], as_user=alice, needle="starts with")

        # --- Flux in customer namespaces (flux.yaml) --------------------------------
        # The finding: Flux's and the operator's roles aggregate into admin, so a
        # customer admin may create every Flux kind in its namespace, and only
        # there. The controllers would apply one naming no account as cluster-admin.
        for res in ("kustomizations.kustomize.toolkit.fluxcd.io", "helmreleases.helm.toolkit.fluxcd.io",
                    "resourcesets.fluxcd.controlplane.io", "resourcesetinputproviders.fluxcd.controlplane.io",
                    "alerts.notification.toolkit.fluxcd.io", "receivers.notification.toolkit.fluxcd.io",
                    "gitrepositories.source.toolkit.fluxcd.io"):
            code, out = kubectl("auth", "can-i", "create", res, "-n", target, as_user=alice)
            code2, out2 = kubectl("auth", "can-i", "create", res, "-n", "flux-system", as_user=alice)
            check(out == "yes" and out2.startswith("no"),
                  f"a customer admin may create {res.split('.')[0]} in its namespace, not in flux-system "
                  f"({out}, {out2})")

        def ks(sa="apps", src_ns=None, depends=None, kubeconfig=False, namespace=target):
            ref = {"kind": "GitRepository", "name": "apps"}
            if src_ns is not None:
                ref["namespace"] = src_ns
            spec = {"interval": "10m", "prune": True, "path": "./", "sourceRef": ref}
            if sa is not None:
                spec["serviceAccountName"] = sa
            if depends is not None:
                spec["dependsOn"] = depends
            if kubeconfig:
                spec["kubeConfig"] = {"secretRef": {"name": "remote"}}
            return {"apiVersion": "kustomize.toolkit.fluxcd.io/v1", "kind": "Kustomization",
                    "metadata": {"name": "apps", "namespace": namespace}, "spec": spec}

        case("allow", "a customer Kustomization with its own account and source", [ks()], as_user=alice)
        case("allow", "... its source and dependency named by its own namespace",
             [ks(src_ns=target, depends=[{"name": "base", "namespace": target}, {"name": "db"}])], as_user=alice)
        case("deny", "a customer Kustomization without serviceAccountName (Flux would apply as cluster-admin)",
             [ks(sa=None)], as_user=alice, needle="serviceAccountName")
        case("deny", "... with an empty serviceAccountName", [ks(sa="")], as_user=alice, needle="serviceAccountName")
        case("deny", "the operator's own Kustomization without an account in a customer namespace", [ks(sa=None)],
             needle="serviceAccountName")
        for src in ("flux-system", "mainbus-forgejo"):
            case("deny", f"a customer Kustomization on a source in {src}", [ks(src_ns=src)], as_user=alice,
                 needle="own namespace")
        case("deny", "a customer Kustomization depending on one in flux-system",
             [ks(depends=[{"name": "authentik", "namespace": "flux-system"}])], as_user=alice, needle="own namespace")
        case("deny", "a customer Kustomization with a kubeConfig", [ks(kubeconfig=True)], as_user=alice,
             needle="kubeConfig")
        case("allow", "the platform's Kustomization without an account in flux-system",
             [ks(sa=None, src_ns=None, namespace="flux-system")])

        def hr(sa="apps", src_ns=None, chart_ref=None, kubeconfig=False, namespace=target):
            spec = {"interval": "10m"}
            if chart_ref is None:
                ref = {"kind": "HelmRepository", "name": "apps"}
                if src_ns is not None:
                    ref["namespace"] = src_ns
                spec["chart"] = {"spec": {"chart": "app", "sourceRef": ref}}
            else:
                spec["chartRef"] = chart_ref
            if sa is not None:
                spec["serviceAccountName"] = sa
            if kubeconfig:
                spec["kubeConfig"] = {"secretRef": {"name": "remote"}}
            return {"apiVersion": "helm.toolkit.fluxcd.io/v2", "kind": "HelmRelease",
                    "metadata": {"name": "app", "namespace": namespace}, "spec": spec}

        case("allow", "a customer HelmRelease with its own account and repository", [hr()], as_user=alice)
        case("allow", "... on a chartRef of its own namespace",
             [hr(chart_ref={"kind": "OCIRepository", "name": "app", "namespace": target})], as_user=alice)
        case("deny", "a customer HelmRelease without serviceAccountName", [hr(sa=None)], as_user=alice,
             needle="serviceAccountName")
        case("deny", "a customer HelmRelease on flux-system's HelmRepository", [hr(src_ns="flux-system")],
             as_user=alice, needle="own namespace")
        case("deny", "a customer HelmRelease on mainbus-forgejo's OCIRepository",
             [hr(chart_ref={"kind": "OCIRepository", "name": "forgejo", "namespace": "mainbus-forgejo"})],
             as_user=alice, needle="own namespace")
        case("deny", "a customer HelmRelease with a kubeConfig", [hr(kubeconfig=True)], as_user=alice,
             needle="kubeConfig")
        case("allow", "the platform's HelmRelease without an account outside customer namespaces",
             [hr(sa=None, namespace="default")])

        def rset(sa="apps", depends=None):
            spec = {"resources": [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "x"}}]}
            if sa is not None:
                spec["serviceAccountName"] = sa
            if depends is not None:
                spec["dependsOn"] = depends
            return {"apiVersion": "fluxcd.controlplane.io/v1", "kind": "ResourceSet",
                    "metadata": {"name": "apps", "namespace": target}, "spec": spec}

        dep = {"apiVersion": "v1", "kind": "ConfigMap", "name": "x"}
        case("allow", "a customer ResourceSet with its own account", [rset()], as_user=alice)
        case("allow", "... depending on an object of its own namespace", [rset(depends=[{**dep, "namespace": target}])],
             as_user=alice)
        case("deny", "a customer ResourceSet without serviceAccountName (the operator applies as cluster-admin)",
             [rset(sa=None)], as_user=alice, needle="serviceAccountName")
        case("deny", "a customer ResourceSet depending on a platform object (its readyExpr reads it as the operator)",
             [rset(depends=[{**dep, "namespace": "mainbus-authentik"}])], as_user=alice, needle="own namespace")
        case("deny", "... or on a cluster-scoped one (no namespace)",
             [rset(depends=[{"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole", "name": "admin"}])],
             as_user=alice, needle="own namespace")

        def rsip(sel_ns=None):
            sel = {"name": "app"}
            if sel_ns is not None:
                sel["namespace"] = sel_ns
            return {"apiVersion": "fluxcd.controlplane.io/v1", "kind": "ResourceSetInputProvider",
                    "metadata": {"name": "apps", "namespace": target},
                    "spec": {"type": "ExternalArtifact", "selectors": [sel]}}

        case("allow", "a customer ResourceSetInputProvider on its own ExternalArtifacts", [rsip()], as_user=alice)
        for bad in ("*", "flux-system"):
            case("deny", f"a customer ResourceSetInputProvider selecting ExternalArtifacts in {bad!r}", [rsip(bad)],
                 as_user=alice, needle="own namespace")

        def alert(src_ns=None):
            src = {"kind": "Kustomization", "name": "*"}
            if src_ns is not None:
                src["namespace"] = src_ns
            return {"apiVersion": "notification.toolkit.fluxcd.io/v1", "kind": "Alert",
                    "metadata": {"name": "apps", "namespace": target},
                    "spec": {"providerRef": {"name": "chat"}, "eventSources": [src]}}

        def receiver(res_ns=None):
            res = {"kind": "GitRepository", "name": "*"}
            if res_ns is not None:
                res["namespace"] = res_ns
            return {"apiVersion": "notification.toolkit.fluxcd.io/v1", "kind": "Receiver",
                    "metadata": {"name": "apps", "namespace": target},
                    "spec": {"type": "generic", "secretRef": {"name": "hook"}, "resources": [res]}}

        case("allow", "a customer Alert on its own namespace's objects", [alert()], as_user=alice)
        case("deny", "a customer Alert on flux-system's events", [alert("flux-system")], as_user=alice,
             needle="own namespace")
        case("allow", "a customer Receiver for its own sources", [receiver(target)], as_user=alice)
        case("deny", "a customer Receiver triggering flux-system's sources", [receiver("flux-system")], as_user=alice,
             needle="own namespace")
        # The customer's Secrets, db-backup among them, SOPS-encrypted in its
        # own repository (ADR-0045, point 3): its Kustomization decrypts with
        # a Secret of its own namespace.
        sops = ks()
        sops["spec"]["decryption"] = {"provider": "sops", "secretRef": {"name": "sops-age"}}
        case("allow", "a customer Kustomization decrypting with SOPS and a Secret of its namespace", [sops],
             as_user=alice)

        databases_and_snapshots(target, alice, dev_p, view_p, can, created)
    finally:
        if not args.keep:
            subprocess.run(["kind", "delete", "cluster", "--name", CLUSTER], check=False)
    print(f"{len(failures)} failure(s)")
    sys.exit(1 if failures else 0)


# The customer's examples E1 to E7 of ADR-0045, as
# https://docs.hardstaq.com/mainbus/customer-manual.html and
# https://docs.hardstaq.com/mainbus/backups.html give them, in the
# namespace c-shop; the cases put them in the example namespace.
EXAMPLES = """
apiVersion: v1
kind: Secret
metadata: {name: db-backup, namespace: c-shop}
type: Opaque
stringData: {ACCESS_KEY_ID: "<from the operator>", ACCESS_SECRET_KEY: "<from the operator>"}
---
apiVersion: barmancloud.cnpg.io/v1
kind: ObjectStore
metadata: {name: db-backup, namespace: c-shop}
spec:
  retentionPolicy: 7d
  configuration:
    destinationPath: s3://c-shop/
    endpointURL: http://customer-backup-gateway.mainbus-backup.svc:8080
    s3Credentials:
      accessKeyId: {name: db-backup, key: ACCESS_KEY_ID}
      secretAccessKey: {name: db-backup, key: ACCESS_SECRET_KEY}
    wal: {compression: gzip}
    data: {compression: gzip}
  instanceSidecarConfiguration:
    resources: {requests: {cpu: 10m, memory: 64Mi}, limits: {memory: 256Mi}}
---
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata: {name: shop-db, namespace: c-shop}
spec:
  instances: 2
  storage: {size: 4Gi, storageClass: longhorn-nobackup}
  resources: {requests: {cpu: 100m, memory: 512Mi}, limits: {memory: 512Mi}}
  plugins:
    - name: barman-cloud.cloudnative-pg.io
      isWALArchiver: true
      parameters: {barmanObjectName: db-backup}
---
apiVersion: postgresql.cnpg.io/v1
kind: ScheduledBackup
metadata: {name: shop-db-daily, namespace: c-shop}
spec:
  cluster: {name: shop-db}
  schedule: "0 30 0 * * *"
  immediate: true
  backupOwnerReference: self
  method: plugin
  pluginConfiguration: {name: barman-cloud.cloudnative-pg.io}
---
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata: {name: shop-db-pitr, namespace: c-shop}
spec:
  instances: 1
  enablePDB: false
  storage: {size: 4Gi, storageClass: longhorn-nobackup}
  bootstrap:
    recovery:
      source: shop-db
      recoveryTarget: {targetTime: "2026-12-09T10:15:00Z"}
  externalClusters:
    - name: shop-db
      plugin:
        name: barman-cloud.cloudnative-pg.io
        parameters: {barmanObjectName: db-backup, serverName: shop-db}
  plugins:
    - name: barman-cloud.cloudnative-pg.io
      isWALArchiver: true
      parameters: {barmanObjectName: db-backup, serverName: shop-db-pitr}
---
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshot
metadata: {name: data-before-upgrade, namespace: c-shop}
spec:
  volumeSnapshotClassName: longhorn-offsite
  source: {persistentVolumeClaimName: data}
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: data-restored, namespace: c-shop}
spec:
  storageClassName: longhorn
  accessModes: [ReadWriteOnce]
  resources: {requests: {storage: 10Gi}}
  dataSource: {apiGroup: snapshot.storage.k8s.io, kind: VolumeSnapshot, name: data-before-upgrade}
"""
GATEWAY = "http://customer-backup-gateway.mainbus-backup.svc:8080"
SNAPSHOT_COUNT = "count/volumesnapshots.snapshot.storage.k8s.io"


def examples(namespace):
    """E1 to E7, in order, in the given namespace."""
    return [d for d in yaml.safe_load_all(EXAMPLES.replace("c-shop", namespace)) if d]


def with_spec(doc, path=("spec",), **fields):
    """A copy of doc with fields set under path (None removes one)."""
    d = json.loads(json.dumps(doc))
    node = d
    for p in path:
        node = node[p]
    for k, v in fields.items():
        if v is None:
            node.pop(k, None)
        else:
            node[k] = v
    return d


def elsewhere(doc, namespace):
    d = json.loads(json.dumps(doc))
    d["metadata"]["namespace"] = namespace
    return d


def databases_and_snapshots(target, alice, dev_p, view_p, can, created):
    """policy/databases.yaml and policy/snapshots.yaml (ADR-0045): the
    examples admitted, each rule's refusals, what the roles aggregate into
    admin, edit and view, and the snapshot count added to customer-quota."""
    ex = examples(target)
    _e1, e2, e3, _e4, _e5, e6, e7 = ex
    conf = ("spec", "configuration")

    # --- What the roles aggregate (databases.yaml, snapshots.yaml) ---------------
    writable = ["clusters.postgresql.cnpg.io", "backups.postgresql.cnpg.io", "scheduledbackups.postgresql.cnpg.io",
                "poolers.postgresql.cnpg.io", "databases.postgresql.cnpg.io", "objectstores.barmancloud.cnpg.io",
                "volumesnapshots.snapshot.storage.k8s.io"]
    for who, label in ((alice, "a customer admin"), (dev_p, "a developer (edit)")):
        missing = sorted({r for r in writable for verb in ("create", "update", "delete") if not can(who, verb, r, target)})
        check(not missing, f"{label} creates, changes and deletes databases, object stores and VolumeSnapshots in its "
                           f"namespace {missing or ''}")
    wrong = [r for r in writable if not all(can(view_p, v, r, target) for v in ("get", "list", "watch"))
             or can(view_p, "create", r, target) or can(view_p, "delete", r, target)]
    check(not wrong, f"a viewer reads them and writes none {wrong or ''}")
    for who, label in ((alice, "a customer admin"), (dev_p, "a developer"), (view_p, "a viewer")):
        got = [f"{v} {r}" for r in ("volumesnapshotcontents.snapshot.storage.k8s.io",
                                    "volumesnapshotclasses.snapshot.storage.k8s.io",
                                    "clusterimagecatalogs.postgresql.cnpg.io", "failoverquorums.postgresql.cnpg.io")
               for v in ("get", "create") if can(who, v, r)]
        got += [f"{v} {r}/{sub}" for r, sub in (("clusters.postgresql.cnpg.io", "status"),
                                                ("clusters.postgresql.cnpg.io", "scale"),
                                                ("backups.postgresql.cnpg.io", "status"),
                                                ("objectstores.barmancloud.cnpg.io", "status"),
                                                ("volumesnapshots.snapshot.storage.k8s.io", "status"))
                for v in ("update", "patch") if can(who, v, r, target, sub)]
        check(not got, f"{label} gets no VolumeSnapshotContent or class, no cluster-scoped CloudNativePG kind, no "
                       f"status or scale {got or ''}")
    check(not can(alice, "create", "clusters.postgresql.cnpg.io", "default")
          and not can(dev_p, "create", "volumesnapshots.snapshot.storage.k8s.io", "default")
          and not can(alice, "create", "clusters.postgresql.cnpg.io", "c-shop-2"),
          "... and none of it in a platform namespace or in a customer namespace without their binding")

    # --- The examples E1 to E7, as a customer admin ------------------------------
    for i, doc in enumerate(ex, 1):
        case("allow", f"E{i}: a customer admin's {doc['kind']} {doc['metadata']['name']}", [doc], as_user=alice)
    case("allow", "a developer's ObjectStore, Cluster and VolumeSnapshot (edit)", [e2, e3, e6], as_user=dev_p)
    case("deny", "a viewer's Cluster", [e3], as_user=view_p, needle="forbidden")

    # --- Clusters (mainbus-customer-databases) --------------------------------
    pol = "mainbus-customer-databases"
    plugin = e3["spec"]["plugins"][0]
    case("deny", "a Cluster without plugins (no WAL archive)", [with_spec(e3, plugins=None)], as_user=alice,
         needle=pol)
    case("deny", "a Cluster whose plugin is not the WAL archiver",
         [with_spec(e3, plugins=[{**plugin, "isWALArchiver": False}])], as_user=alice, needle=pol)
    case("deny", "a Cluster whose archiver names no ObjectStore",
         [with_spec(e3, plugins=[{**plugin, "parameters": {"serverName": "x"}}])], as_user=alice, needle=pol)
    case("deny", "a Cluster whose archiver is disabled", [with_spec(e3, plugins=[{**plugin, "enabled": False}])],
         as_user=alice, needle=pol)
    case("deny", "a Cluster archiving through another plugin",
         [with_spec(e3, plugins=[{**plugin, "name": "other.example.org"}])], as_user=alice, needle=pol)
    case("deny", "a Cluster of one instance with the PodDisruptionBudget (the default)",
         [with_spec(e3, instances=1)], as_user=alice, needle=pol)
    case("deny", "... with enablePDB: true written", [with_spec(e3, instances=1, enablePDB=True)], as_user=alice,
         needle=pol)
    case("allow", "a Cluster of one instance with enablePDB: false", [with_spec(e3, instances=1, enablePDB=False)],
         as_user=alice)
    case("deny", "a Cluster with the in-tree spec.backup.barmanObjectStore",
         [with_spec(e3, backup={"barmanObjectStore": {"destinationPath": f"s3://{target}/",
                                                      "s3Credentials": {"inheritFromIAMRole": True}}})],
         as_user=alice, needle=pol)
    case("deny", "the operator's Cluster without an archive in a customer namespace", [with_spec(e3, plugins=None)],
         needle=pol)
    case("allow", "a Cluster without an archive outside customer namespaces",
         [elsewhere(with_spec(e3, plugins=None), "default")])
    case("allow", "a customer admin stores E3", [e3], as_user=alice, dry=False)
    case("deny", "... and removes its archive (an update)", [with_spec(e3, plugins=None)], as_user=alice, needle=pol)
    kubectl("-n", target, "delete", "clusters.postgresql.cnpg.io", "shop-db", "--wait=false")

    # --- ObjectStores (mainbus-customer-object-stores) ------------------------
    pol = "mainbus-customer-object-stores"
    creds = e2["spec"]["configuration"]["s3Credentials"]
    case("deny", "an ObjectStore naming another Secret",
         [with_spec(e2, conf, s3Credentials={**creds, "accessKeyId": {"name": "other", "key": "ACCESS_KEY_ID"}})],
         as_user=alice, needle=pol)
    case("deny", "an ObjectStore with a session token from another Secret",
         [with_spec(e2, conf, s3Credentials={**creds, "sessionToken": {"name": "other", "key": "TOKEN"}})],
         as_user=alice, needle=pol)
    case("deny", "an ObjectStore with an endpoint CA from another Secret",
         [with_spec(e2, conf, endpointCA={"name": "mainbus-ca", "key": "ca.crt"})], as_user=alice, needle=pol)
    case("deny", "an ObjectStore on the platform's backup gateway",
         [with_spec(e2, conf, endpointURL="http://backup-gateway.mainbus-backup.svc:8080")], as_user=alice,
         needle=pol)
    case("deny", "an ObjectStore on the customer gateway, spelled in capitals",
         [with_spec(e2, conf, endpointURL="http://" + GATEWAY.removeprefix("http://").upper())], as_user=alice,
         needle=pol)
    case("deny", "an ObjectStore writing under another namespace", [with_spec(e2, conf, destinationPath="s3://c-shop-2/")],
         as_user=alice, needle=pol)
    case("deny", "... under a namespace whose name starts with its own",
         [with_spec(e2, conf, destinationPath=f"s3://{target}x/")], as_user=alice, needle=pol)
    case("deny", "... at the root of the customer store", [with_spec(e2, conf, destinationPath="s3://customer/")],
         as_user=alice, needle=pol)
    case("allow", "an ObjectStore under its own namespace's path",
         [with_spec(e2, conf, destinationPath=f"s3://{target}/db/")], as_user=alice)
    case("allow", "an ObjectStore on the customer's own S3 provider outside the cluster",
         [with_spec(e2, conf, endpointURL="https://s3.example.org", destinationPath="s3://shop-backups/")],
         as_user=alice)
    for keep in ("30d", "4w", "1m"):
        case("allow", f"retentionPolicy {keep}", [with_spec(e2, retentionPolicy=keep)], as_user=alice)
    case("deny", "an ObjectStore without retentionPolicy", [with_spec(e2, retentionPolicy=None)], as_user=alice,
         needle=pol)
    for keep in ("31d", "5w", "2m", "99999d"):
        case("deny", f"retentionPolicy {keep} (above 30 days)", [with_spec(e2, retentionPolicy=keep)], as_user=alice,
             needle=pol)
    case("allow", "an ObjectStore with another Secret outside customer namespaces",
         [elsewhere(with_spec(e2, conf, s3Credentials={**creds, "accessKeyId": {"name": "other", "key": "k"}}),
                    "default")])

    # --- VolumeSnapshots and claims (snapshots.yaml) --------------------------
    case("deny", "a VolumeSnapshot of another class", [with_spec(e6, volumeSnapshotClassName="longhorn-local")],
         as_user=alice, needle="mainbus-customer-volume-snapshots")
    case("allow", "a VolumeSnapshot naming no class (the default is filled in)",
         [with_spec(e6, volumeSnapshotClassName=None)], as_user=alice)
    case("allow", "a VolumeSnapshot of another class outside customer namespaces",
         [elsewhere(with_spec(e6, volumeSnapshotClassName="longhorn-local"), "default")])
    own_ref = with_spec(e7, dataSource=None, dataSourceRef={**e7["spec"]["dataSource"], "namespace": target})
    case("allow", "a claim restoring from a VolumeSnapshot by dataSourceRef naming its own namespace", [own_ref],
         as_user=alice)
    # Cross-namespace data sources are an alpha behind the gate
    # CrossNamespaceVolumeDataSource, off on kind as on RKE2: the API server
    # then drops the field before validating admission runs. Either way the
    # claim reads nothing of another namespace.
    code, got = created(with_spec(e7, dataSource=None,
                                  dataSourceRef={**e7["spec"]["dataSource"], "namespace": "c-shop-2"}), as_user=alice)
    ref = got.get("spec", {}).get("dataSourceRef", {}) if code == 0 else {}
    check((code != 0 and "mainbus-customer-volume-sources" in got)
          or (code == 0 and ref.get("namespace") in (None, "", target)),
          f"deny: a claim restoring from another namespace's VolumeSnapshot (refused, or the namespace dropped while "
          f"the gate is off) ({got[:200] if code else ref})")

    # --- The snapshot count (mainbus-customer-snapshot-quota) -----------------
    # A new namespace, its quota written as Flux writes the customer
    # repository: server-side, as the identity, field manager kustomize-controller.
    code, out = kubectl("-n", target, "get", "resourcequota", "customer-quota", "-o", "json")
    hard = {k: v for k, v in (json.loads(out)["spec"]["hard"] if code == 0 else {}).items() if k != SNAPSHOT_COUNT}
    q = {"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {"name": "customer-quota", "namespace": "c-snapq"},
         "spec": {"hard": hard}}
    case("allow", "the identity creates a customer namespace c-snapq", [ns("c-snapq", GOOD_LABELS, GOOD_ANN)],
         as_user=SA, dry=False)

    def applied(doc):
        code, out = apply([doc], as_user=SA, dry=False, manager="kustomize-controller")
        c2, o2 = kubectl("-n", doc["metadata"]["namespace"], "get", "resourcequota", doc["metadata"]["name"],
                         "-o", "json")
        live = json.loads(o2) if c2 == 0 else {}
        return code, out, live, live.get("spec", {}).get("hard", {})

    for _ in range(10):   # the policy's informer may not have seen the namespace yet
        code, out, live, got = applied(q)
        if got.get(SNAPSHOT_COUNT) == "10":
            break
        time.sleep(2)
    check(code == 0 and got.get(SNAPSHOT_COUNT) == "10",
          f"mutate: a customer-quota without the snapshot count gets {SNAPSHOT_COUNT}: \"10\" "
          f"({out[:200] if code else got})")
    before = live.get("metadata", {}).get("resourceVersion")
    code, out, live, got = applied(q)
    check(code == 0 and before and live.get("metadata", {}).get("resourceVersion") == before,
          f"... and Flux applying the same quota again (server-side, kustomize-controller) changes nothing "
          f"({before} -> {live.get('metadata', {}).get('resourceVersion')})")
    code, out = kubectl("apply", "--server-side", "--field-manager=kustomize-controller", "--dry-run=server",
                        "-o", "json", "-f", "-", stdin=yaml.safe_dump(q), as_user=SA)
    dry = json.loads(out[out.index("{"):]) if code == 0 else {}
    check(code == 0 and dry.get("spec", {}).get("hard") == got,
          f"... and its server dry run (Flux's diff) shows the quota as stored, so Flux sees no drift "
          f"({out[:200] if code else dry.get('spec', {}).get('hard')})")
    code, out, live, got = applied(with_spec(q, ("spec", "hard"), **{SNAPSHOT_COUNT: "3"}))
    check(code == 0 and got.get(SNAPSHOT_COUNT) == "3",
          f"... an explicit count (the operator's quota.yaml) is kept ({out[:200] if code else got})")
    code, got = created(elsewhere(q, "default"))
    check(code == 0 and SNAPSHOT_COUNT not in got.get("spec", {}).get("hard", {}),
          f"... and a platform namespace's quota named customer-quota gets none ({got[:200] if code else 'none'})")


if __name__ == "__main__":
    main()
