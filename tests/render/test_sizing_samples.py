"""The sizing section on the samples (ADR-0044), on what Flux applies.

Runs after validate.py in the render suite: it reads the samples' rendered
ConfigMaps and FluxInstances in tests/render/out.

1. The hcloud sample's own override (sizing.forgejo.forgejo.limits.memory):
   what Flux applies differs from the same sample without the section in
   exactly that one value of that one container.
2. No CPU limit anywhere without an override: not in the code, not in what
   Flux applies for either sample, not in the FluxInstance and kube-vip
   Ansible renders.
3. An override of limits.cpu on the hcloud sample (sizing.forgejo.forgejo):
   accepted with the CFS warning, no ConfigMap key, one FluxInstance patch,
   and down the three levels of Kustomizations (flux-system, platform, the
   layout's) it adds exactly that CPU limit to that container and changes
   nothing else.
4. A sizing.flux section read from environment.yml (a copy of the libvirt
   sample), through the inventory as mainbus up reads it: the FluxInstance
   renders (tests/render/sizing_flux.yml) with one patch of the controller's
   Deployment, which applied to upstream's gives exactly the section's
   values, and the judgement accepts it with the CFS warning.
5. A CPU limit on every Flux-applied workload of each sample, down the
   three levels: what Flux applies gains limits.cpu and nothing else (no
   container list reordered, no string reverted), and Forgejo's chart
   Deployment, run through its post-renderers in order, keeps login-source
   the last init container.

Builds with the pinned kubectl, as effective.py; never a cluster.
"""

import copy
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from effective import configmap_values, effective, postbuild_values  # noqa: E402
from flux_build import CODE_ROOT, KUBECTL, platform_doc  # noqa: E402

sys.path.insert(0, str(CODE_ROOT / "scripts"))
import flux_subst  # noqa: E402

_spec = importlib.util.spec_from_file_location("mainbus_sizing", CODE_ROOT / "ansible/filter_plugins/mainbus_sizing.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)

DATA = CODE_ROOT / "examples"
OUT = HERE / "out"
SAMPLES = {"libvirt-sample": (OUT, "libvirt"), "hcloud-sample": (OUT / "hcloud-sample", "hcloud")}
FAILED = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILED.append(msg)


def mainbus_env(env):
    f = DATA / "environments" / env / "inventory/environment.yml"
    return yaml.safe_load(f.read_text())["all"]["vars"]["mainbus_env"]


def objects(text):
    """{kind/namespace/name: object} of a canonical build."""
    out = {}
    for line in text.splitlines():
        if line.strip():
            o = json.loads(line)
            m = o.get("metadata") or {}
            out[f"{o.get('kind')}/{m.get('namespace') or '-'}/{m.get('name')}"] = o
    return out


def inner(v):
    """A JSON or YAML document inside a string, or None."""
    if not isinstance(v, str) or not ("\n" in v or v.strip()[:1] in ("{", "[")):
        return None
    for load in (json.loads, yaml.safe_load):
        try:
            doc = load(v)
        except (ValueError, yaml.YAMLError):
            continue
        if isinstance(doc, (dict, list)):
            return doc
    return None


def changes(a, b, path=()):
    """[(path, a, b)] where two values differ, strings holding JSON or YAML
    compared as what they hold."""
    if isinstance(a, dict) and isinstance(b, dict):
        return [c for k in sorted(set(a) | set(b), key=str) for c in changes(a.get(k), b.get(k), path + (k,))]
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [c for i, (x, y) in enumerate(zip(a, b)) for c in changes(x, y, path + (i,))]
    if a != b and inner(a) is not None and inner(b) is not None:
        return changes(inner(a), inner(b), path + ("<string>",))
    return [] if a == b else [(path, a, b)]


def cpu_limits(node, path=()):
    """Every limits.cpu in node, strings holding JSON or YAML walked too."""
    out = []
    if isinstance(node, dict):
        if isinstance(node.get("limits"), dict) and "cpu" in node["limits"]:
            out.append(path + ("limits", "cpu"))
        for k, v in node.items():
            out += cpu_limits(v, path + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            out += cpu_limits(v, path + (i,))
    elif inner(node) is not None:
        out += cpu_limits(inner(node), path + ("<string>",))
    return out


def build(code_root, rel, components, patches, tree):
    """A Flux Kustomization's path built as kustomize-controller builds it:
    its spec.components and spec.patches appended to the kustomization.yaml
    of a copy (tree: the directory copied around it)."""
    with tempfile.TemporaryDirectory() as tmp:
        copy_tree = Path(tmp) / tree
        shutil.copytree(Path(code_root) / tree, copy_tree)
        kfile = Path(tmp) / rel / "kustomization.yaml"
        kus = yaml.safe_load(kfile.read_text()) or {}
        kus["components"] = list(kus.get("components") or []) + list(components or [])
        kus["patches"] = list(kus.get("patches") or []) + list(patches or [])
        kfile.write_text(yaml.safe_dump(kus, sort_keys=False))
        r = subprocess.run([str(KUBECTL), "kustomize", str(kfile.parent)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{rel} does not build: {r.stderr.strip()}")
    return r.stdout


def apply_patches(obj, patches):
    """One object with kustomize patches applied, as kustomize-controller
    applies a Kustomization's spec.patches."""
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "o.yaml").write_text(yaml.safe_dump(obj))
        (Path(tmp) / "kustomization.yaml").write_text(yaml.safe_dump({"resources": ["o.yaml"],
                                                                      "patches": patches}))
        r = subprocess.run([str(KUBECTL), "kustomize", tmp], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr)
    return yaml.safe_load(r.stdout)


def substituted(text, spec, values):
    subst = postbuild_values(spec, values)
    if subst is None:
        return [d for d in yaml.safe_load_all(text) if d is not None]
    return flux_subst.substitute_docs(text, subst, strict=True)


# >>> 1. The hcloud sample's own override >>>
H = "hcloud-sample"
env_h = mainbus_env(H)
values_h = configmap_values(OUT / H / "mainbus-environment.yaml")
sizing_keys = {k: v for k, v in values_h.items() if k.startswith("sizing_")}
check(sizing_keys == {"sizing_forgejo_forgejo_limits_memory": "2Gi"},
      f"the hcloud sample's ConfigMap carries its one sizing override and nothing else of sizing ({sizing_keys})")
values_none = {k: v for k, v in values_h.items() if not k.startswith("sizing_")}
eff_h = effective(DATA, H, values_h)
eff_none = effective(DATA, H, values_none)
diffs = [(name, key, p, a, b) for name in sorted(set(eff_h) | set(eff_none))
         for key, (oa, ob) in sorted({k: (objects(eff_none.get(name, "")).get(k), objects(eff_h.get(name, "")).get(k))
                                      for k in set(objects(eff_none.get(name, ""))) | set(objects(eff_h.get(name, "")))
                                      }.items())
         for p, a, b in changes(oa, ob)]
check(diffs == [("forgejo", "HelmRelease/mainbus-forgejo/forgejo", ("spec", "values", "resources", "limits", "memory"),
                 "1536Mi", "2Gi")],
      f"its effective build differs from no section in exactly Forgejo's memory limit, 1536Mi to 2Gi ({diffs})")
judged = S.judgement(env_h, f"environments/{H}/inventory/environment.yml", env_h.get("stage", "prod"),
                     str(CODE_ROOT), "hcloud")
check(judged == {"problems": [], "warnings": []}, f"the preflight accepts it without a word ({judged})")
EFF = {H: eff_h}
# <<< 1. <<<

# >>> 2. No CPU limit without an override >>>
check(not S.cpu_limit_sites(str(CODE_ROOT)), "the code writes no CPU limit (ADR-0044)")
for env, (out, provider) in SAMPLES.items():
    e = mainbus_env(env)
    check(not any("cpu" in ((w.get("limits") or {})) for ws in (e.get("sizing") or {}).values() for w in ws.values()),
          f"{env}: its sizing section sets no CPU limit")
    values = configmap_values(out / "mainbus-environment.yaml")
    eff = EFF[env] = eff_h if env == H else effective(DATA, env, values)
    found = [f"{name} {key} {'.'.join(map(str, p))}" for name, text in sorted(eff.items())
             for key, o in sorted(objects(text).items()) for p in cpu_limits(o)]
    check(not found, f"{env}: nothing Flux applies has a CPU limit ({len(eff)} builds) {found or ''}")
    per, problems = S.kustomization_patches(e, str(CODE_ROOT), provider)
    check(per == {} and not problems and S.flux_instance_patches(e, str(CODE_ROOT), provider) == [],
          f"{env}: no CPU limit patch for any Kustomization, none for the FluxInstance")
    fi = yaml.safe_load((out / "flux-instance.yaml").read_text())
    fi_cpu = [p for p in (((fi.get("spec") or {}).get("kustomize") or {}).get("patches") or [])
              if "sizing" in str(p.get("patch")) or cpu_limits(inner(p.get("patch")) or {})]
    check(not fi_cpu, f"{env}: the rendered FluxInstance carries no CPU limit patch {fi_cpu or ''}")
    if (out / "kube-vip.yaml").exists():
        kv = yaml.safe_load((out / "kube-vip.yaml").read_text())
        check(not cpu_limits(kv), f"{env}: the kube-vip static pod has no CPU limit")
# <<< 2. <<<

# >>> 3. A CPU limit on the hcloud sample >>>
env_c = copy.deepcopy(env_h)
env_c["sizing"]["forgejo"]["forgejo"]["limits"]["cpu"] = "1"
judged = S.judgement(env_c, f"environments/{H}/inventory/environment.yml", env_c.get("stage", "prod"),
                     str(CODE_ROOT), "hcloud")
check(not judged["problems"] and len(judged["warnings"]) == 1 and "CFS" in judged["warnings"][0],
      f"limits.cpu 1 on Forgejo is accepted with one warning, about CFS throttling ({judged})")
low = copy.deepcopy(env_c)
low["sizing"]["forgejo"]["forgejo"]["limits"]["cpu"] = "100m"
check(any("forgejo.forgejo.limits.cpu" in p for p in S.judgement(
          low, f"environments/{H}/inventory/environment.yml", "lab", str(CODE_ROOT), "hcloud")["problems"]),
      "limits.cpu 100m, below Forgejo's CPU request of 200m, is refused")
check(S.flux_variables(env_c) == S.flux_variables(env_h), "a CPU limit is never a key of the ConfigMap")
fi = S.flux_instance_patches(env_c, str(CODE_ROOT), "hcloud")
check(len(fi) == 1 and fi[0]["target"] == {"group": "kustomize.toolkit.fluxcd.io", "kind": "Kustomization",
                                            "name": "flux-system"},
      "the FluxInstance gets one patch, of the sync Kustomization flux-system")
flux_system = apply_patches({"apiVersion": "kustomize.toolkit.fluxcd.io/v1", "kind": "Kustomization",
                             "metadata": {"name": "flux-system", "namespace": "flux-system"},
                             "spec": {"path": f"./clusters/{H}", "sourceRef": {"kind": "GitRepository",
                                                                               "name": "flux-system"}}}, fi)
# Level 1: flux-system applies clusters/<env>, its patches on the
# Kustomization platform, then substituted from the ConfigMap (the patches
# applied first, as kustomize-controller builds before postBuild).
SYNC = {"postBuild": {"substituteFrom": [{"kind": "ConfigMap", "name": "mainbus-environment"}]}}


def level1(env, values, flux_system_patches):
    """The Kustomization platform of clusters/<env>/platform.yaml as
    flux-system applies it: its patches, then substituted."""
    raw = platform_doc(DATA, env)
    return next(d for d in substituted(yaml.safe_dump(apply_patches(raw, flux_system_patches)), SYNC, values)
                if d.get("kind") == "Kustomization")


sync_text = (DATA / "clusters" / H / "platform.yaml").read_text()
sync = SYNC
pdoc = next(d for d in substituted(sync_text, sync, values_h) if d.get("kind") == "Kustomization")
pdoc_c = level1(H, values_h, flux_system["spec"].get("patches") or [])
check({k: v for k, v in pdoc_c["spec"].items() if k != "patches"} == pdoc["spec"] and pdoc_c["spec"].get("patches"),
      "the Kustomization platform gets spec.patches and nothing else")
# Level 2: platform builds the layout with those patches.
pspec = pdoc_c["spec"]
layout_rel = str(pspec["path"]).removeprefix("./")
children = substituted(build(CODE_ROOT, layout_rel, pspec.get("components"), [], "layouts"), pspec, values_h)
children_c = substituted(build(CODE_ROOT, layout_rel, pspec.get("components"), pspec["patches"], "layouts"),
                         pspec, values_h)
by_name = {(d["kind"], d["metadata"]["name"]): d for d in children}
patched = sorted(d["metadata"]["name"] for d in children_c
                 if d != by_name.get((d["kind"], d["metadata"]["name"])))
check(patched == ["forgejo"] and len(children_c) == len(children),
      f"of the layout's objects only the Kustomization forgejo changes ({patched})")
fks = next(d for d in children_c if d["kind"] == "Kustomization" and d["metadata"]["name"] == "forgejo")
check({k: v for k, v in fks["spec"].items() if k != "patches"} == by_name[("Kustomization", "forgejo")]["spec"],
      "... and only by spec.patches")
# Level 3: forgejo builds platform/forgejo with its patches.
fspec = fks["spec"]
built = substituted(build(CODE_ROOT, str(fspec["path"]).removeprefix("./"), fspec.get("components"),
                          fspec["patches"], "platform"), fspec, values_h)
got = flux_subst.canonical(built)
diffs = [(key, p, a, b) for key in sorted(set(objects(eff_h["forgejo"])) | set(objects(got)))
         for p, a, b in changes(objects(eff_h["forgejo"]).get(key), objects(got).get(key))]
check(diffs == [("HelmRelease/mainbus-forgejo/forgejo", ("spec", "values", "resources", "limits", "cpu"), None, "1")],
      f"what Flux applies gains exactly Forgejo's limits.cpu 1, beside its memory limit 2Gi ({diffs})")
# <<< 3. <<<

# >>> 4. sizing.flux from an environment.yml >>>
FLUX_SECTION = ("      sizing:\n        flux:\n          kustomize-controller:\n"
                "            requests: {cpu: 200m}\n            limits: {memory: 2Gi, cpu: \"2\"}\n")
with tempfile.TemporaryDirectory(prefix="mainbus-sizing-flux-") as tmp:
    data = Path(tmp) / "examples"
    shutil.copytree(DATA / "environments" / "libvirt-sample", data / "environments" / "libvirt-sample")
    shutil.copytree(DATA / "clusters" / "libvirt-sample", data / "clusters" / "libvirt-sample")
    efile = data / "environments/libvirt-sample/inventory/environment.yml"
    text = efile.read_text()
    check(text.count("\n    mainbus_env:\n") == 1 and "sizing" not in mainbus_env("libvirt-sample"),
          "fixture: the libvirt sample has mainbus_env and no sizing section")
    efile.write_text(text.replace("\n    mainbus_env:\n", "\n    mainbus_env:\n" + FLUX_SECTION, 1))
    check(yaml.safe_load(efile.read_text())["all"]["vars"]["mainbus_env"]["sizing"]
          == {"flux": {"kustomize-controller": {"requests": {"cpu": "200m"}, "limits": {"memory": "2Gi", "cpu": "2"}}}},
          "fixture: its copy carries the sizing.flux section")
    out_dir = Path(tmp) / "out"
    r = subprocess.run([str(Path(sys.executable).parent / "ansible-playbook"), "-i", "ansible/inventory",
                        "-i", str(efile.parent), "tests/render/sizing_flux.yml", "-e", f"render_out={out_dir}"],
                       cwd=CODE_ROOT, capture_output=True, text=True)
    check(r.returncode == 0, "the FluxInstance of an environment.yml with sizing.flux renders"
          + ("" if r.returncode == 0 else "\n" + (r.stdout + r.stderr)[-3000:]))
    if r.returncode == 0:
        fi = yaml.safe_load((out_dir / "flux-instance.yaml").read_text())
        fpatches = fi["spec"]["kustomize"]["patches"]
        check([p["target"] for p in fpatches[1:]] == [{"kind": "Deployment", "name": "kustomize-controller"}],
              f"it gets one more patch, of the Deployment kustomize-controller ({[p['target'] for p in fpatches]})")
        upstream = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "kustomize-controller"},
                    "spec": {"template": {"spec": {"containers": [{"name": "manager", "resources": {
                        "limits": {"cpu": "1000m", "memory": "1Gi"}, "requests": {"cpu": "100m", "memory": "64Mi"}}}]}}}}
        res = apply_patches(upstream, fpatches[1:])["spec"]["template"]["spec"]["containers"][0]["resources"]
        check(res == {"limits": {"cpu": "2", "memory": "2Gi"}, "requests": {"cpu": "200m", "memory": "64Mi"}},
              f"applied to upstream's Deployment it gives exactly the section's values, the rest upstream's ({res})")
        judged = json.loads((out_dir / "sizing-judgement.json").read_text())
        check(not judged["problems"] and len(judged["warnings"]) == 1 and "CFS" in judged["warnings"][0],
              f"the judgement accepts it with the CFS warning ({judged})")
# <<< 4. <<<

# >>> 5. A CPU limit on every workload >>>
REG = S.scan(str(CODE_ROOT))


def allowed(path, a, b):
    """A change a CPU limit may make: limits.cpu added (or a limits map of
    it alone), one more post-renderer or customizeComponents patch."""
    return (a is None and (path[-2:] == ("limits", "cpu") or (path[-1:] == ("limits",) and set(b) == {"cpu"}))) \
        or path[-2:] in (("spec", "postRenderers"), ("customizeComponents", "patches"))


for env, (out, provider) in SAMPLES.items():
    e = copy.deepcopy(mainbus_env(env))
    values = configmap_values(out / "mainbus-environment.yaml")
    # Every workload this sample's layout applies (kustomization_patches
    # names the others).
    e["sizing"] = {d: {w: {"limits": {"cpu": "64"}} for w in REG.workloads[d]} for d in REG.dirs()
                   if d not in S.ANSIBLE_DIRS}
    _, problems = S.kustomization_patches(e, str(CODE_ROOT), provider)
    for p in problems:
        d, w = p.split(".")[1:3]
        e["sizing"][d].pop(w, None)
    e["sizing"] = {d: ws for d, ws in e["sizing"].items() if ws}
    limited = sum(len(ws) for ws in e["sizing"].values())
    per, problems = S.kustomization_patches(e, str(CODE_ROOT), provider)
    check(not problems and limited > 50, f"{env}: {limited} workloads take a CPU limit ({problems})")
    fi = S.flux_instance_patches(e, str(CODE_ROOT), provider)
    fs = apply_patches({"apiVersion": "kustomize.toolkit.fluxcd.io/v1", "kind": "Kustomization",
                        "metadata": {"name": "flux-system", "namespace": "flux-system"},
                        "spec": {"path": f"./clusters/{env}", "sourceRef": {"kind": "GitRepository",
                                                                             "name": "flux-system"}}}, fi)
    pspec = level1(env, values, fs["spec"].get("patches") or [])["spec"]
    children = substituted(build(CODE_ROOT, str(pspec["path"]).removeprefix("./"), pspec.get("components"),
                                 pspec["patches"], "layouts"), pspec, values)
    bad, added, forgejo_hr = [], 0, None
    for ks in children:
        if ks.get("kind") != "Kustomization" or not ks["spec"].get("patches"):
            continue
        name, spec = ks["metadata"]["name"], ks["spec"]
        got = flux_subst.canonical(substituted(build(CODE_ROOT, str(spec["path"]).removeprefix("./"),
                                                     spec.get("components"), spec["patches"], "platform"),
                                               spec, values))
        before, after = objects(EFF[env][name]), objects(got)
        for key in sorted(set(before) | set(after)):
            for p, a, b in changes(before.get(key), after.get(key)):
                if allowed(p, a, b):
                    # One limit, or one more patch per workload of a list.
                    added += len(b) - len(a) if isinstance(a, list) else 1
                else:
                    bad.append((name, key, p, a, b))
        forgejo_hr = after.get("HelmRelease/mainbus-forgejo/forgejo", forgejo_hr)
    check(not bad and added == limited,
          f"{env}: what Flux applies gains a CPU limit for each of them ({added}) and nothing else, no list reordered, no string "
          f"reverted {bad[:5] or ''}")
    # helm-controller runs Forgejo's post-renderers in order on the chart's
    # Deployment: its init containers (chart 17.3.3), then login-source.
    chart = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "forgejo"},
             "spec": {"template": {"spec": {"initContainers": [{"name": n} for n in (
                 "init-directories", "init-app-ini", "configure-gitea")], "containers": [{"name": "forgejo"}]}}}}
    for pr in (forgejo_hr or {}).get("spec", {}).get("postRenderers", []):
        chart = apply_patches(chart, [x for x in pr["kustomize"]["patches"] if x["target"].get("kind") == "Deployment"])
    inits = chart["spec"]["template"]["spec"]["initContainers"]
    check([c["name"] for c in inits] == ["init-directories", "init-app-ini", "configure-gitea", "login-source"]
          and inits[-1]["resources"]["limits"].get("cpu") == "64",
          f"{env}: Forgejo's login-source stays the last init container, after configure-gitea, with its CPU limit "
          f"({[c['name'] for c in inits]})")
# <<< 5. <<<

print()
if FAILED:
    print(f"{len(FAILED)} failed")
    sys.exit(1)
print("all passed")
