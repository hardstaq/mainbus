"""Offline tests of `mainbus backup` and `mainbus restore`:
the CLI's wiring of the two verbs, with the same throwaway repository, stub
uv, stub kubectl and private lock directory as tests/bin/test_mainbus.py, and
stub scripts/mainbus-backup.py and scripts/mainbus-restore.py that log how
they were called. The lock, stage prod, the typed name and code, the preview
before the question and its choice handed to the run after it, the dry run
and the exit status passed through. Last, the real scripts once through the
frame: they find their lock held. Part of mainbus test. Never touches a real
environment.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mainbus import PROD_ENVIRONMENT, ROOT, Scratch, check, failures  # noqa: E402

# One JSON line per call into $STUB_VERB_LOG: how it was called, and whether
# it ran under the lock of `mainbus <verb>` (the lock file names the run's
# pid and verb, and a fresh open of it cannot take the lock). The preview's
# --plan-out file is written, as the real script does; the mode of its
# directory and whether --plan's file is there are logged. Exits
# $STUB_VERB_DRY_EXIT with --dry-run, else $STUB_VERB_EXIT (0 by default).
STUB_SCRIPT = """import fcntl, json, os, stat, sys
verb = "VERB"
argv = sys.argv[1:]
env = argv[argv.index("--env") + 1]
pid = os.environ.get("MAINBUS_LOCK_PID", "")
lock = os.path.join(os.environ["MAINBUS_LOCK_DIR"], "mainbus-" + env + ".lock")
try:
    with open(lock) as f:
        text = f.read()
except OSError:
    text = ""
held = False
try:
    with open(lock) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
        except BlockingIOError:
            held = True
except OSError:
    pass
rec = {"argv": argv, "locked": held and bool(pid) and text.startswith("pid " + pid + ", mainbus " + verb)}
for flag in ("--plan-out", "--plan"):
    if flag in argv:
        p = argv[argv.index(flag) + 1]
        d = os.path.dirname(p)
        rec[flag] = {"path": p, "dir_mode": oct(stat.S_IMODE(os.stat(d).st_mode)) if os.path.isdir(d) else None,
                     "exists": os.path.exists(p)}
        if flag == "--plan-out":
            open(p, "w").write("{}")
for k in ("KUBECONFIG", "MAINBUS_KUBECTL", "MAINBUS_STAGE", "MAINBUS_RESTORE_PROD", "MAINBUS_LOCK_ENV"):
    rec[k] = os.environ.get(k)
with open(os.environ["STUB_VERB_LOG"], "a") as f:
    f.write(json.dumps(rec) + "\\n")
code = os.environ.get("STUB_VERB_DRY_EXIT" if "--dry-run" in argv else "STUB_VERB_EXIT") or "0"
sys.exit(int(code))
"""

ODD_ENVIRONMENT = PROD_ENVIRONMENT.replace("stage: prod", "stage: production")


def plain(argv):
    """The arguments without --plan-out or --plan and its file."""
    out, skip = [], False
    for a in argv:
        if skip:
            skip = False
        elif a in ("--plan-out", "--plan"):
            skip = True
        else:
            out.append(a)
    return out


def main():
    s = Scratch()
    verb_log = s.dir / "verbs.log"
    os.environ["STUB_VERB_LOG"] = str(verb_log)
    holder = None
    try:
        for verb in ("backup", "restore"):
            (s.repo / f"scripts/mainbus-{verb}.py").write_text(STUB_SCRIPT.replace("VERB", verb, 1))
        for name, text in (("prodenv", PROD_ENVIRONMENT), ("oddenv", ODD_ENVIRONMENT)):
            (s.repo / f"environments/{name}/inventory").mkdir(parents=True)
            (s.repo / f"environments/{name}/inventory/environment.yml").write_text(text)

        def calls():
            lines = verb_log.read_text().splitlines() if verb_log.exists() else []
            verb_log.unlink(missing_ok=True)
            return [json.loads(ln) for ln in lines]

        def run(*args, **extra):
            verb_log.unlink(missing_ok=True)
            r = s.mainbus(*args, **extra)
            return r, calls()

        def confirmed(*args, **kw):
            verb_log.unlink(missing_ok=True)
            rc, code, err = s.mainbus_confirmed(*args, **kw)
            return rc, code, err, calls()

        def handed(c):
            """The preview wrote its choice in a private directory, the run
            after the question got that file, and it is gone afterwards."""
            out, plan = c[0].get("--plan-out") or {}, c[1].get("--plan") or {} if len(c) > 1 else {}
            return (out.get("dir_mode") == "0o700" and plan.get("path") == out.get("path") and plan.get("exists")
                    and not Path(out["path"]).parent.exists())

        # 1. backup: one call under the lock, with the environment's
        # kubeconfig, kubectl and stage.
        r, c = run("backup", "-e", "lab")
        check(r.returncode == 0 and len(c) == 1 and c[0]["argv"] == ["--env", "lab"] and c[0]["locked"]
              and c[0]["MAINBUS_LOCK_ENV"] == "lab"
              and (c[0]["KUBECONFIG"] or "").endswith("/kubeconfig")
              and c[0]["MAINBUS_KUBECTL"] == str(s.kubectl) and c[0]["MAINBUS_STAGE"] == "lab"
              and c[0]["MAINBUS_RESTORE_PROD"] is None and "Type " not in r.stderr,
              f"mainbus backup -e lab runs scripts/mainbus-backup.py once, under the lock, asking nothing {c} {r.stderr[-300:]}")

        # 2. Its dry run, both spellings: one call with --dry-run, no lock, no question.
        for args in (("backup", "-e", "lab", "--dry-run"), ("-n", "backup", "-e", "lab")):
            r, c = run(*args)
            check(r.returncode == 0 and len(c) == 1 and c[0]["argv"] == ["--env", "lab", "--dry-run"]
                  and not c[0]["locked"] and c[0]["MAINBUS_LOCK_ENV"] is None and "Type " not in r.stderr,
                  f"mainbus {' '.join(args)} runs the script once with --dry-run, no lock {c} {r.stderr[-300:]}")

        # 3. The script's exit status is the run's.
        r, c = run("backup", "-e", "lab", STUB_VERB_EXIT="3")
        check(r.returncode == 3 and len(c) == 1, f"mainbus backup passes the script's exit 3 through ({r.returncode})")

        # 4. Another run holds the lock: refused, the script not run.
        env = "lab"
        lab_lock = s.run_dir / f"mainbus-{env}.lock"  # the environment's lock, named as the CLI names it
        holder = subprocess.Popen(["flock", str(lab_lock), "-c", "echo held; exec sleep 60"],
                                  stdout=subprocess.PIPE, text=True)
        check(holder.stdout.readline().strip() == "held", "a background process holds the lab's lock")
        r, c = run("backup", "-e", "lab")
        check(r.returncode == 2 and not c and "Another mainbus run" in r.stderr,
              f"mainbus backup while another run holds the lock is refused, the script not run {r.stderr[-300:]}")
        r, c = run("restore", "-e", "lab")
        check(r.returncode == 2 and not c and "Another mainbus run" in r.stderr and "Type " not in r.stderr,
              f"mainbus restore while another run holds the lock is refused before the preview {r.stderr[-300:]}")
        holder.kill()
        holder.wait()
        holder = None
        s.wait_unlocked(lab_lock)

        # 5. restore asks the name and the code after the preview, and the
        # run after the question gets the preview's choice.
        rc, code, err, c = confirmed("restore", "-e", "lab", name="nope")
        check(rc == 2 and code is None and len(c) == 1 and plain(c[0]["argv"]) == ["--env", "lab", "--dry-run"]
              and c[0]["locked"] and "mainbus restore DELETES the platform database of environment lab" in err,
              f"mainbus restore with a wrong name: the preview only, no real call {c} {err[-300:]}")
        rc, code, err, c = confirmed("restore", "-e", "lab", name="lab")
        check(rc == 0 and code is not None
              and [plain(x["argv"]) for x in c] == [["--env", "lab", "--dry-run"], ["--env", "lab"]]
              and all(x["locked"] for x in c) and c[1]["MAINBUS_STAGE"] == "lab"
              and c[1]["MAINBUS_RESTORE_PROD"] is None,
              f"mainbus restore with the name and the code: the preview, then the real call, under the lock {c} {err[-300:]}")
        check(len(c) == 2 and handed(c),
              f"the preview writes its choice in a private directory, the run after the question gets it, then it goes {c}")

        # 6. --force: no question, no preview.
        r, c = run("restore", "-e", "lab", "--force")
        check(r.returncode == 0 and [x["argv"] for x in c] == [["--env", "lab"]] and c[0]["locked"]
              and "Type " not in r.stderr,
              f"mainbus restore --force: one real call, no preview, no question {c} {r.stderr[-300:]}")

        # 7. A preview that refuses or fails ends the run, asking nothing,
        # with 2: nothing was changed. A real run's 1 (stopped midway) is 1.
        for dry_exit in ("2", "1"):
            r, c = run("restore", "-e", "lab", STUB_VERB_DRY_EXIT=dry_exit)
            check(r.returncode == 2 and [plain(x["argv"]) for x in c] == [["--env", "lab", "--dry-run"]]
                  and "Type " not in r.stderr,
                  f"mainbus restore: a preview that exits {dry_exit} ends the run with 2, nothing asked {c} {r.stderr[-300:]}")
        r, c = run("restore", "-e", "lab", "--force", STUB_VERB_EXIT="1")
        check(r.returncode == 1 and len(c) == 1, f"mainbus restore: the real run's exit 1 is the run's ({r.returncode})")

        # 8. Stage prod without --prod: refused before the lock.
        prod_lock = s.run_dir / "mainbus-prodenv.lock"
        prod_lock.unlink(missing_ok=True)
        r, c = run("restore", "-e", "prodenv")
        check(r.returncode == 2 and not c and "--prod" in r.stderr and "refused on PRODUCTION environment prodenv" in r.stderr
              and not prod_lock.exists(),
              f"mainbus restore on prod without --prod is refused before the lock {r.stderr[-300:]}")

        # 9. Stage prod with --prod --force: --force ignored, the question asked.
        rc, code, err, c = confirmed("restore", "-e", "prodenv", "--prod", "--force", name="prodenv")
        check(rc == 0 and code is not None and "--force is ignored" in err and "This question cannot be skipped" in err
              and [plain(x["argv"]) for x in c] == [["--env", "prodenv", "--dry-run"], ["--env", "prodenv"]]
              and c[1]["MAINBUS_RESTORE_PROD"] == "yes" and c[1]["MAINBUS_STAGE"] == "prod" and c[1]["locked"],
              f"mainbus restore on prod with --prod: --force ignored, asked, MAINBUS_RESTORE_PROD=yes {c} {err[-300:]}")

        # 10. A stage that is not lab or pre (a typo) is taken as prod.
        r, c = run("restore", "-e", "oddenv", "--force")
        check(r.returncode == 2 and not c and "taken as PRODUCTION" in r.stderr and "--prod" in r.stderr,
              f"mainbus restore on stage 'production' without --prod is refused, --force or not {r.stderr[-300:]}")
        rc, code, err, c = confirmed("restore", "-e", "oddenv", "--prod", "--force", name="oddenv")
        check(rc == 0 and code is not None and "--force is ignored" in err and len(c) == 2
              and c[1]["MAINBUS_RESTORE_PROD"] == "yes" and c[1]["MAINBUS_STAGE"] == "production",
              f"on stage 'production' with --prod: --force ignored, asked {c} {err[-300:]}")

        # 11. --from goes to the script.
        r, c = run("restore", "-e", "lab", "--from", "platform-0a1b2c3d", "--force")
        check(r.returncode == 0 and [x["argv"] for x in c] == [["--env", "lab", "--from", "platform-0a1b2c3d"]],
              f"mainbus restore --from platform-0a1b2c3d passes it to the script {c} {r.stderr[-300:]}")

        # 12. A bad --from: the CLI's grammar, and the frame's own check.
        r, c = run("restore", "-e", "lab", "--from", "x;y", "--force")
        check(r.returncode == 2 and not c, f"mainbus restore --from 'x;y' is refused by the CLI ({r.returncode})")
        r, c = run("restore", "lab", "--from", "zz", "--force")
        check(r.returncode == 2 and not c and "--from 'zz'" in r.stderr,
              f"bin/mainbus restore lab --from zz is refused by the frame {r.stderr[-300:]}")

        # 13. restore's dry run: no lock, no question, one call.
        for args in (("restore", "-e", "lab", "--dry-run"), ("-n", "restore", "-e", "lab")):
            r, c = run(*args)
            check(r.returncode == 0 and [x["argv"] for x in c] == [["--env", "lab", "--dry-run"]]
                  and not c[0]["locked"] and "Type " not in r.stderr,
                  f"mainbus {' '.join(args)}: one call with --dry-run, no lock, no question {c} {r.stderr[-300:]}")

        # 14. The real scripts through the frame: they find the lock held and
        # go on to their first read of the cluster, which the stub kubectl
        # does not answer (refused there, exit 2, nothing changed).
        for f in (ROOT / "scripts/mainbus-backup.py", ROOT / "scripts/mainbus-restore.py",
                  ROOT / "scripts/backup-restore.py", ROOT / "scripts/flux_subst.py"):
            shutil.copy2(f, s.repo / "scripts" / f.name)
        (s.repo / "environments/lab/.secrets").mkdir(exist_ok=True)
        (s.repo / "environments/lab/.secrets/kubeconfig").write_text("")
        r = s.mainbus("backup", "-e", "lab")
        check(r.returncode == 2 and "which holds its lock" not in r.stderr
              and "mainbus backup: cannot read flux-system/mainbus-environment" in r.stderr,
              f"the real mainbus-backup.py under the frame's lock passes its lock check {r.returncode} {r.stderr[-300:]}")
        r = s.mainbus("restore", "-e", "lab", "--force")
        check(r.returncode == 2 and "which holds its lock" not in r.stderr
              and "step 0 refused: cannot read flux-system/mainbus-environment" in r.stderr,
              f"the real mainbus-restore.py under the frame's lock passes its lock check {r.returncode} {r.stderr[-300:]}")
    finally:
        if holder is not None:
            holder.kill()
            holder.wait()
        shutil.rmtree(s.dir, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} backup and restore check(s) failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
