"""Offline tests of scripts/image-check.sh (mainbus image-check, the CI job
image-digest): which release file it builds for and which it only compares
with its tag. Part of mainbus test (suite bin).

Each case runs the script copied into a throwaway Git repository with two
release files, v0.1.0 certified and cut (an annotated tag, as mainbus
release-tag makes it) and v0.2.0 the draft in the making, and a Dockerfile
with only its ARG VERSION. A stub bin/mainbus writes an OCI layout tar whose
index.json names STUB_DIGEST and logs each call, so nothing is built and
docker is never reached; a stub uv runs the test's own Python.
"""

import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
failures = []

D1, D2, D3 = ("sha256:" + c * 64 for c in "123")

# bin/mainbus image-oci --output <tar>: an OCI layout whose one manifest is STUB_DIGEST.
STUB_MAINBUS = r"""#!PYTHON
import io, json, os, sys, tarfile
with open(os.environ["STUB_MAINBUS_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\n")
out = sys.argv[sys.argv.index("--output") + 1]
index = json.dumps({"manifests": [{"digest": os.environ["STUB_DIGEST"]}]}).encode()
with tarfile.open(out, "w") as t:
    info = tarfile.TarInfo("index.json")
    info.size = len(index)
    t.addfile(info, io.BytesIO(index))
"""

# uv run [--quiet] python ARGS: this Python, which has PyYAML.
STUB_UV = r"""#!PYTHON
import os, sys
args = sys.argv[1:]
rest = args[args.index("python") + 1:]
os.execv(sys.executable, [sys.executable, *rest])
"""

RELEASE = """---
release: {release}
status: {status}
mainbus:
  version: {version}
  digest: {digest}
"""


def check(cond, msg, detail=""):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg + ("" if cond or not detail else f" {detail}"))


class Scratch:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="mainbus-image-check-"))
        self.repo = self.dir / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "releases").mkdir()
        shutil.copy2(ROOT / "scripts/image-check.sh", self.repo / "scripts/image-check.sh")
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        for path, body in ((self.repo / "bin/mainbus", STUB_MAINBUS), (self.bin / "uv", STUB_UV)):
            path.parent.mkdir(exist_ok=True)
            path.write_text(body.replace("#!PYTHON", "#!" + sys.executable, 1))
            path.chmod(0o755)
        self.make_log = self.dir / "mainbus.log"
        # No global or system Git configuration (signing, hooks), a fixed identity.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.test",
                        GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.test",
                        PATH=f"{self.bin}:{os.environ['PATH']}", STUB_MAINBUS_LOG=str(self.make_log))
        self.git("init", "-q", "-b", "master")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, text=True,
                              check=True).stdout.strip()

    def dockerfile(self, version):
        (self.repo / "Dockerfile").write_text(f"FROM scratch\nARG VERSION={version}\n")

    def release(self, release, status, version, digest):
        (self.repo / "releases" / f"{release}.yaml").write_text(
            RELEASE.format(release=release, status=status, version=version, digest=digest))

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def run(self, digest):
        self.make_log.unlink(missing_ok=True)
        r = subprocess.run([str(self.repo / "scripts/image-check.sh")], cwd=self.dir, env={**self.env, "STUB_DIGEST": digest},
                           capture_output=True, text=True, check=False, timeout=120)
        r.built = self.make_log.read_text().splitlines() if self.make_log.exists() else []
        return r


def cases(s):
    # v0.1.0 certified and cut; then v0.2.0 started as the draft in the making.
    s.dockerfile("v0.1.0")
    s.release("v0.1.0", "certified", "v0.1.0", D1)
    cut = s.commit("v0.1.0 certified")
    s.git("tag", "-a", "-m", "v0.1.0", "v0.1.0")
    s.dockerfile("v0.2.0-dev")
    s.release("v0.2.0", "draft", "v0.2.0-dev", D2)
    s.commit("v0.2.0 started")

    r = s.run(D2)
    check(r.returncode == 0 and len(r.built) == 1 and r.built[0].startswith("image-oci --output "),
          "the draft in the making pins the built digest: green, one build", f"{r.built} {r.stderr.strip()[-200:]}")
    check(f"ok   releases/v0.2.0.yaml pins {D2}, the digest the sources build" in r.stdout
          and f"ok   releases/v0.1.0.yaml pins {D1}, unchanged since its tag v0.1.0" in r.stdout,
          "it builds for v0.2.0 only, and v0.1.0 is compared with its tag", repr(r.stdout))

    r = s.run(D3)
    check(r.returncode == 1 and f"FAIL releases/v0.2.0.yaml pins {D2}, the sources build {D3}" in r.stdout
          and "FAIL releases/v0.1.0.yaml" not in r.stdout,
          "a stale pin fails the draft only, never the cut release that pins an older digest", repr(r.stdout))

    s.release("v0.1.0", "certified", "v0.1.0", D3)
    r = s.run(D2)
    check(r.returncode == 1 and f"FAIL releases/v0.1.0.yaml pins {D3}, its tag v0.1.0 pinned {D1}" in r.stdout,
          "a cut release whose digest changed since its tag fails", repr(r.stdout))
    s.release("v0.1.0", "certified", "v0.1.0", D1)

    s.git("tag", "-d", "v0.1.0")
    r = s.run(D2)
    check(r.returncode == 0 and "skip releases/v0.1.0.yaml: no tag v0.1.0 in this clone" in r.stdout,
          "a release without its tag in the clone is skipped", repr(r.stdout))
    s.git("tag", "-a", "-m", "v0.1.0", "v0.1.0", cut)

    s.dockerfile("v0.1.0")
    r = s.run(D1)
    check(r.returncode == 1 and not r.built
          and "FAIL releases/v0.1.0.yaml has the Dockerfile's version v0.1.0 but is certified, cut as v0.1.0" in r.stdout,
          "after the tag, the Dockerfile's version on a certified release fails without a build", repr(r.stdout))

    s.dockerfile("v9.9.9-dev")
    r = s.run(D2)
    check(r.returncode == 1 and not r.built
          and "ARG VERSION is v9.9.9-dev, the mainbus.version of 0 release files" in r.stdout,
          "a version no release file has fails without a build", repr(r.stdout))
    s.dockerfile("v0.2.0-dev")
    s.release("v0.3.0", "draft", "v0.2.0-dev", D2)
    r = s.run(D2)
    check(r.returncode == 1 and not r.built and "the mainbus.version of 2 release files" in r.stdout,
          "two release files with the Dockerfile's version fail without a build", repr(r.stdout))
    (s.repo / "releases/v0.3.0.yaml").unlink()

    # The certifying commit itself: certified and at its tag, or not tagged yet.
    s.git("checkout", "-q", "v0.1.0")
    r = s.run(D1)
    check(r.returncode == 0 and len(r.built) == 1 and f"ok   releases/v0.1.0.yaml pins {D1}, the digest" in r.stdout,
          "a certified release at the commit its tag names is built and checked", repr(r.stdout))
    s.git("tag", "-d", "v0.1.0")
    r = s.run(D1)
    check(r.returncode == 0 and len(r.built) == 1,
          "a certified release not tagged yet (the certifying commit) is built and checked", repr(r.stdout))


def ci_cases():
    # The tags reach CI: without them the cut releases are skipped,
    # and validate.py's frozen-release check finds no tag.
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    co = [st for st in jobs["test"]["steps"] if str(st.get("uses", "")).startswith("actions/checkout@")]
    check(len(co) == 1 and (co[0].get("with") or {}).get("fetch-depth") == 0,
          "ci.yml test: checks out the full history and the tags (fetch-depth: 0)")


def main():
    s = Scratch()
    try:
        cases(s)
    finally:
        shutil.rmtree(s.dir, ignore_errors=True)
    ci_cases()
    if failures:
        print(f"\n{len(failures)} check(s) of image-check failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
