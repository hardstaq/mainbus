#!/usr/bin/env python3
"""The release file's versions and digests, written where Flux, Ansible and
the builds read them.

    uv run python scripts/pins.py          mainbus pins: write them
    uv run python scripts/pins.py --check  mainbus pins --check: name each place that differs,
                                           change nothing, exit 1

A component's version is decided in one place, the newest file of releases/.
Flux reads the manifests as they are, so each needs the value in it. Three
rules find the places:

- an image written whole, <repository>:<tag>@sha256:<digest>, in any tracked
  file but documents: found by its repository, so a new place needs nothing
  here;
- the chart of each component with a platform_dir and a chart_version:
  its helmrelease.yaml, or its ocirepository.yaml;
- PLACES, for the ones written another way.

Not written, on purpose: the image digests of MainBus's own images
(mainbus image-check reports them), the vendored operator manifests
(platform/vms/operators, fetched whole from upstream), the versions the CI
runners' seccomp profile was made for (it has to be made again first), the
Rust image in the Dockerfile, whose digest the release file has not (the build
refuses one of another version), and ansible-core in pyproject.toml, which
moves with uv.lock.
mainbus test fails while any of them is behind.
"""

import re
import subprocess
import sys
from pathlib import Path

import yaml

import release as release_mod

ROOT = Path(__file__).resolve().parent.parent
IMAGE_RE = re.compile(r"(?P<repo>[a-z0-9][a-z0-9.-]*\.[a-z]+(?:/[a-z0-9._-]+)+):(?P<tag>[\w.-]+)@(?P<digest>sha256:[0-9a-f]{64})")
# Suffixes that make two images of one repository two different pins.
VARIANTS = ("-rootless",)
VENDORED = ("platform/vms/operators/cdi/cdi-operator.yaml", "platform/vms/operators/kubevirt/kubevirt-operator.yaml")
SAMPLES = "examples/environments/{}/inventory/environment.yml"

# (file, a pattern whose one group is the value, the release file's key, its
# part: value, tag, version (the tag without its variant), digest, sha (the
# digest without sha256:) or tag@digest of an image). Each matches once.
PLACES = [
    ("platform/authentik/helmrelease.yaml",
     r'repository: ghcr\.io/goauthentik/server\n +tag: "([^"]+)"', "identity.authentik.image", "tag"),
    ("platform/authentik/helmrelease.yaml",
     r'repository: ghcr\.io/goauthentik/server\n.*\n +digest: (\S+)', "identity.authentik.image", "digest"),
    # The tag because no chart of operator 1.30 carries the pinned version.
    ("platform/cnpg/helmrelease.yaml", r"\n    image:\n(?: {6}.*\n)*? +tag: (\S+)", "db.cloudnative_pg.image", "tag@digest"),
    # The chart adds the variant to the tag; the digest decides the image.
    ("platform/forgejo/helmrelease.yaml", r"\n    image:\n(?: {6}.*\n)*? +tag: (\S+)", "git.forgejo.image", "version"),
    ("platform/forgejo/helmrelease.yaml", r"\n    image:\n(?: {6}.*\n)*? +digest: (\S+)", "git.forgejo.image", "digest"),
    ("platform/monitoring-metrics/helmrelease.yaml",
     r"repository: grafana/grafana\n +tag: (\S+)", "monitoring.grafana.image", "tag"),
    ("platform/monitoring-metrics/helmrelease.yaml",
     r"repository: grafana/grafana\n.*\n +sha: (\S+)", "monitoring.grafana.image", "sha"),
    ("platform/headlamp/helmrelease.yaml",
     r"repository: headlamp-k8s/headlamp\n +tag: (\S+)", "cluster_ui.headlamp.image", "tag@digest"),
    ("platform/mail-relay/helmrelease.yaml",
     r"repository: docker\.io/boky/postfix\n +tag: (\S+)", "mail_relay.postfix.image", "tag@digest"),
    ("platform/vms/operators/cdi/kustomization.yaml", r"\n +newTag: (\S+)", "vms.cdi.image", "tag"),
    ("platform/vms/operators/cdi/kustomization.yaml", r"\n +digest: (\S+)", "vms.cdi.image", "digest"),
    ("platform/vms/operators/kubevirt/kustomization.yaml", r"\n +newTag: (\S+)", "vms.kubevirt.image", "tag"),
    ("platform/vms/operators/kubevirt/kustomization.yaml", r"\n +digest: (\S+)", "vms.kubevirt.image", "digest"),
    ("Dockerfile", r"\nARG RUST_VERSION=(\S+)", "toolchain.workstation.rust.version", "value"),
    ("Dockerfile", r"\nARG VERSION=(\S+)", "mainbus.version", "value"),
    *[(SAMPLES.format(s), r"\n +release: (\S+)", "release", "value")
      for s in ("aws-sample", "hcloud-sample", "libvirt-sample")],
]


class Wrong(Exception):
    """A place or a pin that is not as this script expects it."""


def newest(root=ROOT):
    names = [p.stem for p in (root / "releases").glob("v*.yaml")]
    if not names:
        raise Wrong("no file in releases/")
    return max(names, key=release_mod.sort_key)


def pin(doc, key):
    for k in key.split("."):
        doc = doc[k] if isinstance(doc, dict) and k in doc else None
    if not isinstance(doc, str | int | float):
        raise Wrong(f"the release file has no {key}")
    return str(doc)


def part(value, which):
    if which == "value":
        return value
    m = IMAGE_RE.fullmatch(value)
    if not m:
        raise Wrong(f"{value} is not <repository>:<tag>@sha256:<digest>")
    return {"tag": m["tag"], "version": m["tag"].removesuffix(variant(m["tag"])),
            "digest": m["digest"], "sha": m["digest"].removeprefix("sha256:"),
            "tag@digest": f"{m['tag']}@{m['digest']}"}[which]


def variant(tag):
    return next((v for v in VARIANTS if tag.endswith(v)), "")


def images(doc):
    """(repository, variant) to the whole image, of every image pinned whole."""
    found = {}

    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}".lstrip("."))
        elif isinstance(node, list):
            for v in node:
                walk(v, path)
        elif isinstance(node, str) and (m := IMAGE_RE.fullmatch(node)):
            k = (m["repo"], variant(m["tag"]))
            if found.setdefault(k, node) != node:
                raise Wrong(f"the release file pins {k[0]} twice, as {found[k]} and as {node} ({path})")
    walk(doc, "")
    return found


def charts(doc):
    """(file, pattern, value) of every chart of a component with a platform_dir."""
    out = []

    def walk(node):
        if not isinstance(node, dict):
            return
        if "platform_dir" in node and "chart_version" in node:
            base = f"platform/{node['platform_dir']}"
            if str(node["chart"]).startswith("oci://"):
                out.append((f"{base}/ocirepository.yaml", r"\n +tag: (\S+)", str(node["chart_version"])))
                out.append((f"{base}/ocirepository.yaml", r"\n +digest: (\S+)", f"sha256:{node['chart_digest']}"))
            else:
                out.append((f"{base}/helmrelease.yaml",
                            r"\n +chart: [\w-]+\n(?: +#.*\n)* +version: (\S+)", str(node["chart_version"])))
        for v in node.values():
            walk(v)
    walk(doc)
    return out


def tracked(root):
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "ansible", "bin", "cli", "Dockerfile", "examples",
                          "layouts", "platform", "rust", "scripts"], capture_output=True, text=True, check=True).stdout
    return [f for f in out.split("\0") if f and not f.endswith((".md", ".lock", ".sops.yaml")) and f not in VENDORED]


def run(root=ROOT, write=True):
    """The places that differ from the release file, as (file, line, present,
    pinned), changed when write is set."""
    doc = yaml.safe_load((root / "releases" / f"{newest(root)}.yaml").read_text())
    texts, changes = {}, []

    def text(f):
        if f not in texts:
            try:
                texts[f] = (root / f).read_text()
            except FileNotFoundError:
                raise Wrong(f"{f} is not there") from None
        return texts[f]

    def put(f, start, end, value):
        t = texts[f]
        if t[start:end] != value:
            changes.append((f, t.count("\n", 0, start) + 1, t[start:end], value))
            texts[f] = t[:start] + value + t[end:]

    pinned = images(doc)
    for f in tracked(root):
        path = root / f
        if path.is_symlink() or not path.is_file():
            continue
        try:
            t = text(f)
        except UnicodeDecodeError:
            continue
        # From the end, so an earlier match's position still holds.
        for m in reversed(list(IMAGE_RE.finditer(t))):
            value = pinned.get((m["repo"], variant(m["tag"])))
            if value:
                put(f, m.start(), m.end(), value)
    places = charts(doc) + [(f, rx, part(pin(doc, key), which)) for f, rx, key, which in PLACES]
    for f, rx, value in places:
        found = list(re.finditer(rx, text(f)))
        if len(found) != 1:
            raise Wrong(f"{f}: {len(found)} places match {rx!r}, not one: correct scripts/pins.py")
        put(f, *found[0].span(1), value)
    if write:
        for f in {c[0] for c in changes}:
            (root / f).write_text(texts[f])
    return sorted(changes)


def main(argv):
    if argv not in ([], ["--check"]):
        print("usage: pins.py [--check]", file=sys.stderr)
        return 2
    check = bool(argv)
    try:
        changes = run(write=not check)
    except Wrong as e:
        print(f"mainbus pins: {e}", file=sys.stderr)
        return 2
    for f, line, old, new in changes:
        print(f"{f}:{line}: {old} -> {new}")
    name = f"releases/{newest()}.yaml"
    if not changes:
        print(f"Every place has the versions of {name}.")
    elif check:
        print(f"{len(changes)} place(s) differ from {name}: mainbus pins writes them.")
    else:
        print(f"{len(changes)} place(s) written from {name}. Next: mainbus test-snapshot-update, and git diff.")
    return 1 if check and changes else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
