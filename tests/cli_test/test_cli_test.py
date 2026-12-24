"""How mainbus test picks its suites, and that the Makefile runs nothing,
offline. Part of mainbus test.

mainbus test runs every suite of tests/suites.toml unless --suite names
some, one at a time unless --jobs says more, and --suite list only prints
them (tests/README.md). This proves, with --dry-run where a run would start
suites, and for real where the CLI stops before any:

- mainbus test runs every suite, one at a time, in the file's order;
  --jobs 8 runs them 8 at a time, the longest first;
- --suite bin,render runs those, in the file's order, and says only they
  ran; an unknown name fails;
- --suite list prints the list and runs nothing; mixed with another suite
  it fails, so no line says a suite ran when none did;
- mainbus release-tag runs lint, then every suite one at a time, then tags;
- for real, on a throwaway checkout whose tests/suites.toml has suites of
  `true`, `false` and `sleep`: one at a time it stops at the first failure
  with its status; with --jobs 2 it starts no new suite after a failure,
  lets the running ones end and prints each suite's output as one block;
- MainBus has no make targets: the Makefile, a stub, says which mainbus command to run
  for any target and runs nothing, whatever its command line holds
  (skipped, and said so, where make is not installed: the workstation
  needs it no more).
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/bin"))
import under_test  # noqa: E402

SUITES = tomllib.loads((ROOT / "tests/suites.toml").read_text())
NAMES = list(SUITES)
MAINBUS, EXTRA = under_test.checkout_command()
# A run of make (or of mainbus under make) passes its flags and its
# variables down through the environment; each run here starts from none.
ENV = {k: v for k, v in os.environ.items()
       if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES", "GNUMAKEFLAGS", "MAKEFILES", "SUITE", "JOBS",
                    "MAINBUS_ROOT")}
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def mainbus(*args, env=None):
    return subprocess.run([*MAINBUS, *args], cwd=ROOT, env={**ENV, **EXTRA, **(env or {})}, capture_output=True,
                          text=True, timeout=120)


def make(*args, env=None):
    return subprocess.run(["make", "--no-print-directory", *args], cwd=ROOT, env={**ENV, **EXTRA, **(env or {})},
                          capture_output=True, text=True, timeout=120)


def runs(out):
    """The suites a dry run would start, in order."""
    return re.findall(r"^suite ([a-z0-9_]+): ", out, re.M)


check(len(NAMES) > 20 and "cli_test" in NAMES, f"tests/suites.toml's suites were found ({len(NAMES)})")

r = mainbus("-n", "test")
check(r.returncode == 0 and runs(r.stdout) == NAMES and "at a time" not in r.stdout
      and "mainbus test: only" not in r.stdout and r.stdout.startswith("uv sync --inexact\n"),
      "mainbus test runs deps-lint, then every suite, one at a time, in the file's order")
r = mainbus("-n", "test", "--jobs", "8")
got = runs(r.stdout)
secs = [SUITES[n]["seconds"] for n in got]
check(r.returncode == 0 and "8 at a time, the longest first" in r.stdout and sorted(got) == sorted(NAMES)
      and secs == sorted(secs, reverse=True),
      f"mainbus test --jobs 8 runs every suite 8 at a time, the longest first ({got[:2]})")
r = mainbus("-n", "test", env={"SUITE": "render", "JOBS": "8"})
check(r.returncode == 0 and runs(r.stdout) == NAMES and "at a time" not in r.stdout,
      "SUITE and JOBS in the environment mean nothing to mainbus test: every suite runs, one at a time")

r = mainbus("-n", "test", "--suite", "bin,render")
check(r.returncode == 0 and runs(r.stdout) == ["render", "bin"]
      and "mainbus test: only render bin ran; the full mainbus test is still required" in r.stdout,
      "--suite bin,render runs those two in the file's order and says only they ran")
r = mainbus("-n", "test", "--suite", "bin", "--suite", "render")
check(r.returncode == 0 and runs(r.stdout) == ["render", "bin"], "--suite repeated is the same as a comma list")
r = mainbus("test", "--suite", "render,nosuch")
check(r.returncode == 2 and "mainbus test: no suite nosuch" in r.stderr and not runs(r.stdout) and not r.stdout,
      "an unknown suite fails before any suite runs")
for bad in ("0", "100", "x"):
    r = mainbus("test", "--jobs", bad)
    check(r.returncode == 2 and ("is not a number from 1 to 99" in r.stderr or "the value is a number" in r.stderr)
          and not r.stdout, f"--jobs {bad} fails before any suite runs")

r = mainbus("test", "--suite", "list")
check(r.returncode == 0 and r.stdout.startswith("SUITE ") and "(all)" in r.stdout
      and all(re.search(rf"^{n} ", r.stdout, re.M) for n in NAMES) and "mainbus test: only" not in r.stdout,
      "--suite list prints every suite and says nothing ran")
r = mainbus("test-list")
check(r.returncode == 0 and r.stdout == mainbus("test", "--suite", "list").stdout, "mainbus test-list prints the same")
total = sum(s["seconds"] for s in SUITES.values())
check(f"~{total}s" in r.stdout, f"test-list sums the suites' times (~{total}s)")
for pick in ("list,render", "render,list", "list,backup"):
    r = mainbus("test", "--suite", pick)
    check(r.returncode == 2 and "mainbus test: --suite list takes no other suite" in r.stderr
          and not r.stdout, f"--suite {pick} fails and prints neither the list nor a line saying a suite ran")

r = mainbus("-n", "release-tag", "--version", "v9.9.9")
out = r.stdout
check(r.returncode == 0 and runs(out) == NAMES and "at a time" not in out
      and out.index("release.py preflight v9.9.9") < out.index("uv run yamllint .") < out.index("suite render:")
      < out.index("release.py tag v9.9.9"),
      "mainbus release-tag: the preflight, lint, every suite one at a time, then the tag")
r = mainbus("release-tag", "--suite", "render")
check(r.returncode == 2 and not r.stdout, "release-tag takes no --suite: its gate is every suite")
r = mainbus("release-tag")
check(r.returncode == 2 and "usage: mainbus release-tag --version" in r.stderr, "release-tag needs --version")

# The scheduler for real, on a throwaway checkout (MAINBUS_ROOT, as
# cli/tests/binary.rs makes one) with a stub uv for deps-lint: the suites
# are true, false and sleep, the CLI is the one built here.
FAKE_SUITES = """
[slow]
seconds = 3
what = "sleeps"
paths = "x/"
run = [
  "echo slow-start",
  "sleep 1",
  "echo slow-end",
]

[good]
seconds = 2
what = "passes"
paths = "x/"
run = [
  "echo good-a",
  "true",
  "echo good-b",
]

[bad]
seconds = 1
what = "fails"
paths = "x/"
run = [
  "echo bad-a",
  "false",
  "echo bad-never",
]

[last]
seconds = 1
what = "after the failure"
paths = "x/"
run = [
  "echo last-ran",
]
"""


def blocks(out):
    """Each suite's output as the run printed it: from its 'mainbus test:
    <name>' line to the next one."""
    parts = re.split(r"^mainbus test: ([a-z]+)\n", out, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


with tempfile.TemporaryDirectory(prefix="mainbus-cli-test-") as tmp:
    fake = Path(tmp)
    for d in ("cli", "bin", "scripts", "tests", "stub"):
        (fake / d).mkdir()
    (fake / "cli/Cargo.toml").write_text("")
    (fake / "bin/mainbus").write_text("#!/bin/sh\nexit 99\n")
    (fake / "scripts/mainbus_locate.py").write_text("")
    (fake / "tests/suites.toml").write_text(FAKE_SUITES)
    for f in ("bin/mainbus", "stub/uv"):
        (fake / f).write_text("#!/bin/sh\nexit 0\n" if f == "stub/uv" else (fake / f).read_text())
        (fake / f).chmod(0o755)
    # HOME too: the CLI puts ~/.local/bin, where the real uv is, first.
    fake_env = {**ENV, "MAINBUS_ROOT": str(fake), "MAINBUS_BIN": str(fake / "stub"), "HOME": str(fake / "home"),
                "MAINBUS_CONFIG": str(fake / "home/config.toml"),
                "PATH": f"{fake / 'stub'}:{os.environ['PATH']}"}

    def fake_test(*args):
        return subprocess.run([str(under_test.binary()), "test", *args], cwd=fake, env=fake_env,
                              capture_output=True, text=True, timeout=120)

    r = fake_test()
    b = blocks(r.stdout)
    check(r.returncode == 1 and list(b) == ["slow", "good", "bad"] and "slow-end" in b["slow"]
          and "bad-a" in b["bad"] and "bad-never" not in r.stdout and "last-ran" not in r.stdout
          and "suite bad failed (exit 1); no other suite runs" in r.stderr,
          f"one at a time, for real: the file's order, stopping at the first failure with its status"
          f" (exit {r.returncode}, {list(b)}) {r.stderr[-200:]}")
    r = fake_test("--jobs", "2")
    b = blocks(r.stdout)
    check(r.returncode == 1 and sorted(b) == ["bad", "good", "slow"] and "last-ran" not in r.stdout
          and b.get("slow") == "slow-start\nslow-end\n" and b.get("good") == "good-a\ngood-b\n"
          and b.get("bad") == "bad-a\n" and "no new suite starts" in r.stderr
          and "mainbus test: failed: bad" in r.stderr,
          f"--jobs 2, for real: no new suite after the failure, the running one ends, each output one block"
          f" (exit {r.returncode}, {b}) {r.stderr[-200:]}")
    r = fake_test("--jobs", "2", "--suite", "slow,good,last")
    b = blocks(r.stdout)
    check(r.returncode == 0 and sorted(b) == ["good", "last", "slow"] and b.get("last") == "last-ran\n"
          and "only slow good last ran" in r.stdout,
          f"--jobs 2 with passing suites: every one runs, exit 0 (exit {r.returncode}, {list(b)}) {r.stderr[-200:]}")

# MainBus has no make targets: the Makefile only says which mainbus command to run, for
# any target, and runs nothing; no value of make's command line reaches a
# shell, not even through the environment make gives a recipe. Only where
# make is installed: a workstation no longer needs it
# (https://docs.hardstaq.com/mainbus/new-workstation.html).
if shutil.which("make") is None:
    print("SKIP the Makefile stub's checks: no make on PATH (a workstation needs it no more)")
    sys.exit(1 if failures else 0)
canary = ROOT / ".make-env-canary"
canary.unlink(missing_ok=True)
r = make("test", "SUITE=bin,render", "JOBS=8")
check(r.returncode == 2 and "MainBus has no make targets" in r.stderr and "run bin/mainbus test instead" in r.stderr
      and not r.stdout and not runs(r.stdout), f"make test says to run bin/mainbus test, runs no suite {r.stderr[-200:]}")
r = make()
check(r.returncode == 2 and "MainBus has no make targets" in r.stderr and "bin/mainbus --help" in r.stderr, "make alone says MainBus has no make targets")
r = make("rebuild", "ENV=lab", "NODE=a'b;touch .make-env-canary", "FORCE=yes")
check(r.returncode == 2 and "run bin/mainbus rebuild -e lab instead" in r.stderr and not canary.exists(),
      f"make rebuild ENV=lab NODE=... runs nothing {r.stderr[-200:]}")
for bad in ("x;touch .make-env-canary", "a b", "$(shell touch .make-env-canary)", "x'y", "HLAB", "h_lab",
            "x`touch .make-env-canary`", "lab\\#;touch .make-env-canary", "lab\\#`touch .make-env-canary`", "lab\\#",
            "lab#x", "lab\\", "lab,x", "lab)x"):
    r = make("up", f"ENV={bad}", "NODE=$(shell touch .make-env-canary)")
    check(r.returncode == 2 and "MainBus has no make targets" in r.stderr and " -e " not in r.stderr and not canary.exists(),
          f"ENV={bad!r} is left out of the message and nothing runs")
for target in ("$(shell touch .make-env-canary)", "x;touch .make-env-canary", "`touch .make-env-canary`"):
    r = make(target)
    check(r.returncode == 2 and "run bin/mainbus <command> instead" in r.stderr and not canary.exists(),
          f"a target {target!r} is left out of the message and nothing runs")
canary.unlink(missing_ok=True)

if failures:
    print(f"\n{len(failures)} check(s) failed")
    sys.exit(1)
print("\nmainbus test's suites: all checks passed")
