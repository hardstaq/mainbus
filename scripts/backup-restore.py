"""Manifests for restoring from the backup store
(https://docs.hardstaq.com/mainbus/backups.html#restore). Prints them; applying
them is the documented sequence's.

    backup-restore.py db --from platform-<old id> --cluster-id <new id>
                         --flux-values <file> [--target-time 2026-11-03T10:15:00Z]
        the platform Cluster as in Git, bootstrapped from the old cluster's
        archive and archiving under its own name; apply it with
        kubectl apply --server-side --field-manager=kustomize-controller, so
        that Flux, once resumed, drops the recovery stanza again

    backup-restore.py backups < backups.json
        the newest completed Longhorn backup of each claim, from
        kubectl -n longhorn-system get backups.longhorn.io -o json

    backup-restore.py volume --pvc <namespace>/<name> --url <backup URL>
                                  --size <bytes> [--replicas N] [--helm-release R]
        a Longhorn Volume restored from the backup, its PV and the claim
        bound to it, under the claim's name (the Volume and the PV are
        <namespace>-<claim>-restored), on the class longhorn and in
        the backup group (only longhorn's volumes are backed up); apply it with
        kubectl apply --server-side --field-manager=mainbus-restore, so that
        Flux does not take over spec.volumeName and drop it

    backup-restore.py drill-pitr --from platform-<id> --target-time <RFC 3339>
                                 --flux-values <file> [--name drill-pitr]
        the release drill's recovered copy
        (https://docs.hardstaq.com/mainbus/drills.html#pitr-the-platform-database-to-a-point-in-time): a
        separate one-instance Cluster beside platform, recovered from this
        cluster's archive to the target time, that never archives (no
        plugins), with the drill's label; never named platform

The platform Cluster's sizes are the environment's Flux variables
(db_volume, db_memory, ...): --flux-values is the ConfigMap Flux
substitutes them from, as JSON or YAML, - for stdin:
    kubectl -n flux-system get configmap mainbus-environment -o json

Reads only the repository, the values given and stdin; talks to no cluster.
"""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
# The Flux substitution every tool here shares (scripts/flux_subst.py): run
# as python3 -I (the PITR drill), so its directory is not on the path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import flux_subst  # noqa: E402
PLUGIN = "barman-cloud.cloudnative-pg.io"
OBJECT_STORE = "backup"
SERVER_NAME = re.compile(r"^platform-[0-9a-f]{8}$")
CLUSTER_ID = re.compile(r"^[0-9a-f]{8}$")
RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})$")
BACKUP_URL = re.compile(r"^s3://[^/]+/\?backup=[^&]+&volume=[^&]+$")
# Volumes in the backup group (platform/longhorn/backup): the
# class longhorn's, which puts new volumes in it; a restored volume is bound
# statically, never made by the class, so it carries the group itself.
STORAGE_CLASS = "longhorn"
BACKUP_LABELS = {"recurring-job.longhorn.io/source": "enabled",
                 "recurring-job-group.longhorn.io/backup": "enabled"}


def fail(msg):
    sys.exit(f"backup-restore: {msg}")


def left_over(text):
    names = sorted({name for name, op, _, _ in flux_subst.refs(text) if not op})
    fail(f"a Flux variable is left in the Cluster ({', '.join(names)}): the ConfigMap given lacks it (mainbus up "
         "refreshes it), or platform/db changed and this script must follow")


def cluster_yaml(source):
    """platform/db/cluster.yaml as Flux applies it: each ${key} replaced by
    the ConfigMap's value (source, a path or - for stdin), each
    ${key:=default} by its value or else its default (the sizing variables,
    ADR-0044), as scripts/flux_subst.py does. Unknown keys stay, and the
    caller's check names them."""
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text()
        values = ((yaml.safe_load(text) or {}).get("data")) or {}
    except (OSError, yaml.YAMLError, AttributeError) as e:
        fail(f"--flux-values is the ConfigMap mainbus-environment as JSON or YAML: {e}")
    if not isinstance(values, dict) or not values:
        fail("--flux-values has no data: pass the ConfigMap mainbus-environment "
             "(kubectl -n flux-system get configmap mainbus-environment -o json)")
    raw = (ROOT / "platform/db/cluster.yaml").read_text()
    try:
        return yaml.safe_load(flux_subst.substitute(raw, {str(k): str(v) for k, v in values.items()},
                                                    strict=False, keep_unknown=True))
    except flux_subst.SubstError as e:
        fail(f"platform/db/cluster.yaml: {e}")


def db(args):
    if not CLUSTER_ID.match(args.cluster_id):
        fail(f"the cluster id is eight hex characters (backup_cluster_id), not {args.cluster_id!r}")
    if not SERVER_NAME.match(args.source):
        fail(f"the server name to restore from is platform-<eight hex characters>, not {args.source!r}")
    own = f"platform-{args.cluster_id}"
    if args.source == own:
        fail(f"{own} is this cluster's own archive: restore from the one before it")
    if args.target_time and not RFC3339.match(args.target_time):
        fail(f"the target time is RFC 3339 (2026-11-03T10:15:00Z), not {args.target_time!r}")
    cluster = cluster_yaml(args.flux_values)
    archive = yaml.safe_load((ROOT / "platform/db/backup/cluster-archive.yaml").read_text())
    plugins = archive["spec"]["plugins"]
    for p in plugins:
        p["parameters"]["serverName"] = p["parameters"]["serverName"].replace("${backup_cluster_id}",
                                                                              args.cluster_id)
    recovery = {"source": "origin"}
    if args.target_time:
        recovery["recoveryTarget"] = {"targetTime": args.target_time}
    spec = dict(cluster["spec"])
    spec["bootstrap"] = {"recovery": recovery}
    spec["externalClusters"] = [{"name": "origin", "plugin": {
        "name": PLUGIN, "parameters": {"barmanObjectName": OBJECT_STORE, "serverName": args.source}}}]
    spec["plugins"] = plugins
    cluster["spec"] = spec
    text = yaml.safe_dump(cluster, sort_keys=False)
    if "${" in text:
        left_over(text)
    sys.stdout.write("---\n" + text)


# The release drill's recovered copy
# (https://docs.hardstaq.com/mainbus/drills.html): never the live
# cluster, never archiving, so it writes nothing into any archive.
DRILL_NAME = re.compile(r"^drill-[a-z0-9]([-a-z0-9]{0,30}[a-z0-9])?$")
DRILL_LABEL = "mainbus.hardstaq.com/drill"
# What the copy takes from Git's cluster.yaml: how PostgreSQL runs and
# where its data lives; nothing about roles, instances or placement.
DRILL_KEEP = ("imageName", "postgresql", "resources", "storage", "walStorage", "enableSuperuserAccess",
              "smartShutdownTimeout")


def drill_pitr(args):
    if not SERVER_NAME.match(args.source):
        fail(f"the server name to recover from is platform-<eight hex characters>, not {args.source!r}")
    if not DRILL_NAME.match(args.name):
        fail(f"the drill's cluster is named drill-<name>, never the live cluster's, not {args.name!r}")
    if not RFC3339.match(args.target_time):
        fail(f"the target time is RFC 3339 (2026-11-03T10:15:00Z), not {args.target_time!r}")
    cluster = cluster_yaml(args.flux_values)
    git = cluster["spec"]
    spec = {"description": f"Release drill: point in time recovery of {cluster['metadata']['name']} "
                           f"(https://docs.hardstaq.com/mainbus/drills.html)",
            "instances": 1}
    spec.update({k: git[k] for k in DRILL_KEEP if k in git})
    spec["bootstrap"] = {"recovery": {"source": "origin", "recoveryTarget": {"targetTime": args.target_time}}}
    spec["externalClusters"] = [{"name": "origin", "plugin": {
        "name": PLUGIN, "parameters": {"barmanObjectName": OBJECT_STORE, "serverName": args.source}}}]
    out = {"apiVersion": cluster["apiVersion"], "kind": "Cluster",
           "metadata": {"name": args.name, "namespace": cluster["metadata"]["namespace"],
                        "labels": {DRILL_LABEL: "pitr"}},
           "spec": spec}
    text = yaml.safe_dump(out, sort_keys=False)
    if "${" in text:
        left_over(text)
    sys.stdout.write("---\n" + text)


def backups(_args):
    latest, unlabelled = {}, []
    for b in json.load(sys.stdin).get("items", []):
        st = b.get("status") or {}
        if st.get("state") != "Completed":
            continue
        try:
            k8s = json.loads((st.get("labels") or {}).get("KubernetesStatus") or "{}")
        except ValueError:
            k8s = {}
        if not k8s.get("pvcName") or not k8s.get("namespace"):
            # Longhorn's API, UI and RecurringJobs label each backup with its
            # claim; a Backup applied straight from the CRD has none, and once
            # the cluster is gone nothing else links it to a claim.
            if st.get("url"):
                unlabelled.append((b["metadata"]["name"], st.get("backupCreatedAt", ""), st.get("url", "")))
            continue
        claim = f"{k8s['namespace']}/{k8s['pvcName']}"
        if claim not in latest or st.get("backupCreatedAt", "") > latest[claim][1]:
            latest[claim] = (b["metadata"]["name"], st.get("backupCreatedAt", ""), st.get("volumeSize", ""),
                             st.get("url", ""))
    print("CLAIM BACKUP CREATED SIZE URL")
    for claim in sorted(latest):
        print(claim, *latest[claim])
    for name, created, url in sorted(unlabelled, key=lambda u: u[1]):
        print(f"backup-restore: {name} ({created}, {url}) is completed but has no KubernetesStatus label, "
              "so no claim: made from the CRD without it "
              "(https://docs.hardstaq.com/mainbus/backups.html#before-the-cycle)",
              file=sys.stderr)


def restored_name(ns, name):
    """The restored Longhorn Volume's and PV's name: <namespace>-<claim>-restored.
    Both are cluster wide (the Volume in longhorn-system), and every customer's
    application brings the same claim names, so the namespace is part of it.
    At most 40 characters: Longhorn 1.12 renames a Volume with a longer name
    on admission (its own hash), so the object's name no longer matches the
    key it is stored under and its controller never finds it (mainbus-vaultwarden-vaultwarden-data-restored, 45
    characters, never started its restore). A longer one is cut and ends in
    a hash of namespace and claim, so it stays unique."""
    full = f"{ns}-{name}-restored"
    if len(full) <= 40:
        return full
    digest = hashlib.sha256(f"{ns}/{name}".encode()).hexdigest()[:8]
    return f"{full[:31].rstrip('-')}-{digest}"


def volume(args):
    if "/" not in args.pvc or args.pvc.count("/") != 1:
        fail(f"--pvc is namespace/name, not {args.pvc!r}")
    if not BACKUP_URL.match(args.url):
        fail(f"--url is a Longhorn backup URL (status.url of the Backup), not {args.url!r}")
    if not args.size.isdigit():
        fail(f"--size is the backup's volume size in bytes (status.volumeSize), not {args.size!r}")
    ns, name = args.pvc.split("/")
    vol = restored_name(ns, name)
    out = [{
        "apiVersion": "longhorn.io/v1beta2", "kind": "Volume",
        "metadata": {"name": vol, "namespace": "longhorn-system", "labels": dict(BACKUP_LABELS)},
        "spec": {"fromBackup": args.url, "size": args.size, "numberOfReplicas": args.replicas,
                 "frontend": "blockdev", "accessMode": "rwo", "dataEngine": "v1",
                 "backupTargetName": "default"},
    }, {
        "apiVersion": "v1", "kind": "PersistentVolume",
        "metadata": {"name": vol},
        "spec": {"capacity": {"storage": args.size}, "accessModes": ["ReadWriteOnce"],
                 "persistentVolumeReclaimPolicy": "Retain", "storageClassName": STORAGE_CLASS,
                 "volumeMode": "Filesystem", "claimRef": {"namespace": ns, "name": name},
                 "csi": {"driver": "driver.longhorn.io", "volumeHandle": vol, "fsType": "ext4",
                         "volumeAttributes": {"numberOfReplicas": str(args.replicas),
                                              "staleReplicaTimeout": "30"}}},
    }]
    labels = dict(BACKUP_LABELS)
    if args.helm_release:
        labels["app.kubernetes.io/managed-by"] = "Helm"
        annotations = {"meta.helm.sh/release-name": args.helm_release, "meta.helm.sh/release-namespace": ns,
                       "helm.sh/resource-policy": "keep"}
    else:
        annotations = {"kustomize.toolkit.fluxcd.io/prune": "disabled"}
    out.append({
        "apiVersion": "v1", "kind": "PersistentVolumeClaim",
        "metadata": {"name": name, "namespace": ns, "labels": labels, "annotations": annotations},
        "spec": {"storageClassName": STORAGE_CLASS, "volumeName": vol, "accessModes": ["ReadWriteOnce"],
                 "resources": {"requests": {"storage": args.size}}},
    })
    sys.stdout.write("".join("---\n" + yaml.safe_dump(d, sort_keys=False) for d in out))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("db")
    r.add_argument("--from", dest="source", required=True)
    r.add_argument("--cluster-id", required=True)
    r.add_argument("--target-time")
    r.add_argument("--flux-values", required=True)
    r.set_defaults(func=db)
    d = sub.add_parser("drill-pitr")
    d.add_argument("--from", dest="source", required=True)
    d.add_argument("--target-time", required=True)
    d.add_argument("--name", default="drill-pitr")
    d.add_argument("--flux-values", required=True)
    d.set_defaults(func=drill_pitr)
    sub.add_parser("backups").set_defaults(func=backups)
    v = sub.add_parser("volume")
    v.add_argument("--pvc", required=True)
    v.add_argument("--url", required=True)
    v.add_argument("--size", required=True)
    v.add_argument("--replicas", type=int, default=2)
    v.add_argument("--helm-release")
    v.set_defaults(func=volume)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
