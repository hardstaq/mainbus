"""Offline checks of scripts/mainbus-backup.py, what mainbus backup -e <env>
runs (https://docs.hardstaq.com/mainbus/backups.html#before-the-cycle). A fake kubectl stands in for the
cluster: it keeps its state in a JSON file and logs every call. Run by
mainbus test; needs no cluster.
"""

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
SCRIPT = ROOT / "scripts/mainbus-backup.py"
FAILED = []
GROUP = "recurring-job-group.longhorn.io/backup=enabled"


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILED.append(msg)


FAKE = r'''#!PYTHON
import datetime, json, os, sys
path = os.environ["FAKE_STATE"]
st = json.load(open(path))
argv = sys.argv[1:]
stdin = sys.stdin.read() if "-f" in argv else ""
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"argv": argv, "stdin": stdin}) + "\n")
a = argv[2:] if argv[:1] == ["-n"] else argv


def done(text=""):
    json.dump(st, open(path, "w"))
    if text:
        print(text)
    sys.exit(0)


def fail(text):
    json.dump(st, open(path, "w"))
    sys.stderr.write(text + "\n")
    sys.exit(1)


def strip(o):
    return {k: v for k, v in o.items() if not k.startswith("_")}


if st.get("fail_reads"):
    sys.stderr.write("The connection to the server was refused\n")
    sys.exit(1)
if a[:3] == ["get", "configmap", "mainbus-environment"]:
    done(json.dumps({"data": {"mainbus_environment": st.get("env_name", "lab"), "backup_cluster_id": "bbbbbbbb"}}))
if a[:2] == ["get", "volumes.longhorn.io"]:
    # The label selector, as the API server applies it.
    sel = a[a.index("-l") + 1].split("=", 1) if "-l" in a else None
    done(json.dumps({"items": [v for v in st["volumes"]
                               if not sel or (v["metadata"].get("labels") or {}).get(sel[0]) == sel[1]]}))
if a[:3] == ["get", "pvc", "-A"]:
    done(json.dumps({"items": st["pvcs"]}))
if a[:2] == ["get", "backups.postgresql.cnpg.io"]:
    done(json.dumps({"items": st["pgbackups"]}))
if a[:2] == ["get", "backups.longhorn.io"]:
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for name, b in list(st["backups"].items()):
        s = b.setdefault("status", {})
        if s.get("state") in ("Completed", "Error", "Unknown", "Deleting") and "_unread" not in b:
            continue
        if b["metadata"].get("deletionTimestamp"):
            s["state"] = "Deleting"
            continue
        b["_seen"] = b.get("_seen", 0) + 1
        vol = b["metadata"]["labels"]["backup-volume"]
        outcome = st.get("outcome", {}).get(vol, "complete")
        if outcome == "gone" and b["_seen"] >= 2:
            del st["backups"][name]
        elif b["_seen"] < st.get("complete_after", 2) or outcome == "stuck":
            s.update(state="InProgress", progress=40)
        elif outcome == "error":
            s.update(state="Error", error="the backup target is unreachable",
                     messages={"ReconcileInfo": "waiting for the snapshot"})
        elif outcome in ("Unknown", "Deleting"):
            s.update(state=outcome)
        elif outcome == "unread" and b.get("_unread", 1) > 0:
            # Completed seen before Longhorn read the backup's config back
            # (its claim label, its time), for this many reads.
            b["_unread"] = b.get("_unread", st.get("unread_reads", 3)) - 1
            s.update(state="Completed", progress=100, url=f"s3://longhorn@us-east-1/?backup={name}&volume={vol}")
        else:
            b.pop("_unread", None)
            s.update(state="Completed", progress=100, size="1048576", volumeSize="2147483648",
                     backupCreatedAt=now, snapshotCreatedAt=b.get("_snapshot_at", now),
                     url=f"s3://longhorn@us-east-1/?backup={name}&volume={vol}", labels=b["spec"]["labels"])
    done(json.dumps({"items": [strip(b) for b in st["backups"].values()]}))
if len(a) >= 2 and a[0] == "get" and a[1].startswith("snapshots.longhorn.io/"):
    name = a[1].split("/", 1)[1]
    s = st["snapshots"].get(name)
    if s is None:
        fail("NotFound")
    s["_gets"] = s.get("_gets", 0) + 1
    s["status"] = {"readyToUse": s["_gets"] >= 2 and s["spec"]["volume"] not in st.get("never_ready", [])}
    done(json.dumps(strip(s)))
if a[:2] == ["create", "-f"]:
    o = json.loads(stdin)
    kind, name = o["kind"], o["metadata"]["name"]
    vol = o["spec"].get("volume") or o["metadata"]["labels"]["backup-volume"]
    if vol in st.get("fail_create", {}).get(kind, []):
        fail(f"Error from server (InternalError): error when creating \"STDIN\": {kind} {name} refused")
    store = st["snapshots"] if kind == "Snapshot" else st["backups"]
    if name in store:
        fail(f"Error from server (AlreadyExists): error when creating \"STDIN\": {kind.lower()}s.longhorn.io "
             f"\"{name}\" already exists")
    store[name] = o if kind == "Snapshot" else dict(o, status={"state": "InProgress"})
    done(f"{kind.lower()}.longhorn.io/{name} created")
if a[:3] == ["get", "cluster", "platform"]:
    done(json.dumps({"status": {"currentPrimary": st["primary"]} if st["primary"] else {}}))
if a[:1] == ["exec"] and a[1] == st["primary"]:
    if "pg_switch_wal" in a[-1]:
        if st.get("switch_fails"):
            fail("ERROR:  recovery is in progress\ncommand terminated with exit code 1")
        st["switched"] = True
        done(st["seg"])
    if "pg_stat_archiver" in a[-1]:
        st["polls"] = st.get("polls", 0) + 1
        after = st.get("wal_after", 2)
        if st.get("switched") and after >= 0 and st["polls"] >= after:
            done(st.get("archived", st["seg"]) + "|2026-12-09 10:00:01.123+00|0||")
        done("000000010000000000000004|2026-12-09 09:00:00.000+00|3|000000010000000000000005|2026-12-09 09:59:00+00")
sys.stderr.write(f"fake kubectl: unhandled {argv}\n")
sys.exit(1)
'''


def ks(ns, claim, pv):
    return {"pvName": pv, "pvStatus": "Bound", "namespace": ns, "pvcName": claim,
            "lastPVCRefAt": "", "lastPodRefAt": "", "workloadsStatus": [{"podName": "x-0", "podStatus": "Running"}]}


def volume(name, ns="", claim="", group=True, **status):
    kstat = ks(ns, claim, name) if ns else {"pvName": "", "pvStatus": "", "namespace": ""}
    kstat.update(status)
    return {"metadata": {"name": name, "labels": {"recurring-job-group.longhorn.io/backup": "enabled"} if group else {}},
            "status": {"kubernetesStatus": kstat}}


def pvc(ns, name, vol, cls="longhorn", phase="Bound"):
    return {"metadata": {"namespace": ns, "name": name}, "spec": {"storageClassName": cls, "volumeName": vol},
            "status": {"phase": phase}}


VOLUMES = [
    volume("pvc-forgejo", "mainbus-forgejo", "forgejo-data"),
    volume("pvc-vault", "mainbus-vaultwarden", "vaultwarden-data"),
    volume("pvc-acme", "c-acme", "data"),
    volume("pvc-loose"),
    # Not in the group (the platform database's, longhorn-nobackup): never backed up.
    volume("pvc-db", "mainbus-db", "platform-1", group=False),
]
PVCS = [pvc("mainbus-forgejo", "forgejo-data", "pvc-forgejo"), pvc("mainbus-vaultwarden", "vaultwarden-data", "pvc-vault"),
        pvc("c-acme", "data", "pvc-acme"), pvc("mainbus-db", "platform-1", "pvc-db", cls="longhorn-nobackup")]
CLAIMS = {"pvc-forgejo": "mainbus-forgejo/forgejo-data", "pvc-vault": "mainbus-vaultwarden/vaultwarden-data",
          "pvc-acme": "c-acme/data"}
PGBACKUPS = [{"metadata": {"name": "platform-daily-20261209010000"}, "spec": {"cluster": {"name": "platform"}},
              "status": {"phase": "completed", "stoppedAt": "2026-12-09T01:03:00Z"}}]
SEG = "000000010000000000000005"
TMP = Path(tempfile.mkdtemp(prefix="mainbus-backup-test-"))
KUBECTL = TMP / "kubectl"
KUBECTL.write_text(FAKE.replace("PYTHON", sys.executable, 1))
KUBECTL.chmod(0o755)
KUBECONFIG = TMP / "kubeconfig"
KUBECONFIG.write_text("")

# The environment's lock as mainbus backup holds it: a lock file naming a
# live pid, held with flock(2). The script refuses a real run without it.
LOCK_DIR = TMP / "lock"
LOCK_DIR.mkdir()
# The lock of the environment lab, named as the CLI names it (mainbus-<env>.lock).
LOCK_ENV_NAME = "lab"
LOCK_FILE = LOCK_DIR / f"mainbus-{LOCK_ENV_NAME}.lock"
HOLDER = subprocess.Popen(["flock", str(LOCK_FILE), "sleep", "3600"], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
LOCK_FILE.write_text(f"pid {HOLDER.pid}, mainbus backup, by test@host, from {ROOT}, since now\n")
for _ in range(500):
    with open(LOCK_FILE) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
        except BlockingIOError:
            break
    time.sleep(0.01)


# The waits, scaled down. A Snapshot's 300 s become 3 s: each poll starts a
# process, and at 0.3 s a loaded machine ran out of time (CI, 24 December
# 2026). The cases that must run out of time wait less.
RUNS_OUT = {"MAINBUS_WAIT_SCALE": "0.001"}


def run(*args, volumes=VOLUMES, pvcs=PVCS, backups=None, pgbackups=PGBACKUPS, env=None, **state):
    """The script against a fresh fake; returns (rc, stdout, stderr, log, state)."""
    st = {"volumes": volumes, "pvcs": pvcs, "pgbackups": pgbackups, "snapshots": {}, "backups": dict(backups or {}),
          "primary": "platform-1", "seg": SEG}
    st.update(state)
    (TMP / "state.json").write_text(json.dumps(st))
    (TMP / "log.jsonl").write_text("")
    e = {k: v for k, v in os.environ.items() if not k.startswith("MAINBUS_") and k != "KUBECONFIG"}
    e.update(MAINBUS_KUBECTL=str(KUBECTL), KUBECONFIG=str(KUBECONFIG), MAINBUS_LOCK_ENV=LOCK_ENV_NAME,
             MAINBUS_LOCK_PID=str(HOLDER.pid), MAINBUS_LOCK_DIR=str(LOCK_DIR),
             MAINBUS_WAIT_SCALE="0.01", FAKE_STATE=str(TMP / "state.json"), FAKE_LOG=str(TMP / "log.jsonl"))
    for k, v in (env or {}).items():
        if v is None:
            e.pop(k, None)
        else:
            e[k] = v
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "--env", "lab", *args], env=e,
                       capture_output=True, text=True, timeout=120)
    log = [json.loads(line) for line in (TMP / "log.jsonl").read_text().splitlines()]
    return r.returncode, r.stdout, r.stderr, log, json.loads((TMP / "state.json").read_text())


def applies(log):
    return [json.loads(c["stdin"]) for c in log if "create" in c["argv"] or "apply" in c["argv"]]


def switched(log):
    return any("pg_switch_wal" in " ".join(c["argv"]) for c in log)


def row(out, claim):
    return next((line.split() for line in out.splitlines() if line.startswith(claim + " ")), [])


def last(out):
    return out.rstrip().splitlines()[-1] if out.strip() else ""


try:
    # >>> 1. the happy path >>>
    rc, out, err, log, st = run()
    check(rc == 0, f"the happy path exits 0 ({rc}, {err.strip()})")
    objs = applies(log)
    snaps = [o for o in objs if o["kind"] == "Snapshot"]
    backs = [o for o in objs if o["kind"] == "Backup"]
    check(len(snaps) == 3 and len(backs) == 3, "one Snapshot and one Backup per volume of the group with a claim")
    check(any(c["argv"][2:5] == ["get", "volumes.longhorn.io", "-l"] and GROUP in c["argv"] for c in log)
          and not any(o["spec"].get("volume") == "pvc-db" for o in snaps),
          "only the volumes of the group backup are read (-l) and backed up, not the platform database's")
    check(all(c["argv"][2] == "create" for c in log if "-f" in c["argv"]),
          "Snapshots and Backups are created, never applied over one of the same name")
    names = [o["metadata"]["name"] for o in snaps]
    check(all(re.fullmatch(r"before-\d{12}-pvc-(forgejo|vault|acme)", n) for n in names)
          and len({n.split("-")[1] for n in names}) == 1, f"the names are before-<UTC minute>-<volume> ({names})")
    for v in VOLUMES[:3]:
        n = v["metadata"]["name"]
        name = next((x for x in names if x.endswith("-" + n)), "")
        snap = {"apiVersion": "longhorn.io/v1beta2", "kind": "Snapshot",
                "metadata": {"name": name, "namespace": "longhorn-system",
                             "labels": {"mainbus.hardstaq.com/before-cycle": "true"}},
                "spec": {"volume": n, "createSnapshot": True}}
        back = {"apiVersion": "longhorn.io/v1beta2", "kind": "Backup",
                "metadata": {"name": name, "namespace": "longhorn-system",
                             "labels": {"backup-volume": n, "backup-target": "default"}},
                "spec": {"snapshotName": name, "backupMode": "incremental",
                         "labels": {"longhorn.io/volume-access-mode": "rwo",
                                    "KubernetesStatus": json.dumps(v["status"]["kubernetesStatus"],
                                                                   separators=(",", ":"))}}}
        check(snap in snaps, f"the Snapshot of {n} is the doc's, labelled before-cycle")
        check(back in backs, f"the Backup of {n} is the doc's: incremental, target default, rwo, compact KubernetesStatus")
    kinds = [o["kind"] for o in objs]
    check(kinds == ["Snapshot"] * 3 + ["Backup"] * 3, f"every Snapshot comes before the first Backup ({kinds})")
    seen = [c["argv"] for c in log]
    first_backup = next(i for i, c in enumerate(log) if "create" in c["argv"] and '"Backup"' in c["stdin"])
    check(all(f"snapshots.longhorn.io/{n}" in sum(seen[:first_backup], []) for n in names),
          "the Snapshots are read (readyToUse) before the Backups are applied")
    check(all(st["snapshots"][n]["_gets"] >= 2 for n in names), "it waits until each Snapshot is readyToUse")
    for claim in CLAIMS.values():
        r = row(out, claim)
        check(len(r) == 6 and r[2] == "Completed" and r[3] == "1048576", f"the table lists {claim} Completed ({r})")
    check(f"WAL {SEG} archived" in out, "the WAL line says the segment is archived")
    check("base backup: platform-daily-20261209010000 completed" in out, "the base backup line names a completed one")
    check("skipped pvc-loose: no claim" in out, "the volume without a claim is reported as skipped")
    check(all(h in out for h in ("== Snapshots ==", "== Backups ==", "== WAL ==", "== Result ==")), "the step headings")
    check("$ kubectl -n longhorn-system create -f -" in out
          and "$ kubectl -n mainbus-db exec platform-1 -c postgres -- psql -Atc 'select pg_walfile_name(pg_switch_wal())'"
          in out, "each change is printed as $ kubectl ...")
    check(last(out).startswith("mainbus backup: done:") and "mainbus down -e lab" in out
          and "mainbus restore -e lab --from platform-bbbbbbbb" in last(out),
          "the last line says done, what comes next and the server name to restore from")
    check(not any("--kubeconfig" in " ".join(c["argv"]) for c in log), "KUBECONFIG comes from the environment only")
    # <<< 1. the happy path <<<

    # >>> 2. the dry run >>>
    rc, out, err, log, st = run("--dry-run", env={"MAINBUS_LOCK_ENV": None, "MAINBUS_LOCK_PID": None})
    check(rc == 0, f"a dry run exits 0, without the lock ({rc}, {err.strip()})")
    check(not applies(log) and not switched(log), "a dry run applies nothing and switches no WAL")
    check(len(re.findall(r"before-\d{12}-pvc-(?:forgejo|acme)", out)) >= 4, "a dry run prints the planned names")
    check("[dry run] $ kubectl -n longhorn-system create -f -" in out and "[dry run] $ kubectl -n mainbus-db exec" in out,
          "a dry run prints each change as [dry run] $ kubectl ...")
    check(row(out, "c-acme/data")[2:3] == ["planned"] and "not switched (dry run)" in out,
          "the table says planned, the WAL not switched")
    check(last(out) == "mainbus backup: dry run: nothing was changed.", "the dry run's last line")
    # <<< 2. the dry run <<<

    # >>> 3. a Backup stays InProgress >>>
    rc, out, err, log, st = run("--timeout", "100", outcome={"pvc-acme": "stuck"})
    check(rc == 1, f"a Backup still running at the timeout exits 1 ({rc})")
    check(row(out, "c-acme/data")[2:3] == ["InProgress"] and row(out, "mainbus-forgejo/forgejo-data")[2:3] == ["Completed"],
          "the table shows it InProgress, the other Completed")
    check("NOT done: c-acme/data" in out and "Rerun mainbus backup -e lab" in out, "the last line says what is not done")
    check(switched(log), "the WAL is switched even when a Backup is not done")
    # <<< 3 <<<

    # >>> 4. a Backup in Error, Unknown, Deleting or gone >>>
    rc, out, err, log, st = run(outcome={"pvc-forgejo": "error"})
    check(rc == 1 and row(out, "mainbus-forgejo/forgejo-data")[2:3] == ["Error:"]
          and "the backup target is unreachable" in out and "waiting for the snapshot" not in out,
          f"a Backup in Error exits 1 and the table says why, from status.error ({rc})")
    for outcome, state in (("Unknown", "Unknown"), ("Deleting", "Deleting"), ("gone", "gone:")):
        # A wait of 100 s (scaled) that only the Backup's end can cut short.
        t = time.monotonic()
        rc, out, err, log, st = run("--timeout", "100000", outcome={"pvc-acme": outcome})
        check(rc == 1 and row(out, "c-acme/data")[2:3] == [state] and time.monotonic() - t < 30,
              f"a Backup {outcome}: the wait for it ends at once, exit 1 ({rc} {row(out, 'c-acme/data')})")
    # <<< 4 <<<

    # >>> 5. the WAL: never archived, no primary, a failed or odd switch, odd archived names >>>
    rc, out, err, log, st = run(wal_after=-1, env=RUNS_OUT)
    check(rc == 1 and f"WAL {SEG} NOT archived" in out and "failed_count 3, last_failed_wal 000000010000000000000005"
          in out and "the WAL" in last(out), f"a WAL never archived exits 1 and shows the archiver's failures ({rc})")
    for what, kw, words in (("no current primary", {"primary": None}, "no current primary"),
                            ("a failed switch", {"switch_fails": True}, "recovery is in progress"),
                            ("an empty answer", {"seg": ""}, "pg_switch_wal answered ''"),
                            ("a cut answer", {"seg": "0000000100000000"}, "pg_switch_wal answered '0000000100000000'"),
                            ("a history file archived", {"archived": "00000002.history"}, "NOT archived")):
        rc, out, err, log, st = run(**kw)
        check(rc == 1 and words in out and "the WAL" in last(out), f"{what}: the WAL is not done, exit 1 ({rc})")
    rc, out, err, log, st = run(archived=SEG + ".00000028.backup")
    check(rc == 0 and f"WAL {SEG} archived" in out, f"a base backup's history file of the segment counts ({rc})")
    rc, out, err, log, st = run(pgbackups=[dict(PGBACKUPS[0], status={"phase": "failed"})])
    check(rc == 1 and "base backup: NONE completed" in out and "the base backup" in last(out),
          f"no completed base backup of the platform database: not done ({rc})")
    # <<< 5 <<<

    # >>> 6. a rerun with a Backup still running >>>
    vk = json.dumps(VOLUMES[0]["status"]["kubernetesStatus"], separators=(",", ":"))
    old = "before-202612090800-pvc-forgejo"

    def earlier(state, name=old, **meta):
        return {name: {"apiVersion": "longhorn.io/v1beta2", "kind": "Backup",
                       "metadata": {"name": name, "labels": {"backup-volume": "pvc-forgejo",
                                                             "backup-target": "default"}, **meta},
                       "spec": {"snapshotName": name, "backupMode": "incremental",
                                "labels": {"longhorn.io/volume-access-mode": "rwo", "KubernetesStatus": vk}},
                       "status": {"state": state, "progress": 10}},
                "before-202612080800-pvc-acme": {
                    "metadata": {"name": "before-202612080800-pvc-acme", "labels": {"backup-volume": "pvc-acme"}},
                    "spec": {"labels": {}},
                    "status": {"state": "Completed", "backupCreatedAt": "2026-12-08T08:01:00Z"}}}

    rc, out, err, log, st = run(backups=earlier("InProgress"))
    objs = applies(log)
    check(not any(o["spec"].get("volume") == "pvc-forgejo" or o["metadata"].get("labels", {}).get("backup-volume")
                  == "pvc-forgejo" for o in objs), "no new Snapshot or Backup for the volume with a Backup still running")
    check(f"reusing Backup {old} of mainbus-forgejo/forgejo-data, still InProgress" in out, "it says it reuses it")
    check(rc == 1 and row(out, "mainbus-forgejo/forgejo-data")[1:4] == [old, "Completed,", "earlier"]
          and "mainbus-forgejo/forgejo-data (Completed, earlier run)" in last(out)
          and "made now" not in out,
          f"the reused Backup is waited on, then its claim is not done: its snapshot is the earlier run's ({rc})")
    check(len([o for o in objs if o["kind"] == "Backup"]) == 2, "a Completed earlier Backup is not reused")
    ended = st["backups"][old]
    ended["status"].update(state="Completed", backupCreatedAt="2026-12-09T08:30:00Z")
    rc, out, err, log, st = run(backups={old: ended})
    check(rc == 0 and any(o["spec"].get("volume") == "pvc-forgejo" for o in applies(log)),
          f"the rerun, the earlier Backup ended: a new one of it, done ({rc} {err.strip()})")
    for what, b in (("Unknown", earlier("Unknown")), ("Deleting", earlier("Deleting")),
                    ("being deleted", earlier("InProgress", deletionTimestamp="2026-12-09T09:00:00Z"))):
        rc, out, err, log, st = run(backups=b)
        check(rc == 0 and "reusing" not in out and any(o["spec"].get("volume") == "pvc-forgejo" for o in applies(log)),
              f"an earlier Backup {what} is never reused: a new one is made ({rc} {err.strip()})")
    # <<< 6 <<<

    # >>> 7. refusals >>>
    for what, kw in (("no MAINBUS_LOCK_ENV", {"env": {"MAINBUS_LOCK_ENV": None}}),
                     ("another environment's lock", {"env": {"MAINBUS_LOCK_ENV": "hlab"}}),
                     ("a lock not held", {"env": {"MAINBUS_LOCK_DIR": str(TMP)}}),
                     ("a pid the lock file does not name", {"env": {"MAINBUS_LOCK_PID": str(os.getpid())}}),
                     ("a missing KUBECONFIG", {"env": {"KUBECONFIG": str(TMP / "nothing")}}),
                     ("an empty group", {"volumes": [VOLUMES[3]]}),
                     ("no volume of Vaultwarden in the group", {"volumes": [v for v in VOLUMES if
                                                                            v["metadata"]["name"] != "pvc-vault"]}),
                     ("Forgejo's volume with no claim", {"volumes": [volume("pvc-forgejo")] + VOLUMES[1:]}),
                     ("a failing first read", {"fail_reads": True})):
        rc, out, err, log, st = run(**kw)
        check(rc == 2 and not applies(log) and not switched(log) and err.startswith("mainbus backup: "),
              f"{what} is refused with exit 2, nothing applied ({rc}, {err.strip()})")
    (TMP / LOCK_FILE.name).unlink(missing_ok=True)
    rc, out, err, *_ = run(env={"MAINBUS_LOCK_ENV": None})
    check("run it as mainbus backup -e lab, which holds its lock" in err, "the lock refusal says how to run it")
    rc, out, err, log, st = run(volumes=[v for v in VOLUMES if v["metadata"]["name"] != "pvc-forgejo"])
    check(rc == 2 and "no volume of the group backup is bound to mainbus-forgejo/forgejo-data" in err,
          f"no volume of Forgejo in the group: refused, naming it ({rc} {err.strip()})")
    rc, out, err, log, st = run(env_name="hlab")
    check(rc == 2 and not applies(log) and not switched(log) and "is environment hlab, not lab" in err,
          f"the kubeconfig of another environment's cluster is refused, nothing applied ({rc}, {err.strip()})")
    # <<< 7 <<<

    # >>> 8. a newer backup of the claim than this run's; a listing that fails >>>
    future = {"before-299901010000-pvc-acme": {
        "metadata": {"name": "before-299901010000-pvc-acme", "labels": {"backup-volume": "pvc-acme"}},
        "spec": {"labels": {}},
        "status": {"state": "Completed", "backupCreatedAt": "2999-01-01T00:00:00Z", "url": "s3://x/?backup=b&volume=v",
                   "labels": {"KubernetesStatus": json.dumps({"namespace": "c-acme", "pvcName": "data"})}}}}
    rc, out, err, log, st = run(backups=future)
    check(rc == 1 and "Completed, not newest" in out, f"a claim whose newest backup is not this run's fails ({rc})")
    odd = {"odd": {"metadata": {"name": "odd", "labels": {"backup-volume": "pvc-x"}}, "spec": {"labels": {}},
                   "status": {"state": "Completed", "backupCreatedAt": None, "url": "s3://x/?backup=o&volume=x",
                              "labels": {"KubernetesStatus": json.dumps({"namespace": "c-acme", "pvcName": "data"})}}}}
    rc, out, err, log, st = run(backups=odd)
    check(rc == 1 and "Completed, not checked" in out, f"a listing that cannot be made: not checked, exit 1 ({rc})")
    # <<< 8 <<<

    # >>> 9. Completed before Longhorn read the backup back >>>
    rc, out, err, log, st = run(outcome={"pvc-acme": "unread"})
    check(rc == 0 and row(out, "c-acme/data")[2:3] == ["Completed"] and "Completed, not newest" not in out
          and "no KubernetesStatus label" not in err,
          f"a Backup first seen Completed without its claim label is waited on until it has it ({rc} {err.strip()})")
    # <<< 9 <<<

    # >>> 10. historical claims, and claims not in the group >>>
    gone = volume("c-acme-data-restored", "c-acme", "data", pvStatus="Released", lastPVCRefAt="2026-12-01T10:00:00Z")
    rc, out, err, log, st = run(volumes=VOLUMES + [gone])
    check(rc == 0 and "skipped c-acme-data-restored: its claim c-acme/data is gone" in out
          and not any(o["spec"].get("volume") == "c-acme-data-restored" for o in applies(log)),
          f"a volume whose claim is gone is skipped, the live one backed up ({rc} {err.strip()})")
    rc, out, err, log, st = run(pvcs=PVCS + [pvc("c-beta", "files", "pvc-beta")])
    check(rc == 1 and "not backed up: c-beta/files" in out and "c-beta/files (not in the group backup)" in last(out),
          f"a claim of the class longhorn whose volume is not in the group: not done ({rc})")
    # <<< 10 <<<

    # >>> 11. names Longhorn can delete; failures of the changes >>>
    longname = "mainbus-vaultwarden-vaultwarden-data-restored"
    rc, out, err, log, st = run(volumes=VOLUMES[:1] + [volume(longname, "mainbus-vaultwarden", "vaultwarden-data")]
                                + VOLUMES[2:])
    lnames = [o["metadata"]["name"] for o in applies(log) if o["kind"] == "Snapshot"]
    check(rc == 0 and all(len(n) <= 63 for n in lnames) and any(n.startswith("before-") and longname[:20] in n
                                                                  and re.search(r"-[0-9a-f]{8}$", n) for n in lnames),
          f"a long volume name is cut to 63 characters with a hash ({lnames})")
    rc, out, err, log, st = run(never_ready=["pvc-acme"], env=RUNS_OUT)
    check(rc == 1 and row(out, "c-acme/data")[2:5] == ["snapshot", "not", "ready"]
          and not any(o["kind"] == "Backup" and o["metadata"]["labels"]["backup-volume"] == "pvc-acme"
                      for o in applies(log)), f"a Snapshot never ready: no Backup of it, exit 1 ({rc})")
    for kind in ("Snapshot", "Backup"):
        rc, out, err, log, st = run(fail_create={kind: ["pvc-acme"]})
        check(rc == 1 and row(out, "c-acme/data")[2:3] == ["failed:"] and "c-acme/data (failed:" in last(out),
              f"a {kind} that cannot be created: failed, exit 1 ({rc})")
    for _ in range(3):
        rc, out, err, log, st = run()
        taken = {o["metadata"]["name"]: o for o in applies(log) if o["kind"] == "Backup"}
        rc, out, err, log, st = run(backups={n: dict(o, status={"state": "Completed",
                                                                "backupCreatedAt": "2026-01-01T00:00:00Z"})
                                             for n, o in taken.items()})
        if set(taken) & {o["metadata"]["name"] for o in applies(log)}:
            break  # both runs in the same minute
    check(rc == 1 and "already exists" in out,
          f"names of this minute taken already: failed, never taken as this run's ({rc} {last(out)})")
    # <<< 11 <<<

    # >>> 12. no en or em dash >>>
    text = SCRIPT.read_text() + Path(__file__).read_text()
    check(chr(0x2013) not in text and chr(0x2014) not in text, "the script and its test have no en or em dash")
    check(os.access(SCRIPT, os.X_OK) and SCRIPT.read_text().startswith("#!/usr/bin/env python3\n"),
          "the script is executable")
    # <<< 12 <<<
finally:
    try:
        os.killpg(HOLDER.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    HOLDER.wait()
    shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{len(FAILED)} failed" if FAILED else "\nall passed")
sys.exit(1 if FAILED else 0)
