"""mainbus pins (scripts/pins.py) on a copy of the tree. Part of mainbus test.

- The tree as it is: every place has the release file's versions.
- With every version, chart digest and image digest of the release file
  changed, it writes them all: none of the old ones is left where Flux,
  Ansible or a build reads it, but for the ones it leaves on purpose. So a new
  place written another way fails here until PLACES has it.
- A second run changes nothing, and --check changes nothing at all.
- A place that is gone, and a pin that is gone, are refused with no file
  changed.
"""

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import pins  # noqa: E402

failures = []



def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def snapshot(root):
    return {f: (root / f).read_bytes() for f in pins.tracked(root) if (root / f).is_file()}


def refused(root):
    try:
        pins.run(root)
    except pins.Wrong as e:
        return str(e)
    return ""


def bump(node, path=""):
    """The same tree with another version and digest in every pin."""
    if isinstance(node, dict):
        return {k: bump(v, f"{path}.{k}".lstrip(".")) for k, v in node.items()}
    if isinstance(node, str):
        if m := pins.IMAGE_RE.fullmatch(node):
            suffix = pins.variant(m["tag"])
            return f"{m['repo']}:99.{abs(hash(m['repo'])) % 997}.0{suffix}@sha256:{m['digest'][7:][::-1]}"
        if path.endswith("chart_digest"):
            return node[::-1]
        if path.endswith("chart_version") or path in ("toolchain.workstation.rust.version", "mainbus.version"):
            return f"98.{len(path)}.7"
    return node


def pinned_values(doc):
    out = {}

    def walk(node, path=""):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}".lstrip("."))
        elif isinstance(node, str):
            if m := pins.IMAGE_RE.fullmatch(node):
                out[path] = m["digest"]
            elif path.endswith("chart_digest"):
                out[path] = f"sha256:{node}"
    walk(doc)
    return out


changes = pins.run(ROOT, write=False)
check(not changes, f"every place has the release file's versions, as mainbus pins would write them {changes[:5]}")

with tempfile.TemporaryDirectory(prefix="mainbus-pins-") as tmp:
    root = Path(tmp)
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, text=True,
                           check=True).stdout.split("\0")
    for f in filter(None, files):
        if (ROOT / f).is_file() and not (ROOT / f).is_symlink():
            (root / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / f, root / f)
    subprocess.run(["git", "-C", tmp, "init", "-q"], check=True)
    subprocess.run(["git", "-C", tmp, "add", "-A"], check=True)
    release = root / "releases" / f"{pins.newest(root)}.yaml"
    doc = yaml.safe_load(release.read_text())
    old = pinned_values(doc)
    release.write_text(yaml.safe_dump(bump(doc)))

    before = snapshot(root)
    found = pins.run(root, write=False)
    check(len(found) > 40 and snapshot(root) == before, f"--check names the places ({len(found)}) and changes nothing")
    check(pins.run(root) == found, "a run writes the places --check names")
    after = snapshot(root)
    # Without sha256:, which the grafana chart's image.sha leaves out.
    left = sorted(f"{f}: {key}" for f, data in after.items() for key, digest in old.items()
                  if digest.removeprefix("sha256:").encode() in data and f not in pins.VENDORED)
    check(not left, f"no digest of the old pins is left in a file Flux, Ansible or a build reads {left[:5]}")
    charts = [(f, value) for f, _, value in pins.charts(yaml.safe_load(release.read_text()))]
    check(len(charts) > 10 and all(value.encode() in after[f] for f, value in charts),
          f"every chart of the release file is written ({len(charts)})")
    helm = {f for f in after if f.endswith("helmrelease.yaml") and re.search(rb"\n +chart: ", after[f])}
    check(helm <= {f for f, _ in charts}, f"every HelmRelease with a chart version has its pin {helm - {f for f, _ in charts}}")
    # A HelmRepository says it of its URL, which is no version.
    announced = [f for f, data in before.items()
                 if b"ust match releases/" in data and not f.endswith("helmrepository.yaml")]
    check(announced and all(after[f] != before[f] for f in announced),
          f"every file that says it must match the release file is written "
          f"{[f for f in announced if after[f] == before[f]]}")
    forgejo = yaml.safe_load(release.read_text())["git"]["forgejo"]["image"]
    tag = pins.IMAGE_RE.fullmatch(forgejo)["tag"].removesuffix("-rootless")
    check(f"\n      tag: {tag}\n".encode() in after["platform/forgejo/helmrelease.yaml"],
          f"Forgejo's chart gets the tag without -rootless, which it adds itself ({tag})")
    check(pins.run(root) == [], "a second run changes nothing")

    place = root / "platform/longhorn/helmrelease.yaml"
    text = place.read_text()
    place.write_text(text.replace("chart: longhorn", "chrt: longhorn"))
    before = snapshot(root)
    said = refused(root)
    check("platform/longhorn/helmrelease.yaml: 0 places" in said and snapshot(root) == before,
          f"a place that is gone is refused, nothing written {said}")
    place.write_text(text)
    doc = yaml.safe_load(release.read_text())
    del doc["identity"]["authentik"]["image"]
    release.write_text(yaml.safe_dump(doc))
    said = refused(root)
    check("no identity.authentik.image" in said, f"a pin that is gone is refused {said}")

if failures:
    print(f"\n{len(failures)} check(s) failed")
    sys.exit(1)
print("\nmainbus pins: all checks passed")
