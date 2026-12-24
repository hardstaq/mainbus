"""Judgements of environment.yml that need address arithmetic, as filters
(pure functions of the environment's values, no Ansible state). Read by
ansible/inventory/group_vars/all.yml (mainbus_env_problems and
mainbus_env_warnings); found through ansible.cfg's filter_plugins.

hcloud (ADR-0038, Hetzner Cloud): the hcloud section, the nodes' private
addresses (host variable mainbus_node_ip) and the addresses mainbus reserve
writes to provider.yml. Each problem names its fix; a value that is missing
is named by the required keys of group_vars instead, so it is skipped here.

mainbus_cross_env_problems compares the environments with each other: what
two of them on one libvirt, or anywhere, may not share (mainbus test for every
pair, the preflight and mainbus check for their own environments'), from
what mainbus_env_docs and mainbus_registry_env_docs read, the two filters
here that read files: every environment.yml next to the environment's own,
and with the second also every one of every registered environment
repository (scripts/mainbus_locate.py's registry).

mainbus_logs_bucket_problems judges logs.bucket, Loki's bucket, on every
provider, with the bucket name rule of the backup bucket.

aws (ADR-0046) has its own module, ansible/filter_plugins/mainbus_aws.py
(mainbus_aws_problems); here only what every provider shares knows of it:
its section's key, its VPC among the nodes' networks, its least replicas
on stage prod.

mainbus_env_key_problems refuses a top-level key of mainbus_env the code
does not read (MAINBUS_ENV_KEYS, a closed list), naming the closest one, so
a misspelt or retired section is not ignored.

Also mainbus_hcloud_reserve_problems, mainbus reserve's own judgement;
mainbus_hcloud_size_problems, the optional Volume sizes and Load Balancer
type, which mainbus up's preflight, mainbus reserve and the nodes judge;
mainbus_interface_of: which of a node's interfaces holds an address, from
its gathered facts (the node firewall's private interface on hcloud); and
mainbus_network_gateway, a Hetzner Network's gateway (node_base's private
interface); mainbus_network_problems, the cluster's own ranges (service,
pod and VPN peer networks) on every provider, and mainbus_cidr_address, an
address by its offset in a range (the pinned ClusterIPs); for mainbus node-image (roles/hcloud_image),
mainbus_hcloud_orderable, the server types orderable in a location, and
mainbus_hcloud_snapshots, which of the snapshots Hetzner listed it keeps,
waits for or replaces.

Stage prod (ADR-0027): mainbus_stage_problems, what a production
installation may not run with (replicas, the host firewall, SSH open to the
internet), each with the -e flag that accepts it for one run. The
maintenance window (ADR-0032): mainbus_maintenance_problems, the shape of
maintenance.window, and mainbus_maintenance_judgement, whether mainbus
maintain and mainbus rebuild may run now. Which code each stage runs
(ADR-0040): mainbus_code_problems, the Git refs of the environment's
sources by stage (a branch on lab, the release's tag or one of its release
candidates on pre, exactly the certified release's tag on prod).
"""

from __future__ import annotations

import difflib
import re
import re
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address, IPv4Network, ip_address, ip_network
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

# ADR-0038, "Locations": Germany or Helsinki, never another, and the backup
# bucket in another country.
HCLOUD_COUNTRIES = {"fsn1": "Germany", "nbg1": "Germany", "hel1": "Finland"}
# Hetzner keeps this one in every Network (docs.hetzner.com, cloud/networks/faq).
HCLOUD_RESERVED = IPv4Address("172.31.1.1")
# The VPN's public port on hcloud (ADR-0038, "Addresses"), never flannel's 51820.
HCLOUD_VPN_PORT = 51821
# A Volume's size, in GB, as Hetzner sells it: from 10 GB to 10 TB
# (docs.hetzner.com, cloud/volumes/overview).
HCLOUD_VOLUME_GB = (10, 10240)
# What mainbus reserve reads of environment.yml (roles/hcloud_reserve).
HCLOUD_RESERVE_KEYS = ("hcloud.location", "hcloud.nodes", "hcloud.network.cidr", "hcloud.network.nodes",
                       "hcloud.network.loadbalancer", "hcloud.network.loadbalancer_ip", "firewall.operator_sources")


def _addr(value):
    try:
        a = ip_address(str(value))
    except ValueError:
        return None
    return a if isinstance(a, IPv4Address) else None


def _net(value):
    try:
        n = ip_network(str(value), strict=True)
    except ValueError:
        return None
    return n if isinstance(n, IPv4Network) else None


def _get(node, *path):
    for part in path:
        if not isinstance(node, dict) or node.get(part) is None:
            return None
        node = node[part]
    return node


def _hcloud_location_problems(hc):
    loc = hc.get("location")
    if loc is not None and loc not in HCLOUD_COUNTRIES:
        return [f"hcloud.location must be fsn1, nbg1 or hel1, never another location (ADR-0038,"
                f' "Locations"). Found: {loc}']
    return []


def mainbus_hcloud_size_problems(env):
    """The optional sizes of an hcloud environment (roles/hcloud_nodes and
    hcloud_reserve, their defaults): hcloud.volumes.data_gb and images_gb,
    whole GB within what Hetzner sells a Volume in, and
    hcloud.loadbalancer_type, a Load Balancer type's name."""
    hc = (env or {}).get("hcloud") or {}
    out = []
    volumes = hc.get("volumes")
    if volumes is not None and not isinstance(volumes, dict):
        out.append(f"hcloud.volumes must map data_gb and images_gb to sizes in GB. Found: {volumes}")
        volumes = {}
    for key in ("data_gb", "images_gb"):
        size = (volumes or {}).get(key)
        if size is not None and (isinstance(size, bool) or not isinstance(size, int)
                                 or not HCLOUD_VOLUME_GB[0] <= size <= HCLOUD_VOLUME_GB[1]):
            out.append(f"hcloud.volumes.{key} must be a whole number of GB from {HCLOUD_VOLUME_GB[0]} to"
                       f" {HCLOUD_VOLUME_GB[1]}, what Hetzner sells a Volume in. Found: {size}")
    lb_type = hc.get("loadbalancer_type")
    if lb_type is not None and not (isinstance(lb_type, str) and re.fullmatch(r"lb[0-9]+", lb_type)):
        out.append("hcloud.loadbalancer_type must be a Hetzner Load Balancer type's name, like lb11 (the"
                   f" default), lb21 or lb31. Found: {lb_type}")
    return out


def _hcloud_layout_problems(env, env_file, node_ips):
    """The node count, the private Network's ranges and addresses, and the
    operators' sources: what mainbus reserve builds from, and mainbus up too."""
    hc = env.get("hcloud") or {}
    out = []
    count = hc.get("nodes")
    if count is not None and count != len(node_ips):
        out.append(f"hcloud.nodes is {count}, but the inventory has {len(node_ips)} hosts in mainbus_nodes:"
                   " make them agree.")

    hn = hc.get("network") or {}
    cidr, nodes, lb = _net(hn.get("cidr")), _net(hn.get("nodes")), _net(hn.get("loadbalancer"))
    bad_nets = [k for k in ("cidr", "nodes", "loadbalancer") if k in hn and _net(hn[k]) is None]
    if bad_nets:
        out.append(f"hcloud.network.{', hcloud.network.'.join(bad_nets)} must be IPv4 networks like 10.0.1.0/24"
                   f" (ADR-0038, \"Network\"). Found: {', '.join(str(hn[k]) for k in bad_nets)}")
    if cidr and nodes and lb:
        if not (nodes.subnet_of(cidr) and lb.subnet_of(cidr)):
            out.append("hcloud.network.nodes and hcloud.network.loadbalancer must be inside hcloud.network.cidr"
                       f" (ADR-0038, \"Network\"). Found: {nodes} and {lb} in {cidr}")
        if nodes.overlaps(lb):
            out.append(f"hcloud.network.nodes and hcloud.network.loadbalancer must be subnets that do not overlap"
                       f" (ADR-0038, \"Network\"). Found: {nodes} and {lb}")

    lb_ip = _addr(hn.get("loadbalancer_ip")) if "loadbalancer_ip" in hn else None
    if "loadbalancer_ip" in hn and lb_ip is None:
        out.append(f"hcloud.network.loadbalancer_ip must be an IPv4 address. Found: {hn['loadbalancer_ip']}")
    ips = {n: _addr(v) for n, v in node_ips.items()}
    if nodes:
        outside = [f"{n} {node_ips[n]}" for n, a in ips.items() if a is None or a not in nodes]
        if outside:
            out.append(f"Nodes whose mainbus_node_ip is not an address in hcloud.network.nodes {nodes}:"
                       f" {', '.join(outside)} outside it. Set each node's private address in the subnet"
                       f" ({env_file}, mainbus_nodes).")
    if lb and lb_ip is not None and lb_ip not in lb:
        out.append(f"hcloud.network.loadbalancer_ip {lb_ip} is outside hcloud.network.loadbalancer {lb}.")

    # Hetzner reserves the first address of the Network's range (its
    # gateway), each subnet's network and broadcast address, and 172.31.1.1.
    reserved = []
    places = [(f"{n} {a}", a, nodes) for n, a in ips.items() if a is not None]
    if lb_ip is not None:
        places.append((f"loadbalancer_ip {lb_ip}", lb_ip, lb))
    for label, a, subnet in places:
        if (a == HCLOUD_RESERVED or (cidr is not None and a == cidr.network_address + 1)
                or (subnet is not None and a in (subnet.network_address, subnet.broadcast_address))):
            reserved.append(label)
    if reserved:
        out.append("Hetzner reserves the first address of the Network, each subnet's network and broadcast"
                   f" address and 172.31.1.1 (ADR-0038, facts table): {', '.join(reserved)}. Choose others.")
    used = [a for a in ips.values() if a is not None] + ([lb_ip] if lb_ip is not None else [])
    if len(used) != len(set(used)):
        out.append("A private address is used twice (the nodes' mainbus_node_ip and"
                   f" hcloud.network.loadbalancer_ip): {', '.join(sorted({str(a) for a in used if used.count(a) > 1}))}")

    sources = _get(env, "firewall", "operator_sources")
    if isinstance(sources, list) and sources and sources != ["0.0.0.0/0"]:
        wide = [str(s) for s in sources if not (str(s).endswith("/32") and _net(s) is not None)]
        if wide:
            out.append("firewall.operator_sources on hcloud is either exactly [0.0.0.0/0] (open, ADR-0038,"
                       f' "Firewalls") or single addresses, each a /32. Found: {", ".join(wide)}')
    return out


# Hetzner's Object Storage console takes no hyphen in a bucket's name, so
# a bucket is named after the environment with its hyphens left out,
# lowercase letters and digits only, 3 to 63
# (https://docs.hardstaq.com/mainbus/naming.html#the-backup-bucket and #the-logs-bucket).
BUCKET_NAME = re.compile(r"[a-z0-9]{3,63}")


def _bucket_name_problems(what, bucket, pattern, section, example):
    """The problem with a bucket's name, if any: what names the key (and
    where the rule applies), pattern the name it should have, section the
    heading of https://docs.hardstaq.com/mainbus/naming.html (its anchor goes in the
    message), example a valid one."""
    if bucket is None or BUCKET_NAME.fullmatch(str(bucket)):
        return []
    return [f"{what} is lowercase letters and digits only, 3 to 63 of them: Hetzner's Object Storage console"
            f" refuses a hyphen in a bucket's name. Name it {pattern} without the hyphens"
            f" (https://docs.hardstaq.com/mainbus/naming.html#{section.lower().replace(' ', '-')}),"
            f" for example {example}. Found: {bucket}"]


def mainbus_logs_bucket_problems(env, env_file):
    """What is wrong with logs.bucket, Loki's bucket in the environment's
    object store (platform/monitoring-logs/README.md), on every provider:
    the bucket name rule of the backup bucket, and never the backup bucket
    itself (Loki deletes what its retention drops; the backup bucket keeps
    every version under Object Lock on hcloud). A missing key is named by
    the required keys of group_vars instead."""
    env = env or {}
    bucket = _get(env, "logs", "bucket")
    if bucket is None:
        return []
    out = _bucket_name_problems(f"logs.bucket in {env_file}", bucket, "mainbus<env>logs", "The logs bucket",
                                "mainbushlablogs")
    if str(bucket) == str(_get(env, "backup_store", "bucket")):
        out.append(f"logs.bucket in {env_file} must not be backup_store.bucket: Loki deletes what its retention"
                   " drops, and the backup bucket is only the backups' (https://docs.hardstaq.com/mainbus/naming.html#the-logs-bucket)."
                   f" Found: {bucket} for both")
    return out


def mainbus_hcloud_problems(env, env_file, node_ips, provider_addresses, node_hosts):
    """What is wrong with an hcloud environment, each with its fix.

    env: mainbus_env. env_file: its path, for the messages. node_ips: each
    node's private address (mainbus_node_ip). provider_addresses: provider.yml's
    mainbus_provider_addresses (loadbalancer, vpn). node_hosts: each node's
    ansible_host, '' where provider.yml gives none."""
    env = env or {}
    node_ips = dict(node_ips or {})
    provider_addresses = provider_addresses or {}
    node_hosts = dict(node_hosts or {})
    hc = env.get("hcloud") or {}
    out = []

    enc = _get(env, "network", "encrypt_pod_traffic")
    if enc is not True:
        out.append(f"network.encrypt_pod_traffic must be true on hcloud in {env_file}: pod traffic between"
                   " the nodes crosses Hetzner's network, which is private but not encrypted (ADR-0038,"
                   f' "Network"). Found: {enc if enc is not None else "absent"}')

    missing = [k for k in ("loadbalancer", "vpn") if _addr(provider_addresses.get(k)) is None]
    no_host = sorted(n for n, h in node_hosts.items() if _addr(h) is None)
    if missing or no_host:
        what = [f"mainbus_provider_addresses.{k}" for k in missing] + [f"{n}'s ansible_host" for n in no_host]
        out.append(f"The provider's addresses are missing: {', '.join(what)} (environments/<env>/inventory/"
                   "provider.yml, generated, never edited). Run mainbus reserve, which creates them in Hetzner"
                   " and writes the file (ADR-0038).")

    out += _hcloud_location_problems(hc)
    loc = hc.get("location")
    backup = hc.get("backup_location")
    if backup is not None and (backup not in HCLOUD_COUNTRIES
                               or HCLOUD_COUNTRIES[backup] == HCLOUD_COUNTRIES.get(loc)):
        out.append("hcloud.backup_location must be fsn1, nbg1 or hel1 in another country than the servers'"
                   f" hcloud.location: the backups never share the cluster's country (ADR-0038, \"Locations\")."
                   f" Found: {backup} with the servers in {loc}")
    region = _get(env, "backup_store", "region")
    if backup is not None and region is not None and region != backup:
        out.append(f"backup_store.region must be hcloud.backup_location, where the bucket is (ADR-0038,"
                   f' "Storage and backups"). Found: {region} and {backup}')
    # The backup bucket's name: on hcloud only, since the local lab's
    # Garage bucket mainbus-local was named before the rule.
    out += _bucket_name_problems("backup_store.bucket on hcloud", _get(env, "backup_store", "bucket"),
                                 "mainbus<env>", "The backup bucket", "mainbushlab")

    out += _hcloud_layout_problems(env, env_file, node_ips)
    out += mainbus_hcloud_size_problems(env)

    # The host firewall trusts node_networks like the nodes themselves
    # (etcd, the kubelet): the node subnet only, never the Load Balancer's
    # (ADR-0038, "Network").
    node_networks = _get(env, "firewall", "node_networks")
    nodes = _net((hc.get("network") or {}).get("nodes"))
    if nodes and isinstance(node_networks, list):
        wider = [str(s) for s in node_networks if not (_net(s) is not None and _net(s).subnet_of(nodes))]
        if wider:
            out.append(f"firewall.node_networks on hcloud is the node subnet {nodes} only, never the Load"
                       f" Balancer's subnet or the whole Network (ADR-0038, \"Network\"). Found: {', '.join(wider)}")

    endpoint = _get(env, "vpn", "endpoint")
    vpn = provider_addresses.get("vpn")
    if endpoint is not None and _addr(vpn) is not None and str(endpoint) != f"{vpn}:{HCLOUD_VPN_PORT}":
        out.append(f"vpn.endpoint on hcloud is the VPN Floating IP on port {HCLOUD_VPN_PORT}, {vpn}:"
                   f"{HCLOUD_VPN_PORT} (provider.yml; ADR-0038, \"Addresses\"). Found: {endpoint}")
    return out


def mainbus_hcloud_reserve_problems(env, env_file, node_ips):
    """What mainbus reserve refuses an hcloud environment for (roles/hcloud_reserve):
    the location, the node count, the Network and the operators' sources, the
    inputs of the objects it creates. Not the provider's addresses, which it
    writes, nor what only mainbus up reads (the backups, pod traffic, the VPN
    endpoint)."""
    env = env or {}
    node_ips = dict(node_ips or {})
    hc = env.get("hcloud") or {}
    missing = [k for k in HCLOUD_RESERVE_KEYS if _get(env, *k.split(".")) is None]
    out = ([f"{env_file} lacks {', '.join(missing)}, which mainbus reserve builds from (https://docs.hardstaq.com/mainbus/hcloud.html;"
            " examples/environments/hcloud-sample has every key)."] if missing else [])
    sources = _get(env, "firewall", "operator_sources")
    if sources is not None and not (isinstance(sources, list) and sources):
        out.append("firewall.operator_sources must list who reaches the nodes' SSH through the Cloud Firewall:"
                   f' [0.0.0.0/0] (open) or single /32 addresses (ADR-0038, "Firewalls"). Found: {sources}')
    out += _hcloud_location_problems(hc)
    if not node_ips:
        out.append(f"No hosts in mainbus_nodes in {env_file}: mainbus reserve gives each node a Primary IP"
                   " by its name. List the nodes, each with its mainbus_node_ip (examples/environments/hcloud-sample).")
    return out + _hcloud_layout_problems(env, env_file, node_ips)


def mainbus_hcloud_warnings(env):
    """What mainbus up says on every run of an hcloud environment without
    refusing it."""
    if _get(env or {}, "firewall", "operator_sources") == ["0.0.0.0/0"]:
        return ["firewall.operator_sources is open ([0.0.0.0/0]): SSH on every node answers the whole"
                " internet, keys only (ADR-0038, \"Firewalls\"). Restrict it to"
                " single addresses once the operator has fixed ones."]
    return []


def _same(a, b):
    return str(a).lower() == str(b).lower()


def _overlap(a, b):
    na, nb = _net(a), _net(b)
    return na is not None and nb is not None and na.overlaps(nb)


def _nested_path(a, b):
    a, b = str(a).rstrip("/") + "/", str(b).rstrip("/") + "/"
    return a.startswith(b) or b.startswith(a)


def _starts(a, b):
    return str(a).startswith(str(b)) or str(b).startswith(str(a))


def _under(a, b):
    a, b = str(a).lower().rstrip("."), str(b).lower().rstrip(".")
    return a == b or a.endswith("." + b) or b.endswith("." + a)


# What no two environments on one libvirt (the same libvirt.uri) may share,
# each (what, its keys, how two values clash). Every object there is picked
# by its name, so one both name is defined, started and removed by both.
_LIBVIRT_WHY = "on one libvirt each is picked by its name, so both environments would act on it"
_LIBVIRT_CLAIMS = (
    ("network name", "libvirt.network.name", _LIBVIRT_WHY, _same),
    ("bridge", "libvirt.network.bridge", _LIBVIRT_WHY, _same),
    ("network range", "network.cidr", "two overlapping ranges on one host route to only one of them", _overlap),
    ("pool name", "libvirt.pool.name and libvirt.backup_store.pool.name", _LIBVIRT_WHY, _same),
    ("pool directory", "libvirt.pool.path and libvirt.backup_store.pool.path",
     "a pool is known by its directory, and one inside the other holds the volumes of both", _nested_path),
    ("VM name", "the hosts of mainbus_nodes and backup_store", _LIBVIRT_WHY, _same),
    ("MAC", "libvirt.macs and libvirt.backup_store.mac", "the DHCP reservations would clash", _same),
    ("VM name prefix", "libvirt.vm_prefix",
     "one starts the other, so the domains of one carry the other's prefix", _starts),
)
# What no two environments anywhere may share.
_GLOBAL_CLAIMS = (
    ("domain", "domain", "equal or one under the other, their names, CAs' name constraints and the"
     " workstation's DNS routes would overlap", _under),
    ("bucket", "backup_store.bucket or logs.bucket, with backup_store.endpoint",
     "one installation would write into the other's backups or logs", _same),
    ("Hetzner project", "hcloud.projects", "mainbus reserve, down and purge would act on the other's objects", _same),
    ("VPN endpoint", "vpn.endpoint", "the peers of one would reach the other", _same),
)


def _claims(doc):
    """What one environment.yml (as parsed, the whole inventory) claims, by
    the what of _LIBVIRT_CLAIMS and _GLOBAL_CLAIMS, and its libvirt.uri
    ('' without a libvirt section)."""
    e = _get(doc, "all", "vars", "mainbus_env") or {}
    children = _get(doc, "all", "children") or {}
    lv = e.get("libvirt") if isinstance(e.get("libvirt"), dict) else {}
    net = lv.get("network") or {}
    store = lv.get("backup_store") or {}
    pools = [p for p in (lv.get("pool"), store.get("pool")) if isinstance(p, dict)]
    claims = {
        "network name": [net.get("name")],
        "bridge": [net.get("bridge")],
        "network range": [_get(e, "network", "cidr")] if lv else [],
        "pool name": [p.get("name") for p in pools],
        "pool directory": [p.get("path") for p in pools],
        "VM name": [h for g in ("mainbus_nodes", "backup_store")
                        for h in ((children.get(g) or {}).get("hosts") or {})] if lv else [],
        "MAC": list((lv.get("macs") or {}).values()) + [store.get("mac")],
        "VM name prefix": [lv.get("vm_prefix")],
        "domain": [e.get("domain")],
        # The backup bucket and Loki's, both in the store backup_store names.
        "bucket": [f"{_get(e, 'backup_store', 'endpoint')} {_get(e, *key)}" for key in
                   (("backup_store", "bucket"), ("logs", "bucket"))
                   if _get(e, "backup_store", "endpoint") and _get(e, *key)],
        "Hetzner project": list((_get(e, "hcloud", "projects") or {}).values()),
        "VPN endpoint": [_get(e, "vpn", "endpoint")],
    }
    return str(lv.get("uri") or ""), {k: [v for v in vs if v not in (None, "")] for k, vs in claims.items()}


def mainbus_env_docs(environments_dir):
    """Every environment.yml under environments_dir (<env>/inventory/
    environment.yml, the directory an environment's own sits in), parsed,
    by environment name: what mainbus_cross_env_problems compares."""
    return {p.parent.parent.name: yaml.safe_load(p.read_text()) or {}
            for p in sorted(Path(str(environments_dir)).glob("*/inventory/environment.yml"))}


CODE_DIR = Path(__file__).resolve().parents[2]


def _locate_module():
    """scripts/mainbus_locate.py of this code checkout: the registry."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("mainbus_locate", CODE_DIR / "scripts/mainbus_locate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def mainbus_registry_env_docs(environments_dir, repos=None):
    """What mainbus_cross_env_problems compares across repositories: every
    environment.yml the workstation knows, parsed, by name. environments_dir
    is the environment's own repository's environments/ (its own win); then
    every environment of every registered repository (repos, a list of
    paths; None reads the registry as scripts/mainbus_locate.py does:
    MAINBUS_REPOS, else ~/.config/mainbus/repos). mainbus up's preflight
    (mainbus_env_cross_problems) and mainbus check --all read the same. A
    registry it cannot read (a relative entry) or a repository that is
    missing adds nothing: mainbus_registry_judgement names them."""
    if repos is None:
        loc = _locate_module()
        try:
            repos, _ = loc.read_registry()
        except loc.Refused:
            repos = []
    docs = {}
    for d in [Path(str(r)) / "environments" for r in repos]:
        if d.is_dir():
            for name, doc in mainbus_env_docs(d).items():
                docs.setdefault(name, doc)
    docs.update(mainbus_env_docs(environments_dir))
    return docs


def mainbus_registry_judgement(repos=None):
    """What mainbus up's preflight says about the registry that
    mainbus_registry_env_docs reads (repos as there, None for the
    registry): {problems, warnings}. A problem: a registry it cannot read
    (an entry that is not an absolute path), so no other repository's
    environments are compared. A warning: a registered repository that does
    not exist, its environments not compared."""
    loc = _locate_module()
    source = "the registry"
    if repos is None:
        try:
            repos, source = loc.read_registry()
        except loc.Refused as e:
            return {"problems": [f"The registry of environment repositories cannot be read: {e}. Fix the"
                                 " entry (mainbus repo add <path> writes absolute paths): without it no"
                                 " environment of another repository is compared with this one."],
                    "warnings": []}
    missing = [str(r) for r in repos if not Path(str(r)).is_dir()]
    if not missing:
        return {"problems": [], "warnings": []}
    return {"problems": [], "warnings": [
        f"Registered environment repositories missing ({source}): {', '.join(missing)}. Their environments"
        " are not compared with this one: restore them, or remove them from the registry."]}


def mainbus_cross_env_problems(docs, env=None):
    """What two environments share that only one of them may have, each
    with its fix. mainbus test judges every pair (tests/render/validate.py),
    mainbus up's preflight the pairs with its own environment.

    docs: each environment's environment.yml as parsed, by its name (the
    environments next to each other). env: only the problems naming this
    environment; None for all.

    On one libvirt (the same libvirt.uri): the network's name, bridge and
    range, the pools' names and directories (the nodes' and the backup
    store's), the VM names and MACs, and no vm_prefix that starts
    another's. Everywhere: the domain (equal or one under the other), the
    backup store's endpoint with the backup bucket or Loki's (logs.bucket),
    every hcloud project and vpn.endpoint."""
    claims = {name: _claims(doc) for name, doc in sorted((docs or {}).items())}
    names = sorted(claims)
    out = []
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if env is not None and env not in (a, b):
                continue
            (uri_a, ca), (uri_b, cb) = claims[a], claims[b]
            kinds = [(c, f" on the same libvirt {uri_a}") for c in _LIBVIRT_CLAIMS] if uri_a and uri_a == uri_b else []
            kinds += [(c, "") for c in _GLOBAL_CLAIMS]
            for (what, keys, why, clash), where in kinds:
                for va in ca[what]:
                    for vb in cb[what]:
                        if clash(va, vb):
                            shown = str(va) if str(va) == str(vb) else f"{va} and {vb}"
                            out.append(f"Environments {a} and {b} share the {what} {shown}{where}: {why}."
                                       f" Give one of them its own ({keys} in its environment.yml).")
    return out


def mainbus_interface_of(facts, address):
    """The name of the interface that holds address (primary or secondary
    IPv4) in a node's gathered facts (ansible_facts, the network subset), or
    '' when none or more than one does: a node whose private address is not
    configured yet, or facts not gathered."""
    facts = facts if isinstance(facts, dict) else {}
    found = []
    for name in facts.get("interfaces") or []:
        iface = facts.get(str(name).replace("-", "_").replace(".", "_")) or facts.get(str(name)) or {}
        if not isinstance(iface, dict):
            continue
        held = [(iface.get("ipv4") or {}).get("address")]
        held += [s.get("address") for s in iface.get("ipv4_secondaries") or [] if isinstance(s, dict)]
        if address and str(address) in [str(a) for a in held if a]:
            found.append(str(iface.get("device") or name))
    return found[0] if len(found) == 1 else ""


def mainbus_network_gateway(cidr):
    """A Hetzner Network's gateway: the first address of its range (ADR-0038,
    facts table), '' when cidr is no IPv4 network."""
    net = _net(cidr)
    return str(net.network_address + 1) if net is not None else ""


def mainbus_cidr_address(cidr, offset):
    """The address offset places into cidr: the cluster's pinned ClusterIPs
    in its service CIDR (CoreDNS .10, traefik-vpn .44, the backup gateway
    .45; group_vars mainbus_service_ip_offsets). '' when cidr is no IPv4
    network or the offset falls outside it."""
    net = _net(cidr)
    try:
        n = int(offset)
    except (TypeError, ValueError):
        return ""
    if net is None or not 0 < n < net.num_addresses - 1:
        return ""
    return str(net.network_address + n)


def _network_ranges(env, defaults):
    """The cluster's own ranges (ADR-0026):
    environment.yml's network.service_cidr, network.pod_cidr and
    vpn.peer_cidr, each defaults' value when absent."""
    return {
        "network.service_cidr": _get(env, "network", "service_cidr") or defaults.get("service_cidr"),
        "network.pod_cidr": _get(env, "network", "pod_cidr") or defaults.get("pod_cidr"),
        "vpn.peer_cidr": _get(env, "vpn", "peer_cidr") or defaults.get("vpn_peer_cidr"),
    }


def _node_networks(env):
    """The networks the nodes live on, by key: libvirt's network.cidr, the
    hcloud private Network, the aws VPC, firewall.node_networks."""
    out = {}
    if _get(env, "network", "cidr") is not None:
        out["network.cidr"] = _get(env, "network", "cidr")
    if _get(env, "hcloud", "network", "cidr") is not None:
        out["hcloud.network.cidr"] = _get(env, "hcloud", "network", "cidr")
    if _get(env, "aws", "network", "cidr") is not None:
        out["aws.network.cidr"] = _get(env, "aws", "network", "cidr")
    for i, n in enumerate(_get(env, "firewall", "node_networks") or []):
        out[f"firewall.node_networks[{i}]"] = n
    return out


def mainbus_network_problems(env, env_file, defaults, node_count):
    """What is wrong with the cluster's own ranges, each with its fix.

    env: mainbus_env. defaults: group_vars mainbus_network_defaults (RKE2's
    service and pod CIDRs, wg-portal's peer network). node_count: the hosts
    in mainbus_nodes. Every range is a private IPv4 network (authentik and
    Traefik trust X-Forwarded-* from private ranges only); the service CIDR
    is /12 (kube-apiserver's largest) to /20, so its first 256 addresses are
    the band kube-apiserver keeps for static ClusterIPs (.10, .44, .45); the
    pod CIDR holds a /24 per node (RKE2's node-cidr-mask-size); the peers' a
    /29 at least; and none overlaps another or the nodes' networks."""
    env = env or {}
    defaults = defaults or {}
    ranges = _network_ranges(env, defaults)
    out = []
    nets = {}
    private = [ip_network("10.0.0.0/8"), ip_network("172.16.0.0/12"), ip_network("192.168.0.0/16")]
    for key, value in ranges.items():
        net = _net(value)
        if net is None or not any(net.subnet_of(p) for p in private):
            out.append(f"{key} in {env_file} must be a private IPv4 network (10.0.0.0/8, 172.16.0.0/12 or"
                       f" 192.168.0.0/16) written with its network address, like 10.53.0.0/16"
                       f" (https://docs.hardstaq.com/mainbus/environments.html#cluster-networks). Found: {value}")
        else:
            nets[key] = net
    svc, pods, peers = (nets.get(k) for k in ("network.service_cidr", "network.pod_cidr", "vpn.peer_cidr"))
    if svc is not None and not 12 <= svc.prefixlen <= 20:
        out.append(f"network.service_cidr in {env_file} must be a /12 to a /20: kube-apiserver takes no larger"
                   " range, and below a /20 its band for static addresses is too small for the pinned ClusterIPs"
                   f' (https://docs.hardstaq.com/mainbus/environments.html#cluster-networks). Found: {svc}')
    count = max(int(node_count or 0), 1)
    if pods is not None and not (pods.prefixlen <= 24 and 2 ** (24 - pods.prefixlen) >= count):
        out.append(f"network.pod_cidr in {env_file} must hold a /24 for each of the {count} nodes (RKE2 gives"
                   f' every node a /24; https://docs.hardstaq.com/mainbus/environments.html#cluster-networks). Found: {pods}')
    if peers is not None and not 16 <= peers.prefixlen <= 29:
        out.append(f"vpn.peer_cidr in {env_file} must be a /16 to a /29, wg-portal's address and its peers'"
                   f' (https://docs.hardstaq.com/mainbus/environments.html#cluster-networks). Found: {peers}')
    nodes = {k: _net(v) for k, v in _node_networks(env).items()}
    pairs = [(a, b) for i, a in enumerate(nets) for b in list(nets)[i + 1:]]
    pairs += [(a, b) for a in nets for b in nodes if nodes[b] is not None]
    every = {**nets, **{k: v for k, v in nodes.items() if v is not None}}
    clash = [f"{a} {every[a]} and {b} {every[b]}" for a, b in pairs if every[a].overlaps(every[b])]
    if clash:
        out.append(f"The cluster's networks in {env_file} overlap: {'; '.join(clash)}. The service, pod and"
                   " VPN peer networks must be apart from each other and from the nodes' networks"
                   ' (https://docs.hardstaq.com/mainbus/environments.html#cluster-networks).')
    return out


def mainbus_hcloud_orderable(server_types, location):
    """The names of the server types orderable in location now (GET
    /server_types or server_type_info: listed there as available, not
    deprecated there or as a whole), in the order given."""
    out = []
    for t in server_types or []:
        if not isinstance(t, dict) or t.get("deprecation"):
            continue
        here = [loc for loc in t.get("locations") or [] if isinstance(loc, dict) and loc.get("name") == location]
        if here and here[0].get("available") is True and not here[0].get("deprecation"):
            out.append(t.get("name"))
    return out


def mainbus_hcloud_snapshots(images, labels, description, max_disk_gb):
    """mainbus node-image's view of the images Hetzner listed for its selector
    (roles/hcloud_image; image_info's results): {"matching", "creating",
    "usable"}, each a list of images. Matching is checked here again, every
    label of labels equal, so nothing without them is ever kept or deleted
    whatever the API answers. Usable: available, the description that
    records the raw image's sha256, and a mainbus/disk-size label (whole GB)
    no larger than max_disk_gb, the node type's disk."""
    labels = dict(labels or {})
    try:
        max_disk = int(max_disk_gb)
    except (TypeError, ValueError):
        max_disk = 0
    matching = [i for i in images or [] if isinstance(i, dict) and i.get("type") == "snapshot"
                and all(str((i.get("labels") or {}).get(k)) == str(v) for k, v in labels.items())]

    def fits(image):
        size = str((image.get("labels") or {}).get("mainbus/disk-size", ""))
        return size.isdigit() and 0 < int(size) <= max_disk

    return {
        "matching": matching,
        "creating": [i for i in matching if i.get("status") == "creating"],
        "usable": [i for i in matching if i.get("status") == "available"
                   and i.get("description") == description and fits(i)],
    }


# >>> Stage prod (ADR-0027) >>>
# The -e flag that accepts each clause of mainbus_stage_problems for one run
# (https://docs.hardstaq.com/mainbus/environments.html#stage-prod), by clause; group_vars sets each to
# false.
PROD_ACCEPT = {
    "storage_replicas": "mainbus_prod_accept_storage_replicas",
    "infra_replicas": "mainbus_prod_accept_infra_replicas",
    "firewall_off": "mainbus_prod_accept_firewall_off",
    "open_sources": "mainbus_prod_accept_open_sources",
}
# >>> The configuration file's keys (https://docs.hardstaq.com/mainbus/environments.html#the-configuration-file) >>>
# Every top-level key of mainbus_env the code reads: a key outside the list
# is refused instead of ignored, so a misspelt section (sizng:) or a retired
# one does not pass silently. A new section is added here with its reader.
MAINBUS_ENV_KEYS = frozenset({
    "alerting", "api_vip", "authentik", "aws", "backup_store", "backups", "ci_runners", "code", "customer_namespaces",
    "db", "domain",
    "exposure", "firewall", "flux_sync", "forgejo", "hcloud", "kubelet", "libvirt", "loadbalancer", "logs", "mail",
    "maintenance", "metrics", "network", "node_recovery", "operator", "release", "sizing", "stage", "storage",
    "support", "vaultwarden", "virtualization", "vpn"})
# Retired keys, with what replaced them.
MAINBUS_ENV_RETIRED = {
    "resources": "the sizing section (ADR-0044; platform/sizing.md lists every key): the resources section of the "
                 "unmerged branch sizing-50 was never read",
}


def mainbus_env_key_problems(env, env_file):
    """The top-level keys of mainbus_env the code does not read, each with
    the closest known one or what replaced it."""
    if not isinstance(env, dict):
        return []
    out = []
    for key in sorted(str(k) for k in env if str(k) not in MAINBUS_ENV_KEYS):
        if key in MAINBUS_ENV_RETIRED:
            out.append(f"{key} in {env_file} is retired: use {MAINBUS_ENV_RETIRED[key]}.")
            continue
        close = difflib.get_close_matches(key, sorted(MAINBUS_ENV_KEYS), n=1, cutoff=0.6)
        out.append(f"{key} in {env_file} is no key of an environment"
                   + (f" (did you mean {close[0]}?)" if close else "")
                   + '. https://docs.hardstaq.com/mainbus/environments.html#the-configuration-file, lists every one.')
    return out
# <<< The configuration file's keys <<<


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _open_to_all(source):
    """Whether an operator source opens SSH and the API to the whole
    internet: a network of prefix length 0, however it is spelled
    (0.0.0.0/0, ::/0, ::0/0). Anything that is no network is not open."""
    try:
        return ip_network(str(source), strict=False).prefixlen == 0
    except ValueError:
        return False


def mainbus_stage_problems(env, env_file, stage, provider, vm_component, accepted=None):
    """What environment.yml may not choose on its stage, each with its fix.

    On every stage: firewall.open_accepted, when present, is true or false.
    On stage prod (a missing stage is prod): Longhorn keeps at least 3
    replicas of a volume (2 on hcloud, whose Volumes Hetzner keeps in 3
    copies; 1 on aws, whose EBS volumes AWS replicates, ADR-0046),
    KubeVirt's control plane at least 2 where the VM component
    runs, the host firewall is on, and no operator source is the whole
    internet unless firewall.open_accepted records that choice. accepted:
    the clauses (keys of PROD_ACCEPT) this run accepts anyway, with -e."""
    env = env or {}
    accepted = accepted or {}
    fw = env.get("firewall") if isinstance(env.get("firewall"), dict) else {}
    out = []
    open_accepted = fw.get("open_accepted", False)
    if not isinstance(open_accepted, bool):
        out.append(f"firewall.open_accepted in {env_file} is true or false"
                   f" (https://docs.hardstaq.com/mainbus/environments.html#the-firewall-section). Found: {open_accepted}")
    if stage != "prod":
        return out

    def refuse(clause, text):
        if accepted.get(clause) is not True:
            out.append(f"{text} Or accept it for this run only: -e {PROD_ACCEPT[clause]}=true"
                       " (https://docs.hardstaq.com/mainbus/environments.html#stage-prod).")

    replicas = _get(env, "storage", "replicas")
    least = {"hcloud": 2, "aws": 1}.get(provider, 3)
    if _whole(replicas) and replicas < least:
        why = ("2 on hcloud, whose Volumes Hetzner keeps in 3 copies (ADR-0038)" if provider == "hcloud"
               else "1 on aws, whose EBS volumes AWS keeps replicated in their Availability Zone: a replica on"
                    " another node is availability, not durability (ADR-0046)" if provider == "aws"
               else "ADR-0015's 3; 2 only on hcloud, whose Volumes Hetzner keeps in 3 copies")
        refuse("storage_replicas", f"storage.replicas is {replicas} on stage prod in {env_file}: a production"
               f" installation keeps at least {least} copies of every volume ({why}), so a lost node loses"
               " no data. Raise it.")
    infra = _get(env, "virtualization", "infra_replicas")
    if vm_component and _whole(infra) and infra < 2:
        refuse("infra_replicas", f"virtualization.infra_replicas is {infra} on stage prod in {env_file}: at least"
               " 2 (KubeVirt's default), so a drained or lost node does not stop the VMs' control plane"
               " (ADR-0032). Raise it.")
    if fw.get("enabled", True) is False:
        refuse("firewall_off", f"firewall.enabled is false on stage prod in {env_file}: a production installation"
               " runs the nodes' host firewall (ADR-0028). Set it to true, or remove the key.")
    sources = fw.get("operator_sources")
    wide = [str(s) for s in sources if _open_to_all(s)] if isinstance(sources, list) else []
    if wide and open_accepted is not True:
        refuse("open_sources", f"firewall.operator_sources opens SSH and the API to the whole internet"
               f" ({', '.join(wide)}) on stage prod in {env_file}. List the operators' addresses, or record"
               " the choice in the file with firewall.open_accepted: true (ADR-0028; ADR-0038, \"Firewalls\").")
    return out
# <<< Stage prod <<<


# >>> Which code each stage runs (ADR-0040) >>>
# A branch, and a tag of a release: SemVer as ADR-0022 allows it, a
# pre-release exactly alpha.N, beta.N or rc.N (scripts/release.py).
BRANCH_REF = re.compile(r"refs/heads/[A-Za-z0-9._/-]+")
PRERELEASE = r"-(?:alpha|beta|rc)\.[1-9][0-9]*"


def mainbus_code_problems(env, env_file, stage, code_ref, release_status=""):
    """Which Git refs an environment's two sources may name, each problem
    with its fix (https://docs.hardstaq.com/mainbus/environments.html#which-code-each-stage-runs).

    flux_sync.ref, the FluxInstance's sync of the environment repository,
    is a branch, refs/heads/<branch>. The code's ref, code_ref (environment.yml's code.ref, or the one
    MAINBUS_CODE_REF gave the run), is a full ref by stage: on lab a branch
    or a tag of its release (refs/tags/<release>, or one of its
    pre-releases -alpha.N, -beta.N, -rc.N); on pre the release's tag or one
    of its -rc.N; on prod exactly refs/tags/<release>, and the release file
    is certified (release_status). code.known_hosts, when present, is a
    non-empty list."""
    env = env or {}
    out = []
    flux_ref = str(_get(env, "flux_sync", "ref") or "")
    if flux_ref and not (BRANCH_REF.fullmatch(flux_ref) and ".." not in flux_ref):
        out.append(f"flux_sync.ref in {env_file} is {flux_ref}: the FluxInstance syncs a branch of the environment"
                   " repository, written in full, refs/heads/<branch>"
                   " (https://docs.hardstaq.com/mainbus/environments.html#which-code-each-stage-runs).")
    code = env.get("code") if isinstance(env.get("code"), dict) else {}
    known = code.get("known_hosts")
    if known is not None and not (isinstance(known, list) and known and all(isinstance(k, str) for k in known)):
        out.append(f"code.known_hosts in {env_file} is a list of host key lines, or absent for flux_sync's."
                   f" Found: {known}")
    ref = str(code_ref or "")
    release = str(env.get("release") or "")
    if not ref or not release:
        return out
    tag = f"refs/tags/{re.escape(release)}"
    where = f"code.ref in {env_file} is {ref} on stage {stage}"
    if stage == "lab":
        if not (BRANCH_REF.fullmatch(ref) and ".." not in ref) and not re.fullmatch(tag + f"(?:{PRERELEASE})?", ref):
            out.append(f"{where}: a lab environment runs a branch, refs/heads/<branch>, or a tag of its release"
                       f" {release}, refs/tags/{release} or one of its pre-releases like refs/tags/{release}-rc.1"
                       " (https://docs.hardstaq.com/mainbus/environments.html#which-code-each-stage-runs).")
    elif stage == "pre":
        if not re.fullmatch(tag + r"(?:-rc\.[1-9][0-9]*)?", ref):
            out.append(f"{where}: a pre environment runs its release's tag, refs/tags/{release}, or one of its"
                       f" release candidates, refs/tags/{release}-rc.N; never a branch"
                       " (https://docs.hardstaq.com/mainbus/environments.html#which-code-each-stage-runs).")
    elif stage == "prod":
        if ref != f"refs/tags/{release}":
            out.append(f"{where}: a production environment runs exactly its release's tag, refs/tags/{release}"
                       " (https://docs.hardstaq.com/mainbus/environments.html#which-code-each-stage-runs).")
        elif release_status != "certified":
            out.append(f"release {release} is {release_status or 'without a status'}, not certified: stage prod runs"
                       f" only a certified release (releases/{release}.yaml, https://docs.hardstaq.com/mainbus/releasing.html). Certify it first,"
                       " or keep the environment on stage pre.")
    return out
# <<< Which code each stage runs <<<


# >>> Maintenance window (ADR-0032) >>>
# maintenance.window in environment.yml: the day of each month agreed with
# the customer at onboarding, when it starts, how long it lasts and in which
# time zone. day is a day of the month (1 to 28, so every month has it) or
# an ordinal and a weekday: "2nd tue", "last sun".
WINDOW_KEYS = ("day", "start", "hours", "timezone")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
ORDINALS = {"1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "last": -1}


def _window(window):
    """(day, hour, minute, hours, zone) of a valid window, else None."""
    if not isinstance(window, dict) or set(window) != set(WINDOW_KEYS):
        return None
    day, start, hours, tz = (window[k] for k in WINDOW_KEYS)
    if _whole(day):
        if not 1 <= day <= 28:
            return None
    else:
        m = re.fullmatch(r"(1st|2nd|3rd|4th|last) (mon|tue|wed|thu|fri|sat|sun)", str(day))
        if not m:
            return None
        day = (ORDINALS[m[1]], WEEKDAYS.index(m[2]))
    m = re.fullmatch(r"([01][0-9]|2[0-3]):([0-5][0-9])", str(start))
    if not m or not _whole(hours) or not 1 <= hours <= 24:
        return None
    try:
        zone = ZoneInfo(str(tz))
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return day, int(m[1]), int(m[2]), hours, zone


def _window_text(window):
    day = f"day {window['day']}" if _whole(window["day"]) else f"the {window['day']}"
    return f"{day} of each month, {window['start']} for {window['hours']} h, {window['timezone']}"


def _window_start(parsed, year, month):
    """When the window of that month opens, aware in its time zone."""
    day, hour, minute, _, zone = parsed
    if isinstance(day, tuple):
        nth, weekday = day
        first = datetime(year, month, 1)
        dates = [first + timedelta(days=i) for i in range(31) if (first + timedelta(days=i)).month == month]
        matching = [d for d in dates if d.weekday() == weekday]
        day = matching[nth - 1 if nth > 0 else -1].day
    return datetime(year, month, day, hour, minute, tzinfo=zone)


def mainbus_maintenance_problems(env, env_file):
    """What is wrong with environment.yml's maintenance section, when it has
    one: maintenance.window with exactly day, start, hours and timezone."""
    env = env or {}
    if env.get("maintenance") is None:
        return []
    window = (env.get("maintenance") or {}).get("window") if isinstance(env.get("maintenance"), dict) else None
    if _window(window) is not None:
        return []
    # YAML 1.1 (PyYAML, Ansible's) reads an unquoted 22:00 as the
    # sexagesimal integer 1320: the message says to quote it.
    start = window.get("start") if isinstance(window, dict) else None
    quote = ""
    if _whole(start) and 0 <= start < 24 * 60:
        quote = (f" start reads as the number {start}: an unquoted {start // 60:02d}:{start % 60:02d} is a number"
                 f" in YAML, quote it: start: \"{start // 60:02d}:{start % 60:02d}\".")
    return [f"maintenance.window in {env_file} needs exactly day (1 to 28, or an ordinal and a weekday such as"
            " '2nd tue' or 'last sun'), start ('HH:MM'), hours (1 to 24) and timezone (an IANA name such as"
            f" Europe/Berlin) (https://docs.hardstaq.com/mainbus/environments.html#the-maintenance-section; ADR-0032).{quote} Found: {window}"]


def mainbus_maintenance_judgement(env, env_file, stage, command, now, reason=""):
    """Whether mainbus maintain or mainbus rebuild (command) may run at now (Unix
    seconds) on this installation: {"problems": [...], "warnings": [...]}.
    Only stage prod is held to its window (ADR-0032); a reason given for the
    run lets it go outside, said as a warning so the log keeps it. An
    invalid window is mainbus_maintenance_problems' to name."""
    env = env or {}
    reason = " ".join(str(reason or "").split())
    if stage != "prod":
        return {"problems": [], "warnings": []}
    maintenance = env.get("maintenance") if isinstance(env.get("maintenance"), dict) else {}
    window = maintenance.get("window")
    if window is not None and _window(window) is None:
        return {"problems": [], "warnings": []}
    how = (f"Or give the reason for this run: mainbus {command} --reason '<why>' (-e mainbus_maintenance_reason=...);"
           " the log keeps it.")
    if window is None:
        if reason:
            return {"problems": [], "warnings": [f"mainbus {command} on stage prod without a maintenance.window in"
                                                 f" {env_file}, for: {reason}"]}
        return {"problems": [f"{env_file} has no maintenance.window: on stage prod mainbus {command} runs only in"
                             " the window agreed with the customer (ADR-0032). Add it"
                             f" (https://docs.hardstaq.com/mainbus/environments.html#the-maintenance-section). {how}"], "warnings": []}
    parsed = _window(window)
    at = datetime.fromtimestamp(int(now), tz=timezone.utc)
    local = at.astimezone(parsed[4])
    months = [(local.year + (local.month + i - 1) // 12, (local.month + i - 1) % 12 + 1) for i in (-1, 0, 1)]
    starts = [_window_start(parsed, y, m).astimezone(timezone.utc) for y, m in months]
    if any(s <= at < s + timedelta(hours=parsed[3]) for s in starts):
        return {"problems": [], "warnings": []}
    upcoming = min(s for s in starts if s > at).astimezone(parsed[4])
    where = f"the maintenance window of {env_file}, {_window_text(window)}; it opens next at {upcoming.isoformat()}"
    if reason:
        return {"problems": [], "warnings": [f"mainbus {command} on stage prod outside {where}, for: {reason}"]}
    return {"problems": [f"Outside {where}. On stage prod mainbus {command} runs only in it (ADR-0032): wait for"
                         f" it. {how}"], "warnings": []}
# <<< Maintenance window <<<


class FilterModule:
    def filters(self):
        return {
            "mainbus_cidr_address": mainbus_cidr_address,
            "mainbus_network_problems": mainbus_network_problems,
            "mainbus_cross_env_problems": mainbus_cross_env_problems,
            "mainbus_env_docs": mainbus_env_docs,
            "mainbus_registry_env_docs": mainbus_registry_env_docs,
            "mainbus_registry_judgement": mainbus_registry_judgement,
            "mainbus_stage_problems": mainbus_stage_problems,
            "mainbus_code_problems": mainbus_code_problems,
            "mainbus_maintenance_problems": mainbus_maintenance_problems,
            "mainbus_maintenance_judgement": mainbus_maintenance_judgement,
            "mainbus_interface_of": mainbus_interface_of,
            "mainbus_network_gateway": mainbus_network_gateway,
            "mainbus_hcloud_problems": mainbus_hcloud_problems,
            "mainbus_logs_bucket_problems": mainbus_logs_bucket_problems,
            "mainbus_hcloud_reserve_problems": mainbus_hcloud_reserve_problems,
            "mainbus_hcloud_size_problems": mainbus_hcloud_size_problems,
            "mainbus_hcloud_orderable": mainbus_hcloud_orderable,
            "mainbus_hcloud_snapshots": mainbus_hcloud_snapshots,
            "mainbus_hcloud_warnings": mainbus_hcloud_warnings,
            "mainbus_env_key_problems": mainbus_env_key_problems,
        }
