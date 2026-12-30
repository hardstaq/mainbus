"""Offline checks of scripts/mainbus-restore.py, what mainbus restore runs
(https://docs.hardstaq.com/mainbus/backups.html#restore), on a fake kubectl that keeps the cluster in a
JSON file. Run by mainbus test; needs no cluster.
"""

import atexit
import datetime
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "scripts/mainbus-restore.py"
FAILED = []
TMP = Path(tempfile.mkdtemp(prefix="restore-verb-"))


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILED.append(msg)


FAKE = f"""#!{sys.executable}
import datetime, json, os, sys
argv = sys.argv[1:]
stdin = sys.stdin.read() if "-f" in argv else ""
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({{"argv": argv, "stdin": stdin}}) + "\\n")
S = json.load(open(os.environ["FAKE_STATE"]))
O = S["objects"]


def save():
    json.dump(S, open(os.environ["FAKE_STATE"], "w"))


def die(msg, code=1):
    sys.stderr.write(msg + "\\n")
    sys.exit(code)


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_uid():
    S["uids"] = S.get("uids", 0) + 1
    return f"uid-{{S['uids']}}"


KINDS = {{"kustomization": "kustomizations", "kustomizations": "kustomizations", "deploy": "deployment",
         "deployment": "deployment", "configmap": "configmap", "cluster": "cluster", "pvc": "pvc",
         "namespaces": "namespace", "namespace": "namespace", "helmrelease": "helmrelease", "backups.longhorn.io": "lhbackup",
         "backups.postgresql.cnpg.io": "pgbackup", "volumes.longhorn.io": "volume",
         "backuptargets.longhorn.io": "backuptarget", "backupvolumes.longhorn.io": "backupvolume"}}
ns = "default"
if argv[:1] == ["-n"]:
    ns, argv = argv[1], argv[2:]
verb, rest = argv[0], argv[1:]
flags = [a for a in rest if a.startswith("-")]
manager = next((a.split("=", 1)[1] for a in flags if a.startswith("--field-manager=")), None)
words = [a for i, a in enumerate(rest)
         if not a.startswith("-") and (i == 0 or rest[i - 1] not in ("-o", "-p", "--type", "-f", "-l", "-c"))]


def ref(words):
    kind, name = (words[0].split("/", 1) if "/" in words[0] else (words[0], words[1] if len(words) > 1 else None))
    return KINDS[kind], name


def key(kind, name, n=None):
    return f"{{kind}}|{{'' if kind == 'namespace' else (n or ns)}}|{{name}}"


def git_cluster():
    # Cluster platform as Flux applies it from Git: initdb, a fresh database.
    return {{"metadata": {{"name": "platform", "namespace": "mainbus-db", "uid": new_uid(), "creationTimestamp": now()}},
            "spec": {{"bootstrap": {{"initdb": {{"database": "app"}}}}}},
            "status": {{"timelineID": 1, "conditions": [{{"type": "Ready", "status": "True"}},
                                                     {{"type": "ContinuousArchiving", "status": "True"}}]}}}}


def flux():
    # Flux's parent Kustomization re-applies kustomization/db: it takes over a
    # suspend set by a manager whose name starts with kubectl (kubectl patch's
    # own is kubectl-patch) and drops it; db, resumed, makes Cluster platform
    # from Git when there is none.
    k = O.get("kustomizations|flux-system|db")
    if not k:
        return
    owners = k.get("_suspend_owners") or ["kubectl-patch"]
    if k["spec"].get("suspend") and all(m.startswith("kubectl") for m in owners):
        k["spec"]["suspend"] = False
    if not k["spec"].get("suspend") and "cluster|mainbus-db|platform" not in O:
        O["cluster|mainbus-db|platform"] = git_cluster()


if verb == "get":
    kind, name = ref(words)
    if name is None:
        items = [o for k, o in O.items() if k.startswith(kind + "|" + ("" if kind == "namespace" else ns) + "|")]
        print(json.dumps({{"items": items}}))
        sys.exit(0)
    o = O.get(key(kind, name))
    if o is None:
        if "--ignore-not-found" in flags:
            sys.exit(0)
        die(f'Error from server (NotFound): {{kind}} "{{name}}" not found')
    shown = json.loads(json.dumps(o))
    if "--show-managed-fields" in flags and "_suspend_owners" in o:
        # Who owns spec.suspend, as the API server's managedFields say it.
        shown["metadata"]["managedFields"] = [{{"manager": m, "operation": "Update", "fieldsType": "FieldsV1",
                                               "fieldsV1": {{"f:spec": {{"f:suspend": {{}}}}}}}}
                                              for m in o["_suspend_owners"]]
    print(json.dumps(shown))
    st = o.setdefault("status", {{}})
    if kind == "pgbackup" and st.get("phase") == "running":
        st["phase"] = "failed" if S.get("pgbackup_fails") else "completed"
    if kind == "volume" and st.get("restoreRequired") is True and name not in S.get("stuck", []):
        st["restoreRequired"] = False
    if kind == "volume" and st.get("restoreInitiated") is False and name not in S.get("never_start", []):
        st.update(restoreInitiated=True, restoreRequired=True)
    save()
elif verb == "apply":
    import yaml
    for d in yaml.safe_load_all(stdin):
        if not d:
            continue
        kind = {{"Cluster": "cluster", "Volume": "volume", "PersistentVolume": "pv",
                 "PersistentVolumeClaim": "pvc", "ConfigMap": "configmap", "Kustomization": "kustomizations",
                 "HelmRelease": "helmrelease"}}.get(d["kind"])
        if d["kind"] == "Backup":
            kind = "pgbackup" if d["apiVersion"].startswith("postgresql") else "lhbackup"
        m = d["metadata"]
        k = key(kind, m["name"], m.get("namespace", ""))
        if kind in ("kustomizations", "helmrelease"):
            # A server side apply of some fields: merged, and its manager
            # owns them, beside the others that do.
            o = O.get(k) or die(f"{{kind}} {{m['name']}} not found")
            o["spec"].update(d.get("spec") or {{}})
            if "suspend" in (d.get("spec") or {{}}):
                o["_suspend_owners"] = sorted(set(o.get("_suspend_owners") or []) | {{manager or "kubectl"}})
            continue
        was = (O.get(k) or {{}}).get("metadata") or {{}}
        m["uid"] = was.get("uid") or new_uid()
        m["creationTimestamp"] = was.get("creationTimestamp") or now()
        st = d.setdefault("status", {{}})
        if kind == "cluster" and not S.get("never_ready"):
            st["conditions"] = [{{"type": "Ready", "status": "True"}},
                                {{"type": "ContinuousArchiving", "status": "False" if S.get("no_archiving") else "True"}}]
            # A database recovered from an archive ends on a later timeline.
            st["timelineID"] = ((S.get("recovered_timeline") or 2)
                                if "recovery" in (d.get("spec", {{}}).get("bootstrap") or {{}}) else 1)
        if kind == "pgbackup":
            st["phase"] = "running"
        if kind == "volume":
            starts = m["name"] not in S.get("never_start", [])
            st.update(restoreInitiated=starts, restoreRequired=starts)
        if kind == "pvc":
            st["phase"] = "Bound"
        O[k] = d
    save()
elif verb == "patch":
    kind, name = ref(words)
    o = O.get(key(kind, name)) or die(f"{{kind}} {{name}} not found")
    new = json.loads(rest[rest.index("-p") + 1])["spec"]
    # An update owns only the fields it changes: a patch to the value a
    # field has already takes no ownership of it.
    if "suspend" in new and o.get("spec", {{}}).get("suspend") != new["suspend"]:
        o["_suspend_owners"] = [manager or "kubectl-patch"]
    o.setdefault("spec", {{}}).update(new)
    # Resumed, Flux reconciles it: Ready once what it needs is back.
    if kind == "kustomizations" and not o["spec"]["suspend"]:
        o["status"] = {{"conditions": [{{"type": "Ready", "status": "True"}}]}}
    # Flux, resumed, applies Vaultwarden's Deployment with its replicas (Forgejo's
    # HelmRelease has no drift detection: it stays at zero until scaled)
    d = O.get("deployment|mainbus-vaultwarden|vaultwarden")
    if key(kind, name) == "kustomizations|flux-system|vaultwarden" and not o["spec"]["suspend"] and d:
        d["spec"]["replicas"], d["status"]["availableReplicas"] = 1, 1
    save()
elif verb == "delete":
    kind, name = ref(words)
    if kind == "cluster" and S.get("fail_delete_cluster"):
        S["fail_delete_cluster"] -= 1
        save()
        die("Unable to connect to the server: net/http: TLS handshake timeout")
    if "--all" in flags:
        for k in [k for k in O if k.startswith(f"{{kind}}|{{ns}}|")]:
            del O[k]
    elif key(kind, name) in O:
        del O[key(kind, name)]
    elif "--ignore-not-found" not in flags:
        die(f"{{kind}} {{name}} not found")
    save()
elif verb == "scale":
    kind, name = ref(words)
    o = O.get(key(kind, name)) or die(f"{{kind}} {{name}} not found")
    n = int([a for a in flags if a.startswith("--replicas=")][0].split("=")[1])
    o.setdefault("spec", {{}})["replicas"] = n
    o.setdefault("status", {{}})["availableReplicas"] = n
    save()
elif verb == "rollout":
    kind, name = ref(words[1:])
    if key(kind, name) not in O:
        die(f"{{kind}} {{name}} not found")
    if words[0] == "status" and name == "backup-gateway":
        # Between step 1's delete and its apply: Flux reconciles, or
        # something else makes Cluster platform again.
        if S.get("flux"):
            flux()
        if S.get("recreate_cluster") and "cluster|mainbus-db|platform" not in O:
            S["recreate_cluster"] -= 1
            O["cluster|mainbus-db|platform"] = git_cluster()
        save()
elif verb == "exec":
    gw = rest[rest.index("--") + 1:]
    if gw[:2] == ["gateway", "lsf"]:
        print("\\n".join(S["gw"].get(gw[-1], [])))
    elif gw[:2] == ["gateway", "purge"]:
        if S.get("purge_error"):
            die(S["purge_error"], 3)
        top, _, sub = gw[2].removeprefix("gateway:db/").partition("/")
        if top not in [d.rstrip("/") for d in S["gw"]["gateway:db"]]:
            die("ERROR : : error reading source root directory: directory not found\\n"
                "command terminated with exit code 3", 3)
        S["gw"]["gateway:db"] = [d for d in S["gw"]["gateway:db"] if d.rstrip("/") != top]
        save()
    else:
        die("fake kubectl: unknown exec " + " ".join(gw))
else:
    die("fake kubectl: unknown verb " + verb)
"""

FLUX_VALUES = {"db_volume": "5Gi", "db_wal_volume": "2Gi", "db_memory": "1Gi", "db_shared_buffers": "256MB",
               "db_effective_cache_size": "512MB", "mainbus_domain": "example.test"}


def obj(kind, ns, name, **body):
    meta = {"name": name, "namespace": ns, **body.pop("metadata", {})}
    return f"{kind}|{ns}|{name}", {"metadata": meta, **body}


def ready(ok=True):
    return {"conditions": [{"type": "Ready", "status": "True" if ok else "False"}]}


def ago(minutes):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def base_id(minutes):
    """A Barman base backup id, minutes ago."""
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
    return t.strftime("%Y%m%dT%H%M%S")


# The old archive's base backups, the volume backups' time, this cluster's start.
BASE_NEW, BASE_OLD = base_id(24 * 60), base_id(48 * 60)
MADE, STARTED = ago(90), ago(40)
SIZES = {"backup-1": "1073741824", "backup-2": "2147483648", "backup-3": "3221225472", "backup-4": "4294967296",
         "backup-5": "5368709120"}


def lh_backup(name, ns, claim, created, vol, size=None):
    ks = json.dumps({"namespace": ns, "pvcName": claim}, separators=(",", ":"))
    return obj("lhbackup", "longhorn-system", name, metadata={"labels": {"backup-volume": vol}}, status={
        "state": "Completed", "backupCreatedAt": created, "volumeSize": size or SIZES.get(name, "1073741824"),
        "url": f"s3://longhorn@us-east-1/?backup={name}&volume={vol}", "labels": {"KubernetesStatus": ks}})


def fresh_state():
    """A cluster mainbus up just made: empty platform, fresh claims, the old backups."""
    o = dict([
        obj("configmap", "flux-system", "mainbus-environment",
            data={"mainbus_environment": "lab", "backup_cluster_id": "bbbbbbbb", "storage_replicas": "2",
                  **FLUX_VALUES}),
        *[obj("kustomizations", "flux-system", k, spec={"suspend": False}, status=ready(),
              apiVersion="kustomize.toolkit.fluxcd.io/v1")
          for k in ("db", "backup", "forgejo", "vaultwarden", "customer-objects")],
        *[obj("deployment", ns, d, spec={"replicas": 1}, status={"availableReplicas": 1})
          for ns, d in (("mainbus-backup", "backup-gateway"), ("mainbus-forgejo", "forgejo"),
                        ("mainbus-vaultwarden", "vaultwarden"), ("mainbus-vpn", "wg-portal"),
                        ("mainbus-authentik", "authentik-server"), ("mainbus-authentik", "authentik-worker"),
                        ("mainbus-monitoring", "grafana"), ("mainbus-ci", "runner-spawner"))],
        obj("helmrelease", "mainbus-forgejo", "forgejo", spec={"suspend": False},
            apiVersion="helm.toolkit.fluxcd.io/v2"),
        obj("cluster", "mainbus-db", "platform", spec={"bootstrap": {"initdb": {"database": "app"}}},
            metadata={"creationTimestamp": ago(30), "uid": "uid-fresh"},
            status={"timelineID": 1, "conditions": [{"type": "Ready", "status": "True"},
                                                    {"type": "ContinuousArchiving", "status": "True"}]}),
        obj("pgbackup", "mainbus-db", "platform-initial", status={"phase": "completed"}),
        obj("pvc", "mainbus-forgejo", "forgejo-data", spec={"volumeName": "pvc-fresh-1"}, status={"phase": "Bound"},
            metadata={"creationTimestamp": ago(30)}),
        obj("pvc", "mainbus-vaultwarden", "vaultwarden-data", spec={"volumeName": "pvc-fresh-2"},
            status={"phase": "Bound"}, metadata={"creationTimestamp": ago(30)}),
        lh_backup("backup-1", "mainbus-forgejo", "forgejo-data", MADE, "pvc-1"),
        lh_backup("backup-2", "mainbus-vaultwarden", "vaultwarden-data", MADE, "pvc-2"),
        lh_backup("backup-3", "c-acme", "data", MADE, "pvc-3"),
        lh_backup("backup-4", "c-beta", "files", MADE, "pvc-4"),
        lh_backup("backup-5", "mainbus-observability", "loki", MADE, "pvc-5"),
        *[obj("namespace", "", n) for n in ("c-acme", "c-beta", "mainbus-forgejo", "mainbus-vaultwarden")],
        obj("namespace", "", "kube-system", metadata={"creationTimestamp": STARTED}),
    ])
    for k, v in o.items():
        # As the API server returns a Flux object: its kind with it.
        if "apiVersion" in v:
            v["kind"] = "Kustomization" if k.startswith("kustomizations|") else "HelmRelease"
    return {"objects": o, "gw": {
        "gateway:db": ["platform-aaaaaaaa/", "platform-bbbbbbbb/"],
        "gateway:db/platform-aaaaaaaa/base": [f"{BASE_NEW}/", f"{BASE_OLD}/"],
        "gateway:db/platform-bbbbbbbb/base": [f"{base_id(20)}/"]}}


def marker(restored, fresh="uid-fresh", source="platform-aaaaaaaa"):
    return obj("configmap", "mainbus-db", "mainbus-restore", data={"from": source, "fresh": fresh,
                                                                    "restored": restored})


def restored_state():
    """What a finished restore leaves: the restored Cluster, its recovery
    stanza dropped by Flux, named by the ConfigMap mainbus-restore."""
    s = fresh_state()
    o = s["objects"]
    c = o["cluster|mainbus-db|platform"]
    c["metadata"]["uid"], c["status"]["timelineID"] = "uid-restored", 2
    del o["pgbackup|mainbus-db|platform-initial"]
    o.update([obj("pgbackup", "mainbus-db", "platform-after-restore", status={"phase": "completed"}),
              marker("uid-restored")])
    for ns, c in (("mainbus-forgejo", "forgejo-data"), ("mainbus-vaultwarden", "vaultwarden-data"),
                  ("c-acme", "data"), ("c-beta", "files")):
        v = f"{ns}-{c}-restored" if len(f"{ns}-{c}-restored") <= 40 else "mainbus-vaultwarden-vaultwarden-b3d2dd61"
        o.update([obj("pvc", ns, c, spec={"volumeName": v}, status={"phase": "Bound"},
                      metadata={"creationTimestamp": ago(20)}),
                  obj("volume", "longhorn-system", v, status={"restoreInitiated": True, "restoreRequired": False})])
    return s


def recovering(s, source="platform-aaaaaaaa", uid="uid-recovering"):
    """Cluster platform as step 1 applied it: recovering from source."""
    c = s["objects"]["cluster|mainbus-db|platform"]
    c["metadata"].update(uid=uid, creationTimestamp=ago(10))
    c["spec"] = {"bootstrap": {"recovery": {"source": "origin"}},
                 "externalClusters": [{"name": "origin", "plugin": {"parameters": {"serverName": source}}}]}
    c["status"]["timelineID"] = 2
    return s


def with_store(state):
    """Longhorn's view of the backup store, synced: the target, and one
    backup volume per volume of the Backups that have a state, naming its
    newest. unsynced lists the backup volumes not synced yet."""
    o = state["objects"]
    o.setdefault("backuptarget|longhorn-system|default", {
        "metadata": {"name": "default", "namespace": "longhorn-system"},
        "status": {"available": True, "lastSyncedAt": STARTED}})
    newest = {}
    for k, b in o.items():
        st = b.get("status") or {}
        if k.startswith("lhbackup|") and st.get("state"):
            v = b["metadata"]["labels"]["backup-volume"]
            if v not in newest or st.get("backupCreatedAt", "") > newest[v][1]:
                newest[v] = (b["metadata"]["name"], st.get("backupCreatedAt", ""))
    for v, (name, _) in newest.items():
        o.setdefault(f"backupvolume|longhorn-system|{v}-x1", {
            "metadata": {"name": f"{v}-x1", "namespace": "longhorn-system"},
            "spec": {"backupTargetName": "default", "volumeName": v},
            "status": {"lastBackupName": name,
                       **({} if v in state.get("unsynced", []) else {"lastSyncedAt": ago(1)})}})
    return state


# The environment's lock, as mainbus restore holds it: a lock file naming a
# live pid, held with flock(2). The script refuses a real run without it.
LOCK_DIR = TMP / "lock"
LOCK_DIR.mkdir()
# The lock of the environment lab, named as the CLI names it (mainbus-<env>.lock).
LOCK_ENV_NAME = "lab"
LOCK_FILE = LOCK_DIR / f"mainbus-{LOCK_ENV_NAME}.lock"
HOLDER = subprocess.Popen(["flock", str(LOCK_FILE), "sleep", "3600"], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def release():
    """The holder and its sleep, both: a sleep left behind keeps the lock."""
    try:
        os.killpg(HOLDER.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    HOLDER.wait()


atexit.register(release)
LOCK_FILE.write_text(f"pid {HOLDER.pid}, mainbus restore, by test@host, from {ROOT}, since now\n")
for _ in range(500):
    with open(LOCK_FILE) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
        except BlockingIOError:
            break
    time.sleep(0.01)
LOCK_ENV = {"MAINBUS_LOCK_ENV": LOCK_ENV_NAME, "MAINBUS_LOCK_PID": str(HOLDER.pid), "MAINBUS_LOCK_DIR": str(LOCK_DIR)}


def run(state, *args, env=None, lock=True, store=True):
    d = Path(tempfile.mkdtemp(dir=TMP))
    fake = d / "kubectl"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    (d / "kubeconfig").write_text("")
    (d / "state.json").write_text(json.dumps(with_store(state) if store else state))
    e = {k: v for k, v in os.environ.items() if not k.startswith("MAINBUS_")}
    e.update(MAINBUS_KUBECTL=str(fake), KUBECONFIG=str(d / "kubeconfig"), MAINBUS_WAIT_SCALE="0.001",
             MAINBUS_STAGE="lab", FAKE_STATE=str(d / "state.json"), FAKE_LOG=str(d / "log"))
    if lock:
        e.update(LOCK_ENV)
    e.update(env or {})
    e = {k: v for k, v in e.items() if v is not None}
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "--env", "lab", *args], env=e,
                       capture_output=True, text=True, timeout=300)
    log = [json.loads(line) for line in (d / "log").read_text().splitlines()] if (d / "log").exists() else []
    return r.returncode, r.stdout, r.stderr, log, json.loads((d / "state.json").read_text())


def label(call):
    """A changing call in short, or None for a read."""
    a = call["argv"]
    ns = a[1] if a[:1] == ["-n"] else ""
    a = a[2:] if ns else a
    verb, rest = a[0], a[1:]
    if verb == "patch":
        return f"patch {ns} {rest[0]} {json.loads(rest[rest.index('-p') + 1])['spec']['suspend']}"
    if verb == "delete":
        return f"delete {ns} {rest[0]} {rest[1] if not rest[1].startswith('-') else '--all'}"
    if verb == "scale":
        return f"scale {ns} {rest[1]} {rest[2]}"
    if verb == "rollout":
        return f"rollout {rest[0]} {ns} {rest[2]}"
    if verb == "exec" and "purge" in rest:
        return f"purge {rest[-1]}"
    if verb == "apply":
        import yaml
        d = [x for x in yaml.safe_load_all(call["stdin"]) if x][-1]
        return f"apply {d['kind']} {d['metadata'].get('namespace', '')}/{d['metadata']['name']}"
    return None


def changes(log):
    return [x for x in map(label, log) if x]


def applies(log, kind):
    import yaml
    return [(c, [x for x in yaml.safe_load_all(c["stdin"]) if x]) for c in log
            if c["argv"][0] == "apply" and any(x and x["kind"] == kind for x in yaml.safe_load_all(c["stdin"]))]


def server(cluster_doc):
    return cluster_doc["spec"]["externalClusters"][0]["plugin"]["parameters"]["serverName"]


def recovered_from(st):
    c = st["objects"].get("cluster|mainbus-db|platform") or {}
    return "recovery" in (c.get("spec", {}).get("bootstrap") or {}) and server(c)


# >>> 1. the whole restore, in the doc's order >>>
rc, out, err, log, st = run(fresh_state(), "--from", "platform-aaaaaaaa")
check(rc == 0 and out.rstrip().endswith("mainbus restore: done."), f"a restore exits 0 and says done ({rc} {err})")
expected = [
    "patch flux-system kustomization/db True",
    "apply ConfigMap mainbus-db/mainbus-restore",
    "delete mainbus-db cluster platform",
    "delete mainbus-db backups.postgresql.cnpg.io --all",
    "purge gateway:db/platform-bbbbbbbb",
    "rollout restart mainbus-backup backup-gateway",
    "rollout status mainbus-backup backup-gateway",
    "apply Cluster mainbus-db/platform",
    "apply ConfigMap mainbus-db/mainbus-restore",
    "apply Backup mainbus-db/platform-after-restore",
    "patch flux-system kustomization/db False",
    "rollout restart mainbus-authentik authentik-server",
    "rollout restart mainbus-authentik authentik-worker",
    "rollout restart mainbus-monitoring grafana",
    "rollout status mainbus-authentik authentik-server",
    "rollout status mainbus-authentik authentik-worker",
    "rollout status mainbus-monitoring grafana",
    "patch flux-system kustomization/forgejo True",
    "patch mainbus-forgejo helmrelease/forgejo True",
    "scale mainbus-forgejo forgejo --replicas=0",
    "delete mainbus-forgejo pvc forgejo-data",
    "apply PersistentVolumeClaim mainbus-forgejo/forgejo-data",
    "patch mainbus-forgejo helmrelease/forgejo False",
    "patch flux-system kustomization/forgejo False",
    "scale mainbus-forgejo forgejo --replicas=1",
    "rollout status mainbus-forgejo forgejo",
    "rollout restart mainbus-ci runner-spawner",
    "patch flux-system kustomization/vaultwarden True",
    "scale mainbus-vaultwarden vaultwarden --replicas=0",
    "delete mainbus-vaultwarden pvc vaultwarden-data",
    "apply PersistentVolumeClaim mainbus-vaultwarden/vaultwarden-data",
    "patch flux-system kustomization/vaultwarden False",
    "apply PersistentVolumeClaim c-acme/data",
    "apply PersistentVolumeClaim c-beta/files",
    "rollout restart mainbus-vpn wg-portal",
    "rollout status mainbus-vpn wg-portal",
]
got = changes(log)
check(got == expected, "the changes are the doc's, in its order, platform-after-restore before db is resumed"
      + ("" if got == expected else "\n  got:\n    " + "\n    ".join(got)))
patches = [c["argv"] for c in log if "patch" in c["argv"]]
check(patches and all("--field-manager=mainbus-restore" in a for a in patches),
      "every suspend and resume is patched under the field manager mainbus-restore, which Flux leaves alone")
db = applies(log, "Cluster")
dbc = db[0][1][0] if db else {"spec": {}}
check(len(db) == 1 and "--server-side" in db[0][0]["argv"]
      and "--field-manager=kustomize-controller" in db[0][0]["argv"],
      "the platform Cluster is applied server side under Flux's field manager")
check(dbc["spec"].get("bootstrap") == {"recovery": {"source": "origin"}}
      and dbc["spec"].get("externalClusters", [{}])[0].get("plugin", {}).get("parameters", {}).get("serverName")
      == "platform-aaaaaaaa"
      and dbc["spec"].get("plugins", [{}])[0].get("parameters", {}).get("serverName") == "platform-bbbbbbbb",
      "it recovers from platform-aaaaaaaa and archives under platform-bbbbbbbb")
mk = st["objects"]["configmap|mainbus-db|mainbus-restore"]["data"]
check(mk == {"from": "platform-aaaaaaaa", "fresh": "uid-fresh",
             "restored": st["objects"]["cluster|mainbus-db|platform"]["metadata"]["uid"]}
      and mk["restored"] != "uid-fresh",
      f"the ConfigMap mainbus-restore names the old server, the fresh Cluster deleted and the restored one ({mk})")
marks = [json.loads(c["stdin"])["data"] for c, _ in applies(log, "ConfigMap")]
check(len(marks) == 2 and marks[0] == {"from": "platform-aaaaaaaa", "fresh": "uid-fresh", "restored": ""},
      f"before the delete, it names the Cluster it deletes, and no restored one yet ({marks})")
vols = applies(log, "Volume")
check(len(vols) == 4 and all("--server-side" in c["argv"] and "--field-manager=mainbus-restore" in c["argv"]
                             for c, _ in vols),
      "every volume is applied server side under the field manager mainbus-restore")
names = sorted(d["metadata"]["name"] for _, ds in vols for d in ds if d["kind"] == "Volume")
check(names == ["c-acme-data-restored", "c-beta-files-restored", "mainbus-forgejo-forgejo-data-restored",
                "mainbus-vaultwarden-vaultwarden-b3d2dd61"], f"the volumes are <ns>-<claim>-restored ({names})")
want = {"mainbus-forgejo-forgejo-data-restored": "backup-1", "mainbus-vaultwarden-vaultwarden-b3d2dd61": "backup-2",
        "c-acme-data-restored": "backup-3", "c-beta-files-restored": "backup-4"}
vdocs = {d["metadata"]["name"]: d for _, ds in vols for d in ds if d["kind"] == "Volume"}
check(all(v in vdocs and f"backup={b}&" in vdocs[v]["spec"]["fromBackup"] and vdocs[v]["spec"]["size"] == SIZES[b]
          for v, b in want.items()),
      "each volume is restored from its own claim's backup, at that backup's size")
fj = [d for _, ds in vols for d in ds if d["kind"] == "PersistentVolumeClaim" and d["metadata"]["name"] == "forgejo-data"]
check(fj and fj[0]["metadata"]["annotations"].get("meta.helm.sh/release-name") == "forgejo",
      "Forgejo's claim carries the Helm annotations")
check(all(d["spec"]["numberOfReplicas"] == 2 for _, ds in vols for d in ds if d["kind"] == "Volume"),
      "the volumes get storage_replicas replicas")
check("Volume, PV and claim" in out and "s3://longhorn@us-east-1/?backup=backup-1&volume=pvc-1" in out,
      "it prints the listing's URLs")
check(st["objects"]["deployment|mainbus-forgejo|forgejo"]["spec"]["replicas"] == 1, "Forgejo is scaled back to 1")
check(st["objects"]["pvc|c-acme|data"]["spec"]["volumeName"] == "c-acme-data-restored",
      "customer claims are restored")
check("not restored by mainbus restore: mainbus-observability/loki" in out, "other claims are named, not restored")
check("mainbus vpn-down -e lab" in out and 'C=$(bin/mainbus locate lab --field wg_conf); mv "$C" "$C.before-restore"'
      in out and "mainbus vpn-import -e lab && mainbus vpn-up -e lab" in out, "it prints the VPN commands")
check(f"OLD=platform-aaaaaaaa (newest base {BASE_NEW}, oldest {BASE_OLD}), NEW=platform-bbbbbbbb" in out,
      "it prints OLD and NEW")
check("$ kubectl -n mainbus-db delete cluster platform --ignore-not-found --wait --timeout=1s" in out,
      "every change is printed as $ kubectl ...")
check("WARNING" not in out, "volume backups made shortly before the cluster started: no warning")
CHECKS = ("Cluster platform Ready", "Cluster platform is the restored one",
          "Cluster platform archiving under platform-bbbbbbbb", "Backup platform-after-restore completed",
          "Forgejo and Vaultwarden available", "restored claims Bound", "every Flux Kustomization resumed and Ready")
check("== 5. Check ==" in out and all(re.search(rf"^{re.escape(c)}\s+ok$", out, re.M) for c in CHECKS),
      "step 5 runs every check, each ok")

# >>> 2. the old server: one with a base backup is taken; more than one needs --from >>>
s = fresh_state()
s["gw"]["gateway:db"].append("platform-dddddddd/")
rc, out, err, log, st = run(s)
db = applies(log, "Cluster")
check(rc == 0 and db and server(db[0][1][0]) == "platform-aaaaaaaa" and "platform-dddddddd: no base backup" in out,
      f"without --from, the only older archive with a base backup is taken ({rc} {err})")
s = fresh_state()
s["gw"]["gateway:db"].append("platform-cccccccc/")
s["gw"]["gateway:db/platform-cccccccc/base"] = [f"{base_id(60)}/"]
rc, out, err, log, st = run(s)
check(rc == 2 and "2 older archives have a base backup" in err and "platform-cccccccc (newest base" in err
      and "platform-aaaaaaaa (newest base" in err and "--from" in err and not changes(log),
      f"two older archives with a base backup and no --from: refused, naming both, nothing changed ({rc} {err})")
rc, out, err, log, st = run(s, "--from", "cccccccc")
db = applies(log, "Cluster")
check(rc == 0 and db and server(db[0][1][0]) == "platform-cccccccc" and "OLD=platform-cccccccc" in out,
      f"--from picks an archive whose base backup is not the newest ({rc} {err})")
rc, out, err, log, st = run(s, "--from", "platform-aaaaaaaa")
db = applies(log, "Cluster")
check(rc == 0 and db and server(db[0][1][0]) == "platform-aaaaaaaa", f"--from platform-aaaaaaaa is taken ({rc})")

# >>> 3. and 4. a --from the gateway does not list, or this cluster's own >>>
for arg, what in (("platform-0a1b2c3d", "not listed by the gateway"), ("bbbbbbbb", "this cluster's own archive")):
    rc, out, err, log, st = run(fresh_state(), "--from", arg)
    check(rc == 2 and what in err and not changes(log), f"--from {arg} is refused: {what}, nothing changed ({rc})")
rc, out, err, log, st = run(fresh_state(), "--from", "platform-XYZ")
check(rc == 2 and not log, f"a malformed --from is refused before any kubectl ({rc})")

# >>> 5. the Flux Kustomizations >>>
s = fresh_state()
s["objects"]["kustomizations|flux-system|backup"]["status"] = ready(False)
rc, out, err, log, st = run(s)
check(rc == 2 and "step 0 refused: Flux Kustomization backup is missing, not Ready or suspended" in err
      and not changes(log), f"a backup Kustomization not Ready refuses step 0 and names it ({rc} {err.strip()})")
s = fresh_state()
s["objects"]["kustomizations|flux-system|backup"]["spec"]["suspend"] = True
rc, out, err, log, st = run(s)
check(rc == 2 and "Flux Kustomization backup is missing, not Ready or suspended" in err and not changes(log),
      f"a suspended backup Kustomization, its Ready stale, refuses step 0 ({rc} {err.strip()})")
s = fresh_state()
del s["objects"]["kustomizations|flux-system|backup"]
rc, out, err, log, st = run(s)
check(rc == 2 and "Flux Kustomization backup is missing" in err and not changes(log),
      f"no Kustomization backup at all refuses step 0 ({rc} {err.strip()})")
s = fresh_state()
s["objects"]["kustomizations|flux-system|forgejo"]["status"] = ready(False)
rc, out, err, log, st = run(s)
check(rc == 2 and "Flux Kustomizations not Ready: forgejo" in err and not changes(log),
      f"another Kustomization not Ready refuses step 0 ({rc} {err.strip()})")
s = fresh_state()
s["objects"]["kustomizations|flux-system|vaultwarden"]["status"] = ready(False)
s["objects"]["kustomizations|flux-system|db"]["spec"]["suspend"] = True
del s["objects"]["cluster|mainbus-db|platform"]
s["objects"].update([marker("", fresh="uid-fresh")])
rc, out, err, log, st = run(s)
check(rc == 0 and "so the others are not required: not Ready: vaultwarden" in out
      and recovered_from(st) == "platform-aaaaaaaa",
      f"a restore in progress (the ConfigMap): only backup must be Ready, step 1 goes on ({rc} {err.strip()})")

# >>> 6. the gateway unavailable >>>
s = fresh_state()
s["objects"]["deployment|mainbus-backup|backup-gateway"]["status"]["availableReplicas"] = 0
rc, out, err, log, st = run(s)
check(rc == 2 and "the backup gateway is not available" in err and not changes(log), "no gateway: refused")

# >>> 7. Longhorn lists no backup of forgejo-data, or of vaultwarden-data >>>
for b, claim in (("backup-1", "mainbus-forgejo/forgejo-data"), ("backup-2", "mainbus-vaultwarden/vaultwarden-data")):
    s = fresh_state()
    del s["objects"][f"lhbackup|longhorn-system|{b}"]
    rc, out, err, log, st = run(s)
    check(rc == 2 and f"Longhorn lists no backup of {claim}" in err and not changes(log),
          f"no listed backup of {claim}: refused at step 0, before the database ({rc} {err.strip()})")

# >>> 8. the backup store not read completely yet >>>
def unread(s, name, vol, listed=None):
    """A Backup Longhorn has listed from the store but not read: no state."""
    s["objects"][f"lhbackup|longhorn-system|{name}"] = {"metadata": {
        "name": name, "namespace": "longhorn-system", "labels": {"backup-volume": vol},
        **({"creationTimestamp": listed} if listed else {})}}


# mainbus backup's backups, the newest of their volumes, listed but not read yet.
s = with_store(fresh_state())
for n, v in (("before-202612091400-pvc-1", "pvc-1"), ("before-202612091400-pvc-3", "pvc-3")):
    unread(s, n, v, listed=ago(30))
    s["objects"][f"backupvolume|longhorn-system|{v}-x1"]["status"]["lastBackupName"] = n
rc, out, err, log, st = run(s)
check(rc == 2 and "Longhorn has not read the backup store completely yet" in err
      and "Backup before-202612091400-pvc-1, the newest of BackupVolume pvc-1-x1, has no state yet" in err
      and not changes(log),
      f"the newest backup of a volume not read yet: refused, never an older backup taken ({rc} {err.strip()})")
# Listed by a sync that has not named it as its volume's newest yet.
s = with_store(fresh_state())
unread(s, "before-202612091400-pvc-1", "pvc-1", listed=ago(0))
rc, out, err, log, st = run(s)
check(rc == 2 and "Backup before-202612091400-pvc-1 has no state yet" in err and not changes(log),
      f"a Backup not read, listed after its volume's last sync: refused ({rc} {err.strip()})")
# Of a volume Longhorn has no backup volume for (or none it can tell): refused.
s = with_store(fresh_state())
unread(s, "backup-x", "pvc-unknown", listed=ago(30))
rc, out, err, log, st = run(s)
check(rc == 2 and "Backup backup-x has no state yet" in err and not changes(log),
      f"a Backup not read, of a volume with no backup volume: refused ({rc} {err.strip()})")
# A backup its cluster left in progress (Longhorn never reads it), older
# than its volume's last sync, whose newest backup is read: no matter.
s = with_store(fresh_state())
unread(s, "backup-left-in-progress", "pvc-1", listed=ago(30))
rc, out, err, log, st = run(s, "--dry-run", lock=False)
check(rc == 0 and "left out, not read by Longhorn and older than the newest backup of their volume" in out
      and "backup-left-in-progress" in out and re.search(r"^mainbus-forgejo/forgejo-data\s+backup-1\s", out, re.M),
      f"a Backup never read, not its volume's newest: named, the newest read one taken ({rc} {err.strip()})")
# Its volume's newest made by this cluster: the older ones are needed, so it is.
s = with_store(fresh_state())
s["objects"].update([lh_backup("backup-new", "mainbus-forgejo", "forgejo-data", ago(5), "pvc-1")])
s["objects"]["backupvolume|longhorn-system|pvc-1-x1"]["status"]["lastBackupName"] = "backup-new"
unread(s, "backup-old-unread", "pvc-1", listed=ago(30))
rc, out, err, log, st = run(s, "--dry-run", lock=False)
check(rc == 2 and "Backup backup-old-unread has no state yet" in err,
      f"a Backup not read of a volume whose newest this cluster made: refused ({rc} {err.strip()})")
s = fresh_state()
s["unsynced"] = ["pvc-4"]
rc, out, err, log, st = run(s)
check(rc == 2 and "BackupVolume pvc-4-x1 is not synced" in err and not changes(log),
      f"a backup volume not synced yet: refused ({rc} {err.strip()})")
s = with_store(fresh_state())
s["objects"]["backupvolume|longhorn-system|pvc-1-x1"]["status"]["lastBackupName"] = "backup-later"
rc, out, err, log, st = run(s)
check(rc == 2 and "newest backup backup-later is not listed yet" in err and not changes(log),
      f"a backup volume whose newest backup is not listed: refused ({rc} {err.strip()})")
s = with_store(fresh_state())
s["objects"]["backuptarget|longhorn-system|default"]["status"]["available"] = False
rc, out, err, log, st = run(s)
check(rc == 2 and "BackupTarget default is not available" in err and not changes(log),
      f"the backup target not available: refused ({rc} {err.strip()})")

# >>> 9. a rerun on a finished restore >>>
rc, out, err, log, st = run(restored_state())
got = changes(log)
check(rc == 0 and not any(c.startswith(("delete", "purge", "apply")) or "--replicas=0" in c for c in got),
      f"a rerun on a restored cluster deletes, purges, scales down and applies nothing ({rc} {got} {err})")
check("done already (Cluster platform is the one step 1 restored" in out
      and out.count("already: the apply is skipped") == 2 and "restored earlier" in out, "it says what it skipped")

# >>> 10. step 1 finished, but Cluster platform is not the restored one >>>
s = restored_state()
del s["objects"]["cluster|mainbus-db|platform"]
rc, out, err, log, st = run(s)
check(rc == 2 and "step 1 refused: Backup platform-after-restore exists, so step 1 had finished, but Cluster "
      "platform does not exist" in err and "purges gateway:db/platform-bbbbbbbb" in err and not changes(log),
      f"the restored Cluster deleted after step 1: refused, db not resumed, nothing purged ({rc} {err.strip()})")
s = restored_state()
c = s["objects"]["cluster|mainbus-db|platform"]
c["metadata"].update(uid="uid-flux", creationTimestamp=ago(5))
c["status"]["timelineID"] = 1
rc, out, err, log, st = run(s)
check(rc == 2 and "is not the one ConfigMap mainbus-db/mainbus-restore names (uid-restored)" in err
      and not changes(log), f"a Cluster Flux made again after step 1: never deleted, refused ({rc} {err.strip()})")
del s["objects"]["pgbackup|mainbus-db|platform-after-restore"]
rc, out, err, log, st = run(s)
check(rc == 0 and "delete mainbus-db cluster platform" in changes(log) and recovered_from(st) == "platform-aaaaaaaa",
      f"once Backup platform-after-restore is deleted, the recovery starts again ({rc} {err.strip()})")

# >>> 11. a rerun with another --from >>>
s = restored_state()
s["gw"]["gateway:db"].append("platform-cccccccc/")
s["gw"]["gateway:db/platform-cccccccc/base"] = [f"{base_id(60)}/"]
rc, out, err, log, st = run(s, "--from", "platform-cccccccc")
check(rc == 2 and "step 1 of an earlier run restores from platform-aaaaaaaa" in err and "not platform-cccccccc" in err
      and not changes(log), f"another --from than step 1's, its Cluster there: refused ({rc} {err.strip()})")
rc, out, err, log, st = run(s)
check(rc == 0 and "step 1 of an earlier run started from platform-aaaaaaaa" in out and "OLD=platform-aaaaaaaa" in out,
      f"without --from, a rerun takes step 1's old server, not a choice of its own ({rc} {err.strip()})")
s = fresh_state()
s["gw"]["gateway:db"].append("platform-cccccccc/")
s["gw"]["gateway:db/platform-cccccccc/base"] = [f"{base_id(60)}/"]
del s["objects"]["cluster|mainbus-db|platform"]
s["objects"]["kustomizations|flux-system|db"]["spec"]["suspend"] = True
s["objects"].update([marker("", fresh="uid-fresh")])
rc, out, err, log, st = run(s, "--from", "platform-cccccccc")
check(rc == 0 and "it starts again from platform-cccccccc" in out and recovered_from(st) == "platform-cccccccc"
      and st["objects"]["configmap|mainbus-db|mainbus-restore"]["data"]["from"] == "platform-cccccccc",
      f"another --from with no Cluster platform: step 1 starts again from it ({rc} {err.strip()})")

# >>> 12. step 1 in progress >>>
s = recovering(fresh_state())
s["objects"]["kustomizations|flux-system|db"]["spec"]["suspend"] = True
del s["objects"]["pgbackup|mainbus-db|platform-initial"]
s["objects"].update([marker("uid-recovering")])
rc, out, err, log, st = run(s)
got = changes(log)
check(rc == 0 and got[:2] == ["apply Backup mainbus-db/platform-after-restore", "patch flux-system kustomization/db False"]
      and not any(c.startswith(("delete mainbus-db", "purge")) for c in got),
      f"step 1 in progress: no delete, no purge; it applies the Backup and resumes db ({rc} {got[:3]} {err})")
s = recovering(fresh_state())
s["objects"]["kustomizations|flux-system|db"]["spec"]["suspend"] = True
rc, out, err, log, st = run(s)
got = changes(log)
check(rc == 0 and "recovers from platform-aaaaaaaa (its recovery stanza)" in out
      and got[0] == "apply ConfigMap mainbus-db/mainbus-restore"
      and st["objects"]["configmap|mainbus-db|mainbus-restore"]["data"]["restored"] == "uid-recovering"
      and not any(c.startswith(("delete mainbus-db cluster", "purge")) for c in got),
      f"a recovery from OLD applied by hand, no ConfigMap: taken as step 1's, recorded, not deleted ({rc} {got[:3]})")
s = recovering(fresh_state(), source="platform-eeeeeeee")
rc, out, err, log, st = run(s)
check(rc == 2 and "Cluster platform recovers from platform-eeeeeeee, not platform-aaaaaaaa" in err and not changes(log),
      f"a recovery from another archive than OLD: refused ({rc} {err.strip()})")

# >>> 13. a customer claim bound elsewhere >>>
s = fresh_state()
s["objects"].update([obj("pvc", "c-acme", "data", spec={"volumeName": "pvc-new"}, status={"phase": "Bound"})])
rc, out, err, log, st = run(s)
got = changes(log)
check(rc == 1 and "refused: claim c-acme/data exists already, bound to pvc-new" in out
      and "apply PersistentVolumeClaim c-beta/files" in got and not any("c-acme" in c for c in got)
      and st["objects"]["pvc|c-acme|data"]["spec"]["volumeName"] == "pvc-new",
      f"a customer claim bound elsewhere is refused and kept, the others restored, exit 1 ({rc} {err.strip()})")
check("rollout restart mainbus-vpn wg-portal" in got, "the VPN step still runs")

# >>> 14. dry run, and the preview's choice >>>
plan = TMP / "plan.json"
rc, out, err, log, st = run(fresh_state(), "--dry-run", "--plan-out", str(plan), lock=False)
check(rc == 0 and not changes(log) and out.rstrip().endswith("mainbus restore: dry run: nothing was changed."),
      f"a dry run changes nothing and needs no lock ({rc} {err.strip()})")
check("OLD=platform-aaaaaaaa" in out and "NEW=platform-bbbbbbbb" in out
      and "s3://longhorn@us-east-1/?backup=backup-1&volume=pvc-1" in out
      and "[dry run] $ kubectl -n mainbus-db delete cluster platform" in out
      and "manifest from platform-aaaaaaaa:" in out, "it prints OLD, NEW, the URLs and every change")
shown = json.loads(plan.read_text()) if plan.exists() else {}
check(shown.get("old") == "platform-aaaaaaaa" and shown.get("backups", {}).get("mainbus-forgejo/forgejo-data")
      == "backup-1", f"--plan-out writes the old server and the backup of each claim ({shown})")
rc, out, err, log, st = run(fresh_state(), "--plan", str(plan))
check(rc == 0 and recovered_from(st) == "platform-aaaaaaaa", f"a run whose choice is the preview's goes on ({rc} {err})")
s = fresh_state()
s["objects"].update([lh_backup("backup-6", "mainbus-forgejo", "forgejo-data", ago(60), "pvc-1")])
rc, out, err, log, st = run(s, "--plan", str(plan))
check(rc == 2 and "is not what the preview showed" in err
      and "mainbus-forgejo/forgejo-data: backup-6, the preview showed backup-1" in err and not changes(log),
      f"a backup listed after the preview: refused, nothing changed ({rc} {err.strip()})")
s = fresh_state()
s["gw"]["gateway:db"].append("platform-cccccccc/")
s["gw"]["gateway:db/platform-cccccccc/base"] = [f"{base_id(60)}/"]
rc, out, err, log, st = run(s, "--from", "platform-cccccccc", "--plan", str(plan))
check(rc == 2 and "the old server is platform-cccccccc, the preview showed platform-aaaaaaaa" in err
      and not changes(log), f"another old server than the preview's: refused ({rc} {err.strip()})")
rc, out, err, log, st = run(fresh_state(), "--plan", str(plan), "--dry-run", lock=False)
check(rc == 2 and not log, f"--plan with --dry-run is refused before any kubectl ({rc})")

# >>> 15. the lock and the stage >>>
rc, out, err, log, st = run(fresh_state(), lock=False)
check(rc == 2 and "which holds its lock" in err and not log, "not locked: refused before any kubectl")
rc, out, err, log, st = run(fresh_state(), env={"MAINBUS_LOCK_ENV": "other"})
check(rc == 2 and not log, "locked for another environment: refused")
other = TMP / "otherlock"
other.mkdir()
(other / LOCK_FILE.name).write_text(f"pid {HOLDER.pid}, mainbus restore\n")
rc, out, err, log, st = run(fresh_state(), env={"MAINBUS_LOCK_DIR": str(other)})
check(rc == 2 and "which holds its lock" in err and not log, "the variables set, but the lock not held: refused")
rc, out, err, log, st = run(fresh_state(), env={"MAINBUS_LOCK_PID": str(os.getpid())})
check(rc == 2 and "which holds its lock" in err and not log, "a pid the lock file does not name: refused")
for stage in ("prod", "production", None):
    rc, out, err, log, st = run(fresh_state(), env={"MAINBUS_STAGE": stage})
    check(rc == 2 and "taken as prod" in err and not log, f"stage {stage} without MAINBUS_RESTORE_PROD: refused")
rc, out, err, log, st = run(fresh_state(), env={"MAINBUS_STAGE": "prod", "MAINBUS_RESTORE_PROD": "yes"})
check(rc == 0, "stage prod with MAINBUS_RESTORE_PROD=yes: runs")
rc, out, err, log, st = run(fresh_state(), env={"KUBECONFIG": str(TMP / "none")})
check(rc == 2 and "no kubeconfig" in err and not log, "no kubeconfig: refused")

# >>> 16. a Cluster that never becomes Ready, then Flux resumed by hand >>>
s = fresh_state()
s["never_ready"] = True
rc, out, err, log, st = run(s)
got = changes(log)
check(rc == 1 and "stopped at step 1: Cluster platform is not Ready" in err and "Rerun mainbus restore -e lab" in err
      and "apply Backup mainbus-db/platform-after-restore" not in got,
      f"a Cluster never Ready stops step 1, says to rerun, applies no Backup ({rc} {err.strip()})")
st["objects"]["cluster|mainbus-db|platform"]["spec"]["bootstrap"] = {"initdb": {"database": "app"}}
st["objects"]["kustomizations|flux-system|db"]["spec"]["suspend"] = False
st["never_ready"] = False
st["objects"]["cluster|mainbus-db|platform"]["status"] = {"timelineID": 2, "conditions": [
    {"type": "Ready", "status": "True"}, {"type": "ContinuousArchiving", "status": "True"}]}
rc, out, err, log, st = run(st)
got = changes(log)
check(rc == 0 and "in progress (Cluster platform is the one step 1 restored" in out
      and not any(c.startswith(("delete mainbus-db", "purge")) for c in got)
      and "apply Backup mainbus-db/platform-after-restore" in got,
      f"the restored Cluster, its recovery stanza dropped: never deleted, its archive never purged ({rc} {got[:3]} {err})")

# >>> 17. not the fresh database: refused before any change >>>
for what, change_it, words in (
        ("3 days old", lambda c: c["metadata"].update(creationTimestamp=ago(3 * 24 * 60)),
         "Cluster platform was created 72 h ago, not the fresh"),
        ("on timeline 2 (restored by hand)", lambda c: c["status"].update(timelineID=2),
         "Cluster platform is on timeline 2, not the fresh"),
        ("with no timeline", lambda c: c["status"].pop("timelineID"),
         "Cluster platform reports no timeline (status.timelineID)"),
        ("with no creationTimestamp", lambda c: c["metadata"].pop("creationTimestamp"),
         "Cluster platform has no creationTimestamp")):
    s = fresh_state()
    change_it(s["objects"]["cluster|mainbus-db|platform"])
    for args in ((), ("--dry-run",)):
        rc, out, err, log, st = run(s, *args, lock=not args)
        check(rc == 2 and f"step 1 refused: {words}" in err and "gateway:db/platform-bbbbbbbb" in err
              and not changes(log), f"a Cluster platform {what} is refused at step 1, nothing changed {args} ({rc})")
s = fresh_state()
c = s["objects"]["cluster|mainbus-db|platform"]
c["status"]["timelineID"] = 2
s["objects"].update([obj("pgbackup", "mainbus-db", "platform-after-restore", status={"phase": "completed"})])
rc, out, err, log, st = run(s)
check(rc == 0 and "done by hand (Backup platform-after-restore exists, Cluster platform is on timeline 2)" in out
      and not any(c.startswith(("delete mainbus-db", "purge")) for c in changes(log)),
      f"step 1 done by hand, its Backup made: kept, the rest goes on ({rc} {err.strip()})")

# >>> 18. the kubeconfig of another environment, or no cluster id >>>
s = fresh_state()
s["objects"]["configmap|flux-system|mainbus-environment"]["data"]["mainbus_environment"] = "hlab"
rc, out, err, log, st = run(s)
check(rc == 2 and "is environment hlab, not lab" in err and not changes(log),
      f"a cluster of another environment is refused at step 0 ({rc} {err.strip()})")
s = fresh_state()
del s["objects"]["configmap|flux-system|mainbus-environment"]["data"]["backup_cluster_id"]
rc, out, err, log, st = run(s)
check(rc == 2 and "no backup_cluster_id" in err and not changes(log), f"no cluster id: refused ({rc} {err.strip()})")

# >>> 19. the purge: an archive not there yet is no error, another error stops >>>
s = fresh_state()
s["gw"]["gateway:db"].remove("platform-bbbbbbbb/")
rc, out, err, log, st = run(s)
check(rc == 0 and "purge gateway:db/platform-bbbbbbbb" in changes(log)
      and "gateway:db/platform-bbbbbbbb does not exist: nothing to purge" in out,
      f"the purge runs even when step 0 did not list the archive, and directory not found is no error ({rc} {err})")
s = fresh_state()
s["purge_error"] = "ERROR : connection reset by peer"
rc, out, err, log, st = run(s)
check(rc == 1 and "stopped at step 1: ERROR : connection reset by peer" in err
      and "apply Cluster mainbus-db/platform" not in changes(log),
      f"another purge error stops step 1 before the apply ({rc} {err.strip()})")

# >>> 20. a backup this cluster made of its empty volume is left out >>>
s = fresh_state()
s["objects"].update([lh_backup("backup-new", "mainbus-forgejo", "forgejo-data", ago(5), "pvc-fresh-1")])
rc, out, err, log, st = run(s)
fj = [d for _, ds in applies(log, "Volume") for d in ds
      if d["kind"] == "Volume" and d["metadata"]["name"] == "mainbus-forgejo-forgejo-data-restored"]
check(rc == 0 and fj and "backup=backup-1&" in fj[0]["spec"]["fromBackup"]
      and "left out, made by this cluster" in out and "backup-new" in out,
      f"Forgejo is restored from the older cluster's backup, not this cluster's ({rc} {err})")

# >>> 21. volume backups older than the database: warnings >>>
s = fresh_state()
s["objects"]["lhbackup|longhorn-system|backup-1"]["status"]["backupCreatedAt"] = ago(72 * 60)
rc, out, err, log, st = run(s, "--dry-run", lock=False)
check(rc == 0 and "WARNING: the backup of mainbus-forgejo/forgejo-data" in out
      and f"is older than platform-aaaaaaaa's newest base backup ({BASE_NEW})" in out
      and "WARNING: the backup of mainbus-vaultwarden" not in out,
      f"the preview warns of a volume backup older than the database's newest base backup ({rc} {err})")
s = fresh_state()
s["objects"]["lhbackup|longhorn-system|backup-2"]["status"]["backupCreatedAt"] = ago(40 + 13 * 60)
rc, out, err, log, st = run(s, "--dry-run", lock=False)
check(rc == 0 and re.search(r"WARNING: the backup of mainbus-vaultwarden/vaultwarden-data \(\S+\) was made 13 h "
                            r"before this cluster started", out)
      and "WARNING: the backup of mainbus-forgejo" not in out,
      f"a volume backup newer than the base backup but hours before the cycle: a warning ({rc} {err})")

# >>> 22. step 5: a check that fails, then a rerun that repairs it >>>
s = fresh_state()
s["pgbackup_fails"] = True
rc, out, err, log, st = run(s)
check(rc == 1 and re.search(r"^Backup platform-after-restore completed\s+FAILED: phase failed$", out, re.M)
      and "checks failed (Backup platform-after-restore completed)" in err,
      f"a failed platform-after-restore fails step 5, exit 1 ({rc} {err.strip()})")
failed_state = json.loads(json.dumps(st))
st["pgbackup_fails"] = False
rc, out, err, log, st = run(st)
got = changes(log)
check(rc == 0 and "delete mainbus-db backups.postgresql.cnpg.io platform-after-restore" in got
      and "apply Backup mainbus-db/platform-after-restore" in got
      and not any(c.startswith(("delete mainbus-db cluster", "purge")) for c in got),
      f"a rerun makes the failed Backup again, and deletes nothing else ({rc} {got} {err.strip()})")
# The recovery started again after a failed platform-after-restore: its delete finds it gone already.
s = failed_state
s["pgbackup_fails"] = False
s["objects"]["kustomizations|flux-system|db"]["spec"]["suspend"] = True
del s["objects"]["cluster|mainbus-db|platform"]
rc, out, err, log, st = run(s)
check(rc == 0 and recovered_from(st) == "platform-aaaaaaaa" and "apply Backup mainbus-db/platform-after-restore"
      in changes(log), f"a recovery started again after a failed Backup: no NotFound on its delete ({rc} {err.strip()})")
s = fresh_state()
s["no_archiving"] = True
s["objects"].update([obj("kustomizations", "flux-system", "extra", spec={"suspend": True}, status=ready())])
rc, out, err, log, st = run(s)
check(rc == 1 and re.search(r"^Cluster platform archiving under platform-bbbbbbbb\s+FAILED: ContinuousArchiving is "
                            r"not True$", out, re.M)
      and re.search(r"^every Flux Kustomization resumed and Ready\s+FAILED: suspended or not Ready: extra$", out, re.M),
      f"step 5 fails a Cluster not archiving and a Kustomization left suspended ({rc} {err.strip()})")

# >>> 23. to 25. a restored volume that never starts or never ends its restore >>>
for what, state, claim, stop, never in (
        ("stuck", ["mainbus-forgejo-forgejo-data-restored"], "forgejo",
         "stopped at step 2: Volume mainbus-forgejo-forgejo-data-restored is still restoring",
         "patch mainbus-forgejo helmrelease/forgejo False"),
        ("never_start", ["mainbus-vaultwarden-vaultwarden-b3d2dd61"], "vaultwarden",
         "stopped at step 3: Volume mainbus-vaultwarden-vaultwarden-b3d2dd61 did not start its restore",
         "patch flux-system kustomization/vaultwarden False")):
    s = fresh_state()
    s[what] = state
    rc, out, err, log, st = run(s)
    check(rc == 1 and stop in err and never not in changes(log),
          f"{claim}: a volume {what}: the run stops before {claim} is resumed ({rc} {err.strip()})")
    st[what] = []
    rc, out, err, log, st = run(st)
    got = changes(log)
    resumed = ["patch mainbus-forgejo helmrelease/forgejo False", "patch flux-system kustomization/forgejo False",
               "scale mainbus-forgejo forgejo --replicas=1"] if claim == "forgejo" else [never]
    check(rc == 0 and all(r in got for r in resumed)
          and not any(c.startswith(("delete mainbus-db", "purge", f"delete mainbus-{claim}")) for c in got)
          and st["objects"][f"kustomizations|flux-system|{claim}"]["spec"]["suspend"] is False,
          f"{claim}: the rerun resumes it and scales it back, deleting nothing of it ({rc} {got} {err.strip()})")
s = fresh_state()
s["stuck"] = ["c-acme-data-restored"]
rc, out, err, log, st = run(s)
check(rc == 1 and "failed: Volume c-acme-data-restored is still restoring" in out
      and "customer claims not restored (c-acme/data)" in err,
      f"a customer volume still restoring is named, exit 1 ({rc} {err.strip()})")

# >>> 26. the delete of the fresh Cluster fails once: the rerun deletes it, never takes it as restored >>>
s = fresh_state()
s["fail_delete_cluster"] = 1
rc, out, err, log, st = run(s)
check(rc == 1 and "stopped at step 1: Unable to connect to the server" in err
      and st["objects"]["cluster|mainbus-db|platform"]["metadata"]["uid"] == "uid-fresh",
      f"a delete that fails stops step 1, the fresh Cluster still there ({rc} {err.strip()})")
st["objects"]["cluster|mainbus-db|platform"]["metadata"]["creationTimestamp"] = ago(9 * 60)
rc, out, err, log, st = run(st)
got = changes(log)
check(rc == 0 and "the fresh one an earlier run started to delete" in out and "delete mainbus-db cluster platform" in got
      and "purge gateway:db/platform-bbbbbbbb" in got and recovered_from(st) == "platform-aaaaaaaa",
      f"the rerun deletes the Cluster the ConfigMap names, even hours later, and recovers ({rc} {got[:4]} {err.strip()})")

# >>> 27. Flux between step 1's delete and its apply >>>
s = fresh_state()
s["flux"] = True
rc, out, err, log, st = run(s)
check(rc == 0 and recovered_from(st) == "platform-aaaaaaaa"
      and st["objects"]["cluster|mainbus-db|platform"]["metadata"]["uid"]
      == st["objects"]["configmap|mainbus-db|mainbus-restore"]["data"]["restored"],
      f"Flux reconciling during step 1 keeps db suspended (the field manager): the recovery is applied ({rc} {err})")
s = fresh_state()
s["recreate_cluster"] = 1
rc, out, err, log, st = run(s)
check(rc == 1 and "stopped at step 1: Cluster platform exists again" in err
      and "apply Cluster mainbus-db/platform" not in changes(log),
      f"a Cluster platform made again before the apply: never applied over, step 1 stops ({rc} {err.strip()})")
rc, out, err, log, st = run(st)
got = changes(log)
check(rc == 0 and "delete mainbus-db cluster platform" in got and recovered_from(st) == "platform-aaaaaaaa",
      f"the rerun deletes that fresh one and recovers ({rc} {got[:4]} {err.strip()})")

# >>> 28. stopped between the delete and the apply: the rerun applies >>>
s = fresh_state()
s["objects"]["kustomizations|flux-system|db"]["spec"]["suspend"] = True
del s["objects"]["cluster|mainbus-db|platform"]
del s["objects"]["pgbackup|mainbus-db|platform-initial"]
s["objects"].update([marker("", fresh="uid-fresh")])
rc, out, err, log, st = run(s)
check(rc == 0 and "apply Cluster mainbus-db/platform" in changes(log) and recovered_from(st) == "platform-aaaaaaaa",
      f"the ConfigMap and no Cluster: the recovery is applied, not waited for ({rc} {err.strip()})")
s = fresh_state()
del s["objects"]["cluster|mainbus-db|platform"]
rc, out, err, log, st = run(s)
check(rc == 2 and "step 1 refused: Cluster platform does not exist, and no ConfigMap mainbus-db/mainbus-restore" in err
      and not changes(log), f"no Cluster and no ConfigMap: refused, its archive never purged ({rc} {err.strip()})")

# >>> 28b. db suspended already by a plain kubectl patch: Flux would drop it >>>
s = fresh_state()
db = s["objects"]["kustomizations|flux-system|db"]
db["spec"]["suspend"], db["_suspend_owners"] = True, ["kubectl-patch"]
s["flux"] = True
rc, out, err, log, st = run(s)
got = changes(log)
check(rc == 0 and got[:2] == ["patch flux-system kustomization/db True", "apply Kustomization flux-system/db"]
      and "mainbus-restore" in st["objects"]["kustomizations|flux-system|db"].get("_suspend_owners", [])
      and recovered_from(st) == "platform-aaaaaaaa",
      f"a suspend kubectl's own manager set: taken by mainbus-restore too, Flux keeps it, recovered ({rc} {got[:3]} "
      f"{err.strip()})")
ssa = [c["argv"] for c, _ in applies(log, "Kustomization")]
check(ssa and "--server-side" in ssa[0] and "--field-manager=mainbus-restore" in ssa[0] and "--force-conflicts" in ssa[0],
      f"the field alone is applied server side under mainbus-restore ({ssa})")

# >>> 28c. the Cluster Ready, but on timeline 1: not a recovered database >>>
s = fresh_state()
s["recovered_timeline"] = 1
rc, out, err, log, st = run(s)
check(rc == 1 and "stopped at step 1: Cluster platform is Ready, but on timeline 1" in err
      and "apply Backup mainbus-db/platform-after-restore" not in changes(log)
      and st["objects"]["kustomizations|flux-system|db"]["spec"]["suspend"] is True,
      f"a Cluster Ready on timeline 1 after the recovery: stopped, no Backup, db kept suspended ({rc} {err.strip()})")
s = restored_state()
s["objects"]["cluster|mainbus-db|platform"]["status"]["timelineID"] = 1
rc, out, err, log, st = run(s)
check(rc == 1 and re.search(r"^Cluster platform is the restored one\s+FAILED: uid uid-restored, ConfigMap "
                            r"mainbus-restore names uid-restored, timeline 1$", out, re.M),
      f"step 5: the Cluster the ConfigMap names, on timeline 1, is not the restored one ({rc} {err.strip()})")

# >>> 29. customer claims: one gone before the old cluster, one whose namespace never comes >>>
s = fresh_state()
s["objects"].update([lh_backup("backup-gone", "c-gone", "data", "2026-11-20T02:00:00Z", "pvc-9")])
rc, out, err, log, st = run(s)
check(rc == 0 and re.search(r"^c-gone/data\s+backup-gone\s+2026-11-20T02:00:00Z\s+left out: older than "
                            r"platform-aaaaaaaa's oldest base backup", out, re.M)
      and "left out, not restored (named in step 4): c-gone/data" in out
      and "apply PersistentVolumeClaim c-gone/data" not in changes(log) and out.rstrip().endswith("done."),
      f"a claim backed up before the old cluster's oldest base backup is left out and named, exit 0 ({rc} {err})")
s = fresh_state()
s["objects"].update([lh_backup("backup-new-c", "c-new", "data", MADE, "pvc-8")])
rc, out, err, log, st = run(s)
check(rc == 1 and "failed: namespace c-new does not exist" in out and "customer claims not restored (c-new/data)" in err,
      f"a recent claim whose namespace never comes: failed, exit 1 ({rc} {err.strip()})")

# >>> 30. steps 2 and 3 never replace a claim that is not fresh >>>
s = restored_state()
s["objects"].update([obj("pvc", "mainbus-forgejo", "forgejo-data", spec={"volumeName": "pvc-live"},
                         status={"phase": "Bound"}, metadata={"creationTimestamp": ago(30 * 24 * 60)})])
rc, out, err, log, st = run(s)
check(rc == 2 and "step 2 refused: claim mainbus-forgejo/forgejo-data is bound to pvc-live" in err
      and "was created 720 h ago" in err and not any(c.startswith(("delete", "apply")) or "--replicas=0" in c
                                                      for c in changes(log)),
      f"a live claim of Forgejo, step 1 done: refused, never deleted ({rc} {err.strip()})")

# >>> 31. no en or em dash; the temporary files go >>>
text = SCRIPT.read_text() + Path(__file__).read_text()
check(chr(0x2013) not in text and chr(0x2014) not in text, "no en or em dash in the script or its test")

release()
shutil.rmtree(TMP, ignore_errors=True)
if FAILED:
    sys.exit(f"{len(FAILED)} failed")
print("\nall passed")
