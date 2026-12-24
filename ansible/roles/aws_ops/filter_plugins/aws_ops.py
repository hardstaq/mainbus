"""mainbus status, drift, failover and aws-smoke on aws (ADR-0046;
https://docs.hardstaq.com/mainbus/aws.html#status-drift-and-failover and #mainbus-aws-smoke):
the judgements and the lines they print, as pure functions of what AWS
answered. No call to AWS here; tasks/ make them with mainbus_aws, and
tests/aws_ops checks these on fixtures.

aws_ops_instances      the instances of DescribeInstances results, briefly, by node
aws_ops_vpn            who holds the VPN's Elastic IP and its floating private address
aws_ops_failover       the node the VPN address moves to, or why it cannot
aws_ops_drift          every difference mainbus drift reports, as lines
aws_ops_provider_diff  provider.yml against the stack's Outputs, as lines
aws_ops_target_lines   the target groups' health, as lines
aws_ops_event_lines    CloudTrail's events that touch the environment, as lines
aws_ops_probe          one aws-smoke probe's verdict
"""

from __future__ import annotations

import json

TAG = "mainbus/env"
GONE = ("terminated",)


def _tags(item):
    out = {}
    for t in (item or {}).get("tagSet") or (item or {}).get("Tags") or []:
        if isinstance(t, dict):
            out[str(t.get("key", t.get("Key")))] = str(t.get("value", t.get("Value", "")))
    return out


def aws_ops_instances(results, env_name):
    """The live instances tagged for the environment (results: one
    DescribeInstances result or a list), each {id, name, node, state, type,
    private_ip, public_ip, eni, launched}, in the order EC2 listed them."""
    if isinstance(results, dict):
        results = [results]
    out, seen = [], set()
    for result in results or []:
        for reservation in (result or {}).get("reservationSet") or []:
            for i in (reservation or {}).get("instancesSet") or []:
                tags = _tags(i)
                state = str((i.get("instanceState") or {}).get("name", ""))
                iid = str(i.get("instanceId", ""))
                if tags.get(TAG) != str(env_name) or state in GONE or iid in seen:
                    continue
                seen.add(iid)
                enis = [n for n in i.get("networkInterfaceSet") or [] if isinstance(n, dict)]
                primary = next((n for n in enis if str((n.get("attachment") or {}).get("deviceIndex")) == "0"),
                               enis[0] if enis else {})
                out.append({"id": iid, "name": tags.get("Name", ""), "node": tags.get("mainbus/node", ""),
                            "state": state, "type": str(i.get("instanceType", "")),
                            "private_ip": str(i.get("privateIpAddress", "")),
                            "public_ip": str(i.get("ipAddress", "")),
                            "eni": str(primary.get("networkInterfaceId", "")),
                            "launched": str(i.get("launchTime", ""))})
    return out


def aws_ops_node_line(node, instances):
    """'Node <node>: <instance> <state> <type> <private> <public>', or no instance."""
    found = [i for i in instances or [] if i.get("node") == node]
    if not found:
        return f"Node {node}: no instance (mainbus up creates it)"
    return f"Node {node}: " + "; ".join(
        f"{i['id']} {i['state']} {i['type']} {i['private_ip'] or '-'} {i['public_ip'] or '-'}"
        + (f" since {i['launched']}" if i["launched"] else "") for i in found)


def aws_ops_vpn(addresses, interfaces, allocation_id, vpn_ip, node_enis):
    """Who holds the VPN address: {public_ip, eip_eni, eip_private_ip,
    eip_node, floating (the nodes whose interface has vpn_ip as a secondary
    address)}. addresses: DescribeAddresses' result; interfaces:
    DescribeNetworkInterfaces'; node_enis: {node: its interface}."""
    by_eni = {str(v): str(k) for k, v in (node_enis or {}).items() if v}
    eip = next((a for a in (addresses or {}).get("addressesSet") or []
                if isinstance(a, dict) and a.get("allocationId") == allocation_id), {})
    floating = []
    for eni in (interfaces or {}).get("networkInterfaceSet") or []:
        for a in (eni or {}).get("privateIpAddressesSet") or []:
            if a.get("privateIpAddress") == vpn_ip and str(a.get("primary")).lower() != "true":
                floating.append(by_eni.get(str(eni.get("networkInterfaceId")), str(eni.get("networkInterfaceId"))))
    eni = str(eip.get("networkInterfaceId", "") or "")
    return {"public_ip": str(eip.get("publicIp", "")), "eip_eni": eni,
            "eip_private_ip": str(eip.get("privateIpAddress", "") or ""),
            "eip_node": by_eni.get(eni, eni), "floating": floating}


def aws_ops_failover(instances, nodes, holder, wanted=""):
    """The node the VPN address moves to: wanted, or the first node of the
    inventory whose instance is running and that does not hold it.
    Returns {node, problem}."""
    running = [i["node"] for i in instances or [] if i.get("state") == "running"]
    nodes = [str(n) for n in nodes or []]
    if wanted:
        if wanted not in nodes:
            return {"node": "", "problem": f"{wanted} is not a node of the inventory ({', '.join(nodes)})."}
        if wanted not in running:
            return {"node": "", "problem": f"{wanted} has no running instance: the VPN address would answer nothing"
                                           " there. Name a running node, or none for the first one."}
        return {"node": wanted, "problem": ""}
    for node in nodes:
        if node in running and node != holder:
            return {"node": node, "problem": ""}
    return {"node": "", "problem": "No running node other than the holder"
                                   f" ({holder or 'none'}): nothing to move the VPN address to."}


def aws_ops_drift(plan, detection, resource_drifts, instances, nodes, instance_type, node_enis):
    """Every difference mainbus drift reports, as lines.

    plan: aws_reserve_plan (mainbus reserve's change set). detection:
    DescribeStackDriftDetectionStatus' result ({} without a stack).
    resource_drifts: DescribeStackResourceDrifts' result. instances:
    aws_ops_instances. nodes: the inventory's. instance_type: aws.instance_type.
    node_enis: {node: mainbus_node_eni of provider.yml}."""
    out = [f"stack: {line}" for line in (plan or {}).get("changes") or []]
    status = str((detection or {}).get("DetectionStatus", ""))
    if status == "DETECTION_FAILED":
        out.append(f"stack: drift detection failed: {(detection or {}).get('DetectionStatusReason', '')}")
    for d in (resource_drifts or {}).get("StackResourceDrifts") or []:
        if not isinstance(d, dict) or d.get("StackResourceDriftStatus") in ("IN_SYNC", "NOT_CHECKED"):
            continue
        diffs = [f"{p.get('PropertyPath')} {p.get('DifferenceType')}: {p.get('ExpectedValue')} ->"
                 f" {p.get('ActualValue')}" for p in d.get("PropertyDifferences") or [] if isinstance(p, dict)]
        out.append(f"resource {d.get('LogicalResourceId')} ({d.get('ResourceType')}) "
                   f"{d.get('StackResourceDriftStatus')} by hand" + (f": {'; '.join(diffs)}" if diffs else ""))
    by_node = {}
    for i in instances or []:
        by_node.setdefault(i.get("node"), []).append(i)
    nodes = [str(n) for n in nodes or []]
    for node in nodes:
        found = by_node.get(node) or []
        if not found:
            out.append(f"node {node}: no instance (mainbus up creates it)")
            continue
        if len(found) > 1:
            out.append(f"node {node}: {len(found)} instances ({', '.join(i['id'] for i in found)})")
        for i in found:
            if i["state"] != "running":
                out.append(f"node {node}: instance {i['id']} is {i['state']}")
            if instance_type and i["type"] != str(instance_type):
                out.append(f"node {node}: instance {i['id']} is {i['type']}, aws.instance_type {instance_type}")
            eni = str((node_enis or {}).get(node) or "")
            if eni and i["eni"] and i["eni"] != eni:
                out.append(f"node {node}: instance {i['id']} is on {i['eni']}, provider.yml names {eni}")
    for i in instances or []:
        if i.get("node") not in nodes:
            out.append(f"instance {i['id']} ({i['name'] or 'no name'}) is tagged for the environment but is no"
                       " node of the inventory")
    return out


def _walk(doc, path=""):
    if isinstance(doc, dict):
        for k, v in doc.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k))
    else:
        yield path, doc


def aws_ops_provider_diff(expected, current):
    """provider.yml's values against what the stack's Outputs give
    (aws_reserve_provider): 'provider.yml: <path> is <current>, the stack
    says <expected>' for each difference."""
    if not expected:
        return []
    want = dict(_walk(json.loads(json.dumps(expected))))
    have = dict(_walk(json.loads(json.dumps(current or {}))))
    out = []
    for path, value in want.items():
        now = have.get(path)
        if str(now or "") != str(value):
            out.append(f"provider.yml: {path} is {now or 'missing'}, the stack says {value}"
                       " (run mainbus reserve, which writes it)")
    return out


def aws_ops_inventory_doc(nodes, hosts, enis, allocations, addresses, provider_aws):
    """What the inventory holds of provider.yml, in its shape (nodes and the
    lists of their ansible_host, mainbus_node_eni and
    mainbus_node_allocation_id in the same order), for aws_ops_provider_diff."""
    nodes = [str(n) for n in nodes or []]
    return {"all": {
        "vars": {"mainbus_provider_addresses": dict(addresses or {}), "mainbus_provider_aws": dict(provider_aws or {})},
        "children": {"mainbus_nodes": {"hosts": {
            n: {"ansible_host": h, "mainbus_node_eni": e, "mainbus_node_allocation_id": a}
            for n, h, e, a in zip(nodes, hosts or [], enis or [], allocations or [])}}}}}


def aws_ops_target_lines(groups, healths):
    """'<group>: <target> <state> ...' for each target group (groups:
    DescribeTargetGroups' TargetGroups; healths: DescribeTargetHealth's
    results in the same order)."""
    out = []
    for group, health in zip(groups or [], healths or []):
        targets = [f"{(t.get('Target') or {}).get('Id')}:{(t.get('Target') or {}).get('Port')} "
                   f"{(t.get('TargetHealth') or {}).get('State', '?')}"
                   for t in (health or {}).get("TargetHealthDescriptions") or [] if isinstance(t, dict)]
        out.append(f"{group.get('TargetGroupName')}: {', '.join(targets) or 'no target'}")
    return out


def aws_ops_event_lines(events, names, limit=10):
    """CloudTrail's events (LookupEvents' Events) whose resources name one
    of names (instance, interface, allocation, group ids; the stack), newest
    first, at most limit: 'time user event resource'."""
    names = {str(n) for n in names or [] if n}
    out = []
    for e in events or []:
        if not isinstance(e, dict):
            continue
        touched = [str(r.get("ResourceName")) for r in e.get("Resources") or [] if isinstance(r, dict)]
        hit = [r for r in touched if r in names or any(n in r for n in names if n.startswith("arn:"))]
        if hit:
            out.append(f"{e.get('EventTime')} {e.get('Username', '?')} {e.get('EventName')} {', '.join(hit)}")
        if len(out) >= limit:
            break
    return out


# What answers mean: EC2's DryRun says DryRunOperation when the call would
# have been allowed and UnauthorizedOperation when not; S3 has no DryRun, so
# a read of the bucket's configuration answers AccessDenied when the policy
# refuses it and the configuration when it allows it. A bucket that does
# not exist yet (mainbus up makes both) proves neither: S3 may answer
# NoSuchBucket before it judges the policy, whoever asks,
# so such a probe is "unproven", never a mismatch.
ALLOWED = {"DryRunOperation"}
DENIED = {"UnauthorizedOperation", "AccessDenied", "AccessDeniedException"}
NO_BUCKET = {"NoSuchBucket"}


def aws_ops_probe(result, probe):
    """{verdict, ok, line} of one probe (its mainbus_aws result): verdict
    allowed, denied, unproven (S3 before the bucket exists) or unclear
    (another error, or a failure without one), ok when it is what the probe
    expects or unproven."""
    result = result or {}
    error = result.get("error") or {}
    code = str(error.get("code", ""))
    if code in DENIED:
        verdict = "denied"
    elif code in ALLOWED:
        verdict = "allowed"
    elif probe.get("service") == "s3" and code in NO_BUCKET:
        verdict = "unproven"
    elif probe.get("service") == "s3" and not code and not result.get("failed"):
        verdict = "allowed"
    else:
        verdict = "unclear"
    name = f"{probe.get('service')}:{probe.get('action')}" + (f" {probe['bucket']}" if probe.get("bucket") else "")
    ok = verdict in (probe.get("expect"), "unproven")
    line = name if ok else (f"{name} answered {code or result.get('msg') or result.get('status')}"
                            f" (expected {probe.get('expect')})")
    return {"verdict": verdict, "ok": ok, "line": line, "kind": probe.get("kind")}


def aws_ops_verdicts(results):
    """aws_ops_probe of each result of the probes' loop (its item the probe)."""
    return [aws_ops_probe(r, r.get("item") or {}) for r in results or []]


def aws_ops_smoke_line(kind, verdicts, user_prefix, account):
    """aws-smoke's line of one kind: its user, then its probes as answered."""
    mine = [v for v in verdicts or [] if v.get("kind") == kind]
    bad = [v["line"] for v in mine if not v["ok"]]
    allowed = [v["line"] for v in mine if v["ok"] and v["verdict"] == "allowed"]
    denied = [v["line"] for v in mine if v["ok"] and v["verdict"] == "denied"]
    unproven = [v["line"] for v in mine if v["verdict"] == "unproven"]
    line = (f"{kind}: {user_prefix}{kind.replace('_', '-')} in {account}; {len(mine) - len(bad) - len(unproven)}/"
            f"{len(mine)} probes as expected (allowed: {', '.join(allowed) or 'none'}; denied:"
            f" {', '.join(denied) or 'none'})")
    if unproven:
        line += (f"; not proven until mainbus up has made the bucket, run it again then: {', '.join(unproven)}")
    return line + (f"; UNEXPECTED: {'; '.join(bad)}" if bad else "")


class FilterModule:
    def filters(self):
        return {
            "aws_ops_instances": aws_ops_instances,
            "aws_ops_vpn": aws_ops_vpn,
            "aws_ops_node_line": aws_ops_node_line,
            "aws_ops_failover": aws_ops_failover,
            "aws_ops_drift": aws_ops_drift,
            "aws_ops_provider_diff": aws_ops_provider_diff,
            "aws_ops_inventory_doc": aws_ops_inventory_doc,
            "aws_ops_target_lines": aws_ops_target_lines,
            "aws_ops_event_lines": aws_ops_event_lines,
            "aws_ops_probe": aws_ops_probe,
            "aws_ops_verdicts": aws_ops_verdicts,
            "aws_ops_smoke_line": aws_ops_smoke_line,
        }
