"""Sizing per environment (ADR-0044), offline: Flux's substitution
(scripts/flux_subst.py), the registry, the section's judgement and
ConfigMap keys, and where a CPU limit goes
(ansible/filter_plugins/mainbus_sizing.py), on the fixture code tree
tests/sizing/fixture (platform/ and layouts/ with one workload of each kind
a sizing variable can sit in). Each CPU limit patch is applied with the
pinned kubectl as Flux applies it: appended to the Kustomization's patches,
and down the nested Kustomizations from the FluxInstance. Run by mainbus
test; needs no cluster.
"""

import copy
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).resolve().parent / "fixture"
sys.path.insert(0, str((ROOT / "scripts/flux_subst.py").parent))
sys.path.insert(0, str((ROOT / "tests/render/flux_build.py").parent))
import flux_subst  # noqa: E402
from flux_build import KUBECTL  # noqa: E402

_spec = importlib.util.spec_from_file_location("mainbus_sizing", ROOT / "ansible/filter_plugins/mainbus_sizing.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)
FAILED = []
ENV_FILE = "environments/x/inventory/environment.yml"


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILED.append(msg)


def kustomize(directory):
    r = subprocess.run([str(KUBECTL), "kustomize", str(directory)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr)
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def outer(patches):
    """Innermost CPU limit patches as the component's build gets them:
    through the substitutions of flux-system's and platform's postBuild,
    each turning $$ into $ (mainbus_sizing.OUTER_SUBSTITUTIONS)."""
    text = json.dumps(patches)
    for _ in range(S.OUTER_SUBSTITUTIONS):
        text = flux_subst.substitute(text, {})
    return json.loads(text)


def flux_build(path, patches, tmp, edit=None):
    """A Flux Kustomization's path built with spec.patches (innermost CPU
    limit patches, through the outer substitutions) appended to its
    kustomization.yaml's patches, as kustomize-controller does. edit: a
    function given the copy's directory first (the code changed since the
    patches were built)."""
    copy_dir = Path(tmp) / f"build-{len(list(Path(tmp).iterdir()))}"
    shutil.copytree(path, copy_dir)
    if edit:
        edit(copy_dir)
    kf = copy_dir / "kustomization.yaml"
    kus = yaml.safe_load(kf.read_text())
    kus["patches"] = list(kus.get("patches") or []) + outer(list(patches))
    kf.write_text(yaml.safe_dump(kus, sort_keys=False))
    return kustomize(copy_dir)


def orders(node, path=()):
    """{path: [container names]} of every containers and initContainers
    list in node."""
    out = {}
    if isinstance(node, dict):
        for k, v in node.items():
            if k in S.CONTAINER_LISTS and isinstance(v, list):
                out[path + (k,)] = [c.get("name") for c in v if isinstance(c, dict)]
            out.update(orders(v, path + (k,)))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            out.update(orders(v, path + (i,)))
    return out


def build_fails(path, patches, tmp, edit, pattern):
    """Whether the build with the patches fails with an error matching
    pattern, as kustomize-controller would report it."""
    try:
        flux_build(path, patches, tmp, edit)
    except RuntimeError as e:
        return re.search(pattern, str(e)) is not None
    return False


def by_kind(docs, kind, name):
    return next((d for d in docs if d.get("kind") == kind and d["metadata"]["name"] == name), {})


def container(pod_spec, name, key="containers"):
    return next((c for c in pod_spec.get(key) or [] if c.get("name") == name), {})


# >>> Flux's substitution (scripts/flux_subst.py) >>>
V = {"a": "1", "empty": "", "multi": "x\ny"}
check(flux_subst.substitute("x ${a} y", V) == "x 1 y", "a plain ${key} is its value")
check(flux_subst.substitute("${nokey:=200m}", V) == "200m" and flux_subst.substitute("${a:=9}", V) == "1",
      "${key:=default} is the value, else the default")
check(flux_subst.substitute("${empty:=d}", V) == "d", "an empty value gives the default, as envsubst's toDefault")
check(flux_subst.substitute("${nokey:-d} ${nokey=e} ${nokey-f}", V) == "d e f", "the other default forms")
check(flux_subst.substitute("${nokey:=}", V) == "", "an empty default is allowed in strict mode")
check(flux_subst.substitute("${nokey:=${a}x}", V) == "1x", "a default may nest a variable")
check(flux_subst.substitute("$${a} $$x", V) == "${a} $x", "$$ is a literal $")
check(flux_subst.substitute("${multi}", V) == "xy", "a value loses its newlines, as LoadVariables")
try:
    flux_subst.substitute("${nokey}", V)
    check(False, "strict mode refuses a ${key} that is not set")
except flux_subst.SubstError as e:
    check("nokey" in str(e), "strict mode refuses a ${key} that is not set")
check(flux_subst.substitute("${nokey} ${b:=2}", V, strict=False, keep_unknown=True) == "${nokey} 2",
      "keep_unknown leaves an unset ${key} as written, for the caller to name")
check(flux_subst.substitute("${nokey} $${q} ${b:=2}", V, defaults_only=True) == "${nokey} $${q} 2",
      "defaults_only resolves the default forms only")
for bad in ("${a/x/y}", "${#a}", "${a", "${1a}"):
    try:
        flux_subst.substitute(bad, V)
        check(False, f"{bad} is refused")
    except flux_subst.SubstError:
        check(True, f"{bad} is refused (MainBus uses ${{key}} and ${{key:=default}} only)")
_docs = flux_subst.substitute_docs("a: ${n:=1}\nb: '${n:=1}'\n---\nmetadata:\n  annotations:\n"
                                   "    kustomize.toolkit.fluxcd.io/substitute: disabled\nc: ${n}\n", {})
check(_docs[0] == {"a": 1, "b": "1"} and _docs[1]["c"] == "${n}",
      "documents are read back after substitution (a plain 1 is a number, a quoted one a string), and one with "
      "substitute: disabled is left as it is")
check(flux_subst.refs("${a} ${b:=${c}}") == [("a", "", None, "${a}"), ("b", ":=", "${c}", "${b:=${c}}"),
                                             ("c", "", None, "${c}")], "refs lists every ${...}, nested ones too")
# <<< Flux's substitution <<<

# >>> The registry >>>
REG = S.scan(str(FIXTURE))
check(not REG.errors, f"the fixture's variables are well formed {REG.errors}")
check(REG.dirs() == ["app", "chart", "db", "op", "traefik", "vms"]
      and sorted(REG.workloads["app"]) == ["app", "proxy", "tidy", "wait"]
      and REG.default("chart", "login", "limits", "memory") == "192Mi"
      and REG.var("db", "pooler-app", "requests", "cpu") == "sizing_db_pooler_app_requests_cpu"
      and REG.default("db", "postgres", "requests", "memory") is None,
      "the registry is every ${sizing_...:=default} by directory and workload, '_' read back as '-'")
check(len(REG.keys["sizing_traefik_traefik_requests_cpu"]["places"]) == 2,
      "one variable may sit in two files with one default (Traefik's two HelmChartConfigs)")
check(REG.keys["sizing_app_app_requests_cpu"]["places"][0][2] == "Measured on the fixture.",
      "each place keeps the comment above it, for platform/sizing.md")
with tempfile.TemporaryDirectory() as tmp:
    bad = Path(tmp) / "platform/bad"
    bad.mkdir(parents=True)
    (bad / "x.yaml").write_text("a: ${sizing_bad_x_requests_cpu}\nb: ${sizing_other_x_requests_cpu:=1m}\n"
                                "c: ${sizing_bad_y_requests_cpu:=1m}\nd: ${sizing_bad_y_requests_cpu:=2m}\n"
                                "e: ${sizing_bad_z_limits_cpu:=1}\nf: ${sizing_bad_w_requests_disk:=1}\n")
    errs = S.scan(tmp).errors
    check(len(errs) == 5 and any("is not ${sizing_" in e for e in errs)
          and any("sizing_other_x_requests_cpu is not sizing_bad_" in e for e in errs)
          and any("one default per variable" in e for e in errs)
          and any("sets no CPU limit" in e for e in errs)
          and any("sizing_bad_w_requests_disk" in e for e in errs),
          f"the scan names a variable without its default, one outside its directory, two defaults, a CPU limit "
          f"and an unknown field ({errs})")
check(S.literal_problems(str(FIXTURE)) == [
    "platform/op/operator.yaml: spec.template.spec.containers.1.resources.requests.cpu is '10m'",
    "platform/op/operator.yaml: spec.template.spec.containers.1.resources.requests.memory is '150Mi'"],
      "the completeness check finds every literal request or limit, in plain manifests, chart values, post-renderer "
      "and customizeComponents patches and JSON settings alike (here the fixture's vendored operator, which only "
      "platform/vms's real ones are exempt from), and takes ${db_memory}")
check(not S.name_problems(str(FIXTURE)) and not S.default_problems(str(FIXTURE))
      and not S.substitute_disabled_problems(str(FIXTURE)) and not S.cpu_limit_sites(str(FIXTURE)),
      "the fixture's names, defaults and places pass validate.py's checks")
with tempfile.TemporaryDirectory() as tmp:
    bad = Path(tmp) / "platform/bad"
    bad.mkdir(parents=True)
    (bad / "x.yaml").write_text(yaml.safe_dump({
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "x", "annotations": {"kustomize.toolkit.fluxcd.io/substitute": "disabled"}},
        "spec": {"template": {"spec": {"containers": [{"name": "web", "resources": {
            "requests": {"cpu": "${sizing_bad_other_requests_cpu:=0m}", "memory": "${sizing_bad_web_requests_memory:=1Gi}"},
            "limits": {"cpu": "1", "memory": "${sizing_bad_web_limits_memory:=512Mi}"}}}]}}}}))
    check(len(S.name_problems(tmp)) == 1 and "names the workload other" in S.name_problems(tmp)[0]
          and len(S.default_problems(tmp)) == 2 and len(S.substitute_disabled_problems(tmp)) == 3
          and S.cpu_limit_sites(tmp) == ["platform/bad/x.yaml: spec.template.spec.containers.0.resources.limits.cpu"],
          "validate.py's checks name a workload that is not its container, a zero default, a default request above "
          "its limit, a variable Flux would not substitute and a CPU limit in the code")
check(S.list_items([], 6) == "" and S.list_items([{"a": 1}], 6) == '\n      - {"a": 1}',
      "the FluxInstance's extra patches: nothing without them, one JSON item per line after them")
_docs_gen = S.docs(str(FIXTURE))
check(set(_docs_gen) == {S.DOC, S.DEFAULTS_DOC}
      and "| `app.app.limits.memory` | `sizing_app_app_limits_memory` | `256Mi` |" in _docs_gen[S.DOC]
      and yaml.safe_load(_docs_gen[S.DEFAULTS_DOC]) == REG.table(),
      "the generated docs: a table of every key, and the machine-readable registry")
# <<< The registry <<<

# >>> The section >>>
check(S.flux_variables({}) == {} and S.flux_variables({"stage": "lab"}) == {},
      "no section, no ConfigMap key: the ConfigMap is as before")
_sec = {"app": {"app": {"requests": {"cpu": "300m", "memory": "512Mi"}, "limits": {"memory": "1Gi", "cpu": 2}}},
        "chart": {"login": {"limits": {"memory": "256Mi"}}}, "kube-vip": {"kube-vip": {"requests": {"cpu": "10m"}}},
        "flux": {"kustomize-controller": {"limits": {"memory": "2Gi"}}}}
check(S.flux_variables(_sec) == {"sizing_app_app_requests_cpu": "300m", "sizing_app_app_requests_memory": "512Mi",
                                 "sizing_app_app_limits_memory": "1Gi", "sizing_chart_login_limits_memory": "256Mi"},
      "the section flattens into one string key per value of a Flux-applied directory: no limits.cpu (a patch), "
      "no kube-vip or flux (rendered by Ansible)")
check(S.flux_variables({"sizing": _sec, "stage": "lab"}) == S.flux_variables(_sec), "a mainbus_env flattens alike")
check(S.value(_sec, "${sizing_kube_vip_kube_vip_requests_cpu:=5m}") == "10m"
      and S.value(_sec, "${sizing_kube_vip_kube_vip_requests_memory:=48Mi}") == "48Mi"
      and S.cpu_limit(_sec, "app", "app") == "2" and S.cpu_limit(_sec, "app", "proxy") == "",
      "the template helpers: the section's value else the default, and a CPU limit only where set")


def judge(section, stage="lab", extra=None):
    env = {"stage": stage, "sizing": section, **(extra or {})}
    return S.judgement(env, ENV_FILE, stage, str(FIXTURE), "libvirt")


j = judge(None)
check(j == {"problems": [], "warnings": []}, "no section: nothing to say")
j = judge({"app": {"app": {"limits": {"memory": "1Gi"}}}})
check(j == {"problems": [], "warnings": []}, f"one valid override passes without a word ({j})")
CASES = [
    ("an unknown directory, with the closest", {"chart2": {}}, "sizing.chart2 .* no such directory .*did you mean chart"),
    ("an unknown workload, with the closest", {"app": {"apps": {"requests": {"cpu": "1"}}}},
     "sizing.app.apps .* no such workload .*did you mean app"),
    ("a section that is no map", ["app"], "is a map of directories"),
    ("an unknown field", {"app": {"app": {"request": {"cpu": "1"}}}}, "holds requests and limits only"),
    ("an unknown resource", {"app": {"app": {"requests": {"disk": "1Gi"}}}}, "holds cpu and memory only"),
    ("a CPU without unit sense", {"app": {"app": {"requests": {"cpu": "1.5Gi"}}}}, "is a CPU quantity above zero"),
    ("a CPU of zero", {"app": {"app": {"requests": {"cpu": "0m"}}}}, "is a CPU quantity above zero"),
    ("memory as a number", {"app": {"app": {"requests": {"memory": 512}}}}, "whole number of Mi or Gi"),
    ("memory in bytes", {"app": {"app": {"requests": {"memory": "512M"}}}}, "whole number of Mi or Gi"),
    ("a memory request above the default limit", {"app": {"app": {"requests": {"memory": "512Mi"}}}},
     "memory request 512Mi is above the memory limit 256Mi"),
    ("a memory limit below the default request", {"app": {"app": {"limits": {"memory": "64Mi"}}}},
     "memory request 128Mi is above the memory limit 64Mi"),
    ("a memory limit where the code has none", {"app": {"proxy": {"limits": {"memory": "64Mi"}}}},
     "no memory limit in the code"),
    ("a CPU limit below the default request", {"app": {"app": {"limits": {"cpu": "50m"}}}},
     "50m is below the CPU request 100m"),
    ("a CPU limit below the overridden request", {"app": {"app": {"requests": {"cpu": "2"}, "limits": {"cpu": 1}}}},
     "1 is below the CPU request 2"),
    ("the database's memory", {"db": {"postgres": {"requests": {"memory": "2Gi"}}}}, "db.memory_mib"),
    ("the database's memory limit", {"db": {"postgres": {"limits": {"memory": "2Gi"}}}}, "db.memory_mib"),
    ("VM keys without a virtualization section", {"vms": {"virt-api": {"requests": {"cpu": "10m"}}}},
     "only with a virtualization section"),
]
for name, section, pattern in CASES:
    j = judge(section)
    check(len(j["problems"]) >= 1 and any(re.search(pattern, p) for p in j["problems"]),
          f"refused: {name} ({j['problems']})")
j = S.judgement({"hcloud": {}, "sizing": {"kube-vip": {"kube-vip": {"requests": {"cpu": "10m"}}}}}, ENV_FILE, "lab",
                str(ROOT), "hcloud")
check(any("kube-vip runs on libvirt only" in p for p in j["problems"]),
      f"refused: kube-vip keys on hcloud, where there is no kube-vip ({j['problems']})")
j = judge({"vms": {"virt-api": {"requests": {"cpu": "10m"}}}}, extra={"virtualization": {"infra_replicas": 1}})
check(not j["problems"], f"VM keys with a virtualization section pass ({j['problems']})")
j = judge({"app": {"app": {"limits": {"cpu": "500m"}}}})
check(not j["problems"] and len(j["warnings"]) == 1 and "CFS" in j["warnings"][0],
      f"a CPU limit is accepted with a warning about CFS throttling ({j})")
j = judge({"app": {"app": {"limits": {"cpu": "100m"}}}})
check(not j["problems"], "a CPU limit equal to the request is accepted")
j = judge({"app": {"app": {"requests": {"cpu": "50m", "memory": "64Mi"}}}}, stage="prod")
check(not j["problems"] and len(j["warnings"]) == 2 and all("below the code's default" in w for w in j["warnings"]),
      f"on stage prod a request below the default is a warning, not a refusal ({j})")
j = judge({"app": {"app": {"requests": {"cpu": "50m"}}}}, stage="lab")
check(j == {"problems": [], "warnings": []}, "on stage lab a lower request says nothing")
j = judge({"app": {"app": {"requests": {"cpu": 0.5, "memory": "128Mi"}}}})
check(not j["problems"] and S.flux_variables({"app": {"app": {"requests": {"cpu": 0.5}}}})
      == {"sizing_app_app_requests_cpu": "0.5"}, "a CPU written as a YAML number is taken as written")

def judge_flux(block):
    """A Flux controller's block, judged against the repository (the
    fixture has no FluxInstance template)."""
    return S.judgement({"sizing": {"flux": {"kustomize-controller": block}}}, ENV_FILE, "lab", str(ROOT), "libvirt")


# Upstream's manifests give the Flux controllers a CPU limit of 1000m, which
# their patch keeps unless the section sets one.
j = judge_flux({"requests": {"cpu": "2"}})
check(any(re.search(r"sizing\.flux\.kustomize-controller\.requests\.cpu .*: 2 is above upstream's CPU limit 1000m", p)
          for p in j["problems"]),
      f"refused: a Flux controller's CPU request above upstream's CPU limit 1000m ({j['problems']})")
j = judge_flux({"requests": {"cpu": "1000m"}})
check(j == {"problems": [], "warnings": []}, f"a Flux controller's CPU request at upstream's limit passes ({j})")
j = judge_flux({"requests": {"cpu": "2"}, "limits": {"cpu": "2"}})
check(not j["problems"] and len(j["warnings"]) == 1 and "CFS" in j["warnings"][0],
      f"... and one above it with a CPU limit of its own, with the CFS warning ({j})")
j = judge_flux({"limits": {"cpu": "50m"}})
check(any("50m is below the CPU request 100m" in p for p in j["problems"]),
      f"refused: a Flux controller's CPU limit below upstream's request 100m ({j['problems']})")
# <<< The section <<<

# >>> Where a CPU limit goes >>>
CPU = {"app": {"app": {"limits": {"cpu": "1"}}, "wait": {"limits": {"cpu": "100m"}},
               "tidy": {"limits": {"cpu": "200m"}}},
       "op": {"operator": {"limits": {"cpu": "300m"}}, "first": {"limits": {"cpu": "10m"}}},
       "db": {"postgres": {"limits": {"cpu": "2"}}, "pooler-app": {"limits": {"cpu": "500m"}}},
       "chart": {"server": {"limits": {"cpu": "1"}}, "worker": {"limits": {"cpu": "250m"}},
                 "login": {"limits": {"cpu": "50m"}}, "csi-attacher": {"limits": {"cpu": "20m"}},
                 "csi-resizer": {"limits": {"cpu": "30m"}}},
       "traefik": {"traefik": {"limits": {"cpu": "1"}}},
       "vms": {"virt-api": {"limits": {"cpu": "200m"}}}}
ENV = {"stage": "lab", "virtualization": {"infra_replicas": 1}, "sizing": CPU}
j = S.judgement(ENV, ENV_FILE, "lab", str(FIXTURE), "libvirt")
check(not j["problems"] and len(j["warnings"]) == 14, f"every kind of place takes a CPU limit ({j['problems']})")
PER, PROBLEMS = S.kustomization_patches(ENV, str(FIXTURE), "libvirt")
check(not PROBLEMS and sorted(PER) == ["app", "chart", "db", "op", "traefik", "vms"],
      f"one set of patches per Kustomization that applies a limited workload ({sorted(PER)}, {PROBLEMS})")
with tempfile.TemporaryDirectory() as tmp:
    built = flux_build(FIXTURE / "platform/app", PER["app"], tmp)
    dep = by_kind(built, "Deployment", "app")["spec"]["template"]["spec"]
    cj = by_kind(built, "CronJob", "tidy")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    check(container(dep, "app")["resources"] == {"requests": {"cpu": "${sizing_app_app_requests_cpu:=100m}",
                                                              "memory": "${sizing_app_app_requests_memory:=128Mi}"},
                                                 "limits": {"memory": "${sizing_app_app_limits_memory:=256Mi}",
                                                            "cpu": "1"}}
          and container(dep, "wait", "initContainers")["resources"]["limits"] == {"cpu": "100m"}
          and "limits" not in container(dep, "proxy")["resources"]
          and container(cj, "tidy")["resources"]["limits"]["cpu"] == "200m",
          "a workload kind: a strategic merge patch by container name, the other containers untouched "
          "(a container, an init container, a CronJob's)")
    check([c["name"] for c in dep["containers"]] == ["proxy", "app"],
          f"... app stays the second container, where kustomize's strategic merge alone puts it first "
          f"({[c['name'] for c in dep['containers']]})")
    built = flux_build(FIXTURE / "platform/op", PER["op"], tmp)
    dep = by_kind(built, "Deployment", "op-operator")["spec"]["template"]["spec"]
    check(container(dep, "operator")["resources"]["limits"] == {"cpu": "300m"}
          and container(dep, "operator")["resources"]["requests"]["cpu"] == "${sizing_op_operator_requests_cpu:=10m}"
          and container(dep, "first")["resources"]["limits"] == {"cpu": "10m"},
          "a vendored Deployment sized by a patch file, and by an inline kustomize patch: by container name")
    check([c["name"] for c in dep["containers"]] == [c["name"] for c in by_kind(
              kustomize(FIXTURE / "platform/op"), "Deployment", "op-operator")["spec"]["template"]["spec"]["containers"]],
          "... in the order the Kustomization's own build gives them (its own patch files reorder them already)")
    built = flux_build(FIXTURE / "platform/db", PER["db"], tmp)
    cl, po = by_kind(built, "Cluster", "platform")["spec"], by_kind(built, "Pooler", "pooler-app")["spec"]
    check(cl["resources"]["limits"] == {"memory": "${db_memory}", "cpu": "2"}
          and container(po["template"]["spec"], "pgbouncer")["resources"]["limits"]
          == {"memory": "${sizing_db_pooler_app_limits_memory:=128Mi}", "cpu": "500m"},
          "custom resources (the CNPG Cluster, a Pooler): a JSON patch at the value's pointer")
    built = flux_build(FIXTURE / "platform/chart", PER["chart"], tmp)
    hr = by_kind(built, "HelmRelease", "chart")["spec"]
    check(hr["values"]["server"]["resources"]["limits"] == {"memory": "${sizing_chart_server_limits_memory:=1Gi}",
                                                            "cpu": "1"}
          and hr["values"]["worker"]["resources"]["limits"] == {"cpu": "250m"},
          "chart values: limits.cpu added beside a memory limit, or a limits block where there was none")
    csi = json.loads(hr["values"]["settings"]["components"])
    check(csi == {"csi-attacher": {"requests": {"cpu": "${sizing_chart_csi_attacher_requests_cpu:=5m}",
                                                "memory": "${sizing_chart_csi_attacher_requests_memory:=32Mi}"},
                                   "limits": {"cpu": "20m"}},
                   "csi-resizer": {"requests": {"cpu": "${sizing_chart_csi_resizer_requests_cpu:=5m}",
                                                "memory": "${sizing_chart_csi_resizer_requests_memory:=32Mi}"},
                                   "limits": {"cpu": "30m"}}}
          and sum('"op": "replace"' in p["patch"] for p in PER["chart"]) == 1,
          "a JSON string setting is replaced once by the same JSON with every limits.cpu it gets, its variables "
          "kept for Flux")
    check(len(hr["postRenderers"]) == 2, "a post-renderer's container gets one more post-renderer, after it")
    # What helm-controller does with the chart's Deployment: each
    # post-renderer in order.
    chart_out = Path(tmp) / "chart-out"
    chart_out.mkdir()
    (chart_out / "dep.yaml").write_text(yaml.safe_dump({
        "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "chart-server"},
        "spec": {"template": {"spec": {"initContainers": [{"name": "setup"}], "containers": [{"name": "server"}]}}}}))
    (chart_out / "kustomization.yaml").write_text(yaml.safe_dump({"resources": ["dep.yaml"], "patches": []}))
    rendered = None
    for pr in hr["postRenderers"]:
        kus = yaml.safe_load((chart_out / "kustomization.yaml").read_text())
        kus["patches"] = pr["kustomize"]["patches"]
        (chart_out / "kustomization.yaml").write_text(yaml.safe_dump(kus))
        rendered = kustomize(chart_out)
        (chart_out / "dep.yaml").write_text(yaml.safe_dump(rendered[0]))
    check([c["name"] for c in rendered[0]["spec"]["template"]["spec"]["initContainers"]] == ["setup", "login"],
          "... which keeps the added init container last, where the chart's post-renderer appended it, the "
          f"start order ({[c['name'] for c in rendered[0]['spec']['template']['spec']['initContainers']]})")
    login = container(rendered[0]["spec"]["template"]["spec"], "login", "initContainers")
    check(login["resources"] == {"requests": {"cpu": "${sizing_chart_login_requests_cpu:=10m}",
                                              "memory": "${sizing_chart_login_requests_memory:=32Mi}"},
                                 "limits": {"memory": "${sizing_chart_login_limits_memory:=192Mi}", "cpu": "50m"}},
          f"... which sets the added container's limits.cpu by name ({login})")
    built = flux_build(FIXTURE / "platform/vms/instance", PER["vms"], tmp)
    kv = by_kind(built, "KubeVirt", "kubevirt")["spec"]["customizeComponents"]["patches"]
    check(len(kv) == 2 and kv[1]["resourceName"] == "virt-api" and kv[1]["type"] == "strategic",
          "a KubeVirt operand gets one more customizeComponents patch of the same resource")
    op_dir = Path(tmp) / "operand"
    op_dir.mkdir()
    (op_dir / "dep.yaml").write_text(yaml.safe_dump({"apiVersion": "apps/v1", "kind": "Deployment",
                                                     "metadata": {"name": "virt-api"},
                                                     "spec": {"template": {"spec": {"containers": [
                                                         {"name": "virt-api"}]}}}}))
    (op_dir / "kustomization.yaml").write_text(yaml.safe_dump({
        "resources": ["dep.yaml"],
        "patches": [{"target": {"kind": "Deployment", "name": "virt-api"},
                     "patch": yaml.safe_dump({"apiVersion": "apps/v1", "kind": "Deployment",
                                              "metadata": {"name": "virt-api"}, **json.loads(p["patch"])})}
                    for p in kv]}))
    va = container(kustomize(op_dir)[0]["spec"]["template"]["spec"], "virt-api")
    check(va["resources"] == {"requests": {"cpu": "${sizing_vms_virt_api_requests_cpu:=5m}",
                                           "memory": "${sizing_vms_virt_api_requests_memory:=224Mi}"},
                              "limits": {"cpu": "200m"}},
          f"... which, applied after the first, sets its limits.cpu ({va['resources']})")
    for provider, svc in (("libvirt", "LoadBalancer"), ("hcloud", "ClusterIP")):
        per, _ = S.kustomization_patches(dict(ENV, sizing={"traefik": CPU["traefik"]}), str(FIXTURE), provider)
        built = flux_build(FIXTURE / "platform/traefik", per["traefik"], tmp) if provider == "libvirt" else None
        if provider == "hcloud":
            d = Path(tmp) / "traefik-hcloud"
            shutil.copytree(FIXTURE / "platform/traefik", d)
            kus = yaml.safe_load((d / "kustomization.yaml").read_text())
            kus["components"] = ["hcloud"]
            kus["patches"] = outer(per["traefik"])
            (d / "kustomization.yaml").write_text(yaml.safe_dump(kus))
            built = kustomize(d)
        vals = yaml.safe_load(by_kind(built, "HelmChartConfig", "rke2-traefik")["spec"]["valuesContent"])
        check(vals["service"]["type"] == svc and vals["resources"]["limits"] == {"cpu": "1"}
              and vals["resources"]["requests"]["cpu"] == "${sizing_traefik_traefik_requests_cpu:=100m}",
              f"a HelmChartConfig's valuesContent on {provider} is replaced by the one its build ends with "
              "(the hcloud Component's there), with limits.cpu")

    # Every Kustomization patched keeps every container list in its order.
    for ks, (ks_path, kcomps, _) in sorted(S._layout(str(FIXTURE), "libvirt", True).items()):
        if ks not in PER:
            continue
        src = FIXTURE / ks_path
        before = {(d["kind"], d["metadata"]["name"]): orders(d) for d in kustomize(src)}
        after = {(d["kind"], d["metadata"]["name"]): orders(d) for d in flux_build(src, PER[ks], tmp)}
        check(before == after, f"{ks}: every container list keeps its order with the CPU limits ({after})")

    # The code changed after mainbus up built the patches (finding: frozen
    # shapes): a container moved, a string the patch replaces changed, a
    # memory limit added where the patch adds limits.cpu.
    def swap_app(d):
        f = d / "deployment.yaml"
        text = f.read_text()
        a, p = text.index("        - name: proxy\n"), text.index("        - name: app\n")
        end = text.index("---", p) if "---" in text[p:] else len(text)
        f.write_text(text[:a] + text[p:end] + text[a:p] + text[end:])

    check(build_fails(FIXTURE / "platform/app", PER["app"], tmp, swap_app, r"test failed"),
          "containers reordered in the code since: the build fails on a test op, it never reorders them")

    def csi_changed(d):
        f = d / "helmrelease.yaml"
        f.write_text(f.read_text().replace("sizing_chart_csi_resizer_requests_cpu:=5m", "sizing_chart_csi_resizer_requests_cpu:=6m"))

    check(build_fails(FIXTURE / "platform/chart", PER["chart"], tmp, csi_changed, r"test failed"),
          "a string replaced whole that changed in the code since: the build fails on a test op, it never "
          "reverts the change")

    def worker_memory(d):
        f = d / "helmrelease.yaml"
        f.write_text(f.read_text().replace(
            "          memory: ${sizing_chart_worker_requests_memory:=64Mi}\n",
            "          memory: ${sizing_chart_worker_requests_memory:=64Mi}\n        limits:\n"
            "          memory: ${sizing_chart_worker_limits_memory:=128Mi}\n"))

    hr = by_kind(flux_build(FIXTURE / "platform/chart", PER["chart"], tmp, worker_memory), "HelmRelease", "chart")
    check(hr["spec"]["values"]["worker"]["resources"]["limits"]
          == {"memory": "${sizing_chart_worker_limits_memory:=128Mi}", "cpu": "250m"},
          "a memory limit the code added since, where the patch adds limits.cpu to chart values: both kept "
          f"(a merge, no frozen limits map) ({hr['spec']['values']['worker']['resources']})")

    # The whole chain, as Flux runs it: the FluxInstance patches flux-system,
    # flux-system's patches patch platform, platform's patch each
    # Kustomization of the layout.
    fi = S.flux_instance_patches(ENV, str(FIXTURE), "libvirt")
    check(len(fi) == 1 and fi[0]["target"] == {"group": "kustomize.toolkit.fluxcd.io", "kind": "Kustomization",
                                                "name": "flux-system"},
          "the FluxInstance gets one patch, of the sync Kustomization flux-system")

    def ks_obj(name):
        return {"apiVersion": "kustomize.toolkit.fluxcd.io/v1", "kind": "Kustomization",
                "metadata": {"name": name, "namespace": "flux-system"},
                "spec": {"path": "./x", "sourceRef": {"kind": "GitRepository", "name": "mainbus"}}}

    def apply(obj, patches):
        d = Path(tempfile.mkdtemp(dir=tmp))
        (d / "o.yaml").write_text(yaml.safe_dump(obj))
        (d / "kustomization.yaml").write_text(yaml.safe_dump({"resources": ["o.yaml"], "patches": patches}))
        return kustomize(d)[0]

    flux_system = apply(ks_obj("flux-system"), fi)
    platform = apply(ks_obj("platform"), flux_system["spec"]["patches"])
    reached = {name: apply(ks_obj(name), platform["spec"]["patches"])["spec"].get("patches") for name in PER}
    check(reached == PER and apply(ks_obj("unrelated"), platform["spec"]["patches"])["spec"].get("patches") is None,
          "down the three levels each Kustomization gets exactly its patches, and no other gets any")
    check(S.flux_instance_patches({"stage": "lab"}, str(FIXTURE), "libvirt") == []
          and S.flux_instance_patches({"sizing": {"app": {"app": {"requests": {"cpu": "1"}}}}},
                                      str(FIXTURE), "libvirt") == [],
          "without a CPU limit or a Flux controller in the section the FluxInstance gets no patch")
    fc = S.flux_instance_patches({"sizing": {"flux": {"kustomize-controller": {
        "requests": {"cpu": "200m"}, "limits": {"memory": "2Gi", "cpu": 2}}}}}, str(FIXTURE), "libvirt")
    upstream = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "kustomize-controller"},
                "spec": {"template": {"spec": {"containers": [{"name": "manager", "resources": {
                    "limits": {"cpu": "1000m", "memory": "1Gi"}, "requests": {"cpu": "100m", "memory": "64Mi"}}}]}}}}
    res = apply(copy.deepcopy(upstream), fc)["spec"]["template"]["spec"]["containers"][0]["resources"]
    check(res == {"limits": {"cpu": "2", "memory": "2Gi"}, "requests": {"cpu": "200m", "memory": "64Mi"}},
          f"a Flux controller's sizing is a strategic merge patch of its Deployment, the rest upstream's ({res})")
# <<< Where a CPU limit goes <<<

print()
if FAILED:
    print(f"{len(FAILED)} failed")
    sys.exit(1)
print("all passed")
