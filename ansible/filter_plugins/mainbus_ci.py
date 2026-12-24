"""The CI runners' values for Flux (platform/ci-runners/README.md, "Sizing").

environment.yml may hold an optional section:

    ci_runners:
      jobs: 2        # job pods at a time, 0 to 20; 2 when absent

From it and the code, mainbus_ci_flux_variables gives the ConfigMap keys
the manifests of platform/ci-runners read:

    ci_jobs                                  the spawner's cap (-max-jobs)
    ci_quota_requests_cpu, ci_quota_requests_memory, ci_quota_limits_memory,
    ci_quota_requests_ephemeral_storage, ci_quota_limits_ephemeral_storage,
    ci_quota_pods                            mainbus-ci's ResourceQuota

The quota is what the cap's job pods and the two always-on pods (the
spawner and the cache server) hold at once: CPU and memory at their
effective sizing (the environment's sizing section, else the code's
defaults, platform/sizing.md), ephemeral storage as the manifests write it, so a
larger cap or a larger job gets a larger quota with no hand-kept number.
A pod's requests are its containers' sum, BuildKit's sidecar included; a
plain init container counts only where it is larger (Kubernetes' rule), so
the spawner's token step adds nothing beyond the spawner. One pod more than
the sum, for a Job's pod that is still finishing.

mainbus_ci_problems is part of mainbus_env_problems: what is wrong with the
section. A code directory without platform/ci-runners gets no variables.

mainbus_ci_private_peers gives ci_private_peers, what the CI boundary
(platform/ci-runners/clusternetworkpolicy.yaml, README.md "Network") denies
after its Pass rules and the spawner's policy passes on 6443: the private
and special purpose networks of PRIVATE_NETWORKS, which hold every
environment's pod, Service and VPN peer networks (mainbus_network_problems
requires them private) and, on every sample, the
nodes' networks; plus, where they fall outside those, the nodes' networks,
each node's addresses (its address on the nodes' network and its
ansible_host, a public address on hcloud and aws) and the VPN's address (a
node's own address too, where keepalived or kube-vip holds it). One JSON
list of networks peers, at most NETWORKS_PER_PEER networks each (the CRD's
limit), which Flux substitutes whole for the rules' `to`.
"""

from __future__ import annotations

import json
import os
import sys
from ipaddress import IPv4Network, ip_address, ip_network
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mainbus_env import _node_networks  # noqa: E402
from mainbus_sizing import cpu_milli, memory_mib, section_of, value  # noqa: E402

DIR = "ci-runners"
DEFAULT_JOBS = 2
MAX_JOBS = 20
# The job pod's containers (platform/ci-runners/job-pod.yaml, which the
# spawner's test holds to its template) and the always-on pods' files.
JOB_POD = "platform/ci-runners/job-pod.yaml"
ALWAYS_ON = ("platform/ci-runners/deployment.yaml", "platform/ci-runners/cache.yaml")
# The spawner's arguments that size a job's containers (deployment.yaml).
JOB_ARGS = {("job", "requests", "cpu"): "-job-cpu", ("job", "requests", "memory"): "-job-memory",
            ("job", "limits", "memory"): "-job-memory-limit", ("buildkit", "requests", "cpu"): "-buildkit-cpu",
            ("buildkit", "requests", "memory"): "-buildkit-memory",
            ("buildkit", "limits", "memory"): "-buildkit-memory-limit"}


# What no pod of mainbus-ci reaches but through the CI boundary's Pass rules
# (CoreDNS, Traefik, its own namespace) and, for the spawner, the API server
# on 6443: RFC 1918's three networks (the nodes, pods, Services and VPN
# peers of every environment), the shared address space (RFC 6598, carrier
# NAT and overlay networks a provider may route to) and link-local (RFC
# 3927: the providers' metadata services at 169.254.169.254, with the
# node's identity, its user data and on aws its role's credentials).
PRIVATE_NETWORKS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16")
# ClusterNetworkPolicy v1alpha2: a networks peer holds 1 to 25 CIDRs.
NETWORKS_PER_PEER = 25


def _ipv4_network(value):
    """value as an IPv4 network: a network as written, an address as its
    /32; None for anything else (a hostname, '', IPv6)."""
    text = str(value or "").strip()
    try:
        net = ip_network(text, strict=False) if "/" in text else ip_network(f"{ip_address(text)}/32")
    except ValueError:
        return None
    return net if isinstance(net, IPv4Network) else None


def mainbus_ci_private_peers(env, addresses):
    """ci_private_peers for the environment values env and the addresses
    given (each node's addresses and the VPN's; group_vars
    mainbus_ci_private_peers): PRIVATE_NETWORKS, then every node network of
    env and every address outside them, each once and none inside another,
    in address order, as one JSON list of networks peers."""
    fixed = [ip_network(n) for n in PRIVATE_NETWORKS]
    found = {n for n in (_ipv4_network(v) for v in [*_node_networks(env or {}).values(), *(addresses or [])])
             if n is not None and not any(n.subnet_of(f) for f in fixed)}
    extra = sorted((n for n in found if not any(n != o and n.subnet_of(o) for o in found)),
                   key=lambda n: (n.network_address, n.prefixlen))
    nets = [str(n) for n in fixed + extra]
    return json.dumps([{"networks": nets[i:i + NETWORKS_PER_PEER]}
                       for i in range(0, len(nets), NETWORKS_PER_PEER)])


def jobs(env):
    """The section's cap, DEFAULT_JOBS without one (or with a bad one,
    which mainbus_ci_problems refuses)."""
    sec = (env or {}).get("ci_runners") if isinstance(env, dict) else None
    v = sec.get("jobs", DEFAULT_JOBS) if isinstance(sec, dict) else DEFAULT_JOBS
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_JOBS else DEFAULT_JOBS


def mainbus_ci_problems(env, env_file):
    if not isinstance(env, dict) or env.get("ci_runners") is None:
        return []
    sec = env["ci_runners"]
    if not isinstance(sec, dict):
        return [f"ci_runners in {env_file} is a mapping with jobs (platform/ci-runners/README.md, \"Sizing\")."]
    out = [f"ci_runners.{k} in {env_file} is no key of the section; it has jobs only (platform/ci-runners/README.md, "
           "\"Sizing\")." for k in sorted(str(k) for k in sec if k != "jobs")]
    v = sec.get("jobs", DEFAULT_JOBS)
    if not (isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_JOBS):
        out.append(f"ci_runners.jobs in {env_file} is a whole number from 0 to {MAX_JOBS} (job pods at a time; "
                   f"0 runs none). Found: {v!r}")
    return out


def _docs(code_dir, rel):
    return [d for d in yaml.safe_load_all((Path(code_dir) / rel).read_text()) if isinstance(d, dict)]


def _containers(doc):
    spec = (doc.get("spec") or {}).get("template", {}).get("spec") or {}
    return spec.get("containers") or [], spec.get("initContainers") or []


def _job_sizes(code_dir, section):
    """{(container, section, resource): value} of a job pod's containers:
    CPU and memory from the spawner's arguments (their sizing variables),
    ephemeral storage from job-pod.yaml."""
    dep = next(d for d in _docs(code_dir, ALWAYS_ON[0]) if d.get("kind") == "Deployment")
    spawner = next(c for c in _containers(dep)[0] if c.get("name") == "runner-spawner")
    args = dict(a.split("=", 1) for a in spawner.get("args") or [] if "=" in a)
    out = {k: value(section, args[flag]) for k, flag in JOB_ARGS.items()}
    job = next(d for d in _docs(code_dir, JOB_POD) if d.get("kind") == "Job")
    regular, init = _containers(job)
    for c in regular + init:
        for s in ("requests", "limits"):
            out[(c["name"], s, "ephemeral-storage")] = (c.get("resources") or {}).get(s, {}).get("ephemeral-storage")
    return out


def _resource(c, section, s, r):
    v = (c.get("resources") or {}).get(s, {}).get(r)
    if v is None:
        return None
    return value(section, v) if "${sizing_" in str(v) else v


def _pod_total(doc, section, s, r):
    """A pod's s.r as Kubernetes counts it: the containers' and sidecars'
    sum, or the largest plain init container if that is more."""
    regular, init = _containers(doc)
    q = memory_mib if r != "cpu" else cpu_milli
    total = sum(q(_resource(c, section, s, r) or 0) or 0 for c in regular + [i for i in init if i.get(
        "restartPolicy") == "Always"])
    plain = [q(_resource(c, section, s, r) or 0) or 0 for c in init if c.get("restartPolicy") != "Always"]
    return max([total] + plain)


def mainbus_ci_flux_variables(env, code_dir):
    # A code without the component (the tests' sizing fixture) has no CI
    # variables to give.
    if not all((Path(code_dir) / rel).is_file() for rel in (JOB_POD, *ALWAYS_ON)):
        return {}
    section = section_of(env).get(DIR, {}) if isinstance(section_of(env), dict) else {}
    section = {DIR: section} if section else {}
    n = jobs(env)
    js = _job_sizes(code_dir, section)
    per_job = {
        ("requests", "cpu"): sum(cpu_milli(js[(c, "requests", "cpu")]) for c in ("job", "buildkit")),
        ("requests", "memory"): sum(memory_mib(js[(c, "requests", "memory")]) for c in ("job", "buildkit")),
        ("limits", "memory"): sum(memory_mib(js[(c, "limits", "memory")]) for c in ("job", "buildkit")),
        ("requests", "ephemeral-storage"): sum(memory_mib(js[(c, "requests", "ephemeral-storage")])
                                               for c in ("job", "buildkit")),
        ("limits", "ephemeral-storage"): sum(memory_mib(js[(c, "limits", "ephemeral-storage")])
                                             for c in ("job", "buildkit")),
    }
    always = {k: 0.0 for k in per_job}
    for rel in ALWAYS_ON:
        for d in _docs(code_dir, rel):
            if d.get("kind") == "Deployment":
                for (s, r) in always:
                    always[(s, r)] += _pod_total(d, section, s, r)
    tot = {k: n * per_job[k] + always[k] for k in per_job}
    return {
        "ci_jobs": str(n),
        "ci_quota_requests_cpu": f"{int(round(tot[('requests', 'cpu')]))}m",
        "ci_quota_requests_memory": f"{int(round(tot[('requests', 'memory')]))}Mi",
        "ci_quota_limits_memory": f"{int(round(tot[('limits', 'memory')]))}Mi",
        "ci_quota_requests_ephemeral_storage": f"{int(round(tot[('requests', 'ephemeral-storage')]))}Mi",
        "ci_quota_limits_ephemeral_storage": f"{int(round(tot[('limits', 'ephemeral-storage')]))}Mi",
        "ci_quota_pods": str(n + len(ALWAYS_ON) + 1),
    }


class FilterModule:
    def filters(self):
        return {"mainbus_ci_flux_variables": mainbus_ci_flux_variables, "mainbus_ci_problems": mainbus_ci_problems,
                "mainbus_ci_private_peers": mainbus_ci_private_peers}
