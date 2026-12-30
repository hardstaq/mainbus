#!/usr/bin/env python3
"""https://docs.hardstaq.com/mainbus/backups.html#restore, steps 0 to 5 and the operator's VPN peer, run by
mainbus restore -e <env> (which holds the environment's lock and asks for the
name and the code first).

    mainbus-restore.py --env ENV [--from platform-<8 hex> | <8 hex>] [--dry-run]
                       [--plan-out FILE | --plan FILE]

--from is the old server name to restore the platform database from. Without
it: the one step 1 of an earlier run started from, else the only older
platform-<id> with a base backup the backup gateway lists (with more than
one, step 0 refuses and --from picks). --dry-run reads the cluster, prints
every change it would make and changes nothing. --plan-out FILE (with
--dry-run) writes what step 0 chose, the old server and the backup of every
claim; --plan FILE makes a real run refuse at step 0 when its own choice
differs: what mainbus restore showed before its question is what it restores.

Each step checks what an earlier run finished and skips it, so a rerun after
a failure goes on where it stopped. kubectl is MAINBUS_KUBECTL (else the one
on PATH), on the KUBECONFIG of the environment. MAINBUS_WAIT_SCALE multiplies
every timeout and poll interval (the tests set it small).

Exit 0: done. 1: a change or a wait failed, a customer claim was not
restored or a check failed (rerun it). 2: refused before any change of a step.
"""

import argparse
import datetime
import fcntl
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BR = ROOT / "scripts/backup-restore.py"
_spec = importlib.util.spec_from_file_location("backup_restore", BR)
_br = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_br)
restored_name = _br.restored_name

KUBECTL = os.environ.get("MAINBUS_KUBECTL") or shutil.which("kubectl")
SCALE = float(os.environ.get("MAINBUS_WAIT_SCALE") or 1)
# (timeout, poll) in seconds, before SCALE
FLUX_READY, LISTING, NAMESPACES, CHECK = (600, 15), (600, 15), (600, 15), (1200, 15)
CLUSTER_READY, RESTORE_START, RESTORE_DONE = (1800, 15), (300, 5), (1800, 15)
DELETE, ROLLOUT, FORGEJO_ROLLOUT = 600, 300, 600
# Seconds one kubectl call may take (not scaled): one that hangs on a
# stalled connection ends as an error. A call with its own --timeout gets
# that and a minute.
CALL_TIMEOUT = 300
# Step 1 deletes Cluster platform, and steps 2 and 3 a claim, only when
# mainbus up made it this recently: the fresh, empty database and claims of
# the doc's steps, not live ones.
FRESH_HOURS = 6
# A volume backup made this long before the cluster started: the database,
# recovered to the end of the old archive, may be that much ahead of it.
STALE_HOURS = 2
# Step 1's record, in mainbus-db: "from", the old server it restores from;
# "fresh", the uid of the fresh Cluster platform it deletes (empty when none
# was there); "restored", the uid of the Cluster platform it applied. A rerun
# deletes only the Cluster named "fresh" or a fresh one, and takes only the
# one named "restored" as the restored database, even once Flux has dropped
# its recovery stanza (https://docs.hardstaq.com/mainbus/backups.html).
MARKER = "mainbus-restore"
# The field manager of every change: Flux's kustomize-controller takes over
# the fields of the managers whose name starts with "kubectl" and drops what
# its manifests do not set (a plain kubectl patch's spec.suspend among them,
# https://docs.hardstaq.com/mainbus/local-environment.html); those of other
# managers it leaves alone.
FIELD_MANAGER = "mainbus-restore"
FORGEJO, VAULTWARDEN = "mainbus-forgejo/forgejo-data", "mainbus-vaultwarden/vaultwarden-data"
SERVER = re.compile(r"^(platform-)?([0-9a-f]{8})$")
DRY = False
STEP = [0]


class KubeError(Exception):
    pass


class Refused(Exception):
    pass


class Stopped(Exception):
    pass


def secs(t):
    return max(1, round(t * SCALE))


def call_timeout(args):
    for a in args:
        m = re.fullmatch(r"--timeout=(\d+)s", a)
        if m:
            return int(m.group(1)) + 60
    return CALL_TIMEOUT


def kubectl(*args, stdin=None):
    t = call_timeout(args)
    try:
        r = subprocess.run([KUBECTL, *args], input=stdin, capture_output=True, text=True, timeout=t)
    except subprocess.TimeoutExpired:
        raise KubeError(f"kubectl {shlex.join(args)} did not end within {t} s")
    except OSError as e:
        raise KubeError(f"cannot run kubectl: {e}")
    if r.returncode:
        raise KubeError(r.stderr.strip() or f"kubectl {shlex.join(args)} exited {r.returncode}")
    return r.stdout


def get_json(*args):
    return json.loads(kubectl(*args, "-o", "json"))


def get_opt(*args):
    """The object, or None when it does not exist. Any other error raises."""
    out = kubectl(*args, "--ignore-not-found", "-o", "json")
    return json.loads(out) if out.strip() else None


def change(*args, stdin=None, note=""):
    line = f"$ kubectl {shlex.join(args)}" + (f"    ({note})" if note else "")
    if DRY:
        print(f"[dry run] {line}", flush=True)
        return ""
    print(line, flush=True)
    out = kubectl(*args, stdin=stdin)
    if out.strip():
        print(out.rstrip(), flush=True)
    return out


def poll(fn, wait):
    timeout, interval = wait[0] * SCALE, wait[1] * SCALE
    deadline = time.monotonic() + timeout
    while True:
        try:
            v = fn()
            if v:
                return v
        except KubeError:
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(interval)


def gw(*args):
    return kubectl("-n", "mainbus-backup", "exec", "deploy/backup-gateway", "--", "gateway", *args)


def gw_change(*args):
    return change("-n", "mainbus-backup", "exec", "deploy/backup-gateway", "--", "gateway", *args)


def set_suspend(ns, obj, value):
    change("-n", ns, "patch", obj, "--type", "merge", f"--field-manager={FIELD_MANAGER}",
           "-p", json.dumps({"spec": {"suspend": value}}, separators=(",", ":")))


def suspended(ns, obj):
    return (get_json("-n", ns, "get", obj).get("spec") or {}).get("suspend") is True


def flux_takes_over(manager):
    """A field manager whose fields Flux's kustomize-controller takes over,
    then drops what its manifests do not set: kubectl's own (kubectl-patch,
    kubectl-client-side-apply, ...), before-first-apply, its own."""
    return manager.startswith("kubectl") or manager in ("before-first-apply", "kustomize-controller")


def durable(o):
    """False when spec.suspend is owned only by managers Flux takes over: a
    patch that set it to the value it had already took no ownership of it.
    True when another manager owns it too, or when the object shows no
    managedFields to judge by."""
    owners = [e.get("manager") or "" for e in ((o.get("metadata") or {}).get("managedFields") or [])
              if "f:suspend" in (((e.get("fieldsV1") or {}).get("f:spec")) or {})]
    return not owners or not all(flux_takes_over(m) for m in owners)


def suspend(ns, obj):
    """Suspends obj under this script's field manager, which Flux leaves
    alone, and reads it back. When it was suspended already, by a manager
    Flux takes over (a plain kubectl patch), the patch changes nothing and
    takes no ownership: an apply of the field alone takes it too, so that
    Flux's next reconcile does not drop it."""
    set_suspend(ns, obj, True)
    if DRY:
        return
    o = get_json("-n", ns, "get", obj, "--show-managed-fields")
    if (o.get("spec") or {}).get("suspend") is True and not durable(o) and o.get("apiVersion") and o.get("kind"):
        part = {"apiVersion": o.get("apiVersion"), "kind": o.get("kind"),
                "metadata": {"name": (o.get("metadata") or {}).get("name"), "namespace": ns},
                "spec": {"suspend": True}}
        change("apply", "--server-side", f"--field-manager={FIELD_MANAGER}", "--force-conflicts", "-f", "-",
               stdin=json.dumps(part), note="suspended already by a field manager Flux takes over: owned now by "
               f"{FIELD_MANAGER} too")
        o = get_json("-n", ns, "get", obj, "--show-managed-fields")
    if (o.get("spec") or {}).get("suspend") is not True:
        raise Stopped(f"{ns} {obj} is not suspended after the patch")
    if not durable(o):
        raise Stopped(f"{ns} {obj} is suspended only by field managers Flux takes over, which its next reconcile "
                      "drops")


def resume(ns, obj):
    set_suspend(ns, obj, False)


_NOTES = set()


def br(*args, stdin=None):
    r = subprocess.run([sys.executable, "-I", str(BR), *args], input=stdin, capture_output=True, text=True)
    if r.returncode:
        raise KubeError(r.stderr.strip() or f"backup-restore.py {args[0]} exited {r.returncode}")
    for line in r.stderr.splitlines():
        if line not in _NOTES:
            _NOTES.add(line)
            print(line, file=sys.stderr)
    return r.stdout


def heading(n, title):
    STEP[0] = n
    print(f"\n== {title} ==", flush=True)


def table(header, rows):
    rows = [header, *rows]
    w = [max(len(str(r[i])) for r in rows) for i in range(len(header))]
    for r in rows:
        print("  ".join(str(c).ljust(w[i]) for i, c in enumerate(r)).rstrip())


def condition(obj, kind):
    for c in ((obj or {}).get("status") or {}).get("conditions") or []:
        if c.get("type") == kind:
            return c.get("status") == "True"
    return False


def lines(text):
    return [s.strip().rstrip("/") for s in text.splitlines() if s.strip()]


def when(text):
    """An RFC 3339 time or a Barman backup id (20261208T010000) as a UTC
    datetime, or None."""
    try:
        t = datetime.datetime.fromisoformat((text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def hours(delta):
    return round(delta.total_seconds() / 3600)


def uid(obj):
    return ((obj or {}).get("metadata") or {}).get("uid") or ""


def timeline(cluster):
    """PostgreSQL's timeline CloudNativePG reports for the Cluster: 1 for a
    fresh one, more once it was recovered from an archive or failed over."""
    t = ((cluster or {}).get("status") or {}).get("timelineID")
    return t if isinstance(t, int) and not isinstance(t, bool) else None


def recovery_source(cluster):
    """The server name the Cluster's recovery stanza restores from, "" when
    it names none, None when it has no recovery stanza."""
    spec = (cluster or {}).get("spec") or {}
    boot = spec.get("bootstrap") or {}
    if "recovery" not in boot:
        return None
    source = (boot.get("recovery") or {}).get("source")
    for e in spec.get("externalClusters") or []:
        if source and e.get("name") == source:
            return (((e.get("plugin") or {}).get("parameters")) or {}).get("serverName") or ""
    return ""


def lock_held(env):
    """True when mainbus <verb> -e env runs this script holding the
    environment's lock: the variables it exported name env and a live pid,
    the lock file names that pid, and the lock is held (as the CLI's
    inside_lock_holder and scripts/rerun-cronjobs.sh judge it)."""
    pid = os.environ.get("MAINBUS_LOCK_PID", "")
    if os.environ.get("MAINBUS_LOCK_ENV") != env or not pid.isdigit() or int(pid) == os.getpid():
        return False
    if not Path(f"/proc/{pid}").exists():
        return False
    lock = Path(os.environ.get("MAINBUS_LOCK_DIR") or "/tmp") / f"mainbus-{env}.lock"
    try:
        if not any(line.startswith(f"pid {pid}, ") for line in lock.read_text().splitlines()):
            return False
        with open(lock) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def store_pending(target, volumes, items, since):
    """What Longhorn has not read from the backup store yet, as far as it can
    change which backup of a claim is the newest: the target not synced, a
    backup volume not synced, its newest backup (status.lastBackupName) not
    listed or not read. A Backup not read yet has no state, and is left out
    of the listing in silence: an older one would be taken.

    Returns (pending, unread). unread are the Backups without a state that
    cannot change the choice: their backup volume's newest backup is read,
    Completed and made before this cluster started, and they were listed
    before that volume's last sync, so they are older than it, or a backup
    its cluster left in progress (never restorable; Longhorn cannot read
    it). Any other Backup without a state is pending: one a sync has just
    listed, before it names it as the newest, among them."""
    st = (target or {}).get("status") or {}
    pending = []
    if not target:
        pending.append("BackupTarget default does not exist")
    elif not st.get("available") or not st.get("lastSyncedAt"):
        pending.append("BackupTarget default is not available and synced (status.available, lastSyncedAt)")
    names = {b["metadata"]["name"]: b for b in items}
    settled, named = {}, set()
    for v in volumes:
        if ((v.get("spec") or {}).get("backupTargetName") or "default") != "default":
            continue
        vs, name = v.get("status") or {}, v["metadata"]["name"]
        vol = (v.get("spec") or {}).get("volumeName") or (v["metadata"].get("labels") or {}).get("backup-volume")
        last = vs.get("lastBackupName")
        lst = ((names.get(last) or {}).get("status") or {}) if last else {}
        if not vs.get("lastSyncedAt"):
            pending.append(f"BackupVolume {name} is not synced (status.lastSyncedAt)")
        elif last and last not in names:
            pending.append(f"BackupVolume {name}'s newest backup {last} is not listed yet")
        elif last and not lst.get("state"):
            pending.append(f"Backup {last}, the newest of BackupVolume {name}, has no state yet")
            named.add(last)
        elif last and vol and lst.get("state") == "Completed":
            made = when(lst.get("backupCreatedAt"))
            if made and made < since:
                settled[vol] = when(vs.get("lastSyncedAt"))
    unread = []
    for n, b in sorted(names.items()):
        if (b.get("status") or {}).get("state") or n in named:
            continue
        synced = settled.get((b["metadata"].get("labels") or {}).get("backup-volume"))
        listed = when(b["metadata"].get("creationTimestamp"))
        if synced and listed and listed < synced:
            unread.append(n)
        else:
            pending.append(f"Backup {n} has no state yet")
    return pending, unread


def listing(items, since, left_out):
    """The newest backup of each claim, leaving out the backups made since
    this cluster started (of its own volumes, the fresh empty ones among
    them), whose names go into left_out."""
    keep = []
    for b in items:
        made = when((b.get("status") or {}).get("backupCreatedAt"))
        if made and made >= since:
            left_out.add(b["metadata"]["name"])
        else:
            keep.append(b)
    out = br("backups", stdin=json.dumps({"items": keep}))
    rows = {}
    for line in out.splitlines()[1:]:
        p = line.split()
        if len(p) == 5:
            rows[p[0]] = tuple(p[1:])
    return rows


def flux_check():
    """(bad, others): ["backup"] when the Flux Kustomization backup is
    missing, not Ready or suspended (step 0 always needs it), and the other
    Kustomizations not suspended and not Ready (step 0 needs them Ready only
    while no restore is in progress: once step 1 started, the platform
    database may be gone and what needs it not Ready)."""
    items = get_json("-n", "flux-system", "get", "kustomizations")["items"]
    byname = {k["metadata"]["name"]: k for k in items}
    bad, others = [], []
    b = byname.get("backup")
    if b is None or (b.get("spec") or {}).get("suspend") or not condition(b, "Ready"):
        bad.append("backup")
    for n, k in sorted(byname.items()):
        if n != "backup" and not (k.get("spec") or {}).get("suspend") and not condition(k, "Ready"):
            others.append(n)
    return bad, others


def step0_check(args):
    heading(0, "0. Check")
    try:
        cm = get_json("-n", "flux-system", "get", "configmap", "mainbus-environment")
    except KubeError as e:
        raise Refused(f"cannot read flux-system/mainbus-environment: {e}")
    data = cm.get("data") or {}
    if data.get("mainbus_environment") != args.env:
        raise Refused(f"the cluster of this kubeconfig is environment {data.get('mainbus_environment') or '(none)'}, "
                      f"not {args.env} (flux-system/mainbus-environment, mainbus_environment)")
    new = data.get("backup_cluster_id", "")
    if not re.match(r"^[0-9a-f]{8}$", new):
        raise Refused("no backup_cluster_id in flux-system/mainbus-environment (mainbus up writes it)")
    replicas = data.get("storage_replicas")
    if not replicas:
        replicas = "2"
        print("storage_replicas is not in flux-system/mainbus-environment: the volumes get 2 replicas")
    marker = get_opt("-n", "mainbus-db", "get", "configmap", MARKER)
    mfrom = ((marker or {}).get("data") or {}).get("from") or ""

    seen = {"bad": None, "others": []}

    def flux_ready():
        seen["bad"], seen["others"] = flux_check()
        return not seen["bad"] and (marker or not seen["others"])
    if not poll(flux_ready, FLUX_READY):
        msg = []
        if "backup" in (seen["bad"] or []):
            msg.append("Flux Kustomization backup is missing, not Ready or suspended: the restore needs the backup "
                       "gateway, and Flux does not order it (https://docs.hardstaq.com/mainbus/backups.html#restore, step 0)")
        if seen["others"] and not marker:
            msg.append("Flux Kustomizations not Ready: " + ", ".join(seen["others"]))
        raise Refused("; ".join(msg) if seen["bad"] is not None else "cannot read the Flux Kustomizations")
    if marker:
        print(f"Flux Kustomization backup is Ready; a restore is in progress (ConfigMap mainbus-db/{MARKER}), so the "
              "others are not required" + (": not Ready: " + ", ".join(seen["others"]) if seen["others"] else ""))
    else:
        print("every Flux Kustomization is Ready (suspended ones skipped, but backup)")

    gwd = get_opt("-n", "mainbus-backup", "get", "deployment", "backup-gateway")
    if not gwd or ((gwd.get("status") or {}).get("availableReplicas") or 0) < 1:
        raise Refused("the backup gateway is not available")

    names = lines(gw("lsf", "--dirs-only", "gateway:db"))
    own = f"platform-{new}"
    listed = ", ".join(names) or "nothing"
    if args.source:
        if args.source == own:
            raise Refused(f"--from {args.source}: that is this cluster's own archive")
        if args.source not in names:
            raise Refused(f"{args.source} is not listed by the gateway; gateway lsf gateway:db lists: {listed}")
        if mfrom and mfrom != args.source:
            if get_opt("-n", "mainbus-db", "get", "cluster", "platform"):
                raise Refused(f"step 1 of an earlier run restores from {mfrom} (ConfigMap mainbus-db/{MARKER}), not "
                              f"{args.source}, and Cluster platform exists. To restore from {args.source} instead: "
                              "suspend the Flux Kustomization db, delete Cluster platform (and the Backup "
                              "platform-after-restore, if step 1 had finished), then run it again with --from "
                              f"{args.source} (https://docs.hardstaq.com/mainbus/backups.html#restore)")
            print(f"step 1 of an earlier run started from {mfrom}, and Cluster platform does not exist: "
                  f"it starts again from {args.source}")
        candidates = [args.source]
    elif mfrom:
        if mfrom not in names:
            raise Refused(f"step 1 of an earlier run restores from {mfrom} (ConfigMap mainbus-db/{MARKER}), which the "
                          f"gateway does not list; gateway lsf gateway:db lists: {listed}")
        print(f"step 1 of an earlier run started from {mfrom} (ConfigMap mainbus-db/{MARKER}): it is the old server")
        candidates = [mfrom]
    else:
        candidates = [n for n in names if re.match(r"^platform-[0-9a-f]{8}$", n) and n != own]
    bases = {}
    for c in candidates:
        base = lines(gw("lsf", "--dirs-only", f"gateway:db/{c}/base"))
        if base:
            bases[c] = (min(base), max(base))
        elif not args.source and not mfrom:
            print(f"{c}: no base backup, not a candidate")
    if not bases:
        raise Refused(f"no older archive with a base backup ({', '.join(candidates) or 'none'}); "
                      f"gateway lsf gateway:db lists: {listed}")
    if len(bases) > 1:
        each = "; ".join(f"{c} (newest base {bases[c][1]})" for c in sorted(bases, key=lambda c: bases[c][1],
                                                                             reverse=True))
        raise Refused(f"{len(bases)} older archives have a base backup: {each}. Which one held the data is not "
                      "known here (the newest base backup can be an installation taken down unrestored): pass "
                      "--from with the server name mainbus backup printed on the old cluster")
    old = next(iter(bases))
    print(f"OLD={old} (newest base {bases[old][1]}, oldest {bases[old][0]}), NEW={own}")

    started = get_json("get", "namespace", "kube-system")["metadata"].get("creationTimestamp")
    since = when(started)
    if not since:
        raise Refused("cannot read when this cluster started (namespace kube-system, creationTimestamp)")
    rows, left_out, seen["pending"] = {}, set(), ["the backup target, volumes and backups of Longhorn were not read"]
    seen["unread"] = []

    def listed_all():
        target = get_opt("-n", "longhorn-system", "get", "backuptargets.longhorn.io", "default")
        volumes = get_json("-n", "longhorn-system", "get", "backupvolumes.longhorn.io")["items"]
        items = get_json("-n", "longhorn-system", "get", "backups.longhorn.io")["items"]
        seen["pending"], seen["unread"] = store_pending(target, volumes, items, since)
        rows.clear()
        left_out.clear()
        rows.update(listing(items, since, left_out))
        return not seen["pending"] and FORGEJO in rows and VAULTWARDEN in rows
    if not poll(listed_all, LISTING):
        if seen["pending"]:
            more = len(seen["pending"]) - 5
            raise Refused("Longhorn has not read the backup store completely yet, so the newest backup of a claim "
                          "may not be listed: " + "; ".join(seen["pending"][:5]) + (f"; and {more} more" if more > 0
                                                                                   else "")
                          + " (kubectl -n longhorn-system get backuptargets,backupvolumes,backups)")
        missing = " and ".join(c for c in (FORGEJO, VAULTWARDEN) if c not in rows)
        raise Refused(f"Longhorn lists no backup of {missing}, made before this cluster started at {started} "
                      "(kubectl -n longhorn-system get backupvolumes)")
    if left_out:
        print(f"left out, made by this cluster (since {started}): " + ", ".join(sorted(left_out)))
    if seen["unread"]:
        more = len(seen["unread"]) - 5
        print("left out, not read by Longhorn and older than the newest backup of their volume (or left in progress "
              "by their cluster): " + ", ".join(seen["unread"][:5]) + (f" and {more} more" if more > 0 else ""))
    table(("CLAIM", "BACKUP", "CREATED", "SIZE", "URL"), [(c, *rows[c]) for c in sorted(rows)])
    newest, oldest = when(bases[old][1]), when(bases[old][0])
    for c in (FORGEJO, VAULTWARDEN):
        made = when(rows[c][1])
        if newest and made and made < newest:
            print(f"WARNING: the backup of {c} ({rows[c][1]}) is older than {old}'s newest base backup "
                  f"({bases[old][1]}): the database will be ahead of it "
                  f"(https://docs.hardstaq.com/mainbus/backups.html#before-the-cycle).")
        elif made and since - made > datetime.timedelta(hours=STALE_HOURS):
            print(f"WARNING: the backup of {c} ({rows[c][1]}) was made {hours(since - made)} h before this cluster "
                  f"started ({started}): the database, recovered to the end of {old}'s archive, can be up to that "
                  "much ahead of it. mainbus backup, run on the old cluster just before mainbus down, makes the "
                  "volume backups current (https://docs.hardstaq.com/mainbus/backups.html#before-the-cycle).")
    plan = {"old": old, "backups": {c: rows[c][0] for c in sorted(rows)}}
    if args.plan_out:
        Path(args.plan_out).write_text(json.dumps(plan, sort_keys=True) + "\n")
    if args.plan:
        compare_plan(args.plan, plan)
    return {"new": new, "old": old, "oldest_base": oldest, "oldest_base_id": bases[old][0], "replicas": str(replicas),
            "cm": cm, "rows": rows}


def compare_plan(path, plan):
    """Refuses when what this run would restore is not what the preview
    showed before the question."""
    try:
        shown = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise Refused(f"cannot read the preview's choice {path}: {e}")
    diff = []
    if shown.get("old") != plan["old"]:
        diff.append(f"the old server is {plan['old']}, the preview showed {shown.get('old')}")
    was, now_ = shown.get("backups") or {}, plan["backups"]
    for c in sorted(set(was) | set(now_)):
        if was.get(c) != now_.get(c):
            diff.append(f"{c}: {now_.get(c) or 'no backup'}, the preview showed {was.get(c) or 'none'}")
    if diff:
        raise Refused("what this run would restore is not what the preview showed before the question: "
                      + "; ".join(diff) + ". Run mainbus restore again to see it")


def fresh(cluster, new):
    """Refuses unless cluster is the fresh, empty database mainbus up made:
    FRESH_HOURS old at most and on PostgreSQL's first timeline (a recovered
    or failed over database is on a later one)."""
    made = when((cluster.get("metadata") or {}).get("creationTimestamp"))
    t = timeline(cluster)
    if not made:
        why = "has no creationTimestamp"
    elif now() - made > datetime.timedelta(hours=FRESH_HOURS):
        why = f"was created {hours(now() - made)} h ago"
    elif t != 1:
        why = f"is on timeline {t}" if t else "reports no timeline (status.timelineID)"
    else:
        return
    raise Refused(f"Cluster platform {why}, not the fresh, empty database mainbus up made (at most {FRESH_HOURS} h "
                  f"old, on timeline 1): mainbus restore deletes it and purges its archive gateway:db/platform-{new} "
                  "only then. Run mainbus down and mainbus up first; after step 1 of "
                  f"https://docs.hardstaq.com/mainbus/backups.html#restore by hand, apply "
                  "its Backup platform-after-restore first, then run it again")


def write_marker(data, note):
    m = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": MARKER, "namespace": "mainbus-db"},
         "data": data}
    change("apply", "--server-side", f"--field-manager={FIELD_MANAGER}", "--force-conflicts", "-f", "-",
           stdin=json.dumps(m), note=note)


def recover(ctx, cluster):
    """Step 1's changes: the fresh Cluster deleted, its archive purged, the
    Cluster recovered from OLD applied. Returns the uid of the one applied."""
    old, new = ctx["old"], ctx["new"]
    try:
        manifest = br("db", "--from", old, "--cluster-id", new, "--flux-values", "-", stdin=json.dumps(ctx["cm"]))
    except KubeError as e:
        raise Refused(f"backup-restore.py db: {e}")
    print(f"manifest from {old}: {len(manifest.splitlines())} lines")
    suspend("flux-system", "kustomization/db")
    if not DRY and uid(get_opt("-n", "mainbus-db", "get", "cluster", "platform")) != uid(cluster):
        raise Stopped("Cluster platform changed while the Flux Kustomization db was being suspended; nothing deleted")
    write_marker({"from": old, "fresh": uid(cluster), "restored": ""},
                 "step 1 started: the Cluster it deletes, so that a rerun deletes no other")
    change("-n", "mainbus-db", "delete", "cluster", "platform", "--ignore-not-found", "--wait",
           f"--timeout={secs(DELETE)}s")
    if not DRY and get_opt("-n", "mainbus-db", "get", "cluster", "platform"):
        raise Stopped("Cluster platform still exists after its delete")
    change("-n", "mainbus-db", "delete", "backups.postgresql.cnpg.io", "--all")
    try:
        gw_change("purge", f"gateway:db/platform-{new}")
    except KubeError as e:
        if "directory not found" not in str(e).lower():
            raise
        print(f"gateway:db/platform-{new} does not exist: nothing to purge")
    change("-n", "mainbus-backup", "rollout", "restart", "deployment", "backup-gateway")
    change("-n", "mainbus-backup", "rollout", "status", "deployment", "backup-gateway", f"--timeout={secs(ROLLOUT)}s")
    if not DRY:
        if not suspended("flux-system", "kustomization/db"):
            raise Stopped("the Flux Kustomization db is no longer suspended: the recovery is not applied")
        again = get_opt("-n", "mainbus-db", "get", "cluster", "platform")
        if again:
            raise Stopped(f"Cluster platform exists again (uid {uid(again)}, created "
                          f"{(again.get('metadata') or {}).get('creationTimestamp')}) before the recovery was applied, "
                          "made by something else than this run: the recovery is not applied")
    change("apply", "--server-side", "--field-manager=kustomize-controller", "-f", "-", stdin=manifest,
           note=f"Cluster platform from {old}")
    if DRY:
        return ""
    applied = get_json("-n", "mainbus-db", "get", "cluster", "platform")
    if recovery_source(applied) != old:
        raise Stopped(f"the Cluster platform applied does not recover from {old} (uid {uid(applied)})")
    write_marker({"from": old, "fresh": uid(cluster), "restored": uid(applied)},
                 "the Cluster restored from the archive, the one a rerun waits for")
    return uid(applied)


# The platform database's clients that no later step restarts (Forgejo and
# Vaultwarden are scaled to zero by steps 2 and 3, wg-portal by the VPN step).
# Each caches what it read from the database it started on: authentik its
# install_id (lru_cache), from which it hashes every OIDC subject, so workers
# that started before step 1 sign people into Vaultwarden as somebody new
# (10 of 20 vaults refused); Grafana its search index, so
# dashboards in the restored database are not found.
DB_CLIENTS = (("mainbus-authentik", "authentik-server"), ("mainbus-authentik", "authentik-worker"),
              ("mainbus-monitoring", "grafana"))


def restart_db_clients():
    for ns, d in DB_CLIENTS:
        change("-n", ns, "rollout", "restart", "deployment", d)
    for ns, d in DB_CLIENTS:
        change("-n", ns, "rollout", "status", "deployment", d, f"--timeout={secs(ROLLOUT)}s")


def step1_database(ctx):
    heading(1, "1. The platform database")
    old = ctx["old"]
    after = get_opt("-n", "mainbus-db", "get", "backups.postgresql.cnpg.io", "platform-after-restore")
    after_ok = bool(after) and (after.get("status") or {}).get("phase") != "failed"
    marker = get_opt("-n", "mainbus-db", "get", "configmap", MARKER)
    mdata = (marker or {}).get("data") or {}
    cluster = get_opt("-n", "mainbus-db", "get", "cluster", "platform")
    cuid, restored = uid(cluster), mdata.get("restored") or ""
    if cluster and not (restored and cuid == restored):
        src = recovery_source(cluster)
        if src is not None:
            if src != old:
                raise Refused(f"Cluster platform recovers from {src or 'a source with no server name'}, not {old}: "
                              + (f"pass --from {src} to go on with it, or " if src else "")
                              + "suspend the Flux Kustomization db and delete it to start again")
            print(f"Cluster platform recovers from {old} (its recovery stanza): it is step 1's restored database")
            write_marker({"from": old, "fresh": mdata.get("fresh") or "", "restored": cuid},
                         "the Cluster restored from the archive, the one a rerun waits for")
            restored = cuid
    if cluster and restored and cuid == restored:
        if after_ok:
            print("done already (Cluster platform is the one step 1 restored, Backup platform-after-restore "
                  "exists): skipped")
            resume("flux-system", "kustomization/db")
            restart_db_clients()
            return
        print(f"in progress (Cluster platform is the one step 1 restored, ConfigMap mainbus-db/{MARKER}): "
              "waiting for it")
    elif after_ok:
        t = timeline(cluster)
        if cluster and not marker and t and t > 1:
            print(f"done by hand (Backup platform-after-restore exists, Cluster platform is on timeline {t}): skipped")
            resume("flux-system", "kustomization/db")
            restart_db_clients()
            return
        if not cluster:
            what = "does not exist"
        elif marker:
            what = f"(uid {cuid}) is not the one ConfigMap mainbus-db/{MARKER} names ({restored or 'none'})"
        else:
            what = f"is on timeline {t or 'unknown'}, not a recovered one"
        raise Refused(f"Backup platform-after-restore exists, so step 1 had finished, but Cluster platform {what}. "
                      f"Starting the recovery again purges gateway:db/platform-{ctx['new']}, what the restored "
                      "database archived since. To do that: suspend the Flux Kustomization db, delete Cluster "
                      "platform (if it exists) and the Backup platform-after-restore, then run it again")
    else:
        if cluster and cuid and cuid == (mdata.get("fresh") or ""):
            print(f"Cluster platform is the fresh one an earlier run started to delete (ConfigMap mainbus-db/{MARKER})")
        elif cluster:
            fresh(cluster, ctx["new"])
        elif not marker:
            raise Refused(f"Cluster platform does not exist, and no ConfigMap mainbus-db/{MARKER} says that step 1 "
                          f"deleted it: gone by other means, its archive gateway:db/platform-{ctx['new']} may be all "
                          "that is left of it, and step 1 purges that archive. If this is the fresh cluster mainbus "
                          "up made: resume the Flux Kustomization db, which makes Cluster platform again, then run it "
                          "again")
        restored = recover(ctx, cluster)
    if not DRY:
        seen = {"ready": False, "timeline": None}

        def ready():
            c = get_json("-n", "mainbus-db", "get", "cluster", "platform")
            if uid(c) != restored:
                raise Stopped(f"Cluster platform was replaced (uid {uid(c)}, step 1 restored {restored}): it is not "
                              "the restored database")
            seen.update(ready=condition(c, "Ready"), timeline=timeline(c))
            # Recovered from an archive, PostgreSQL ends on a later timeline
            # than the old cluster's: a database on timeline 1 is a fresh one.
            return seen["ready"] and (seen["timeline"] or 0) > 1
        if not poll(ready, CLUSTER_READY):
            if seen["ready"]:
                raise Stopped(f"Cluster platform is Ready, but on timeline {seen['timeline'] or 'unknown'} "
                              f"(status.timelineID) after {secs(CLUSTER_READY[0])} s: a database recovered from the "
                              "archive is on timeline 2 or later, a fresh one on 1, so it is not the restored "
                              "database (to start the recovery again: suspend the Flux Kustomization db, delete "
                              "Cluster platform, run it again)")
            raise Stopped(f"Cluster platform is not Ready after {secs(CLUSTER_READY[0])} s "
                          "(kubectl cnpg status platform -n mainbus-db; to start the recovery again: suspend the "
                          "Flux Kustomization db, delete Cluster platform, run it again)")
        print(f"Cluster platform is Ready, on timeline {seen['timeline']}")
    if after:
        print("Backup platform-after-restore failed: it is made again")
        change("-n", "mainbus-db", "delete", "backups.postgresql.cnpg.io", "platform-after-restore",
               "--ignore-not-found", "--wait")
    backup = {"apiVersion": "postgresql.cnpg.io/v1", "kind": "Backup",
              "metadata": {"name": "platform-after-restore", "namespace": "mainbus-db"},
              "spec": {"cluster": {"name": "platform"}, "method": "plugin",
                       "pluginConfiguration": {"name": "barman-cloud.cloudnative-pg.io"}}}
    change("apply", "-f", "-", stdin=json.dumps(backup), note="a base backup of the restored cluster")
    resume("flux-system", "kustomization/db")
    restart_db_clients()


def volume_manifest(ns, claim, row, replicas, helm=None):
    _, _, size, url = row
    args = ["volume", "--pvc", f"{ns}/{claim}", "--url", url, "--size", size, "--replicas", str(replicas)]
    return br(*args, *(["--helm-release", helm] if helm else []))


def wait_restored(vol):
    """None once Longhorn has restored vol, else why not."""
    def get(field):
        return (get_json("-n", "longhorn-system", "get", f"volumes.longhorn.io/{vol}").get("status") or {}).get(field)
    if not poll(lambda: get("restoreInitiated") is True, RESTORE_START):
        return f"Volume {vol} did not start its restore within {secs(RESTORE_START[0])} s"
    if not poll(lambda: get("restoreRequired") is False, RESTORE_DONE):
        return f"Volume {vol} is still restoring after {secs(RESTORE_DONE[0])} s"
    return None


def restore_claim(ns, claim, row, replicas, helm):
    vol, app = restored_name(ns, claim), ns.removeprefix("mainbus-")
    if not row:
        raise Refused(f"Longhorn lists no backup of {ns}/{claim}")
    pvc = get_opt("-n", ns, "get", "pvc", claim)
    bound = ((pvc or {}).get("spec") or {}).get("volumeName")
    if pvc and bound == vol:
        print(f"{ns}/{claim} is bound to {vol} already: the apply is skipped")
    else:
        if pvc:
            made = when((pvc.get("metadata") or {}).get("creationTimestamp"))
            if not made or now() - made > datetime.timedelta(hours=FRESH_HOURS):
                age = f"was created {hours(now() - made)} h ago" if made else "has no creationTimestamp"
                raise Refused(f"claim {ns}/{claim} is bound to {bound or 'nothing'}, not {vol}, and {age}: not the "
                              f"fresh, empty claim mainbus up made (at most {FRESH_HOURS} h old). If it is to be "
                              f"replaced: scale {app} to zero, delete the claim by hand, run it again")
        try:
            manifest = volume_manifest(ns, claim, row, replicas, helm)
        except KubeError as e:
            raise Refused(f"backup-restore.py volume: {e}")
        print(f"{ns}/{claim} from {row[0]} ({row[1]}, {row[2]} bytes)")
        suspend("flux-system", f"kustomization/{app}")
        if helm:
            suspend(ns, f"helmrelease/{helm}")
        change("-n", ns, "scale", "deployment", app, "--replicas=0")
        change("-n", ns, "delete", "pvc", claim, "--ignore-not-found", "--wait", f"--timeout={secs(DELETE)}s")
        change("apply", "--server-side", f"--field-manager={FIELD_MANAGER}", "-f", "-", stdin=manifest,
               note=f"Volume, PV and claim {vol}")
    if not DRY:
        why = wait_restored(vol)
        if why:
            raise Stopped(why)
        print(f"Volume {vol} is restored")
    if helm:
        resume(ns, f"helmrelease/{helm}")
    resume("flux-system", f"kustomization/{app}")
    if helm:
        change("-n", ns, "scale", "deployment", app, "--replicas=1")
        change("-n", ns, "rollout", "status", "deployment", app, f"--timeout={secs(FORGEJO_ROLLOUT)}s")


def step2_forgejo(ctx):
    heading(2, "2. Forgejo's data")
    restore_claim("mainbus-forgejo", "forgejo-data", ctx["rows"].get(FORGEJO), ctx["replicas"], "forgejo")
    # The CI spawner's Forgejo token was made in the database step 1 replaced:
    # it answers 401 until a new pod's init container makes another. Not
    # waited for: nothing after this needs CI.
    change("-n", "mainbus-ci", "rollout", "restart", "deployment", "runner-spawner")


def step3_vaultwarden(ctx):
    heading(3, "3. Vaultwarden's data")
    restore_claim("mainbus-vaultwarden", "vaultwarden-data", ctx["rows"].get(VAULTWARDEN), ctx["replicas"], None)


def step4_customers(ctx):
    """Returns the claims not restored. A claim whose newest backup is older
    than the old archive's oldest base backup was not backed up while the old
    cluster ran (a customer or claim gone before it): left out, and named."""
    heading(4, "4. Customer volumes")
    rows = ctx["rows"]
    claims = sorted(c for c in rows if c.split("/")[0].startswith("c-"))
    for c in sorted(rows):
        if c not in claims and c not in (FORGEJO, VAULTWARDEN):
            print(f"not restored by mainbus restore: {c}")
    if not claims:
        print("no customer claim in the listing")
        return []
    state, wait = {}, []
    cutoff = ctx["oldest_base"]
    for c in claims:
        made = when(rows[c][1])
        if cutoff and (not made or made < cutoff):
            state[c] = (f"left out: older than {ctx['old']}'s oldest base backup ({ctx['oldest_base_id']}); "
                        f"restore it by hand (https://docs.hardstaq.com/mainbus/backups.html#restore, step 4) if it is still "
                        "wanted")
            ctx["left_out"].append(c)
    need, have = {c.split("/")[0] for c in claims if c not in state}, set()

    def namespaces():
        have.update(n["metadata"]["name"] for n in get_json("get", "namespaces")["items"])
        return need <= have
    if need:
        poll(namespaces, (0, 0) if DRY else NAMESPACES)
    for c in claims:
        if c in state:
            continue
        ns, claim = c.split("/")
        vol = restored_name(ns, claim)
        if ns not in have:
            state[c] = ("waits: " if DRY else "failed: ") + \
                f"namespace {ns} does not exist (customer-objects applies it once Forgejo answers)"
            continue
        pvc = get_opt("-n", ns, "get", "pvc", claim)
        bound = ((pvc or {}).get("spec") or {}).get("volumeName")
        if pvc and bound == vol:
            state[c] = "restored earlier"
        elif pvc:
            state[c] = (f"refused: claim {c} exists already, bound to {bound or 'nothing'}: scale its workload "
                        "to zero, delete the claim, rerun")
            continue
        else:
            try:
                change("apply", "--server-side", f"--field-manager={FIELD_MANAGER}", "-f", "-",
                       stdin=volume_manifest(ns, claim, rows[c], ctx["replicas"]), note=f"{c} from {rows[c][0]}")
                state[c] = "planned" if DRY else "restored"
            except KubeError as e:
                state[c] = f"failed: {e}"
                continue
        wait.append(c)
        ctx["restored"].append((ns, claim))
    for c in wait if not DRY else []:
        why = wait_restored(restored_name(*c.split("/")))
        if why:
            state[c] = f"failed: {why}"
    table(("CLAIM", "BACKUP", "CREATED", "STATE"), [(c, rows[c][0], rows[c][1], state[c]) for c in claims])
    return [c for c in claims if not state[c].startswith(("restored", "planned", "waits", "left out"))]


def step5_checks(ctx):
    """Returns the checks that failed."""
    heading(5, "5. Check")
    if DRY:
        print("skipped in a dry run")
        return []

    def cluster(cond):
        c = get_json("-n", "mainbus-db", "get", "cluster", "platform")
        return condition(c, cond), f"{cond} is not True"

    def recovered():
        """The Cluster step 1 restored (or step 1 by hand: no ConfigMap), and
        on a later timeline than 1, as a database recovered from an archive
        is."""
        c = get_json("-n", "mainbus-db", "get", "cluster", "platform")
        marker = get_opt("-n", "mainbus-db", "get", "configmap", MARKER)
        t = timeline(c)
        r = ((marker or {}).get("data") or {}).get("restored") or ""
        named = not marker or (bool(r) and uid(c) == r)
        return named and bool(t and t > 1), (f"uid {uid(c)}, ConfigMap {MARKER} names {r or 'none'}" if marker
                                             else f"no ConfigMap {MARKER}") + f", timeline {t or 'unknown'}"

    def after_restore():
        p = (get_json("-n", "mainbus-db", "get", "backups.postgresql.cnpg.io", "platform-after-restore")
             .get("status") or {}).get("phase")
        return p == "completed", f"phase {p or 'none'}"

    def apps():
        down = [f"{ns}/{d}" for ns, d in (("mainbus-forgejo", "forgejo"), ("mainbus-vaultwarden", "vaultwarden"))
                if ((get_json("-n", ns, "get", "deployment", d).get("status") or {}).get("availableReplicas")
                    or 0) < 1]
        return not down, "not available: " + ", ".join(down)

    def claims():
        bad = [f"{ns}/{c}" for ns, c in ctx["restored"]
               if (get_json("-n", ns, "get", "pvc", c).get("status") or {}).get("phase") != "Bound"]
        return not bad, "not Bound: " + ", ".join(bad)

    def flux():
        bad = [k["metadata"]["name"] for k in get_json("-n", "flux-system", "get", "kustomizations")["items"]
               if (k.get("spec") or {}).get("suspend") or not condition(k, "Ready")]
        return not bad, "suspended or not Ready: " + ", ".join(bad)

    checks = [("Cluster platform Ready", lambda: cluster("Ready")),
              ("Cluster platform is the restored one", recovered),
              (f"Cluster platform archiving under platform-{ctx['new']}", lambda: cluster("ContinuousArchiving")),
              ("Backup platform-after-restore completed", after_restore),
              ("Forgejo and Vaultwarden available", apps),
              ("restored claims Bound", claims),
              ("every Flux Kustomization resumed and Ready", flux)]
    results = []
    for name, fn in checks:
        seen = ["not read"]

        def once(fn=fn, seen=seen):
            try:
                ok, seen[0] = fn()
            except KubeError as e:
                ok, seen[0] = False, str(e)
            return ok
        results.append((name, "ok" if poll(once, CHECK) else f"FAILED: {seen[0]}"))
    table(("CHECK", "RESULT"), results)
    print("\nCheck by hand: sign in through authentik with an account that existed before; open a repository "
          "in Forgejo; open an attachment in Vaultwarden; read a customer volume from a one-off Pod that "
          "mounts the claim read-write (SELinux relabels only a read-write mount).")
    return [n for n, r in results if r != "ok"]


def vpn_peer(ctx):
    heading(6, "The operator's VPN peer")
    change("-n", "mainbus-vpn", "rollout", "restart", "deployment", "wg-portal")
    change("-n", "mainbus-vpn", "rollout", "status", "deployment", "wg-portal", f"--timeout={secs(ROLLOUT)}s")
    env = ctx["env"]
    print(f"""Now on this workstation, once mainbus restore has ended (https://docs.hardstaq.com/mainbus/backups.html#restore, "The operator's VPN peer"):
  mainbus vpn-down -e {env}
  C=$(bin/mainbus locate {env} --field wg_conf); mv "$C" "$C.before-restore"
  mainbus up -e {env}
  mainbus vpn-import -e {env} && mainbus vpn-up -e {env}
  rm "$C.before-restore"     # once the tunnel works""")


def refuse_start(msg):
    print(f"mainbus restore: {msg}", file=sys.stderr)
    return 2


def main():
    global DRY
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", required=True)
    ap.add_argument("--from", dest="source")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--plan-out")
    ap.add_argument("--plan")
    args = ap.parse_args()
    DRY, env = args.dry_run, args.env
    if args.source is not None:
        m = SERVER.match(args.source)
        if not m:
            return refuse_start(f"--from {args.source!r} is a server name, platform-<8 hex> or <8 hex> "
                                "(gateway lsf gateway:db lists them)")
        args.source = f"platform-{m.group(2)}"
    if (args.plan_out and not DRY) or (args.plan and DRY):
        return refuse_start("--plan-out goes with --dry-run (the preview), --plan with the run after it")
    if not DRY and not lock_held(env):
        return refuse_start(f"mainbus-restore.py changes environment {env}: run it as mainbus restore -e {env}, "
                            "which holds its lock.")
    stage = os.environ.get("MAINBUS_STAGE") or "(none)"
    if not DRY and stage not in ("lab", "pre") and os.environ.get("MAINBUS_RESTORE_PROD") != "yes":
        return refuse_start(f"refused on stage {stage}, taken as prod: mainbus restore -e {env} --prod allows it.")
    kc = os.environ.get("KUBECONFIG", "")
    if not kc or not Path(kc).is_file():
        return refuse_start(f"no kubeconfig for {env} at {kc or '(KUBECONFIG unset)'}: mainbus up -e {env} writes it")
    if not KUBECTL:
        return refuse_start(f"no kubectl: mainbus tools -e {env} installs the pinned one.")
    rerun = f"Rerun mainbus restore -e {env}: the steps already done are skipped."
    try:
        ctx = step0_check(args)
        ctx.update(env=env, restored=[tuple(FORGEJO.split("/")), tuple(VAULTWARDEN.split("/"))], left_out=[])
        step1_database(ctx)
        step2_forgejo(ctx)
        step3_vaultwarden(ctx)
        not_restored = step4_customers(ctx)
        failed = step5_checks(ctx)
        vpn_peer(ctx)
    except Refused as e:
        n = STEP[0]
        print(f"mainbus restore: step {n} refused: {e}. Nothing of step {n} was changed.", file=sys.stderr)
        return 2
    except (Stopped, KubeError) as e:
        n = STEP[0]
        if n == 0:
            print(f"mainbus restore: step 0 refused: {e}. Nothing of step 0 was changed.", file=sys.stderr)
            return 2
        print(f"mainbus restore: stopped at step {n}: {e}. {rerun}", file=sys.stderr)
        return 1
    if ctx["left_out"]:
        print(f"\nleft out, not restored (named in step 4): {', '.join(ctx['left_out'])}")
    if not_restored or failed:
        what = ([f"customer claims not restored ({', '.join(not_restored)})"] if not_restored else []) + \
            ([f"checks failed ({', '.join(failed)})"] if failed else [])
        print(f"mainbus restore: NOT done: {'; '.join(what)}. {rerun}", file=sys.stderr)
        return 1
    print("mainbus restore: dry run: nothing was changed." if DRY else "mainbus restore: done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
