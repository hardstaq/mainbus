"""Snapshot of the rendered manifests. Part of mainbus test.

Builds every clusters/<env> of the data root (by default the samples,
examples/clusters/libvirt-sample and examples/clusters/hcloud-sample), every
directory under platform/ with a kustomization.yaml (nested ones included)
and every one under layouts/ (the Flux wiring an environment applies,
ADR-0040: what the samples' clusters/<env> builds is only its
platform.yaml, so the layouts are what Flux applies for them) with the
pinned kubectl, and compares the sha256 of each build with tests/render/snapshots.sha256. A
kustomize Component (db/backup) cannot build alone: it is built applied
to the kustomization in its parent directory; layouts/components/vms,
applied to layouts/libvirt as an environment's Kustomization platform
appends it. One a Flux Kustomization
selects with spec.components (platform/<x>/hcloud, ADR-0038) is built as
kustomize-controller builds it, appended to the parent's kustomization.yaml
(flux_build.py), so the hash is that of what Flux applies. Flux
variables (${var}) stay literal: kustomize does not substitute them. A change
in what a build renders fails here, so a change meant to keep behavior is
proved to keep it. A change meant to alter the manifests, or a kubectl bump
in releases/, regenerates the hashes with mainbus test-snapshot-update. Only
hashes are stored: the test says which directory changed; to see how,
build it on master and on the branch and diff the two.

The same builds also check that every network policy platform/ and layouts/
render (NetworkPolicy, ClusterNetworkPolicy, Calico's policy kinds) is named
mainbus-*, so that a policy on a cluster says whose it is; that none is made
outside git is validate.py's.

--data-root DIR builds DIR/clusters/<env> instead of the samples' (an
environment repository, scripts/mainbus_check.py); --env-only leaves
platform/ and layouts/ out. The
hashes are kept by their path in this checkout, one file for every data
root: a run compares, and with --update rewrites, only the directories it
builds, and keeps the others' lines. A data root outside this checkout (an
environment repository, scripts/mainbus_check.py) has no stored hashes: its
clusters/<env> are built and must render something, with --env-only and
without --update.

The effective builds (ADR-0044): for the samples only (no --data-root, no
--env-only), everything Flux applies for each sample, substituted with the
sample's rendered ConfigMap (tests/render/out/mainbus-environment.yaml and
out/hcloud-sample/, the render suite's), as tests/render/effective.py builds
it, is hashed into tests/render/effective.sha256, one line per Flux
Kustomization (<sample>/<name>). A raw hash changes when a literal becomes
a ${sizing_...:=<literal>} variable; the effective hash does not, so an
unchanged effective.sha256 is the proof that such a change keeps what Flux
applies. --update rewrites it too, from the renders in tests/render/out
(without them it keeps the stored lines and says so).

The pinned kubectl comes from mainbus tools (~/.cache/mainbus/bin/<release>); without it
this test fails, it never skips.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from effective import EffectiveError, configmap_values, effective
from flux_build import flux_kustomizations, flux_kustomize

ROOT = Path(__file__).resolve().parents[2]
HASHES = Path(__file__).parent / "snapshots.sha256"
EFFECTIVE = Path(__file__).parent / "effective.sha256"
RENDER_OUT = Path(__file__).parent / "out"
_cli = argparse.ArgumentParser(description="The rendered manifests' hashes.")
_cli.add_argument("--update", action="store_true", help="rewrite the hashes of what this run builds")
_cli.add_argument("--data-root", help="the environments' data root (default: examples/)")
_cli.add_argument("--env-only", action="store_true", help="build the data root's clusters/ only, not platform/ or layouts/")
ARGS = _cli.parse_args()
DATA_ROOT = Path(ARGS.data_root).resolve() if ARGS.data_root else ROOT / "examples"
CLUSTERS = DATA_ROOT / "clusters"
# The hashes are stored by path in this checkout: a data root elsewhere (an
# environment repository) has none here, so its builds are only built.
OUTSIDE = not CLUSTERS.is_relative_to(ROOT)
if OUTSIDE and (ARGS.update or not ARGS.env_only):
    sys.exit(f"{DATA_ROOT} is outside {ROOT}: its builds have no hashes in {HASHES.name}, so it is built with "
             "--env-only and never --update")
# The pinned tools of the newest release, which mainbus test exports as
# MAINBUS_BIN (scripts/tools-bin.sh, also when run by hand).
BIN = Path(os.environ.get("MAINBUS_BIN") or subprocess.run(
    [str(ROOT / "scripts/tools-bin.sh")], capture_output=True, text=True).stdout.strip() or "/nonexistent")
KUBECTL = BIN / "kubectl"
# The components a Flux Kustomization of some environment selects, by
# their directory: built the Flux way.
FLUX_SELECTED = {f"{path}/{c}" for env in sorted(p.name for p in CLUSTERS.iterdir() if p.is_dir())
                 for _, path, comps in flux_kustomizations(DATA_ROOT, env) for c in comps}
# Today there are 25; fewer than this means the search found nothing to compare.
MIN_DIRS = 1 if ARGS.env_only else 20
UPDATE = ARGS.update
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


if not os.access(KUBECTL, os.X_OK):
    check(False, f"kubectl not found at {KUBECTL}; run mainbus tools")
    sys.exit(1)

version = subprocess.run([str(KUBECTL), "version", "--client", "-o", "json"],
                         capture_output=True, text=True, check=True).stdout
git_version = json.loads(version)["clientVersion"]["gitVersion"]
header = f"# kubectl {git_version}\n"

clusters_rel = str(CLUSTERS if OUTSIDE else CLUSTERS.relative_to(ROOT))
dirs = sorted(str(p if OUTSIDE else p.relative_to(ROOT)) for p in CLUSTERS.iterdir() if p.is_dir()) \
    + ([] if ARGS.env_only else sorted(
    str(p.parent.relative_to(ROOT)) for top in ("platform", "layouts") for p in (ROOT / top).rglob("kustomization.yaml")))


def in_scope(d):
    """Whether this run builds the stored directory d: its data root's
    clusters/<env>, and platform/ and layouts/ unless --env-only."""
    return d.startswith(clusters_rel + "/") and "/" not in d.removeprefix(clusters_rel + "/") \
        or not ARGS.env_only and d.startswith(("platform/", "layouts/"))


check(len(dirs) >= MIN_DIRS, f"at least {MIN_DIRS} directories to build ({len(dirs)} found)")



def kustomize(d):
    path = ROOT / d
    kind = yaml.safe_load((path / "kustomization.yaml").read_text()).get("kind")
    if kind != "Component":
        return subprocess.run([str(KUBECTL), "kustomize", str(path)], capture_output=True, text=True)
    # The layouts' Component (the VM component), as a libvirt
    # environment's Kustomization platform applies it.
    if path.parent == ROOT / "layouts/components":
        return flux_kustomize(ROOT / "layouts/libvirt", [f"../components/{path.name}"], tree=ROOT / "layouts")
    # A component its parent already uses (db/backup since ADR-0031)
    # is built as the parent is.
    parent_k = yaml.safe_load((path.parent / "kustomization.yaml").read_text()) or {}
    if path.name in (parent_k.get("components") or []):
        return subprocess.run([str(KUBECTL), "kustomize", str(path.parent)], capture_output=True, text=True)
    if d in FLUX_SELECTED:
        return flux_kustomize(path.parent, [path.name])
    with tempfile.TemporaryDirectory() as tmp:
        parent = os.path.relpath(path.parent, tmp)
        (Path(tmp) / "kustomization.yaml").write_text(
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
            f"resources:\n  - {parent}\ncomponents:\n  - {parent}/{path.name}\n")
        return subprocess.run([str(KUBECTL), "kustomize", "--load-restrictor", "LoadRestrictionsNone", tmp],
                              capture_output=True, text=True)


# Every network policy MainBus ships is its own by name: the Kubernetes
# NetworkPolicy, the ClusterNetworkPolicy and
# AdminNetworkPolicy kinds of policy.networking.k8s.io, and Calico's own
# policy kinds, whatever their group. Calico's Tiers are not policies, and
# their names are Calico's (platform/customer-namespaces/tiers). Policies a
# chart or Flux itself renders on the cluster (Longhorn's, Flux's
# allow-egress) are upstream's and never in these builds.
POLICY_KINDS = {"NetworkPolicy", "ClusterNetworkPolicy", "AdminNetworkPolicy", "BaselineAdminNetworkPolicy",
                "GlobalNetworkPolicy", "StagedNetworkPolicy", "StagedGlobalNetworkPolicy",
                "StagedKubernetesNetworkPolicy"}
policies = {}


def policy_names(text):
    """The (kind, namespace/name) of each policy object a build renders."""
    return [(doc["kind"], f"{(doc.get('metadata') or {}).get('namespace') or '(cluster)'}/"
                          f"{(doc.get('metadata') or {}).get('name')}")
            for doc in yaml.safe_load_all(text) if isinstance(doc, dict) and doc.get("kind") in POLICY_KINDS]


stored = {}
if HASHES.is_file():
    for line in HASHES.read_text().splitlines():
        if line and not line.startswith("#"):
            digest, d = line.split(maxsplit=1)
            stored[d] = digest

computed = {}
for d in dirs:
    build = kustomize(d)
    if build.returncode != 0:
        check(False, f"{d} builds ({build.stderr.strip()})")
        continue
    check(build.stdout.strip() != "", f"{d} renders something")
    if d.startswith(("platform/", "layouts/")):
        policies[d] = policy_names(build.stdout)
    computed[d] = hashlib.sha256(build.stdout.encode()).hexdigest()

if not ARGS.env_only:
    _all = sorted({p for found in policies.values() for p in found})
    _bad = sorted(f"{d}: {k} {n}" for d, found in policies.items() for k, n in found
                  if not n.split("/", 1)[1].startswith("mainbus-"))
    # Today there are 10 (8 NetworkPolicies, 2 ClusterNetworkPolicies):
    # none found means the search is broken, not that all is well.
    check(len(_all) >= 10 and not _bad,
          f"every network policy platform/ and layouts/ render is named mainbus-* ({len(_all)} found)"
          + (f"; not: {'; '.join(_bad)}" if _bad else ""))

if UPDATE:
    kept = {d: h for d, h in stored.items() if not in_scope(d)}
    HASHES.write_text(header + "".join(f"{h}  {d}\n" for d, h in sorted({**kept, **computed}.items())))
    print(f"wrote {HASHES.relative_to(ROOT)} ({len(computed)} directories, {len(kept)} of other data roots kept)")
else:
    stored_version = HASHES.read_text().splitlines()[0] if HASHES.is_file() else ""
    check(stored_version == header.strip(),
          f"hashes made with this kubectl ({header.strip()[2:]}; stored: {stored_version[2:] or 'none'})")
    for d, h in computed.items():
        if OUTSIDE:
            print(f"ok   {d} built (sha256 {h[:12]}; an environment repository's builds have no stored hash)")
            continue
        check(stored.get(d) == h, f"{d} renders as its stored hash"
              + ("" if d in stored else " (missing: mainbus test-snapshot-update)"))
    stale = sorted(d for d in set(stored) - set(computed) if in_scope(d))
    check(not stale, "no stored hash without a directory" + (f" ({', '.join(stale)})" if stale else ""))


def sample_configmap(env):
    """The rendered ConfigMap of a sample: out/mainbus-environment.yaml for
    the libvirt sample render.yml renders there, out/<env>/ for the other."""
    for p in (RENDER_OUT / "mainbus-environment.yaml", RENDER_OUT / env / "mainbus-environment.yaml"):
        if p.is_file() and configmap_values(p).get("mainbus_environment") == env:
            return p
    return None


# >>> Effective builds (ADR-0044) >>>
if not ARGS.env_only and not ARGS.data_root:
    samples = sorted(p.name for p in CLUSTERS.iterdir() if p.is_dir())
    cms = {env: sample_configmap(env) for env in samples}
    eff_stored = {}
    if EFFECTIVE.is_file():
        for line in EFFECTIVE.read_text().splitlines():
            if line and not line.startswith("#"):
                digest, d = line.split(maxsplit=1)
                eff_stored[d] = digest
    eff = {}
    missing_render = [env for env, cm in cms.items() if cm is None]
    if missing_render and UPDATE:
        print(f"skip the effective builds: no render of {', '.join(missing_render)} in {RENDER_OUT.relative_to(ROOT)} "
              f"(mainbus test --suite render renders them); {EFFECTIVE.name} is kept as it is")
    else:
        check(not missing_render, "every sample is rendered for its effective build"
              + (f" (missing: {', '.join(missing_render)}; mainbus test --suite render)" if missing_render else ""))
        for env, cm in sorted(cms.items()):
            if cm is None:
                continue
            try:
                builds = effective(DATA_ROOT, env, configmap_values(cm))
            except EffectiveError as e:
                check(False, f"{env}: what Flux applies builds and substitutes strictly ({e})")
                continue
            for name, text in builds.items():
                eff[f"{env}/{name}"] = hashlib.sha256(text.encode()).hexdigest()
        if UPDATE and not failures:
            EFFECTIVE.write_text(header + "".join(f"{h}  {d}\n" for d, h in sorted(eff.items())))
            print(f"wrote {EFFECTIVE.relative_to(ROOT)} ({len(eff)} effective builds)")
        elif not UPDATE:
            eff_version = EFFECTIVE.read_text().splitlines()[0] if EFFECTIVE.is_file() else ""
            check(eff_version == header.strip(), f"effective hashes made with this kubectl ({header.strip()[2:]}; "
                                                 f"stored: {eff_version[2:] or 'none'})")
            changed = sorted(d for d in eff if eff_stored.get(d) != eff[d])
            gone = sorted(set(eff_stored) - set(eff))
            check(eff and not changed and not gone,
                  f"what Flux applies for the samples renders as {EFFECTIVE.name} ({len(eff)} Kustomizations)"
                  + (f"; changed: {', '.join(changed)}" if changed else "")
                  + (f"; stored without a build: {', '.join(gone)}" if gone else "")
                  + ("; mainbus test-snapshot-update re-pins it, and a change meant to keep behaviour must leave "
                     "it unchanged" if changed or gone else ""))
# <<< Effective builds <<<

sys.exit(1 if failures else 0)
