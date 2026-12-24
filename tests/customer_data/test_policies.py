"""The customer side of databases and volume snapshots (ADR-0045, points 1
and 2), offline: the policies and roles of
platform/customer-namespaces/policy/databases.yaml and snapshots.yaml, the
boundary's exception customer-backup-gateway, the README's rows for them,
the vendored VolumeSnapshot CRDs and the kind cases of
tests/customer_layer/policy_live.py. What the CEL does at admission is
mainbus test-customer-policy's to show (a throwaway kind cluster).

Reads: platform/customer-namespaces/policy/, platform/customer-namespaces/README.md,
tests/customer_layer/ (policy_live.py, network_live.py, test_network_live.py,
fixtures/), the libvirt sample's
environment.yml and its release file, and the MainBus UI's copies of the
examples (rust/src/backups/objects.rs).
"""

import hashlib
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "platform/customer-namespaces/policy"
README = ROOT / "platform/customer-namespaces/README.md"
LIVE = ROOT / "tests/customer_layer/policy_live.py"
FIXTURE = ROOT / "tests/customer_layer/fixtures/volumesnapshot-crds.yaml"
CUSTOMER = {"namespaceSelector": {"matchLabels": {"mainbus.hardstaq.com/layer": "customer"}}}
AGG = "rbac.authorization.k8s.io/aggregate-to-"
GATEWAY = "http://customer-backup-gateway.mainbus-backup.svc:8080"
COUNT = "count/volumesnapshots.snapshot.storage.k8s.io"
failures = []

sys.path.insert(0, str(ROOT / "tests/customer_layer"))
import policy_live  # noqa: E402  (its main() runs only as a script)


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def docs(name):
    return [d for d in yaml.safe_load_all((POLICY / name).read_text()) if d]


def by_kind(ds, kind):
    return {d["metadata"]["name"]: d for d in ds if d["kind"] == kind}


def flat(text):
    return " ".join(text.split())


def cel(v):
    s = v["spec"]
    return flat("\n".join([c["expression"] for c in s.get("matchConditions", [])]
                          + [x["expression"] for x in s.get("variables", [])]
                          + [x["expression"] for x in s.get("validations", [])]))


# --- Applied by customer-policy -------------------------------------------------
kust = yaml.safe_load((POLICY / "kustomization.yaml").read_text())
check({"databases.yaml", "snapshots.yaml"} <= set(kust["resources"]),
      "policy/kustomization.yaml lists databases.yaml and snapshots.yaml (applied by customer-policy)")
db, snap = docs("databases.yaml"), docs("snapshots.yaml")
new_files = [POLICY / "databases.yaml", POLICY / "snapshots.yaml"]
check(not [f.name for f in new_files if "${" in f.read_text()],
      "the new policies use no Flux variable (customer-policy substitutes ${...})")
check(sorted((d["kind"], d["metadata"]["name"]) for d in db) == sorted([
          ("ClusterRole", "mainbus-customer-databases-view"), ("ClusterRole", "mainbus-customer-databases-edit"),
          ("ValidatingAdmissionPolicy", "mainbus-customer-databases"),
          ("ValidatingAdmissionPolicyBinding", "mainbus-customer-databases"),
          ("ValidatingAdmissionPolicy", "mainbus-customer-object-stores"),
          ("ValidatingAdmissionPolicyBinding", "mainbus-customer-object-stores")]),
      "databases.yaml holds the two roles and the two policies with their bindings, nothing else")
check(sorted((d["kind"], d["metadata"]["name"]) for d in snap) == sorted([
          ("ClusterRole", "mainbus-customer-volumesnapshots-view"),
          ("ClusterRole", "mainbus-customer-volumesnapshots-edit"),
          ("ValidatingAdmissionPolicy", "mainbus-customer-volume-snapshots"),
          ("ValidatingAdmissionPolicyBinding", "mainbus-customer-volume-snapshots"),
          ("ValidatingAdmissionPolicy", "mainbus-customer-volume-sources"),
          ("ValidatingAdmissionPolicyBinding", "mainbus-customer-volume-sources"),
          ("MutatingAdmissionPolicy", "mainbus-customer-snapshot-quota"),
          ("MutatingAdmissionPolicyBinding", "mainbus-customer-snapshot-quota")]),
      "snapshots.yaml holds the two roles, the two policies, the quota mutation and their bindings, nothing else")

# --- The roles: exactly these rules, aggregated as said --------------------------
roles = {**by_kind(db, "ClusterRole"), **by_kind(snap, "ClusterRole")}
READ, WRITE = ["get", "list", "watch"], ["create", "update", "patch", "delete", "deletecollection"]
CNPG = ["clusters", "backups", "scheduledbackups", "poolers", "databases"]
want_roles = {
    "mainbus-customer-databases-view": (["view", "edit", "admin"], [
        {"apiGroups": ["postgresql.cnpg.io"], "resources": CNPG, "verbs": READ},
        {"apiGroups": ["barmancloud.cnpg.io"], "resources": ["objectstores"], "verbs": READ}]),
    "mainbus-customer-databases-edit": (["edit", "admin"], [
        {"apiGroups": ["postgresql.cnpg.io"], "resources": CNPG, "verbs": WRITE},
        {"apiGroups": ["barmancloud.cnpg.io"], "resources": ["objectstores"], "verbs": WRITE}]),
    "mainbus-customer-volumesnapshots-view": (["view", "edit", "admin"], [
        {"apiGroups": ["snapshot.storage.k8s.io"], "resources": ["volumesnapshots"], "verbs": READ}]),
    "mainbus-customer-volumesnapshots-edit": (["edit", "admin"], [
        {"apiGroups": ["snapshot.storage.k8s.io"], "resources": ["volumesnapshots"], "verbs": WRITE}]),
}
for name, (aggregate, rules) in want_roles.items():
    r = roles.get(name, {})
    check(r.get("apiVersion") == "rbac.authorization.k8s.io/v1"
          and r.get("metadata", {}).get("labels") == {AGG + a: "true" for a in aggregate}
          and r.get("rules") == rules and "aggregationRule" not in r,
          f"ClusterRole {name}: {', '.join(rules[0]['verbs'])} on its kinds, aggregated into {', '.join(aggregate)}")
granted = {res for r in roles.values() for rule in r.get("rules", []) for res in rule["resources"]}
check(not {g for g in granted if "/" in g or g in ("secrets", "volumesnapshotcontents", "volumesnapshotclasses",
                                                    "clusterimagecatalogs", "failoverquorums", "imagecatalogs")}
      and not {g for r in roles.values() for rule in r.get("rules", []) for g in rule["apiGroups"]}
      - {"postgresql.cnpg.io", "barmancloud.cnpg.io", "snapshot.storage.k8s.io"}
      and not any("*" in x for r in roles.values() for rule in r.get("rules", []) for k in ("verbs", "resources")
                  for x in rule[k]),
      "no role grants a subresource (status, scale), Secrets, VolumeSnapshotContents or classes, a cluster-scoped "
      "CloudNativePG kind, another group or a wildcard")

# --- The validating policies: v1, fail closed, one denying binding each -----------
vaps = {**by_kind(db, "ValidatingAdmissionPolicy"), **by_kind(snap, "ValidatingAdmissionPolicy")}
vapbs = {**by_kind(db, "ValidatingAdmissionPolicyBinding"), **by_kind(snap, "ValidatingAdmissionPolicyBinding")}
check(sorted(vaps) == sorted(vapbs) == ["mainbus-customer-databases", "mainbus-customer-object-stores",
                                        "mainbus-customer-volume-snapshots", "mainbus-customer-volume-sources"],
      "four new ValidatingAdmissionPolicies, each with a binding of the same name")
for n, v in sorted(vaps.items()):
    b = vapbs[n]
    check(v["apiVersion"] == b["apiVersion"] == "admissionregistration.k8s.io/v1"
          and v["spec"].get("failurePolicy") == "Fail" and "matchConditions" not in v["spec"]
          and b["spec"] == {"policyName": n, "validationActions": ["Deny"], "matchResources": CUSTOMER},
          f"{n}: v1, failurePolicy Fail, whoever writes; its binding denies in namespaces labelled as the customer layer")
    check(all("ADR-0045" in (x.get("message") or x.get("messageExpression") or "")
              for x in v["spec"]["validations"]),
          f"{n}: every refusal names ADR-0045 and what to change")
RULES = {
    "mainbus-customer-databases": [{"apiGroups": ["postgresql.cnpg.io"], "apiVersions": ["*"],
                                    "operations": ["CREATE", "UPDATE"], "resources": ["clusters"]}],
    "mainbus-customer-object-stores": [{"apiGroups": ["barmancloud.cnpg.io"], "apiVersions": ["*"],
                                        "operations": ["CREATE", "UPDATE"], "resources": ["objectstores"]}],
    "mainbus-customer-volume-snapshots": [{"apiGroups": ["snapshot.storage.k8s.io"], "apiVersions": ["*"],
                                           "operations": ["CREATE", "UPDATE"], "resources": ["volumesnapshots"]}],
    "mainbus-customer-volume-sources": [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"],
                                         "resources": ["persistentvolumeclaims"]}],
}
for n, want in RULES.items():
    check(vaps.get(n, {}).get("spec", {}).get("matchConstraints", {}).get("resourceRules") == want,
          f"{n} judges {want[0]['resources'][0]} on {', '.join(want[0]['operations']).lower()}")

# The CEL, rule by rule (spec 1.3 and 2.2).
c = cel(vaps["mainbus-customer-databases"])
check(len(vaps["mainbus-customer-databases"]["spec"]["validations"]) == 3
      and "p.name == 'barman-cloud.cloudnative-pg.io'" in c and "p.isWALArchiver" in c
      and "'barmanObjectName' in p.parameters" in c and "(!has(p.enabled) || p.enabled)" in c
      and "object.spec.instances > 1" in c and "!object.spec.enablePDB" in c
      and "!has(object.spec.backup) || !has(object.spec.backup.barmanObjectStore)" in c,
      "mainbus-customer-databases: the Barman Cloud plugin archives the WAL to a named ObjectStore; more than one "
      "instance or enablePDB false; no in-tree barmanObjectStore")
os_spec = vaps["mainbus-customer-object-stores"]["spec"]
c = cel(vaps["mainbus-customer-object-stores"])
secret_refs = re.findall(r"variables\.conf\.([A-Za-z0-9]+(?:\.[A-Za-z0-9]+)?)\.name\]", c)
check(sorted(secret_refs) == sorted([
          "s3Credentials.accessKeyId", "s3Credentials.secretAccessKey", "s3Credentials.sessionToken",
          "s3Credentials.region", "s3Credentials.sseCustomerKey", "endpointCA",
          "azureCredentials.connectionString", "azureCredentials.storageAccount", "azureCredentials.storageKey",
          "azureCredentials.storageSasToken", "googleCredentials.applicationCredentials"])
      and "variables.secrets.all(n, n == 'db-backup')" in c,
      "mainbus-customer-object-stores: every Secret an ObjectStore can name (S3, endpoint CA, Azure, Google) is "
      "db-backup")
check(f"variables.conf.endpointURL == '{GATEWAY}'" in c
      and "!variables.conf.endpointURL.lowerAscii().contains('mainbus-backup')" in c
      and "variables.conf.destinationPath.startsWith('s3://' + request.namespace + '/')" in c,
      "mainbus-customer-object-stores: an endpoint naming mainbus-backup is exactly the customer gateway, and the "
      "path is under s3://<namespace>/")
check("variables.retention.matches('^[1-9][0-9]*[dwm]$')" in c and "<= 30" in c
      and "endsWith('d') ? 1 : variables.retention.endsWith('w') ? 7 : 30" in c
      and "has(object.spec.retentionPolicy) ? object.spec.retentionPolicy : ''" in c,
      "mainbus-customer-object-stores: retentionPolicy required, <n>d, <n>w or <n>m, at most 30 days (m counts 30)")
c = cel(vaps["mainbus-customer-volume-snapshots"])
check(c == "!has(object.spec.volumeSnapshotClassName) || object.spec.volumeSnapshotClassName == 'longhorn-offsite'",
      "mainbus-customer-volume-snapshots: the class longhorn-offsite or none")
c = cel(vaps["mainbus-customer-volume-sources"])
check(c == "!has(object.spec.dataSourceRef) || !has(object.spec.dataSourceRef.namespace) "
           "|| object.spec.dataSourceRef.namespace == '' || object.spec.dataSourceRef.namespace == request.namespace",
      "mainbus-customer-volume-sources: a claim's dataSourceRef names no other namespace")

# --- The snapshot count: a mutation that never blocks -----------------------------
m = by_kind(snap, "MutatingAdmissionPolicy").get("mainbus-customer-snapshot-quota", {})
mb = by_kind(snap, "MutatingAdmissionPolicyBinding").get("mainbus-customer-snapshot-quota", {})
ms = m.get("spec", {})
check(m.get("apiVersion") == mb.get("apiVersion") == "admissionregistration.k8s.io/v1"
      and ms.get("failurePolicy") == "Ignore" and "paramKind" not in ms
      and ms.get("matchConstraints", {}).get("resourceRules") == [
          {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"], "resources": ["resourcequotas"]}]
      and mb.get("spec") == {"policyName": "mainbus-customer-snapshot-quota", "matchResources": CUSTOMER},
      "mainbus-customer-snapshot-quota: v1, failurePolicy Ignore, on quota writes in customer namespaces")
conds = {x["name"]: flat(x["expression"]) for x in ms.get("matchConditions", [])}
check(conds == {"customer-quota": "object.metadata.name == 'customer-quota'",
                "snapshot-count-absent": f"has(object.spec.hard) && !('{COUNT}' in object.spec.hard)"},
      "... only customer-quota, only when it names no snapshot count (an explicit one is kept)")
muts = ms.get("mutations", [])
check(len(muts) == 1 and muts[0].get("patchType") == "JSONPatch"
      and flat(muts[0]["jsonPatch"]["expression"])
      == "[JSONPatch{op: 'add', path: '/spec/hard/count~1volumesnapshots.snapshot.storage.k8s.io', value: '10'}]",
      f"... adds {COUNT}: \"10\"")

# --- The boundary's exception ----------------------------------------------------
cnp = by_kind(docs("network.yaml"), "ClusterNetworkPolicy")["mainbus-customer-boundary"]
names = [r["name"] for r in cnp["spec"]["egress"]]
rule = {r["name"]: r for r in cnp["spec"]["egress"]}.get("customer-backup-gateway")
check(rule == {"name": "customer-backup-gateway", "action": "Pass",
               "to": [{"pods": {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mainbus-backup"}},
                                "podSelector": {"matchLabels": {"app.kubernetes.io/name": "customer-backup-gateway"}}}}],
               "protocols": [{"destinationNamedPort": "s3"}]},
      "network.yaml: the exception customer-backup-gateway passes the customer gateway's pods on the named port s3")
check(names[-3:] == ["vpn-entrypoint", "customer-backup-gateway", "platform"],
      f"... after vpn-entrypoint and before the last Deny, platform ({names})")
net_text = (POLICY / "network.yaml").read_text()
check(net_text.index("# >>> Exceptions") < net_text.index("name: customer-backup-gateway")
      < net_text.index("# <<< Exceptions <<<"),
      "... inside the Exceptions markers")

# --- The README --------------------------------------------------------------------
readme = README.read_text()
table = readme.split("## What the policies enforce", 1)[-1].split("\n## ", 1)[0]
check(all(f"| `{n}` |" in table for n in vaps) and "mainbus-customer-snapshot-quota" in table,
      "README: the policies table has a row for each new policy, and says what the quota mutation adds")
exc = readme.split("### Exceptions", 1)[-1].split("\n#", 1)[0]
rows = re.findall(r"^\| `([a-z0-9-]+)` \|(.*)$", exc, re.M)
check([n for n, _ in rows] == ["vpn-entrypoint", "customer-backup-gateway"]
      and "ADR-0045" in dict(rows)["customer-backup-gateway"]
      and "**What `customer-backup-gateway` opens.**" in exc,
      "README: the Exceptions table's row customer-backup-gateway (ADR-0045), and what it opens")
storage = flat(readme.split("## Storage and backups", 1)[-1].split("\n## ", 1)[0])
check(all(w in storage for w in ("`longhorn-offsite`", f"{COUNT}: \"10\"",
                                 "dataSource", "mainbus-customer-volume-sources", "VolumeSnapshotContents"))
      and "the backup gateway is the platform's and closed to customer pods" not in storage,
      "README 'Storage and backups': the class, the count, the restore and what keeps a snapshot in its namespace")
dbs = flat(readme.split("\n## Databases\n", 1)[-1].split("\n## ", 1)[0]) if "\n## Databases\n" in readme else ""
check(all(w in dbs for w in ("`db-backup`", "plugin-barman-cloud-customer-credentials", "One key per installation",
                             "`customer/`", "`db/`", "`etcd/`", "`admin` and `edit`",
                             "mainbus-customer-databases-view", "mainbus-customer-databases-edit")),
      "README 'Databases': what a customer may write, the rules, the Secret db-backup, the one key and what it reaches")
tests = flat(readme.split("\n## Tests\n", 1)[-1].split("\n## ", 1)[0])
check("volumesnapshot-crds.yaml" in tests and "ADR-0045" in tests and "tests/customer_data/test_policies.py" in tests,
      "README 'Tests': the kind run's database and snapshot cases, and this offline test")

# --- The vendored VolumeSnapshot CRDs ------------------------------------------------
fx = FIXTURE.read_text()
parts, sums = policy_live.snapshot_parts(fx)
check(len(parts) == len(sums) == 3 and [hashlib.sha256(p.encode()).hexdigest() for p in parts] == sums
      and "".join(parts) == "---\n" + fx.split("\n---\n", 1)[1],
      "the fixture's three parts match the sha256 of its header, and are the whole body")
srcs = re.findall(r"^#   (https://\S+)$", fx.split("\n---\n", 1)[0], re.M)
check(srcs == [f"https://raw.githubusercontent.com/kubernetes-csi/external-snapshotter/v8.7.0/client/config/crd/"
               f"snapshot.storage.k8s.io_{k}.yaml" for k in ("volumesnapshotclasses", "volumesnapshotcontents",
                                                            "volumesnapshots")]
      and "rke2-snapshot-controller-crd 5.4.4" in fx and "v1.36.7+rke2r1" in fx,
      "the fixture names its upstream files (external-snapshotter v8.7.0, RKE2 v1.36.7's chart 5.4.4)")
# The release the libvirt sample runs (as tests/render/validate.py picks it).
SAMPLE = ROOT / "examples/environments/libvirt-sample/inventory/environment.yml"
rel = yaml.safe_load(SAMPLE.read_text())["all"]["vars"]["mainbus_env"]["release"]
rke2 = yaml.safe_load((ROOT / "releases" / f"{rel}.yaml").read_text())["kubernetes"]["rke2"]["version"]
check(rke2 == "v1.36.7+rke2r1", f"the RKE2 the fixture was read for is release {rel}'s ({rke2}); on a bump, check "
                                "rke2-snapshot-controller-crd's appVersion and fetch the fixture again")
check([d["metadata"]["name"] for p in parts for d in yaml.safe_load_all(p) if d]
      == ["volumesnapshotclasses.snapshot.storage.k8s.io", "volumesnapshotcontents.snapshot.storage.k8s.io",
          "volumesnapshots.snapshot.storage.k8s.io"],
      "the fixture holds the three snapshot.storage.k8s.io CRDs")

# --- The kind cases (mainbus test-customer-policy) ------------------------------------
live = LIVE.read_text()
ex = policy_live.examples("c-shop")
check([(d["kind"], d["metadata"]["name"]) for d in ex] == [
          ("Secret", "db-backup"), ("ObjectStore", "db-backup"), ("Cluster", "shop-db"),
          ("ScheduledBackup", "shop-db-daily"), ("Cluster", "shop-db-pitr"),
          ("VolumeSnapshot", "data-before-upgrade"), ("PersistentVolumeClaim", "data-restored")]
      and ex[1]["spec"]["configuration"]["endpointURL"] == GATEWAY
      and ex[1]["spec"]["configuration"]["destinationPath"] == "s3://c-shop/"
      and policy_live.examples("c-x")[1]["spec"]["configuration"]["destinationPath"] == "s3://c-x/",
      "policy_live.py applies the examples E1 to E7, in the example namespace")
# The customer manual shows E1 to E7 as policy_live.py's EXAMPLES has them, document for
# document: the documentation repository's check compares them (CODE_DIR set to this code).

# --- The MainBus UI's objects ------------------------------------
# The backups pages build E2 to E7 from their forms (rust/src/backups/objects.rs), and
# its Rust tests hold the builders to literal copies of these examples. Those copies
# must be ADR-0045's own: E5 plus E3's resources (the UI gives every Cluster it makes
# the same requests and limit), the rest exactly.
UI_OBJECTS = ROOT / "rust/src/backups/objects.rs"


def rust_literals(text):
    """{name: JSON} of every `let eN = json!({...});` in text."""
    out = {}
    for m in re.finditer(r"let (e\d) = json!\(", text):
        i, depth = m.end(), 0
        for j in range(i, len(text)):
            depth += {"{": 1, "}": -1}.get(text[j], 0)
            if depth == 0:
                out[m.group(1)] = yaml.safe_load(text[i:j + 1])
                break
    return out


ui = rust_literals(UI_OBJECTS.read_text())
by_name = {f"e{i}": d for i, d in enumerate(ex, 1)}
e5 = yaml.safe_load(yaml.safe_dump(by_name["e5"]))
e5["spec"]["resources"] = by_name["e3"]["spec"]["resources"]
check(sorted(ui) == ["e2", "e3", "e4", "e5", "e6", "e7"]
      and all(ui[n] == by_name[n] for n in ("e2", "e3", "e4", "e6", "e7")) and ui["e5"] == e5,
      "the MainBus UI's E2 to E7 (rust/src/backups/objects.rs) are policy_live.py's, E5 with E3's resources "
      f"({sorted(n for n in ui if ui[n] != (e5 if n == 'e5' else by_name.get(n)))})")
check(all(f'"{n}"' in live for n in vaps)
      and "databases_and_snapshots(target, alice, dev_p, view_p, can, created)" in live
      and '"decryption"' in live and 'manager="kustomize-controller"' in live
      and "resourceVersion" in live and "snapshot_crds()" in live and "database_crds(" in live,
      "policy_live.py: refusals of each new policy, the roles, the quota mutation with a second apply as Flux, and a "
      "customer Kustomization decrypting with SOPS")
check('if __name__ == "__main__":\n    main()' in live, "policy_live.py runs its cluster only as a script")

# --- Writing -----------------------------------------------------------------------
mine = new_files + [POLICY / "network.yaml", POLICY / "kustomization.yaml", README, LIVE, FIXTURE,
                    ROOT / "tests/customer_layer/network_live.py", ROOT / "tests/customer_layer/test_network_live.py",
                    Path(__file__)]
check(not [f.name for f in mine if re.search("[" + chr(0x2013) + chr(0x2014) + "]", f.read_text())],
      "no en or em dash in the files of this change")

print(f"{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
