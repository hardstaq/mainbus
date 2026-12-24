"""mainbus reserve on aws (ADR-0046, "Stable objects";
https://docs.hardstaq.com/mainbus/aws.html#mainbus-reserve): the CloudFormation stack mainbus-<env> and the
judgements of its runs, as pure functions of the environment, the
inventory and what AWS answered. No call to AWS here; tasks/ make them
with mainbus_aws, and tests/aws_reserve checks these on fixtures.

aws_reserve_template      the stack's template (a dict; JSON, minified, is what is sent)
aws_reserve_template_body the template as sent: minified JSON, keys in a fixed order
aws_reserve_guarded       the logical ids the stack policy keeps from replacement and deletion
aws_reserve_stack_policy  that policy
aws_reserve_judge         what apply, plan or absent does with the stack DescribeStacks found
aws_reserve_changes       a change set's changes as lines, and the refused replacements
aws_reserve_provider      provider.yml's content (a dict) from the stack's Outputs
aws_reserve_first_failure the first FAILED event of an operation and its reason
aws_reserve_template_diff the resources two templates differ in (plan without a change set)
aws_reserve_resource_lines the resources of a template as plan lines (a stack to create)
aws_reserve_outputs       a stack's Outputs as a dict
aws_reserve_live_instances the instances of DescribeInstances results not terminated
aws_reserve_provider_yaml provider.yml's text
"""

from __future__ import annotations

import json

import yaml

TAG = "mainbus/env"
# What a template body may weigh when sent inline (CloudFormation quotas).
TEMPLATE_MAX = 51200
VPN_PORT = 51821
# The load balancer's three services (ADR-0046, "Ingress and API"): ingress
# with PROXY protocol v2 to Traefik's hostPorts, the API without it.
SERVICES = (
    ("Http", "http", 80, True),
    ("Https", "https", 443, True),
    ("Api", "api", 6443, False),
)
# The stack's states that refuse apply, with the fix (CloudFormation's
# stack status codes). UPDATE_ROLLBACK_COMPLETE is not one: a failed update
# rolled back leaves the stack as it was, and the next apply proceeds.
REFUSED_STATES = {
    "CREATE_FAILED": "its first create failed",
    "ROLLBACK_COMPLETE": "its first create failed and was rolled back",
    "ROLLBACK_FAILED": "its first create failed and so did the rollback",
    "DELETE_FAILED": "a delete failed",
    "UPDATE_ROLLBACK_FAILED": "an update failed and so did its rollback",
    "UPDATE_FAILED": "an update failed",
    "IMPORT_ROLLBACK_FAILED": "an import failed and so did its rollback",
    "IMPORT_ROLLBACK_COMPLETE": "an import was rolled back",
    "REVIEW_IN_PROGRESS": "it holds only a change set nobody executed, no resource",
}
FIXES = {
    "CREATE_FAILED": "mainbus purge -e {env} deletes it (no instance exists yet), then run mainbus reserve again",
    "ROLLBACK_COMPLETE": "mainbus purge -e {env} deletes it (no instance exists yet), then run mainbus reserve"
                         " again",
    "ROLLBACK_FAILED": "delete it in the CloudFormation console (termination protection off first), then run"
                       " mainbus reserve again",
    "DELETE_FAILED": "run mainbus purge -e {env} again, or delete the resource the events name in the console",
    "UPDATE_ROLLBACK_FAILED": "continue the rollback in the CloudFormation console (Stack actions, Continue update"
                              " rollback), then run mainbus reserve again",
    "UPDATE_FAILED": "wait for its rollback, then run mainbus reserve again",
    "IMPORT_ROLLBACK_FAILED": "continue the rollback in the CloudFormation console",
    "IMPORT_ROLLBACK_COMPLETE": "MainBus imports nothing: check who changed the stack, then run mainbus reserve"
                                " again",
    "REVIEW_IN_PROGRESS": "delete it in the CloudFormation console, then run mainbus reserve again",
}


def _logical_id(node):
    return "".join(p[:1].upper() + p[1:] for p in str(node).split("-") if p)


def _tags(env_name, name=None, role=None, node=None):
    out = []
    if name:
        out.append({"Key": "Name", "Value": name})
    out.append({"Key": TAG, "Value": env_name})
    if node:
        out.append({"Key": "mainbus/node", "Value": node})
    if role:
        out.append({"Key": "mainbus/role", "Value": role})
    return out


def _sources(env):
    """firewall.operator_sources, as the security groups take them."""
    sources = ((env or {}).get("firewall") or {}).get("operator_sources") or []
    return [str(s) for s in sources]


def aws_reserve_missing(env, paths):
    """The dotted paths (aws.network.cidr) env lacks."""
    out = []
    for path in paths or []:
        node = env
        for part in str(path).split("."):
            node = node.get(part) if isinstance(node, dict) else None
        if node is None:
            out.append(str(path))
    return out


def aws_reserve_node_ids(nodes):
    """{node: its logical id part} of a list of node names."""
    return {str(n): _logical_id(n) for n in nodes or []}


def _fixed_ids():
    ids = {"Vpc", "InternetGateway", "GatewayAttachment", "RouteTable", "DefaultRoute", "NodesSubnet",
           "NodesSubnetRoutes", "LoadBalancerSubnet", "LoadBalancerSubnetRoutes", "NodesSecurityGroup",
           "LoadBalancerSecurityGroup", "NodesFromNodes", "PlacementGroup", "VpnAddress", "IngressAddress",
           "LoadBalancer"}
    for part, _, _, _ in SERVICES:
        ids |= {f"{part}Targets", f"{part}Listener", f"NodesFromLoadBalancer{part}", f"LoadBalancerToNodes{part}"}
    return ids


def aws_reserve_problems(nodes):
    """What keeps the nodes' names from logical ids of their own: two
    nodes with the same id, or one whose ids are the stack's fixed ones."""
    ids = aws_reserve_node_ids(nodes)
    out = []
    seen = {}
    for node, lid in ids.items():
        if not lid.isalnum():
            out.append(f"The node name {node} gives no CloudFormation logical id (letters, digits and hyphens"
                       " only).")
        if lid in seen:
            out.append(f"The nodes {seen[lid]} and {node} give the same logical id {lid} in the stack: rename one.")
        seen[lid] = node
    fixed = _fixed_ids()
    clash = [f"{n} ({ids[n]}{s})" for n in ids for s in ("Eni", "Address", "AddressAssociation")
             if ids[n] + s in fixed]
    if clash:
        out.append(f"Node names whose logical ids are the stack's own: {', '.join(clash)}. Rename them.")
    return out


def aws_reserve_guarded(nodes):
    """The logical ids the stack policy keeps from Update:Replace and
    Update:Delete: what holds an address or the network (ADR-0046, "Stable
    objects"). Replacing one changes a public address (DNS, VPN peers, the
    kubeconfig) or a private one."""
    ids = ["Vpc", "NodesSubnet", "LoadBalancerSubnet", "VpnAddress", "IngressAddress", "LoadBalancer"]
    for lid in aws_reserve_node_ids(nodes).values():
        ids += [f"{lid}Eni", f"{lid}Address"]
    return ids


def aws_reserve_stack_policy(nodes, allow_replace=False):
    """The stack policy: every update allowed but replacing or deleting a
    guarded resource; with allow_replace (only for one execution, -e
    aws_reserve_allow_replace=true) everything."""
    statements = [{"Effect": "Allow", "Action": "Update:*", "Principal": "*", "Resource": "*"}]
    if not allow_replace:
        statements.append({"Effect": "Deny", "Action": ["Update:Replace", "Update:Delete"], "Principal": "*",
                           "Resource": [f"LogicalResourceId/{lid}" for lid in aws_reserve_guarded(nodes)]})
    return {"Statement": statements}


def aws_reserve_template(env, env_name, node_ips, health=None):
    """The stack mainbus-<env> (ADR-0046, "Stable objects"): the VPC with
    its two public subnets in one Availability Zone, the internet gateway,
    the security groups, the placement group, each node's network
    interface at its fixed private address with its Elastic IP, the VPN's
    Elastic IP (associated by keepalived, never here), the Network Load
    Balancer at its own Elastic IP with its security group, three ip target
    groups with the nodes registered statically and three listeners.

    env: mainbus_env. env_name: the environment's name. node_ips: {node:
    mainbus_node_ip}, in the inventory's order. health: the target groups'
    health check timing {interval, timeout, healthy, unhealthy}."""
    env = env or {}
    aws = env.get("aws") or {}
    net = aws.get("network") or {}
    h = {"interval": 10, "timeout": 5, "healthy": 2, "unhealthy": 2, "deregistration_delay": 30,
         **(health or {})}
    prefix = f"mainbus-{env_name}"
    sources = _sources(env)
    zone_id = str(aws.get("zone_id", ""))
    ids = aws_reserve_node_ids(node_ips)
    ref = lambda lid: {"Ref": lid}  # noqa: E731
    sg_id = lambda lid: {"Fn::GetAtt": [lid, "GroupId"]}  # noqa: E731

    r = {}
    r["Vpc"] = {"Type": "AWS::EC2::VPC", "Properties": {
        "CidrBlock": str(net.get("cidr", "")), "EnableDnsSupport": True, "EnableDnsHostnames": True,
        "Tags": _tags(env_name, prefix)}}
    r["InternetGateway"] = {"Type": "AWS::EC2::InternetGateway", "Properties": {"Tags": _tags(env_name, prefix)}}
    r["GatewayAttachment"] = {"Type": "AWS::EC2::VPCGatewayAttachment", "Properties": {
        "VpcId": ref("Vpc"), "InternetGatewayId": ref("InternetGateway")}}
    r["RouteTable"] = {"Type": "AWS::EC2::RouteTable", "Properties": {
        "VpcId": ref("Vpc"), "Tags": _tags(env_name, prefix)}}
    r["DefaultRoute"] = {"Type": "AWS::EC2::Route", "DependsOn": "GatewayAttachment", "Properties": {
        "RouteTableId": ref("RouteTable"), "DestinationCidrBlock": "0.0.0.0/0",
        "GatewayId": ref("InternetGateway")}}
    for lid, cidr, name in (("NodesSubnet", net.get("nodes"), f"{prefix}-nodes"),
                            ("LoadBalancerSubnet", net.get("loadbalancer"), f"{prefix}-loadbalancer")):
        # No public address at launch: each node has its Elastic IP, and only
        # the load balancer lives in its subnet.
        r[lid] = {"Type": "AWS::EC2::Subnet", "Properties": {
            "VpcId": ref("Vpc"), "CidrBlock": str(cidr or ""), "AvailabilityZoneId": zone_id,
            "MapPublicIpOnLaunch": False, "Tags": _tags(env_name, name)}}
        r[f"{lid}Routes"] = {"Type": "AWS::EC2::SubnetRouteTableAssociation", "Properties": {
            "SubnetId": ref(lid), "RouteTableId": ref("RouteTable")}}

    # The nodes' security group: SSH from the operator, the VPN from
    # anywhere, ICMP, everything from the other nodes, and 80, 443, 6443 from
    # the load balancer's group only (rules of their own below, since the
    # two groups name each other). Outbound open (images, updates, the
    # buckets).
    r["NodesSecurityGroup"] = {"Type": "AWS::EC2::SecurityGroup", "Properties": {
        "GroupName": f"{prefix}-nodes",
        "GroupDescription": f"MainBus {env_name}: the nodes (ADR-0046)",
        "VpcId": ref("Vpc"),
        "SecurityGroupIngress": (
            [{"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "CidrIp": s,
              "Description": "SSH from firewall.operator_sources"} for s in sources]
            + [{"IpProtocol": "udp", "FromPort": VPN_PORT, "ToPort": VPN_PORT, "CidrIp": "0.0.0.0/0",
                "Description": "The VPN (wg-portal)"},
               {"IpProtocol": "icmp", "FromPort": -1, "ToPort": -1, "CidrIp": "0.0.0.0/0",
                "Description": "ICMP"}]),
        "SecurityGroupEgress": [{"IpProtocol": "-1", "CidrIp": "0.0.0.0/0", "Description": "Everything out"}],
        "Tags": _tags(env_name, f"{prefix}-nodes", "server")}}
    r["NodesFromNodes"] = {"Type": "AWS::EC2::SecurityGroupIngress", "Properties": {
        "GroupId": sg_id("NodesSecurityGroup"), "IpProtocol": "-1",
        "SourceSecurityGroupId": sg_id("NodesSecurityGroup"), "Description": "Every node from the others"}}

    # The load balancer's security group: ingress from anywhere, the API
    # from the operator only (the API filtered at the load balancer, which
    # Hetzner cannot), ICMP's fragmentation needed both ways (path MTU).
    # Its inline egress rule replaces the default allow-all, so it sends
    # only to the nodes' group on the three ports (rules below).
    r["LoadBalancerSecurityGroup"] = {"Type": "AWS::EC2::SecurityGroup", "Properties": {
        "GroupName": f"{prefix}-ingress",
        "GroupDescription": f"MainBus {env_name}: the Network Load Balancer (ADR-0046)",
        "VpcId": ref("Vpc"),
        "SecurityGroupIngress": (
            [{"IpProtocol": "tcp", "FromPort": p, "ToPort": p, "CidrIp": "0.0.0.0/0",
              "Description": f"Ingress {p}"} for p in (80, 443)]
            + [{"IpProtocol": "tcp", "FromPort": 6443, "ToPort": 6443, "CidrIp": s,
                "Description": "The API from firewall.operator_sources"} for s in sources]
            + [{"IpProtocol": "icmp", "FromPort": 3, "ToPort": 4, "CidrIp": "0.0.0.0/0",
                "Description": "Fragmentation needed (path MTU)"}]),
        "SecurityGroupEgress": [{"IpProtocol": "icmp", "FromPort": 3, "ToPort": 4,
                                 "CidrIp": str(net.get("nodes", "")),
                                 "Description": "Fragmentation needed (path MTU)"}],
        "Tags": _tags(env_name, f"{prefix}-ingress", "ingress")}}
    for part, _, port, _ in SERVICES:
        r[f"NodesFromLoadBalancer{part}"] = {"Type": "AWS::EC2::SecurityGroupIngress", "Properties": {
            "GroupId": sg_id("NodesSecurityGroup"), "IpProtocol": "tcp", "FromPort": port, "ToPort": port,
            "SourceSecurityGroupId": sg_id("LoadBalancerSecurityGroup"),
            "Description": f"{port} from the load balancer"}}
        r[f"LoadBalancerToNodes{part}"] = {"Type": "AWS::EC2::SecurityGroupEgress", "Properties": {
            "GroupId": sg_id("LoadBalancerSecurityGroup"), "IpProtocol": "tcp", "FromPort": port, "ToPort": port,
            "DestinationSecurityGroupId": sg_id("NodesSecurityGroup"),
            "Description": f"{port} to the nodes"}}

    # The nodes reach the API at the load balancer too (kubectl --server of
    # mainbus up and mainbus maintain on a server node, the kubeconfig
    # role): through the internet gateway to its public address, so from
    # their own Elastic IPs, which firewall.operator_sources never lists.
    # Each node's address, whatever the operator's sources are.
    for node in node_ips:
        lid = ids[node]
        r[f"LoadBalancerApiFrom{lid}"] = {"Type": "AWS::EC2::SecurityGroupIngress", "Properties": {
            "GroupId": sg_id("LoadBalancerSecurityGroup"), "IpProtocol": "tcp", "FromPort": 6443, "ToPort": 6443,
            "CidrIp": {"Fn::Sub": f"${{{lid}Address}}/32"},
            "Description": f"The API from {node}'s Elastic IP"}}

    r["PlacementGroup"] = {"Type": "AWS::EC2::PlacementGroup", "Properties": {
        "Strategy": "spread", "Tags": _tags(env_name, prefix)}}

    # Each node's network interface at its fixed address, which outlives
    # its instance (attached at RunInstances, never deleted with it), and
    # its Elastic IP associated to that address: mainbus down keeps both.
    for node, ip in node_ips.items():
        lid = ids[node]
        r[f"{lid}Eni"] = {"Type": "AWS::EC2::NetworkInterface", "Properties": {
            "SubnetId": ref("NodesSubnet"), "PrivateIpAddress": str(ip),
            "GroupSet": [sg_id("NodesSecurityGroup")],
            "Description": f"MainBus {env_name}: {node}",
            "Tags": _tags(env_name, f"{prefix}-{node}", "server", node)}}
        r[f"{lid}Address"] = {"Type": "AWS::EC2::EIP", "DependsOn": "GatewayAttachment", "Properties": {
            "Domain": "vpc", "Tags": _tags(env_name, f"{prefix}-{node}", "server", node)}}
        r[f"{lid}AddressAssociation"] = {"Type": "AWS::EC2::EIPAssociation", "Properties": {
            "AllocationId": {"Fn::GetAtt": [f"{lid}Address", "AllocationId"]},
            "NetworkInterfaceId": ref(f"{lid}Eni"), "PrivateIpAddress": str(ip)}}

    # The VPN's Elastic IP: keepalived's reconcile associates it to the
    # floating secondary address on the holder's interface, never the stack.
    r["VpnAddress"] = {"Type": "AWS::EC2::EIP", "DependsOn": "GatewayAttachment", "Properties": {
        "Domain": "vpc", "Tags": _tags(env_name, f"{prefix}-vpn", "vpn")}}
    r["IngressAddress"] = {"Type": "AWS::EC2::EIP", "DependsOn": "GatewayAttachment", "Properties": {
        "Domain": "vpc", "Tags": _tags(env_name, f"{prefix}-ingress", "ingress")}}

    # Created with its security group: a Network Load Balancer created
    # without one can never have one.
    r["LoadBalancer"] = {"Type": "AWS::ElasticLoadBalancingV2::LoadBalancer", "DependsOn": "GatewayAttachment",
                         "Properties": {
        "Name": prefix, "Type": "network", "Scheme": "internet-facing", "IpAddressType": "ipv4",
        "SubnetMappings": [{"SubnetId": ref("LoadBalancerSubnet"),
                            "AllocationId": {"Fn::GetAtt": ["IngressAddress", "AllocationId"]}}],
        "SecurityGroups": [sg_id("LoadBalancerSecurityGroup")],
        "Tags": _tags(env_name, prefix, "ingress")}}
    for part, short, port, proxy in SERVICES:
        props = {
            "Name": f"{prefix}-{short}", "Protocol": "TCP", "Port": port, "TargetType": "ip",
            "IpAddressType": "ipv4", "VpcId": ref("Vpc"),
            "Targets": [{"Id": str(ip), "Port": port} for ip in node_ips.values()],
            "HealthCheckEnabled": True, "HealthCheckPort": "traffic-port",
            "HealthCheckIntervalSeconds": int(h["interval"]), "HealthCheckTimeoutSeconds": int(h["timeout"]),
            "HealthyThresholdCount": int(h["healthy"]), "UnhealthyThresholdCount": int(h["unhealthy"]),
            "TargetGroupAttributes": [
                {"Key": "proxy_protocol_v2.enabled", "Value": "true" if proxy else "false"},
                {"Key": "preserve_client_ip.enabled", "Value": "false"},
                {"Key": "deregistration_delay.timeout_seconds", "Value": str(int(h["deregistration_delay"]))}],
            "Tags": _tags(env_name, f"{prefix}-{short}", "ingress")}
        if part == "Api":
            # Fails on a node cut off from etcd's quorum (anonymous /readyz,
            # cluster_access), where a TCP check would keep it.
            props.update({"HealthCheckProtocol": "HTTPS", "HealthCheckPath": "/readyz",
                          "Matcher": {"HttpCode": "200"}})
        else:
            props["HealthCheckProtocol"] = "TCP"
        r[f"{part}Targets"] = {"Type": "AWS::ElasticLoadBalancingV2::TargetGroup", "Properties": props}
        r[f"{part}Listener"] = {"Type": "AWS::ElasticLoadBalancingV2::Listener", "Properties": {
            "LoadBalancerArn": ref("LoadBalancer"), "Protocol": "TCP", "Port": port,
            "DefaultActions": [{"Type": "forward", "TargetGroupArn": ref(f"{part}Targets")}],
            "Tags": _tags(env_name, f"{prefix}-{short}", "ingress")}}

    out = {
        "VpcId": ref("Vpc"),
        "NodesSubnetId": ref("NodesSubnet"),
        "LoadBalancerSubnetId": ref("LoadBalancerSubnet"),
        "NodesSecurityGroupId": sg_id("NodesSecurityGroup"),
        "LoadBalancerSecurityGroupId": sg_id("LoadBalancerSecurityGroup"),
        "PlacementGroupName": ref("PlacementGroup"),
        "LoadBalancerArn": ref("LoadBalancer"),
        "IngressAddress": ref("IngressAddress"),
        "IngressAllocationId": {"Fn::GetAtt": ["IngressAddress", "AllocationId"]},
        "VpnAddress": ref("VpnAddress"),
        "VpnAllocationId": {"Fn::GetAtt": ["VpnAddress", "AllocationId"]},
    }
    for node in node_ips:
        lid = ids[node]
        out[f"{lid}NetworkInterfaceId"] = ref(f"{lid}Eni")
        out[f"{lid}Address"] = ref(f"{lid}Address")
        out[f"{lid}AllocationId"] = {"Fn::GetAtt": [f"{lid}Address", "AllocationId"]}
    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": f"MainBus {env_name}: the stable objects (ADR-0046). Rendered by mainbus reserve -e"
                       f" {env_name}; never edited by hand.",
        "Resources": r,
        "Outputs": {k: {"Value": v} for k, v in out.items()},
    }


def aws_reserve_template_body(template):
    """The template as sent: minified JSON, keys in the template's order."""
    return json.dumps(template, separators=(",", ":"), ensure_ascii=True)


def _parse(body):
    if isinstance(body, dict):
        return body
    try:
        return json.loads(body or "{}")
    except ValueError:
        return {}


def aws_reserve_template_diff(current, wanted):
    """The resources and outputs two templates differ in, as lines (the
    stack's template from GetTemplate against the rendered one)."""
    a, b = _parse(current), _parse(wanted)
    ra, rb = a.get("Resources") or {}, b.get("Resources") or {}
    out = [f"add {k} ({rb[k].get('Type')})" for k in rb if k not in ra]
    out += [f"modify {k} ({rb[k].get('Type')})" for k in rb if k in ra and ra[k] != rb[k]]
    out += [f"remove {k} ({ra[k].get('Type')})" for k in ra if k not in rb]
    if (a.get("Outputs") or {}) != (b.get("Outputs") or {}):
        out.append("outputs")
    return out


def _tag_dict(tags):
    return {str(t.get("Key")): str(t.get("Value")) for t in tags or [] if isinstance(t, dict)}


def aws_reserve_judge(described, env_name, mode, template_body="", current_body="", stack_tags=None):
    """What a run does with the stack DescribeStacks found.

    described: the mainbus_aws result of DescribeStacks (its error when the
    stack does not exist). mode: apply, plan or absent. template_body: the
    rendered template. current_body: GetTemplate's TemplateBody (apply and
    plan, an existing stack). stack_tags: the tags the stack must carry.

    Returns {action, stack, refusal, reasons}: action create, update,
    settle (the template is the stack's, only protection, policy or tags
    to put back), none, delete, absent (nothing to delete) or refuse."""
    stack = None
    error = (described or {}).get("error")
    if not error:
        stacks = ((described or {}).get("result") or {}).get("Stacks") or []
        live = [s for s in stacks if s.get("StackStatus") != "DELETE_COMPLETE"]
        stack = live[0] if live else None
    elif not (error.get("code") == "ValidationError" and "does not exist" in str(error.get("message", ""))):
        return {"action": "refuse", "stack": None, "reasons": [],
                "refusal": f"DescribeStacks answered {error.get('code')}: {error.get('message')}"}
    name = f"mainbus-{env_name}"
    if stack is None:
        return {"action": {"apply": "create", "plan": "create", "absent": "absent"}[mode], "stack": None,
                "refusal": "", "reasons": ["the stack does not exist"]}
    tags = _tag_dict(stack.get("Tags"))
    status = str(stack.get("StackStatus", ""))
    if tags.get(TAG) != env_name:
        return {"action": "refuse", "stack": stack, "reasons": [], "refusal": (
            f"A stack named {name} exists in this account and region without the tag {TAG}={env_name}"
            f" (found {TAG}={tags.get(TAG, 'none')}): another environment's or made by hand. MainBus neither takes"
            " it over nor deletes it. Rename or delete it in the CloudFormation console. Nothing was changed.")}
    if status.endswith("_IN_PROGRESS") and status != "REVIEW_IN_PROGRESS":
        return {"action": "refuse", "stack": stack, "reasons": [], "refusal": (
            f"The stack {name} is {status}: someone else is changing it (the console, or another run without"
            " the lock). Wait until it is done, then run the command again. Nothing was changed.")}
    if mode == "absent":
        return {"action": "delete", "stack": stack, "refusal": "", "reasons": [status]}
    if status in REFUSED_STATES:
        fix = FIXES[status].format(env=env_name)
        return {"action": "refuse", "stack": stack, "reasons": [], "refusal": (
            f"The stack {name} is {status}: {REFUSED_STATES[status]}. To fix: {fix}. Nothing was changed.")}
    reasons = aws_reserve_template_diff(current_body, template_body)
    for k, v in (stack_tags or {}).items():
        if tags.get(k) != str(v):
            reasons.append(f"stack tag {k}")
    if reasons:
        return {"action": "update", "stack": stack, "refusal": "", "reasons": reasons}
    settle = []
    if str(stack.get("EnableTerminationProtection", "")).lower() != "true":
        settle.append("termination protection is off")
    return {"action": "settle" if settle else "none", "stack": stack, "refusal": "", "reasons": settle}


def aws_reserve_changes(described, guarded, allow_replace=False):
    """A change set (DescribeChangeSet's result) as {empty, lines,
    refused}: refused names the guarded resources it would replace or
    delete (Replacement True or Conditional, or Remove), which apply
    refuses unless allow_replace."""
    result = described or {}
    status = str(result.get("Status", ""))
    reason = str(result.get("StatusReason", ""))
    empty = status == "FAILED" and ("didn't contain changes" in reason or "No updates are to be performed" in reason)
    lines, refused = [], []
    for change in result.get("Changes") or []:
        rc = (change or {}).get("ResourceChange") or {}
        lid = str(rc.get("LogicalResourceId", ""))
        action = str(rc.get("Action", ""))
        replacement = str(rc.get("Replacement", "") or "")
        line = f"{action} {lid} ({rc.get('ResourceType', '')})"
        if replacement in ("True", "Conditional"):
            line += f", replacement {replacement}"
        lines.append(line)
        if lid in (guarded or []) and (action == "Remove" or replacement in ("True", "Conditional")):
            refused.append(line)
    return {"empty": empty, "failed": status == "FAILED" and not empty, "reason": reason, "lines": lines,
            "refused": [] if allow_replace else refused}


def _outputs(stack):
    return {str(o.get("OutputKey")): str(o.get("OutputValue")) for o in (stack or {}).get("Outputs") or []
            if isinstance(o, dict)}


def aws_reserve_provider(stack, nodes):
    """provider.yml's content (contract: mainbus_provider_addresses,
    mainbus_provider_aws, each node's ansible_host, network interface and
    allocation) from the stack's Outputs; {} when an output is missing."""
    o = _outputs(stack)
    ids = aws_reserve_node_ids(nodes)
    need = ["VpcId", "NodesSubnetId", "LoadBalancerSubnetId", "NodesSecurityGroupId", "LoadBalancerSecurityGroupId",
            "PlacementGroupName", "LoadBalancerArn", "IngressAddress", "IngressAllocationId", "VpnAddress",
            "VpnAllocationId"]
    for lid in ids.values():
        need += [f"{lid}NetworkInterfaceId", f"{lid}Address", f"{lid}AllocationId"]
    if any(not o.get(k) for k in need):
        return {}
    return {"all": {
        "vars": {
            "mainbus_provider_addresses": {"loadbalancer": o["IngressAddress"], "vpn": o["VpnAddress"]},
            "mainbus_provider_aws": {
                "stack_id": str(stack.get("StackId", "")),
                "vpc_id": o["VpcId"],
                "nodes_subnet_id": o["NodesSubnetId"],
                "loadbalancer_subnet_id": o["LoadBalancerSubnetId"],
                "nodes_security_group_id": o["NodesSecurityGroupId"],
                "loadbalancer_security_group_id": o["LoadBalancerSecurityGroupId"],
                "placement_group": o["PlacementGroupName"],
                "loadbalancer_arn": o["LoadBalancerArn"],
                "vpn_allocation_id": o["VpnAllocationId"],
                "ingress_allocation_id": o["IngressAllocationId"],
            }},
        "children": {"mainbus_nodes": {"hosts": {
            node: {"ansible_host": o[f"{lid}Address"], "mainbus_node_eni": o[f"{lid}NetworkInterfaceId"],
                   "mainbus_node_allocation_id": o[f"{lid}AllocationId"]} for node, lid in ids.items()}}}}}


def aws_reserve_first_failure(events, since=""):
    """The first event (in time) of the stack's last operation whose status
    ends in FAILED, as 'LogicalId STATUS: reason'; '' when none. events:
    DescribeStackEvents' StackEvents (newest first). since: the
    operation's start (an ISO timestamp), events before it ignored."""
    failed = [e for e in reversed(events or []) if str(e.get("ResourceStatus", "")).endswith("FAILED")
              and str(e.get("Timestamp", "")) >= str(since or "")]
    if not failed:
        return ""
    e = failed[0]
    return f"{e.get('LogicalResourceId')} {e.get('ResourceStatus')}: {e.get('ResourceStatusReason', '')}"


def aws_reserve_resource_lines(template):
    """'add <LogicalId> (<Type>)' for every resource of a template."""
    return [f"add {k} ({v.get('Type')})" for k, v in ((template or {}).get("Resources") or {}).items()]


def aws_reserve_outputs(stack):
    """A stack's Outputs (DescribeStacks) as {key: value}; {} without a stack."""
    return _outputs(stack)


# EC2's states of an instance that is gone or going for good.
GONE = ("terminated",)


def aws_reserve_live_instances(results):
    """The instances (EC2's items) of DescribeInstances results (a result,
    or a list of them) whose state is not terminated, each once."""
    if isinstance(results, dict):
        results = [results]
    out, seen = [], set()
    for result in results or []:
        for reservation in (result or {}).get("reservationSet") or []:
            for instance in (reservation or {}).get("instancesSet") or []:
                state = ((instance or {}).get("instanceState") or {}).get("name", "")
                iid = instance.get("instanceId")
                if state not in GONE and iid not in seen:
                    seen.add(iid)
                    out.append(instance)
    return out


PROVIDER_HEADER = """---
# Generated by mainbus reserve -e {env} from the Outputs of the stack
# mainbus-{env} (ADR-0046, "Stable objects"; https://docs.hardstaq.com/mainbus/aws.html#mainbus-reserve).
# Committed, never edited by hand: mainbus up refuses when AWS
# and this file disagree, and mainbus drift names every difference.
# yamllint disable rule:line-length
"""


def aws_reserve_provider_yaml(doc, env_name):
    """provider.yml's text: the header, then doc in a fixed order."""
    # Plain types first: Ansible hands its own str and dict subclasses.
    plain = json.loads(json.dumps(doc))
    return PROVIDER_HEADER.format(env=env_name) + yaml.safe_dump(plain, sort_keys=False, default_flow_style=False,
                                                                  width=1000)


class FilterModule:
    def filters(self):
        return {
            "aws_reserve_template": aws_reserve_template,
            "aws_reserve_template_body": aws_reserve_template_body,
            "aws_reserve_template_diff": aws_reserve_template_diff,
            "aws_reserve_node_ids": aws_reserve_node_ids,
            "aws_reserve_missing": aws_reserve_missing,
            "aws_reserve_problems": aws_reserve_problems,
            "aws_reserve_guarded": aws_reserve_guarded,
            "aws_reserve_stack_policy": aws_reserve_stack_policy,
            "aws_reserve_judge": aws_reserve_judge,
            "aws_reserve_changes": aws_reserve_changes,
            "aws_reserve_provider": aws_reserve_provider,
            "aws_reserve_first_failure": aws_reserve_first_failure,
            "aws_reserve_resource_lines": aws_reserve_resource_lines,
            "aws_reserve_outputs": aws_reserve_outputs,
            "aws_reserve_live_instances": aws_reserve_live_instances,
            "aws_reserve_provider_yaml": aws_reserve_provider_yaml,
        }
