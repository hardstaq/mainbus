"""The kubelet's reservations and memory eviction (environment.yml's kubelet
section; https://docs.hardstaq.com/mainbus/environments.html#the-kubelet-section), as filters: pure
functions of their arguments, no Ansible state.

mainbus_kubelet_problems judges the section: its shape, each quantity's
form, the soft eviction above the hard one, and, where the node's size is
known, that the reservations leave the node most of itself. Read by
ansible/inventory/group_vars/all.yml (mainbus_env_problems, with the node
size of the libvirt section) and by the rke2_server role (with the size the
node's own facts report, which is the only size an hcloud environment has).

mainbus_kubelet_reserved is what a section takes off a node's capacity.
mainbus_kubelet_fit says whether the pods a running node holds still fit
the Allocatable the reservations leave, as the kubelet admits them again
when it restarts with them: the rke2_server role refuses the restart of a
node where they do not, since the kubelet would reject the pods that no
longer fit (OutOfcpu, OutOfmemory) instead of keeping them.
mainbus_kubelet_memory_fit says whether the memory the node uses now fits
the pods' cgroup limit, the hard eviction of the pods' Allocatable and the
soft eviction threshold the restart sets,
which requests alone do not show; the role refuses that restart too.
"""

from __future__ import annotations

import re

# Each section and its keys, all required (the required keys of
# group_vars name a missing one; here only what is there is judged).
KUBELET_KEYS = {
    "system_reserved": ("cpu", "memory"),
    "kube_reserved": ("cpu", "memory"),
    "eviction": ("hard_memory", "soft_memory", "soft_grace_seconds", "max_pod_grace_seconds"),
}
# One form each, so what the kubelet's configz shows back is the same
# string (its flags keep the quantities as written): CPU in millicores,
# memory in Mi or Gi.
KUBELET_CPU = re.compile(r"[1-9][0-9]*m")
KUBELET_MEMORY = re.compile(r"([1-9][0-9]*)(Mi|Gi)")
# What the reservations may take of a node at most: a quarter of its CPU,
# and of its memory with the hard eviction threshold, which Allocatable
# subtracts too. Far above what a node needs (GKE's own formula reserves
# about 2.2 GiB of 12 and 90m of 6 cores); a value past it is a typo, like
# 1Gi written as 10Gi.
KUBELET_MAX_PERCENT = 25


def _mib(quantity):
    m = KUBELET_MEMORY.fullmatch(str(quantity))
    return int(m[1]) * (1024 if m[2] == "Gi" else 1) if m else None


def _milli(quantity):
    return int(str(quantity)[:-1]) if KUBELET_CPU.fullmatch(str(quantity)) else None


def _whole(value, least):
    return isinstance(value, int) and not isinstance(value, bool) and value >= least


def _cpu_m(value):
    """A Kubernetes CPU quantity as the API writes it (6, 5700m) in millicores."""
    v = str(value)
    return float(v[:-1]) if v.endswith("m") else float(v) * 1000


def _memory_mib(value):
    """A Kubernetes memory quantity as the API writes it (12016268Ki, 512Mi, 1Gi, bytes) in MiB."""
    v = str(value)
    units = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024, "Ti": 1024 * 1024,
             "k": 1000 / 2**20, "M": 10**6 / 2**20, "G": 10**9 / 2**20}
    for suffix in sorted(units, key=len, reverse=True):
        if v.endswith(suffix):
            return float(v[:-len(suffix)]) * units[suffix]
    return float(v) / 2**20


def mainbus_kubelet_problems(env, env_file, node=None):
    """Each problem with its fix. node is the node's size, {cpu_m, memory_mib}
    (its facts on a node); without it, the libvirt section's node size
    when it has one, else no size check."""
    kubelet = (env or {}).get("kubelet")
    if kubelet is None:
        return []
    where = f'kubelet in {env_file} (https://docs.hardstaq.com/mainbus/environments.html#the-kubelet-section)'
    if not isinstance(kubelet, dict) or set(kubelet) - set(KUBELET_KEYS):
        return [f"{where} has the sections {', '.join(KUBELET_KEYS)} and no other. Found: {kubelet}"]
    out = []
    for section, keys in KUBELET_KEYS.items():
        value = kubelet.get(section)
        if value is not None and (not isinstance(value, dict) or set(value) - set(keys)):
            out.append(f"kubelet.{section} in {env_file} has the keys {', '.join(keys)} and no other. Found: {value}")
    if out:
        return out
    get = {f"{s}.{k}": (kubelet.get(s) or {}).get(k) for s, keys in KUBELET_KEYS.items() for k in keys}
    for key in ("system_reserved.cpu", "kube_reserved.cpu"):
        if get[key] is not None and _milli(get[key]) is None:
            out.append(f"kubelet.{key} in {env_file} is CPU in millicores, like 200m. Found: {get[key]}")
    for key in ("system_reserved.memory", "kube_reserved.memory", "eviction.hard_memory", "eviction.soft_memory"):
        if get[key] is not None and _mib(get[key]) is None:
            out.append(f"kubelet.{key} in {env_file} is memory in Mi or Gi, like 512Mi or 1Gi. Found: {get[key]}")
    for key in ("eviction.soft_grace_seconds", "eviction.max_pod_grace_seconds"):
        # 0 for max_pod_grace_seconds would kill a pod evicted at the soft
        # threshold at once (the kubelet's eviction manager takes it as the
        # grace period itself), which is what the soft threshold is there
        # to avoid.
        if get[key] is not None and not _whole(get[key], 1):
            out.append(f"kubelet.{key} in {env_file} is a whole number of seconds of at least 1. Found: {get[key]}")
    hard, soft = _mib(get["eviction.hard_memory"]), _mib(get["eviction.soft_memory"])
    if hard is not None and soft is not None and soft <= hard:
        out.append(f"kubelet.eviction.soft_memory in {env_file} must be above hard_memory: the soft threshold"
                   f" evicts with a grace period before the hard one evicts at once. Found: soft {get['eviction.soft_memory']},"
                   f" hard {get['eviction.hard_memory']}")
    if out:
        return out
    if node is None:
        lv = ((env or {}).get("libvirt") or {}).get("node") or {}
        if _whole(lv.get("vcpus"), 1) and _whole(lv.get("memory_mib"), 1):
            node = {"cpu_m": lv["vcpus"] * 1000, "memory_mib": lv["memory_mib"], "what": "libvirt.node"}
    if not node:
        return []
    # From Jinja the sizes may arrive as strings.
    node = dict(node, cpu_m=float(node.get("cpu_m") or 0), memory_mib=float(node.get("memory_mib") or 0))
    if node["cpu_m"] <= 0 or node["memory_mib"] <= 0:
        return [f"{where}: the size of {node.get('what', 'the node')} is not known (its facts report"
                f" {int(node['cpu_m'])}m of CPU and {int(node['memory_mib'])}Mi of memory), so the"
                f" reservations cannot be judged against it."]
    cpu =[_milli(get[k]) for k in ("system_reserved.cpu", "kube_reserved.cpu")]
    mem = [_mib(get[k]) for k in ("system_reserved.memory", "kube_reserved.memory", "eviction.hard_memory")]
    what = node.get("what", "the node")
    if None not in cpu and sum(cpu) * 100 > node["cpu_m"] * KUBELET_MAX_PERCENT:
        out.append(f"{where} reserves {sum(cpu)}m of CPU, more than {KUBELET_MAX_PERCENT}% of the"
                   f" {int(node['cpu_m'])}m of {what}. Lower system_reserved.cpu and kube_reserved.cpu.")
    if None not in mem and sum(mem) * 100 > node["memory_mib"] * KUBELET_MAX_PERCENT:
        out.append(f"{where} takes {sum(mem)}Mi of memory from Allocatable (both reservations and the hard"
                   f" eviction threshold), more than {KUBELET_MAX_PERCENT}% of the {int(node['memory_mib'])}Mi"
                   f" of {what}. Lower them.")
    return out


def mainbus_kubelet_reserved(kubelet):
    """What a judged kubelet section takes off a node's capacity:
    {cpu_m, memory_mib}, both reservations, and for memory the hard
    eviction threshold too (Allocatable's arithmetic)."""
    k = kubelet or {}
    sys_r, kube_r, ev = k.get("system_reserved") or {}, k.get("kube_reserved") or {}, k.get("eviction") or {}
    return {"cpu_m": (_milli(sys_r.get("cpu")) or 0) + (_milli(kube_r.get("cpu")) or 0),
            "memory_mib": sum(_mib(v) or 0 for v in (sys_r.get("memory"), kube_r.get("memory"), ev.get("hard_memory")))}


def mainbus_kubelet_fit(node, pods, reserved):
    """Whether the pods bound to a running node fit what Allocatable will be.

    node: the Node object (kubectl get node -o json); pods: the pods bound
    to it (kubectl get pods -A --field-selector spec.nodeName=<node> -o
    json, its items or the list); reserved: {cpu_m, memory_mib}, what the
    reservations and the hard eviction threshold take off the capacity.
    Pods that ended (Succeeded, Failed) hold nothing. A pod's request is
    what the kubelet admits it by: the larger of its biggest init container
    and its containers together, plus its overhead. Returns the
    arithmetic and the verdict, which the role prints in its refusal."""
    capacity = (node or {}).get("status", {}).get("capacity") or {}
    items = pods.get("items", []) if isinstance(pods, dict) else (pods or [])
    req = {"cpu_m": 0.0, "memory_mib": 0.0}
    for pod in items:
        if (pod.get("status") or {}).get("phase") in ("Succeeded", "Failed"):
            continue
        spec = pod.get("spec") or {}
        for res, conv in (("cpu", _cpu_m), ("memory", _memory_mib)):
            key = "cpu_m" if res == "cpu" else "memory_mib"

            def of(c):
                v = ((c.get("resources") or {}).get("requests") or {}).get(res)
                return conv(v) if v is not None else 0.0
            main = sum(of(c) for c in spec.get("containers") or [])
            init = max([of(c) for c in spec.get("initContainers") or []] or [0.0])
            over = (spec.get("overhead") or {}).get(res)
            req[key] += max(main, init) + (conv(over) if over is not None else 0.0)
    cap = {"cpu_m": _cpu_m(capacity.get("cpu", 0)), "memory_mib": _memory_mib(capacity.get("memory", 0))}
    alloc = {k: cap[k] - float(reserved.get(k, 0)) for k in cap}
    return {"capacity": {k: round(v) for k, v in cap.items()},
            "allocatable": {k: round(v) for k, v in alloc.items()},
            "requested": {k: round(v) for k, v in req.items()},
            "free": {k: round(alloc[k] - req[k]) for k in cap},
            "fits": all(req[k] <= alloc[k] for k in cap) and cap["cpu_m"] > 0 and cap["memory_mib"] > 0}


def _meminfo_mib(text):
    """/proc/meminfo as {field: MiB} (its values are in kB, which is KiB)."""
    out = {}
    for line in str(text or "").splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[name.strip()] = int(parts[0]) / 1024
    return out


def _stat_bytes(text, key):
    for line in str(text or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == key and parts[1].isdigit():
            return int(parts[1])
    return None


def mainbus_kubelet_memory_fit(node, meminfo, kubepods_current, kubepods_stat, kubelet):
    """Whether the memory a running node uses now fits what the restart
    with the reservations sets, which the requests (mainbus_kubelet_fit)
    do not show: pods may use more than they request.

    node: the Node object; meminfo: /proc/meminfo; kubepods_current and
    kubepods_stat: memory.current and memory.stat of the pods' cgroup
    (/sys/fs/cgroup/kubepods.slice); kubelet: the judged kubelet section.
    Working sets as the kubelet counts them, use less inactive_file: the
    node's from /proc/meminfo (MemTotal less MemFree, as runc reads the
    root cgroup on cgroup v2), the pods' from their cgroup. Two limits
    follow the restart: the pods' cgroup gets the capacity less both
    reservations as its memory.max, and the kernel reclaims or OOM-kills
    inside it when the pods hold more; the eviction manager evicts once
    memory.available, the capacity less the node's working set, stays
    under soft_memory for its grace period. With enforce-node-allocatable
    at its default (pods) the kubelet also watches allocatableMemory.available,
    the pods' cgroup limit less their working set, against hard_memory
    with no grace period (addAllocatableThresholds): the pods are evicted
    at once when they hold hard_memory or less under that limit, so their
    working set must stay under the limit less hard_memory, which is the
    memory Allocatable mainbus_kubelet_fit computes. Unreadable input
    does not fit. Returns the arithmetic and the verdict, which the role prints in
    its refusal."""
    capacity = _memory_mib(((node or {}).get("status", {}).get("capacity") or {}).get("memory", 0))
    k = kubelet or {}
    reserved = sum(_mib((k.get(s) or {}).get("memory")) or 0 for s in ("system_reserved", "kube_reserved"))
    soft = _mib((k.get("eviction") or {}).get("soft_memory")) or 0
    hard = _mib((k.get("eviction") or {}).get("hard_memory")) or 0
    info = _meminfo_mib(meminfo)
    current = str(kubepods_current or "").strip()
    inactive = _stat_bytes(kubepods_stat, "inactive_file")
    known = ({"MemTotal", "MemFree", "Inactive(file)"} <= set(info) and current.isdigit()
             and inactive is not None and capacity > 0)
    node_ws = info.get("MemTotal", 0) - info.get("MemFree", 0) - info.get("Inactive(file)", 0)
    pods_ws = (int(current) - inactive) / 2**20 if known else 0.0
    limit = capacity - reserved
    hard_line = limit - hard
    available = capacity - node_ws
    return {"capacity_mib": round(capacity), "pods_limit_mib": round(limit), "pods_working_set_mib": round(pods_ws),
            "pods_hard_eviction_mib": round(hard_line), "hard_eviction_mib": round(hard),
            "available_mib": round(available), "soft_eviction_mib": round(soft), "known": known,
            "fits": known and pods_ws <= limit and pods_ws < hard_line and available > soft}


class FilterModule:
    def filters(self):
        return {
            "mainbus_kubelet_problems": mainbus_kubelet_problems,
            "mainbus_kubelet_fit": mainbus_kubelet_fit,
            "mainbus_kubelet_memory_fit": mainbus_kubelet_memory_fit,
            "mainbus_kubelet_reserved": mainbus_kubelet_reserved,
        }
