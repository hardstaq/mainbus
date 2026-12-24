"""Offline checks of scripts/backup-restore.py, the manifests the
restore procedure applies (https://docs.hardstaq.com/mainbus/backups.html#restore).
Run by mainbus test; needs no cluster.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str((ROOT / "scripts/flux_subst.py").parent))
import flux_subst  # noqa: E402
SCRIPT = ROOT / "scripts/backup-restore.py"
FAILED = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILED.append(msg)


# The ConfigMap flux-system/mainbus-environment as kubectl prints it, with
# the platform database's sizes the lab's environment.yml gives (and one key
# the Cluster does not read). The Cluster's ${...} are Flux variables.
FLUX_VALUES = {"data": {"db_volume": "5Gi", "db_wal_volume": "2Gi", "db_memory": "1Gi",
                        "db_shared_buffers": "256MB", "db_effective_cache_size": "512MB",
                        "mainbus_domain": "example.test"}}


def run(*args, stdin="", values=True):
    """The script; db and drill-pitr get the ConfigMap on stdin unless
    values is False."""
    if values and args and args[0] in ("db", "drill-pitr"):
        args, stdin = (*args, "--flux-values", "-"), json.dumps(FLUX_VALUES)
    r = subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin, capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


def substituted(text):
    """text as Flux substitutes it with FLUX_VALUES (scripts/flux_subst.py:
    a ${sizing_...:=default} without a key is its default)."""
    return flux_subst.substitute(text, FLUX_VALUES["data"], strict=False, keep_unknown=True)


# >>> the platform database: the platform Cluster, bootstrapped from the archive >>>
rc, out, err = run("db", "--from", "platform-0a1b2c3d", "--cluster-id", "9f8e7d6c")
docs = [d for d in yaml.safe_load_all(out) if d] if rc == 0 else []
check(rc == 0 and len(docs) == 1 and docs[0]["kind"] == "Cluster", f"db prints one Cluster {err.strip()}")
c = docs[0] if docs else {"metadata": {}, "spec": {}}
git_text = (ROOT / "platform/db/cluster.yaml").read_text()
git = yaml.safe_load(substituted(git_text))
_git_refs = flux_subst.refs(git_text)
check(sorted({name for name, op, _, _ in _git_refs if not op})
      == sorted(k for k in FLUX_VALUES["data"] if k.startswith("db_"))
      and all(name.startswith("sizing_db_") and op == ":=" for name, op, _, _ in _git_refs if op),
      "the Cluster's sizes are the Flux variables db_volume, db_wal_volume, db_memory, db_shared_buffers and "
      "db_effective_cache_size, and sizing_db_* variables with their defaults (ADR-0044)")
s = c["spec"]
check((c["metadata"].get("name"), c["metadata"].get("namespace")) == ("platform", "mainbus-db"),
      "it is mainbus-db/platform, the Cluster in Git")
check(s.get("bootstrap") == {"recovery": {"source": "origin"}},
      f"it bootstraps from the archive, not initdb ({s.get('bootstrap')})")
check(s.get("externalClusters") == [{"name": "origin", "plugin": {
    "name": "barman-cloud.cloudnative-pg.io",
    "parameters": {"barmanObjectName": "backup", "serverName": "platform-0a1b2c3d"}}}],
    "it reads the old cluster's archive through the ObjectStore backup")
check(s.get("plugins") == [{"name": "barman-cloud.cloudnative-pg.io", "isWALArchiver": True,
                            "parameters": {"barmanObjectName": "backup", "serverName": "platform-9f8e7d6c"}}],
      "it archives under the new cluster's own name, as Git does")
same = {k: v for k, v in git["spec"].items() if k not in ("bootstrap",)}
check(all(s.get(k) == v for k, v in same.items()),
      "everything else is Git's cluster.yaml, the environment's sizes substituted (image, sizes, roles, affinity)")
check(s.get("storage", {}).get("size") == "5Gi" and s.get("walStorage", {}).get("size") == "2Gi"
      and s.get("resources", {}).get("limits", {}).get("memory") == "1Gi"
      and s.get("postgresql", {}).get("parameters", {}).get("shared_buffers") == "256MB",
      "the sizes are the ConfigMap's values")
check("${" not in out, "no Flux variable is left in the manifest")
check(c["metadata"].get("annotations", {}).get("kustomize.toolkit.fluxcd.io/prune") == "disabled",
      "Flux still never prunes it")

rc, out, _ = run("db", "--from", "platform-0a1b2c3d", "--cluster-id", "9f8e7d6c",
                 "--target-time", "2026-11-03T10:15:00Z")
s = (yaml.safe_load(out) or {}).get("spec", {}) if rc == 0 else {}
check(s.get("bootstrap", {}).get("recovery", {}).get("recoveryTarget") == {"targetTime": "2026-11-03T10:15:00Z"},
      "--target-time recovers to a point in time")

rc, _, err = run("db", "--from", "platform-9f8e7d6c", "--cluster-id", "9f8e7d6c")
check(rc != 0 and "own archive" in err, "it refuses to restore from the archive it would write into")
rc, _, err = run("db", "--from", "platform-0a1b2c3d", "--cluster-id", "not-an-id")
check(rc != 0 and "cluster id" in err, "it refuses a cluster id that is not eight hex characters")
rc, _, err = run("db", "--from", "../etc", "--cluster-id", "9f8e7d6c")
check(rc != 0 and "server name" in err, "it refuses a server name that is not platform-<id>")
rc, _, err = run("db", "--from", "platform-0a1b2c3d", "--cluster-id", "9f8e7d6c", "--target-time", "yesterday")
check(rc != 0 and "target time" in err, "it refuses a target time that is not RFC 3339")
rc, _, err = run("db", "--from", "platform-0a1b2c3d", "--cluster-id", "9f8e7d6c", values=False)
check(rc != 0 and "--flux-values" in err, "it needs the ConfigMap the sizes come from")
rc, _, err = run("db", "--from", "platform-0a1b2c3d", "--cluster-id", "9f8e7d6c", "--flux-values", "-",
                 stdin=json.dumps({"data": {k: v for k, v in FLUX_VALUES["data"].items() if k != "db_memory"}}),
                 values=False)
check(rc != 0 and "left in the Cluster (db_memory)" in err and "mainbus up" in err,
      f"a ConfigMap without one of the sizes is refused, naming it ({err.strip()})")
rc, _, err = run("db", "--from", "platform-0a1b2c3d", "--cluster-id", "9f8e7d6c", "--flux-values", "-",
                 stdin="{}", values=False)
check(rc != 0 and "no data" in err, "an empty ConfigMap is refused")
# <<< the platform database <<<


# >>> The release drill's recovered copy
# (https://docs.hardstaq.com/mainbus/drills.html#pitr-the-platform-database-to-a-point-in-time)
# >>>
rc, out, err = run("drill-pitr", "--from", "platform-0a1b2c3d", "--target-time", "2026-11-06T10:15:02.123456Z")
docs = [d for d in yaml.safe_load_all(out) if d] if rc == 0 else []
check(rc == 0 and len(docs) == 1 and docs[0]["kind"] == "Cluster", f"drill-pitr prints one Cluster {err.strip()}")
d = docs[0] if docs else {"metadata": {}, "spec": {}}
s = d["spec"]
check((d["metadata"].get("name"), d["metadata"].get("namespace")) == ("drill-pitr", "mainbus-db")
      and d["metadata"].get("labels") == {"mainbus.hardstaq.com/drill": "pitr"},
      "it is mainbus-db/drill-pitr beside the live cluster, with the drill's label")
check(s.get("bootstrap") == {"recovery": {"source": "origin",
                                          "recoveryTarget": {"targetTime": "2026-11-06T10:15:02.123456Z"}}},
      f"it recovers to the target time ({s.get('bootstrap')})")
check(s.get("externalClusters") == [{"name": "origin", "plugin": {
    "name": "barman-cloud.cloudnative-pg.io",
    "parameters": {"barmanObjectName": "backup", "serverName": "platform-0a1b2c3d"}}}],
    "it reads the live cluster's archive through the ObjectStore backup")
check("plugins" not in s and "backup" not in s,
      "it never archives: no plugins, no backup section, so it writes into no archive")
check(s.get("instances") == 1 and "managed" not in s and "affinity" not in s,
      "one instance, no managed roles (it touches no role password), no placement")
check(all(s.get(k) == git["spec"][k] for k in ("imageName", "postgresql", "resources", "storage", "walStorage")),
      "image, settings, sizes and classes are Git's cluster.yaml")
check(s.get("enableSuperuserAccess") is False, "no network superuser on the copy either")
check("${" not in out, "no Flux variable is left in the drill's manifest")
rc, _, err = run("drill-pitr", "--from", "platform-0a1b2c3d", "--target-time", "2026-11-06T10:15:02Z", "--name", "platform")
check(rc != 0 and "never the live cluster" in err, "drill-pitr refuses to be named platform")
rc, _, err = run("drill-pitr", "--from", "platform-0a1b2c3d", "--target-time", "now")
check(rc != 0 and "target time" in err, "drill-pitr refuses a target time that is not RFC 3339")
rc, _, err = run("drill-pitr", "--from", "platform", "--target-time", "2026-11-06T10:15:02Z")
check(rc != 0 and "server name" in err, "drill-pitr refuses a server name that is not platform-<id>")
rc, _, _ = run("drill-pitr", "--from", "platform-0a1b2c3d")
check(rc != 0, "drill-pitr needs a target time: recovering to the end of the archive proves no PITR")
# <<< The release drill's recovered copy <<<


# >>> Longhorn: the latest backup of each claim >>>
def backup(name, pvc, ns, created, state="Completed", url=None):
    return {"metadata": {"name": name}, "status": {
        "state": state, "backupCreatedAt": created, "volumeSize": "10737418240",
        "url": url or f"s3://longhorn@us-east-1/?backup={name}&volume=pvc-x",
        "labels": {"KubernetesStatus": json.dumps({"namespace": ns, "pvcName": pvc, "pvName": "pvc-x"})}}}


listing = {"items": [
    backup("backup-a", "forgejo-data", "mainbus-forgejo", "2026-11-01T02:00:05Z"),
    backup("backup-b", "forgejo-data", "mainbus-forgejo", "2026-11-03T02:00:04Z"),
    backup("backup-c", "forgejo-data", "mainbus-forgejo", "2026-11-03T05:00:00Z", state="InProgress"),
    backup("backup-d", "vaultwarden-data", "mainbus-vaultwarden", "2026-11-02T02:00:03Z"),
    {"metadata": {"name": "backup-e"}, "status": {"state": "Completed", "labels": {}}},
]}
rc, out, err = run("backups", stdin=json.dumps(listing))
lines = [line.split() for line in out.splitlines()[1:]]
check(rc == 0 and [x[0] for x in lines] == ["mainbus-forgejo/forgejo-data", "mainbus-vaultwarden/vaultwarden-data"],
      f"backups lists each claim once {out.strip()} {err.strip()}")
check(rc == 0 and lines[0][1] == "backup-b" and lines[1][1] == "backup-d",
      "the newest completed backup of each, never one in progress")
check(rc == 0 and lines[0][4].startswith("s3://longhorn@us-east-1/?backup=backup-b"),
      "with the URL a restored volume is made from")
# A completed backup without Longhorn's KubernetesStatus label (a Backup
# made straight from the CRD, not by a RecurringJob, the UI or the API) has
# no claim: never dropped in silence, named on stderr with its URL.
unlabelled = {"items": listing["items"] + [{"metadata": {"name": "backup-f"}, "status": {
    "state": "Completed", "backupCreatedAt": "2026-11-23T14:30:48Z", "volumeSize": "10737418240",
    "url": "s3://longhorn@us-east-1/?backup=backup-f&volume=pvc-y", "labels": {"longhorn.io/volume-access-mode": "rwo"}}}]}
rc, out, err = run("backups", stdin=json.dumps(unlabelled))
check(rc == 0 and "backup-f" not in out and "backup-f" in err and "volume=pvc-y" in err
      and "KubernetesStatus" in err and "backup-e" not in err,
      f"a completed backup without the claim's label is named on stderr, not dropped ({err.strip()})")
# <<< Longhorn <<<


# >>> Longhorn: a volume, its PV and its claim, from a backup >>>
url = "s3://longhorn@us-east-1/?backup=backup-b&volume=pvc-x"
rc, out, err = run("volume", "--pvc", "mainbus-forgejo/forgejo-data", "--url", url, "--size", "10737418240",
                   "--replicas", "2", "--helm-release", "forgejo")
docs = {d["kind"]: d for d in yaml.safe_load_all(out) if d} if rc == 0 else {}
check(rc == 0 and sorted(docs) == ["PersistentVolume", "PersistentVolumeClaim", "Volume"],
      f"volume prints a Longhorn Volume, a PV and a PVC {err.strip()}")
v, pv, pvc = docs.get("Volume", {}), docs.get("PersistentVolume", {}), docs.get("PersistentVolumeClaim", {})
vname = v.get("metadata", {}).get("name")
check(v.get("apiVersion") == "longhorn.io/v1beta2" and v.get("metadata", {}).get("namespace") == "longhorn-system"
      and v.get("spec", {}).get("fromBackup") == url and v["spec"].get("size") == "10737418240"
      and v["spec"].get("numberOfReplicas") == 2 and v["spec"].get("frontend") == "blockdev",
      "the Volume is restored from the backup's URL, at its size, with the replica count")
check(pv.get("spec", {}).get("csi", {}).get("driver") == "driver.longhorn.io"
      and pv["spec"]["csi"].get("volumeHandle") == vname
      and pv["spec"].get("claimRef", {}).get("name") == "forgejo-data"
      and pv["spec"]["claimRef"].get("namespace") == "mainbus-forgejo"
      and pv["spec"].get("storageClassName") == "longhorn"
      and pv["spec"].get("persistentVolumeReclaimPolicy") == "Retain",
      "the PV is the Longhorn volume, kept on release, reserved for the claim")
labels = pvc.get("metadata", {}).get("labels", {})
check(pvc.get("spec", {}).get("volumeName") == pv.get("metadata", {}).get("name")
      and pvc["spec"].get("storageClassName") == "longhorn"
      and pvc["spec"].get("resources", {}).get("requests", {}).get("storage") == "10737418240"
      and labels.get("recurring-job.longhorn.io/source") == "enabled"
      and labels.get("recurring-job-group.longhorn.io/backup") == "enabled",
      "the claim binds to it and stays in the backup group")
ann = pvc.get("metadata", {}).get("annotations", {})
check(labels.get("app.kubernetes.io/managed-by") == "Helm"
      and ann.get("meta.helm.sh/release-name") == "forgejo"
      and ann.get("meta.helm.sh/release-namespace") == "mainbus-forgejo"
      and ann.get("helm.sh/resource-policy") == "keep",
      "a chart's claim keeps the chart's ownership, so the next upgrade adopts it")
rc, out, _ = run("volume", "--pvc", "mainbus-vaultwarden/vaultwarden-data", "--url", url, "--size", "1073741824")
pvc = next((d for d in yaml.safe_load_all(out) if d and d["kind"] == "PersistentVolumeClaim"), {})
check(rc == 0 and "meta.helm.sh/release-name" not in pvc.get("metadata", {}).get("annotations", {})
      and pvc["metadata"]["annotations"].get("kustomize.toolkit.fluxcd.io/prune") == "disabled",
      "a plain manifest's claim has no Helm ownership and is never pruned")
rc, out, _ = run("volume", "--pvc", "c-acme/data", "--url", url, "--size", "1073741824")
classes = {d["kind"]: d["spec"].get("storageClassName") for d in yaml.safe_load_all(out) if d and d["kind"] != "Volume"}
check(rc == 0 and classes == {"PersistentVolume": "longhorn", "PersistentVolumeClaim": "longhorn"},
      "a customer's claim comes back on the backed up default class longhorn")
rc, _, err = run("volume", "--pvc", "c-acme/data", "--url", url, "--size", "1", "--storage-class", "longhorn-nobackup")
check(rc != 0, "volume takes no other class: only longhorn is backed up, so only longhorn is restored")
# The same claim name in two namespaces (every customer's app brings the
# same claims): two Volumes and two PVs, never one that the second apply
# would take over from the first.
names = {}
for ns in ("c-acme", "c-acme-2"):
    rc, out, _ = run("volume", "--pvc", f"{ns}/data", "--url", url, "--size", "1073741824")
    got = {d["kind"]: d for d in yaml.safe_load_all(out) if d} if rc == 0 else {}
    names[ns] = (got.get("Volume", {}).get("metadata", {}).get("name"),
                 got.get("PersistentVolume", {}).get("metadata", {}).get("name"),
                 got.get("PersistentVolume", {}).get("spec", {}).get("csi", {}).get("volumeHandle"))
check(names["c-acme"][0] and names["c-acme"][0] != names["c-acme-2"][0]
      and names["c-acme"][1] != names["c-acme-2"][1]
      and all(v == pv == h for v, pv, h in names.values()),
      f"the restored Volume and PV are named per namespace and claim ({names})")
check(names["c-acme"][0] == "c-acme-data-restored", "named <namespace>-<claim>-restored")
long_ns, long_claim = "c-" + "n" * 38, "c" * 60
outs = [run("volume", "--pvc", f"{long_ns}/{c}", "--url", url, "--size", "1")[1] for c in (long_claim, long_claim + "x")]
vols = [next(d["metadata"]["name"] for d in yaml.safe_load_all(o) if d and d["kind"] == "Volume") for o in outs]
check(all(len(v) <= 40 and re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", v) for v in vols) and vols[0] != vols[1],
      f"a long name is cut to 40 characters and stays unique and a valid name ({vols})")
rc, _, err = run("volume", "--pvc", "forgejo-data", "--url", url, "--size", "1")
check(rc != 0 and "namespace/name" in err, "volume refuses a claim without its namespace")
rc, _, err = run("volume", "--pvc", "a/b", "--url", "http://elsewhere/x", "--size", "1")
check(rc != 0 and "backup URL" in err, "volume refuses a URL that is not a Longhorn backup")
# <<< Longhorn <<<


# >>> The documented sequence (https://docs.hardstaq.com/mainbus/backups.html#restore) >>>
# The procedure itself, its order and its snippet are the documentation
# repository's to check (scripts/check.py runs the snippet). What the code
# holds of it: the script's own help names the server side apply, and
# backups finds the claims of the Backups the snippet makes (each carries
# its claim as KubernetesStatus, the snippet's own encoding).
check(any("--field-manager=mainbus-restore" in line for line in SCRIPT.read_text().splitlines()),
      "the script's own help names the server side apply under mainbus-restore")
bks = [{"metadata": {"name": f"before-pvc-{i}"}, "spec": {"labels": {
    "longhorn.io/volume-access-mode": "rwo",
    "KubernetesStatus": json.dumps({"namespace": ns, "pvcName": "data", "pvName": f"pvc-{i}"}, separators=(",", ":"))}}}
    for i, ns in ((1, "c-acme"), (2, "mainbus-forgejo"))]
listing2 = {"items": [{"metadata": {"name": b["metadata"]["name"]}, "status": {
    "state": "Completed", "backupCreatedAt": "2026-11-23T14:32:00Z", "volumeSize": "1",
    "url": f"s3://longhorn@us-east-1/?backup={b['metadata']['name']}&volume=v",
    "labels": b["spec"]["labels"]}} for b in bks]}
rc, out, _ = run("backups", stdin=json.dumps(listing2))
check(rc == 0 and "c-acme/data" in out and "mainbus-forgejo/data" in out, "backups finds the claims of those backups")
# <<< The documented sequence <<<

print(f"\n{len(FAILED)} failed" if FAILED else "\nall passed")
sys.exit(1 if FAILED else 0)
