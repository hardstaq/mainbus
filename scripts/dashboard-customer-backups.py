#!/usr/bin/env python3
"""Writes the dashboard "Customer backups", platform/monitoring-metrics/dashboards/customer-backups.json.

    uv run python scripts/dashboard-customer-backups.py

What protects the data of the customer namespaces (ADR-0045, point 4), per
namespace (the variable namespace, c-* only): the nightly backups of each claim's volume (Longhorn), the WAL archive
and base backups of each customer database (CloudNativePG and Barman Cloud),
and the VolumeSnapshots the customer takes. In the folder MainBus, which
customers see as Viewers (ADR-0036).

Our own, not vendored. Written from this file so a panel is reviewed as a
query, not as JSON; tests/customer_data/test_visibility.py fails when the
committed JSON differs from what render() returns, so run this after
changing it and commit both.

Every metric is kube-state-metrics' custom resource state
(platform/monitoring-metrics/helmrelease.yaml): kube_longhorn_volume_*,
kube_longhorn_backup_*, kube_cnpg_cluster_*, kube_cnpg_backup_*,
kube_barman_objectstore_* and kube_volumesnapshot_*, besides
kube_namespace_status_phase for the list of namespaces. Timestamps are Unix
seconds, shown as dates (times 1000) and as ages (time() minus them).
Longhorn's Backups are in longhorn-system and name their volume only: the
claim and its namespace come from the Volume (kube_longhorn_volume_*), so a
backup of a volume that is gone is not listed here.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "platform/monitoring-metrics/dashboards/customer-backups.json"
PROM = {"type": "prometheus", "uid": "prometheus"}

NS = 'namespace=~"$namespace"'
PVC_NS = 'pvc_namespace=~"$namespace"'
DAY = 86400
# The alerts' threshold (platform/monitoring-alerts/rules.yaml, mainbus.customer-data).
TOO_OLD = 26 * 3600

# The claims of the selected namespaces, by volume, value 1: joined onto
# what is known by volume only (Longhorn's Backups).
CLAIMS = f"group by (volume, pvc_namespace, pvc) (kube_longhorn_volume_created_timestamp_seconds{{{PVC_NS}}})"
LAST_BACKUP = f"max by (pvc_namespace, pvc, volume) (kube_longhorn_volume_last_backup_timestamp_seconds{{{PVC_NS}}} > 0)"
# The newest Longhorn Backup of each volume that has an upload time (an
# empty one, in progress or failed, has no series).
NEWEST = ("kube_longhorn_backup_created_timestamp_seconds == on (volume) group_left () "
          "max by (volume) (kube_longhorn_backup_created_timestamp_seconds)")
LAST_DB_BACKUP = (f'max by (namespace, cluster) (kube_cnpg_backup_stopped_timestamp_seconds{{{NS}, '
                  f'phase="completed"}} > 0)')

HOWTO = (
    "What protects the data of the selected customer namespaces (ADR-0045). **Volumes**: each claim's Longhorn "
    "volume, whether the nightly backups take it (class `longhorn`; `longhorn-nobackup` does not), its last "
    "backup and how old it is; failed backups. **Databases**: each CloudNativePG database's WAL archive "
    "(ContinuousArchiving), its last base backup, and how far back it can be recovered. **VolumeSnapshots**: "
    "the snapshots taken in the namespace, ready or failing, and their sizes. Red is what an alert reports: "
    "a backup over 26 hours old, an archive that fails, a snapshot with an error. How to restore: "
    "https://docs.hardstaq.com/mainbus/customer-manual.html#your-data-backups-snapshots-and-databases."
)


def target(ref, expr, legend="", fmt=None):
    t = {"refId": ref, "datasource": dict(PROM), "expr": expr, "legendFormat": legend, "instant": True,
         "range": False}
    if fmt:
        t["format"] = fmt
    return t


def overrides(spec):
    """Field overrides by column name: (name, properties)."""
    return [{"matcher": {"id": "byName", "options": n}, "properties": p} for n, p in spec]


def age_cell():
    """An age in seconds: green under a day, red over the alerts' 26 hours."""
    return [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 0},
            {"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}},
            {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                {"color": "green", "value": None}, {"color": "orange", "value": DAY},
                {"color": "red", "value": TOO_OLD}]}}]


def date_cell():
    return [{"id": "unit", "value": "dateTimeAsIso"}]


def bool_cell(yes, no, no_color="red"):
    """1 and 0 as words, 1 green."""
    return [{"id": "mappings", "value": [{"type": "value", "options": {
                "1": {"text": yes, "color": "green", "index": 0},
                "0": {"text": no, "color": no_color, "index": 1}}}]},
            {"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}}]


def table(pid, title, desc, grid, targets, columns, rename, cells, sort=None):
    """Instant queries with the same labels, merged into one row per label set (Grafana's merge), the
    named columns only, renamed."""
    return {
        "id": pid, "type": "table", "title": title, "description": desc, "datasource": dict(PROM),
        "gridPos": grid,
        "targets": [target(chr(65 + i), e, fmt="table") for i, e in enumerate(targets)],
        "transformations": [
            {"id": "merge", "options": {}},
            {"id": "filterFieldsByName", "options": {"include": {"names": columns}}},
            {"id": "organize", "options": {"indexByName": {c: i for i, c in enumerate(columns)},
                                           "renameByName": rename}}],
        "fieldConfig": {"defaults": {"noValue": "None", "custom": {"align": "auto"}},
                        "overrides": overrides(cells)},
        "options": {"showHeader": True, "cellHeight": "sm",
                    "sortBy": [{"displayName": sort, "desc": True}] if sort else []},
    }


def stat(pid, title, desc, grid, expr, steps, unit="none"):
    return {"id": pid, "type": "stat", "title": title, "description": desc, "datasource": dict(PROM),
            "gridPos": grid, "targets": [target("A", expr)],
            "fieldConfig": {"defaults": {
                "color": {"mode": "thresholds"}, "unit": unit, "decimals": 0, "noValue": "0",
                "thresholds": {"mode": "absolute", "steps": [{"color": c, "value": v} for c, v in steps]}},
                "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "textMode": "value", "colorMode": "background", "graphMode": "none",
                        "justifyMode": "center", "orientation": "auto"}}


def row(pid, title, y):
    return {"id": pid, "type": "row", "title": title, "collapsed": False, "panels": [],
            "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}}


def grid(x, y, w, h):
    return {"h": h, "w": w, "x": x, "y": y}


def howto():
    return {"id": 1, "type": "text", "title": "What this shows", "gridPos": grid(0, 0, 24, 4),
            "options": {"mode": "markdown", "content": HOWTO}}


def volumes(y):
    """The claims' volumes: in the nightly backups or not, the last backup, its age and size."""
    in_group = (f'max by (pvc_namespace, pvc, volume) (kube_longhorn_volume_created_timestamp_seconds{{{PVC_NS}, '
                f'backup_group="enabled"}} * 0 + 1) or max by (pvc_namespace, pvc, volume) '
                f'(kube_longhorn_volume_created_timestamp_seconds{{{PVC_NS}}} * 0)')
    size = (f"max by (pvc_namespace, pvc, volume) ((kube_longhorn_backup_size_bytes and on (backup) ({NEWEST})) "
            f"* on (volume) group_left (pvc_namespace, pvc) {CLAIMS})")
    too_old = (f"count((time() - {LAST_BACKUP}) > {TOO_OLD} and on (volume) "
               f'max by (volume) (kube_longhorn_volume_state{{state="attached"}}) == 1 and on (volume) '
               f'max by (volume) (kube_longhorn_volume_created_timestamp_seconds{{backup_group="enabled"}}))')
    failed = (f'count((kube_longhorn_backup_state{{state="Error"}} == 1) * on (volume) group_left () '
              f"{CLAIMS})")
    return [
        row(10, "Volumes: nightly backups (Longhorn)", y),
        stat(11, "Claims backed up nightly", "Volumes of the selected namespaces in the nightly backups (class "
             "longhorn).", grid(0, y + 1, 6, 4),
             f'count(kube_longhorn_volume_created_timestamp_seconds{{{PVC_NS}, backup_group="enabled"}})',
             [("blue", None)]),
        stat(12, "Claims not backed up", "Volumes of the selected namespaces outside the nightly backups (class "
             "longhorn-nobackup, or taken out): their only copies are VolumeSnapshots the customer takes.",
             grid(6, y + 1, 6, 4),
             f'count(kube_longhorn_volume_created_timestamp_seconds{{{PVC_NS}}} unless on (volume) '
             f'kube_longhorn_volume_created_timestamp_seconds{{backup_group="enabled"}})',
             [("green", None), ("orange", 1)]),
        stat(13, "Last backup over 26 h old", "Attached volumes in the nightly backups whose last backup is over "
             "26 hours old (MainBusCustomerVolumeBackupTooOld also counts those never backed up).",
             grid(12, y + 1, 6, 4), too_old, [("green", None), ("red", 1)]),
        stat(14, "Failed backups", "Longhorn backups of these claims in state Error, kept until Longhorn "
             "deletes them.", grid(18, y + 1, 6, 4), failed, [("green", None), ("red", 1)]),
        table(15, "Claims and their last backup", "One row per claim: in the nightly backups or not, its "
              "volume's last backup (Longhorn's status.lastBackupAt), its age, and the size of its newest "
              "backup in the store (the blocks it holds, not only those it added).", grid(0, y + 5, 24, 9),
              [in_group, f"{LAST_BACKUP} * 1000", f"time() - {LAST_BACKUP}", size],
              ["pvc_namespace", "pvc", "volume", "Value #A", "Value #B", "Value #C", "Value #D"],
              {"pvc_namespace": "Namespace", "pvc": "Claim", "volume": "Longhorn volume",
               "Value #A": "Nightly backups", "Value #B": "Last backup", "Value #C": "Age",
               "Value #D": "Size"},
              [("Nightly backups", bool_cell("yes", "no", "orange")), ("Last backup", date_cell()),
               ("Age", age_cell()),
               ("Size", [{"id": "unit", "value": "bytes"}])], sort="Age"),
        table(16, "Failed backups", "Longhorn backups of these claims in state Error. The operator's to look "
              f"at (https://docs.hardstaq.com/mainbus/alerts.html#mainbuscustomervolumebackuptooold).",
              grid(0, y + 14, 24, 6),
              [f'max by (pvc_namespace, pvc, volume, backup) ((kube_longhorn_backup_state{{state="Error"}} == 1) '
               f"* on (volume) group_left (pvc_namespace, pvc) {CLAIMS})"],
              ["pvc_namespace", "pvc", "volume", "backup"],
              {"pvc_namespace": "Namespace", "pvc": "Claim", "volume": "Longhorn volume", "backup": "Backup"}, []),
    ]


def databases(y):
    """Each customer database: archiving, last base backup and its age; each ObjectStore server's window."""
    archiving = (f'max by (namespace, cluster) (kube_cnpg_cluster_condition{{{NS}, type="ContinuousArchiving"}})')
    clusters = f"max by (namespace, cluster) (kube_cnpg_cluster_spec_instances{{{NS}}})"
    window = "max by (namespace, objectstore, server) (kube_barman_objectstore_{}{{" + NS + "}})"
    first, last = window.format("first_recoverability_point_timestamp_seconds"), \
        window.format("last_successful_backup_timestamp_seconds")
    return [
        row(20, "Databases: WAL archive and base backups (CloudNativePG)", y),
        stat(21, "Databases", "CloudNativePG Clusters in the selected namespaces.", grid(0, y + 1, 6, 4),
             f"count({clusters})", [("blue", None)]),
        stat(22, "Archive failing", "Databases whose ContinuousArchiving condition is False: their WAL does not "
             "reach the archive (MainBusCustomerDatabaseArchiveFailing after 30 minutes).", grid(6, y + 1, 6, 4),
             f"count({archiving} == 0)", [("green", None), ("red", 1)]),
        stat(23, "Base backup over 26 h old", "Databases whose newest completed base backup is over 26 hours "
             "old (MainBusCustomerDatabaseBackupTooOld also counts those with none).", grid(12, y + 1, 6, 4),
             f"count((time() - {LAST_DB_BACKUP}) > {TOO_OLD} and on (namespace, cluster) {clusters})",
             [("green", None), ("red", 1)]),
        stat(24, "Failed base backups", "CloudNativePG Backups in phase failed in the selected namespaces.",
             grid(18, y + 1, 6, 4), f'count(kube_cnpg_backup_created_timestamp_seconds{{{NS}, phase="failed"}})',
             [("green", None), ("red", 1)]),
        table(25, "Databases", "One row per database: its instances, its WAL archive (ContinuousArchiving), "
              "its newest completed base backup and its age.", grid(0, y + 5, 24, 7),
              [clusters, archiving, f"{LAST_DB_BACKUP} * 1000", f"time() - {LAST_DB_BACKUP}"],
              ["namespace", "cluster", "Value #A", "Value #B", "Value #C", "Value #D"],
              {"namespace": "Namespace", "cluster": "Database", "Value #A": "Instances",
               "Value #B": "WAL archive", "Value #C": "Last base backup", "Value #D": "Age"},
              [("WAL archive", bool_cell("archiving", "failing")), ("Last base backup", date_cell()),
               ("Age", age_cell())], sort="Age"),
        table(26, "Recovery windows", "One row per server (a database's serverName) archiving into an "
              "ObjectStore: the oldest point it can be recovered to and its newest successful base backup, as "
              "Barman Cloud reports them. Recovery reaches any time from the first point to the newest "
              "archived WAL.", grid(0, y + 12, 24, 6),
              [f"{first} * 1000", f"{last} * 1000"],
              ["namespace", "objectstore", "server", "Value #A", "Value #B"],
              {"namespace": "Namespace", "objectstore": "ObjectStore", "server": "Server",
               "Value #A": "Recoverable from", "Value #B": "Last successful base backup"},
              [("Recoverable from", date_cell()), ("Last successful base backup", date_cell())]),
        table(27, "Failed base backups", "CloudNativePG Backups in phase failed, with when they were made. The "
              "customer may delete them after looking (kubectl describe backup).", grid(0, y + 18, 24, 6),
              [f'max by (namespace, cluster, backup, method) (kube_cnpg_backup_created_timestamp_seconds{{{NS}, '
               f'phase="failed"}}) * 1000'],
              ["namespace", "cluster", "backup", "method", "Value"],
              {"namespace": "Namespace", "cluster": "Database", "backup": "Backup", "method": "Method",
               "Value": "Created"}, [("Created", date_cell())]),
    ]


def snapshots(y):
    """The VolumeSnapshots of the selected namespaces: ready or failing, their sizes."""
    labels = "namespace, volumesnapshot, pvc, class"
    failing = (f"max by ({labels}) (kube_volumesnapshot_error_timestamp_seconds{{{NS}}}) > 0 unless on "
               f"(namespace, volumesnapshot) max by (namespace, volumesnapshot) "
               f"(kube_volumesnapshot_ready{{{NS}}}) == 1")
    return [
        row(30, "VolumeSnapshots", y),
        stat(31, "Snapshots", "VolumeSnapshots in the selected namespaces (the quota counts them per namespace).",
             grid(0, y + 1, 6, 4), f"count(kube_volumesnapshot_created_timestamp_seconds{{{NS}}})",
             [("blue", None)]),
        stat(32, "Ready", "Snapshots a claim can be restored from.", grid(6, y + 1, 6, 4),
             f"count(kube_volumesnapshot_ready{{{NS}}} == 1)", [("green", None)]),
        stat(33, "Failing", "Snapshots with an error that are not ready (MainBusCustomerVolumeSnapshotFailing "
             "after 30 minutes).", grid(12, y + 1, 6, 4), f"count({failing})", [("green", None), ("red", 1)]),
        stat(34, "Total size", "What claims restored from all of them would need (status.restoreSize).",
             grid(18, y + 1, 6, 4), f"sum(kube_volumesnapshot_restore_size_bytes{{{NS}}})", [("blue", None)],
             unit="bytes"),
        table(35, "Snapshots", "One row per VolumeSnapshot: its claim and class, ready or not, its size, when it "
              "was taken, and when it last failed.", grid(0, y + 5, 24, 8),
              [f"max by ({labels}) (kube_volumesnapshot_ready{{{NS}}})",
               f"max by ({labels}) (kube_volumesnapshot_restore_size_bytes{{{NS}}})",
               f"max by ({labels}) (kube_volumesnapshot_created_timestamp_seconds{{{NS}}}) * 1000",
               f"max by ({labels}) (kube_volumesnapshot_error_timestamp_seconds{{{NS}}} > 0) * 1000"],
              ["namespace", "volumesnapshot", "pvc", "class", "Value #A", "Value #B", "Value #C", "Value #D"],
              {"namespace": "Namespace", "volumesnapshot": "VolumeSnapshot", "pvc": "Claim", "class": "Class",
               "Value #A": "Ready", "Value #B": "Size", "Value #C": "Taken", "Value #D": "Last error"},
              [("Ready", bool_cell("ready", "not ready")), ("Size", [{"id": "unit", "value": "bytes"}]),
               ("Taken", date_cell()), ("Last error", date_cell())], sort="Taken"),
    ]


def namespace_var():
    query = 'label_values(kube_namespace_status_phase{namespace=~"c-.+"},namespace)'
    return {"name": "namespace", "label": "Namespace", "description": "The customer namespaces (c-*).",
            "type": "query", "datasource": dict(PROM), "definition": query,
            "query": {"query": query, "refId": "PrometheusVariableQueryEditor-VariableQuery", "qryType": 1},
            "regex": "/^c-.+$/", "refresh": 2, "sort": 1, "multi": True, "includeAll": True, "allValue": "c-.+",
            "current": {"text": "All", "value": "$__all"}}


def panels():
    out = [howto()]
    out += volumes(4)
    out += databases(4 + 21)
    out += snapshots(4 + 21 + 25)
    return out


def build():
    return {
        "title": "Customer backups",
        "uid": "mainbus-customer-backups",
        "description": "What protects the data of the customer namespaces (ADR-0045): the volumes' nightly "
                       "backups, the databases' WAL archive and base backups, the VolumeSnapshots. Written for "
                       "MainBus (scripts/dashboard-customer-backups.py).",
        "tags": ["mainbus", "customers", "backups"],
        "editable": False,
        "schemaVersion": 41,
        "graphTooltip": 1,
        "time": {"from": "now-1h", "to": "now"},
        "refresh": "1m",
        "timezone": "utc",
        "templating": {"list": [namespace_var()]},
        "annotations": {"list": [{"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                                  "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
                                  "name": "Annotations & Alerts", "type": "dashboard"}]},
        "links": [{"type": "dashboards", "tags": ["mainbus"], "asDropdown": True, "title": "MainBus",
                   "includeVars": False, "keepTime": True, "icon": "external link", "targetBlank": False}],
        "panels": panels(),
    }


def render():
    return json.dumps(build(), indent=1, ensure_ascii=False) + "\n"


def main():
    OUT.write_text(render())
    print(f"{OUT.relative_to(ROOT)}: {OUT.stat().st_size} bytes")


if __name__ == "__main__":
    main()
