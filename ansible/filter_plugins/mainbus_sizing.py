"""Sizing per environment (ADR-0044; platform/sizing.md): the registry of every
sizable value, scanned from the code, and the judgement, the Flux variables
and the patches of environment.yml's optional sizing section. Read by
ansible/inventory/group_vars/all.yml (mainbus_sizing_*), by the templates of
kube-vip and the FluxInstance, by tests/render/validate.py and by
scripts/mainbus_check.py; found through ansible.cfg's filter_plugins.

The code holds the defaults. Every CPU request, memory request and memory
limit MainBus sets is written where it applies as a Flux variable with
today's value as its default:

    cpu: ${sizing_<dir>_<workload>_<requests|limits>_<cpu|memory>:=<default>}

<dir> is the top-level directory under platform/ of the file that holds it
(kube-vip and flux for the two Ansible templates); <workload> is the
container's name, or <workload>-<container> where the container's name is
not unique in <dir>; '-' becomes '_'. The registry is every such variable,
found by scan() in platform/**/*.yaml and the two templates, with its
default; nothing is written by hand. Without a ConfigMap key Flux
substitutes the default, so what Flux applies does not change.

An environment holds only what differs, under mainbus_env.sizing:

    sizing:
      forgejo:                # <dir>
        forgejo:              # <workload>, '-' as in the container's name
          requests: {cpu: 300m, memory: 512Mi}
          limits: {memory: 2Gi, cpu: "2"}

requests.cpu, requests.memory and limits.memory exist where the code has
their variable. flux_variables() flattens them into ConfigMap keys
(sizing.forgejo.login-source.limits.memory is
sizing_forgejo_login_source_limits_memory), for every Flux-applied <dir>;
kube-vip and flux are rendered by Ansible and read the section directly
(value(), cpu_limit(), flux_instance_patches()).

limits.cpu: the code sets no CPU limit anywhere, but
an environment may set one, with a warning about CFS throttling, never
below the CPU request. A ${v:=d} cannot add a field the manifest has not, so
a CPU limit is a patch, rendered only when an environment sets one:
flux_instance_patches() adds to the FluxInstance a patch of the sync
Kustomization flux-system that gives it spec.patches; those patch the
Kustomization platform (clusters/<env>/platform.yaml) with spec.patches;
those patch each Kustomization of the layout that applies such a workload
with spec.patches; and those add limits.cpu to the container. Without a CPU
limit in the section nothing is rendered, so the FluxInstance is as before;
with one removed, mainbus up renders the FluxInstance without it and every
level drops its patch. How the innermost patch reaches the container
depends on where the variable sits (place_cpu_limit()).

The patches are built at mainbus up from this checkout, and Flux applies
them to whatever code.ref holds later. So they carry no copy of the code's
shape that could go stale without a word: a container keeps its place in
its list (a strategic merge patch moves the element it patches to the
front, so test ops before it check the list up to that container, read
from the Kustomization's own build, and a JSON patch after it moves the
container back); a chart value is a merge patch, which adds limits.cpu
beside what is there; a list index or a string replaced whole is preceded
by a test op of what the patch was built from. Where the code changed
since, the test fails and the Kustomization stops with that error until
mainbus up renders the patches again, instead of reordering, dropping or
reverting anything.
The innermost patches are escaped for the two substitutions they pass
before they are applied (flux-system's and platform's postBuild), so they
reach the component's build as written.

judgement() is what mainbus up's preflight, mainbus start, mainbus check
refuse and warn about; the module's command line writes and checks the
generated platform/sizing.md and platform/sizing-defaults.yml:

    python3 ansible/filter_plugins/mainbus_sizing.py [--write | --check] [--code DIR]
"""

from __future__ import annotations

import argparse
import copy
import difflib
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

# A sizing variable as the code writes it: the name and its default. A
# default holds no $, { or } (validate.py checks it is a plain quantity).
SIZING_REF = re.compile(r"\$\{(sizing_[a-z0-9_]+):=([^${}\s]*)\}")
# Any ${sizing_...} at all, to find one written without its default.
SIZING_ANY = re.compile(r"\$\{(sizing_[A-Za-z0-9_]*)")
SUFFIX = re.compile(r"^(?P<workload>[a-z0-9_]+)_(?P<section>requests|limits)_(?P<resource>cpu|memory)$")
# What the code has a variable for, and what only an environment may add.
VARIABLE_FIELDS = (("requests", "cpu"), ("requests", "memory"), ("limits", "memory"))
FIELDS = VARIABLE_FIELDS + (("limits", "cpu"),)
# Rendered by Ansible, not applied by Flux: no ConfigMap key.
TEMPLATES = {"ansible/roles/rke2_server/templates/kube-vip.yaml.j2": "kube-vip",
             "ansible/roles/flux/templates/flux-instance.yaml.j2": "flux"}
ANSIBLE_DIRS = frozenset(TEMPLATES.values())
# The platform database's memory is db.memory_mib (request equals limit,
# shared_buffers and effective_cache_size derive from it; ADR-0044, 6).
DB_MEMORY = ("db", "postgres")
DOC = "platform/sizing.md"
DEFAULTS_DOC = "platform/sizing-defaults.yml"
# The Flux controllers the FluxInstance runs: their container is manager.
FLUX_CONTAINER = "manager"
# The CPU limit a directory's workloads have though the code sets none:
# upstream's manifests of the Flux controllers (Flux v2.10.1, install.yaml)
# set 1000m, and flux_instance_patches() patches only what the section sets,
# so a CPU request above it needs a limits.cpu of its own.
UPSTREAM_CPU_LIMITS = {"flux": "1000m"}
NATIVE_GROUPS = {"Deployment": "apps/v1", "StatefulSet": "apps/v1", "DaemonSet": "apps/v1", "ReplicaSet": "apps/v1",
                 "Job": "batch/v1", "CronJob": "batch/v1", "Pod": "v1"}
CONTAINER_LISTS = ("containers", "initContainers")
FLUX_GROUP = "kustomize.toolkit.fluxcd.io"
# The substitutions an innermost CPU limit patch passes before the
# component's build applies it: flux-system's postBuild (the FluxInstance's
# patch) on the Kustomization platform, platform's on the layout's
# Kustomizations (clusters/<env>/platform.yaml). Each turns $$ into $.
OUTER_SUBSTITUTIONS = 2
CPU = re.compile(r"^(?:[1-9][0-9]*m|[0-9]+(?:\.[0-9]{1,3})?)$")
MEMORY = re.compile(r"^[1-9][0-9]*(?:Mi|Gi)$")
# Quantities of a default (Kubernetes' suffixes), in millicores and MiB.
_MEM_UNITS = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024, "Ti": 1024 ** 2, "k": 1000 / 1048576, "M": 1e6 / 1048576,
              "G": 1e9 / 1048576, "T": 1e12 / 1048576, "": 1 / 1048576}


class _Loader(yaml.SafeLoader):
    """YAML with application tags (authentik's blueprints: !KeyOf, !Env)
    read as their plain value."""


_Loader.add_multi_constructor("!", lambda loader, suffix, node: (
    loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
    else loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode)
    else loader.construct_mapping(node, deep=True)))


def load_all(text):
    """The documents of a manifest file, tags or not."""
    return list(yaml.load_all(text, Loader=_Loader))


def cpu_milli(value):
    """A CPU quantity in millicores, or None."""
    s = str(value).strip()
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(m?)", s)
    if not m:
        return None
    return float(m.group(1)) * (1 if m.group(2) else 1000)


def memory_mib(value):
    """A memory quantity in MiB, or None."""
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|k|M|G|T|)", str(value).strip())
    return float(m.group(1)) * _MEM_UNITS[m.group(2)] if m else None


def quantity(resource, value):
    return cpu_milli(value) if resource == "cpu" else memory_mib(value)


def var_name(d, workload, section, resource):
    """The Flux variable (and ConfigMap key) of one value."""
    return f"sizing_{d}_{workload}_{section}_{resource}".replace("-", "_")


# >>> The registry >>>
class Registry:
    """The sizable values of a code checkout.

    keys: {var: {"dir", "workload", "section", "resource", "default",
    "places": [(file, line, comment)]}}; workloads: {dir: {workload:
    {(section, resource): var}}}; errors: what the scan found wrong (a
    variable without its default, one whose name does not start with its
    file's directory, two defaults for one variable), for validate.py.
    """

    def __init__(self, code_dir):
        self.code_dir = Path(code_dir)
        self.keys, self.workloads, self.errors = {}, {}, []

    def dirs(self):
        return sorted(self.workloads)

    def var(self, d, workload, section, resource):
        return self.workloads.get(d, {}).get(workload, {}).get((section, resource))

    def default(self, d, workload, section, resource):
        v = self.var(d, workload, section, resource)
        return self.keys[v]["default"] if v else None

    def table(self):
        """{dir: {workload: {section: {resource: default}}}}: the
        machine-readable registry (platform/sizing-defaults.yml)."""
        out = {}
        for d in self.dirs():
            for w in sorted(self.workloads[d]):
                for (s, r), v in sorted(self.workloads[d][w].items()):
                    out.setdefault(d, {}).setdefault(w, {}).setdefault(s, {})[r] = self.keys[v]["default"]
        return out


def _sources(code_dir):
    code_dir = Path(code_dir)
    for f in sorted((code_dir / "platform").rglob("*")):
        if f.is_file() and f.suffix in (".yaml", ".yml"):
            yield f, f.relative_to(code_dir).parts[1]
    for rel, d in TEMPLATES.items():
        if (code_dir / rel).is_file():
            yield code_dir / rel, d


def _is_comment(line):
    t = line.strip()
    return ((t.startswith("#") or t.startswith("{#")) and "${sizing_" not in t
            and not t.lstrip("{#").strip().startswith(("yamllint ", ">>> ", "<<< ")))


def _comment_above(lines, i):
    """The comment block nearest above line i (0-based), within 12 lines,
    as one line of text (at most 200 characters): the justification
    platform/sizing.md shows. Only a comment on the value's own block or one of
    its YAML ancestors counts: lines that hold sizing variables, the
    resources block's own keys, JSON string lines and Jinja tags are
    skipped, a less indented key is an ancestor, and the scalar keys of the
    same list item before it (resourceType: ..., type: ...) are passed. Any
    other line is a sibling's, and ends the search with no comment, so a
    comment about something else further up is never taken."""
    def indent(k):
        return len(lines[k]) - len(lines[k].lstrip())

    def transparent(t):
        return "${sizing_" in t or t.startswith(
            ("resources:", "requests:", "limits:", "cpu:", "memory:", "{", "}", '"', "{%", "# yamllint "))

    def scalar(t):
        key, sep, val = t.partition(":")
        return bool(sep) and " " not in key and val.strip() not in ("", "|", "|-", ">", ">-")

    level = indent(i)
    j = i - 1
    while j > max(-1, i - 13):
        t = lines[j].strip()
        if not t or (not _is_comment(lines[j]) and transparent(t)):
            level = min(level, indent(j)) if t and not t.startswith(("{", "}", '"', "{%", "#")) else level
            j -= 1
            continue
        if not _is_comment(lines[j]):
            if indent(j) < level:
                level = indent(j) + (2 if t.startswith("- ") else 0)
                j -= 1
                continue
            # Scalar keys of the same list item, up to its "- " line.
            k = j
            while k > 0 and lines[k].strip() and indent(k) == level and scalar(lines[k].strip()):
                k -= 1
            if k < j and lines[k].strip().startswith("- ") and indent(k) == level - 2:
                j = k
                continue
            return ""
        if _is_comment(lines[j]):
            top = j
            # Up to the paragraph's start: an empty comment line, or the
            # line a Jinja comment opens on.
            while top > 0 and _is_comment(lines[top - 1]) and lines[top - 1].strip() not in ("#", "{#") \
                    and "{#" not in lines[top]:
                top -= 1
            text = " ".join(lines[k].strip().lstrip("{").lstrip("#").rstrip("}").rstrip("#").strip()
                            for k in range(top, j + 1))
            text = " ".join(text.split())
            return text if len(text) <= 200 else text[:197].rsplit(" ", 1)[0] + "..."
    return ""


@functools.lru_cache(maxsize=8)
def scan(code_dir):
    """The Registry of a code checkout."""
    reg = Registry(code_dir)
    for f, d in _sources(code_dir):
        text = f.read_text(errors="replace")
        if "${sizing_" not in text:
            continue
        rel = str(f.relative_to(reg.code_dir))
        lines = text.splitlines()
        for m in SIZING_ANY.finditer(text):
            if not SIZING_REF.match(text, m.start()):
                reg.errors.append(f"{rel}:{text.count(chr(10), 0, m.start()) + 1}: ${{{m.group(1)}...}} is not "
                                  "${sizing_<dir>_<workload>_<requests|limits>_<cpu|memory>:=<default>}")
        for m in SIZING_REF.finditer(text):
            var, default = m.group(1), m.group(2)
            line = text.count("\n", 0, m.start()) + 1
            prefix = f"sizing_{d.replace('-', '_')}_"
            parts = SUFFIX.match(var[len(prefix):]) if var.startswith(prefix) else None
            if not parts:
                reg.errors.append(f"{rel}:{line}: {var} is not sizing_{d.replace('-', '_')}_<workload>_"
                                  "<requests|limits>_<cpu|memory> (its file is under platform/" + d + ")")
                continue
            w = parts.group("workload").replace("_", "-")
            s, r = parts.group("section"), parts.group("resource")
            if (s, r) == ("limits", "cpu"):
                reg.errors.append(f"{rel}:{line}: {var}: the code sets no CPU limit (ADR-0044); an environment may")
                continue
            if not default:
                reg.errors.append(f"{rel}:{line}: {var} has an empty default")
                continue
            key = reg.keys.setdefault(var, {"dir": d, "workload": w, "section": s, "resource": r,
                                            "default": default, "places": []})
            if key["dir"] != d:
                reg.errors.append(f"{rel}:{line}: {var} also appears under platform/{key['dir']}")
            if key["default"] != default:
                reg.errors.append(f"{rel}:{line}: {var} has the default {default}, elsewhere {key['default']}: one "
                                  "default per variable")
            key["places"].append((rel, line, _comment_above(lines, line - 1)))
            reg.workloads.setdefault(d, {}).setdefault(w, {})[(s, r)] = var
    return reg
# <<< The registry <<<


# >>> The section >>>
def section_of(env):
    """mainbus_env.sizing, {} when absent or null."""
    s = (env or {}).get("sizing") if isinstance(env, dict) else None
    return {} if s is None else s


def _items(section):
    """The well-formed (dir, workload, section, resource, value) of a
    section, whatever the registry says."""
    if not isinstance(section, dict):
        return
    for d, wls in section.items():
        if not isinstance(wls, dict):
            continue
        for w, block in wls.items():
            if not isinstance(block, dict):
                continue
            for s, res in block.items():
                if s in ("requests", "limits") and isinstance(res, dict):
                    for r, v in res.items():
                        if r in ("cpu", "memory") and v is not None and not isinstance(v, (dict, list, bool)):
                            yield str(d), str(w), s, r, _text(v)


def _text(v):
    """A value as the string Flux and the patches get: a YAML number (cpu:
    2, cpu: 0.5) as written."""
    return format(v, "g") if isinstance(v, float) else str(v)


def flux_variables(section_or_env):
    """The ConfigMap keys of a section (or of a mainbus_env with one): one
    string per requests.cpu, requests.memory and limits.memory of a
    Flux-applied directory. {} without a section, so a ConfigMap without
    overrides is unchanged."""
    sec = section_of(section_or_env) if isinstance(section_or_env, dict) and "sizing" in section_or_env \
        else section_or_env
    return {var_name(d, w, s, r): v for d, w, s, r, v in _items(sec or {})
            if d not in ANSIBLE_DIRS and (s, r) != ("limits", "cpu")}


def value(section, ref):
    """The value of one sizing variable for an Ansible template: the
    section's, else the default written in ref (the same
    ${sizing_...:=default} the registry scans)."""
    m = SIZING_REF.fullmatch(str(ref).strip())
    if not m:
        raise ValueError(f"mainbus_sizing_value: {ref!r} is not ${{sizing_...:=default}}")
    have = {var_name(d, w, s, r): v for d, w, s, r, v in _items(section or {})}
    return have.get(m.group(1), m.group(2))


def cpu_limit(section, d, workload):
    """The section's limits.cpu of one workload, '' without one."""
    for dd, w, s, r, v in _items(section or {}):
        if (dd, w, s, r) == (d, workload, "limits", "cpu"):
            return v
    return ""
# <<< The section <<<


# >>> The judgement >>>
def _closest(word, options):
    found = difflib.get_close_matches(str(word), list(options), n=1, cutoff=0.5)
    return f" (did you mean {found[0]}?)" if found else ""


def judgement(env, env_file, stage, code_dir, provider=None):
    """{'problems': [...], 'warnings': [...]} of mainbus_env.sizing against
    the registry of code_dir. Problems refuse the run (mainbus up, the
    preflight, mainbus start, mainbus check); warnings are printed."""
    env = env if isinstance(env, dict) else {}
    sec = section_of(env)
    problems, warnings = [], []
    if not sec:
        return {"problems": problems, "warnings": warnings}
    where = f"in {env_file} (ADR-0044; every key and its default: {DOC})"
    if not isinstance(sec, dict):
        return {"problems": [f"sizing {where} is a map of directories, like sizing: {{forgejo: {{forgejo: "
                             f"{{limits: {{memory: 2Gi}}}}}}}}. Found: {sec!r}"], "warnings": []}
    reg = scan(str(code_dir))
    for d, wls in sec.items():
        if d not in reg.workloads:
            problems.append(f"sizing.{d} {where}: no such directory{_closest(d, reg.dirs())}")
            continue
        if d == "vms" and "virtualization" not in env:
            problems.append(f"sizing.vms {where}: the VM component runs only with a virtualization section, "
                            "which this environment has not")
        if d == "kube-vip" and (provider or ("hcloud" if "hcloud" in env else "libvirt")) != "libvirt":
            problems.append(f"sizing.kube-vip {where}: kube-vip runs on libvirt only (ADR-0038, \"No kube-vip on "
                            "hcloud\")")
        if not isinstance(wls, dict):
            problems.append(f"sizing.{d} {where} is a map of workloads. Found: {wls!r}")
            continue
        for w, block in wls.items():
            if w not in reg.workloads[d]:
                problems.append(f"sizing.{d}.{w} {where}: no such workload{_closest(w, reg.workloads[d])}")
                continue
            if not isinstance(block, dict) or not block or set(block) - {"requests", "limits"}:
                problems.append(f"sizing.{d}.{w} {where} holds requests and limits only. Found: {block!r}")
                continue
            problems += _block_problems(reg, d, w, block, where)
            if not problems:
                warnings += _block_warnings(reg, d, w, block, stage, where)
    if not problems:
        problems += [p for p in placement_problems(env, code_dir, provider)]
    return {"problems": problems, "warnings": warnings}


def _block_problems(reg, d, w, block, where):
    out = []
    key = f"sizing.{d}.{w}"
    for s in ("requests", "limits"):
        if s not in block:
            continue
        res = block[s]
        if not isinstance(res, dict) or not res or set(res) - {"cpu", "memory"}:
            out.append(f"{key}.{s} {where} holds cpu and memory only. Found: {res!r}")
            continue
        for r, v in res.items():
            k = f"{key}.{s}.{r}"
            if (d, w) == DB_MEMORY and r == "memory":
                out.append(f"{k} {where}: the database's memory is db.memory_mib (request equals limit, "
                           "shared_buffers and effective_cache_size derive from it; "
                           "https://docs.hardstaq.com/mainbus/environments.html#the-db-section)")
                continue
            if (s, r) != ("limits", "cpu") and not reg.var(d, w, s, r):
                out.append(f"{k} {where}: " + (
                    "this workload has no memory limit in the code, and a limit is offered only where the "
                    "default has one" if (s, r) == ("limits", "memory") else "this workload has no such value"))
                continue
            text = _text(v) if not isinstance(v, (dict, list, bool)) and v is not None else None
            if r == "cpu" and not (text and CPU.fullmatch(text) and cpu_milli(text)):
                out.append(f"{k} {where} is a CPU quantity above zero, <n>m or a decimal like 0.5 or 2. Found: {v!r}")
            elif r == "memory" and not (isinstance(v, str) and MEMORY.fullmatch(v)):
                out.append(f"{k} {where} is a whole number of Mi or Gi, as a string like 512Mi. Found: {v!r}")
    if out:
        return out
    eff = {(s, r): (block.get(s) or {}).get(r) if r in (block.get(s) or {}) else reg.default(d, w, s, r)
           for s, r in FIELDS}
    req_m, lim_m = eff[("requests", "memory")], eff[("limits", "memory")]
    if req_m is not None and lim_m is not None and memory_mib(req_m) > memory_mib(lim_m):
        out.append(f"{key} {where}: the memory request {req_m} is above the memory limit {lim_m}")
    req_c, lim_c = eff[("requests", "cpu")], eff[("limits", "cpu")]
    upstream = UPSTREAM_CPU_LIMITS.get(d)
    if lim_c is None and upstream is not None:
        if req_c is not None and cpu_milli(upstream) < cpu_milli(_text(req_c)):
            out.append(f"{key}.requests.cpu {where}: {_text(req_c)} is above upstream's CPU limit {upstream} of this "
                       "workload, which stays unless the section sets limits.cpu too (at least the request); the "
                       "API server refuses a request above the limit")
    elif lim_c is not None and req_c is not None and cpu_milli(_text(lim_c)) < cpu_milli(_text(req_c)):
        out.append(f"{key}.limits.cpu {where}: {_text(lim_c)} is below the CPU request {_text(req_c)}; a CPU limit is "
                   "never below the request")
    return out


def _block_warnings(reg, d, w, block, stage, where):
    out = []
    key = f"sizing.{d}.{w}"
    lim_c = (block.get("limits") or {}).get("cpu")
    if lim_c is not None:
        out.append(f"{key}.limits.cpu {_text(lim_c)} {where}: a CPU limit throttles the container through CFS "
                   "quota even when the node has idle CPU (latency spikes, slow starts, failed probes); MainBus "
                   "sets none by default. Kept because the environment asks for it."
                   + ("" if d in ANSIBLE_DIRS else
                      " Its patch is built from this checkout: where the code Flux runs (code.ref) changes what "
                      "it was built from (the order of the containers, a string it replaces), its Kustomization "
                      "stops with a failed test op until mainbus up renders it again (ADR-0044, \"The CPU "
                      "limit\")."))
    if stage == "prod":
        for r, v in (block.get("requests") or {}).items():
            default = reg.default(d, w, "requests", r)
            if default is not None and quantity(r, _text(v)) < quantity(r, default):
                out.append(f"{key}.requests.{r} {_text(v)} {where} is below the code's default {default} on "
                           "stage prod: the scheduler then places it on less than the code measured it needs")
    return out
# <<< The judgement <<<


# >>> Where a CPU limit goes >>>
def _flux_files(directory, extra_components=()):
    """Every file a kustomization directory builds from: its resources
    (files, and directories the same way), components, extra_components and
    the files of its patches."""
    directory = Path(directory)
    kf = directory / "kustomization.yaml"
    if not kf.is_file():
        return []
    kus = yaml.safe_load(kf.read_text()) or {}
    out = [kf.resolve()]
    for entry in list(kus.get("resources") or []):
        p = (directory / str(entry)).resolve()
        out += _flux_files(p) if p.is_dir() else [p]
    for entry in list(kus.get("components") or []) + list(extra_components):
        out += _flux_files((directory / str(entry)).resolve())
    for p in list(kus.get("patchesStrategicMerge") or []) + [x.get("path") for x in kus.get("patches") or []
                                                             if isinstance(x, dict) and x.get("path")]:
        if isinstance(p, str) and "\n" not in p:
            out.append((directory / p).resolve())
    return out


def _layout_kustomizations(code_dir, layout, components, values):
    """(name, path, components) of the Flux Kustomizations a layout holds,
    their ${var} substituted with values (the alert receiver's)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import flux_subst  # noqa: PLC0415

    out = []
    for f in _flux_files(Path(code_dir) / layout, components):
        if f.name == "kustomization.yaml" or not f.is_file():
            continue
        text = flux_subst.substitute(f.read_text(), values or {}, strict=False, keep_unknown=True)
        for doc in yaml.safe_load_all(text):
            if isinstance(doc, dict) and doc.get("kind") == "Kustomization" \
                    and str((doc.get("spec") or {}).get("path", "")).startswith("./platform/"):
                spec = doc["spec"]
                out.append((doc["metadata"]["name"], spec["path"][2:], list(spec.get("components") or [])))
    return out


def _layout(code_dir, provider, vm_component, values=None):
    """{Flux Kustomization name: (path, components, [file relative to
    code_dir, in build order])} of an environment's layout."""
    code_dir = Path(code_dir).resolve()
    comps = ["../components/vms"] if vm_component else []
    out = {}
    for name, path, kcomps in _layout_kustomizations(code_dir, f"layouts/{provider}", comps, values):
        files = out.setdefault(name, (path, kcomps, []))[2]
        for f in _flux_files(code_dir / path, kcomps):
            rel = str(f.relative_to(code_dir)) if f.is_relative_to(code_dir) else None
            if rel and rel not in files:
                files.append(rel)
    return out


def kustomization_files(code_dir, provider, vm_component, values=None):
    """{Flux Kustomization name: [file relative to code_dir, in build
    order]} of an environment's layout (layouts/<provider>, with
    ../components/vms where it has a virtualization section). A later file
    is applied later: a Component's patch after the resource it patches."""
    return {name: files for name, (_, _, files) in _layout(code_dir, provider, vm_component, values).items()}


def _kubectl():
    """The pinned kubectl (mainbus tools): MAINBUS_BIN's, else the newest
    release's (scripts/tools-bin.sh), found as tests/render/flux_build.py
    finds it."""
    bin_dir = os.environ.get("MAINBUS_BIN") or subprocess.run(
        [str(Path(__file__).resolve().parents[2] / "scripts/tools-bin.sh")], capture_output=True,
        text=True).stdout.strip()
    return Path(bin_dir or "/nonexistent") / "kubectl"


def _build(code_dir, path, components):
    """The objects of a Flux Kustomization's path built with its components,
    as kustomize-controller builds them before its spec.patches: offline,
    with the pinned kubectl."""
    kubectl = _kubectl()
    if not os.access(kubectl, os.X_OK):
        raise ValueError(f"the pinned kubectl is not at {kubectl} (mainbus tools)")
    src = Path(code_dir) / path
    with tempfile.TemporaryDirectory(prefix="mainbus-sizing-") as tmp:
        where = src
        if components:
            where = Path(tmp) / src.name
            shutil.copytree(src, where)
            kf = where / "kustomization.yaml"
            kus = yaml.safe_load(kf.read_text()) or {}
            kus["components"] = list(kus.get("components") or []) + list(components)
            kf.write_text(yaml.safe_dump(kus, sort_keys=False))
        r = subprocess.run([str(kubectl), "kustomize", str(where)], capture_output=True, text=True)
    if r.returncode != 0:
        raise ValueError(f"{path} does not build: {r.stderr.strip()}")
    return [d for d in yaml.safe_load_all(r.stdout) if isinstance(d, dict)]


def _walk(node, path=()):
    """(path, scalar) of every scalar in a parsed YAML or JSON value."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _walk(v, path + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, path + (i,))
    else:
        yield path, node


def _get(node, path):
    for p in path:
        node = node[p]
    return node


def _pointer(path):
    return "/" + "/".join(str(p).replace("~", "~0").replace("/", "~1") for p in path)


def _container_at(obj, path):
    """(index in path of the containers list key, container name) of the
    container that holds path, or None."""
    for i in range(len(path) - 2, -1, -1):
        if path[i] in CONTAINER_LISTS and isinstance(path[i + 1], int):
            c = _get(obj, path[:i + 2])
            if isinstance(c, dict) and c.get("name"):
                return i, c["name"]
    return None


def _smp(api_version, kind, name, list_path, container, cpu, namespace=None):
    """A strategic merge patch that sets one container's limits.cpu."""
    node = {"name": container, "resources": {"limits": {"cpu": cpu}}}
    body = [node]
    for p in reversed(list_path):
        body = {p: body}
    meta = {"name": name, **({"namespace": namespace} if namespace else {})}
    return {"apiVersion": api_version, "kind": kind, "metadata": meta, **body}


def _target(doc):
    api = str(doc.get("apiVersion", ""))
    group, _, version = api.rpartition("/")
    meta = doc.get("metadata") or {}
    t = {"group": group, "version": version, "kind": doc.get("kind"), "name": meta.get("name")}
    if meta.get("namespace"):
        t["namespace"] = meta["namespace"]
    return {k: v for k, v in t.items() if v}


def _resources_path(path):
    """The path of the resources map a requests/limits value sits in."""
    if len(path) >= 3 and path[-3] == "resources" and path[-2] in ("requests", "limits"):
        return path[:-2]
    if len(path) >= 2 and path[-2] in ("requests", "limits"):
        return path[:-2]
    return None


def _parse_inner(text):
    try:
        return json.loads(text), "json"
    except ValueError:
        pass
    try:
        return yaml.safe_load(text), "yaml"
    except yaml.YAMLError:
        return None, None


def _order_ops(list_path, names, name, position):
    """(before, after): the JSON patches around a strategic merge patch of
    container name in the list at list_path, as op lists ([] for none).
    kustomize's strategic merge (kyaml) moves the element it patches to the
    front of its list. before tests that the list starts as the patch was
    built from, up to that container (names: the list as built; None where
    the list is not known, a chart's), so a list the code reordered since
    fails the build instead of being reordered; after moves the container
    back to position (an index, or '-' for the end)."""
    lp = _pointer(list_path)
    before = [] if names is None else [{"op": "test", "path": f"{lp}/{j}/name", "value": n}
                                       for j, n in enumerate(names[:names.index(name) + 1])]
    after = [] if position == 0 else [{"op": "test", "path": f"{lp}/0/name", "value": name},
                                      {"op": "move", "from": f"{lp}/0", "path": f"{lp}/{position}"}]
    return before, after


def place_cpu_limit(doc, path, ref, cpu):
    """The innermost patch that gives the workload whose sizing variable
    ref sits at path in doc (a parsed manifest) a CPU limit, as
    {'patch': text, 'target': {...}} for a Flux Kustomization's
    spec.patches, plus 'order' or 'replace' for kustomization_patches() to
    finish. None when no patch can reach it. Where the variable sits:

    - a whole value of a container's resources in a workload kind
      (Deployment, StatefulSet, DaemonSet, Job, CronJob, Pod): a strategic
      merge patch by container name, wherever kustomize put it, with
      'order': {list, name}, for the JSON patches around it that keep the
      container in its place in the list as built (_order_ops());
    - a whole value in a custom resource (HelmRelease values, CNPG
      Cluster, Pooler): a merge patch that adds limits.cpu beside what is
      there; where the path goes through a list, a JSON patch adding it at
      its pointer, after test ops on the name of each list element on the
      way;
    - inside a HelmRelease postRenderers kustomize patch: one more
      postRenderer, a strategic merge patch of the same target by
      container name and the JSON patch that moves the container back to
      where the patch before put it (the end of the list, for an add at
      /-);
    - inside a KubeVirt or CDI customizeComponents patch: one more
      customizeComponents patch, the same resource, by container name (the
      operator applies it with Kubernetes' strategic merge, which keeps
      the order of the list);
    - inside any other string holding JSON or YAML (Longhorn's
      systemManagedCSIComponentsResourceLimits, a HelmChartConfig's
      valuesContent): the string replaced by the same one with limits.cpu
      added, its ${...} kept for Flux to substitute. Returned as
      'replace': {pointer, original, inner, format, edits}, for
      kustomization_patches() to join every edit of one string into one
      patch, which tests the string is still the original first."""
    scalar = _get(doc, path)
    kind = doc.get("kind")
    whole = isinstance(scalar, str) and SIZING_REF.fullmatch(scalar.strip()) is not None \
        and ref in scalar
    if whole:
        rpath = _resources_path(path)
        if rpath is None:
            return None
        meta = doc.get("metadata") or {}
        if kind in NATIVE_GROUPS:
            c = _container_at(doc, path)
            if c is None:
                return None
            i, name = c
            smp = _smp(doc.get("apiVersion") or NATIVE_GROUPS[kind], kind, meta.get("name"), path[:i + 1], name, cpu,
                       meta.get("namespace"))
            return {"target": _target(doc), "patch": yaml.safe_dump(smp, sort_keys=False),
                    "order": {"list": path[:i + 1], "name": name}}
        if not any(isinstance(p, int) for p in rpath):
            body = {"limits": {"cpu": cpu}}
            for p in reversed(rpath):
                body = {p: body}
            merge = {"apiVersion": doc.get("apiVersion"), "kind": kind,
                     "metadata": {"name": meta.get("name"), **({"namespace": meta["namespace"]}
                                                               if meta.get("namespace") else {})}, **body}
            return {"target": _target(doc), "patch": yaml.safe_dump(merge, sort_keys=False)}
        tests = [{"op": "test", "path": _pointer(rpath[:k + 1] + ("name",)), "value": _get(doc, rpath[:k + 1])["name"]}
                 for k, p in enumerate(rpath) if isinstance(p, int) and isinstance(_get(doc, rpath[:k + 1]), dict)
                 and isinstance(_get(doc, rpath[:k + 1]).get("name"), str)]
        res = _get(doc, rpath)
        if isinstance(res, dict) and isinstance(res.get("limits"), dict):
            op = {"op": "add", "path": _pointer(rpath + ("limits", "cpu")), "value": cpu}
        else:
            op = {"op": "add", "path": _pointer(rpath + ("limits",)), "value": {"cpu": cpu}}
        return {"target": _target(doc), "patch": json.dumps(tests + [op])}
    if not isinstance(scalar, str):
        return None
    inner, fmt = _parse_inner(scalar)
    if inner is None:
        return None
    ipath = next((p for p, v in _walk(inner) if isinstance(v, str) and ref in v), None)
    if ipath is None:
        return None
    # A HelmRelease's post-renderer patch: one more post-renderer after it.
    if kind == "HelmRelease" and path[:2] == ("spec", "postRenderers") and "patches" in path and path[-1] == "patch":
        entry_path = path[:-1]
        pr_target = _get(doc, entry_path).get("target") or {}
        placed = _inner_smp(inner, ipath, pr_target, cpu)
        if placed is None:
            return None
        smp, list_path, name, position = placed
        # Where the chart put the list's other elements is not known here:
        # only an element the patch appended (or inserted at an index) can
        # be put back, and only if no later patch of the same post-renderer
        # touches that list of that target.
        later = _get(doc, entry_path[:-1])[entry_path[-1] + 1:]
        if position is None or any((e.get("target") or {}) == pr_target and str(list_path[-1]) in str(e.get("patch"))
                                   for e in later if isinstance(e, dict)):
            return None
        _, after = _order_ops(list_path, None, name, position)
        patches = [{"target": pr_target, "patch": yaml.safe_dump(smp, sort_keys=False)}] + (
            [{"target": pr_target, "patch": json.dumps(after)}] if after else [])
        add = {"op": "add", "path": "/spec/postRenderers/-", "value": {"kustomize": {"patches": patches}}}
        return {"target": _target(doc), "patch": json.dumps([add])}
    # A kustomize patch of a kustomization.yaml or Component: a strategic
    # merge patch of its target by container name, after it.
    if str(doc.get("apiVersion", "")).startswith("kustomize.config.k8s.io/") and path[:1] == ("patches",) \
            and path[-1] == "patch":
        entry = _get(doc, path[:-1])
        target = dict(entry.get("target") or {})
        if not target and isinstance(inner, dict):
            target = _target(inner)
        placed = _inner_smp(inner, ipath, target, cpu)
        if placed is None:
            return None
        smp, list_path, name, _ = placed
        return {"target": {k: v for k, v in target.items() if k in ("group", "version", "kind", "name", "namespace")},
                "patch": yaml.safe_dump(smp, sort_keys=False), "order": {"list": list_path, "name": name}}
    # KubeVirt's and CDI's customizeComponents: one more patch of the resource.
    if path[:3] == ("spec", "customizeComponents", "patches") and path[-1] == "patch":
        entry = _get(doc, path[:-1])
        c = _container_at(inner, ipath)
        if c is None:
            return None
        i, name = c
        body = _smp("", "", "", ipath[:i + 1], name, cpu)
        body = {k: v for k, v in body.items() if k not in ("apiVersion", "kind", "metadata")}
        add = {"op": "add", "path": "/spec/customizeComponents/patches/-",
               "value": {"resourceType": entry.get("resourceType"), "resourceName": entry.get("resourceName"),
                         "type": "strategic", "patch": json.dumps(body, separators=(",", ":"))}}
        return {"target": _target(doc), "patch": json.dumps([add])}
    # Any other string of JSON or YAML: replaced whole.
    rpath = _resources_path(ipath)
    if rpath is None:
        return None
    return {"target": _target(doc), "replace": {"pointer": _pointer(path), "original": scalar, "inner": inner,
                                                "format": fmt, "edits": [(rpath, cpu)]}}


def _inner_smp(inner, ipath, target, cpu):
    """(strategic merge patch, list path, container name, position) for
    target, of the container that a patch string (inner: a JSON patch list,
    or a strategic merge patch) gives the sizing variable at ipath; None
    where there is none. Containers are found by name, so the list indexes
    of the source never matter. position: where a JSON patch's add put the
    container (an index, or '-' for the end), None for a strategic merge
    patch."""
    kind = target.get("kind")
    if kind not in NATIVE_GROUPS or not target.get("name"):
        return None
    api = "/".join(x for x in (target.get("group"), target.get("version")) if x) or NATIVE_GROUPS[kind]
    position = None
    if isinstance(inner, list):
        if len(ipath) < 2 or not isinstance(ipath[0], int) or ipath[1] != "value":
            return None
        op = inner[ipath[0]]
        # The op's path, its list positions (and the appending -) as 0: a
        # probe that holds the added value where the patch puts it.
        segments = [p for p in str(op.get("path", "")).strip("/").split("/") if p != ""]
        base = tuple(0 if p == "-" or p.isdigit() else p for p in segments)
        full = base + tuple(ipath[2:])
        probe, pfull = _nest(base, op.get("value")), full
        # An op that adds the whole container: where it puts it.
        if op.get("op") == "add" and len(segments) >= 2 and segments[-2] in CONTAINER_LISTS \
                and (segments[-1] == "-" or segments[-1].isdigit()):
            position = segments[-1] if segments[-1] == "-" else int(segments[-1])
    elif isinstance(inner, dict):
        probe, pfull = inner, tuple(ipath)
    else:
        return None
    try:
        c = _container_at(probe, pfull)
    except (KeyError, IndexError, TypeError):
        return None
    if c is None:
        return None
    i, name = c
    return _smp(api, kind, target["name"], pfull[:i + 1], name, cpu, target.get("namespace")), pfull[:i + 1], name, \
        position


def _nest(path, value):
    """A structure with value at path (ints are list indexes)."""
    node = value
    for p in reversed(path):
        node = [node] if isinstance(p, int) else {p: node}
    return node


def _locate(code_dir, var):
    """(doc, path) of every place of var in the code: each parsed
    manifest holding it and the path of the scalar there."""
    reg = scan(str(code_dir))
    out = []
    ref = f"${{{var}:="
    for rel in sorted({p[0] for p in reg.keys[var]["places"]}):
        if rel in TEMPLATES:
            continue
        for doc in load_all((Path(code_dir) / rel).read_text()):
            if not isinstance(doc, (dict, list)):
                continue
            for path, v in _walk(doc):
                if isinstance(v, str) and ref in v:
                    out.append((rel, doc, path))
    return out


def _cpu_requests(env):
    """(dir, workload, cpu) of every limits.cpu of a Flux-applied directory."""
    return [(d, w, v) for d, w, s, r, v in _items(section_of(env))
            if (s, r) == ("limits", "cpu") and d not in ANSIBLE_DIRS]


def _replace_patch(rep):
    """The JSON patch that replaces a whole string by its template with
    every edit's limits.cpu added, after a test op that it is still the
    string the patch was built from."""
    new = copy.deepcopy(rep["inner"])
    for rpath, cpu in rep["edits"]:
        parent = _get(new, rpath)
        parent.setdefault("limits", {})
        parent["limits"]["cpu"] = cpu
    text = json.dumps(new, separators=(",", ":")) if rep["format"] == "json" else yaml.safe_dump(new, sort_keys=False)
    return json.dumps([{"op": "test", "path": rep["pointer"], "value": rep["original"]},
                       {"op": "replace", "path": rep["pointer"], "value": text}])


def _escaped(text):
    """A patch text that the outer substitutions turn back into itself:
    every $ doubled once for each of them."""
    return text.replace("$", "$" * (2 ** OUTER_SUBSTITUTIONS))


def _built_names(built, target, list_path):
    """The names of the containers in the list at list_path of the object
    target selects in a build, or None."""
    for d in built:
        meta = d.get("metadata") or {}
        if d.get("kind") == target.get("kind") and meta.get("name") == target.get("name") \
                and (not target.get("namespace") or not meta.get("namespace")
                     or meta.get("namespace") == target["namespace"]):
            try:
                items = _get(d, list_path)
            except (KeyError, IndexError, TypeError):
                return None
            return [c.get("name") for c in items] if isinstance(items, list) else None
    return None


def kustomization_patches(env, code_dir, provider=None, values=None):
    """({Flux Kustomization name: [spec.patches entries]}, problems): the
    innermost patches of every limits.cpu the section sets on a
    Flux-applied workload, escaped for the outer substitutions. A string
    replaced whole is replaced once, from the last file of the build that
    holds it, with every limit it gets. A strategic merge patch of a
    container is followed by the JSON patch that keeps it in its place, the
    place read from the Kustomization's own build (_build())."""
    out, problems = {}, []
    wanted = _cpu_requests(env)
    if not wanted:
        return out, problems
    reg = scan(str(code_dir))
    provider = provider or ("hcloud" if "hcloud" in env else "libvirt")
    alerting = env.get("alerting")
    values = values or {"alerting_receiver": "discord" if isinstance(alerting, dict) and "discord" in alerting
                        else "webhook"}
    layout = _layout(code_dir, provider, "virtualization" in env, values)
    located, built = {}, {}
    replaces = {}
    for d, w, cpu in wanted:
        vars_ = sorted((reg.workloads.get(d, {}).get(w) or {}).values())
        for var in vars_:
            if var not in located:
                located[var] = _locate(code_dir, var)
        found = False
        for ks, (ks_path, kcomps, files) in sorted(layout.items()):
            places = []
            for var in vars_:
                ref = f"${{{var}:="
                for rel, doc, path in located[var]:
                    if rel in files:
                        p = place_cpu_limit(doc, path, ref, cpu)
                        if p is not None:
                            places.append((files.index(rel), p))
            if not places:
                continue
            found = True
            reps = [(i, p) for i, p in places if p.get("replace")]
            if reps:
                i, p = max(reps, key=lambda ip: ip[0])
                key = (ks, json.dumps(p["target"], sort_keys=True), p["replace"]["pointer"])
                rep = replaces.setdefault(key, {**p["replace"], "edits": [], "target": p["target"], "index": i})
                if i > rep["index"]:
                    rep.update({**p["replace"], "edits": rep["edits"], "index": i})
                for e in p["replace"]["edits"]:
                    if e not in rep["edits"]:
                        rep["edits"].append(e)
                continue
            for _, p in places:
                entry = {"target": p["target"], "patch": p["patch"]}
                if entry in out.setdefault(ks, []):
                    continue
                entries = [entry]
                if p.get("order"):
                    if ks not in built:
                        built[ks] = _build(code_dir, ks_path, kcomps)
                    names = _built_names(built[ks], p["target"], p["order"]["list"])
                    if not names or p["order"]["name"] not in names:
                        problems.append(f"sizing.{d}.{w}.limits.cpu: the Kustomization {ks} builds no container "
                                        f"{p['order']['name']} in {p['target'].get('kind')} {p['target'].get('name')} "
                                        "where its sizing variable puts it (ADR-0044)")
                        continue
                    before, after = _order_ops(p["order"]["list"], names, p["order"]["name"],
                                               names.index(p["order"]["name"]))
                    entries = [{"target": p["target"], "patch": json.dumps(ops)} for ops in (before,) if ops] \
                        + entries + [{"target": p["target"], "patch": json.dumps(ops)} for ops in (after,) if ops]
                out[ks] += entries
        if not found:
            problems.append(f"sizing.{d}.{w}.limits.cpu: no Kustomization of this environment's layout applies "
                            f"{d}/{w} in a way a CPU limit can be patched into (ADR-0044); leave it out")
    for (ks, _, _), rep in sorted(replaces.items(), key=lambda kv: kv[0]):
        out.setdefault(ks, []).append({"target": rep["target"], "patch": _replace_patch(rep)})
    return {ks: [{"target": e["target"], "patch": _escaped(e["patch"])} for e in entries]
            for ks, entries in out.items() if entries}, problems


def placement_problems(env, code_dir, provider=None):
    """What kustomization_patches cannot place, for the judgement."""
    try:
        return kustomization_patches(env, code_dir, provider)[1]
    except (OSError, yaml.YAMLError, KeyError, ValueError) as e:
        return [f"sizing: the CPU limits cannot be placed ({e})"]


def _ks_target(name):
    return {"group": FLUX_GROUP, "kind": "Kustomization", "name": name}


def flux_instance_patches(env, code_dir, provider=None, values=None):
    """The entries the FluxInstance's spec.kustomize.patches gets from the
    section, [] without one: one strategic merge patch per Flux controller
    the section sizes, and, when it sets a CPU limit on a Flux-applied
    workload, one patch of the sync Kustomization flux-system that nests
    the Kustomization patches (module docstring)."""
    env = env if isinstance(env, dict) else {}
    sec = section_of(env)
    out = []
    flux = sec.get("flux") if isinstance(sec, dict) else None
    for controller, block in sorted((flux or {}).items()):
        if not isinstance(block, dict):
            continue
        # Plain str of every key and value: under Ansible the section's
        # strings are tagged str subclasses, which yaml.safe_dump cannot
        # represent.
        controller = str(controller)
        res = {s: {str(r): _text(v) for r, v in (block.get(s) or {}).items()} for s in ("requests", "limits")
               if isinstance(block.get(s), dict) and block.get(s)}
        if not res:
            continue
        smp = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": controller},
               "spec": {"template": {"spec": {"containers": [{"name": FLUX_CONTAINER, "resources": res}]}}}}
        out.append({"target": {"kind": "Deployment", "name": controller},
                    "patch": yaml.safe_dump(smp, sort_keys=False)})
    per_ks, _ = kustomization_patches(env, code_dir, provider, values)
    if per_ks:
        platform_patches = [{"target": _ks_target(ks),
                             "patch": json.dumps([{"op": "add", "path": "/spec/patches", "value": patches}])}
                            for ks, patches in sorted(per_ks.items())]
        sync = [{"op": "add", "path": "/spec/patches", "value": [
            {"target": _ks_target("platform"),
             "patch": json.dumps([{"op": "add", "path": "/spec/patches", "value": platform_patches}])}]}]
        out.append({"target": _ks_target("flux-system"), "patch": json.dumps(sync)})
    return out
# <<< Where a CPU limit goes <<<


# >>> What validate.py checks of the code >>>
# Vendored byte for byte, never edited: sized by patch files beside them.
VENDORED = ("platform/vms/operators/kubevirt/kubevirt-operator.yaml", "platform/vms/operators/cdi/cdi-operator.yaml")
# YAML under platform/ that Flux never applies: the generated defaults, the
# monitoring coverage register and the CI job pod's reference copy (its sizes
# are the spawner's arguments, ci-runners/deployment.yaml).
NOT_MANIFESTS = (DEFAULTS_DOC, "platform/monitoring-coverage.yaml", "platform/ci-runners/job-pod.yaml")
# The one request and limit that is not a sizing variable (ADR-0044, 6).
NOT_SIZING = ("${db_memory}",)
# The container a custom resource sizes, where its path names none: CNPG's
# Cluster runs postgres.
CR_CONTAINERS = {"Cluster": "postgres"}
# The container a chart or an operator renders from a values block whose
# path names none, by file and the dotted path of that block's parent ('' for
# the values' top level). Read from the repository's own references:
# cert-manager-controller (the cert-manager chart's controller), manager (the
# cloudnative-pg chart's operator), barman-cloud and plugin-barman-cloud
# (platform/barman-cloud/README.md), mail (the bokysan mail chart, named
# after the chart).
CHART_CONTAINERS = {
    ("platform/cert-manager/helmrelease.yaml", ""): "cert-manager-controller",
    ("platform/cnpg/helmrelease.yaml", ""): "manager",
    ("platform/barman-cloud/helmrelease.yaml", ""): "barman-cloud",
    ("platform/mail-relay/helmrelease.yaml", ""): "mail",
    ("platform/db/backup/objectstore.yaml", "instanceSidecarConfiguration"): "plugin-barman-cloud",
}


def _kebab(token):
    return re.sub(r"(?<!^)(?=[A-Z])", "-", str(token)).lower()


def sites(code_dir):
    """Every request and limit value of the code's manifests: (file, doc,
    kind, path, value, names), inner JSON and YAML strings walked too (their
    path continues past the string, with '<string>'). names: what may name
    the workload there (validate.py's container-name check): the
    containers and named list items around it, the keys of its path in
    kebab case, the object's name (and without an rke2- prefix), and a
    custom resource's own container (CR_CONTAINERS)."""
    code_dir = Path(code_dir)
    out = []
    for f in sorted((code_dir / "platform").rglob("*")):
        rel = str(f.relative_to(code_dir))
        if not f.is_file() or f.suffix not in (".yaml", ".yml") or rel in VENDORED or rel in NOT_MANIFESTS:
            continue
        try:
            docs = load_all(f.read_text())
        except yaml.YAMLError:
            continue
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            meta = doc.get("metadata") or {}
            base_names = {str(meta.get("name") or ""), str(meta.get("name") or "").removeprefix("rke2-"),
                          CR_CONTAINERS.get(doc.get("kind"), "")} - {""}
            stack = [(doc, (), set())]
            while stack:
                node, base, names = stack.pop()
                for path, v in _walk(node):
                    full = base + path
                    if isinstance(v, str) and ("\n" in v or v.strip()[:1] in ("{", "[")):
                        inner, _ = _parse_inner(v)
                        if isinstance(inner, (dict, list)):
                            stack.append((inner, full + ("<string>",), names | _names(node, path)))
                            continue
                    if len(full) >= 2 and full[-2] in ("requests", "limits") and full[-1] in ("cpu", "memory"):
                        parent = full[:full.index("resources")] if "resources" in full else full
                        parent = ".".join(str(t) for t in parent if t not in ("spec", "values"))
                        local = names | _names(node, path) | base_names | (
                            {CHART_CONTAINERS.get((rel, parent), "")} - {""}) | {
                            _kebab(t) for t in full if isinstance(t, str) and t not in (
                                "spec", "values", "resources", "requests", "limits", "cpu", "memory", "template",
                                "<string>", "containers", "initContainers", "patches", "patch", "value")}
                        out.append((rel, doc, doc.get("kind"), full, v, local))
    return out


def _names(node, path):
    """The name of every dict along path that has one (containers, named
    list items, a JSON setting's keys)."""
    out = set()
    for i in range(len(path)):
        try:
            here = _get(node, path[:i])
        except (KeyError, IndexError, TypeError):
            break
        if isinstance(here, dict) and isinstance(here.get("name"), str):
            out.add(here["name"])
    return out


def literal_problems(code_dir):
    """The request and limit values that are not their sizing variable:
    every one must be ${sizing_...:=<default>} (or ${db_memory}). For
    validate.py's completeness check."""
    return [f"{rel}: {'.'.join(map(str, path))} is {v!r}" for rel, _, _, path, v, _ in sites(code_dir)
            if not (isinstance(v, str) and (SIZING_REF.fullmatch(v.strip()) or v.strip() in NOT_SIZING))]


def cpu_limit_sites(code_dir):
    """A CPU limit written in the code: none may be (ADR-0044)."""
    return [f"{rel}: {'.'.join(map(str, path))}" for rel, _, _, path, _, _ in sites(code_dir)
            if path[-2:] == ("limits", "cpu")]


def name_problems(code_dir):
    """A sizing variable whose workload names nothing at its place: the
    workload is the container's name (or a name of its path), or ends with
    -<that name> (<workload>-<container> where the container's name is not
    unique in the directory), or that name ends with -<workload> (an object
    or container named with a prefix: platform-pooler-authentik,
    prometheus-config-reloader, cert-manager-controller)."""
    reg = scan(str(code_dir))
    out = []
    for rel, doc, _, path, v, names in sites(code_dir):
        m = SIZING_REF.fullmatch(v.strip()) if isinstance(v, str) else None
        if not m or m.group(1) not in reg.keys:
            continue
        w = reg.keys[m.group(1)]["workload"]
        if not any(w == n or w.endswith("-" + n) or n.endswith("-" + w) for n in names if n):
            out.append(f"{rel}: {m.group(1)} names the workload {w}, but here it sizes {sorted(names)}")
    return out


def substitute_disabled_problems(code_dir):
    """A sizing variable in an object Flux does not substitute
    (kustomize.toolkit.fluxcd.io/substitute: disabled): its default would
    stay a literal ${...}."""
    out = []
    for rel, doc, _, path, v, _ in sites(code_dir):
        meta = doc.get("metadata") or {}
        if isinstance(v, str) and "${sizing_" in v and "disabled" in (
                (meta.get("annotations") or {}).get("kustomize.toolkit.fluxcd.io/substitute"),
                (meta.get("labels") or {}).get("kustomize.toolkit.fluxcd.io/substitute")):
            out.append(f"{rel}: {'.'.join(map(str, path))} in {doc.get('kind')} {meta.get('name')}")
    return out


def default_problems(code_dir):
    """Each default as an override would be judged: a CPU above zero, a
    memory quantity, and per workload a request not above its limit."""
    reg = scan(str(code_dir))
    out = []
    for var, k in sorted(reg.keys.items()):
        q = quantity(k["resource"], k["default"])
        if not q or q <= 0:
            out.append(f"{var}: the default {k['default']!r} is no {k['resource']} quantity above zero")
    for d, wls in sorted(reg.workloads.items()):
        for w in sorted(wls):
            req, lim = reg.default(d, w, "requests", "memory"), reg.default(d, w, "limits", "memory")
            if req and lim and (memory_mib(req) or 0) > (memory_mib(lim) or 0):
                out.append(f"{d}.{w}: the default memory request {req} is above the default limit {lim}")
    return out
# <<< What validate.py checks of the code <<<


# >>> The generated docs >>>
# What platform/sizing.md lists as not sizable, with the reason (ADR-0044).
OUT_OF_SCOPE = (
    "flux-operator: a checksum-pinned upstream manifest that Ansible applies; it is not patched.",
    "RKE2's system pods (canal, kube-proxy, metrics-server, snapshot-controller, the control plane "
    "static pods) and rke2-coredns with its autoscaler: RKE2's defaults.",
    "The Forgejo chart's init containers (init-directories, init-app-ini, configure-gitea): the "
    "chart's defaults.",
    "Longhorn's workloads the chart gives no resources key (longhorn-ui, driver-deployer, "
    "engine-image, share-manager, pre-pull-share-manager-image, the post-upgrade and uninstall "
    "Jobs) and its RecurringJob pods; instance-manager, whose CPU share "
    "(guaranteedInstanceManagerCPU) is a capacity knob, not a request.",
    "CDI's importer and upload pods (config.podResourceRequirements).",
    "Replicas and capacity knobs (pool sizes, connection limits, query ceilings, retentions): "
    "the connection budget depends on them.",
    "Customer VMs: sized by their own spec. The database's memory: db.memory_mib. Customer "
    "namespaces' quota and LimitRange defaults: customer_namespaces.",
)


def docs(code_dir):
    """{path: text} of platform/sizing.md and platform/sizing-defaults.yml."""
    reg = scan(str(code_dir))
    rows = []
    for var, k in sorted(reg.keys.items(), key=lambda kv: (kv[1]["dir"], kv[1]["workload"], kv[1]["section"],
                                                           kv[1]["resource"])):
        where = ", ".join(f"`{f}:{line}`" for f, line, _ in k["places"])
        why = next((c for _, _, c in k["places"] if c), "").replace("|", "\\|")
        rows.append(f"| `{k['dir']}.{k['workload']}.{k['section']}.{k['resource']}` | `{var}` | `{k['default']}` "
                    f"| {where} | {why} |")
    md = (
        "# Sizing keys\n\n"
        "Generated by `python3 ansible/filter_plugins/mainbus_sizing.py --write` from the code's\n"
        "`${sizing_...:=<default>}` variables; never edited by hand (`mainbus test` fails when it is\n"
        "stale). What the section is and how it is judged: ADR-0044 and https://docs.hardstaq.com/mainbus/environments.html#the-sizing-section.\n\n"
        "An environment sets any of these under `sizing:` in its `environment.yml`, as\n"
        "`sizing.<dir>.<workload>.<requests|limits>.<cpu|memory>`, only where it differs from the\n"
        "default. `limits.cpu` is not in this table: the code sets no CPU limit, and an environment may\n"
        "set one for any workload below (a warning about CFS throttling; never below the CPU request).\n"
        "`kube-vip` and `flux` are rendered by Ansible (`mainbus up`); the Flux controllers' defaults\n"
        "are upstream's, which also set a CPU limit of 1000m: a CPU request above it is refused unless the\n"
        "section sets that controller's `limits.cpu` too.\n\n"
        "| Key under `sizing.` | Flux variable | Default | Where | Why (the comment above it) |\n"
        "|---|---|---|---|---|\n" + "\n".join(rows) + "\n\n"
        "## Not sizable here\n\n"
        "What runs with no key above, and why (ADR-0044, \"Consequences\"):\n\n"
        + "".join(f"- {line}\n" for line in OUT_OF_SCOPE))
    defaults = ("# Generated by python3 ansible/filter_plugins/mainbus_sizing.py --write: every sizable\n"
                "# value of the code and its default (ADR-0044), for load test tools and\n"
                "# scripts/customer-sizing.py. Never edited by hand.\n---\n"
                + yaml.safe_dump(reg.table(), sort_keys=True, default_flow_style=False))
    return {DOC: md, DEFAULTS_DOC: defaults}


def stale_docs(code_dir):
    """The generated docs that differ from what docs() makes."""
    return [p for p, text in docs(code_dir).items()
            if not (Path(code_dir) / p).is_file() or (Path(code_dir) / p).read_text() != text]
# <<< The generated docs <<<


def list_items(items, indent):
    """Items appended to a YAML list from the end of its last line: each
    on a new line at indent, as JSON; '' for none, so a template that ends
    a line with it renders byte for byte as before without items."""
    return "".join("\n" + " " * int(indent) + "- " + json.dumps(i, sort_keys=False) for i in items or [])


class FilterModule:
    def filters(self):
        return {
            "mainbus_sizing_list_items": list_items,
            "mainbus_sizing_flatten": flux_variables,
            "mainbus_sizing_value": value,
            "mainbus_sizing_cpu_limit": lambda section, d, w: cpu_limit(section, d, w),
            "mainbus_sizing_judgement": judgement,
            "mainbus_sizing_flux_patches": flux_instance_patches,
        }


def main(argv=None):
    cli = argparse.ArgumentParser(description="The sizing registry's generated docs (ADR-0044).")
    cli.add_argument("--code", default=str(Path(__file__).resolve().parents[2]), help="the code checkout")
    what = cli.add_mutually_exclusive_group()
    what.add_argument("--write", action="store_true", help=f"write {DOC} and {DEFAULTS_DOC}")
    what.add_argument("--check", action="store_true", help="exit 1 when either is stale")
    args = cli.parse_args(argv)
    reg = scan(args.code)
    if reg.errors:
        print("\n".join(reg.errors), file=sys.stderr)
        sys.exit(1)
    if args.write:
        for p, text in docs(args.code).items():
            (Path(args.code) / p).write_text(text)
            print(f"wrote {p}")
    elif args.check:
        stale = stale_docs(args.code)
        print(f"stale: {', '.join(stale)}" if stale else "the generated docs are current")
        sys.exit(1 if stale else 0)
    else:
        sys.stdout.write(yaml.safe_dump(reg.table(), sort_keys=True))


if __name__ == "__main__":
    main()
