"""The run frame the suites run (ADR-0043):
bin/mainbus starts the CLI's frame, `mainbus run <verb> ...`
(cli/src/run/), and runs MAINBUS_CLI_BIN instead of its own release build
when it is set. The suites set it to the CLI built here, once, from cli/
with the pinned Rust (debug), so a case never waits for a release build
and never runs another checkout's binary.

A suite copies bin/mainbus into its throwaway repository with install()
and adds env() to the environment of what it runs there; everything that
calls bin/mainbus there (the cases, the CLI's commands, scripts/test-full.sh's
phases, smoke.sh's locate) then reaches the frame built from this checkout.
"""

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_built = None


def tools_bin():
    """The pinned toolchain: mainbus test's MAINBUS_BIN, else the newest
    release's directory (scripts/tools-bin.sh)."""
    found = os.environ.get("MAINBUS_BIN")
    if found:
        return Path(found)
    return Path(subprocess.run([str(ROOT / "scripts/tools-bin.sh")], capture_output=True, text=True,
                               check=True).stdout.strip())


def binary():
    """The CLI built from this checkout's cli/ (debug, --locked), once per
    process. cargo's own lock on cli/target serialises the suites that
    build it at the same time (mainbus test --jobs N)."""
    global _built
    if _built is None:
        bin_dir = tools_bin()
        env = dict(os.environ, CARGO_HOME=str(Path.home() / ".cache/mainbus/cargo"), RUSTC=str(bin_dir / "rustc"),
                   RUSTDOC=str(bin_dir / "rustdoc"), RUSTFMT=str(bin_dir / "rustfmt"),
                   PATH=f"{bin_dir}:{os.environ['PATH']}", CARGO_TERM_COLOR="never")
        env.pop("MAKEFLAGS", None)
        r = subprocess.run([str(bin_dir / "cargo"), "build", "--locked", "--quiet"], cwd=ROOT / "cli", env=env,
                           capture_output=True, text=True, check=False)
        if r.returncode != 0:
            raise SystemExit(f"tests/bin/under_test.py: cargo build of cli/ failed:\n{r.stderr}")
        _built = ROOT / "cli/target/debug/mainbus"
    return _built


def install(repo):
    """bin/mainbus of the throwaway repository."""
    dest = Path(repo) / "bin/mainbus"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "bin/mainbus", dest)
    binary()
    return dest


def env():
    """What a run of bin/mainbus needs in its environment: the frame built
    here."""
    return {"MAINBUS_CLI_BIN": str(binary())}


def frame_source():
    """The frame's code, comments left out, for the cases that read it (the
    lock's open, the one decryption): cli/src/run/."""
    files = sorted((ROOT / "cli/src/run").glob("*.rs"))
    return "\n".join(ln for f in files for ln in f.read_text().splitlines() if not ln.lstrip().startswith("//"))


def checkout_command():
    """How a suite runs this checkout's own bin/mainbus (no copy): argv and
    the variables to add to its environment."""
    return [str(ROOT / "bin/mainbus")], env()
