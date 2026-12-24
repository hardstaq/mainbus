"""Judgements and names of the aws provider (ADR-0046; https://docs.hardstaq.com/mainbus/aws.html), as
filters: pure functions of the environment's values, no Ansible state, no
call to AWS. Read by ansible/inventory/group_vars/all.yml
(mainbus_env_problems, mainbus_env_warnings) and the aws roles; found
through ansible.cfg's filter_plugins.

mainbus_aws_problems judges an environment.yml with an aws section, each
problem with its fix; a key that is missing is named by the required keys
of group_vars instead (mainbus_env_required_aws_keys), so it is skipped
here. The helpers give every name ADR-0046 fixes (mainbus_aws_names), a
node's logical id in the stack (mainbus_aws_logical_id), AWS's tag lists
(mainbus_aws_tag_list), an EBS volume's NVMe path on a node
(mainbus_aws_volume_path), the policies of policies.yml filled in
(mainbus_aws_policy) and the bootstrap stack's template
(mainbus_aws_bootstrap_template).
"""

from __future__ import annotations

import copy
import json
import re
from ipaddress import IPv4Address, IPv4Network, ip_address, ip_network

# The regions MainBus runs in (ADR-0046, "Region"): the EU's, each with its
# country (the backups never share the cluster's) and the prefix of its
# Availability Zone IDs (AZ IDs are the same in every account, AZ names
# are not).
AWS_REGIONS = {
    "eu-central-1": ("Germany", "euc1"),
    "eu-central-2": ("Switzerland", "euc2"),
    "eu-west-1": ("Ireland", "euw1"),
    "eu-west-2": ("United Kingdom", "euw2"),
    "eu-west-3": ("France", "euw3"),
    "eu-north-1": ("Sweden", "eun1"),
    "eu-south-1": ("Italy", "eus1"),
    "eu-south-2": ("Spain", "eus2"),
}
# The instance families whose traffic between instances of the same VPC
# Nitro encrypts in hardware (AES-256 AEAD, no performance cost; not
# through a load balancer): the EC2 user guide, "Encryption in transit"
# (ADR-0046). On one of these network.encrypt_pod_traffic may be false; on
# any other it must be true.
AWS_IN_TRANSIT_FAMILIES = frozenset({
    "c5n", "c6a", "c6i", "c6id", "c6in", "c7a", "c7i", "c7i-flex", "c8a", "c8i", "c8i-flex",
    "m5dn", "m5n", "m5zn", "m6a", "m6i", "m6id", "m6idn", "m6in", "m7a", "m7i", "m7i-flex", "m8a", "m8i",
    "m8i-flex", "r5dn", "r5n", "r6a", "r6i", "r6id", "r6idn", "r6in", "r7a", "r7i", "r7iz", "r8a", "r8i",
    "r8i-flex"})
# The VPN's public port, as on hcloud (never flannel's 51820).
AWS_VPN_PORT = 51821
# Target group names are 32 characters at most: mainbus-<env>-https.
AWS_ENV_NAME_MAX = 18
AWS_KEYS = {"account_id", "region", "zone_id", "backup_region", "instance_type", "nodes", "network", "volumes",
            "budget"}
AWS_NETWORK_KEYS = {"cidr", "nodes", "loadbalancer", "vpn_private_ip"}
# gp3 (EBS user guide): 1 GiB to 64 TiB, 3,000 to
# 80,000 IOPS (at most 500 per GiB), 125 to 2,000 MiB/s (at most 0.25 MiB/s
# per IOPS).
AWS_VOLUME_DEFAULTS = {"root_gb": 40, "data_gb": 100, "images_gb": 40, "data_iops": 3000, "data_throughput": 125}
AWS_GP3_GIB = (1, 65536)
AWS_GP3_IOPS = (3000, 80000)
AWS_GP3_THROUGHPUT = (125, 2000)
# A root volume smaller than this holds no Leap Micro with its snapshots.
AWS_ROOT_MIN_GB = 20
# A security group's inbound rules (60 by default), with room for the
# fixed ones.
AWS_OPERATOR_SOURCES_MAX = 40
AWS_TAG = "mainbus/env"


def _get(node, *path):
    for part in path:
        if not isinstance(node, dict) or node.get(part) is None:
            return None
        node = node[part]
    return node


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


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


# >>> Names (ADR-0046, "Names and tags") >>>
def mainbus_aws_bucket(env_name):
    """The backup bucket's name by the naming rule: mainbus<env without hyphens>."""
    return "mainbus" + str(env_name).replace("-", "")


def mainbus_aws_logical_id(node):
    """A node's logical id part in the stack: mainbus-node-1 -> MainbusNode1."""
    return "".join(p[:1].upper() + p[1:] for p in str(node).split("-") if p)


def mainbus_aws_names(env_name, nodes=None):
    """Every name ADR-0046 fixes for an environment, by what it names."""
    env_name = str(env_name)
    prefix = f"mainbus-{env_name}"
    nodes = list(nodes or [])
    return {
        "stack": prefix,
        "iam_stack": f"{prefix}-iam",
        "users": {k: f"{prefix}-{k.replace('_', '-')}" for k in
                  ("cluster_read", "cluster_write", "cluster_failover", "backup_write", "backup_store", "logs_store")},
        "node_role": f"{prefix}-node",
        "instance_profile": f"{prefix}-node",
        "security_groups": {"nodes": f"{prefix}-nodes", "ingress": f"{prefix}-ingress"},
        "loadbalancer": prefix,
        "target_groups": {"http": f"{prefix}-http", "https": f"{prefix}-https", "api": f"{prefix}-api"},
        "placement_group": prefix,
        "addresses": {"vpn": f"{prefix}-vpn", "ingress": f"{prefix}-ingress",
                      **{n: f"{prefix}-{n}" for n in nodes}},
        "interfaces": {n: f"{prefix}-{n}" for n in nodes},
        "instances": {n: f"{env_name}-{n}" for n in nodes},
        "logical_ids": {n: mainbus_aws_logical_id(n) for n in nodes},
        "backup_bucket": mainbus_aws_bucket(env_name),
        "logs_bucket": mainbus_aws_bucket(env_name) + "logs",
    }


def mainbus_aws_tag_list(tags, key="Key", value="Value"):
    """A dict of tags as AWS's list of {Key, Value} (key and value name the
    two fields: EC2 answers key and value)."""
    return [{key: str(k), value: str(v)} for k, v in (tags or {}).items()]


def mainbus_aws_tag_dict(tag_list):
    """AWS's list of tags ({Key, Value} or EC2's {key, value}) as a dict."""
    out = {}
    for t in tag_list or []:
        if isinstance(t, dict):
            out[str(t.get("Key", t.get("key")))] = str(t.get("Value", t.get("value", "")))
    return out


def mainbus_aws_volume_path(volume_id):
    """An EBS volume's stable path on a Nitro node: vol-0abc -> /dev/disk/by-id/
    nvme-Amazon_Elastic_Block_Store_vol0abc."""
    return "/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_" + str(volume_id).replace("-", "")


def mainbus_aws_family(instance_type):
    """An instance type's family: c6a.2xlarge -> c6a, c7i-flex.large -> c7i-flex."""
    return str(instance_type).split(".", 1)[0]


def _graviton(family):
    """Whether a family is Arm (Graviton or Apple): a1, or a g among the
    letters after the generation (m6g, c7gn, r8gd, t4g, im4gn, is4gen, g5g),
    or mac (Apple)."""
    if family == "a1" or family.startswith("mac"):
        return True
    m = re.fullmatch(r"([a-z]+)([0-9]+)([a-z-]*)", family)
    return bool(m) and "g" in m.group(3)


def mainbus_aws_in_transit(instance_type):
    """Whether Nitro encrypts the family's instance-to-instance traffic."""
    return mainbus_aws_family(instance_type) in AWS_IN_TRANSIT_FAMILIES
# <<< Names <<<


def _reserved(subnet):
    """The addresses AWS keeps in every subnet: the network address, .1
    (the router), .2 (DNS), .3 (reserved) and the last."""
    base = subnet.network_address
    return {base, base + 1, base + 2, base + 3, subnet.broadcast_address}


def _region_problems(aws, env_file):
    out = []
    region = aws.get("region")
    if region is not None and region not in AWS_REGIONS:
        out.append(f"aws.region in {env_file} must be an EU region: {', '.join(AWS_REGIONS)} (ADR-0046,"
                   f' "Region"; eu-central-1, Frankfurt, by default). Found: {region}')
    zone = aws.get("zone_id")
    if zone is not None and region in AWS_REGIONS:
        prefix = AWS_REGIONS[region][1]
        if not re.fullmatch(rf"{prefix}-az[1-9]", str(zone)):
            out.append(f"aws.zone_id in {env_file} is the Availability Zone ID of one zone of {region}, like"
                       f" {prefix}-az2: an AZ ID is the same in every account, an AZ name (eu-central-1a) is not"
                       f' (ADR-0046, "One Availability Zone"). Found: {zone}')
    backup = aws.get("backup_region")
    if backup is not None and (backup not in AWS_REGIONS
                               or (region in AWS_REGIONS and AWS_REGIONS[backup][0] == AWS_REGIONS[region][0])):
        country = AWS_REGIONS.get(region, ("?",))[0]
        out.append(f"aws.backup_region in {env_file} must be an EU region in another country than aws.region"
                   f" ({region}, {country}): the backups never share the cluster's country (ADR-0046, \"The"
                   f' buckets"; eu-west-1, Ireland, by default). Found: {backup}')
    return out


def _instance_problems(env, aws, env_file):
    out = []
    itype = aws.get("instance_type")
    if itype is None:
        return out
    family = mainbus_aws_family(itype)
    if not re.fullmatch(r"[a-z][a-z0-9-]*\.[a-z0-9-]+", str(itype)):
        return [f"aws.instance_type in {env_file} is an EC2 instance type, like c6a.2xlarge. Found: {itype}"]
    if _graviton(family):
        out.append(f"aws.instance_type in {env_file} must be x86_64: {family} is an Arm family (Graviton), and"
                   " the release's node image is x86_64 only (releases/, nodes.os.raw.arch). Choose an x86"
                   f" family such as c6a or m6a (ADR-0046, \"Machines\"). Found: {itype}")
    enc = _get(env, "network", "encrypt_pod_traffic")
    if enc is not True and family not in AWS_IN_TRANSIT_FAMILIES:
        out.append(f"network.encrypt_pod_traffic must be true in {env_file} with aws.instance_type {itype}: Nitro"
                   f" encrypts the traffic between instances only on the families of AWS's in-transit list"
                   f" (c6a, c6i, c7a, c7i, m6a, m6i, m7a, m7i, r6a, r6i and others; ADR-0046, \"Pod traffic"
                   f' encryption"), and {family} is not one of them. Set it to true, or choose such a family.'
                   f" Found: {enc if enc is not None else 'absent'}")
    return out


def _network_problems(env, aws, env_file, node_ips):
    out = []
    an = aws.get("network") if isinstance(aws.get("network"), dict) else {}
    extra = sorted(set(an) - AWS_NETWORK_KEYS)
    if extra:
        out.append(f"aws.network in {env_file} has only cidr, nodes, loadbalancer and vpn_private_ip. Found also:"
                   f" {', '.join(extra)}")
    bad = [k for k in ("cidr", "nodes", "loadbalancer") if k in an and _net(an[k]) is None]
    if bad:
        out.append(f"aws.network.{', aws.network.'.join(bad)} in {env_file} must be IPv4 networks written with"
                   f" their network address, like 10.0.1.0/24. Found: {', '.join(str(an[k]) for k in bad)}")
    cidr, nodes, lb = (_net(an.get(k)) for k in ("cidr", "nodes", "loadbalancer"))
    private = [ip_network("10.0.0.0/8"), ip_network("172.16.0.0/12"), ip_network("192.168.0.0/16")]
    if cidr is not None and not (16 <= cidr.prefixlen <= 28 and any(cidr.subnet_of(p) for p in private)):
        out.append(f"aws.network.cidr in {env_file} is a private range from a /16 to a /28, what a VPC takes"
                   f" (10.0.0.0/16 by default). Found: {cidr}")
    if cidr and nodes and lb:
        if not (nodes.subnet_of(cidr) and lb.subnet_of(cidr)):
            out.append(f"aws.network.nodes and aws.network.loadbalancer must be inside aws.network.cidr in {env_file}"
                       f" (ADR-0046, \"Network\"). Found: {nodes} and {lb} in {cidr}")
        if nodes.overlaps(lb):
            out.append(f"aws.network.nodes and aws.network.loadbalancer in {env_file} must be subnets that do not"
                       f" overlap: only the Network Load Balancer lives in its own (ADR-0046, \"Network\"). Found:"
                       f" {nodes} and {lb}")
        small = [str(n) for n in (nodes, lb) if n.prefixlen > 28]
        if small:
            out.append(f"A subnet of aws.network in {env_file} is smaller than a /28, the least a VPC subnet"
                       f" takes. Found: {', '.join(small)}")

    ips = {n: _addr(v) for n, v in node_ips.items()}
    vpn = _addr(an.get("vpn_private_ip")) if "vpn_private_ip" in an else None
    if "vpn_private_ip" in an and vpn is None:
        out.append(f"aws.network.vpn_private_ip in {env_file} is an IPv4 address in aws.network.nodes. Found:"
                   f" {an['vpn_private_ip']}")
    if nodes:
        outside = [f"{n} {node_ips[n]}" for n, a in ips.items() if a is None or a not in nodes]
        if outside:
            out.append(f"Nodes whose mainbus_node_ip is not an address in aws.network.nodes {nodes}:"
                       f" {', '.join(outside)} outside it. Set each node's private address in the subnet"
                       f" ({env_file}, mainbus_nodes).")
        if vpn is not None and vpn not in nodes:
            out.append(f"aws.network.vpn_private_ip {vpn} in {env_file} is outside aws.network.nodes {nodes}: it is"
                       " the floating secondary address of the node that holds the VPN (ADR-0046, \"VPN address\").")
        reserved = [f"{n} {a}" for n, a in ips.items() if a is not None and a in _reserved(nodes)]
        if vpn is not None and vpn in _reserved(nodes):
            reserved.append(f"vpn_private_ip {vpn}")
        if reserved:
            out.append(f"AWS keeps the first four addresses and the last of every subnet (ADR-0046, facts):"
                       f" {', '.join(reserved)} in {nodes}. Choose others.")
    used = [a for a in ips.values() if a is not None] + ([vpn] if vpn is not None else [])
    if len(used) != len(set(used)):
        out.append(f"A private address is used twice in {env_file} (the nodes' mainbus_node_ip and"
                   " aws.network.vpn_private_ip, which no node may have as its own): "
                   f"{', '.join(sorted({str(a) for a in used if used.count(a) > 1}))}")

    sources = _get(env, "firewall", "operator_sources")
    if isinstance(sources, list) and sources and sources != ["0.0.0.0/0"]:
        wide = [str(s) for s in sources if not (str(s).endswith("/32") and _net(s) is not None)]
        if wide:
            out.append("firewall.operator_sources on aws is either exactly [0.0.0.0/0] (open) or single addresses,"
                       f' each a /32: they become security group rules (ADR-0046, "Firewall"). Found: {", ".join(wide)}')
        if len(sources) > AWS_OPERATOR_SOURCES_MAX:
            out.append(f"firewall.operator_sources on aws lists {len(sources)} addresses: at most"
                       f" {AWS_OPERATOR_SOURCES_MAX}, so the security groups keep room under their 60 inbound rules.")
    node_networks = _get(env, "firewall", "node_networks")
    if nodes is not None and node_networks is not None and [str(n) for n in node_networks or []] != [str(nodes)]:
        out.append(f"firewall.node_networks on aws is exactly [{nodes}], the node subnet: never the load balancer's"
                   f" subnet or the whole VPC (ADR-0046, \"Network\"). Found: {node_networks}")
    return out


def _volume_problems(aws, env_file):
    volumes = aws.get("volumes")
    if volumes is None:
        return []
    if not isinstance(volumes, dict):
        return [f"aws.volumes in {env_file} maps root_gb, data_gb, images_gb, data_iops and data_throughput. Found:"
                f" {volumes}"]
    out = []
    extra = sorted(set(volumes) - set(AWS_VOLUME_DEFAULTS))
    if extra:
        out.append(f"aws.volumes in {env_file} has only {', '.join(AWS_VOLUME_DEFAULTS)}. Found also: {', '.join(extra)}")
    v = {**AWS_VOLUME_DEFAULTS, **{k: volumes[k] for k in volumes if k in AWS_VOLUME_DEFAULTS}}
    for key in ("root_gb", "data_gb", "images_gb"):
        size = v[key]
        least = AWS_ROOT_MIN_GB if key == "root_gb" else AWS_GP3_GIB[0]
        if not (_whole(size) and least <= size <= AWS_GP3_GIB[1]):
            out.append(f"aws.volumes.{key} in {env_file} is a whole number of GiB from {least} to {AWS_GP3_GIB[1]}"
                       f" (gp3). Found: {size}")
    iops, mib, data = v["data_iops"], v["data_throughput"], v["data_gb"]
    if not (_whole(iops) and AWS_GP3_IOPS[0] <= iops <= AWS_GP3_IOPS[1]
            and (not _whole(data) or iops <= 500 * max(data, 6))):
        out.append(f"aws.volumes.data_iops in {env_file} is a whole number from {AWS_GP3_IOPS[0]} (gp3's"
                   f" baseline, included) to {AWS_GP3_IOPS[1]}, and at most 500 per GiB of data_gb. Found: {iops}")
    if not (_whole(mib) and AWS_GP3_THROUGHPUT[0] <= mib <= AWS_GP3_THROUGHPUT[1]
            and (not _whole(iops) or mib * 4 <= iops)):
        out.append(f"aws.volumes.data_throughput in {env_file} is a whole number of MiB/s from {AWS_GP3_THROUGHPUT[0]}"
                   f" (gp3's baseline, included) to {AWS_GP3_THROUGHPUT[1]}, and at most a quarter of data_iops."
                   f" Found: {mib}")
    return out


def mainbus_aws_problems(env, env_file, node_ips, provider_addresses, node_hosts, env_name):
    """What is wrong with an aws environment, each with its fix.

    env: mainbus_env. env_file: its path, for the messages. node_ips: each
    node's private address (mainbus_node_ip). provider_addresses:
    provider.yml's mainbus_provider_addresses (loadbalancer, vpn).
    node_hosts: each node's ansible_host, '' where provider.yml gives none.
    env_name: the environment's name."""
    env = env or {}
    node_ips = dict(node_ips or {})
    provider_addresses = provider_addresses or {}
    node_hosts = dict(node_hosts or {})
    aws = env.get("aws") if isinstance(env.get("aws"), dict) else {}
    out = _account_problems(env, env_file, env_name)
    out += _instance_problems(env, aws, env_file)

    count = aws.get("nodes")
    if count is not None and count != len(node_ips):
        out.append(f"aws.nodes is {count}, but the inventory has {len(node_ips)} hosts in mainbus_nodes: make them"
                   " agree.")
    out += _network_problems(env, aws, env_file, node_ips)
    out += _volume_problems(aws, env_file)

    if "virtualization" in env:
        out.append(f"{env_file} has a virtualization section: on aws no node runs KubeVirt (ADR-0046)."
                   " Remove it, and vms.yaml from clusters/<env>/platform.yaml.")
    out += _bucket_problems(env, aws, env_file, env_name)

    missing = [k for k in ("loadbalancer", "vpn") if _addr(provider_addresses.get(k)) is None]
    no_host = sorted(n for n, h in node_hosts.items() if _addr(h) is None)
    if missing or no_host:
        what = [f"mainbus_provider_addresses.{k}" for k in missing] + [f"{n}'s ansible_host" for n in no_host]
        out.append(f"The provider's addresses are missing: {', '.join(what)} (environments/<env>/inventory/"
                   "provider.yml, generated, never edited). Run mainbus reserve, which creates them in AWS and"
                   " writes the file (ADR-0046).")
    vpn_endpoint = _get(env, "vpn", "endpoint")
    vpn = provider_addresses.get("vpn")
    if vpn_endpoint is not None and _addr(vpn) is not None and str(vpn_endpoint) != f"{vpn}:{AWS_VPN_PORT}":
        out.append(f"vpn.endpoint on aws is the VPN's Elastic IP on port {AWS_VPN_PORT}, {vpn}:{AWS_VPN_PORT}"
                   f' (provider.yml; ADR-0046, "VPN address"). Found: {vpn_endpoint}')
    return out


# What mainbus aws-bootstrap renders the IAM stack from.
AWS_BOOTSTRAP_KEYS = ("aws.account_id", "aws.region", "aws.backup_region", "backup_store.bucket",
                      "backup_store.region", "backup_store.endpoint", "logs.bucket")


def mainbus_aws_bootstrap_problems(env, env_file, env_name):
    """What mainbus aws-bootstrap refuses an environment for: only what the
    bootstrap stack is built from (the account, the regions, the buckets,
    the name, the budget); not the nodes or provider.yml, which come later."""
    env = env or {}
    if not isinstance(env.get("aws"), dict):
        return [f"{env_file} has no aws section: mainbus aws-bootstrap is for an environment on AWS (ADR-0046;"
                " examples/environments/aws-sample has every key)."]
    missing = [k for k in AWS_BOOTSTRAP_KEYS if _get(env, *k.split(".")) is None]
    if missing:
        return [f"{env_file} lacks {', '.join(missing)}, which mainbus aws-bootstrap builds the IAM stack from"
                " (https://docs.hardstaq.com/mainbus/aws.html; examples/environments/aws-sample has every key)."]
    return _account_problems(env, env_file, env_name) + _bucket_problems(env, env["aws"], env_file, env_name)


def _account_problems(env, env_file, env_name):
    """The name, the section's keys, the account, the regions, the budget."""
    aws = env.get("aws") if isinstance(env.get("aws"), dict) else {}
    out = []
    if len(str(env_name)) > AWS_ENV_NAME_MAX:
        out.append(f"The environment's name {env_name} has {len(str(env_name))} characters: at most"
                   f" {AWS_ENV_NAME_MAX} on aws, since the load balancer's target groups are named"
                   f" mainbus-<env>-https in 32 (ADR-0046, \"Names and tags\"). Choose a shorter one.")
    extra = sorted(set(aws) - AWS_KEYS)
    if extra:
        out.append(f"aws in {env_file} has no key {', '.join(extra)}: its keys are {', '.join(sorted(AWS_KEYS))}"
                   " (https://docs.hardstaq.com/mainbus/aws.html#the-environment-aws1; examples/environments/aws-sample).")
    account = aws.get("account_id")
    if account is not None and not (isinstance(account, str) and re.fullmatch(r"[0-9]{12}", account)):
        out.append(f"aws.account_id in {env_file} is the account's id, 12 digits written as a string in quotes"
                   f' ("123456789012": unquoted, YAML would drop a leading zero). Found: {account}')
    out += _region_problems(aws, env_file)
    budget = aws.get("budget")
    if budget is not None and not (
            isinstance(budget, dict) and set(budget) == {"monthly_usd", "email"}
            and isinstance(budget["monthly_usd"], (int, float)) and not isinstance(budget["monthly_usd"], bool)
            and budget["monthly_usd"] > 0
            and re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}",
                             str(budget["email"]))):
        out.append(f"aws.budget in {env_file} is optional, with exactly monthly_usd (a positive amount) and email"
                   f" (who AWS Budgets alerts): the bootstrap stack's cost alert (ADR-0046, \"Cost\"). Found: {budget}")
    return out


def _bucket_problems(env, aws, env_file, env_name):
    """The buckets: both in backup_region, at S3's regional endpoint, named
    after the environment (https://docs.hardstaq.com/mainbus/naming.html)."""
    out = []
    backup = aws.get("backup_region")
    region = _get(env, "backup_store", "region")
    if backup is not None and region is not None and region != backup:
        out.append(f"backup_store.region in {env_file} must be aws.backup_region, where both buckets are"
                   f' (ADR-0046, "The buckets"). Found: {region} and {backup}')
    endpoint = _get(env, "backup_store", "endpoint")
    if backup in AWS_REGIONS and endpoint is not None and str(endpoint) != f"https://s3.{backup}.amazonaws.com":
        out.append(f"backup_store.endpoint in {env_file} is S3's regional endpoint of aws.backup_region,"
                   f" https://s3.{backup}.amazonaws.com. Found: {endpoint}")
    bucket = _get(env, "backup_store", "bucket")
    expected = mainbus_aws_bucket(env_name)
    if bucket is not None and not re.fullmatch(re.escape(expected) + r"[a-z0-9]{0,8}", str(bucket)):
        out.append(f"backup_store.bucket in {env_file} is {expected}: mainbus and the environment's name without"
                   " the hyphens, lowercase letters and digits only (https://docs.hardstaq.com/mainbus/naming.html#the-backup-bucket),"
                   " with at most 8 more letters or digits only where S3's global names make it taken."
                   f" Found: {bucket}")
    logs = _get(env, "logs", "bucket")
    if bucket is not None and logs is not None and str(logs) != f"{bucket}logs":
        out.append(f"logs.bucket in {env_file} is the backup bucket's name and logs, {bucket}logs, in the same"
                   f' region (https://docs.hardstaq.com/mainbus/naming.html#the-logs-bucket). Found: {logs}')
    return out


def mainbus_aws_warnings(env):
    """What mainbus up says on every run of an aws environment without
    refusing it."""
    if _get(env or {}, "firewall", "operator_sources") == ["0.0.0.0/0"]:
        return ["firewall.operator_sources is open ([0.0.0.0/0]): SSH on every node and the API at the load"
                " balancer answer the whole internet, keys only (ADR-0046, \"Firewall\"). Restrict it to single"
                " addresses once the operator has fixed ones: on aws the security groups then filter the API"
                " too."]
    return []


# >>> The bootstrap stack (mainbus aws-bootstrap; roles/aws_bootstrap) >>>
# A customer managed policy holds 6,144 characters of JSON, whitespace not
# counted (IAM quotas); a user takes 10 such policies by default.
AWS_POLICY_MAX = 6144
AWS_POLICY_VERSION = "2012-10-17"
PLACEHOLDERS = ("account", "region", "backup_region", "env", "backup_bucket", "logs_bucket")


def mainbus_aws_policy(statements, values):
    """policies.yml's statements of one kind with its placeholders
    ({account}, {region}, ...) replaced by values."""
    vals = {k: str(values[k]) for k in PLACEHOLDERS if k in (values or {})}

    def fill(node):
        if isinstance(node, str):
            for k, v in vals.items():
                node = node.replace("{" + k + "}", v)
            return node
        if isinstance(node, list):
            return [fill(n) for n in node]
        if isinstance(node, dict):
            return {fill(k): fill(v) for k, v in node.items()}
        return node

    return fill(copy.deepcopy(statements or []))


def _policy_size(statements):
    return len(re.sub(r"\s", "", json.dumps({"Version": AWS_POLICY_VERSION, "Statement": statements},
                                            separators=(",", ":"))))


def mainbus_aws_policy_documents(statements, limit=AWS_POLICY_MAX):
    """The policy documents a kind's statements fill, each within limit
    characters (whitespace not counted), in order."""
    docs, current = [], []
    for st in statements or []:
        if current and _policy_size(current + [st]) > limit:
            docs.append(current)
            current = []
        current.append(st)
    if current:
        docs.append(current)
    return [{"Version": AWS_POLICY_VERSION, "Statement": d} for d in docs]


def _pascal(text):
    return "".join(p[:1].upper() + p[1:] for p in re.split(r"[-_]", str(text)) if p)


def mainbus_aws_bootstrap_template(policies, values, budget=None):
    """The CloudFormation template of the bootstrap stack mainbus-<env>-iam:
    one IAM user per kind with its customer managed policies, the node role
    and its instance profile, Elastic Load Balancing's service-linked role
    unless the account has it already (the parameter
    ElbServiceLinkedRole), an optional AWS Budgets alert,
    every taggable resource tagged mainbus/env. No access key: the account's
    administrator creates them in the console (https://docs.hardstaq.com/mainbus/aws.html#the-account-and-the-bootstrap).

    policies: policies.yml's aws_bootstrap_policies. values: the
    placeholders (env, account, region, backup_region, backup_bucket,
    logs_bucket). budget: aws.budget, or None."""
    env_name = str(values["env"])
    names = mainbus_aws_names(env_name)
    tags = [{"Key": AWS_TAG, "Value": env_name}]
    resources, outputs = {}, {}
    for kind, user in names["users"].items():
        uid = _pascal(kind) + "User"
        resources[uid] = {"Type": "AWS::IAM::User", "Properties": {"UserName": user, "Tags": tags}}
        statements = mainbus_aws_policy(policies[kind], values)
        for i, doc in enumerate(mainbus_aws_policy_documents(statements), 1):
            resources[f"{_pascal(kind)}Policy{i}"] = {
                "Type": "AWS::IAM::ManagedPolicy",
                "Properties": {"ManagedPolicyName": f"{user}-{i}",
                               "Description": f"MainBus {env_name}: {kind} (ADR-0046), part {i}",
                               "Users": [{"Ref": uid}], "PolicyDocument": doc}}
        outputs[uid] = {"Description": f"The IAM user of kind {kind}", "Value": {"Ref": uid}}
    node_docs = mainbus_aws_policy_documents(mainbus_aws_policy(policies["node"], values), 10240)
    resources["NodeRole"] = {
        "Type": "AWS::IAM::Role",
        "Properties": {
            "RoleName": names["node_role"],
            "Description": f"MainBus {env_name}: the nodes' VPN address reconcile (ADR-0046)",
            "AssumeRolePolicyDocument": {"Version": AWS_POLICY_VERSION, "Statement": [
                {"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"}, "Action": "sts:AssumeRole"}]},
            "Policies": [{"PolicyName": f"{names['node_role']}-{i}", "PolicyDocument": d}
                         for i, d in enumerate(node_docs, 1)],
            "MaxSessionDuration": 3600,
            "Tags": tags}}
    resources["NodeInstanceProfile"] = {
        "Type": "AWS::IAM::InstanceProfile",
        "Properties": {"InstanceProfileName": names["instance_profile"], "Roles": [{"Ref": "NodeRole"}]}}
    # The first load balancer or target group of an account makes Elastic
    # Load Balancing's service-linked role on its creator's behalf, which
    # needs iam:CreateServiceLinkedRole: no MainBus key holds it (mainbus
    # reserve's stack runs with cluster_write's own rights). So the bootstrap
    # stack's deploy makes it, once per account; "exists" where IAM, Roles lists
    # AWSServiceRoleForElasticLoadBalancing already (a load balancer made
    # before), since a second one is refused. Retained with the stack gone:
    # other load balancers of the account may use it.
    resources["ElasticLoadBalancingServiceLinkedRole"] = {
        "Type": "AWS::IAM::ServiceLinkedRole",
        "Condition": "CreateElasticLoadBalancingServiceLinkedRole",
        "DeletionPolicy": "Retain",
        "UpdateReplacePolicy": "Retain",
        "Properties": {"AWSServiceName": "elasticloadbalancing.amazonaws.com"}}
    outputs["NodeRoleArn"] = {"Description": "The nodes' role", "Value": {"Fn::GetAtt": ["NodeRole", "Arn"]}}
    outputs["NodeInstanceProfileArn"] = {"Description": "The nodes' instance profile",
                                         "Value": {"Fn::GetAtt": ["NodeInstanceProfile", "Arn"]}}
    if budget:
        resources["MonthlyBudget"] = {
            "Type": "AWS::Budgets::Budget",
            "Properties": {
                "Budget": {"BudgetName": names["stack"], "BudgetType": "COST", "TimeUnit": "MONTHLY",
                           "BudgetLimit": {"Amount": float(budget["monthly_usd"]), "Unit": "USD"}},
                "NotificationsWithSubscribers": [
                    {"Notification": {"NotificationType": kind, "ComparisonOperator": "GREATER_THAN",
                                      "Threshold": threshold, "ThresholdType": "PERCENTAGE"},
                     "Subscribers": [{"SubscriptionType": "EMAIL", "Address": str(budget["email"])}]}
                    for kind, threshold in (("ACTUAL", 80), ("FORECASTED", 100))]}}
    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": (f"MainBus {env_name}: the IAM users, their policies and the nodes' role (ADR-0046)."
                        f" Rendered by mainbus aws-bootstrap -e {env_name}; deployed by hand as the stack"
                        f" {names['iam_stack']} with CAPABILITY_NAMED_IAM. No access key: created in the console."),
        "Parameters": {
            "ElbServiceLinkedRole": {
                "Type": "String", "AllowedValues": ["create", "exists"], "Default": "create",
                "Description": ("create where IAM, Roles has no AWSServiceRoleForElasticLoadBalancing (a new"
                                " account); exists where it is listed already")}},
        "Conditions": {
            "CreateElasticLoadBalancingServiceLinkedRole": {
                "Fn::Equals": [{"Ref": "ElbServiceLinkedRole"}, "create"]}},
        "Resources": resources,
        "Outputs": outputs,
    }
# <<< The bootstrap stack <<<


class FilterModule:
    def filters(self):
        return {
            "mainbus_aws_problems": mainbus_aws_problems,
            "mainbus_aws_bootstrap_problems": mainbus_aws_bootstrap_problems,
            "mainbus_aws_warnings": mainbus_aws_warnings,
            "mainbus_aws_names": mainbus_aws_names,
            "mainbus_aws_bucket": mainbus_aws_bucket,
            "mainbus_aws_logical_id": mainbus_aws_logical_id,
            "mainbus_aws_tag_list": mainbus_aws_tag_list,
            "mainbus_aws_tag_dict": mainbus_aws_tag_dict,
            "mainbus_aws_volume_path": mainbus_aws_volume_path,
            "mainbus_aws_family": mainbus_aws_family,
            "mainbus_aws_in_transit": mainbus_aws_in_transit,
            "mainbus_aws_policy": mainbus_aws_policy,
            "mainbus_aws_policy_documents": mainbus_aws_policy_documents,
            "mainbus_aws_bootstrap_template": mainbus_aws_bootstrap_template,
        }
