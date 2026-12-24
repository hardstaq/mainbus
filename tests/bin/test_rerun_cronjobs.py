"""Offline tests of scripts/rerun-cronjobs.sh, which a drill (before its
smoke) and mainbus test-full (before the drill health of its recovery check,
and before its last smoke) run: which CronJobs it re-runs, how it waits,
and that it never hides a failure. A stub kubectl (MAINBUS_KUBECTL)
answers from JSON fixtures and logs every call; the lock is a throwaway
file under a private MAINBUS_LOCK_DIR, held by a child process as
bin/mainbus holds it. Part of mainbus test (SUITE=bin). Never meets a cluster.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/rerun-cronjobs.sh"
ENV = "reruntest"
ANNOTATION = "mainbus.hardstaq.com/rerun-safe"
failures = []

# Lists from the fixtures; create job records the new Job in created/;
# get job answers its outcome (outcome-<cronjob>: succeeded, failed or
# running; succeeded when absent). fail-get-<what> makes that list fail,
# fail-create makes create fail.
STUB_KUBECTL = r"""#!PYTHON
import json, os, sys
state = os.environ["STUB_STATE"]
with open(os.path.join(state, "calls"), "a") as f:
    f.write(" ".join(a for a in sys.argv[1:] if not a.startswith("--request-timeout")) + "\n")
args, ns, i = [], None, 1
while i < len(sys.argv):
    a = sys.argv[i]
    if a == "-n":
        ns = sys.argv[i + 1]
        i += 2
        continue
    if not a.startswith("--request-timeout"):
        args.append(a)
    i += 1
def fixture(name):
    p = os.path.join(state, "fail-get-" + name)
    if os.path.exists(p):
        print("Unable to connect to the server", file=sys.stderr)
        sys.exit(1)
    print(open(os.path.join(state, name + ".json")).read())
if args[:2] == ["get", "namespaces"]:
    fixture("namespaces")
elif args[:2] == ["get", "cronjobs"]:
    fixture("cronjobs")
elif args[:2] == ["get", "jobs"]:
    fixture("jobs")
elif args[:2] == ["create", "job"]:
    if os.path.exists(os.path.join(state, "fail-create")):
        print("error: failed to create job: forbidden", file=sys.stderr)
        sys.exit(1)
    name, cj = args[2], [a for a in args if a.startswith("--from=cronjob/")][0].split("/", 1)[1]
    os.makedirs(os.path.join(state, "created"), exist_ok=True)
    open(os.path.join(state, "created", ns + "_" + name), "w").write(cj)
    print("job.batch/" + name + " created")
elif args[:2] == ["get", "job"]:
    cj = open(os.path.join(state, "created", ns + "_" + args[2])).read()
    p = os.path.join(state, "outcome-" + cj)
    outcome = open(p).read().strip() if os.path.exists(p) else "succeeded"
    cond = {"succeeded": [{"type": "Complete", "status": "True"}],
            "failed": [{"type": "Failed", "status": "True"}], "running": []}[outcome]
    print(json.dumps({"status": {"conditions": cond}}))
else:
    print("unexpected: " + " ".join(args), file=sys.stderr)
    sys.exit(1)
"""

SINCE = 1_800_000_000  # 2027-01-15T08:00:00Z
BEFORE = "2027-01-15T07:17:00Z"
DURING = "2027-01-15T08:17:00Z"
LATER = "2027-01-15T08:30:00Z"


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def cronjob(ns, name, safe=True, suspend=False):
    meta = {"namespace": ns, "name": name}
    if safe:
        meta["annotations"] = {ANNOTATION: "true"}
    return {"metadata": meta, "spec": {"suspend": suspend}}


def job(ns, name, owner, t, result, failed_at=None):
    cond = {"failed": [{"type": "Failed", "status": "True"}], "succeeded": [{"type": "Complete", "status": "True"}],
            "running": []}[result]
    if failed_at:
        cond = [dict(cond[0], lastTransitionTime=failed_at)]
    meta = {"namespace": ns, "name": name, "creationTimestamp": t}
    if owner:
        meta["ownerReferences"] = [{"kind": "CronJob", "name": owner}]
    return {"metadata": meta, "status": {"conditions": cond, "failed": 1 if result == "failed" else 0}}


CRONJOBS = [
    cronjob("mainbus-vpn", "vpn-leavers"),                      # failed during the run: re-run
    cronjob("mainbus-backup", "etcd-weekly"),                   # failed during it too: re-run
    cronjob("mainbus-x", "stale"),                              # failed before it: WARN only
    cronjob("mainbus-x", "fine"),                               # an older failure, the latest succeeded
    cronjob("mainbus-x", "unsafe", safe=False),                 # no annotation: WARN only
    cronjob("c-acme", "theirs"),                                # a customer's: never
    cronjob("c-nolabel", "theirs-too"),                         # named c-*, even unlabelled: never
    cronjob("mainbus-x", "paused", suspend=True),               # suspended: never
    cronjob("mainbus-x", "never-ran"),                          # no Job at all
    cronjob("mainbus-x", "busy"),                               # its latest still running
]
JOBS = [
    job("mainbus-vpn", "vpn-leavers-1", "vpn-leavers", BEFORE, "succeeded"),
    job("mainbus-vpn", "vpn-leavers-2", "vpn-leavers", DURING, "failed"),
    # A newer Job of another owner in the same namespace counts for that owner only.
    job("mainbus-vpn", "other-1", "other", LATER, "succeeded"),
    job("mainbus-backup", "etcd-weekly-1", "etcd-weekly", DURING, "failed"),
    job("mainbus-x", "stale-1", "stale", BEFORE, "failed"),
    job("mainbus-x", "fine-1", "fine", BEFORE, "failed"),
    job("mainbus-x", "fine-2", "fine", DURING, "succeeded"),
    job("mainbus-x", "unsafe-1", "unsafe", DURING, "failed"),
    job("c-acme", "theirs-1", "theirs", DURING, "failed"),
    job("c-nolabel", "theirs-too-1", "theirs-too", DURING, "failed"),
    job("mainbus-x", "paused-1", "paused", DURING, "failed"),
    job("mainbus-x", "busy-1", "busy", BEFORE, "failed"),
    job("mainbus-x", "busy-2", "busy", DURING, "running"),
    # A Job of no CronJob is the smoke's business, not this script's.
    job("mainbus-x", "one-off", None, DURING, "failed"),
]


class Case:
    def __init__(self, cronjobs=CRONJOBS, jobs=JOBS):
        self.dir = Path(tempfile.mkdtemp(prefix="mainbus-rerun-test-"))
        self.state = self.dir / "state"
        self.state.mkdir()
        (self.state / "namespaces.json").write_text(json.dumps({"items": [{"metadata": {"name": "c-acme"}}]}))
        (self.state / "cronjobs.json").write_text(json.dumps({"items": cronjobs}))
        (self.state / "jobs.json").write_text(json.dumps({"items": jobs}))
        self.kubectl = self.dir / "kubectl"
        self.kubectl.write_text(STUB_KUBECTL.replace("#!PYTHON", "#!" + sys.executable, 1))
        self.kubectl.chmod(0o755)
        self.lock_dir = self.dir / "lock"
        self.lock_dir.mkdir()
        # The environment, in a throwaway repository the resolver finds
        # through MAINBUS_REPOS (scripts/mainbus_locate.py).
        self.data = self.dir / "data"
        (self.data / f"environments/{ENV}/inventory").mkdir(parents=True)
        (self.data / f"environments/{ENV}/inventory/environment.yml").write_text("---\n")
        self.lock = self.lock_dir / f"mainbus-{ENV}.lock"
        self.lock.write_text("")
        # Holds the lock as bin/mainbus does (flock on a read descriptor)
        # until done(); its pid is the run's.
        self.holder = subprocess.Popen(["bash", "-c", 'exec 9<"$1" && flock 9 && echo held && exec sleep 300', "_",
                                        str(self.lock)], stdout=subprocess.PIPE, text=True)
        assert self.holder.stdout.readline().strip() == "held"
        self.pid = str(self.holder.pid)
        self.lock.write_text(f"pid {self.pid}, mainbus drill {ENV} etcd-restore, since now\n")

    def run(self, since=SINCE, lock_pid=None, lock_env=ENV, **extra):
        lock_pid = self.pid if lock_pid is None else lock_pid
        env = {k: v for k, v in os.environ.items() if k not in ("MAINBUS_LOCK_PID", "MAINBUS_LOCK_ENV")}
        env.update(MAINBUS_KUBECTL=str(self.kubectl), STUB_STATE=str(self.state), MAINBUS_LOCK_DIR=str(self.lock_dir),
                   RERUN_CRONJOBS_POLL="0", MAINBUS_REPOS=str(self.data))
        if lock_pid != "":
            env["MAINBUS_LOCK_PID"] = lock_pid
        if lock_env is not None:
            env["MAINBUS_LOCK_ENV"] = lock_env
        env.update(extra)
        return subprocess.run([str(SCRIPT), ENV, str(since)], capture_output=True, text=True, env=env,
                              check=False, timeout=60)

    def calls(self):
        p = self.state / "calls"
        return p.read_text().splitlines() if p.exists() else []

    def creates(self):
        return [c for c in self.calls() if " create job " in f" {c} "]

    def set(self, name, text=""):
        (self.state / name).write_text(text)

    def done(self):
        self.holder.kill()
        self.holder.wait()
        self.holder.stdout.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def main():
    c = Case()
    try:
        r = c.run()
        out = r.stdout
        creates = c.creates()
        made = sorted(re.sub(r"-rerun-\d+", "-rerun-N", x) for x in creates)
        check(r.returncode == 0 and made == [
            "-n mainbus-backup create job etcd-weekly-rerun-N --from=cronjob/etcd-weekly",
            "-n mainbus-vpn create job vpn-leavers-rerun-N --from=cronjob/vpn-leavers"],
              f"re-runs each opted-in platform CronJob whose latest run failed inside the window; not one"
              f" whose latest failed before it, succeeded or still runs, a customer's, a suspended one or a"
              f" Job of no CronJob {made} {out} {r.stderr}")
        check(re.search(r"^rerun mainbus-vpn/vpn-leavers: its latest run vpn-leavers-2 \(" + DURING
                        + r"\) failed in this run's window; re-run as vpn-leavers-rerun-\d+$", out, re.M) is not None
              and re.search(r"^rerun mainbus-backup/etcd-weekly: its latest run etcd-weekly-1 \(" + DURING
                            + r"\) failed in this run's window", out, re.M) is not None
              and re.search(r"^ok   mainbus-vpn/vpn-leavers: the re-run vpn-leavers-rerun-\d+ succeeded$", out, re.M)
              and re.search(r"^ok   mainbus-backup/etcd-weekly: the re-run etcd-weekly-rerun-\d+ succeeded$",
                            out, re.M),
              f"says which run failed, when, and the re-run's result {out}")
        check(re.search(r"^WARN mainbus-x/stale: its latest run stale-1 \(" + BEFORE + r"\) failed before this"
                        r" run's window; not re-run, the smoke judges it$", out, re.M) is not None,
              f"a run that failed before the window is not the window's: named, not re-run, left to the smoke {out}")
        check(re.search(r"^WARN mainbus-x/unsafe: its latest run unsafe-1 \(" + DURING + r"\) failed in this run's window; no " + re.escape(ANNOTATION)
                        + r", not re-run, the smoke judges it$", out, re.M) is not None
              and "theirs" not in out and "paused" not in out and "one-off" not in out,
              f"a CronJob without {ANNOTATION} is named, not re-run; a customer's (labelled or named c-*) or a"
              f" suspended one is not named {out}")
        check(all(not re.search(r"\bdelete\b|\bpatch\b|\bannotate\b|\blabel\b", x) for x in c.calls()),
              f"it only reads and creates Jobs: no delete, patch, annotate or label {c.calls()}")

        # The re-run fails too: a real failure, the script fails.
        c.done()
        c = Case()
        c.set("outcome-vpn-leavers", "failed")
        r = c.run()
        check(r.returncode == 1 and re.search(r"^FAIL mainbus-vpn/vpn-leavers: the re-run vpn-leavers-rerun-\d+"
                                              r" failed too: a real failure, not the window's$", r.stdout, re.M)
              and re.search(r"^ok   mainbus-backup/etcd-weekly: the re-run", r.stdout, re.M),
              f"a re-run that fails again fails the script (the others are still waited for) {r.stdout}")

        # The re-run never finishes: bounded, and a failure.
        c.done()
        c = Case()
        c.set("outcome-etcd-weekly", "running")
        r = c.run(RERUN_CRONJOBS_TIMEOUT="1", RERUN_CRONJOBS_POLL="1")
        check(r.returncode == 1 and re.search(r"^FAIL mainbus-backup/etcd-weekly: the re-run etcd-weekly-rerun-\d+"
                                              r" did not finish in 1 s$", r.stdout, re.M)
              and re.search(r"^ok   mainbus-vpn/vpn-leavers: the re-run", r.stdout, re.M),
              f"a re-run still running after RERUN_CRONJOBS_TIMEOUT fails the script: a running re-run would"
              f" otherwise pass the smoke {r.stdout}")

        c.done()
        c = Case()
        c.set("fail-create")
        r = c.run()
        check(r.returncode == 1 and r.stdout.count("FAIL ") == 2 and "could not create the re-run" in r.stdout,
              f"a re-run that cannot be created fails the script {r.stdout}")

        # Nothing failed: nothing created, success.
        c.done()
        c = Case(jobs=[job("mainbus-vpn", "vpn-leavers-1", "vpn-leavers", DURING, "succeeded")])
        r = c.run()
        check(r.returncode == 0 and not c.creates()
              and r.stdout == "ok   no platform CronJob's latest run has failed: nothing to re-run\n",
              f"with no failed latest run it creates nothing and says so {r.stdout!r}")

        # A read that fails: the script fails, creates nothing.
        for what in ("namespaces", "cronjobs", "jobs"):
            c.done()
            c = Case()
            c.set("fail-get-" + what)
            r = c.run()
            check(r.returncode == 1 and not c.creates() and r.stdout.startswith(f"FAIL could not read the {what}: "),
                  f"when the {what} cannot be read it fails and creates nothing {r.stdout}")

        # The longest CronJob name (52): the Job name stays within 63.
        long = "a" * 52
        c.done()
        c = Case(cronjobs=[cronjob("mainbus-x", long)], jobs=[job("mainbus-x", long + "-1", long, DURING, "failed")])
        r = c.run()
        names = [m.group(1) for x in c.creates() for m in [re.search(r"create job (\S+)", x)] if m]
        check(r.returncode == 0 and len(names) == 1 and len(names[0]) <= 63 and names[0].startswith("a" * 46 + "-rerun-"),
              f"a re-run's Job name is at most 63 characters {names}")

        # The window is judged by when the run failed: a Job created just
        # before it that failed inside it is the window's; one that failed
        # before it is not.
        c.done()
        c = Case(cronjobs=[cronjob("mainbus-x", "late"), cronjob("mainbus-x", "early")],
                 jobs=[job("mainbus-x", "late-1", "late", BEFORE, "failed", failed_at=DURING),
                       job("mainbus-x", "early-1", "early", BEFORE, "failed", failed_at=BEFORE)])
        r = c.run()
        made = [re.sub(r"-rerun-\d+", "-rerun-N", x) for x in c.creates()]
        check(r.returncode == 0 and made == ["-n mainbus-x create job late-rerun-N --from=cronjob/late"]
              and re.search(r"^WARN mainbus-x/early: its latest run early-1 .* failed before this run's window", r.stdout,
                            re.M) is not None,
              f"a run created before the window counts by when it failed (its Failed condition's time) {made} {r.stdout}")

        # Only under bin/mainbus's lock of this environment, judged as
        # bin/mainbus judges it: a live pid, named in the lock file, the
        # lock held.
        dead = subprocess.Popen(["true"])
        dead.wait()
        for why, kw, lock_text, release in (
                ("no lock", {"lock_pid": "", "lock_env": None}, None, False),
                ("another environment's lock", {"lock_env": "other"}, None, False),
                ("a lock file naming another pid", {"lock_pid": str(os.getpid())}, None, False),
                ("a pid that is gone", {"lock_pid": str(dead.pid)}, f"pid {dead.pid}, mainbus drill, since now\n", False),
                ("a lock nobody holds", {}, None, True)):
            c.done()
            c = Case()
            if lock_text:
                c.lock.write_text(lock_text)
            if release:
                # The holder gone, its pid now this test's: alive, named, not holding.
                c.holder.kill()
                c.holder.wait()
                c.lock.write_text(f"pid {os.getpid()}, mainbus drill {ENV}, since now\n")
                kw = {"lock_pid": str(os.getpid())}
            r = c.run(**kw)
            check(r.returncode == 2 and not c.calls() and "runs only under bin/mainbus's lock" in r.stderr,
                  f"refused with {why}, before any kubectl call {r.stderr}")
        r = c.run(since="yesterday")
        check(r.returncode == 2 and not c.calls(), f"since must be Unix seconds {r.stderr}")

        # Every CronJob of the platform declares whether a re-run is safe,
        # so a new one is a decision, not a default; the two there today
        # are idempotent and say so.
        found = {}
        # Only files that hold one: authentik's blueprints carry custom tags.
        for f in sorted(f for f in (ROOT / "platform").rglob("*.yaml") if "kind: CronJob" in f.read_text()):
            for doc in yaml.safe_load_all(f.read_text()):
                if isinstance(doc, dict) and doc.get("kind") == "CronJob":
                    found[f"{f.relative_to(ROOT)} {doc['metadata']['name']}"] = (
                        (doc["metadata"].get("annotations") or {}).get(ANNOTATION))
        check(found and all(v in ("true", "false") for v in found.values())
              and found.get("platform/vpn-leavers/cronjob.yaml vpn-leavers") == "true"
              and found.get("platform/backup/cronjob-etcd-weekly.yaml etcd-weekly") == "true",
              f"every CronJob in platform/ declares {ANNOTATION}, \"true\" or \"false\"; vpn-leavers and"
              f" etcd-weekly \"true\" {found}")
    finally:
        c.done()
    if failures:
        print(f"\n{len(failures)} rerun-cronjobs check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
