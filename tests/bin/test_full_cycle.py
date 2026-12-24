"""Offline tests of the full test cycle: `bin/mainbus test-full` and
scripts/test-full.sh, with the same throwaway repository, stub uv, stub
kubectl and private lock directory as tests/bin/test_mainbus.py, plus a stub
scripts/smoke.sh, a stub scripts/rerun-cronjobs.sh and a stub
tests/customer_layer/network_live.py. Part of mainbus test. Never runs a real
playbook or touches a real environment.
"""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mainbus import ROOT, Scratch, check, failures  # noqa: E402
import under_test  # noqa: E402

CYCLE_ENVIRONMENT = """---
all:
  vars:
    mainbus_env:
      release: v0.1.0
      stage: lab
      flux_sync:
        ref: refs/heads/master
      code:
        url: ssh://git@github.com/hardstaq/mainbus.git
        ref: refs/heads/master
      libvirt:
        uri: qemu:///cycle-test
        vm_prefix: cycle-
  children:
    hypervisor:
      hosts:
        localhost:
    cycle_nodes:
      hosts:
        node-a:
        node-b:
        node-c:
    rke2_servers:
      children:
        cycle_nodes:
"""

# Logs the call into the stub uv's log, so the order of phases is one list,
# and fails unless it runs under the cycle's lock, as the real one checks;
# STUB_SMOKE_FAIL_AT=<n> fails its n-th call, STUB_SMOKE_SLEEP makes it slow
# (only its STUB_SMOKE_SLEEP_AT-th call, when that is set).
STUB_SMOKE = """#!/usr/bin/env bash
printf 'smoke %s\\n' "$*" >>"$STUB_UV_LOG"
grep -q "^pid $MAINBUS_LOCK_PID, mainbus test-full" "$MAINBUS_LOCK_DIR/mainbus-$1.lock" || exit 3
n=$(grep -c '^smoke ' "$STUB_UV_LOG")
if [[ -n ${STUB_SMOKE_SLEEP:-} && ${STUB_SMOKE_SLEEP_AT:-$n} == "$n" ]]; then sleep "$STUB_SMOKE_SLEEP"; fi
[[ $n != "${STUB_SMOKE_FAIL_AT:-0}" ]]
"""

# Logs the call as the smoke stub does, under the same lock check, and
# fails when STUB_RERUN_FAIL is set.
STUB_RERUN = """#!/usr/bin/env bash
printf 'rerun %s\\n' "$*" >>"$STUB_UV_LOG"
grep -q "^pid $MAINBUS_LOCK_PID, mainbus test-full" "$MAINBUS_LOCK_DIR/mainbus-$1.lock" || exit 3
[[ -z ${STUB_RERUN_FAIL:-} ]]
"""

# mainbus test-customer-network's tool, as the stub uv runs it with the test's
# Python: logs, and checks the cycle's lock as the smoke stub does.
STUB_NETWORK_LIVE = """import os, sys
with open(os.environ["STUB_UV_LOG"], "a") as f:
    f.write("customer-network " + " ".join(sys.argv[1:]) + "\\n")
lock = open(os.path.join(os.environ["MAINBUS_LOCK_DIR"], "mainbus-" + sys.argv[2] + ".lock")).read()
if not lock.startswith("pid " + os.environ["MAINBUS_LOCK_PID"] + ", mainbus test-full"):
    sys.exit(3)
sys.exit(1 if os.environ.get("STUB_NETWORK_FAIL") else 0)
"""

# A uv in front of the stub uv: the second down.yml (the decommission)
# sleeps once logged, so an interrupt lands during it.
SLOW_DECOMMISSION_UV = """#!/usr/bin/env bash
"$STUB_REAL_UV" "$@"
rc=$?
if [[ "$*" == *ansible/playbooks/down.yml* ]]; then
  if [[ -e $STUB_DOWN_SEEN ]]; then sleep 20; else : >"$STUB_DOWN_SEEN"; fi
fi
exit "$rc"
"""

# A find that sleeps once, logged, while the report being written holds
# the decommission skipped by KEEP=yes, so a signal lands after the last
# phase; find otherwise.
SLOW_FIND = """#!/usr/bin/env bash
if [[ $1 == */drills && ! -e $STUB_FIND_SEEN ]] && grep -qs 'skipped: --keep' "${1%/drills}"/test-full/*/report.md.new; then
  : >"$STUB_FIND_SEEN"
  printf 'slow-find\\n' >>"$STUB_UV_LOG"
  sleep 20
fi
exec "$STUB_REAL_FIND" "$@"
"""

# An awk that fails on the comparison's two phases.tsv and is awk otherwise.
FAILING_AWK = """#!/usr/bin/env bash
for a; do [[ $a == *phases.tsv ]] && exit 2; done
exec "$STUB_REAL_AWK" "$@"
"""

# What the stub uv prints for each playbook: a second up that changed two
# task results.
RECAP = """PLAY [Converge] ****
TASK [flux : Apply the FluxInstance] ****
changed: [localhost]
TASK [node_base : Keep it] ****
ok: [node-a]
TASK [mainbus_image : Push the image] ****
changed: [localhost]

PLAY RECAP ****
localhost                  : ok=40   changed=2    unreachable=0    failed=0
node-a                     : ok=12   changed=0    unreachable=0    failed=0
"""


def phases(s):
    """The playbooks, smokes and the customer network's calls, in order, shortened (the two
    permissions of the logs bucket, which down.yml is always given as false
    and tests/bin/test_mainbus.py pins, are left out)."""
    out = []
    for c in s.calls():
        m = re.search(r"ansible/playbooks/(\S+)(.*)$", c)
        if m:
            rest = re.sub(r" -e mainbus_purge_logs_bucket(_pre)?=false", "", m.group(2))
            out.append(m.group(1) + re.sub(r" -e \{.*?\}\}", "", rest))
        elif c.startswith(("smoke ", "customer-network ")):
            out.append(c)
        elif c.startswith("rerun "):
            out.append(re.sub(r" \d+$", " <since>", c))
    return out


def report(s, state=None):
    runs = sorted(((state or s.state_dir) / "mainbus/test-full").glob("*"))
    return runs[-1] if runs else None


def earlier(state, name, env, rows):
    """An earlier report of env under state: its report.md's first line and
    phases.tsv with the rows given as (phase, seconds[, result]), passed
    unless said."""
    d = state / "mainbus/test-full" / name
    d.mkdir(parents=True)
    (d / "report.md").write_text(f"# Full test cycle of {env}, {name}\n")
    (d / "phases.tsv").write_text("phase\tstarted\tseconds\tresult\n" + "".join(
        f"{row[0]}\t2000-01-01T00:00:00Z\t{row[1]}\t{row[2] if len(row) > 2 else 'passed'}\n" for row in rows))


def interrupt(s, until, *args, **env):
    """Starts test-full (with args) in its own process group, sends SIGINT
    to the group once until(calls) holds, and returns (exit code, stderr)."""
    s.log.unlink(missing_ok=True)
    s.kubectl_log.unlink(missing_ok=True)
    p = subprocess.Popen([str(s.repo / "bin/mainbus"), "test-full", "cycle", "--force", *args], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                         env=s.env(**env))
    deadline = time.time() + 60
    while time.time() < deadline and not until(s.calls()):
        time.sleep(0.2)
    time.sleep(0.5)
    os.killpg(p.pid, signal.SIGINT)
    try:
        _, err = p.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        _, err = p.communicate()
    return p.returncode, err


def main():
    # No settle before a recovery check in these runs (120 s by default).
    os.environ["TEST_FULL_RECOVERY_SETTLE"] = "0"
    s = Scratch()
    inv = s.repo / "environments/cycle/inventory"
    inv.mkdir(parents=True)
    (inv / "environment.yml").write_text(CYCLE_ENVIRONMENT)
    (s.repo / "environments/cycle/.secrets").mkdir()
    (s.repo / "environments/cycle/.secrets/kubeconfig").write_text("stub\n")
    (s.repo / "scripts/smoke.sh").write_text(STUB_SMOKE)
    (s.repo / "scripts/smoke.sh").chmod(0o755)
    (s.repo / "scripts/rerun-cronjobs.sh").write_text(STUB_RERUN)
    (s.repo / "scripts/rerun-cronjobs.sh").chmod(0o755)
    (s.repo / "tests/customer_layer").mkdir(parents=True)
    (s.repo / "tests/customer_layer/network_live.py").write_text(STUB_NETWORK_LIVE)
    recap = s.dir / "recap.txt"
    recap.write_text(RECAP)
    (s.kube / "up").write_text("")
    full = ["down.yml", "up.yml", "up.yml", "smoke cycle", "customer-network --env cycle",
            "drill.yml -e mainbus_drill=pitr",
            "drill.yml -e mainbus_drill=etcd-restore", "50-maintain.yml", "rebuild.yml -e mainbus_rebuild_node=node-c",
            "stop.yml", "start.yml", "rerun cycle <since>", "smoke cycle", "down.yml"]
    head = ["down.yml", "up.yml", "up.yml", "smoke cycle", "customer-network --env cycle"]
    try:
        r = s.mainbus("test-full", "cycle", "--force", STUB_UV_PRINT=str(recap))
        got = phases(s)
        check(r.returncode == 0 and got == full,
              f"test-full runs down, up, up, smoke, the customer network, the PITR drill, the etcd drill,"
              f" maintain, rebuild of the last server, stop, start, the CronJobs' re-runs, smoke, down, in that order {got} {r.stdout.strip()[-300:]} {r.stderr.strip()[-300:]}")
        tsv = {ln.split("\t")[0]: ln.split("\t") for ln in (report(s) / "phases.tsv").read_text().splitlines()} if report(s) else {}
        since = [int(c.split()[-1]) for c in s.calls() if re.fullmatch(r"rerun cycle \d+", c)]
        pitr_start = (int(datetime.strptime(tsv["drill-pitr"][1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                          .timestamp()) if "drill-pitr" in tsv else None)
        check(len(since) == 1 and pitr_start is not None and pitr_start - 5 <= since[0] <= pitr_start
              and re.search(r"\| smoke-again \| `scripts/rerun-cronjobs.sh cycle \d+, then scripts/smoke.sh cycle` \|",
                            (report(s) / "report.md").read_text()) is not None,
              f"before the last smoke, the CronJobs that failed since the first drill started are re-run"
              f" (scripts/rerun-cronjobs.sh <env> <when drill-pitr started>) {since} {pitr_start}")
        creates = [c for c in s.kubectl_calls() if c.endswith("create -f -")]
        rep = report(s)
        up_log = (rep / "02-up.log").read_text() if rep and (rep / "02-up.log").exists() else ""
        check(len(creates) == 1 and "Under run " in up_log and not (s.kube / "lease.json").exists(),
              f"the cycle takes the Lease once and releases it; its phases run under its lock ({len(creates)} creates)")
        text = (rep / "report.md").read_text() if rep else ""
        rows = [ln for ln in text.splitlines() if re.match(r"\| \d+ \|", ln)]
        logs = sorted(p.name for p in rep.glob("*.log")) if rep else []
        check(rep is not None and re.fullmatch(r"\d{8}T\d{6}Z", rep.name) is not None and len(rows) == 13
              and "| Result | **passed** |" in text and len(logs) == 13 and logs[0] == "01-down.log"
              and all(re.search(r"\| \d+s \| (passed|skipped)", ln) for ln in rows)
              and (rep / "phases.tsv").read_text().count("\n") == 14 and (rep.stat().st_mode & 0o777) == 0o700,
              f"the report: ~/.local/state/mainbus/test-full/<UTC time>/report.md, a row and a log per phase, phases.tsv"
              f" {rows[:3]} {logs[:3]}")
        check("| 3 | up-again |" in text and "passed, 2 changes" in text
              and "- flux : Apply the FluxInstance" in text and "- mainbus_image : Push the image" in text
              and "node_base : Keep it" not in text,
              "the second up's changed tasks are counted and named in the report (the idempotency claim)")
        check("| Flux syncs | refs/heads/master (environment.yml) |" in text and "| Target | local |" in text
              and "stage lab, release v0.1.0" in text,
              "the report names the environment, the target and the ref Flux syncs")
        check("| 5 | customer-network | `uv run python tests/customer_layer/network_live.py --env cycle` |" in text
              and "| 6 | drill-pitr | `bin/mainbus drill cycle pitr --force` |" in text
              and "| 7 | drill-etcd | `bin/mainbus drill cycle etcd-restore --force` |" in text,
              "the customer network after the first smoke, under the cycle's lock; each drill its own phase")
        check("## Compared with the previous run\n\nNo earlier report of cycle in " in text,
              "the first run has no earlier report to compare with, and says so")

        # A blocking phase fails: the cycle stops, the report says where,
        # the environment is still decommissioned.
        r = s.mainbus("test-full", "cycle", "--force", STUB_UV_FAIL="50-maintain.yml")
        got = phases(s)
        text = (report(s) / "report.md").read_text()
        check(r.returncode == 1 and got == head + ["drill.yml -e mainbus_drill=pitr",
                                                   "drill.yml -e mainbus_drill=etcd-restore", "50-maintain.yml", "down.yml"]
              and "| Result | **failed** (at maintain) |" in text and "| maintain |" in text
              and "failed (exit 1)" in text and "| decommission |" in text,
              f"a failed phase stops the cycle, is named in the report, and the environment is still taken down {got}")
        check("skipped" not in text and "bench" not in text,
              "the cycle has no bench phase: a load test tool runs its own bench, outside it")
        check(re.search(r"No phase more than 30% \(and 30 s\) slower than in \d{8}T\d{6}Z(-\d)?; phases compared: \d+,", text) is not None,
              "the next run compares with the run before it: nothing slower")

        # A re-run that fails again: the smoke still runs, the phase fails.
        r = s.mainbus("test-full", "cycle", "--force", STUB_RERUN_FAIL="1")
        got = phases(s)
        text = (report(s) / "report.md").read_text()
        check(r.returncode == 1 and got == head + full[5:] and "| Result | **failed** (at smoke-again) |" in text,
              f"a CronJob that fails again when re-run fails the last smoke's phase; the smoke runs all the same {got}")

        r = s.mainbus("test-full", "cycle", "--force", STUB_NETWORK_FAIL="1")
        got = phases(s)
        text = (report(s) / "report.md").read_text()
        check(r.returncode == 1 and got == head + full[5:]
              and "| Result | **failed** (at customer-network) |" in text,
              f"a failed customer network check fails the cycle but does not stop it: the drills still run {got}")

        # A drill fails and the recovery check after it (a settle, the
        # CronJobs' re-runs since the first drill, then drill health: mainbus
        # start's wait, etcd and the smoke, changing nothing) passes: the
        # cycle goes on, its result stays failed; a later failure is named
        # too.
        recovery = ["rerun cycle <since>", "drill.yml -e mainbus_drill=health"]
        r = s.mainbus("test-full", "cycle", "--force", STUB_UV_FAIL="mainbus_drill=etcd-restore",
                      TEST_FULL_RECOVERY_SETTLE="2")
        got = phases(s)
        rep = report(s)
        text = (rep / "report.md").read_text()
        settled = [ln.split("\t") for ln in (rep / "phases.tsv").read_text().splitlines()
                   if ln.startswith("drill-etcd-recovery\t")]
        rlog = (rep / "08-drill-etcd-recovery.log").read_text() if (rep / "08-drill-etcd-recovery.log").exists() else ""
        check(r.returncode == 1 and got == head + ["drill.yml -e mainbus_drill=pitr",
                                                   "drill.yml -e mainbus_drill=etcd-restore"] + recovery + full[7:]
              and "| Result | **failed** (at drill-etcd) |" in text
              and re.search(r"\| 8 \| drill-etcd-recovery \| `sleep 2, scripts/rerun-cronjobs.sh cycle (\d+), then"
                            r" bin/mainbus drill cycle health` \|", text) is not None
              and len(set(c for c in s.calls() if re.fullmatch(r"rerun cycle \d+", c))) == 1
              and re.search(r"\| drill-etcd \|.*\| failed \(exit 1\) \|", text) is not None
              and re.search(r"\| smoke-again \|.*\| passed \|", text) is not None
              and "failed at drill-etcd" in r.stdout
              and len(settled) == 1 and int(settled[0][2]) >= 2 and "Settling for 2 s" in rlog,
              f"a failed drill whose recovery check passes (after the settle, the CronJobs' re-runs since the"
              f" first drill, drill health): the cycle goes on to its end, and fails {got} {settled}"
              f" {r.stdout.strip()[-200:]}")
        # A re-run that fails again in the recovery check: drill health
        # runs all the same, the check fails and the cycle stops there.
        r = s.mainbus("test-full", "cycle", "--force", STUB_UV_FAIL="mainbus_drill=pitr", STUB_RERUN_FAIL="1")
        got = phases(s)
        text = (report(s) / "report.md").read_text()
        check(r.returncode == 1 and got == head + ["drill.yml -e mainbus_drill=pitr"] + recovery + ["down.yml"]
              and "| Result | **failed** (at drill-pitr, drill-pitr-recovery) |" in text,
              f"a CronJob that fails again when re-run in the recovery check fails it, after drill health ran {got}")
        source = (s.repo / "scripts/test-full.sh").read_text()
        check("RECOVERY_SETTLE=${TEST_FULL_RECOVERY_SETTLE:-120}" in source,
              "the settle before a recovery check is 120 s unless TEST_FULL_RECOVERY_SETTLE says otherwise")
        r = s.mainbus("test-full", "cycle", "--force", STUB_UV_FAIL="mainbus_drill=pitr", STUB_SMOKE_FAIL_AT="2")
        got = phases(s)
        text = (report(s) / "report.md").read_text()
        check(r.returncode == 1 and got == head + ["drill.yml -e mainbus_drill=pitr"] + recovery
              + ["drill.yml -e mainbus_drill=etcd-restore"] + full[7:]
              and "| Result | **failed** (at drill-pitr, smoke-again) |" in text,
              f"every failed phase is named in the result {got}")
        # mainbus_drill= fails the drill and the health check after it.
        r = s.mainbus("test-full", "cycle", "--force", STUB_UV_FAIL="mainbus_drill=")
        got = phases(s)
        text = (report(s) / "report.md").read_text()
        check(r.returncode == 1 and got == head + ["drill.yml -e mainbus_drill=pitr"] + recovery + ["down.yml"]
              and "| Result | **failed** (at drill-pitr, drill-pitr-recovery) |" in text
              and "| drill-etcd |" not in text,
              f"a failed drill whose recovery check fails too stops the cycle there {got}")
        # --keep: a failed drill stops the cycle at once, so maintain and
        # rebuild do not destroy what it left.
        r = s.mainbus("test-full", "cycle", "--force", "--keep", STUB_UV_FAIL="mainbus_drill=pitr")
        got = phases(s)
        text = (report(s) / "report.md").read_text()
        check(r.returncode == 1 and got == head + ["drill.yml -e mainbus_drill=pitr"]
              and "| Result | **failed** (at drill-pitr) |" in text and "recovery" not in text
              and "skipped: --keep, the environment stays up" in text,
              f"with --keep a failed drill stops the cycle there, no recovery check, nothing after it {got}")
        # An interrupt after a failed drill: the verdict stays failed, the
        # result says where it was cut, the report still compares.
        # (The interrupt lands in the settle.)
        rc, err = interrupt(s, lambda calls: any("mainbus_drill=pitr" in c for c in calls),
                            STUB_UV_FAIL="mainbus_drill=pitr", TEST_FULL_RECOVERY_SETTLE="20")
        text = (report(s) / "report.md").read_text()
        check(rc == 130 and "| Result | **failed** (at drill-pitr, cancelled at drill-pitr-recovery) |" in text
              and "## Compared with the previous run" in text and "| decommission |" not in text
              and not any("mainbus_drill=health" in c for c in s.calls())
              and "Cancelled during drill-pitr-recovery: " in err,
              f"an interrupt after a failed drill keeps the verdict failed and names where it was cut, with the"
              f" comparison (exit {rc}) {err.strip()[-200:]}")

        # Phases more than 30% (and TEST_FULL_SLOWER_MIN s) slower
        # than in the environment's previous report are listed; another
        # environment's report, a renamed phase, a faster one, one that
        # failed in the earlier run and the first down are not.
        state = s.dir / "state-compare"
        earlier(state, "20000101T000000Z", "cycle", [("down", 1), ("smoke", 1), ("drill", 1),
                                                     ("customer-network", 9), ("smoke-again", 1, "failed (exit 1)")])
        earlier(state, "20000102T000000Z", "other", [("smoke", 100)])
        r = s.mainbus("test-full", "cycle", "--force", XDG_STATE_HOME=str(state), STUB_SMOKE_SLEEP="2",
                      STUB_UV_SLEEP="2", TEST_FULL_SLOWER_MIN="1")
        text = (report(s, state) / "report.md").read_text()
        section = text.split("## Compared with the previous run", 1)[-1]
        check(r.returncode == 0
              and "More than 30% (and 1 s) slower than in 20000101T000000Z (phases compared: 2," in section
              and "not the first down)" in section
              and re.search(r"^- smoke: [23]s, was 1s \((100|200)% slower\)$", section, re.M) is not None
              and section.count("\n- ") == 1,
              f"a phase more than 30% slower than in the previous report is listed, by how much; only phases that"
              f" passed in both, not the first down {section[:300]}")
        # The default floor of 30 s: a short phase's noise is not listed.
        state = s.dir / "state-floor"
        earlier(state, "20000101T000000Z", "cycle", [("smoke", 1)])
        r = s.mainbus("test-full", "cycle", "--force", XDG_STATE_HOME=str(state), STUB_SMOKE_SLEEP="2")
        text = (report(s, state) / "report.md").read_text()
        check(r.returncode == 0 and "No phase more than 30% (and 30 s) slower than in 20000101T000000Z;"
              " phases compared: 1," in text,
              "a phase under 30 s slower is not listed, however many percent")
        state = s.dir / "state-failed"
        earlier(state, "20000101T000000Z", "cycle", [("down", 9), ("up", 40, "failed (exit 2)")])
        r = s.mainbus("test-full", "cycle", "--force", XDG_STATE_HOME=str(state))
        text = (report(s, state) / "report.md").read_text()
        check(r.returncode == 0 and "No phase passed in both this run and 20000101T000000Z (the first down"
              " left out): nothing compared." in text,
              "an earlier run that failed early is compared on nothing, and the report says so")
        state = s.dir / "state-empty"
        earlier(state, "20000101T000000Z", "cycle", [])
        (state / "mainbus/test-full/20000101T000000Z/phases.tsv").write_text("")
        r = s.mainbus("test-full", "cycle", "--force", XDG_STATE_HOME=str(state))
        text = (report(s, state) / "report.md").read_text()
        check(r.returncode == 0 and "Could not read " in text and "20000101T000000Z/phases.tsv: no comparison." in text,
              "an unreadable earlier report is no failure, and the report says so")
        # awk failing on the two tables: "could not compare", not "nothing
        # compared".
        state = s.dir / "state-awk"
        earlier(state, "20000101T000000Z", "cycle", [("smoke", 1)])
        awk_dir = s.dir / "awk-stub"
        awk_dir.mkdir()
        (awk_dir / "awk").write_text(FAILING_AWK)
        (awk_dir / "awk").chmod(0o755)
        r = s.mainbus("test-full", "cycle", "--force", XDG_STATE_HOME=str(state), STUB_REAL_AWK=shutil.which("awk"),
                      PATH=f"{awk_dir}:{s.stub_dir}:{os.environ['PATH']}")
        text = (report(s, state) / "report.md").read_text()
        check(r.returncode == 0 and "Could not compare with 20000101T000000Z: awk failed" in text
              and "nothing compared" not in text,
              f"a comparison that fails says it could not compare {text.split('## Compared', 1)[-1][:200]}")

        # --keep: no decommission, even after a failure.
        r = s.mainbus("test-full", "cycle", "--force", "--keep", STUB_UV_FAIL="rebuild.yml")
        got = phases(s)
        text = (report(s) / "report.md").read_text()
        check(r.returncode == 1 and got[-1].startswith("rebuild.yml") and got.count("down.yml") == 1
              and "skipped: --keep, the environment stays up" in text,
              f"--keep leaves the environment up, also after a failure {got}")

        # An interrupt (Ctrl+C, or the workflow passing on a cancel to the
        # cycle's process group): the phase stops, no other starts, no
        # decommission, the report says so, the Lease is released.
        rc, err = interrupt(s, lambda calls: "down.yml" in " ".join(calls), STUB_UV_SLEEP="20")
        got = phases(s)
        text = (report(s) / "report.md").read_text()
        check(rc == 130 and got == ["down.yml"] and "| Result | **cancelled** (at down) |" in text
              and "| decommission |" not in text and not (s.kube / "lease.json").exists()
              and "Released the Lease" in err and "## Compared with the previous run" in text,
              f"an interrupt stops the cycle: no next phase, no decommission, the report says cancelled and still"
              f" compares, the Lease is released (exit {rc}) {got} {err.strip()[-300:]}")

        # An interrupt during the decommission: the message names it, so a
        # half removed environment is not read as one left up.
        uv_dir = s.dir / "uv-slow-down"
        uv_dir.mkdir()
        (uv_dir / "uv").write_text(SLOW_DECOMMISSION_UV)
        (uv_dir / "uv").chmod(0o755)
        seen = s.dir / "down-seen"
        rc, err = interrupt(s, lambda calls: sum("ansible/playbooks/down.yml" in c for c in calls) >= 2,
                            PATH=f"{uv_dir}:{s.stub_dir}:{os.environ['PATH']}", STUB_REAL_UV=str(s.stub_dir / "uv"),
                            STUB_DOWN_SEEN=str(seen))
        text = (report(s) / "report.md").read_text()
        check(rc == 130 and "| Result | **cancelled** (at decommission) |" in text
              and "Cancelled during decommission: the environment is left as it is at that point" in err,
              f"an interrupt during the decommission names that phase (exit {rc}) {err.strip()[-300:]}")
        # A signal after the last phase returned is not lost, and with
        # --keep it names the last phase that ran, not the skipped
        # decommission: a find that is slow while the report gets that
        # skipped row holds the run there.
        find_dir = s.dir / "find-slow"
        find_dir.mkdir()
        (find_dir / "find").write_text(SLOW_FIND)
        (find_dir / "find").chmod(0o755)
        rc, err = interrupt(s, lambda calls: "slow-find" in calls, "--keep",
                            PATH=f"{find_dir}:{s.stub_dir}:{os.environ['PATH']}", STUB_REAL_FIND=shutil.which("find"),
                            STUB_FIND_SEEN=str(s.dir / "find-seen"))
        text = (report(s) / "report.md").read_text()
        check(rc == 130 and "| Result | **cancelled** (after smoke-again, decommission skipped) |" in text
              and "Cancelled after smoke-again, decommission skipped: " in err
              and "skipped: --keep, the environment stays up" in text,
              f"a signal after the last phase, with KEEP=yes, names the last phase that ran (exit {rc})"
              f" {err.strip()[-300:]} {[ln for ln in text.splitlines() if ln.startswith('| Result')]}")

        # REF: Flux reads the code at that branch for every phase, through
        # extra vars with group_vars' mainbus_code and only the ref replaced.
        r = s.mainbus("test-full", "cycle", "--force", "--ref", "feature/x")
        ups = [c for c in s.calls() if "ansible/playbooks/up.yml" in c]
        groups = yaml.safe_load((ROOT / "ansible/inventory/group_vars/all.yml").read_text())["mainbus_code"]
        sent = [json.loads(m.group(1)) for c in ups for m in [re.search(r" -e (\{.*\}\})", c)] if m]
        check(r.returncode == 0 and len(sent) == 2
              and all(x["mainbus_code"] == dict(groups, ref="refs/heads/feature/x") for x in sent)
              and all(" -e {" in c for c in s.calls() if "ansible/playbooks/" in c)
              and "| Flux syncs | refs/heads/feature/x (REF) |" in (report(s) / "report.md").read_text(),
              f"--ref feature/x: every playbook gets mainbus_code with that ref, the rest as group_vars has it {sent[:1]}")
        r = s.mainbus("test-full", "cycle", "--force", "--ref", "refs/heads/master")
        check(r.returncode == 0 and not any(" -e {" in c for c in s.calls())
              and "| Flux syncs | refs/heads/master (REF) |" in (report(s) / "report.md").read_text(),
              "--ref equal to environment.yml's ref adds no override")

        # Refusals before the lock: nothing runs, no lock file.
        lock = s.run_dir / "mainbus-cycle.lock"
        lock.unlink(missing_ok=True)
        for args, says in ((("--target", "hetzner"), "target 'hetzner' is not available; the only target is local"),
                           (("--ref", "bad..ref"), "REF must be a branch name"),
                           (("--ref",), "--ref needs a value"),
                           (("--yes",), "Unknown argument to test-full: --yes")):
            r = s.mainbus("test-full", "cycle", "--force", *args)
            check(r.returncode == 1 and not phases(s) and says in r.stderr and not lock.exists(),
                  f"test-full {' '.join(args)} is refused before the lock: {says} {r.stderr.strip()[-200:]}")
        for name, body, says in (
                ("cycleprod", CYCLE_ENVIRONMENT.replace("stage: lab", "stage: prod"), "is stage 'prod' (ADR-0027)"),
                ("cyclenostage", CYCLE_ENVIRONMENT.replace("      stage: lab\n", ""), "is stage 'prod' (ADR-0027)"),
                ("cyclenovms", re.sub(r"      libvirt:\n.*\n.*\n", "", CYCLE_ENVIRONMENT), "has no libvirt section")):
            (s.repo / f"environments/{name}/inventory").mkdir(parents=True)
            (s.repo / f"environments/{name}/inventory/environment.yml").write_text(body)
            r = s.mainbus("test-full", name, "--force")
            check(r.returncode == 1 and not phases(s) and says in r.stderr
                  and not (s.run_dir / f"mainbus-{name}.lock").exists(),
                  f"test-full on {name} is refused: {says} {r.stderr.strip()[-200:]}")

        # Without --force it asks for the typed code, after the lock.
        rc, code, err = s.mainbus_confirmed("test-full", "cycle", answer="WRONG")
        check(rc == 1 and code is not None and not phases(s) and "DESTROYS environment cycle" in err
              and "rebuild of node-c" in err and "mainbus test-full --force" in err,
              f"test-full without --force asks for the code; a wrong answer runs nothing {err.strip()[-300:]}")

        r = subprocess_run(s, ["scripts/test-full.sh"])
        check(r.returncode == 2 and "runs under bin/mainbus test-full" in r.stderr,
              "scripts/test-full.sh refuses to run outside bin/mainbus test-full")

        def planned(*args):
            """The frame's arguments of mainbus -n test-full ... (its last line)."""
            cmd, extra = under_test.checkout_command()
            r = subprocess.run([*cmd, "-n", "test-full", "-e", "lab", *args], capture_output=True, text=True,
                               env={**os.environ, **extra}, check=False, timeout=120)
            words = shlex.split(r.stdout.splitlines()[-1]) if r.returncode == 0 and r.stdout else []
            return words[words.index("run") + 1:] if "run" in words else None
        check(planned() == ["test-full", "lab", "--target", "local"]
              and planned("--keep", "--ref", "topic/x", "--force", "--target", "local")
              == ["test-full", "lab", "--target", "local", "--keep", "--ref", "topic/x", "--force"],
              "mainbus test-full passes --target (local by default), --keep, --ref and --force")
    finally:
        shutil.rmtree(s.dir, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} full cycle check(s) failed")
        sys.exit(1)


def subprocess_run(s, argv):
    return subprocess.run(argv, cwd=s.repo, capture_output=True, text=True, env=s.env(TEST_FULL_ENV="cycle"),
                          check=False, timeout=60)


if __name__ == "__main__":
    main()
