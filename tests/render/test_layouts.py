"""The Flux layouts (ADR-0040, layouts/README.md). Part of mainbus test (the
render suite); offline, with the pinned kubectl.

An environment applies the code's layouts/ through its Kustomization
platform: layouts/libvirt with the Component layouts/components/vms, or
layouts/hcloud. This test checks, in every layout file, that a Kustomization
on ./platform/ reads the source mainbus and one on
./clusters/${mainbus_environment}/secrets/<component> the environment's own,
flux-system, and that nothing else is there; and that the layouts build. What
each build renders is tests/render/snapshot.py's (its stored hashes).
"""

import re
import sys
from pathlib import Path

import yaml

from flux_build import KUBECTL, flux_kustomize

ROOT = Path(__file__).resolve().parents[2]
LAYOUTS = ROOT / "layouts"
SECRETS_PATH = re.compile(r"\./clusters/\$\{mainbus_environment\}/secrets/[a-z0-9-]+")
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def build(path, components=()):
    """{(kind, namespace, name): object} of a kustomize build, or None."""
    r = flux_kustomize(path, components, tree=LAYOUTS if Path(path).is_relative_to(LAYOUTS) else None)
    if r.returncode != 0:
        check(False, f"{Path(path).relative_to(ROOT)} builds ({r.stderr.strip()[-400:]})")
        return None
    out = {}
    for doc in yaml.safe_load_all(r.stdout):
        if doc:
            meta = doc.get("metadata") or {}
            out[(doc.get("kind"), meta.get("namespace"), meta.get("name"))] = doc
    return out


if not KUBECTL.is_file():
    check(False, f"kubectl not found at {KUBECTL}; run mainbus tools")
    sys.exit(1)

# Every layout file: which source each Kustomization reads.
wrong = []
files = sorted(f for f in LAYOUTS.rglob("*.yaml") if f.name != "kustomization.yaml")
for f in files:
    for doc in yaml.safe_load_all(f.read_text()):
        if not doc:
            continue
        spec = doc.get("spec") or {}
        path, ref = str(spec.get("path", "")), spec.get("sourceRef") or {}
        rel = str(f.relative_to(ROOT))
        if doc.get("kind") != "Kustomization" or doc.get("apiVersion") != "kustomize.toolkit.fluxcd.io/v1":
            wrong.append(f"{rel}: a {doc.get('kind')}, not a Flux Kustomization")
        elif path.startswith("./platform/"):
            if ref != {"kind": "GitRepository", "name": "mainbus"}:
                wrong.append(f"{rel}: {path} reads {ref}, not the code (GitRepository mainbus)")
        elif SECRETS_PATH.fullmatch(path):
            if ref != {"kind": "GitRepository", "name": "flux-system"}:
                wrong.append(f"{rel}: {path} reads {ref}, not the environment's repository (flux-system)")
        else:
            wrong.append(f"{rel}: path {path} is neither ./platform/<c> nor ./clusters/${{mainbus_environment}}/secrets/<c>")
check(len(files) > 40 and not wrong,
      f"every Kustomization of layouts/ reads the code (mainbus) on ./platform/ and the environment's repository"
      f" (flux-system) on its secrets, nothing else ({len(files)} files) {wrong or ''}")

# The layouts build alone too, and the Component only applied to one.
for d in ("layouts/base", "layouts/libvirt", "layouts/hcloud"):
    check(build(ROOT / d) is not None, f"{d} builds")
check(build(ROOT / "layouts/libvirt", ["../components/vms"]) is not None,
      "layouts/libvirt builds with ../components/vms appended, as kustomize-controller appends it")
check((yaml.safe_load((LAYOUTS / "components/vms/kustomization.yaml").read_text()) or {}).get("kind") == "Component",
      "layouts/components/vms is a kustomize Component")

if failures:
    print(f"\n{len(failures)} check(s) failed")
    sys.exit(1)
