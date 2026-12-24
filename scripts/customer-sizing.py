#!/usr/bin/env python3
"""The starting node size of a customer's installation, from the sizing
interview (examples/sizing-interview.yaml). A starting point: horizontal scaling
later is normal; this says where to begin and when to grow.

    uv run python scripts/customer-sizing.py INTERVIEW.yaml [--json] [--audience customer]
    uv run python scripts/customer-sizing.py - < INTERVIEW.yaml
    uv run python scripts/customer-sizing.py --interactive [--all] [--save FILE] [--json]
        (mainbus sizing --input INTERVIEW.yaml, or mainbus sizing for the questions)

INTERVIEW is YAML or JSON, every field optional: the template with every
field, its default and its meaning is examples/sizing-interview.yaml.
A number may be rough: 200, "~200", "1.5k", or a range "100-200" (or
{low: 100, high: 200}), sized on its high end. --interactive asks the
questions on the terminal (Enter keeps the default; a section is skipped
when its first answer says there is nothing in it; --all also asks the
operator's own settings) and --save writes the answers given, also when
the interview is cut short.

Prints a Markdown report to stdout: a summary that can go to the customer
after a read, then the operator's appendix (inputs and defaults, demand,
the checks on each node type, storage, the sign-in rush, how sure each
number is). --audience customer prints the summary alone; --json the whole
result as JSON. Exit 2 on invalid input, with the field named on stderr.

Reads only the interview; talks to no cluster and no API. Every
coefficient is in COEF, COMPONENTS and NODE_TYPES below, with its source:
update them there after a measurement on your own installation.
"""

import argparse
import copy
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
GB_PER_GIB = 2**30 / 1e9

# >>> Coefficients: update here after a measurement >>>
# Sources are repository paths, the load tests' own results (kept outside
# this repository). "lab" is a local installation: VMs on one workstation,
# 3 nodes of 4 vCPU / 12 GiB or 6 vCPU. Every
# figure here comes from it: confirm on the target hardware.
# The platform modelled: Grafana and Prometheus at 2 replicas
# (https://docs.hardstaq.com/mainbus/replication.html),
# the platform database at 3072 MiB, the VPN resolver, and the kubelet's
# reservations (environment.yml's kubelet section).
COEF = {
    # Nodes. Every node is an RKE2 server: control plane, etcd and workloads
    # (examples/environments/hcloud-sample/inventory/environment.yml,
    # rke2_servers); three is the minimum (ADR-0015, etcd quorum), and
    # with all nodes etcd members the count stays odd.
    "min_nodes": 3,
    "max_nodes": 9,
    # 8 GB types are too small: the lab uses 7.5 to 9.5 GiB per node
    # (ADR-0038, "Type and place").
    "min_node_ram_gb": 16,
    # A node disk at least the node snapshot's disk-size, 80 GB today
    # (ansible/filter_plugins/mainbus_hcloud_nodes.py).
    "min_node_disk_gb": 80,
    # The part of a node's RAM the OS sees (kernel and firmware keep the
    # rest; an assumption, about 15.2 GiB of a 16 GB server).
    "visible_memory_fraction": 0.95,
    # What the OS, kubelet and containerd use outside every pod: an
    # assumption, GKE's CPU formula and a flat memory share. Review it
    # against your nodes. The use checks take it off the capacity; the scheduler does not
    # see it, but the kubelet's reservations below, which the requests
    # checks take off.
    "system_cpu_m": lambda vcpu: (60 + 10 * min(max(vcpu - 1, 0), 1) + 5 * min(max(vcpu - 2, 0), 2)
                                  + 2.5 * max(vcpu - 4, 0)),
    "system_memory_mib": lambda mib: 768 + 0.04 * mib,
    # The kubelet section of environment.yml (required;
    # https://docs.hardstaq.com/mainbus/environments.html#the-kubelet-section),
    # the samples' values: system_reserved 100m / 512Mi, kube_reserved
    # 200m / 1Gi, hard_memory 500Mi. Allocatable, what the scheduler
    # places requests against, is the capacity less both reservations
    # (CPU) and less both and hard_memory (memory); the pods' cgroup is
    # the capacity less both.
    "kubelet_reserved_cpu_m": 300,
    "kubelet_reserved_memory_mib": 1536,
    "kubelet_eviction_hard_memory_mib": 500,
    # Longhorn's instance-manager requests 12% of each node's Allocatable CPU, and a
    # live engine upgrade starts a second one: another 12% free on the
    # node, checked on the fullest node (platform/longhorn/helmrelease.yaml,
    # README.md "Resources": an upgrade stops at a node with 5505m of
    # 6000m requested, where 720m more is refused).
    "longhorn_im_cpu_share": 0.12,
    "longhorn_upgrade_cpu_share": 0.12,
    # Requests are not spread evenly: the fullest node held 1.16x the mean
    # (https://docs.hardstaq.com/mainbus/replication.html#capacity-with-one-node-down:
    # 3170m of 8185m on three) and 1.10x (5995m of 16280m).
    "request_imbalance": 1.15,
    # Instance-manager CPU of the customer's databases: their writes and
    # reads go through Longhorn like the platform's (an assumption, 15% of
    # the databases' CPU; the load tests drive instance-manager by Git and
    # the registry only, their sizing model's "storage").
    "longhorn_im_cpu_per_db_cpu": 0.15,
    # Headroom on use at the peak. With every node up: CPU at most 80% and
    # memory 85% of what is left after the system (the numbers are lab
    # only; a spike must not saturate a node, as at 300 people on 4 vCPU
    # in a load test). With one node down
    # (ADR-0032, maintenance or a failure, for hours): CPU 100%, memory 95%.
    "cpu_target": 0.80,
    "memory_target": 0.85,
    "cpu_target_degraded": 1.00,
    "memory_target_degraded": 0.95,
    # The platform's requests, measured on the 4 vCPU lab with one
    # Prometheus and one Grafana: about 8490m CPU and 18.9 GiB
    # (https://docs.hardstaq.com/mainbus/replication.html#how-the-replicas-are-spread).
    # Added from the manifests (not measured): a second Prometheus at
    # 100m / 768Mi (the first one from 512Mi to 768Mi) and its config
    # reloader 5m / 32Mi (+105m, +1056Mi); Grafana at two replicas of 100m /
    # 384Mi with three sidecars of 10m / 64Mi each, from one of 50m (+180m,
    # +576Mi); the VPN resolver's two pods of 20m / 32Mi (+40m, +64Mi); so
    # 2715m + 325m and 10856Mi + 1696Mi in the install part below. Split
    # into once per installation and per node (MainBus DaemonSets 95m /
    # 656Mi, RKE2's static and system pods about 1350m / 2.2 GiB, the last
    # from RKE2's chart defaults, low confidence); instance-manager's 12%
    # (480m on 4 vCPU) is per node type, below. Each component's own request
    # is in COMPONENTS; the rest of the measured sum is "other" (Jobs,
    # sidecars). The same lab on 6 vCPU requested about 11.7 cores, 2.5 more
    # than this predicts. The platform
    # requests the average load of 50 people, from
    # its manifests: the authentik server 400m / 768Mi and its worker 150m
    # (from 100m / 384Mi and 50m), each database instance 350m (from 250m),
    # Forgejo 200m (from 100m), the Pooler 96Mi (from 32Mi), Grafana 50m /
    # 640Mi per pod (from 100m / 384Mi): +1100m and +1408Mi once per
    # installation; per node Traefik 100m (from 5m) and Alloy 60m / 512Mi
    # (from 50m / 192Mi): +105m and +320Mi.
    "platform_requests_install_cpu_m": 4140,
    "platform_requests_install_memory_mib": 13960,
    "platform_requests_node_cpu_m": 1550,
    "platform_requests_node_memory_mib": 3176,
    # db.memory_mib: requests equal limits (platform/db/cluster.yaml); 1024
    # in the measured sums above (the lab's), 3072 for a customer
    # installation: every connection busy at once fits with a
    # fifth to spare (the hcloud sample, platform/db/README.md "Memory per
    # connection", https://docs.hardstaq.com/mainbus/environments.html).
    "db_memory_mib_default": 1024,
    "db_memory_mib": 3072,
    "db_instances": 3,
    # The reference company of the load test model, assumed values:
    # 300 people, 170 of them use Git; about 11 sign-ins per person per day
    # (password 0.03/s, SSO 0.15/s, kubectl 0.05/s in the normal peak hour,
    # 4 peak hours a day, the model's day_peak_hours) and about
    # 10 pushes per Git user per day (git.push 0.12/s).
    "ref_people": 300,
    "ref_git_share": 170 / 300,
    "ref_signins_per_person_day": 11,
    "ref_pushes_per_developer_day": 10,
    "ref_repo_mb": 100,
    # The platform database's load at the reference, by source (the load
    # tests' platform-db driver, 6.56 at 300 people): sign-ins 2.27, Git (api,
    # web, write, push, registry) about 2.9, passwords 1.42.
    "db_driver_shares": {"signin": 0.35, "git": 0.44, "people": 0.21},
    # Traefik's driver is every request it carries at the peak: 651.65
    # ops/s for 300 people, of which about 600 are the reference app
    # (Ledger, app.read 285/s and app.write 15/s at 1x, twice at the
    # peak) and about 0.17 per person the platform itself.
    "platform_http_per_person": 0.172,
    "app_http_per_person": 2.0,
    # Memory stayed flat from 50 to 300 people (measured in load tests). Beyond 300 at the
    # peak Prometheus series, Loki streams and kube-apiserver's caches still
    # grow: 4 MiB per person past the measured range (an assumption).
    "memory_per_person_above_measured_mib": 4,
    "measured_people": (50, 300),
    # Sign-in: about 1.85 CPU s per password sign-in across the stack
    # (platform/authentik/README.md),
    # and 1.25 to 2.5 sign-ins/s per authentik server pod (2.5/s on two
    # pods with no errors, 5/s with 27%): 1.25 to be safe. Two web workers
    # per pod at most today: the database's connection budget
    # (platform/db/README.md). A rush that needs more pods gets them in the
    # demand, with a warning: the budget must grow first.
    "signin_cpu_s": 1.85,
    "signins_per_server_pod": 1.25,
    "authentik_server_pods": 2,
    # Customer apps. Every pod pays some overhead outside its own requests
    # (kubelet, the pause container, its logs through Alloy): an
    # assumption. A container without requests gets the namespace's
    # LimitRange default, 50m / 128Mi (examples/environments/*/inventory/
    # environment.yml customer_namespaces.container), the floor of each
    # pod. Fragmentation: what packing leaves unused, worse with big pods
    # (an assumption).
    "pod_overhead_cpu_m": 5,
    "pod_overhead_memory_mib": 30,
    "container_default_cpu_m": 50,
    "container_default_memory_mib": 128,
    "shape_fragmentation": {"monolith": 1.15, "mixed": 1.10, "microservices": 1.05},
    "shape_by_services": ((3, "monolith"), (15, "mixed")),
    # When the customer gives only one of CPU and memory, the other at
    # 4 GiB per core (a common server ratio; an assumption).
    "app_gib_per_core": 4,
    # Apps the customer has but cannot size, or may have (apps.present
    # unknown): a small set, so the size is not for an empty cluster (an
    # assumption, to be replaced by the customer's figures).
    "apps_assumed": {"cpu_cores": 2, "memory_gib": 8, "storage_gb": 20},
    # Storage. Longhorn keeps 15% of each data disk free
    # (storageMinimalAvailablePercentage) and ext4 reserves 5%
    # (platform/longhorn/helmrelease.yaml).
    "longhorn_free_share": 0.15,
    "ext4_reserved_share": 0.05,
    # Longhorn also caps what a disk may promise, the claims' full sizes:
    # the disk less its reserve (30%, Longhorn's default) times
    # storageOverProvisioningPercentage (200; platform/longhorn/README.md,
    # "Disk space"). 1.4 of the disk, so the real space above decides; at
    # Longhorn's default 100 it was 0.7, under the 0.8 sized for. mainbus test
    # holds these to the HelmRelease.
    "longhorn_reserved_share": 0.30,
    "longhorn_overprovisioning": 2.0,
    # The platform's own volumes, logical GiB, the samples' sizes
    # (examples/environments/libvirt-sample/inventory/environment.yml):
    # Prometheus 2 x 10 (two replicas, a volume each), Loki 10, the platform DB
    # 3 x (5 + 2 WAL), Vaultwarden 1, Alertmanager 2 x 1, the mail queue
    # 2 x 1. Forgejo's is from git.
    "platform_volumes_gib": {"prometheus": 20, "loki": 10, "platform-db": 21, "vaultwarden": 1,
                             "alertmanager": 2, "mail-queue": 2},
    "forgejo_min_gib": 10,
    "repo_history_factor": 1.5,
    "db_wal_gib": 2,
    # Hetzner Volumes per node
    # (https://docs.hardstaq.com/mainbus/hcloud.html): data 100 GB,
    # images 40 GB by default, 10 to 10240 GB, never grown on a running
    # node. A lab node held 13 to 17 GiB of images after a day
    # (https://docs.hardstaq.com/mainbus/environments.html); about 0.5
    # GiB more per customer service (an assumption). The 10 GB seed
    # Volume is deleted after the first boot
    # (https://docs.hardstaq.com/mainbus/hcloud.html), so it is not in
    # the price.
    "data_volume_default_gb": 100,
    "images_volume_default_gb": 40,
    "images_platform_gib": 17,
    "images_per_service_gib": 0.5,
    "images_margin": 1.5,
    # Prices, net EUR per month (ADR-0038, "Cost per month"): they
    # change, so confirm with Hetzner's current price
    # list before quoting. A Volume 0.0572 EUR per GB (a third-party page); the LB11,
    # the Floating IPv4, the Object Storage base and the snapshot once.
    "volume_eur_per_gb": 0.0572,
    "fixed_eur": {"LB11": 7.49, "Floating IPv4": 3.00, "Object Storage base": 6.49, "snapshot": 0.03},
}

# The platform's components at the peak, measured in load tests of 50 and
# 300 people on the local lab: CPU of the busiest pod at the
# peak (the highest 5 minute mean of the Monday storm and the release day),
# memory the working set. The load tests mark most CPU fits low confidence.
#   scope    install: `pods` pods in the installation; node: one per node,
#            and its load spreads over the nodes (measured on 3)
#   driver   people: people at the peak; signin: people x sign-ins per
#            person / the reference's; git: Git users x pushes (people
#            equivalents); db: the platform database's mix of sign-ins,
#            Git and people (COEF db_driver_shares); http: Traefik's
#            requests per second; fixed
#   cpu      ((x1, m1), (x2, m2)): the busiest pod's CPU (millicores) at two
#            values of the driver; a straight line through them
#   mem      MiB per pod
#   req      the CPU request per pod (the manifests: the average load
#            of 50 people). An
#            installation sized for its company requests about its use
#            (environment.yml's resources section, the load tests' sizing), so the
#            request counted is the larger of the two. "im": 12% of the
#            node's Allocatable; "primary": CloudNativePG gives every instance the
#            primary's resources.
# The pods are the platform's replicas (ADR-0032), not the load tests' pod counts.
REF_NODES = 3
COMPONENTS = [
    # name, scope, pods, driver, cpu points, mem, req, confidence and note
    ("authentik server", "install", 2, "signin", ((50, 130), (300, 758)), 815, 400, "low",
     "the peak fit predates the burst line; more pods when the sign-in rush needs them"),
    # The load tests saw 4 worker pods (583m busiest each); the platform runs 2, so the
    # work of 4 on 2 (platform/authentik/README.md: 0.6 to 0.9 core each).
    ("authentik worker", "install", 2, "signin", ((50, 301), (300, 1166)), 421, 150, "low", ""),
    # The primary measured 1.2 to 1.9 cores at 300 people
    # (the load tests); their fit 911m, r2 0.32.
    ("platform database primary", "install", 1, "db", ((50, 249), (300, 1500)), COEF["db_memory_mib"], 350, "low",
     "memory is db.memory_mib (requests equal limits)"),
    ("platform database replicas", "install", COEF["db_instances"] - 1, "fixed", ((50, 40), (300, 40)),
     COEF["db_memory_mib"], "primary", "low", "replay the WAL; an assumption from their idle"),
    ("database backup sidecar", "install", COEF["db_instances"], "db", ((50, 11), (300, 33)), 98, 10, "low", ""),
    ("database pooler", "install", 2, "db", ((50, 39), (300, 109)), 74, 50, "low", ""),
    # The load tests' 1242Mi at 300 people is censored at the 1248Mi limit, and its
    # 1568Mi comes from a phantom series, an OOM-killed container; measured peaks were
    # 1152Mi. 1568 is kept as a conservative choice, under the 2Gi limit.
    ("Forgejo", "install", 1, "git", ((50, 187), (300, 979)), 1568, 210, "low",
     "single replica; OOM killed at 3.5x the 300-person load"),
    # Two Prometheus replicas, each taking all of Alloy's
    # writes, so each the one measured in load tests; two Grafana replicas, each
    # counted as the one measured (conservative: they share the load).
    ("Prometheus", "install", 2, "people", ((50, 81), (300, 207)), 960, 105, "ok",
     "two replicas, each with every series"),
    ("Grafana", "install", 2, "people", ((50, 18), (300, 64)), 1130, 80, "ok", "with its three sidecars"),
    ("Loki", "install", 1, "people", ((50, 33), (300, 169)), 353, 100, "low", "ingestion volume not measured"),
    ("Alertmanager and metrics operators", "install", 1, "fixed", ((50, 8), (300, 8)), 378, 60, "ok", ""),
    ("CoreDNS", "install", 2, "people", ((50, 5), (300, 13)), 55, 100, "low", ""),
    ("Flux controllers", "install", 1, "fixed", ((50, 45), (300, 45)), 860, 360, "ok", "five controllers together"),
    ("operators and cert-manager", "install", 1, "fixed", ((50, 13), (300, 13)), 680, 130, "ok", ""),
    # vpn-dns (platform/vpn-dns): two CoreDNS pods for the
    # VPN clients; not load tested, its request as its use.
    ("VPN resolver", "install", 2, "fixed", ((50, 20), (300, 20)), 32, 20, "none",
     "vpn-dns; not load tested"),
    ("Vaultwarden", "install", 1, "fixed", ((50, 10), (300, 10)), 48, 50, "none", "sign-in and sync not load tested"),
    ("small services", "install", 1, "fixed", ((50, 45), (300, 45)), 580, 200, "ok",
     "Headlamp, MainBus UI, wg-portal, mail relay, backup gateway"),
    ("Traefik", "node", 1, "http", ((108.6, 106.5), (651.7, 588.9)), 356, 100, "low", ""),
    ("Alloy", "node", 1, "people", ((50, 38), (300, 71)), 1013, 65, "low", ""),
    # The load tests drive it by Git and the registry (push 1.0, clone_full 5.0,
    # registry 2.0); the customer's databases add COEF's share on top.
    ("Longhorn instance-manager", "node", 1, "git", ((50, 164), (300, 625)), 700, "im", "low",
     "requests 12% of the node's CPU"),
    ("Longhorn manager and CSI", "node", 1, "people", ((50, 17), (300, 31)), 312, 35, "low", ""),
    ("kube-apiserver", "node", 1, "people", ((50, 117), (300, 297)), 1916, 250, "low", ""),
    ("etcd", "node", 1, "people", ((50, 66), (300, 179)), 549, 200, "low", ""),
    # Not sized by the load tests (collect.ignore): Canal, kube-proxy, the
    # controller manager, scheduler, cloud controller, metrics-server.
    ("other RKE2 system pods", "node", 1, "fixed", ((50, 100), (300, 100)), 600, 900, "none",
     "an assumption, not measured"),
]
# The component whose rolling update adds a pod (Forgejo and the database
# do not surge: Recreate and a switchover), and whose pod count follows
# the sign-in rush.
SURGE_COMPONENT = "authentik server"
# authentik's server tops out near 2 cores per pod (two web workers, one
# Python process each): a request above that buys nothing.
SURGE_CPU_CAP_M = 2000
# The platform's requests of the components, to split the measured sums into
# the components' own and the rest ("other": Jobs, sidecars, KubeVirt).
DB_REQ_CPU_M = next(r for name, _, _, _, _, _, r, _, _ in COMPONENTS if name == "platform database primary")
INSTALL_REQ_CPU_M = sum((DB_REQ_CPU_M if r == "primary" else r) * p
                        for _, s, p, _, _, _, r, _, _ in COMPONENTS if s == "install")
NODE_REQ_CPU_M = sum(r for _, s, _, _, _, _, r, _, _ in COMPONENTS if s == "node" and r != "im")

# Node types, x86 only (the node snapshot is x86, ADR-0038). Confirmed in
# the repository: CPX42 and CCX23 (ADR-0038); the other specs are from
# Hetzner's lists, and must be confirmed with Hetzner's
# current server list. Confirm all of them, CPX52's disk and price too.
# name, vCPU, RAM GB, local disk GB, confirmed
NODE_TYPES = {
    ("hcloud", "shared"): [
        ("CPX32", 4, 8, 160, False), ("CPX42", 8, 16, 320, True),
        ("CPX52", 12, 24, 480, False), ("CPX62", 16, 32, 640, False)],
    ("hcloud", "dedicated"): [
        ("CCX13", 2, 8, 80, False), ("CCX23", 4, 16, 160, True), ("CCX33", 8, 32, 240, False),
        ("CCX43", 16, 64, 360, False), ("CCX53", 32, 128, 600, False), ("CCX63", 48, 192, 960, False)],
    # Own hardware or libvirt VMs
    # (https://docs.hardstaq.com/mainbus/environments.html,
    # libvirt.node): any size; these are common steps. No price.
    ("generic", "shared"): [
        ("4 vCPU / 16 GiB", 4, 16, 80, True), ("6 vCPU / 24 GiB", 6, 24, 80, True),
        ("8 vCPU / 32 GiB", 8, 32, 80, True), ("12 vCPU / 48 GiB", 12, 48, 80, True),
        ("16 vCPU / 64 GiB", 16, 64, 80, True), ("24 vCPU / 96 GiB", 24, 96, 80, True),
        ("32 vCPU / 128 GiB", 32, 128, 80, True)],
}
NODE_TYPES[("generic", "dedicated")] = NODE_TYPES[("generic", "shared")]
# Net EUR per month with its Primary IPv4 (ADR-0038).
PRICES = {("CPX42", "hel1"): 59.49, ("CPX42", "nbg1"): 69.99, ("CCX23", "hel1"): 73.49, ("CCX23", "nbg1"): 86.49}
# <<< Coefficients <<<


class InputError(Exception):
    pass


@dataclass
class Field:
    path: str
    default: object  # None: derived, see `derived`
    kind: str        # int, float, bool, str, or a tuple of choices
    help: str
    minimum: float = 0
    maximum: float = math.inf
    derived: str = ""
    operator: bool = False  # the operator's setting: --interactive asks it only with --all


# The interview, in the order --interactive asks it. Every field is
# optional; examples/sizing-interview.yaml lists them all.
FIELDS = [
    Field("customer.name", None, "str", "the customer's name, for the report's title",
          derived="none: the title is \"Starting size\""),
    Field("people.total", 100, "int", "people who will use the platform (accounts, not concurrent)", 1, 100000),
    Field("people.peak_share_percent", 100, "float",
          "share of them working in the same peak hour (lower with shifts or time zones)", 1, 100),
    Field("people.growth_12m_percent", 25, "float",
          "expected growth over 12 months: people, apps, databases, Git", 0, 1000),
    Field("people.signins_per_person_day", 11, "float",
          "sign-ins per person per day (password, single sign-on, kubectl); the reference model has 11", 0, 1000),
    Field("people.signin_rush_minutes", 2, "float",
          "minutes in which the people of the peak hour all sign in on a Monday morning", 0.5, 600),
    Field("git.developers", None, "int", "people who use Git (0 skips the Git questions)", 0, 100000,
          derived=f"{round(COEF['ref_git_share'] * 100)}% of people.total"),
    Field("git.pushes_per_developer_day", 10, "float", "pushes per Git user per day", 0, 1000),
    Field("git.repositories", None, "int", "Git repositories", 0, 1000000, derived="one per developer, at least 10"),
    Field("git.average_repo_mb", 100, "float", "average repository size in MB, history included", 0, 1000000),
    Field("git.registry_gb", 20, "float", "container images in Forgejo's registry, GB", 0, 100000),
    Field("ci.concurrent_jobs", 0, "int",
          "CI jobs running at once at the peak (0 skips the CI questions)",
          0, 10000),
    Field("ci.cores_per_job", 2, "float", "CPU cores of one CI job", 0.1, 256),
    Field("ci.memory_gib_per_job", 4, "float", "memory of one CI job in GiB", 0.25, 1024),
    Field("ci.in_cluster", True, "bool", "do the CI runners run in this cluster (true) or elsewhere (false)?"),
    Field("apps.present", "unknown", ("unknown", "yes", "no"),
          "does the customer run applications of their own on the platform? (no skips the app questions)"),
    Field("footprint.servers", 0, "int",
          "servers or VMs that run those apps today (0 skips; not what MainBus replaces)", 0, 100000),
    Field("footprint.vcpu_each", 4, "float", "vCPU of each of those servers", 0.5, 1024),
    Field("footprint.ram_gb_each", 16, "float", "RAM of each of those servers, GB", 0.5, 16384),
    Field("footprint.cpu_utilisation_percent", 30, "float", "their CPU use at the peak, percent", 1, 100),
    Field("footprint.memory_utilisation_percent", 60, "float", "their memory use, percent", 1, 100),
    Field("apps.cpu_cores", None, "float", "customer apps: CPU cores they need at the peak, all replicas together",
          0, 10000, derived="from the footprint, from apps.memory_gib (1 core per 4 GiB), "
          f"or {COEF['apps_assumed']['cpu_cores']} assumed when apps.present is yes or unknown; 0 when no"),
    Field("apps.memory_gib", None, "float", "customer apps: memory in GiB, all replicas together", 0, 100000,
          derived="from the footprint, from apps.cpu_cores (4 GiB per core), "
          f"or {COEF['apps_assumed']['memory_gib']} assumed when apps.present is yes or unknown; 0 when no"),
    Field("apps.services", None, "int", "customer apps: distinct services (Deployments, StatefulSets)", 0, 10000,
          derived="5 if there are apps, else 0"),
    Field("apps.replicas_per_service", 2, "int", "replicas per service (2 to survive a node loss)", 1, 100),
    Field("apps.largest_pod_cpu_cores", None, "float", "the largest single pod's CPU cores", 0, 10000,
          derived="the apps' CPU / their pods"),
    Field("apps.largest_pod_memory_gib", None, "float", "the largest single pod's memory in GiB", 0, 100000,
          derived="the apps' memory / their pods"),
    Field("apps.shape", "auto", ("auto", "monolith", "mixed", "microservices"),
          "monolith, mixed or microservices; auto: from the services (up to 3 monolith, up to 15 mixed)",
          derived="auto, from apps.services"),
    Field("apps.peak_requests_per_second", None, "float", "HTTP requests per second to the apps at the peak",
          0, 1000000, derived=f"{COEF['app_http_per_person']:g} per person at the peak if there are apps, else 0"),
    Field("apps.storage_gb", None, "float", "customer apps: persistent volumes in GB, today", 0, 1000000,
          derived=f"{COEF['apps_assumed']['storage_gb']} when the apps are assumed, else 0"),
    Field("apps.storage_growth_percent_year", 30, "float", "growth of that data per year", 0, 1000),
    Field("databases.count", None, "int",
          "PostgreSQL databases for the apps, one CloudNativePG cluster each (0 skips the database questions)",
          0, 1000, derived="1 if there are apps, else 0"),
    Field("databases.size_gb", 10, "float", "size of each database in GB, today", 0, 100000),
    Field("databases.memory_gib", 1, "float", "memory of each database instance in GiB", 0.25, 1000),
    Field("databases.cpu_cores", 0.5, "float", "CPU cores of each database instance at the peak", 0, 1000),
    Field("databases.instances", 2, "int", "instances of each database (2: survives a node loss)", 1, 3),
    Field("availability.tolerate_node_loss", True, "bool",
          "must everything keep running with one node down (maintenance or a failure)?"),
    Field("nodes.provider", "hcloud", ("hcloud", "generic"), "hcloud (Hetzner Cloud) or generic (own hardware, VMs)"),
    Field("nodes.cpu", "shared", ("shared", "dedicated"), "hcloud: shared vCPU (CPX) or dedicated (CCX)"),
    Field("storage.replicas", None, "int", "Longhorn replicas of each volume", 1, 3,
          derived="2 on hcloud, whose Volumes keep 3 copies already; 3 elsewhere, ADR-0015", operator=True),
    Field("nodes.location", "hel1", ("hel1", "nbg1", "fsn1"), "hcloud location, for the prices", operator=True),
    Field("nodes.min_nodes", 3, "int", "fewest nodes to consider: 3, 5, 7 or 9 (every node is an etcd member)",
          3, 9, operator=True),
]
FIELD = {f.path: f for f in FIELDS}
SECTIONS = list(dict.fromkeys(p.split(".")[0] for p in FIELD))

_NUM = r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?"
_ONE = rf"~?\s*({_NUM})\s*([kK]?)"
_RANGE = re.compile(rf"\s*{_ONE}\s*(?:-|to|\.\.)\s*{_ONE}\s*")
_SINGLE = re.compile(rf"\s*{_ONE}\s*")


def _num_text(f, s):
    """A number written by hand: 200, ~200, 1.5k, 2e2; or a range 100-200. (low, high)."""
    def val(n, k):
        return float(n) * (1000 if k else 1)
    m = _RANGE.fullmatch(s)
    if m:
        return val(m[1], m[2]), val(m[3], m[4])
    m = _SINGLE.fullmatch(s)
    if m:
        return val(m[1], m[2]), None
    try:
        return float(s), None
    except ValueError:
        raise InputError(f"{f.path}: a number (200, ~200, 1.5k) or a range (100-200), not {s!r}")


def _one_number(f, v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise InputError(f"{f.path}: {'a whole number' if f.kind == 'int' else 'a number'}, not {v!r}")
    if not math.isfinite(v):
        raise InputError(f"{f.path}: a finite number, not {v!r}")
    if f.kind == "int" and v != int(v):
        raise InputError(f"{f.path}: a whole number, not {v!r}")
    if not f.minimum <= v <= f.maximum:
        raise InputError(f"{f.path}: from {f.minimum:g} to {f.maximum:g}, not {v!r}")
    return int(v) if f.kind == "int" else float(v)


def parse_value(f, v):
    """v as the field's type, or InputError naming the field. Returns
    (value, range): a range (low, high) when one was given, sized on high."""
    if f.kind == "bool":
        if isinstance(v, str) and v.strip().lower() in ("y", "yes", "true", "n", "no", "false"):
            return v.strip().lower() in ("y", "yes", "true"), None
        if not isinstance(v, bool):
            raise InputError(f"{f.path}: true or false, not {v!r}")
        return v, None
    if isinstance(f.kind, tuple):
        # YAML 1.1 reads a bare yes or no as a boolean.
        if isinstance(v, bool) and "yes" in f.kind:
            v = "yes" if v else "no"
        s = v.strip().lower() if isinstance(v, str) else v
        if s not in f.kind:
            raise InputError(f"{f.path}: one of {', '.join(f.kind)}, not {v!r}")
        return s, None
    if f.kind == "str":
        if not isinstance(v, str) or not v.strip():
            raise InputError(f"{f.path}: some text, not {v!r}")
        return v.strip(), None
    rng, shown = None, v
    if isinstance(v, dict):
        if set(v) != {"low", "high"}:
            raise InputError(f"{f.path}: a range is {{low: N, high: M}}, not {v!r}")
        rng = (v["low"], v["high"])
    elif isinstance(v, str):
        low, high = _num_text(f, v)
        rng = (low, high) if high is not None else None
        v = low if high is None else high
    if rng:
        low, high = (_one_number(f, x) for x in rng)
        if low > high:
            raise InputError(f"{f.path}: a range runs from low to high, not {shown!r}")
        return high, (low, high)
    return _one_number(f, v), None


def given_values(raw):
    """The interview's values, flat by path, and the ranges given: unknown
    names and bad values refused, null left out."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise InputError("the interview is a mapping of sections (people, git, apps, ...), "
                         f"not {type(raw).__name__}")
    out, ranges = {}, {}
    for s, body in raw.items():
        if s not in SECTIONS:
            raise InputError(f"{s}: no such section (sections: {', '.join(SECTIONS)})")
        if body is None:
            continue
        if not isinstance(body, dict):
            raise InputError(f"{s}: a mapping of fields, not {body!r}")
        for k, v in body.items():
            path = f"{s}.{k}"
            if path not in FIELD:
                raise InputError(f"{path}: no such field (in {s}: "
                                 f"{', '.join(p.split('.')[1] for p in FIELD if p.startswith(s + '.'))})")
            if v is not None:
                out[path], rng = parse_value(FIELD[path], v)
                if rng:
                    ranges[path] = rng
    return out, ranges


def _note(customer, operator=None):
    return {"customer": customer, "operator": operator or customer}


def complete(given):
    """Every field: given, else its default or derived value. Returns
    (inputs as nested sections, meta): meta has the paths that took a
    default, where each value came from and the notes on what was assumed."""
    v = {f.path: given.get(f.path, f.default) for f in FIELDS}
    src = {f.path: "interview" if f.path in given else ("derived: " + f.derived if f.derived else "default")
           for f in FIELDS}
    notes = []

    def derive(path, val, why):
        v[path] = val
        src[path] = "derived: " + why

    if v["nodes.min_nodes"] % 2 == 0:
        raise InputError(f"nodes.min_nodes: an odd count (3, 5, 7, 9): every node is an etcd member, and an even "
                         f"count adds no quorum, not {v['nodes.min_nodes']}")
    total = v["people.total"]
    if v["git.developers"] is None:
        v["git.developers"] = round(total * COEF["ref_git_share"])
    if v["git.developers"] > total:
        raise InputError(f"git.developers: at most people.total ({total}), not {v['git.developers']}")
    if v["git.repositories"] is None:
        v["git.repositories"] = max(10, v["git.developers"])
    # >>> apps: none, unknown or given >>>
    present = v["apps.present"]
    cpu_g, mem_g = given.get("apps.cpu_cores"), given.get("apps.memory_gib")
    fp = v["footprint.servers"] > 0
    assumed = False
    if present == "no":
        bad = [p for p in ("apps.cpu_cores", "apps.memory_gib", "apps.services", "apps.storage_gb",
                           "footprint.servers") if given.get(p)]
        if bad:
            raise InputError(f"apps.present: no, but {', '.join(bad)} given")
        v["apps.cpu_cores"] = v["apps.memory_gib"] = 0.0
        src["apps.cpu_cores"] = src["apps.memory_gib"] = "derived: apps.present is no"
    else:
        if cpu_g is None and mem_g is None:
            if fp:
                n_s = v["footprint.servers"]
                derive("apps.cpu_cores", round(n_s * v["footprint.vcpu_each"]
                                               * v["footprint.cpu_utilisation_percent"] / 100, 2),
                       "the footprint, servers x vCPU x CPU use")
                derive("apps.memory_gib", round(n_s * v["footprint.ram_gb_each"] / GB_PER_GIB
                                                * v["footprint.memory_utilisation_percent"] / 100, 2),
                       "the footprint, servers x RAM x memory use")
                notes.append(_note(f"Your applications are sized from the {n_s} server{'s' if n_s != 1 else ''} "
                                   "they run on today and their use.",
                                   "apps.cpu_cores and apps.memory_gib derived from the footprint section."))
            else:
                a = COEF["apps_assumed"]
                why = (f"assumed, apps.present is {present} and no figures were given")
                derive("apps.cpu_cores", float(a["cpu_cores"]), why)
                derive("apps.memory_gib", float(a["memory_gib"]), why)
                assumed = True
                notes.append(_note(
                    f"Your own applications were {'not described' if present == 'yes' else 'not discussed'}: a "
                    f"small set is assumed ({a['cpu_cores']} cores, {a['memory_gib']} GiB, "
                    f"{a['storage_gb']} GB of data, one database). Your figures will replace it.",
                    f"apps.present is {present} with no figures: apps assumed at {a['cpu_cores']} cores, "
                    f"{a['memory_gib']} GiB, {a['storage_gb']} GB and one database (COEF apps_assumed). Ask, or set "
                    "apps.present: no."))
        elif cpu_g is None or mem_g is None:
            r = COEF["app_gib_per_core"]
            if cpu_g is None:
                derive("apps.cpu_cores", round(mem_g / r, 2), f"apps.memory_gib / {r:g}")
                missing, have = "CPU", f"{mem_g:g} GiB of memory"
            else:
                derive("apps.memory_gib", round(cpu_g * r, 2), f"apps.cpu_cores x {r:g}")
                missing, have = "memory", f"{cpu_g:g} cores"
            notes.append(_note(f"Your applications' {missing} was not given: it is derived from {have} at "
                               f"{r:g} GiB per core.",
                               f"apps: {missing} derived from {have} at {r:g} GiB per core; ask for it."))
        if present == "unknown" and (cpu_g is not None or mem_g is not None or fp):
            derive("apps.present", "yes", "figures were given")
    has_apps = v["apps.cpu_cores"] > 0 or v["apps.memory_gib"] > 0
    if v["apps.services"] is None:
        v["apps.services"] = 5 if has_apps else 0
    pods = v["apps.services"] * v["apps.replicas_per_service"]
    if has_apps and pods == 0:
        raise InputError("apps.services: at least 1 when the apps need CPU or memory")
    for res, total_key in (("cpu_cores", "apps.cpu_cores"), ("memory_gib", "apps.memory_gib")):
        key = f"apps.largest_pod_{res}"
        if v[key] is None:
            v[key] = round(v[total_key] / pods, 3) if pods else 0.0
        elif v[key] > v[total_key]:
            if total_key in given:
                raise InputError(f"{key}: at most the apps' total {total_key} ({v[total_key]:g}), not {v[key]:g}")
            derive(total_key, v[key], f"raised to {key}")
        elif pods and v[key] < v[total_key] / pods - 1e-9:
            notes.append(_note(f"The largest pod given ({v[key]:g}) is smaller than the average pod "
                               f"({v[total_key] / pods:.3g}); please check the figures.",
                               f"{key} ({v[key]:g}) is below the average pod ({v[total_key] / pods:.3g}): check it."))
    if v["apps.shape"] == "auto":
        v["apps.shape"] = next((s for n, s in COEF["shape_by_services"] if v["apps.services"] <= n), "microservices")
    if v["apps.peak_requests_per_second"] is None:
        v["apps.peak_requests_per_second"] = (round(total * v["people.peak_share_percent"] / 100
                                                    * COEF["app_http_per_person"], 1) if has_apps else 0.0)
    if v["apps.storage_gb"] is None:
        v["apps.storage_gb"] = float(COEF["apps_assumed"]["storage_gb"]) if assumed else 0.0
    if v["databases.count"] is None:
        v["databases.count"] = 1 if has_apps else 0
        if has_apps and not assumed:
            notes.append(_note("The number of databases was not given: one is assumed for your applications.",
                               "databases.count not given: 1 assumed because there are apps."))
    if v["storage.replicas"] is None:
        v["storage.replicas"] = 2 if v["nodes.provider"] == "hcloud" else 3
    if v["ci.concurrent_jobs"] == 0 and "ci.concurrent_jobs" not in given:
        notes.append(_note("CI build capacity is not included: ask us to add it when your builds should run here.",
                           "CI runner capacity is not included (ci.concurrent_jobs not given; "
                           "platform/ci-runners)."))
    if (v["nodes.provider"] == "hcloud" and v["nodes.cpu"] == "shared" and v["nodes.location"] == "fsn1"):
        notes.append(_note("Shared vCPU servers of this size may not be offered in Falkenstein.",
                           "nodes.location fsn1 with shared vCPU: CPX22 and larger may be listed "
                           "only in NBG1 in Germany (ADR-0038); use nbg1 or hel1, or nodes.cpu: dedicated."))
    inputs = {}
    for path, val in v.items():
        s, k = path.split(".")
        inputs.setdefault(s, {})[k] = val
    meta = {"given": dict(given), "defaults_used": [f.path for f in FIELDS if f.path not in given],
            "sources": src, "notes": notes, "ranges": {}, "apps_assumed": assumed}
    return inputs, meta


def resolve(raw):
    """The interview (a parsed YAML or JSON mapping) as every field's value,
    and its meta (complete())."""
    given, ranges = given_values(raw)
    inputs, meta = complete(given)
    meta["ranges"] = ranges
    return inputs, meta


def catalog(provider, cpu):
    return [dict(zip(("name", "vcpu", "ram_gb", "disk_gb", "confirmed"), t)) | {"provider": provider, "cpu": cpu}
            for t in NODE_TYPES[(provider, cpu)]]


def type_by_name(name):
    for (p, c) in NODE_TYPES:
        for t in catalog(p, c):
            if t["name"] == name:
                return t
    raise KeyError(name)


def line(points, x):
    """The straight line through two (x, y) points at x, never below 0;
    and its value at no load."""
    (x1, y1), (x2, y2) = points
    b = (y2 - y1) / (x2 - x1)
    return max(0.0, y1 + b * (x - x1)), max(0.0, y1 - b * x1)


def growth(inp, month=12):
    return 1 + inp["people"]["growth_12m_percent"] / 100 if month else 1.0


def demand(inp, month=12, cpu_factor=1.0):
    """What the installation needs at the peak, independent of the node type.
    month 12 applies the growth; 0 is today. cpu_factor scales what people
    add to the platform's CPU (the sensitivity). CPU in millicores, memory MiB."""
    g = growth(inp, month)
    share = inp["people"]["peak_share_percent"] / 100
    peak = inp["people"]["total"] * share * g
    devs = inp["git"]["developers"] * share * g
    signin_factor = inp["people"]["signins_per_person_day"] / COEF["ref_signins_per_person_day"]
    size_factor = max(0.5, math.sqrt(max(inp["git"]["average_repo_mb"], 1) / COEF["ref_repo_mb"]))
    git_equiv = (devs / COEF["ref_git_share"] * inp["git"]["pushes_per_developer_day"]
                 / COEF["ref_pushes_per_developer_day"] * size_factor)
    http = peak * COEF["platform_http_per_person"] + inp["apps"]["peak_requests_per_second"] * g
    drivers = {"people": peak, "signin": peak * signin_factor, "git": git_equiv, "http": http, "fixed": 0}
    drivers["db"] = sum(w * drivers[k] for k, w in COEF["db_driver_shares"].items())
    # The sign-in rush: the people of the peak hour within signin_rush_minutes.
    rate = peak / (inp["people"]["signin_rush_minutes"] * 60)
    server_pods = max(COEF["authentik_server_pods"], math.ceil(rate / COEF["signins_per_server_pod"] - 1e-9))
    d = inp["databases"]
    db_inst = d["count"] * d["instances"]
    db_cpu = db_inst * d["cpu_cores"] * 1000 * g
    comps = []
    for name, scope, pods, driver, points, mem, req, conf, note in COMPONENTS:
        if driver == "fixed":
            at, fixed = points[0][1], points[0][1]
        else:
            # The platform part is the line at no load (its intercept),
            # the users part what the driver adds to it.
            at, fixed = line(points, drivers[driver])
        users = max(0.0, at - fixed) * cpu_factor
        k = server_pods if name == SURGE_COMPONENT else pods
        if scope == "install":
            # The same work over k pods: the busiest pod's share of it.
            users_total = users * pods
            pod_cpu = fixed + users_total / k
            fixed_total = fixed * k
            mem_total = mem * k
        else:
            users_total = users * REF_NODES
            if name == "Longhorn instance-manager":
                users_total += db_cpu * COEF["longhorn_im_cpu_per_db_cpu"]
            pod_cpu = fixed + users_total / REF_NODES
            fixed_total = fixed
            mem_total = mem
        comps.append({"name": name, "scope": scope, "pods": k, "driver": driver, "confidence": conf, "note": note,
                      "fixed_cpu_m": fixed_total, "users_cpu_m": users_total, "memory_mib": mem_total,
                      "pod_cpu_m": pod_cpu, "pod_fixed_cpu_m": fixed, "pod_memory_mib": mem, "req_cpu_m": req})
    a = inp["apps"]
    pods = a["services"] * a["replicas_per_service"]
    frag = COEF["shape_fragmentation"][a["shape"]]
    # At least the LimitRange's default per pod, whichever of the two was given.
    app_cpu = (max(a["cpu_cores"] * 1000 * g, pods * COEF["container_default_cpu_m"])
               + pods * COEF["pod_overhead_cpu_m"]) * frag
    app_mem = (max(a["memory_gib"] * 1024 * g, pods * COEF["container_default_memory_mib"])
               + pods * COEF["pod_overhead_memory_mib"]) * frag
    ci = inp["ci"]
    jobs = ci["concurrent_jobs"] if ci["in_cluster"] else 0
    ci_cpu = jobs * (ci["cores_per_job"] * 1000 * g + COEF["pod_overhead_cpu_m"])
    ci_mem = jobs * (ci["memory_gib_per_job"] * 1024 * g + COEF["pod_overhead_memory_mib"])
    install = [c for c in comps if c["scope"] == "install"]
    node = [c for c in comps if c["scope"] == "node"]
    surge = next(c for c in comps if c["name"] == SURGE_COMPONENT)
    # The identity stack's sustained load: authentik, and the sign-in share
    # of the platform database and its pooler.
    identity = sum((c["fixed_cpu_m"] + c["users_cpu_m"]) * (1 if c["driver"] == "signin" else
                                                            COEF["db_driver_shares"]["signin"])
                   for c in comps if c["driver"] in ("signin", "db"))
    lo_meas, hi_meas = COEF["measured_people"]
    users_mem = max(0.0, peak - hi_meas) * COEF["memory_per_person_above_measured_mib"]
    largest_app_cpu = max(a["largest_pod_cpu_cores"] * 1000 * g, ci["cores_per_job"] * 1000 if jobs else 0)
    largest_app_mem = max(a["largest_pod_memory_gib"] * 1024 * g, ci["memory_gib_per_job"] * 1024 if jobs else 0)
    platform_pod = max(install, key=lambda c: c["pod_memory_mib"])
    out = {
        "month": month, "growth": g, "people_at_peak": round(peak, 1), "git_equivalent": round(git_equiv, 1),
        "http_per_second": round(http, 1), "cpu_factor": cpu_factor,
        "components": comps,
        "install_fixed_cpu_m": sum(c["fixed_cpu_m"] for c in install),
        "install_users_cpu_m": sum(c["users_cpu_m"] for c in install),
        "install_memory_mib": sum(c["memory_mib"] for c in install),
        "users_memory_mib": users_mem,
        # The node scope: fixed per node, users' load spread over the nodes.
        "node_fixed_cpu_m": sum(c["fixed_cpu_m"] for c in node),
        "node_users_cpu_m": sum(c["users_cpu_m"] for c in node),
        "node_memory_mib": sum(c["memory_mib"] for c in node),
        "apps": {"pods": pods, "shape": a["shape"], "fragmentation": frag,
                 "cpu_cores": round(app_cpu / 1000, 2), "memory_gib": round(app_mem / 1024, 2),
                 "cpu_m": app_cpu, "memory_mib": app_mem,
                 "largest_pod_cpu_m": largest_app_cpu, "largest_pod_memory_mib": largest_app_mem},
        "ci": {"jobs": jobs, "cpu_m": ci_cpu, "memory_mib": ci_mem},
        "databases": {"instances": db_inst, "cpu_m": db_cpu, "memory_mib": db_inst * d["memory_gib"] * 1024 * g,
                      "count": d["count"], "per_instance": d["instances"],
                      "instance_memory_mib": d["memory_gib"] * 1024 * g},
        "surge_cpu_m": max(min(surge["pod_cpu_m"], SURGE_CPU_CAP_M), largest_app_cpu),
        "surge_memory_mib": max(surge["pod_memory_mib"], largest_app_mem),
        # The platform's surge pod: a large app pod's surge
        # goes where there is room, which the use checks count.
        "surge_request_cpu_m": max(surge["req_cpu_m"], min(surge["pod_cpu_m"], SURGE_CPU_CAP_M)),
        "platform_largest_pod": {"name": platform_pod["name"], "cpu_m": min(platform_pod["pod_cpu_m"], SURGE_CPU_CAP_M),
                                 "memory_mib": platform_pod["pod_memory_mib"]},
        "burst": {"signins_per_second": round(rate, 2), "cpu_m": rate * COEF["signin_cpu_s"] * 1000,
                  "identity_sustained_cpu_m": identity, "server_pods_needed": server_pods,
                  "server_pods_today": COEF["authentik_server_pods"]},
    }
    out["total"] = totals(out, REF_NODES)
    return out


def totals(dm, n, down=0):
    """CPU (m) and memory (MiB) the installation uses at the peak on n
    nodes, `down` of them lost: their per-node pods are gone, and a
    database instance whose anti-affinity finds no other node waits."""
    up = n - down
    cpu = (dm["install_fixed_cpu_m"] + dm["install_users_cpu_m"] + up * dm["node_fixed_cpu_m"] + dm["node_users_cpu_m"]
           + dm["apps"]["cpu_m"] + dm["ci"]["cpu_m"] + dm["databases"]["cpu_m"])
    mem = (dm["install_memory_mib"] + dm["users_memory_mib"] + up * dm["node_memory_mib"] + dm["apps"]["memory_mib"]
           + dm["ci"]["memory_mib"] + dm["databases"]["memory_mib"])
    if down:
        if up < COEF["db_instances"]:
            mem -= COEF["db_memory_mib"] * (COEF["db_instances"] - up)
        d = dm["databases"]
        if d["count"] and up < d["per_instance"]:
            mem -= d["count"] * d["instance_memory_mib"] * (d["per_instance"] - up)
    return {"cpu_m": cpu, "memory_mib": mem, "cpu_cores": round(cpu / 1000, 2), "memory_gib": round(mem / 1024, 2)}


def node_capacity(t):
    """A node's capacity, what the system uses outside the pods, and its
    Allocatable: the capacity less the kubelet's reservations (and, for
    memory, the hard eviction threshold), what requests are placed against."""
    cap_cpu = t["vcpu"] * 1000
    cap_mem = t["ram_gb"] * 1024 * COEF["visible_memory_fraction"]
    alloc_cpu = cap_cpu - COEF["kubelet_reserved_cpu_m"]
    alloc_mem = cap_mem - COEF["kubelet_reserved_memory_mib"] - COEF["kubelet_eviction_hard_memory_mib"]
    return {"cpu_m": cap_cpu, "memory_mib": cap_mem, "alloc_cpu_m": alloc_cpu, "alloc_memory_mib": alloc_mem,
            "system_cpu_m": COEF["system_cpu_m"](t["vcpu"]), "system_memory_mib": COEF["system_memory_mib"](cap_mem),
            "im_cpu_m": COEF["longhorn_im_cpu_share"] * alloc_cpu}


def requests(dm, t, n, down=0):
    """The scheduler's sums on n nodes of type t, `down` of them lost (their
    per-node pods gone with them): each platform component at the larger of
    platform's request and its use, the rest of the measured requests,
    instance-manager's 12%, the apps', CI's and the databases' (requests as
    the interview gives them). (cpu m, memory MiB, one node's per-node part)."""
    c = node_capacity(t)
    comps = dm["components"]
    primary = next(x for x in comps if x["name"] == "platform database primary")
    other_install = max(0.0, COEF["platform_requests_install_cpu_m"] - INSTALL_REQ_CPU_M)
    other_node = max(0.0, COEF["platform_requests_node_cpu_m"] - NODE_REQ_CPU_M)
    cpu_install = other_install
    per_node = other_node
    for x in comps:
        if x["scope"] == "install":
            req = max(DB_REQ_CPU_M, primary["pod_cpu_m"]) if x["req_cpu_m"] == "primary" else x["req_cpu_m"]
            cpu_install += x["pods"] * max(req, x["pod_cpu_m"])
        else:
            use = x["pod_fixed_cpu_m"] + x["users_cpu_m"] / n
            req = c["im_cpu_m"] if x["req_cpu_m"] == "im" else x["req_cpu_m"]
            per_node += max(req, use)
    workloads_cpu = dm["apps"]["cpu_m"] + dm["ci"]["cpu_m"] + dm["databases"]["cpu_m"]
    cpu = cpu_install + (n - down) * per_node + workloads_cpu
    master_install_mem = (COEF["platform_requests_install_memory_mib"]
                          + COEF["db_instances"] * (COEF["db_memory_mib"] - COEF["db_memory_mib_default"]))
    install_mem = max(master_install_mem, dm["install_memory_mib"] + dm["users_memory_mib"])
    node_mem = max(COEF["platform_requests_node_memory_mib"], dm["node_memory_mib"])
    mem = (install_mem + (n - down) * node_mem + dm["apps"]["memory_mib"] + dm["ci"]["memory_mib"]
           + dm["databases"]["memory_mib"])
    return cpu, mem, per_node



def _check(name, ok, need, have, unit, why):
    return {"name": name, "ok": bool(ok), "need": round(need, 2), "capacity": round(have, 2), "unit": unit,
            "why": why}


def evaluate(t, n, dm, inp):
    """Each check of n nodes of type t against the demand dm."""
    c = node_capacity(t)
    usable_cpu = c["cpu_m"] - c["system_cpu_m"]
    # The pods' memory ends at their cgroup (the capacity less both
    # reservations) or where the kubelet evicts (hard_memory left beside
    # the system's use), whichever comes first. CPU has no such limit.
    usable_mem = min(c["memory_mib"] - COEF["kubelet_reserved_memory_mib"],
                     c["memory_mib"] - c["system_memory_mib"] - COEF["kubelet_eviction_hard_memory_mib"])
    use = totals(dm, n)
    req_cpu, req_mem, _ = requests(dm, t, n)
    fullest = req_cpu / n * COEF["request_imbalance"]
    upgrade = COEF["longhorn_upgrade_cpu_share"] * c["alloc_cpu_m"]
    checks = [
        _check("CPU at peak, all nodes", use["cpu_m"] + dm["surge_cpu_m"] <= n * usable_cpu * COEF["cpu_target"],
               (use["cpu_m"] + dm["surge_cpu_m"]) / 1000, n * usable_cpu * COEF["cpu_target"] / 1000, "cores",
               f"use at the peak plus one rolling-update pod, at most {COEF['cpu_target']:.0%} of the nodes"),
        _check("memory at peak, all nodes",
               use["memory_mib"] + dm["surge_memory_mib"] <= n * usable_mem * COEF["memory_target"],
               (use["memory_mib"] + dm["surge_memory_mib"]) / 1024, n * usable_mem * COEF["memory_target"] / 1024,
               "GiB", f"working sets plus one rolling-update pod, at most {COEF['memory_target']:.0%}"),
        _check("CPU requests, fullest node, Longhorn upgrade room",
               fullest + upgrade + dm["surge_request_cpu_m"] <= c["alloc_cpu_m"],
               (fullest + upgrade + dm["surge_request_cpu_m"]) / 1000, c["alloc_cpu_m"] / 1000, "cores",
               f"the fullest node (the mean x {COEF['request_imbalance']:g}) with a second instance-manager "
               f"({COEF['longhorn_upgrade_cpu_share']:.0%} of the node) and an authentik server's rolling-update pod, "
               "both at once (platform/longhorn/README.md), against its Allocatable"),
        _check("memory requests, all nodes", req_mem <= n * c["alloc_memory_mib"], req_mem / 1024,
               n * c["alloc_memory_mib"] / 1024, "GiB", "every memory request on the nodes' Allocatable"),
    ]
    if inp["availability"]["tolerate_node_loss"]:
        lost = totals(dm, n, down=1)
        d_cpu, d_mem, _ = requests(dm, t, n, down=1)
        checks += [
            _check("CPU at peak with one node down", lost["cpu_m"] <= (n - 1) * usable_cpu * COEF["cpu_target_degraded"],
                   lost["cpu_m"] / 1000, (n - 1) * usable_cpu * COEF["cpu_target_degraded"] / 1000, "cores",
                   "the same load on the nodes left (ADR-0032), less the lost node's own pods"),
            _check("memory at peak with one node down",
                   lost["memory_mib"] <= (n - 1) * usable_mem * COEF["memory_target_degraded"],
                   lost["memory_mib"] / 1024, (n - 1) * usable_mem * COEF["memory_target_degraded"] / 1024, "GiB",
                   f"at most {COEF['memory_target_degraded']:.0%}; the lost node's own pods are gone with it, and a "
                   "database instance that has no other node waits"),
            # The lost node's DaemonSets, static pods and instance-manager
            # stay with it: what moves is the rest.
            _check("CPU requests with one node down", d_cpu <= (n - 1) * c["alloc_cpu_m"], d_cpu / 1000,
                   (n - 1) * c["alloc_cpu_m"] / 1000, "cores",
                   f"every request that moves on {n - 1} nodes' Allocatable; the lost node's own pods stay with it"),
            _check("memory requests with one node down", d_mem <= (n - 1) * c["alloc_memory_mib"], d_mem / 1024,
                   (n - 1) * c["alloc_memory_mib"] / 1024, "GiB",
                   f"every memory request that moves, on {n - 1} nodes' Allocatable"),
        ]
    # The largest pod must find room on one node: after a node loss (when
    # tolerated) on a node left, beside that node's own platform pods and
    # its even share of everything else. Placement only: the use targets
    # are the checks above.
    left = n - 1 if inp["availability"]["tolerate_node_loss"] else n
    app_cpu, app_mem = dm["apps"]["largest_pod_cpu_m"], dm["apps"]["largest_pod_memory_mib"]
    plat = dm["platform_largest_pod"]
    whose_cpu = "the customer's" if app_cpu >= plat["cpu_m"] else f"the platform's ({plat['name']})"
    whose_mem = "the customer's" if app_mem >= plat["memory_mib"] else f"the platform's ({plat['name']})"
    pod_cpu, pod_mem = max(app_cpu, plat["cpu_m"]), max(app_mem, plat["memory_mib"])
    rest_cpu = (dm["install_fixed_cpu_m"] + dm["install_users_cpu_m"] + dm["apps"]["cpu_m"] + dm["ci"]["cpu_m"]
                + dm["databases"]["cpu_m"] - pod_cpu)
    rest_mem = (dm["install_memory_mib"] + dm["users_memory_mib"] + dm["apps"]["memory_mib"] + dm["ci"]["memory_mib"]
                + dm["databases"]["memory_mib"] - pod_mem)
    room_cpu = usable_cpu - dm["node_fixed_cpu_m"] - dm["node_users_cpu_m"] / left - max(0.0, rest_cpu) / left
    room_mem = usable_mem - dm["node_memory_mib"] - max(0.0, rest_mem) / left
    where = "a node left after a node loss" if left < n else "one node"
    checks += [
        _check("largest pod's CPU fits one node", pod_cpu <= room_cpu, pod_cpu / 1000, room_cpu / 1000, "cores",
               f"the largest pod, {whose_cpu}, at month 12, on {where}, beside that node's own platform pods and "
               "its share of everything else"),
        _check("largest pod's memory fits one node", pod_mem <= room_mem, pod_mem / 1024, room_mem / 1024, "GiB",
               f"the largest pod, {whose_mem}, at month 12, on {where}, beside that node's own platform pods and "
               "its share of everything else"),
    ]
    b = dm["burst"]
    extra = max(0.0, b["cpu_m"] - b["identity_sustained_cpu_m"])
    checks.append(_check("sign-in burst", use["cpu_m"] + extra <= n * usable_cpu, (use["cpu_m"] + extra) / 1000,
                         n * usable_cpu / 1000, "cores",
                         f"{b['signins_per_second']:g} sign-ins/s at {COEF['signin_cpu_s']} CPU s each, above the "
                         "identity stack's sustained load, at 100% of the nodes (binds only for short rushes)"))
    return checks


def fits(t, n, dm, inp):
    return all(c["ok"] for c in evaluate(t, n, dm, inp))


def node_counts(inp):
    # Every node is an etcd member: odd counts from the minimum (odd too).
    return list(range(inp["nodes"]["min_nodes"], COEF["max_nodes"] + 1, 2))


def eligible(t):
    return t["ram_gb"] >= COEF["min_node_ram_gb"] and t["disk_gb"] >= COEF["min_node_disk_gb"]


def search(inp, dm):
    """The smallest type that fits with the fewest nodes: the chosen line
    first, at each count, then (hcloud) the other line."""
    p, cpu = inp["nodes"]["provider"], inp["nodes"]["cpu"]
    lines = [(p, cpu)] + ([("hcloud", "dedicated" if cpu == "shared" else "shared")] if p == "hcloud" else [])
    for ln in lines:
        types = sorted((t for t in catalog(*ln) if eligible(t)), key=lambda t: (t["vcpu"], t["ram_gb"]))
        for n in node_counts(inp):
            for t in types:
                if fits(t, n, dm, inp):
                    return t, n, ln != lines[0]
    return None, None, False


def storage(inp, n):
    """Logical GiB, Longhorn's raw, and the Volumes per node in GB. Sized
    for month 12: Volumes are never grown on a running node."""
    g = inp["git"]
    a, d = inp["apps"], inp["databases"]
    gr = growth(inp)
    yearly = 1 + a["storage_growth_percent_year"] / 100
    repos_gib = g["repositories"] * gr * g["average_repo_mb"] * 1e6 / 2**30 * COEF["repo_history_factor"]
    forgejo = max(COEF["forgejo_min_gib"], repos_gib + g["registry_gb"] * gr / GB_PER_GIB)
    parts = dict(COEF["platform_volumes_gib"])
    parts["forgejo"] = forgejo
    parts["customer apps"] = a["storage_gb"] / GB_PER_GIB * yearly
    parts["customer databases"] = d["count"] * d["instances"] * (d["size_gb"] / GB_PER_GIB * yearly
                                                                 + COEF["db_wal_gib"])
    logical = sum(parts.values())
    r = inp["storage"]["replicas"]
    raw = logical * r
    tolerate = inp["availability"]["tolerate_node_loss"]
    # With a node down Longhorn rebuilds its replicas on the nodes left.
    holders = n - 1 if tolerate and r < n else n
    per_node = raw / holders if r <= holders else logical
    usable_share = min(1 - COEF["longhorn_free_share"] - COEF["ext4_reserved_share"],
                       (1 - COEF["longhorn_reserved_share"]) * COEF["longhorn_overprovisioning"])
    data_gb = max(COEF["data_volume_default_gb"], math.ceil(per_node / usable_share * GB_PER_GIB / 10) * 10)
    images = (COEF["images_platform_gib"] + a["services"] * COEF["images_per_service_gib"]) * COEF["images_margin"]
    images_gb = max(COEF["images_volume_default_gb"], math.ceil(images * GB_PER_GIB / 10) * 10)
    return {"parts_gib": {k: round(v, 1) for k, v in parts.items()}, "logical_gib": round(logical, 1),
            "replicas": r, "raw_gib": round(raw, 1), "per_node_gib": round(per_node, 1), "holders": holders,
            "data_volume_gb": data_gb, "images_volume_gb": images_gb}


def price(t, n, inp, st):
    if inp["nodes"]["provider"] != "hcloud":
        return None
    p = PRICES.get((t["name"], inp["nodes"]["location"]))
    if p is None:
        return None
    volumes = n * (st["data_volume_gb"] + st["images_volume_gb"]) * COEF["volume_eur_per_gb"]
    return round(n * p + volumes + sum(COEF["fixed_eur"].values()), 2)


def _bisect(pred, lo, hi, step):
    if not pred(lo):
        return None
    if pred(hi):
        return hi
    while hi - lo > step:
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if pred(mid) else (lo, mid)
    return lo


def _round_people(p):
    step = 1 if p < 100 else 10 if p < 1000 else 50
    return int(p // step * step)


def _round_down(x, step):
    return math.floor(x / step + 1e-9) * step


def headroom(inputs, meta, t, n):
    """How far the recommendation goes, in the interview's own units: the
    people (Git users in proportion when given, the derived fields
    following), then more apps.cpu_cores or apps.memory_gib, everything
    else as resolved. Rounded down: the fits are not that precise."""
    given = dict(meta["given"])
    total = inputs["people"]["total"]

    def ok(g):
        try:
            inp, _ = complete(g)
        except InputError:
            return False
        return fits(t, n, demand(inp), inp)

    def with_people(p):
        g = dict(given)
        g["people.total"] = max(1, int(p))
        if "git.developers" in given:
            g["git.developers"] = min(g["people.total"], round(given["git.developers"] * g["people.total"] / total))
        return g

    def ceiling_ok(p):
        inp, _ = complete(with_people(p))
        return demand(inp)["burst"]["server_pods_needed"] <= COEF["authentik_server_pods"]

    by_size = _bisect(lambda p: ok(with_people(p)), total, 100000, 1)
    by_signin = _bisect(ceiling_ok, total, 100000, 1)
    a = inputs["apps"]
    fixed_apps = {"apps.present": "yes", "apps.cpu_cores": a["cpu_cores"], "apps.memory_gib": a["memory_gib"],
                  "apps.services": max(a["services"], 1), "apps.storage_gb": a["storage_gb"],
                  "databases.count": inputs["databases"]["count"]}

    def with_apps(**extra):
        g = dict(given) | fixed_apps
        for k, x in extra.items():
            g[k] = fixed_apps[k] + x
        return g

    more_cpu = _bisect(lambda x: ok(with_apps(**{"apps.cpu_cores": x})), 0, 5000, 0.05)
    more_mem = _bisect(lambda x: ok(with_apps(**{"apps.memory_gib": x})), 0, 50000, 0.1)
    size_p = _round_people(by_size or 0)
    signin_p = _round_people(by_signin) if by_signin is not None else None
    binds, max_people = ("signin", signin_p) if signin_p is not None and signin_p < size_p else ("size", size_p)
    return {"max_people": max_people, "max_people_binds": binds,
            "max_people_by_size": size_p, "max_people_by_signin": signin_p,
            "extra_app_cpu_cores": _round_down(more_cpu or 0, 0.5),
            "extra_app_memory_gib": _round_down(more_mem or 0, 1 if (more_mem or 0) >= 4 else 0.5)}


def warnings(inp, dm, rec_t, other_line):
    w = []
    p = dm["people_at_peak"]
    lo, hi = COEF["measured_people"]
    if p > 2 * hi:
        w.append(f"{p:g} people at the peak is more than twice what was measured ({lo} to {hi} people on the local "
                 "lab): the size is indicative only. Measure before committing to it, or size it by hand.")
    elif p > hi:
        w.append(f"{p:g} people at the peak is beyond what was measured ({lo} to {hi} people on the local lab): "
                 "the per-person costs are extrapolated in a straight line.")
    if p < lo:
        w.append(f"{p:g} people at the peak is below the measured range ({lo} to {hi}): the platform's own floor "
                 "dominates, which is measured well.")
    b = dm["burst"]
    if b["server_pods_needed"] > COEF["authentik_server_pods"]:
        w.append(f"The sign-in rush ({b['signins_per_second']:g}/s) needs about {b['server_pods_needed']} authentik "
                 f"server pods, not the {COEF['authentik_server_pods']} of today: the size counts them, but first "
                 "the database connection budget must grow for their web workers (platform/db/README.md, "
                 "platform/authentik/README.md). A pod tops out near 2 cores.")
    if dm["git_equivalent"] > 3.5 * COEF["ref_people"] / 2:
        w.append("Git load well above the reference company: Forgejo is a single replica and was OOM killed at "
                 "3.5x the 300-person load; raise its memory limit and watch it.")
    if inp["git"]["average_repo_mb"] > 1000:
        w.append("Repositories over 1 GB on average: large clones and LFS were not measured.")
    a = inp["apps"]
    if a["services"] and a["replicas_per_service"] < 2:
        w.append("Single-replica apps stop while their node is drained or lost: two replicas survive a node loss.")
    if other_line:
        w.append(f"No {inp['nodes']['cpu']} vCPU type holds this installation; the recommendation is from the other "
                 "Hetzner line.")
    if rec_t is not None and not rec_t["confirmed"]:
        w.append(f"{rec_t['name']}'s specification is from memory, not from the repository: confirm it with "
                 "Hetzner's current server list before quoting.")
    return w


def _option(t, n, inputs, st):
    return {"type": t["name"], "nodes": n, "vcpu": t["vcpu"], "ram_gb": t["ram_gb"],
            "eur_month": price(t, n, inputs, st) if st else None}


def size(inputs, meta, extras=True):
    """The whole result: demand today and at month 12, the recommendation,
    the next option, each type's checks, storage, headroom, the
    sensitivity, the low end of the ranges, and the warnings."""
    dm = demand(inputs)
    today = demand(inputs, month=0)
    t, n, other_line = search(inputs, dm)
    p, cpu = inputs["nodes"]["provider"], inputs["nodes"]["cpu"]
    lo = inputs["nodes"]["min_nodes"]
    options = []
    for ty in catalog(p, cpu):
        ok = eligible(ty)
        ch = evaluate(ty, lo, dm, inputs) if ok else []
        failed = [c["name"] for c in ch if not c["ok"]]
        options.append({"type": ty["name"], "vcpu": ty["vcpu"], "ram_gb": ty["ram_gb"], "nodes": lo, "eligible": ok,
                        "fits": ok and not failed,
                        "fails": failed if ok else [f"under {COEF['min_node_ram_gb']} GB RAM or "
                                                    f"{COEF['min_node_disk_gb']} GB disk"],
                        "confirmed": ty["confirmed"]})
    result = {"inputs": inputs, "defaults_used": meta["defaults_used"], "sources": meta["sources"],
              "notes": meta["notes"], "ranges": {k: list(v) for k, v in meta["ranges"].items()},
              "demand": dm, "demand_today": today["total"], "options": options, "recommendation": None,
              "next_option": None, "storage": None, "scaling": None, "sensitivity": None, "low_end": None,
              "burst": dm["burst"]}
    if t is not None:
        st = storage(inputs, n)
        result["storage"] = st
        result["recommendation"] = {"type": t["name"], "nodes": n, "vcpu": t["vcpu"], "ram_gb": t["ram_gb"],
                                    "disk_gb": t["disk_gb"], "cpu": t["cpu"], "provider": t["provider"],
                                    "confirmed": t["confirmed"], "checks": evaluate(t, n, dm, inputs),
                                    "eur_month": price(t, n, inputs, st)}
        line_types = sorted((x for x in catalog(t["provider"], t["cpu"]) if eligible(x)),
                            key=lambda x: (x["vcpu"], x["ram_gb"]))
        bigger = [x for x in line_types if (x["vcpu"], x["ram_gb"]) > (t["vcpu"], t["ram_gb"])]
        out_n = n + 2 if n + 2 <= COEF["max_nodes"] else None
        if bigger:
            result["next_option"] = _option(bigger[0], n, inputs, st) | {"why": "the next larger type, same node count",
                                                                         "same_type": False}
        elif out_n:
            result["next_option"] = _option(t, out_n, inputs, st) | {"why": "the largest type of its line: two more "
                                                                     "nodes", "same_type": True}
        if extras:
            result["scaling"] = headroom(inputs, meta, t, n)
            result["scaling"]["horizontal"] = {"type": t["name"], "nodes": out_n}
            result["scaling"]["bigger_type"] = bigger[0]["name"] if bigger else None
    if extras:
        hi_t, hi_n, _ = search(inputs, demand(inputs, cpu_factor=1.5))
        result["sensitivity"] = {"cpu_factor": 1.5, "type": hi_t["name"] if hi_t else None, "nodes": hi_n,
                                 "same": (hi_t is not None and t is not None and hi_t["name"] == t["name"]
                                          and hi_n == n)}
        if meta["ranges"]:
            low_given = dict(meta["given"]) | {k: v[0] for k, v in meta["ranges"].items()}
            try:
                li, lm = complete(low_given)
                lt, ln, _ = search(li, demand(li))
                result["low_end"] = {"type": lt["name"] if lt else None, "nodes": ln}
            except InputError as e:
                result["low_end"] = {"type": None, "nodes": None, "error": str(e)}
    result["warnings"] = warnings(inputs, dm, t, other_line)
    return result


# >>> The report >>>
def _fmt(v):
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:g}"
    if v is None:
        return "none"
    return str(v)


def _cell(v):
    return _fmt(v).replace("|", "\\|")


def _plural(n, word, plural=None):
    return f"{n:g} {word if n == 1 else (plural or word + 's')}"


def _title(inp):
    name = inp["customer"]["name"]
    return f"Starting size for {name}" if name else "Starting size"


def _type_words(rec_or_opt, provider):
    if provider == "hcloud":
        return f"{rec_or_opt['type']} ({rec_or_opt['vcpu']} vCPU, {rec_or_opt['ram_gb']} GB RAM)"
    return rec_or_opt["type"]


def render_summary(r):
    """The part that can go to the customer, after a read: plain words, no
    internal references."""
    inp, rec, s = r["inputs"], r["recommendation"], r["scaling"]
    hc = inp["nodes"]["provider"] == "hcloud"
    out = [f"# {_title(inp)}", "", "## Summary", ""]
    if not rec:
        out.append("None of the server sizes we offer holds this installation as described. We will size it by "
                   "hand with you.")
        return out
    st = r["storage"]
    cpu_word = "shared" if rec["cpu"] == "shared" else "dedicated"
    where = {"hel1": "Helsinki", "nbg1": "Nuremberg", "fsn1": "Falkenstein"}[inp["nodes"]["location"]]
    if hc:
        out.append(f"**Proposed starting size: {rec['nodes']} servers of type {rec['type']}** ({rec['vcpu']} "
                   f"{cpu_word} vCPU and {rec['ram_gb']} GB RAM each) at Hetzner Cloud in {where}, each with a "
                   f"{st['data_volume_gb']} GB data volume and a {st['images_volume_gb']} GB volume for container "
                   "images.")
    else:
        out.append(f"**Proposed starting size: {rec['nodes']} servers of {rec['type']}**, each with a "
                   f"{st['data_volume_gb']} GB data disk and a {st['images_volume_gb']} GB disk for container images.")
    if rec["eur_month"] is not None:
        out.append(f"About {rec['eur_month']:.0f} EUR a month for the infrastructure, net, at approximate list prices, "
                   "to be confirmed.")
    d = r["demand"]
    p, a, db = inp["people"], inp["apps"], inp["databases"]
    parts = [f"{_plural(p['total'], 'person', 'people')} today plus {p['growth_12m_percent']:g}% growth"]
    if inp["git"]["developers"]:
        parts.append(f"{inp['git']['developers']} of them using Git")
    if a["cpu_cores"] or a["memory_gib"]:
        parts.append(f"your own applications of about {a['cpu_cores']:g} cores and {a['memory_gib']:g} GiB in "
                     f"{_plural(a['services'], 'service')}")
    if db["count"]:
        parts.append(f"{_plural(db['count'], 'database')} of {db['size_gb']:g} GB")
    if d["ci"]["jobs"]:
        parts.append(f"{_plural(d['ci']['jobs'], 'CI job')} at once")
    out += ["", "It is sized for month 12: " + ", ".join(parts) + "."]
    if r["ranges"]:
        rng = ", ".join(f"{k.split('.')[1].replace('_', ' ')} {v[0]:g} to {v[1]:g}" for k, v in r["ranges"].items())
        low = r["low_end"]
        out.append(f"Where you gave a range ({rng}), it is sized on the high end"
                   + (f"; the low end would start on {low['nodes']} x {low['type']}." if low and low["type"] and
                      (low["type"], low["nodes"]) != (rec["type"], rec["nodes"]) else "; the low end needs the same.")
                   )
    out.append("It keeps running with one server down, for maintenance or a failure."
               if inp["availability"]["tolerate_node_loss"] else
               "It does **not** keep everything running with one server down: fine for a test installation only.")
    if s:
        room = [f"up to about {s['max_people']} people today ({round(s['max_people'] * d['growth']):g} at month 12)"
                + ("," if s["extra_app_cpu_cores"] or s["extra_app_memory_gib"] else "")]
        if s["extra_app_cpu_cores"] or s["extra_app_memory_gib"]:
            room.append(f"or about {s['extra_app_cpu_cores']:g} more cores or {s['extra_app_memory_gib']:g} GiB more "
                        "memory for your applications")
        out += ["", "Room left on this size: " + " ".join(room) + "."]
        if s["max_people_binds"] == "signin":
            out.append("Beyond that number, sign-ins on a Monday morning need a change to the identity service "
                       "first, which we plan with you.")
        steps = []
        if s["bigger_type"]:
            steps.append(f"move to the larger {s['bigger_type']}")
        if s["horizontal"]["nodes"]:
            steps.append(f"add two servers ({s['horizontal']['nodes']} in all)")
        if steps:
            out.append("When you grow past it: " + ", or ".join(steps) + ". We measure after go-live and adjust.")
    sens = r["sensitivity"]
    if sens and not sens["same"]:
        out.append(f"If people turn out to cost 50% more CPU than our tests showed, the start would be "
                   f"{sens['nodes']} x {sens['type']}." if sens["type"] else
                   "If people turn out to cost 50% more CPU than our tests showed, this size would not hold.")
    if r["notes"]:
        out += ["", "What we assumed:", ""] + [f"- {n['customer']}" for n in r["notes"]]
    out += ["", "How sure this is: an estimate from load tests on a test system; confirm it on your own "
            "servers. Figures you did not give are taken from a reference company of 300 people."]
    return out


def render_markdown(r, audience="operator"):
    out = render_summary(r)
    if audience == "customer":
        return "\n".join(out) + "\n"
    inp, dm, rec = r["inputs"], r["demand"], r["recommendation"]
    hc = inp["nodes"]["provider"] == "hcloud"
    out += ["", "# Operator appendix", "", "Internal: references, assumptions and checks behind the summary.", "",
            "## Recommendation", ""]
    if rec:
        st = r["storage"]
        out.append(f"**{rec['nodes']} x {_type_words(rec, rec['provider'])}**, data Volume {st['data_volume_gb']} GB "
                   f"and images Volume {st['images_volume_gb']} GB per node.")
        if rec["eur_month"] is not None:
            out.append(f"About {rec['eur_month']:.2f} EUR a month, net, at approximate list prices in "
                       f"{inp['nodes']['location'].upper()} (ADR-0038; confirm with Hetzner's current price list).")
        elif hc:
            out.append(f"The repository has no price for {rec['type']} in {inp['nodes']['location'].upper()}: take it "
                       "from Hetzner's current price list.")
        if dm["people_at_peak"] > 2 * COEF["measured_people"][1]:
            out.append("**Indicative only**: more than twice the measured range of people; measure first.")
        nx = r["next_option"]
        if nx:
            out += ["", f"Next option: {nx['nodes']} x {_type_words(nx, rec['provider'])}, {nx['why']}"
                    + (f", about {nx['eur_month']:.2f} EUR a month." if nx["eur_month"] is not None else ".")]
        s = r["scaling"]
        if s:
            g = dm["growth"]
            people = (f"up to about **{s['max_people']} people** in `people.total` "
                      f"({round(s['max_people'] * g):g} at month 12)")
            if s["max_people_binds"] == "signin":
                people += (f", where the sign-in rush passes {COEF['authentik_server_pods']} authentik server pods "
                           f"(the size alone holds about {s['max_people_by_size']})")
            out += ["", f"It holds {people} with the apps as given, or **{s['extra_app_cpu_cores']:g} more** in "
                    f"`apps.cpu_cores` or **{s['extra_app_memory_gib']:g} more** in `apps.memory_gib` with the people "
                    "as given (interview units: today's figures, before growth and packing). Rounded down."]
            steps = []
            if s["bigger_type"]:
                steps.append(f"rescale to {s['bigger_type']} (only to a type with an equal or larger disk)" if hc
                             else f"grow the nodes to {s['bigger_type']}")
            if s["horizontal"]["nodes"]:
                steps.append(f"scale out to {s['horizontal']['nodes']} x {s['horizontal']['type']} (every node is an "
                             "etcd member today, so the count stays odd)")
            else:
                steps.append(f"past {COEF['max_nodes']} nodes nothing was checked: size it by hand")
            out.append("Past that: " + ", or ".join(steps) + ".")
        sens = r["sensitivity"]
        if sens:
            out.append(f"Sensitivity: with 50% more CPU per person than measured, "
                       + ("the same recommendation." if sens["same"] else
                          f"{sens['nodes']} x {sens['type']}." if sens["type"] else "no type holds it."))
        if r["low_end"]:
            low = r["low_end"]
            out.append(f"Ranges sized on their high end; the low end gives "
                       + (f"{low['nodes']} x {low['type']}." if low["type"] else
                          f"no recommendation ({low.get('error', 'no type holds it')})."))
    else:
        out.append("**No supported node type holds this installation**, not even at "
                   f"{COEF['max_nodes']} nodes" + (", in either Hetzner line" if hc else "")
                   + ". The checks below say what fails; size it by hand.")
    if not inp["availability"]["tolerate_node_loss"]:
        out += ["", "One node down is **not** tolerated in this sizing: with a node drained or lost, pods stay "
                "Pending. ADR-0032 asks for N-1."]
    if r["warnings"] or r["notes"]:
        out += ["", "Warnings:", ""] + [f"- {w}" for w in r["warnings"]] + [f"- {n['operator']}" for n in r["notes"]]
    out += ["", "## Inputs", "", "| Field | Value | From |", "|---|---|---|"]
    for f in FIELDS:
        s_, k = f.path.split(".")
        val = _cell(inp[s_][k])
        if f.path in r["ranges"]:
            lo_, hi_ = r["ranges"][f.path]
            val += f" (range {lo_:g} to {hi_:g})"
        out.append(f"| `{f.path}` | {val} | {_cell(r['sources'][f.path])} |")
    out += ["", "## Defaults used", ""]
    out += ([f"- `{p}`: {_cell(inp[p.split('.')[0]][p.split('.')[1]])}"
             + (f" ({r['sources'][p]})" if r["sources"][p].startswith("derived") else "") for p in r["defaults_used"]]
            or ["None: every field came from the interview."])
    n = rec["nodes"] if rec else REF_NODES
    tot = totals(dm, n)
    today = totals(demand(inp, 0), n)
    out += ["", f"## Demand at the peak, month 12, on {n} nodes", "",
            f"{dm['people_at_peak']:g} people at the peak, {dm['http_per_second']:g} HTTP requests/s through "
            f"Traefik, Git load equal to {dm['git_equivalent']:g} people of the reference company (300 people, 170 "
            "on Git). CPU is use at the peak, memory the working set.", "",
            "| Part | CPU cores | Memory GiB | What |", "|---|---|---|---|",
            f"| Platform, once | {dm['install_fixed_cpu_m'] / 1000:.2f} | {dm['install_memory_mib'] / 1024:.1f} | "
            "identity, database, Git, monitoring, Flux, operators at no load"
            + (f"; {dm['burst']['server_pods_needed']} authentik server pods for the sign-in rush"
               if dm["burst"]["server_pods_needed"] > COEF["authentik_server_pods"] else "") + " |",
            f"| Platform, per node x {n} | {n * dm['node_fixed_cpu_m'] / 1000:.2f} | "
            f"{n * dm['node_memory_mib'] / 1024:.1f} | Traefik, Alloy, Longhorn, kube-apiserver, etcd, RKE2 |",
            f"| Users | {(dm['install_users_cpu_m'] + dm['node_users_cpu_m']) / 1000:.2f} | "
            f"{dm['users_memory_mib'] / 1024:.1f} | what people, sign-ins and Git add at the peak (memory flat from 50 "
            f"to 300 people, {COEF['memory_per_person_above_measured_mib']} MiB per person beyond) |",
            f"| Customer apps | {dm['apps']['cpu_m'] / 1000:.2f} | {dm['apps']['memory_mib'] / 1024:.1f} | "
            + (f"{_plural(dm['apps']['pods'], 'pod')}, {dm['apps']['shape']}, x{dm['apps']['fragmentation']:g} "
               "fragmentation, per-pod overhead |" if dm["apps"]["pods"] else "none |"),
            f"| CI runners | {dm['ci']['cpu_m'] / 1000:.2f} | {dm['ci']['memory_mib'] / 1024:.1f} | "
            + (f"{_plural(dm['ci']['jobs'], 'job')} at once |" if dm["ci"]["jobs"] else "none counted |"),
            f"| Customer databases | {dm['databases']['cpu_m'] / 1000:.2f} | "
            f"{dm['databases']['memory_mib'] / 1024:.1f} | {_plural(dm['databases']['instances'], 'instance')} |",
            f"| **Total use** | **{tot['cpu_cores']:.2f}** | **{tot['memory_gib']:.1f}** | today: "
            f"{today['cpu_cores']:.2f} cores, {today['memory_gib']:.1f} GiB |"]
    if rec:
        t = type_by_name(rec["type"])
        c = node_capacity(t)
        rq_cpu, rq_mem, _ = requests(dm, t, n)
        out += [f"| Headroom: system | {n * c['system_cpu_m'] / 1000:.2f} | {n * c['system_memory_mib'] / 1024:.1f}"
                " | what the OS, kubelet and containerd use (the use checks) |",
                f"| Headroom: kubelet reservations | {n * (c['cpu_m'] - c['alloc_cpu_m']) / 1000:.2f} | "
                f"{n * (c['memory_mib'] - c['alloc_memory_mib']) / 1024:.1f} | system and kube reserved, and the "
                "hard eviction for memory: off the capacity for the requests checks (Allocatable "
                f"{c['alloc_cpu_m'] / 1000:.2f} cores, {c['alloc_memory_mib'] / 1024:.1f} GiB per node) |",
                f"| Headroom: Longhorn upgrade | {COEF['longhorn_upgrade_cpu_share'] * c['alloc_cpu_m'] / 1000:.2f} | "
                "0.0 | a second instance-manager on the fullest node (requests) |",
                f"| Headroom: rolling update | {dm['surge_cpu_m'] / 1000:.2f} | {dm['surge_memory_mib'] / 1024:.1f}"
                " | the largest pod once more |",
                f"| Headroom: targets | | | CPU at most {COEF['cpu_target']:.0%}, memory {COEF['memory_target']:.0%}"
                f" with all nodes; {COEF['cpu_target_degraded']:.0%} and {COEF['memory_target_degraded']:.0%} "
                "with one down |",
                f"| **Capacity** | **{n * t['vcpu']}** | **{n * c['memory_mib'] / 1024:.1f}** | "
                f"{n} x {t['name']} |",
                "", f"Requests (what the scheduler reserves; each platform component at the larger of its request "
                f"and its use): {rq_cpu / 1000:.2f} cores, {rq_mem / 1024:.1f} GiB."]
        out += ["", f"## Checks on {n} x {rec['type']}", "", "| Check | Need | Has | Result | Why |",
                "|---|---|---|---|---|"]
        out += [f"| {ch['name']} | {ch['need']:g} {ch['unit']} | {ch['capacity']:g} {ch['unit']} | "
                f"{'ok' if ch['ok'] else 'FAILS'} | {ch['why']} |" for ch in rec["checks"]]
    out += ["", f"## Node types compared, {r['options'][0]['nodes']} nodes", "",
            "| Type | vCPU | RAM GB | Fits | Fails on |", "|---|---|---|---|---|"]
    out += [f"| {o['type']}{'' if o['confirmed'] else ' (spec unconfirmed)'} | {o['vcpu']} | {o['ram_gb']} | "
            f"{'yes' if o['fits'] else 'no'} | {', '.join(o['fails']) or ''} |" for o in r["options"]]
    if rec:
        st = r["storage"]
        out += ["", "## Storage", "", "| Volume | Logical GiB |", "|---|---|"]
        out += [f"| {k} | {v:g} |" for k, v in st["parts_gib"].items()]
        out += [f"| **Total** | **{st['logical_gib']:g}** |", "",
                f"Month 12. Longhorn keeps {st['replicas']} replicas: {st['raw_gib']:g} GiB raw. Each node must hold "
                f"{st['per_node_gib']:g} GiB ({st['holders']} nodes share it"
                + (", the replicas rebuilt on the nodes left after a node loss" if st["holders"] < n else "")
                + f"), with {COEF['longhorn_free_share']:.0%} of the disk kept free by Longhorn and "
                f"{COEF['ext4_reserved_share']:.0%} by ext4: a **{st['data_volume_gb']} GB** data Volume per node. "
                f"Images: **{st['images_volume_gb']} GB** per node. Volumes are never grown on a running node, so "
                "start with the size month 12 needs (https://docs.hardstaq.com/mainbus/hcloud.html)."]
    b = r["burst"]
    out += ["", "## Sign-in rush", "",
            f"The people of the peak hour within {inp['people']['signin_rush_minutes']:g} minutes: "
            f"{b['signins_per_second']:g} sign-ins/s, about {b['cpu_m'] / 1000:.1f} cores across authentik, its "
            f"database and the poolers for the rush; {b['server_pods_needed']} authentik server pods "
            f"(at {COEF['signins_per_server_pod']:g}/s each; {b['server_pods_today']} today)."]
    out += ["", "## How sure this is", "",
            "- Every per-person cost comes from load tests on virtual machines on one workstation (50 and 300 "
            "people): confirm on the target hardware. The load tests mark the CPU "
            "fits of authentik, the database, Forgejo, Loki, Traefik and Longhorn low confidence. The sensitivity "
            "line above says what 50% more CPU per person changes.",
            "- The workload per person (sign-ins, Git, app requests) is a reference model of a "
            "300-person company, not a measured customer.",
            "- Memory is mostly the platform's fixed floor and is well measured; CPU is what grows with people.",
            "- Requests: the measured sum on nodes of 4 vCPU (https://docs.hardstaq.com/mainbus/replication.html) plus "
            "the second Prometheus and Grafana and the VPN resolver by their manifests, each component "
            "raised to its use, against Allocatable (the kubelet section's reservations, the samples' values). "
            "On nodes of 6 vCPU the measured sum was about 2.5 cores higher: leave room for it.",
            "- Not measured at all: Vaultwarden under load, Prometheus series, Loki ingestion, large repositories "
            "and LFS, many VPN peers, CI runners.",
            "- RKE2's own pods outside the load tests and the OS overhead are assumptions.",
            "- Node specifications other than CPX42 and CCX23, and every price, need confirming with Hetzner's current lists.",
            "- The coefficients are in COEF and COMPONENTS at the top of scripts/customer-sizing.py: update them "
            "with your own measurements."]
    return "\n".join(out) + "\n"


def to_json(r):
    return json.dumps(r, indent=2, default=lambda o: None)


# >>> The command line >>>
class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a key given twice in one mapping."""


def _construct_mapping(loader, node, deep=False):
    seen = set()
    for k_node, _ in node.value:
        k = loader.construct_object(k_node, deep=deep)
        if k in seen:
            raise InputError(f"{k}: given twice in the same section (line {k_node.start_mark.line + 1})")
        seen.add(k)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def load_interview(text, name):
    try:
        return yaml.load(text, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as e:
        raise InputError(f"{name}: not YAML or JSON: {e}")


# The first question of a section that can say there is nothing in it:
# the answer that skips, and the fields it skips.
GATES = {
    "git.developers": (lambda v: v == 0, ("git.",)),
    "ci.concurrent_jobs": (lambda v: not v, ("ci.",)),
    "apps.present": (lambda v: v == "no", ("apps.", "footprint.")),
    "footprint.servers": (lambda v: not v, ("footprint.",)),
    "databases.count": (lambda v: v == 0, ("databases.",)),
}


def ask(f, stream_in, stream_err):
    """One field: its parsed value, None for Enter (the default), or EOFError
    at the end of the input. A wrong answer is asked again."""
    shown = f"derived: {f.derived}" if f.derived else _fmt(f.default)
    choices = f" ({'/'.join(f.kind)})" if isinstance(f.kind, tuple) else " (yes/no)" if f.kind == "bool" else ""
    while True:
        stream_err.write(f"{f.path}: {f.help}{choices} [{shown}]: ")
        stream_err.flush()
        ans = stream_in.readline()
        if not ans:
            stream_err.write("\n")
            raise EOFError
        ans = ans.strip()
        if not ans:
            return None
        try:
            val, rng = parse_value(f, ans)
            return ans if rng else val
        except InputError as e:
            stream_err.write(f"  {e}; again, or Enter for the default\n")


def interview(stream_in=None, stream_err=None, all_fields=False, raw=None):
    """Asks the fields (the operator's own only with all_fields), skipping a
    section its first answer empties; fills raw with the answers given, so a
    caller keeps them when the interview is cut short."""
    stream_in, stream_err = stream_in or sys.stdin, stream_err or sys.stderr
    raw = {} if raw is None else raw
    skip = ()
    order = [f for f in FIELDS if not f.operator] + ([f for f in FIELDS if f.operator] if all_fields else [])
    try:
        for f in order:
            if f.path.startswith(skip):
                continue
            v = ask(f, stream_in, stream_err)
            if v is not None:
                s, k = f.path.split(".")
                raw.setdefault(s, {})[k] = v
            gate = GATES.get(f.path)
            if gate and v is not None and gate[0](v):
                skip = skip + gate[1]
    except EOFError:
        pass
    return raw


def main(argv=None):
    ap = argparse.ArgumentParser(description="The starting node size of a customer's installation, from the "
                                             "sizing interview (examples/sizing-interview.yaml).")
    ap.add_argument("interview", nargs="?", help="the interview, YAML or JSON; - for stdin")
    ap.add_argument("--interactive", action="store_true", help="ask the questions (Enter keeps the default)")
    ap.add_argument("--all", action="store_true", help="with --interactive: also ask the operator's own settings")
    ap.add_argument("--save", help="with --interactive: write the answers given to this file, also when cut short")
    ap.add_argument("--json", action="store_true", help="print the result as JSON instead of Markdown")
    ap.add_argument("--audience", choices=("operator", "customer"), default="operator",
                    help="customer: only the summary that can go to the customer")
    a = ap.parse_args(argv)
    raw = {}
    try:
        if a.interactive == bool(a.interview):
            raise InputError("give an interview file (or -), or --interactive")
        if (a.save or a.all) and not a.interactive:
            raise InputError("--save and --all go with --interactive")
        if a.interactive:
            try:
                interview(all_fields=a.all, raw=raw)
            except KeyboardInterrupt:
                if a.save:
                    Path(a.save).expanduser().write_text(yaml.safe_dump(raw, sort_keys=False))
                    print(f"\ncustomer-sizing: interrupted; the answers so far are in {a.save}", file=sys.stderr)
                else:
                    print("\ncustomer-sizing: interrupted", file=sys.stderr)
                return 130
            if a.save:
                Path(a.save).expanduser().write_text(yaml.safe_dump(raw, sort_keys=False))
        else:
            try:
                text = sys.stdin.read() if a.interview == "-" else Path(a.interview).expanduser().read_text()
            except OSError as e:
                raise InputError(f"{a.interview}: {e.strerror}")
            raw = load_interview(text, a.interview)
        inputs, meta = resolve(copy.deepcopy(raw))
    except InputError as e:
        print(f"customer-sizing: {e}", file=sys.stderr)
        return 2
    r = size(inputs, meta)
    print(to_json(r) if a.json else render_markdown(r, a.audience), end="" if not a.json else "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
