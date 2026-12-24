#!/usr/bin/env python3
"""The backups made current before a cycle
(https://docs.hardstaq.com/mainbus/backups.html#before-the-cycle), run by
mainbus backup -e <env>, which holds the environment's lock:

    mainbus-backup.py --env ENV [--dry-run] [--timeout SECONDS]

For every Longhorn volume of the group backup bound to a claim: a Snapshot,
then, once it is readyToUse, an incremental Backup of it labelled with its
claim (KubernetesStatus), as the doc's commands do. A Backup an earlier run
made that is still running is waited on instead, and its claim is not done
(its snapshot is of that earlier run): a rerun then backs it up again. Then
the platform database's current WAL segment is switched and waited for in
pg_stat_archiver, and a completed base backup of it is required. Prints a
table per claim; exits 0 when all is done, 1 when something is not (rerun
it), 2 when it refused before any change. Forgejo's and Vaultwarden's claims
must be in the group, and every bound claim of the class longhorn too.
--dry-run reads and prints the changes, and changes nothing. kubectl is
MAINBUS_KUBECTL (or the one on PATH) and uses the KUBECONFIG of the
environment. MAINBUS_WAIT_SCALE multiplies every wait.
"""

import argparse
import datetime
import fcntl
import hashlib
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
KUBECTL = os.environ.get("MAINBUS_KUBECTL") or shutil.which("kubectl")
SCALE = float(os.environ.get("MAINBUS_WAIT_SCALE") or 1)
SNAPSHOT_TIMEOUT, SNAPSHOT_POLL = 300 * SCALE, 5 * SCALE
BACKUP_POLL, BACKUP_PROGRESS = 15 * SCALE, 60 * SCALE
WAL_TIMEOUT, WAL_POLL = 600 * SCALE, 10 * SCALE
# Seconds one kubectl call may take (not scaled): one that hangs on a
# stalled connection ends as an error.
CALL_TIMEOUT = 300
GROUP = "recurring-job-group.longhorn.io/backup=enabled"
# The class that puts its volumes in the group (platform/longhorn): every
# bound claim of it must be backed up.
STORAGE_CLASS = "longhorn"
LH = ("-n", "longhorn-system")
WAL_NAME = re.compile(r"^[0-9A-Fa-f]{24}$")
# What pg_stat_archiver names as archived: a segment, or a base backup's
# history file <segment>.<offset>.backup, archived after that segment.
ARCHIVED = re.compile(r"^([0-9A-Fa-f]{24})(\.[0-9A-Fa-f]{8}\.backup)?$")
# Longhorn's final states of a Backup (longhorn-manager v1.12.2,
# k8s/pkg/apis/longhorn/v1beta2/backup.go: Completed, Error, Unknown, and
# Deleting is also considered final).
ENDED = ("Completed", "Error", "Unknown", "Deleting")
# Longhorn's webhook (1.12.2) denies deleting a Snapshot whose name is longer
# (platform/longhorn/README.md, "1.12.1 to 1.12.2").
NAME_MAX = 63
FORGEJO, VAULTWARDEN = "mainbus-forgejo/forgejo-data", "mainbus-vaultwarden/vaultwarden-data"
DRY = False


class KubeError(Exception):
    pass


def call_timeout(args):
    for a in args:
        m = re.fullmatch(r"--timeout=(\d+)s", a)
        if m:
            return int(m.group(1)) + 60
    return CALL_TIMEOUT


def kubectl(*args, stdin=None):
    """A read: kubectl's stdout, or KubeError with its stderr."""
    t = call_timeout(args)
    try:
        r = subprocess.run([KUBECTL, *args], input=stdin, capture_output=True, text=True, timeout=t)
    except subprocess.TimeoutExpired:
        raise KubeError(f"kubectl {shlex.join(args)} did not end within {t} s")
    except OSError as e:
        raise KubeError(str(e))
    if r.returncode != 0:
        raise KubeError(r.stderr.strip() or f"kubectl exited {r.returncode}")
    return r.stdout


def get_json(*args):
    return json.loads(kubectl(*args))


def change(*args, stdin=None, note=""):
    """A change: printed, then run (in a dry run, only printed)."""
    print(("[dry run] " if DRY else "") + "$ kubectl " + shlex.join(args) + (f"\n    ({note})" if note else ""),
          flush=True)
    return "" if DRY else kubectl(*args, stdin=stdin)


def poll(fn, timeout, interval):
    """fn()'s first truthy value, or None at the deadline; a KubeError is "not yet"."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            v = fn()
        except KubeError:
            v = None
        if v or time.monotonic() >= deadline:
            return v
        time.sleep(interval)


def refuse(msg):
    print(f"mainbus backup: {msg}", file=sys.stderr)
    sys.exit(2)


def lock_held(env):
    """True when mainbus backup -e env runs this script holding the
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


def cycle_name(stamp, vol):
    """before-<UTC minute>-<volume>, at most NAME_MAX characters: a longer
    one is cut and ends in a hash of the volume's name, so it stays unique."""
    full = f"before-{stamp}-{vol}"
    if len(full) <= NAME_MAX:
        return full
    digest = hashlib.sha256(vol.encode()).hexdigest()[:8]
    return f"{full[:NAME_MAX - 9].rstrip('-')}-{digest}"


def main():
    global DRY
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--timeout", type=float, default=7200, help="the wait for every Backup, in seconds")
    args = ap.parse_args()
    DRY, env = args.dry_run, args.env
    if not DRY and not lock_held(env):
        refuse(f"mainbus-backup.py changes environment {env}: run it as mainbus backup -e {env}, which holds its lock.")
    kubeconfig = os.environ.get("KUBECONFIG", "")
    if not kubeconfig or not os.path.isfile(kubeconfig):
        refuse(f"no kubeconfig for {env} at {kubeconfig or '(KUBECONFIG unset)'}: mainbus up -e {env} writes it")
    if not KUBECTL:
        refuse(f"no kubectl: mainbus tools -e {env} installs the pinned one")
    try:
        data = get_json("-n", "flux-system", "get", "configmap", "mainbus-environment", "-o", "json").get("data") or {}
    except (KubeError, ValueError) as e:
        refuse(f"cannot read flux-system/mainbus-environment: {e}")
    named = data.get("mainbus_environment")
    if named != env:
        refuse(f"the cluster of this kubeconfig is environment {named or '(none)'}, not {env} "
               "(flux-system/mainbus-environment, mainbus_environment)")
    cid = data.get("backup_cluster_id") or ""
    server = f"platform-{cid}" if re.fullmatch(r"[0-9a-f]{8}", cid) else None
    try:
        volumes = get_json(*LH, "get", "volumes.longhorn.io", "-l", GROUP, "-o", "json")["items"]
        pvcs = get_json("get", "pvc", "-A", "-o", "json")["items"]
    except (KubeError, ValueError, KeyError) as e:
        refuse(f"cannot list the volumes of the group backup and the claims: {e}")

    claims = {}  # volume -> {claim, ks, name, state, reused, backup}
    for v in volumes:
        n, ks = v["metadata"]["name"], (v.get("status") or {}).get("kubernetesStatus") or {}
        if not ks.get("namespace") or not ks.get("pvcName"):
            print(f"skipped {n}: no claim (status.kubernetesStatus)")
            continue
        if ks.get("lastPVCRefAt") or ks.get("pvStatus") != "Bound":
            # Longhorn keeps the claim of a volume whose claim is gone, and
            # sets lastPVCRefAt: a historical claim, not a live one.
            print(f"skipped {n}: its claim {ks['namespace']}/{ks['pvcName']} is gone (PV "
                  f"{ks.get('pvStatus') or 'none'}, lastPVCRefAt {ks.get('lastPVCRefAt') or '-'})")
            continue
        claims[n] = {"claim": f"{ks['namespace']}/{ks['pvcName']}", "ks": json.dumps(ks, separators=(",", ":")),
                     "state": "planned" if DRY else "", "backup": {}, "reused": False}
    backed = {c["claim"] for c in claims.values()}
    missing = [c for c in (FORGEJO, VAULTWARDEN) if c not in backed]
    if missing:
        refuse(f"no volume of the group backup is bound to {' or '.join(missing)}: mainbus restore would take an "
               "older backup of it. Its Longhorn volume needs the label recurring-job-group.longhorn.io/backup="
               "enabled (platform/longhorn/README.md, \"A running installation\")")
    outside = sorted(f"{(p['metadata'].get('namespace'))}/{p['metadata']['name']}" for p in pvcs
                     if (p.get("spec") or {}).get("storageClassName") == STORAGE_CLASS
                     and (p.get("status") or {}).get("phase") == "Bound"
                     and f"{p['metadata'].get('namespace')}/{p['metadata']['name']}" not in backed)
    for c in outside:
        print(f"not backed up: {c}, a claim of the class {STORAGE_CLASS} whose volume is not in the group backup")
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M")

    print("== Snapshots ==")
    try:
        existing = get_json(*LH, "get", "backups.longhorn.io", "-o", "json").get("items", [])
    except (KubeError, ValueError) as e:
        refuse(f"cannot list the Longhorn Backups: {e}")
    for n, c in claims.items():
        running = sorted(b["metadata"]["name"] for b in existing
                         if b["metadata"]["name"].startswith("before-")
                         and (b["metadata"].get("labels") or {}).get("backup-volume") == n
                         and not b["metadata"].get("deletionTimestamp")
                         and (b.get("status") or {}).get("state") not in ENDED)
        if running:
            c["name"], c["reused"] = running[-1], True
            state = next((b.get("status") or {}).get("state") for b in existing if b["metadata"]["name"] == c["name"])
            c["state"] = state or "New"
            print(f"reusing Backup {c['name']} of {c['claim']}, still {c['state']} (an earlier mainbus backup made "
                  "it): waited on, then the claim is not done, its snapshot being that run's; a rerun backs it up "
                  "again")
            continue
        c["name"] = cycle_name(stamp, n)
        snap = {"apiVersion": "longhorn.io/v1beta2", "kind": "Snapshot",
                "metadata": {"name": c["name"], "namespace": "longhorn-system",
                             "labels": {"mainbus.hardstaq.com/before-cycle": "true"}},
                "spec": {"volume": n, "createSnapshot": True}}
        try:
            change(*LH, "create", "-f", "-", stdin=json.dumps(snap), note=f"Snapshot {c['name']} of {c['claim']}")
        except KubeError as e:
            c["state"] = f"failed: {e}"
            print(f"  {e}")

    # Longhorn refuses a Backup of a snapshot it has not made yet.
    new = [n for n, c in claims.items() if not c["reused"] and not c["state"]]
    deadline = time.monotonic() + SNAPSHOT_TIMEOUT
    while new and not DRY:
        for n in list(new):
            try:
                ready = get_json(*LH, "get", f"snapshots.longhorn.io/{claims[n]['name']}", "-o", "json")
            except (KubeError, ValueError):
                continue
            if (ready.get("status") or {}).get("readyToUse") is True:
                new.remove(n)
        if not new or time.monotonic() >= deadline:
            break
        time.sleep(SNAPSHOT_POLL)
    for n in new:
        if not DRY:
            claims[n]["state"] = "snapshot not ready"

    print("== Backups ==")
    for n, c in claims.items():
        if c["reused"] or c["state"] not in ("", "planned"):
            continue
        backup = {"apiVersion": "longhorn.io/v1beta2", "kind": "Backup",
                  "metadata": {"name": c["name"], "namespace": "longhorn-system",
                               "labels": {"backup-volume": n, "backup-target": "default"}},
                  "spec": {"snapshotName": c["name"], "backupMode": "incremental",
                           "labels": {"longhorn.io/volume-access-mode": "rwo", "KubernetesStatus": c["ks"]}}}
        try:
            change(*LH, "create", "-f", "-", stdin=json.dumps(backup), note=f"Backup {c['name']} of {c['claim']}")
            c["state"] = c["state"] or "New"
        except KubeError as e:
            c["state"] = f"failed: {e}"
            print(f"  {e}")
    items = existing
    if not DRY:
        items = wait_backups(claims, args.timeout * SCALE)
        # Read once more for the newest check: what Longhorn lists now.
        try:
            items = get_json(*LH, "get", "backups.longhorn.io", "-o", "json").get("items", items)
        except (KubeError, ValueError):
            pass

    print("== WAL ==")
    base_ok, base_line = base_backup()
    print(base_line)
    wal_ok, wal_line = wal(DRY)

    if not DRY:
        for c in claims.values():
            if c["reused"] and c["state"] == "Completed":
                c["state"] = "Completed, earlier run"
        newest(claims, items)
    print("== Result ==")
    rows = [("CLAIM", "BACKUP", "STATE", "SIZE", "CREATED", "SNAPSHOT")]
    for c in sorted(claims.values(), key=lambda c: c["claim"]):
        st = c["backup"]
        rows.append((c["claim"], c["name"], c["state"], str(st.get("size") or "-"), st.get("backupCreatedAt") or "-",
                     st.get("snapshotCreatedAt") or "-"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())
    print(base_line)
    print(wal_line)
    if DRY:
        print("mainbus backup: dry run: nothing was changed.")
        return 0
    failed = [f"{c['claim']} ({c['state']})" for c in claims.values() if c["state"] != "Completed"]
    failed += [f"{c} (not in the group backup)" for c in outside]
    if not base_ok:
        failed.append("the base backup")
    if not wal_ok:
        failed.append("the WAL")
    if failed:
        print(f"mainbus backup: NOT done: {', '.join(failed)}. Rerun mainbus backup -e {env} once the cause is "
              "fixed: it waits for a Backup still running and backs up the rest again.")
        return 1
    print(f"mainbus backup: done: every claim has a backup made now and the WAL is archived; go on to mainbus down "
          f"-e {env}" + (f", then mainbus restore -e {env} --from {server} (this cluster's archive)." if server
                         else "."))
    return 0


def wait_backups(claims, timeout):
    """Waits until every Backup applied or reused has ended; returns the
    last Backups list. Completed counts only once Longhorn has read the
    backup's claim label and time back (the listing needs both); Error,
    Unknown, Deleting and a Backup gone end the wait for that claim."""
    pending = {n for n, c in claims.items() if c["state"] and not c["state"].startswith(("failed", "snapshot"))}
    deadline, shown, items = time.monotonic() + timeout, time.monotonic(), []
    while pending:
        try:
            items = get_json(*LH, "get", "backups.longhorn.io", "-o", "json").get("items", [])
            read = True
        except (KubeError, ValueError):
            read = False
        by_name = {b["metadata"]["name"]: b for b in items}
        for n in list(pending) if read else []:
            c = claims[n]
            b = by_name.get(c["name"])
            if b is None:
                c["state"] = "gone: the Backup no longer exists"
                pending.discard(n)
                continue
            st = b.get("status") or {}
            c["backup"] = st
            state = st.get("state")
            if b["metadata"].get("deletionTimestamp") or state == "Deleting":
                c["state"] = "Deleting"
                pending.discard(n)
            elif state == "Completed":
                if st.get("backupCreatedAt") and (st.get("labels") or {}).get("KubernetesStatus"):
                    c["state"] = "Completed"
                    pending.discard(n)
                else:
                    c["state"] = "Completed, not read back yet"
            elif state == "Error":
                why = st.get("error") or st.get("messages") or ""
                why = "; ".join(map(str, why.values())) if isinstance(why, dict) else str(why)
                c["state"] = f"Error: {why}".rstrip(": ")
                pending.discard(n)
            elif state == "Unknown":
                c["state"] = "Unknown"
                pending.discard(n)
            else:
                c["state"] = state or c["state"]
        if not pending or time.monotonic() >= deadline:
            break
        if time.monotonic() - shown >= BACKUP_PROGRESS:
            shown = time.monotonic()
            for n in sorted(pending):
                print(f"  {claims[n]['claim']}  {claims[n]['state']}  {claims[n]['backup'].get('progress', 0)}%")
        time.sleep(BACKUP_POLL)
    return items


def base_backup():
    """(True, line) when the platform database has a completed base backup:
    without one, the archived WAL restores nothing."""
    try:
        items = get_json("-n", "mainbus-db", "get", "backups.postgresql.cnpg.io", "-o", "json").get("items", [])
    except (KubeError, ValueError) as e:
        return False, f"base backup: cannot list them: {e}"
    done = sorted(((b.get("status") or {}).get("stoppedAt") or "", b["metadata"]["name"]) for b in items
                  if ((b.get("spec") or {}).get("cluster") or {}).get("name") == "platform"
                  and (b.get("status") or {}).get("phase") == "completed")
    if not done:
        return False, ("base backup: NONE completed (kubectl -n mainbus-db get backups.postgresql.cnpg.io): the "
                       "archived WAL restores nothing without one")
    return True, f"base backup: {done[-1][1]} completed ({done[-1][0] or 'time unknown'})"


def wal(dry):
    """Switches the WAL on the platform primary and waits until it is archived."""
    try:
        primary = get_json("-n", "mainbus-db", "get", "cluster", "platform", "-o", "json")["status"]["currentPrimary"]
    except (KubeError, ValueError, KeyError, TypeError):
        primary = None
    sql = ("select last_archived_wal, last_archived_time, failed_count, last_failed_wal, last_failed_time "
           "from pg_stat_archiver")
    if dry:
        change("-n", "mainbus-db", "exec", primary or "<current primary>", "-c", "postgres", "--",
               "psql", "-Atc", "select pg_walfile_name(pg_switch_wal())", note="closes the current WAL segment")
        return True, "WAL not switched (dry run)"
    if not primary:
        return False, "WAL not switched: no current primary (cluster platform -n mainbus-db)"
    try:
        seg = change("-n", "mainbus-db", "exec", primary, "-c", "postgres", "--",
                     "psql", "-Atc", "select pg_walfile_name(pg_switch_wal())",
                     note="closes the current WAL segment").strip()
    except KubeError as e:
        return False, f"WAL not switched: {e}"
    if not WAL_NAME.match(seg):
        return False, f"WAL not switched: pg_switch_wal answered {seg!r}, not a WAL segment's name"
    last = ["-"] * 5

    def archived():
        out = kubectl("-n", "mainbus-db", "exec", primary, "-c", "postgres", "--", "psql", "-Atc", sql)
        last[:] = (out.strip().split("|") + ["-"] * 5)[:5]
        m = ARCHIVED.match(last[0])
        return m and m.group(1).upper() >= seg.upper()

    if poll(archived, WAL_TIMEOUT, WAL_POLL):
        return True, f"WAL {seg} archived (last_archived_wal {last[0]} at {last[1]})"
    return False, (f"WAL {seg} NOT archived after {round(WAL_TIMEOUT)} s (last_archived_wal {last[0]}; failed_count "
                   f"{last[2] or '-'}, last_failed_wal {last[3] or '-'} at {last[4] or '-'})")


def newest(claims, items):
    """The listing backup-restore.py backups makes: each claim's newest
    completed backup must be this run's."""
    r = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/backup-restore.py"), "backups"],
                       input=json.dumps({"items": items}), capture_output=True, text=True)
    sys.stderr.write(r.stderr)
    listed = dict(line.split()[:2] for line in r.stdout.splitlines()[1:] if len(line.split()) >= 2)
    for c in claims.values():
        if c["state"] == "Completed" and listed.get(c["claim"]) != c["name"]:
            c["state"] = "Completed, not newest" if r.returncode == 0 else "Completed, not checked"


if __name__ == "__main__":
    sys.exit(main())
