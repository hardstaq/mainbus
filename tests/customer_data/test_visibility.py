"""The visibility of the customers' data (ADR-0045, point 4), offline. Part of mainbus test.

- kube-state-metrics' custom resource state
  (platform/monitoring-metrics/helmrelease.yaml) reads Longhorn's Volumes and
  Backups, CloudNativePG's Clusters and Backups, Barman Cloud's ObjectStores
  and the VolumeSnapshots, every metric with a help text; rbac.extraRules
  grants list and watch on exactly the kinds it reads, and no Secret.
- The dashboard Customer backups (customer-backups.json) is what
  scripts/dashboard-customer-backups.py writes, uid mainbus-customer-backups,
  on the Prometheus data source only, with a namespace variable over c-*
  namespaces, generated as its own ConfigMap, linked from the README and in
  the coverage file's monitoring entry.
- Every kube_longhorn_*, kube_cnpg_*, kube_barman_* and kube_volumesnapshot_*
  metric the dashboard and the alerts of mainbus.customer-data read is one
  the custom resource state exports, and every label they match on is one it
  writes.
- The five alerts of mainbus.customer-data exist with their severity and
  audience, their runbook URL and a promtool firing case (tests/alerts runs
  promtool); the customer ones match c-* only. Their catalog rows and
  runbook sections are the documentation repository's to check (its check
  with CODE_DIR reads every alert of the rules).

Nothing here reaches a cluster: the metrics on real objects are to see on a
lab (ADR-0045, "Not run").
"""

import importlib.util
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
HELMRELEASE = ROOT / "platform/monitoring-metrics/helmrelease.yaml"
DASH_DIR = ROOT / "platform/monitoring-metrics/dashboards"
DASH = DASH_DIR / "customer-backups.json"
SCRIPT = ROOT / "scripts/dashboard-customer-backups.py"
RULES = ROOT / "platform/monitoring-alerts/rules.yaml"
RULES_TEST = ROOT / "tests/alerts/rules_test.yaml"
COVERAGE = ROOT / "platform/monitoring-coverage.yaml"
README = ROOT / "platform/monitoring-metrics/README.md"

PROM = {"type": "prometheus", "uid": "prometheus"}
GRAFANA_BUILTIN = {"grafana", "-- Grafana --", "__expr__", "-- Dashboard --"}
# The kinds the custom resource state reads and their resource names: what
# rbac.extraRules must grant, exactly.
KINDS = {
    ("postgresql.cnpg.io", "v1", "Cluster"): "clusters",
    ("postgresql.cnpg.io", "v1", "Backup"): "backups",
    ("longhorn.io", "v1beta2", "Volume"): "volumes",
    ("longhorn.io", "v1beta2", "Backup"): "backups",
    ("barmancloud.cnpg.io", "v1", "ObjectStore"): "objectstores",
    ("snapshot.storage.k8s.io", "v1", "VolumeSnapshot"): "volumesnapshots",
}
PREFIXES = {
    ("postgresql.cnpg.io", "v1", "Cluster"): "kube_cnpg_cluster",
    ("postgresql.cnpg.io", "v1", "Backup"): "kube_cnpg_backup",
    ("longhorn.io", "v1beta2", "Volume"): "kube_longhorn_volume",
    ("longhorn.io", "v1beta2", "Backup"): "kube_longhorn_backup",
    ("barmancloud.cnpg.io", "v1", "ObjectStore"): "kube_barman_objectstore",
    ("snapshot.storage.k8s.io", "v1", "VolumeSnapshot"): "kube_volumesnapshot",
}
METRIC_RE = re.compile(r"\b(kube_(?:longhorn_volume|longhorn_backup|cnpg_cluster|cnpg_backup|barman_objectstore"
                       r"|volumesnapshot)_\w+)\s*(\{[^}]*\})?")
# Labels kube-state-metrics (the custom resource's group, version and kind)
# and the scrape add to every custom resource state series besides the
# configured ones.
ADDED_LABELS = {"customresource_group", "customresource_version", "customresource_kind", "job", "instance",
                "pod", "service", "container", "endpoint"}
# name: (severity, audience), the shared contract of ADR-0045.
ALERTS = {
    "MainBusCustomerVolumeBackupTooOld": ("warning", "operator"),
    "MainBusCustomerDatabaseArchiveFailing": ("warning", "both"),
    "MainBusCustomerDatabaseBackupTooOld": ("warning", "both"),
    "MainBusCustomerVolumeSnapshotFailing": ("warning", "both"),
    "MainBusCustomerBackupGatewayDown": ("warning", "operator"),
}
sys.path.insert(0, str((ROOT / "scripts/mainbus_docs.py").parent))
from mainbus_docs import runbook_url  # noqa: E402

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def walk(node, key):
    """Every value of `key` anywhere in a JSON tree."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            else:
                yield from walk(v, key)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v, key)


# >>> The custom resource state >>>
ksm = yaml.safe_load(HELMRELEASE.read_text())["spec"]["values"]["kube-state-metrics"]
crs = ksm.get("customResourceState") or {}
resources = (crs.get("config") or {}).get("spec", {}).get("resources", [])
by_gvk = {}
for r in resources:
    g = r.get("groupVersionKind") or {}
    by_gvk.setdefault((g.get("group"), g.get("version"), g.get("kind")), []).append(r)
check(crs.get("enabled") is True and set(by_gvk) == set(KINDS) and all(len(v) == 1 for v in by_gvk.values()),
      f"kube-state-metrics' custom resource state reads each of {sorted(k for _, _, k in KINDS)} once "
      f"({sorted(by_gvk)})")
# metric name -> the labels its series carry
exported = {}
for gvk, prefix in PREFIXES.items():
    r = (by_gvk.get(gvk) or [{}])[0]
    check(r.get("metricNamePrefix") == prefix, f"{gvk[2]} ({gvk[0]}): metric prefix {prefix}")
    for m in r.get("metrics") or []:
        each = m.get("each") or {}
        kind = (each.get("type") or "").lower()
        spec = each.get({"stateset": "stateSet"}.get(kind, kind)) or {}
        labels = set(r.get("labelsFromPath") or {}) | set(m.get("labelsFromPath") or {}) \
            | set(spec.get("labelsFromPath") or {})
        labels |= {spec[k] for k in ("labelFromKey", "labelName") if spec.get(k)}
        name = f"{r.get('metricNamePrefix')}_{m.get('name')}"
        exported[name] = labels
        check(bool((m.get("help") or "").strip()), f"{name} has a help text")
        if kind == "stateset":
            exported[name + "|states"] = set(spec.get("list") or [])
check({"kube_longhorn_volume_last_backup_timestamp_seconds", "kube_longhorn_volume_created_timestamp_seconds",
       "kube_longhorn_volume_state", "kube_longhorn_backup_size_bytes", "kube_longhorn_backup_created_timestamp_seconds",
       "kube_longhorn_backup_state", "kube_cnpg_cluster_condition", "kube_cnpg_cluster_created_timestamp_seconds",
       "kube_cnpg_backup_stopped_timestamp_seconds", "kube_barman_objectstore_first_recoverability_point_timestamp_seconds",
       "kube_volumesnapshot_ready", "kube_volumesnapshot_error_timestamp_seconds"} <= set(exported),
      "the custom resource state exports the backups' metrics the alerts read")
check("backup_group" in exported.get("kube_longhorn_volume_last_backup_timestamp_seconds", set())
      and "backup_group" in exported.get("kube_longhorn_volume_created_timestamp_seconds", set()),
      "a volume's last backup and creation time carry backup_group (the label recurring-job-group.longhorn.io/backup)")
vol = (by_gvk.get(("longhorn.io", "v1beta2", "Volume")) or [{}])[0]
grp = [m for m in vol.get("metrics") or [] if "backup_group" in (m.get("labelsFromPath") or {})]
check(grp and all(m["labelsFromPath"]["backup_group"] == ["metadata", "labels", "recurring-job-group.longhorn.io/backup"]
                  for m in grp),
      "backup_group is read from the Volume's label recurring-job-group.longhorn.io/backup")

# >>> rbac.extraRules: exactly the kinds read, list and watch, no Secret >>>
rules = (ksm.get("rbac") or {}).get("extraRules") or []
granted = {(g, res) for r in rules for g in r.get("apiGroups", []) for res in r.get("resources", [])}
wanted = {(g, res) for (g, _, _), res in KINDS.items()}
check(granted == wanted, f"rbac.extraRules grants exactly the kinds the custom resource state reads "
                         f"(extra {sorted(granted - wanted)}, missing {sorted(wanted - granted)})")
check(all(sorted(r.get("verbs", [])) == ["list", "watch"] for r in rules), "rbac.extraRules: list and watch only")
check(not [r for r in rules if "secrets" in r.get("resources", []) or "*" in r.get("resources", [])
           or "*" in r.get("apiGroups", [])],
      "rbac.extraRules names no Secret and no wildcard")
check("secrets" in (ksm.get("collectorsExclude") or []), "kube-state-metrics still reads no Secret (collectorsExclude)")

# >>> The dashboard >>>
spec = importlib.util.spec_from_file_location("dashboard_customer_backups", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)
check(DASH.is_file() and DASH.read_text() == script.render(),
      "customer-backups.json is what scripts/dashboard-customer-backups.py writes (run it and commit)")
dash = json.loads(DASH.read_text()) if DASH.is_file() else {}
check(dash.get("uid") == "mainbus-customer-backups" and dash.get("title") == "Customer backups"
      and "mainbus" in dash.get("tags", []) and dash.get("editable") is False,
      "the dashboard is Customer backups, uid mainbus-customer-backups, tagged mainbus, read-only")
bad_ds = [d for d in walk(dash, "datasource")
          if d != PROM and not (isinstance(d, dict) and d.get("uid") in GRAFANA_BUILTIN)]
check(not bad_ds, f"the dashboard queries the Prometheus data source (uid prometheus) only {bad_ds[:3] or ''}")
tvars = {v["name"]: v for v in dash.get("templating", {}).get("list", [])}
ns_var = tvars.get("namespace", {})
check(set(tvars) == {"namespace"} and 'namespace=~"c-.+"' in ns_var.get("definition", "")
      and ns_var.get("allValue") == "c-.+",
      "one variable, namespace, over the c-* namespaces (All is c-.+)")
exprs = [t["expr"] for t in walk(dash.get("panels", []), "targets") for t in t if t.get("expr")]
check(exprs and all("$namespace" in e for e in exprs if METRIC_RE.search(e)),
      f"every query of the dashboard is limited to the selected namespaces ({len(exprs)} queries)")
text = DASH.read_text() if DASH.is_file() else ""
check("${" not in text and not re.search("[\u2013\u2014]", text), "the dashboard has no ${...} and no en or em dashes")
kust = yaml.safe_load((DASH_DIR / "kustomization.yaml").read_text())
check({"name": "dashboard-customer-backups", "files": ["customer-backups.json"]} in kust.get("configMapGenerator", []),
      "the dashboards' kustomization generates the ConfigMap dashboard-customer-backups (folder MainBus)")
readme = README.read_text()
check("dashboards/customer-backups.json" in readme and "scripts/dashboard-customer-backups.py" in readme
      and "### Customer backups" in readme,
      "platform/monitoring-metrics/README.md lists the dashboard and its generator, and explains it")
cov = {e["name"]: e for e in yaml.safe_load(COVERAGE.read_text())["components"]}
check("customer-backups.json" in (cov.get("monitoring") or {}).get("dashboards", []),
      "platform/monitoring-coverage.yaml: the dashboard is in the monitoring entry (dirs monitoring-metrics)")

# >>> The alerts >>>
groups = yaml.safe_load(RULES.read_text())["spec"]["groups"]
group = next((g for g in groups if g["name"] == "mainbus.customer-data"), {})
alerts = {r["alert"]: r for r in group.get("rules", []) if "alert" in r}
check(set(alerts) == set(ALERTS), f"the group mainbus.customer-data has the five alerts ({sorted(alerts)})")
fired = {t["alertname"] for case in yaml.safe_load(RULES_TEST.read_text())["tests"]
         for t in case.get("alert_rule_test", []) if t.get("exp_alerts")}
quiet = {t["alertname"] for case in yaml.safe_load(RULES_TEST.read_text())["tests"]
         for t in case.get("alert_rule_test", []) if t.get("exp_alerts") == []}
for name, (severity, audience) in ALERTS.items():
    a = alerts.get(name, {})
    labels, notes = a.get("labels") or {}, a.get("annotations") or {}
    check(labels == {"severity": severity, "audience": audience} and notes.get("summary")
          and notes.get("runbook_url") == runbook_url(name),
          f"{name}: severity {severity}, audience {audience}, a summary, its runbook")
    check(name in fired and name in quiet, f"{name}: a firing and a quiet case in tests/alerts/rules_test.yaml")
    cov_entries = [n for n, e in cov.items() if name in (e.get("alerts") or [])]
    check("customer-namespaces" in cov_entries or "backup" in cov_entries,
          f"{name}: in the coverage file's customer-namespaces or backup entry ({cov_entries})")
for name in set(ALERTS) - {"MainBusCustomerBackupGatewayDown"}:
    expr = alerts.get(name, {}).get("expr", "")
    sels = [s for _, s in METRIC_RE.findall(expr) if "namespace" in s]
    check(sels and all(re.search(r'(pvc_)?namespace=~"c-\.\+"', s) for s in sels)
          and "mainbus-" not in expr,
          f"{name}: reads customer namespaces (c-*) only")
vbt = alerts.get("MainBusCustomerVolumeBackupTooOld", {}).get("expr", "")
check('backup_group="enabled"' in vbt and 'state="attached"' in vbt and "26 * 3600" in vbt,
      "MainBusCustomerVolumeBackupTooOld: volumes in the group backup, attached, 26 hours")
gw = alerts.get("MainBusCustomerBackupGatewayDown", {}).get("expr", "")
check('namespace="mainbus-backup"' in gw and 'deployment="customer-backup-gateway"' in gw,
      "MainBusCustomerBackupGatewayDown: the Deployment mainbus-backup/customer-backup-gateway")

# >>> Every metric and label read exists >>>
reads = [("dashboard", e) for e in exprs] + [(n, a.get("expr", "")) for n, a in alerts.items()]
missing, bad_labels = set(), set()
for where, e in reads:
    for name, sel in METRIC_RE.findall(e):
        if name not in exported:
            missing.add((where, name))
            continue
        for lbl, val in re.findall(r'(\w+)\s*=~?\s*"([^"]*)"', sel):
            if lbl not in exported[name] and lbl not in ADDED_LABELS:
                bad_labels.add((where, name, lbl))
            if exported.get(name + "|states") is not None and lbl in exported[name] \
                    and lbl == "state" and val not in exported[name + "|states"]:
                bad_labels.add((where, name, f"{lbl}={val}"))
    for lbl in re.findall(r"\bby\s*\(([^)]*)\)", e):
        for one in (x.strip() for x in lbl.split(",") if x.strip()):
            names = {n for n, _ in METRIC_RE.findall(e)}
            if names and not any(one in exported.get(n, set()) for n in names):
                bad_labels.add((where, "by", one))
check(not missing, f"every custom resource state metric read is exported {sorted(missing) or ''}")
check(not bad_labels, f"every label matched or grouped by is one the custom resource state writes "
                      f"{sorted(bad_labels) or ''}")

print(f"\n{len(failures)} failed" if failures else "\nall ok")
sys.exit(1 if failures else 0)
