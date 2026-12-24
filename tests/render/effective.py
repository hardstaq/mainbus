"""What Flux applies for an environment, built offline: the effective
manifests, substituted (ADR-0044). Used by snapshot.py (the effective hashes
of the samples, tests/render/effective.sha256) and scripts/sizing-diff.py
(the effective diff of an environment between two code refs).

Three levels, as Flux runs them (ADR-0040, layouts/README.md):

- clusters/<env>/*.yaml, which the sync Kustomization flux-system applies,
  substituted from the ConfigMap mainbus-environment (the FluxInstance's
  patch);
- the Kustomization platform of clusters/<env>/platform.yaml: the code's
  layout built with its components (flux_build.flux_kustomize), substituted
  as its postBuild says;
- every Kustomization of that layout on platform/: its path built with its
  components, substituted as its own postBuild says (substituteFrom
  mainbus-environment, then the inline substitute, which wins); a
  Kustomization without postBuild is applied as built.

Substitution is scripts/flux_subst.py's: strict, resource by resource on
kustomize's own YAML text, ${v:=default} given its default, a resource with
kustomize.toolkit.fluxcd.io/substitute: disabled left alone. Each build is
returned as flux_subst.canonical text (one JSON line per object, keys
sorted), so two code refs that make Flux apply the same objects give the
same text even where their raw builds differ (a literal replaced by a
variable whose default is that literal).
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from flux_build import CODE_ROOT, flux_kustomize, platform_doc  # noqa: E402

sys.path.insert(0, str(CODE_ROOT / "scripts"))
import flux_subst  # noqa: E402

ENV_CONFIGMAP = "mainbus-environment"


class EffectiveError(RuntimeError):
    """A build or a substitution that fails, as it would fail in Flux."""


def postbuild_values(spec, values):
    """The variables a Flux Kustomization substitutes with, or None when it
    does not substitute (no postBuild). values: the ConfigMap
    mainbus-environment's data; any other substituteFrom is refused here
    (MainBus has none)."""
    post = (spec or {}).get("postBuild")
    if not post:
        return None
    out = {}
    for ref in post.get("substituteFrom") or []:
        if ref.get("kind") == "ConfigMap" and ref.get("name") == ENV_CONFIGMAP:
            out.update(values)
        elif not ref.get("optional"):
            raise EffectiveError(f"substituteFrom {ref.get('kind')}/{ref.get('name')}: only the ConfigMap "
                                 f"{ENV_CONFIGMAP} is known offline")
    out.update({k: str(v) for k, v in (post.get("substitute") or {}).items()})
    return out


def _apply(text, spec, values, what):
    subst = postbuild_values(spec, values)
    try:
        if subst is None:
            return [d for d in yaml.safe_load_all(text) if d is not None]
        return flux_subst.substitute_docs(text, subst, strict=True)
    except (flux_subst.SubstError, yaml.YAMLError) as e:
        raise EffectiveError(f"{what}: {e}") from e


def effective(data_root, env, values, code_root=CODE_ROOT):
    """{name: canonical text} of everything Flux applies for env from code_root:
    'clusters/<env>', 'platform' and each Kustomization of the layout on
    platform/ by its name. values: the environment's ConfigMap data."""
    data_root, code_root = Path(data_root), Path(code_root)
    out = {}
    cdir = data_root / "clusters" / env
    sync = {"postBuild": {"substituteFrom": [{"kind": "ConfigMap", "name": ENV_CONFIGMAP}]}}
    if (cdir / "kustomization.yaml").is_file():
        r = flux_kustomize(cdir)
        if r.returncode != 0:
            raise EffectiveError(f"clusters/{env} does not build: {r.stderr.strip()}")
        sync_docs = _apply(r.stdout, sync, values, f"clusters/{env}")
    else:
        sync_docs = [d for f in sorted(cdir.glob("*.yaml"))
                     for d in _apply(f.read_text(), sync, values, f"clusters/{env}/{f.name}")]
    out[f"clusters/{env}"] = flux_subst.canonical(sync_docs)
    pdoc = next((d for d in sync_docs if d.get("kind") == "Kustomization"
                 and (d.get("metadata") or {}).get("name") == "platform"), None)
    if pdoc is None:
        if platform_doc(data_root, env) is not None:
            raise EffectiveError(f"clusters/{env}/platform.yaml: no Kustomization platform after substitution")
        return out
    pspec = pdoc.get("spec") or {}
    layout = code_root / str(pspec.get("path", "")).removeprefix("./")
    r = flux_kustomize(layout, list(pspec.get("components") or []), tree=code_root / "layouts")
    if r.returncode != 0:
        raise EffectiveError(f"the Kustomization platform ({pspec.get('path')}) does not build: {r.stderr.strip()}")
    children = _apply(r.stdout, pspec, values, "the Kustomization platform")
    out["platform"] = flux_subst.canonical(children)
    for ks in children:
        spec = ks.get("spec") or {} if isinstance(ks, dict) else {}
        path = str(spec.get("path", ""))
        if ks.get("kind") != "Kustomization" or not path.startswith("./platform/"):
            continue
        name = ks["metadata"]["name"]
        comps = list(spec.get("components") or [])
        r = flux_kustomize(code_root / path[2:], comps)
        if r.returncode != 0:
            raise EffectiveError(f"the Kustomization {name} ({path}) does not build: {r.stderr.strip()}")
        out[name] = flux_subst.canonical(_apply(r.stdout, spec, values, f"the Kustomization {name}"))
    return out


def configmap_values(path):
    """The data of a rendered mainbus-environment.yaml (tests/render/out)."""
    return flux_subst.configmap_data(Path(path).read_text())
