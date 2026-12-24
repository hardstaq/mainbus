#!/usr/bin/env python3
"""Vendors MainBus's monitoring dashboards into platform/monitoring-metrics/dashboards/.

    uv run python scripts/grafana-dashboards.py

Downloads each pinned source (below), checks its sha256, adapts it to MainBus's Prometheus
and writes <name>.json. Nothing is fetched at runtime: Grafana reads the
committed files, wrapped into ConfigMaps by that directory's kustomization.

Run it after changing a pin, and commit what it writes; mainbus test checks the
output (tests/render/validate.py), never the network. The adaptations are
the same for every source:

- a stable uid mainbus-<name>, the tag mainbus (plus the component's), a
  title of our own, read-only (editable false), a link menu to the other
  MainBus dashboards;
- every Prometheus datasource reference is MainBus's Prometheus (uid prometheus, the
  kube-prometheus-stack default), the datasource variables are gone;
- ${var} becomes $var, so the text has nothing Flux could substitute;
- en and em dashes become hyphens (the repository allows neither);
- per source, panels and variables that MainBus has no metrics for or shows
  elsewhere are removed (DROP_PANELS, DROP_METRICS), and the platform database's
  dashboard gets its instance status at the top (db_status).

The table of sources, licences and changes is in platform/monitoring-metrics/
README.md, "Dashboards".
"""

import hashlib
import json
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "platform/monitoring-metrics/dashboards"
MONITORING = {"type": "prometheus", "uid": "prometheus"}
# Grafana's own pseudo datasources (annotations, expressions), left alone.
BUILTIN_UIDS = {"grafana", "-- Grafana --", "__expr__", "-- Dashboard --"}

SOURCES = {
    "nodes": {
        "url": "https://grafana.com/api/dashboards/1860/revisions/46/download",
        "sha256": "e58ddc5dc535d4c901f94da9648bc3e3d5ae7b6f78e98e185bce8b289961cea3",
        "title": "Nodes (Node Exporter Full)",
        "tags": ["nodes"],
        "credit": "Node Exporter Full, grafana.com 1860 revision 46 (rfmoz/grafana-dashboards), Apache-2.0",
    },
    "etcd": {
        # The etcd mixin as kube-prometheus-stack 92.3.1 ships it: a Helm
        # template around the JSON (etcd_json below).
        "url": "https://raw.githubusercontent.com/prometheus-community/helm-charts/"
               "kube-prometheus-stack-92.3.1/charts/kube-prometheus-stack/templates/grafana/dashboards-1.14/etcd.yaml",
        "sha256": "b5f189ff6f5f4e8ff44467d50ea37faf132b695ed568fdba9d81c55f0bc9b0ac",
        "title": "etcd",
        "tags": ["etcd"],
        "credit": "The etcd mixin (etcd-io/etcd) as kube-prometheus-stack 92.3.1 renders it, Apache-2.0",
    },
    "authentik": {
        "url": "https://raw.githubusercontent.com/goauthentik/authentik/version/2026.8.4/"
               "website/static/monitoring/grafana-dashboard.json",
        "sha256": "3d01ab8dd25eb652dfeea8597a38af6360ec8c1596028484d678029933b8d5db",
        "title": "authentik",
        "tags": ["authentik"],
        # CC BY-SA 4.0 asks for the source, the licence's link and what was
        # changed (NOTICE has the same).
        "credit": "authentik's dashboard (https://github.com/goauthentik/authentik/blob/version/2026.8.4/"
                  "website/static/monitoring/grafana-dashboard.json), Copyright (c) 2023 Jens Langhammer, "
                  "CC BY-SA 4.0 (https://creativecommons.org/licenses/by-sa/4.0/). Changed: the outposts' rows and "
                  "variables and the logo removed, the namespace, data source, title, tags and links set for MainBus. "
                  "This adaptation is under CC BY-SA 4.0 too",
    },
    "db": {
        "url": "https://grafana.com/api/dashboards/20417/revisions/4/download",
        "sha256": "f9820909e9eea45d537ef22f2703953082d267ac1d0f530f212d44d729600faa",
        "title": "Database (CloudNativePG)",
        "tags": ["db", "cloudnativepg"],
        "credit": "CloudNativePG, grafana.com 20417 revision 4 (cloudnative-pg/grafana-dashboards), Apache-2.0",
    },
}

# Metrics these dashboards leave out: a query that names one is dropped, and
# a panel left without queries with it.
DROP_METRICS = {
    # Collectors node_exporter (and Alloy's unix exporter) leaves off by
    # default, and node_exporter's own process metrics, which Alloy's
    # embedded exporter does not have under job="node-exporter".
    "nodes": r"node_systemd_\w+|node_processes_\w+|node_interrupts_total|node_tcp_connection_states|process_\w+",
    # The operator's own metrics (cnpg.json shows them), backups and WAL
    # archiving (backup.json shows them, from the Barman Cloud plugin).
    "db": r"controller_runtime_\w+|cnpg_collector_last_available_backup_timestamp"
                r"|cnpg_collector_first_recoverability_point|cnpg_pg_stat_archiver_\w+"
                r"|cnpg_collector_pg_wal_archive_status",
}

# Panels removed by id, with the reason.
DROP_PANELS = {
    # The outposts' rows (MainBus runs no outpost of its own) and the logo,
    # an image fetched from goauthentik.io by every viewer's browser.
    "authentik": {18, 25, 34, 13},
    # The alert list, the Backups heading and row (backup.json shows the
    # backups), the operator's reconcile errors (its metrics, cnpg.json).
    "db": {676, 354, 239, 237, 655},
}

# Variables removed by name (besides the datasource ones).
DROP_VARS = {
    "authentik": {"outpost_proxy", "outpost_ldap", "outpost_radius"},
}


def download(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        return r.read()


def etcd_json(text):
    """The dashboard JSON inside kube-prometheus-stack's template, rendered
    with this repository's values: the chart defaults, single cluster."""
    body = text.split("etcd.json: |-\n", 1)[1].split("\n{{- end }}", 1)[0].strip()
    # {{ if (or ...multicluster...) }}A{{ else }}B{{ end }}: B, one cluster.
    branch = r"((?:(?!\{\{).)*)"
    body = re.sub(r"`\}\}\{\{ if \(or [^}]*\}\}" + branch + r"\{\{ else \}\}" + branch + r"\{\{ end \}\}\{\{`",
                  r"\2", body)
    body = body.replace("`}}{{ .Values.grafana.defaultDashboardsInterval }}{{`", "1m")
    body = body.replace("`}}{{ .Values.grafana.defaultDashboardsTimezone }}{{`", "utc")
    assert body.startswith("{{`") and body.endswith("`}}") and "`" not in body[3:-3], "etcd template changed"
    return json.loads(body[3:-3])


def is_prometheus_ref(ds):
    if ds is None:
        return True
    if isinstance(ds, str):
        return ds not in BUILTIN_UIDS
    uid = ds.get("uid", "")
    if uid in BUILTIN_UIDS:
        return False
    return ds.get("type") in (None, "prometheus") or uid == "-- Mixed --" or "$" in uid


def fix_datasources(node):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "datasource" and is_prometheus_ref(v):
                node[k] = dict(MONITORING)
            else:
                fix_datasources(v)
    elif isinstance(node, list):
        for v in node:
            fix_datasources(v)


def panels(ps):
    for p in ps:
        yield p
        yield from panels(p.get("panels") or [])


def drop(ps, ids, metric_re):
    kept = []
    for p in ps:
        if p.get("id") in ids:
            continue
        if metric_re and p.get("targets"):
            p["targets"] = [t for t in p["targets"] if not re.search(metric_re, t.get("expr", ""))]
            if not p["targets"]:
                continue
        if p.get("panels"):
            p["panels"] = drop(p["panels"], ids, metric_re)
        kept.append(p)
    return kept


def shift(ps, dy):
    for p in panels(ps):
        p["gridPos"]["y"] += dy


def braces_to_dollar(text):
    """${var} to $var (Grafana reads both); anything fancier must not occur."""
    text = re.sub(r"\$\{(\w+)\}(?!\w)", r"$\1", text)
    assert "${" not in text, re.findall(r".{40}\$\{.{40}", text)
    return text


# The platform database dashboard's instance status, at the top.
# Driven by kube-state-metrics' custom resource state for the CloudNativePG
# Cluster (platform/monitoring-metrics/helmrelease.yaml): spec.instances is what
# the Cluster asks for, status.readyInstances what is ready. Counted against
# the desired number, not against what reports: an instance that is Pending
# (no node for it) or down exports nothing, so cnpg_* metrics alone would
# show 2 of 2. readyInstances is left out of the status when it is 0, hence
# the "or vector(0)".
SEL = 'namespace="$namespace", cluster="$cluster"'
DESIRED = f"max(kube_cnpg_cluster_spec_instances{{{SEL}}})"
READY = f"(max(kube_cnpg_cluster_status_ready_instances{{{SEL}}}) or vector(0))"
RATIO = f"{READY} / {DESIRED}"
# The ratio, labelled ready="2" and desired="3": count_values turns a value
# into a label, so the panel can show "2 / 3" and colour by the ratio.
READY_OF_DESIRED = (f"({RATIO})"
                    f" * on() group_left(ready) count_values(\"ready\", {READY})"
                    f" * on() group_left(desired) count_values(\"desired\", {DESIRED})")
# kube_pod_status_ready only exists once a pod has a Ready condition: a
# Pending pod has none, so the pods come from their phase, ready or not.
PODS = 'namespace="$namespace", pod=~"$cluster-[0-9]+"'
PODS_PHASE = f"kube_pod_status_phase{{{PODS}}}"
PODS_READY = f'kube_pod_status_ready{{{PODS}, condition="true"}}'
STATUS_HEIGHT = 5


def stat(pid, title, x, w, expr, legend, description, text_mode, steps, mappings=None, no_value="No data"):
    return {
        "id": pid, "type": "stat", "title": title, "description": description,
        "datasource": dict(MONITORING),
        "gridPos": {"h": STATUS_HEIGHT, "w": w, "x": x, "y": 0},
        "targets": [{"refId": "A", "datasource": dict(MONITORING), "expr": expr, "legendFormat": legend,
                     "instant": True, "range": False}],
        "fieldConfig": {"defaults": {
            "color": {"mode": "thresholds"},
            "thresholds": {"mode": "absolute", "steps": steps},
            "mappings": mappings or [],
            "noValue": no_value,
            "unit": "none", "decimals": 0,
        }, "overrides": []},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "textMode": text_mode, "colorMode": "background", "graphMode": "none",
                    "justifyMode": "center", "orientation": "auto", "wideLayout": True,
                    "showPercentChange": False},
    }


RED, ORANGE, GREEN, GREY = "red", "orange", "green", "text"
RATIO_STEPS = [{"color": RED, "value": None}, {"color": ORANGE, "value": 0.5}, {"color": GREEN, "value": 1}]


def db_status():
    instances_ready = stat(
        9001, "Instances ready", 0, 6, READY_OF_DESIRED, "{{ready}} / {{desired}}",
        "Ready instances of the ones the Cluster asks for (status.readyInstances of spec.instances, "
        "from kube-state-metrics). Green when all are ready, orange from half, red below half. "
        "A Pending instance counts as missing.",
        "name", RATIO_STEPS, no_value="No data: kube-state-metrics")
    state = stat(
        9002, "State", 6, 4, RATIO, "",
        "Healthy when every instance is ready; Degraded when some are not (a replica down, or "
        "Pending with no node for it); Down when none is.",
        "value", RATIO_STEPS, no_value="No data: kube-state-metrics", mappings=[
            {"type": "range", "options": {"from": 1, "to": 1e9, "result": {"text": "Healthy", "index": 0}}},
            {"type": "range", "options": {"from": 1e-9, "to": 0.999999, "result": {"text": "Degraded", "index": 1}}},
            {"type": "value", "options": {"0": {"text": "Down", "index": 2}}},
        ])
    phase = stat(
        9003, "Phase (CloudNativePG)", 10, 6,
        f"max by (phase) (kube_cnpg_cluster_info{{{SEL}}})", "{{phase}}",
        "status.phase of the Cluster, as CloudNativePG writes it.",
        "name", [{"color": GREY, "value": None}])
    phase["fieldConfig"]["defaults"]["color"] = {"mode": "fixed", "fixedColor": GREY}
    phase["options"]["colorMode"] = "none"
    pods = stat(
        9004, "Instance pods", 16, 8,
        f"max by (pod, phase) ({PODS_PHASE} == 1) * on (pod) group_left () "
        f"(max by (pod) ({PODS_READY}) or on (pod) 0 * max by (pod) ({PODS_PHASE}))",
        "{{pod}}: {{phase}}",
        "Every instance pod with its phase, from kube-state-metrics: green when ready, red when not "
        "(Pending, or on a node that is down).",
        "name", [{"color": RED, "value": None}, {"color": GREEN, "value": 1}])
    return [instances_ready, state, phase, pods]


def adapt_db(d):
    # The namespace and cluster lists from kube-state-metrics, which reports
    # the Cluster even when no instance does; the operator's namespace is
    # fixed (its webhook metrics are not scraped).
    for v in d["templating"]["list"]:
        if v["name"] == "namespace":
            v.update(definition="label_values(kube_cnpg_cluster_spec_instances, namespace)",
                     query={"query": "label_values(kube_cnpg_cluster_spec_instances, namespace)",
                            "refId": "PrometheusVariableQueryEditor-VariableQuery", "qryType": 1}, regex="")
        elif v["name"] == "cluster":
            v.update(definition='label_values(kube_cnpg_cluster_spec_instances{namespace="$namespace"}, cluster)',
                     query={"query": 'label_values(kube_cnpg_cluster_spec_instances{namespace="$namespace"}, cluster)',
                            "refId": "PrometheusVariableQueryEditor-VariableQuery", "qryType": 1}, regex="")
    d["templating"]["list"] = [v for v in d["templating"]["list"] if v["name"] != "operatorNamespace"]
    d["templating"]["list"].insert(0, {"name": "operatorNamespace", "type": "constant", "hide": 2,
                                       "query": "cnpg-system", "skipUrlSync": True})
    # The operator's pods are cloudnative-pg-<hash> (platform/cnpg).
    for p in panels(d["panels"]):
        for t in p.get("targets") or []:
            t["expr"] = t.get("expr", "").replace(
                'pod=~"cloudnative-pg-operator.+|cnpg-controller-manager.+"', 'pod=~"cloudnative-pg-.+"')
    shift(d["panels"], STATUS_HEIGHT)
    d["panels"] = db_status() + d["panels"]


def adapt_authentik(d):
    # authentik's namespace, fixed: the source lists it from outpost metrics.
    for v in d["templating"]["list"]:
        if v["name"] == "namespace":
            v.clear()
            v.update(name="namespace", type="constant", hide=2, query="mainbus-authentik", skipUrlSync=True)


ADAPT = {"db": adapt_db, "authentik": adapt_authentik}


def adapt(name, src, raw):
    d = etcd_json(raw.decode()) if name == "etcd" else json.loads(raw)
    for k in ("__inputs", "__requires", "__elements", "id", "iteration", "version"):
        d.pop(k, None)
    tpl = d.setdefault("templating", {}).setdefault("list", [])
    tpl[:] = [v for v in tpl if v.get("type") != "datasource" and v.get("name") not in DROP_VARS.get(name, set())]
    d["panels"] = drop(d.get("panels", []), DROP_PANELS.get(name, set()), DROP_METRICS.get(name))
    if name in ADAPT:
        ADAPT[name](d)
    fix_datasources(d)
    d.update(uid=f"mainbus-{name}", title=src["title"], tags=["mainbus"] + src["tags"], editable=False,
             description=f"Adapted for MainBus (scripts/grafana-dashboards.py) from {src['credit']}.")
    d["links"] = [{"type": "dashboards", "tags": ["mainbus"], "asDropdown": True, "title": "MainBus",
                   "includeVars": False, "keepTime": True, "icon": "external link", "targetBlank": False}]
    text = json.dumps(d, indent=1, ensure_ascii=False) + "\n"
    text = braces_to_dollar(text.replace("\u2014", "-").replace("\u2013", "-"))
    return text


def main():
    for name, src in SOURCES.items():
        raw = download(src["url"])
        got = hashlib.sha256(raw).hexdigest()
        if got != src["sha256"]:
            sys.exit(f"{name}: sha256 {got}, pinned {src['sha256']}: the source changed, review it and repin")
        out = OUT / f"{name}.json"
        out.write_text(adapt(name, src, raw))
        print(f"{out.relative_to(ROOT)}: {out.stat().st_size} bytes")


if __name__ == "__main__":
    main()
