"""kubectl kustomize of a Flux Kustomization's path, as kustomize-controller
builds it, and the Flux Kustomizations an environment runs. Used by
validate.py, snapshot.py and test_layouts.py.

A Flux Kustomization's spec.components are appended to the components of
the kustomization.yaml in its spec.path, as paths relative to that
directory (Flux 2.9, https://fluxcd.io/flux/components/kustomize/kustomizations/#components;
fluxcd/pkg kustomize/kustomize_generator.go GenerateManifest:
`kus.Components = append(kus.Components, component)`), and the directory is
then built. So the directory is copied and built with the components
appended, never with a wrapper around it. The copy is of the directory
itself, or of a tree around it when its kustomization.yaml refers outside it
(layouts/libvirt names ../base and ../components/vms: the whole layouts/ is
copied). A directory that refers outside that tree fails this build loudly.

An environment has two sources (ADR-0040): clusters/<env>/ holds only
platform.yaml, the GitRepository mainbus (the code) and the Kustomization
platform, which applies one of the code's layouts/ (layouts/README.md).
Without platform.yaml (which validate.py refuses) cluster_files falls back
to clusters/<env>/*.yaml as they are.

The pinned kubectl comes from mainbus tools (~/.cache/mainbus/bin/<release>, or
MAINBUS_BIN).
"""

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml

CODE_ROOT = Path(__file__).resolve().parents[2]
# The pinned tools of the newest release, which mainbus test exports as
# MAINBUS_BIN (scripts/tools-bin.sh, also when run by hand).
BIN = Path(os.environ.get("MAINBUS_BIN") or subprocess.run(
    [str(CODE_ROOT / "scripts/tools-bin.sh")], capture_output=True, text=True).stdout.strip() or "/nonexistent")
KUBECTL = BIN / "kubectl"


def flux_kustomize(path, components=(), tree=None):
    """The build of path with components appended, as a CompletedProcess.
    tree: the directory to copy around path when path's kustomization.yaml
    refers outside it (default path itself)."""
    path = Path(path)
    if not components:
        return subprocess.run([str(KUBECTL), "kustomize", str(path)], capture_output=True, text=True)
    tree = Path(tree) if tree else path
    with tempfile.TemporaryDirectory() as tmp:
        copy_tree = Path(tmp) / tree.name
        shutil.copytree(tree, copy_tree)
        copy = copy_tree / path.relative_to(tree)
        kfile = copy / "kustomization.yaml"
        kus = yaml.safe_load(kfile.read_text()) or {}
        kus["components"] = list(kus.get("components") or []) + list(components)
        kfile.write_text(yaml.safe_dump(kus, sort_keys=False))
        return subprocess.run([str(KUBECTL), "kustomize", str(copy)], capture_output=True, text=True)


def platform_doc(data_root, env):
    """The Kustomization platform of data_root/clusters/<env>/platform.yaml,
    or None where there is no platform.yaml."""
    f = Path(data_root) / "clusters" / env / "platform.yaml"
    if not f.is_file():
        return None
    for doc in yaml.safe_load_all(f.read_text()):
        if isinstance(doc, dict) and doc.get("kind") == "Kustomization" \
                and (doc.get("metadata") or {}).get("name") == "platform":
            return doc
    return None


def _kustomize_files(directory, extra_components=()):
    """Every resource file a kustomization directory of local files builds
    from, in order: its resources (files, and directories built the same
    way), then its components' and extra_components' (paths relative to
    directory). Enough for layouts/, which holds nothing else."""
    directory = Path(directory)
    kus = yaml.safe_load((directory / "kustomization.yaml").read_text()) or {}
    out = []
    for entry in list(kus.get("resources") or []):
        p = (directory / entry).resolve()
        out += _kustomize_files(p) if p.is_dir() else [p]
    for entry in list(kus.get("components") or []) + list(extra_components):
        out += _kustomize_files((directory / entry).resolve())
    return out


def layout_files(data_root, env, code_root=CODE_ROOT):
    """The files of the code's layout an environment applies (its
    Kustomization platform's path, components appended), or [] without
    platform.yaml."""
    doc = platform_doc(data_root, env)
    if doc is None:
        return []
    spec = doc.get("spec") or {}
    path = Path(code_root) / str(spec.get("path", "")).removeprefix("./")
    return _kustomize_files(path, spec.get("components") or [])


def cluster_files(data_root, env, code_root=CODE_ROOT):
    """The files holding the Flux Kustomizations an environment runs: its
    layout's, or clusters/<env>/*.yaml without platform.yaml."""
    return layout_files(data_root, env, code_root) or sorted((Path(data_root) / "clusters" / env).glob("*.yaml"))


def flux_kustomizations(data_root, env, code_root=CODE_ROOT, values=None):
    """Every Flux Kustomization an environment runs on a platform/ path:
    (name, path relative to the code checkout, components). The data root is
    an environment repository (examples/ for mainbus test); platform/ is always
    the code's. values: the environment's Flux variables, substituted in the
    components as the Kustomization platform substitutes them before
    kustomize-controller reads them (components: [${alerting_receiver}],
    https://docs.hardstaq.com/mainbus/alerts.html#receivers); without values a ${var} stays literal."""
    def sub(c):
        return re.sub(r"(?<!\$)\$\{([_A-Za-z][_A-Za-z0-9]*)\}",
                      lambda m: str(values.get(m.group(1), m.group(0))), str(c)) if values else c

    out = []
    for fk in cluster_files(data_root, env, code_root):
        for doc in yaml.safe_load_all(Path(fk).read_text()):
            spec = (doc or {}).get("spec") or {} if isinstance(doc, dict) else {}
            path = str(spec.get("path", ""))
            if doc and doc.get("kind") == "Kustomization" and path.startswith("./platform/"):
                out.append((doc["metadata"]["name"], path[2:], [sub(c) for c in spec.get("components") or []]))
    return out
