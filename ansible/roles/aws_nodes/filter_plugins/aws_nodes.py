"""The judgements of the nodes on AWS (roles/aws_nodes; ADR-0046, "Servers,
image and first boot"; https://docs.hardstaq.com/mainbus/aws.html#the-nodes): pure functions of what
the Describe calls answered and of the environment, no Ansible state, no
call to AWS. Role-local (this role's filter_plugins), so the shared
filters stay as they are.

mainbus_aws_nodes_plan(found, spec) judges every node at once: create (no
instance), resume (an instance tagged mainbus/first-boot=pending, its
first boot stopped earlier) or keep, the AMI a create uses, and every
refusal before any change. mainbus_aws_up_problems(found, spec) is mainbus
up's preflight on aws (its group aws): the plan's refusals and what only
the preflight reads (the keys, the identities, the quotas, RunInstances
in DryRun, the workstation's mkfs.ext4).

found holds the module's results as they came (mainbus_aws, EC2's XML
names: instancesSet, tagSet, an empty list as '' where AWS names it
without Set), normalised here. spec: env, region, nodes, node_ips, hosts
(ansible_host), enis (mainbus_node_eni), allocations
(mainbus_node_allocation_id), provider (mainbus_provider_aws), addresses
(mainbus_provider_addresses), os_tags, instance_type, zone_id, root_gb.
"""

from __future__ import annotations

import os
import re

# A stack in one of these states holds what mainbus reserve made.
STACK_OK = ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE")
# An instance in these states exists for the judgement; terminated ones
# are gone (DescribeInstances lists them for an hour).
LIVE_STATES = ("pending", "running", "stopping", "stopped", "shutting-down")
TAG_ENV = "mainbus/env"
TAG_NODE = "mainbus/node"
TAG_ROLE = "mainbus/role"
TAG_FIRST_BOOT = "mainbus/first-boot"
TAG_DISK_SIZE = "mainbus/disk-size"
# On a seed snapshot once RunInstances launched an instance from it: that
# launch's ClientToken (<env>-<node>-<seed snapshot>) is spent, and EC2
# answers it again with that instance, terminated since, or with
# IdempotentParameterMismatch.
TAG_LAUNCHED = "mainbus/launched"
# The metadata options every node has (ADR-0046, "VPN address"): IMDSv2
# only, one hop (no pod reaches it), no tags in the metadata.
METADATA = {"httpTokens": "required", "httpPutResponseHopLimit": "1", "httpEndpoint": "enabled",
            "instanceMetadataTags": "disabled"}
# The Service Quotas mainbus up needs (ADR-0046): Running On-Demand Standard instances' vCPUs, and EC2-VPC
# Elastic IPs (the nodes', the VPN's, the load balancer's).
QUOTA_VCPU = "L-1216C47A"
QUOTA_EIP = "L-0263D0A3"
# mkfs.ext4 -d (populate from a directory) came with e2fsprogs 1.43.
MKFS_MIN = (1, 43)


def _list(value):
    """A list from the module's XML: '' or None for an empty one, a dict
    for a single entry where AWS did not name it as a set."""
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return []


def mainbus_aws_tag_filters(tags):
    """EC2 filters matching every tag of a dict: [{Name: tag:<key>, Value: [<value>]}]."""
    return [{"Name": f"tag:{k}", "Value": [str(v)]} for k, v in (tags or {}).items()]


def _tags(item):
    out = {}
    for t in _list((item or {}).get("tagSet")) + _list((item or {}).get("Tags")):
        if isinstance(t, dict):
            out[str(t.get("key", t.get("Key")))] = str(t.get("value", t.get("Value", "")))
    return out


def _result(found, name):
    """The result dict of one lookup (the module's registered return)."""
    r = (found or {}).get(name) or {}
    return r.get("result") if isinstance(r.get("result"), dict) else {}


def instances(result):
    """Every instance of a DescribeInstances result, normalised: id, state,
    type, tags, the volume of each device, the root device, the primary
    network interface, the metadata options."""
    out, seen = [], set()
    for reservation in _list((result or {}).get("reservationSet")):
        for i in _list(reservation.get("instancesSet")):
            if str(i.get("instanceId", "")) in seen:
                continue
            seen.add(str(i.get("instanceId", "")))
            volumes = {}
            for b in _list(i.get("blockDeviceMapping")):
                vid = ((b or {}).get("ebs") or {}).get("volumeId")
                if vid:
                    volumes[str(b.get("deviceName"))] = str(vid)
            enis = sorted(_list(i.get("networkInterfaceSet")),
                          key=lambda n: str(((n or {}).get("attachment") or {}).get("deviceIndex", "9")))
            meta = i.get("metadataOptions") if isinstance(i.get("metadataOptions"), dict) else {}
            out.append({
                "id": str(i.get("instanceId", "")),
                "state": str((i.get("instanceState") or {}).get("name", "")),
                "type": str(i.get("instanceType", "")),
                "tags": _tags(i),
                "volumes": volumes,
                "root_device": str(i.get("rootDeviceName", "")),
                "eni": str((enis[0] or {}).get("networkInterfaceId", "")) if enis else "",
                "vpc_id": str(i.get("vpcId", "")),
                "metadata": {k: str(meta.get(k, "")) for k in METADATA},
            })
    return out


def _by(items, key):
    return {str(i.get(key)): i for i in items if isinstance(i, dict) and i.get(key)}


def _image(images, spec):
    """The newest available AMI of mainbus node-image for this environment
    and release (its tags checked again, whatever the filter answered)."""
    want = {TAG_ENV: spec["env"], **{k: str(v) for k, v in (spec.get("os_tags") or {}).items()}}
    ok = [i for i in images if str(i.get("imageState", "available")) == "available"
          and all(_tags(i).get(k) == v for k, v in want.items())]
    if not ok:
        return None
    best = max(ok, key=lambda i: str(i.get("creationDate", "")))
    size = _tags(best).get(TAG_DISK_SIZE, "")
    return {"id": str(best.get("imageId")), "name": str(best.get("name", "")),
            "root_device": str(best.get("rootDeviceName") or "/dev/xvda"),
            "disk_size": int(size) if size.isdigit() else None}


def _outputs(stack):
    return {str(o.get("OutputKey")): str(o.get("OutputValue")) for o in _list((stack or {}).get("Outputs"))
            if isinstance(o, dict)}


def _logical(node):
    return "".join(p[:1].upper() + p[1:] for p in str(node).split("-") if p)


def provider_differences(stack, spec):
    """Where provider.yml (spec provider, addresses, hosts, enis,
    allocations) differs from the stack's Outputs: 'what: file X, stack Y'."""
    out = _outputs(stack)
    if not out:
        return []
    provider = spec.get("provider") or {}
    addresses = spec.get("addresses") or {}
    pairs = [("mainbus_provider_aws.vpc_id", provider.get("vpc_id"), "VpcId"),
             ("mainbus_provider_aws.nodes_subnet_id", provider.get("nodes_subnet_id"), "NodesSubnetId"),
             ("mainbus_provider_aws.loadbalancer_subnet_id", provider.get("loadbalancer_subnet_id"),
              "LoadBalancerSubnetId"),
             ("mainbus_provider_aws.nodes_security_group_id", provider.get("nodes_security_group_id"),
              "NodesSecurityGroupId"),
             ("mainbus_provider_aws.loadbalancer_security_group_id", provider.get("loadbalancer_security_group_id"),
              "LoadBalancerSecurityGroupId"),
             ("mainbus_provider_aws.placement_group", provider.get("placement_group"), "PlacementGroupName"),
             ("mainbus_provider_aws.loadbalancer_arn", provider.get("loadbalancer_arn"), "LoadBalancerArn"),
             ("mainbus_provider_aws.vpn_allocation_id", provider.get("vpn_allocation_id"), "VpnAllocationId"),
             ("mainbus_provider_aws.ingress_allocation_id", provider.get("ingress_allocation_id"),
              "IngressAllocationId"),
             ("mainbus_provider_addresses.loadbalancer", addresses.get("loadbalancer"), "IngressAddress"),
             ("mainbus_provider_addresses.vpn", addresses.get("vpn"), "VpnAddress")]
    for node in spec.get("nodes") or []:
        lid = _logical(node)
        pairs += [(f"{node}'s mainbus_node_eni", (spec.get("enis") or {}).get(node), f"{lid}NetworkInterfaceId"),
                  (f"{node}'s ansible_host", (spec.get("hosts") or {}).get(node), f"{lid}Address"),
                  (f"{node}'s mainbus_node_allocation_id", (spec.get("allocations") or {}).get(node),
                   f"{lid}AllocationId")]
    diff = [f"{what} is {mine or 'absent'}, the stack's {key} {out.get(key, 'absent')}"
            for what, mine, key in pairs if str(mine or "") != out.get(key, "")]
    stack_id = str((stack or {}).get("StackId", ""))
    if provider.get("stack_id") and stack_id and str(provider.get("stack_id")) != stack_id:
        diff.append(f"mainbus_provider_aws.stack_id is {provider.get('stack_id')}, the stack's id {stack_id}")
    return diff


def mainbus_aws_nodes_plan(found, spec):
    """Each node's action, the AMI a create uses, the instances, the seed
    snapshots left by an earlier run, the warnings and every refusal."""
    found = found or {}
    env = str(spec["env"])
    nodes = list(spec.get("nodes") or [])
    region = spec.get("region", "")
    reserve = f"mainbus reserve -e {env}"
    refusals, warnings = [], []
    provider = spec.get("provider") or {}

    # The stack: mainbus reserve's objects.
    stacks = _list(_result(found, "stack").get("Stacks"))
    stack = stacks[0] if stacks else None
    if stack is None:
        refusals.append(f"No stack mainbus-{env} in {region}: the nodes need mainbus reserve's network, addresses"
                        f" and load balancer first. Run {reserve} (ADR-0046, \"mainbus reserve\").")
    else:
        status = str(stack.get("StackStatus", ""))
        if status not in STACK_OK:
            refusals.append(f"The stack mainbus-{env} is {status}, not complete: run {reserve} again once it has"
                            f" settled (mainbus status shows its last events).")
        if _tags(stack).get(TAG_ENV) != env:
            refusals.append(f"The stack mainbus-{env} carries no tag mainbus/env={env}: it is not MainBus's"
                            f" ({reserve} creates it with the tag). Nothing was changed.")
        diff = provider_differences(stack, spec)
        if diff:
            refusals.append(f"provider.yml differs from the stack mainbus-{env}'s Outputs: {'; '.join(diff)}."
                            f" It is generated, never edited: run {reserve}, which writes it again.")

    # The subnet, the security group, the placement group.
    subnets = _by(_list(_result(found, "subnets").get("subnetSet")), "subnetId")
    subnet_id = str(provider.get("nodes_subnet_id", ""))
    subnet = subnets.get(subnet_id)
    if subnet is None:
        refusals.append(f"No subnet {subnet_id or '(none in provider.yml)'} in {region} for the nodes: run {reserve}.")
    elif str(subnet.get("availabilityZoneId", "")) != str(spec.get("zone_id", "")):
        refusals.append(f"The nodes' subnet {subnet_id} is in {subnet.get('availabilityZoneId')}, not aws.zone_id"
                        f" {spec.get('zone_id')}: the environment lives in one Availability Zone. Run {reserve}.")
    groups = _by(_list(_result(found, "security_groups").get("securityGroupInfo")), "groupId")
    sg = str(provider.get("nodes_security_group_id", ""))
    if sg not in groups:
        refusals.append(f"No security group {sg or '(none in provider.yml)'} for the nodes: run {reserve}.")
    pgs = {str(g.get("groupName")) for g in _list(_result(found, "placement_groups").get("placementGroupSet"))
           if isinstance(g, dict)}
    pg = str(provider.get("placement_group", ""))
    if pg not in pgs:
        refusals.append(f"No placement group {pg or '(none in provider.yml)'}: run {reserve}.")

    # Each node's network interface and Elastic IP, and its instance.
    enis = _by(_list(_result(found, "interfaces").get("networkInterfaceSet")), "networkInterfaceId")
    eips = _by(_list(_result(found, "addresses").get("addressesSet")), "allocationId")
    live = [i for i in instances(_result(found, "instances")) if i["state"] in LIVE_STATES]
    by_id = {i["id"]: i for i in live}
    actions, chosen = {}, {}
    for node in nodes:
        name = f"{env}-{node}"
        eni_id = str((spec.get("enis") or {}).get(node, ""))
        alloc = str((spec.get("allocations") or {}).get(node, ""))
        host = str((spec.get("hosts") or {}).get(node, ""))
        ip = str((spec.get("node_ips") or {}).get(node, ""))
        eni = enis.get(eni_id)
        if eni is None:
            refusals.append(f"{node}: no network interface {eni_id or '(none in provider.yml)'} in {region}. Run"
                            f" {reserve}.")
        else:
            if _tags(eni).get(TAG_ENV) != env:
                refusals.append(f"{node}: the network interface {eni_id} carries no tag mainbus/env={env}: not"
                                " MainBus's. Nothing was changed.")
            if str(eni.get("privateIpAddress", "")) != ip:
                refusals.append(f"{node}: the network interface {eni_id} has the address {eni.get('privateIpAddress')},"
                                f" not its mainbus_node_ip {ip}. Run {reserve}.")
            if subnet_id and str(eni.get("subnetId", "")) != subnet_id:
                refusals.append(f"{node}: the network interface {eni_id} is in subnet {eni.get('subnetId')}, not"
                                f" the nodes' {subnet_id}. Run {reserve}.")
        eip = eips.get(alloc)
        if eip is None:
            refusals.append(f"{node}: no Elastic IP {alloc or '(none in provider.yml)'} in {region}. Run {reserve}.")
        else:
            if str(eip.get("publicIp", "")) != host:
                refusals.append(f"{node}: the Elastic IP {alloc} is {eip.get('publicIp')}, provider.yml says {host}."
                                f" Run {reserve}, which writes provider.yml again.")
            if eni is not None and str(eip.get("networkInterfaceId", "")) != eni_id:
                refusals.append(f"{node}: the Elastic IP {alloc} is not associated with its network interface"
                                f" {eni_id} (it is with {eip.get('networkInterfaceId') or 'none'}). Run {reserve}.")

        named = [i for i in live if i["tags"].get("Name") == name]
        attached = str(((eni or {}).get("attachment") or {}).get("instanceId", "") or "")
        if attached and attached not in {i["id"] for i in named}:
            holder = by_id.get(attached)
            what = f"{attached} ({holder['tags'].get('Name', 'no Name tag')})" if holder else attached
            refusals.append(f"{node}: its network interface {eni_id} is in use by the instance {what}, which is not"
                            f" {name}. Nothing was changed: terminate that instance or detach the interface by hand,"
                            " then run again.")
        foreign = [i for i in named if i["tags"].get(TAG_ENV) != env]
        if foreign:
            refusals.append(f"{node}: the instance {', '.join(i['id'] for i in foreign)} is named {name} but carries"
                            f" no tag mainbus/env={env}: not MainBus's. Nothing was changed: rename or terminate it.")
        mine = [i for i in named if i["tags"].get(TAG_ENV) == env]
        if len(mine) > 1:
            refusals.append(f"{node}: {len(mine)} instances are named {name} ({', '.join(i['id'] for i in mine)}):"
                            " terminate all but one, then run again.")
        inst = mine[0] if len(mine) == 1 else None
        if inst is not None and inst["state"] == "shutting-down":
            refusals.append(f"{node}: the instance {inst['id']} is being terminated: run again once it is gone.")
        if inst is not None and inst["eni"] and inst["eni"] != eni_id:
            refusals.append(f"{node}: the instance {inst['id']} has the network interface {inst['eni']}, not its"
                            f" own {eni_id}. Terminate it (mainbus down), then run again.")
        chosen[node] = inst
        if inst is None:
            actions[node] = "create"
        elif inst["tags"].get(TAG_FIRST_BOOT) == "pending":
            actions[node] = "resume"
        else:
            actions[node] = "keep"
            if spec.get("instance_type") and inst["type"] != str(spec["instance_type"]):
                warnings.append(f"{node} runs as {inst['type']}, aws.instance_type is {spec['instance_type']}:"
                                " mainbus up never changes a running node's type. Change it node by node (stop,"
                                " change the type in the console, start), or keep the old one.")

    # What a create needs: the AMI of mainbus node-image, the type in the zone.
    image = _image(_list(_result(found, "images").get("imagesSet")), spec)
    creates = [n for n in nodes if actions.get(n) == "create"]
    if creates:
        if image is None:
            os_name = (spec.get("os_tags") or {}).get("mainbus/os", "?")
            refusals.append(f"No AMI tagged mainbus/env={env} and mainbus/os={os_name} (this release's node image)"
                            f" in {region}, which {', '.join(creates)} would be created from. Run mainbus node-image"
                            f" -e {env} (ADR-0046, \"mainbus node-image\").")
        elif image["disk_size"] is not None and image["disk_size"] > int(spec.get("root_gb") or 0):
            refusals.append(f"The AMI {image['id']} needs a root volume of {image['disk_size']} GiB, more than"
                            f" aws.volumes.root_gb {spec.get('root_gb')}: raise root_gb in environment.yml.")
        offered = {str(o.get("instanceType")) for o in
                   _list(_result(found, "offerings").get("instanceTypeOfferingSet")) if isinstance(o, dict)}
        if str(spec.get("instance_type")) not in offered:
            refusals.append(f"aws.instance_type {spec.get('instance_type')} is not offered in {spec.get('zone_id')}"
                            f" ({region}), where {', '.join(creates)} would be created. Choose a type the zone"
                            " offers (the EC2 console, Instance types, filter by Availability Zone).")

    seeds = {}
    for s in _list(_result(found, "seeds").get("snapshotSet")):
        t = _tags(s)
        if t.get(TAG_ENV) == env and t.get(TAG_ROLE) == "seed" and t.get(TAG_NODE) in nodes:
            seeds.setdefault(t[TAG_NODE], []).append({"id": str(s.get("snapshotId")), "state": str(s.get("status", "")),
                                                      "description": str(s.get("description", "")),
                                                      "launched": str(t.get(TAG_LAUNCHED, ""))})
    return {"actions": actions, "instances": chosen, "image": image, "seeds": {n: seeds.get(n, []) for n in nodes},
            "refusals": refusals, "warnings": warnings}


def mainbus_aws_seed_snapshot(seeds, description):
    """The completed seed snapshot of an earlier run with this
    description (the script's digest in it) that no launch has used yet, or
    None. A seed an instance was launched from is spent: that instance is
    gone (the node is to create again), and its ClientToken with it."""
    ok = [s for s in seeds or [] if s.get("description") == description and s.get("state") == "completed"
          and not s.get("launched")]
    return ok[0] if ok else None


def mainbus_aws_identity_problem(result, kind, env, account):
    """What is wrong with sts:GetCallerIdentity's answer for a kind, or ''."""
    r = (result or {}).get("result") or {}
    err = (result or {}).get("error") or {}
    user = f"mainbus-{env}-{kind.replace('_', '-')}"
    want = f"arn:aws:iam::{account}:user/{user}"
    fix = f"mainbus aws-key-set -e {env} --kind {kind} --force"
    if err or (result or {}).get("failed") or not r:
        why = err.get("code") or (result or {}).get("msg") or "no answer"
        return (f"AWS refused the {kind} key (sts:GetCallerIdentity: {why}): it is revoked or mistyped. Make a"
                f" new access key for the IAM user {user} in the IAM console, then {fix}.")
    if str(r.get("Account", "")) != str(account):
        return (f"The {kind} key belongs to the account {r.get('Account') or '?'}, not aws.account_id {account}:"
                f" a key of another account. Make one for {user} in account {account}, then {fix}.")
    if str(r.get("Arn", "")) != want:
        return (f"The {kind} key is {r.get('Arn') or '?'}'s, not the IAM user {user}'s ({want}): each kind has its"
                f" own user (ADR-0046, \"Credentials\"). Make a key for {user}, then {fix}.")
    return ""


def mainbus_aws_identity_problems(identities, env, account):
    """mainbus_aws_identity_problem of each kind's answer ({kind: result})."""
    out = [mainbus_aws_identity_problem(r, k, env, account) for k, r in (identities or {}).items()]
    return [p for p in out if p]


def mainbus_aws_missing_kinds(kinds):
    """The kinds whose two variables (MAINBUS_AWS_<KIND>_ACCESS_KEY_ID and
    ..._SECRET_ACCESS_KEY) are not both in the environment of this
    ansible-playbook process, where bin/mainbus sets them. Only their
    presence is read, never their values."""
    missing = []
    for kind in kinds or []:
        prefix = f"MAINBUS_AWS_{str(kind).upper()}_"
        if not (os.environ.get(prefix + "ACCESS_KEY_ID") and os.environ.get(prefix + "SECRET_ACCESS_KEY")):
            missing.append(str(kind))
    return missing


def _version(text):
    m = re.search(r"(\d+)\.(\d+)", str(text or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def mainbus_aws_up_problems(found, spec):
    """mainbus up's preflight on aws (roles/preflight, group aws): every
    problem with its fix. found also holds missing (kinds without a key),
    identities ({kind: result}), errors (lookups AWS refused), quotas
    ({code: value or None}), vcpus (the type's vCPUs), dry_runs ({node:
    error code}), mkfs (mkfs.ext4 -V's text, None when not run)."""
    found = found or {}
    env = str(spec["env"])
    out = []
    missing = [f"MAINBUS_AWS_{str(k).upper()}_* ({k})" for k in found.get("missing") or []]
    if missing:
        out.append(f"The AWS keys mainbus up needs are not in this run's environment: {', '.join(missing)}. Run"
                   f" mainbus up -e {env}: bin/mainbus decrypts them from environments/{env}/secrets/aws.sops.yaml"
                   " (one PIN and touch of the operator's hardware key) and hands them to this run only; store a missing kind with"
                   f" mainbus aws-key-set -e {env} --kind <kind> (https://docs.hardstaq.com/mainbus/aws.html#how-a-run-gets-the-keys).")
    identities = found.get("identities") or {}
    bad = [mainbus_aws_identity_problem(r, k, env, spec.get("account", "")) for k, r in identities.items()]
    out += [b for b in bad if b]
    if missing or [b for b in bad if b] or not found.get("looked_up", True):
        return out
    errors = [e for e in (found.get("errors") or []) if e]
    if errors:
        out.append(f"AWS did not answer mainbus up's preflight lookups with the cluster_write key: {'; '.join(errors)}."
                   f" AccessDenied or UnauthorizedOperation means the key's policy lacks a read (mainbus aws-bootstrap"
                   f" -e {env}, then update the stack mainbus-{env}-iam).")
        return out
    plan = mainbus_aws_nodes_plan(found, spec)
    out += plan["refusals"]
    creates = [n for n, a in plan["actions"].items() if a == "create"]
    quotas = found.get("quotas") or {}
    nodes = len(spec.get("nodes") or [])
    vcpus = found.get("vcpus")
    vq = quotas.get(QUOTA_VCPU)
    if vq is not None and isinstance(vcpus, int) and float(vq) < nodes * vcpus:
        out.append(f"The account's quota of On-Demand Standard vCPUs in {spec.get('region')} is {int(float(vq))}:"
                   f" {nodes} nodes of {spec.get('instance_type')} need {nodes * vcpus}. Ask for more in the Service"
                   f" Quotas console (Amazon EC2, {QUOTA_VCPU}); new accounts start low.")
    eq = quotas.get(QUOTA_EIP)
    if eq is not None and float(eq) < nodes + 2:
        out.append(f"The account's quota of Elastic IPs in {spec.get('region')} is {int(float(eq))}: the environment"
                   f" holds {nodes + 2} (one per node, the VPN's, the load balancer's). Ask for more in the Service"
                   f" Quotas console (Amazon EC2, {QUOTA_EIP}).")
    unknown = [c for c in (QUOTA_VCPU, QUOTA_EIP) if quotas.get(c) is None and c in quotas]
    if unknown:
        out.append(f"Service Quotas did not answer for {', '.join(unknown)} in {spec.get('region')} with the"
                   " cluster_write key: its policy needs servicequotas:GetServiceQuota.")
    denied = {n: c for n, c in (found.get("dry_runs") or {}).items() if n in creates and c != "DryRunOperation"}
    if denied:
        out.append("RunInstances in DryRun was refused for " + ", ".join(f"{n} ({c or 'no answer'})"
                                                                         for n, c in sorted(denied.items()))
                   + f": mainbus up could not create the node. UnauthorizedOperation means the cluster_write policy"
                   f" lacks ec2:RunInstances or iam:PassRole of mainbus-{env}-node, or a tag condition refuses it"
                   f" (mainbus aws-bootstrap -e {env}, update the stack mainbus-{env}-iam; mainbus aws-smoke -e {env}).")
    mkfs = found.get("mkfs")
    if creates and mkfs is not None:
        v = _version(mkfs)
        if v is None or v < MKFS_MIN:
            out.append(f"mkfs.ext4 on this workstation is {str(mkfs).strip() or 'missing'}: the nodes' first-boot"
                       " seed is built with mkfs.ext4 -d, e2fsprogs 1.43 or later. Install e2fsprogs from the"
                       " distribution's packages.")
    return out


class FilterModule:
    def filters(self):
        return {
            "mainbus_aws_nodes_plan": mainbus_aws_nodes_plan,
            "mainbus_aws_up_problems": mainbus_aws_up_problems,
            "mainbus_aws_seed_snapshot": mainbus_aws_seed_snapshot,
            "mainbus_aws_identity_problem": mainbus_aws_identity_problem,
            "mainbus_aws_instances": instances,
            "mainbus_aws_identity_problems": mainbus_aws_identity_problems,
            "mainbus_aws_missing_kinds": mainbus_aws_missing_kinds,
            "mainbus_aws_list": _list,
            "mainbus_aws_tag_filters": mainbus_aws_tag_filters,
            "mainbus_aws_tags_of": _tags,
        }
