"""The pinned image builder, offline. Part of mainbus test.

scripts/image-builder.sh makes sure the buildx builder that builds
MainBus's own image runs the BuildKit image the release file pins
(toolchain.buildkit.image), because the digest depends on BuildKit's
version (its gzip of the layers). This proves, with a fake docker on PATH:

- no builder: it is created, docker-container, with the pinned image, and
  never made the default (no --use);
- a builder with the pinned image: nothing is created or removed;
- a builder with another image, or none: it is removed and created again;
- the builder's name and image come from the arguments.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/image-builder.sh"
PIN = "docker.io/moby/buildkit:v9.9.9@sha256:" + "a" * 64
OTHER = "docker.io/moby/buildkit:v9.9.8@sha256:" + "b" * 64
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


# A docker that logs each call and answers `buildx inspect NAME` from the
# file $FAKE/builder (absent: no builder; else the image it runs, or "-" for
# a builder without an image option), in the format buildx 0.38 prints.
FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >>"$FAKE/calls"
if [[ $1 == buildx && $2 == inspect ]]; then
  [[ -f $FAKE/builder ]] || { echo "ERROR: no builder \"$3\" found" >&2; exit 1; }
  echo "Name:          $3"
  echo "Driver:        docker-container"
  echo "Nodes:"
  echo "Name:                  ${3}0"
  img=$(cat "$FAKE/builder")
  [[ $img == - ]] || echo "Driver Options:        image=\"$img\""
  echo "Status:                running"
fi
exit 0
"""


def run(state):
    with tempfile.TemporaryDirectory() as d:
        fake = Path(d)
        (fake / "docker").write_text(FAKE_DOCKER)
        (fake / "docker").chmod(0o755)
        if state is not None:
            (fake / "builder").write_text(state)
        env = dict(os.environ, FAKE=str(fake), PATH=f"{fake}:{os.environ['PATH']}")
        p = subprocess.run([str(SCRIPT), "mainbus-t", PIN], env=env, capture_output=True, text=True)
        calls = (fake / "calls").read_text().splitlines() if (fake / "calls").exists() else []
        return p.returncode, calls


def creates(calls):
    return [c for c in calls if c.startswith("buildx create")]


def removes(calls):
    return [c for c in calls if c.startswith("buildx rm")]


rc, calls = run(None)
c = creates(calls)
check(rc == 0 and len(c) == 1 and not removes(calls)
      and "--name mainbus-t" in c[0] and "--driver docker-container" in c[0]
      and f"--driver-opt image={PIN}" in c[0] and "--use" not in c[0],
      f"no builder: created once, docker-container, the pinned image, not --use ({calls})")

rc, calls = run(PIN)
check(rc == 0 and not creates(calls) and not removes(calls),
      f"builder runs the pinned image: left alone ({calls})")

for state, what in ((OTHER, "another image"), ("-", "no image option")):
    rc, calls = run(state)
    r, c = removes(calls), creates(calls)
    check(rc == 0 and r == ["buildx rm mainbus-t"] and len(c) == 1 and f"image={PIN}" in c[0]
          and calls.index(r[0]) < calls.index(c[0]),
          f"builder with {what}: removed, then created with the pin ({calls})")

if failures:
    print(f"\n{len(failures)} check(s) failed")
    sys.exit(1)
print("\nimage builder: all checks passed")
