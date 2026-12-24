"""mainbus status, drift, failover and aws-smoke on aws (roles/aws_ops;
playbooks aws-status.yml, aws-drift.yml, aws-failover.yml, aws-smoke.yml)
against the local AWS (tests/aws_stub with tests/aws_reserve/moto_cfn.py), on
a copy of examples/environments/aws-sample named asample.

First the judgements on fixtures. Then on one local AWS: drift before
mainbus reserve lists the stack to create and reads only; after reserve and
the instances mainbus up would make (seeded with boto3), status shows the
stack, each node, the VPN address and the targets with the Read key and
reads only; drift says no drift (exit 0); a resource changed behind the
stack's back (CloudFormation's drift detection, answered by the harness), a
stopped instance and a provider.yml edited by hand each make it fail naming
the difference; failover moves the floating address and the VPN's Elastic
IP to the first running node, then to the node named, reads them back,
leaves the nodes' own Elastic IPs alone, and changes nothing when the node
already holds them; a node that is not running or not in the inventory is
refused; aws-smoke proves the four keys with DryRun probes and bucket reads
(one line per kind, nothing created), and fails when a probe answers what
its policy should not (the harness's fault injection) or a key is missing;
before the buckets exist their probes are reported unproven, not failed.
Every call is one its kind's policy allows (aws-smoke's refused probes
aside); no key is in any output (runs with -vvv).

    uv run --group aws-test python tests/aws_ops/test_aws_ops.py
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "aws_reserve"))
sys.path.insert(0, str(HERE.parents[1] / "ansible/roles/aws_ops/filter_plugins"))
from driver import ACCOUNT, ENV, NODES, REPO, Lab, check, finish, seed_instances  # noqa: E402
import aws_ops as ops  # noqa: E402

VPN_IP = "10.0.1.10"
KINDS = ["cluster_read", "cluster_write", "cluster_failover", "backup_write"]


def judgements():
    enis = {"mainbus-node-1": "eni-1", "mainbus-node-2": "eni-2", "mainbus-node-3": "eni-3"}
    addresses = {"addressesSet": [{"allocationId": "eipalloc-v", "publicIp": "198.51.100.20",
                                   "networkInterfaceId": "eni-2", "privateIpAddress": VPN_IP}]}
    interfaces = {"networkInterfaceSet": [
        {"networkInterfaceId": "eni-1", "privateIpAddressesSet": [{"privateIpAddress": "10.0.1.11", "primary": "true"}]},
        {"networkInterfaceId": "eni-2", "privateIpAddressesSet": [{"privateIpAddress": "10.0.1.12", "primary": "true"},
                                                                  {"privateIpAddress": VPN_IP, "primary": "false"}]}]}
    v = ops.aws_ops_vpn(addresses, interfaces, "eipalloc-v", VPN_IP, enis)
    check(v["eip_node"] == "mainbus-node-2" and v["floating"] == ["mainbus-node-2"] and v["eip_private_ip"] == VPN_IP,
          f"the VPN address's holder: {v}")
    running = [{"node": n, "state": "running"} for n in NODES[:2]] + [{"node": NODES[2], "state": "stopped"}]
    f = ops.aws_ops_failover
    check(f(running, NODES, "mainbus-node-1")["node"] == "mainbus-node-2", "the first running node but the holder")
    check(f(running, NODES, "", "mainbus-node-3")["problem"].startswith("mainbus-node-3 has no running instance"),
          "a node not running is refused")
    check("is not a node of the inventory" in f(running, NODES, "", "nope")["problem"], "an unknown node is refused")
    check(f(running[:1], NODES, "mainbus-node-1")["node"] == "", "no other running node: refused")
    inst = [{"id": "i-1", "name": "a-1", "node": "mainbus-node-1", "state": "running", "type": "c6a.2xlarge",
             "eni": "eni-1"},
            {"id": "i-2", "name": "a-2", "node": "mainbus-node-2", "state": "stopped", "type": "m6a.2xlarge",
             "eni": "eni-9"},
            {"id": "i-9", "name": "a-x", "node": "old", "state": "running", "type": "c6a.2xlarge", "eni": ""}]
    drifts = {"StackResourceDrifts": [{"LogicalResourceId": "NodesSecurityGroup", "ResourceType": "AWS::EC2::SecurityGroup",
                                       "StackResourceDriftStatus": "MODIFIED",
                                       "PropertyDifferences": [{"PropertyPath": "/SecurityGroupIngress/0/CidrIp",
                                                                "DifferenceType": "NOT_EQUAL",
                                                                "ExpectedValue": "0.0.0.0/0",
                                                                "ActualValue": "192.0.2.7/32"}]}]}
    lines = ops.aws_ops_drift({"changes": ["Modify NodesSecurityGroup (AWS::EC2::SecurityGroup)"]},
                              {"DetectionStatus": "DETECTION_COMPLETE", "StackDriftStatus": "DRIFTED"}, drifts, inst,
                              NODES, "c6a.2xlarge", enis)
    expected = ["stack: Modify NodesSecurityGroup", "resource NodesSecurityGroup (AWS::EC2::SecurityGroup) MODIFIED",
                "node mainbus-node-2: instance i-2 is stopped", "node mainbus-node-2: instance i-2 is m6a.2xlarge",
                "node mainbus-node-2: instance i-2 is on eni-9", "node mainbus-node-3: no instance",
                "instance i-9 (a-x) is tagged for the environment but is no node"]
    check(all(any(line.startswith(e) for line in lines) for e in expected) and len(lines) == len(expected),
          f"every difference, one line each: {lines}")
    check(ops.aws_ops_drift({"changes": []}, {}, {}, inst[:1], NODES[:1], "c6a.2xlarge", enis) == [], "none: no line")
    d = ops.aws_ops_provider_diff({"all": {"vars": {"a": "1"}, "x": {"b": "2"}}}, {"all": {"vars": {"a": "1"}}})
    check(len(d) == 1 and d[0].startswith("provider.yml: all.x.b is missing, the stack says 2"), f"provider: {d}")
    p = ops.aws_ops_probe
    check(p({"error": {"code": "DryRunOperation"}}, {"service": "ec2", "expect": "allowed"})["ok"], "DryRunOperation")
    check(p({"error": {"code": "UnauthorizedOperation"}}, {"service": "ec2", "expect": "denied"})["ok"], "denied")
    check(p({"error": None, "status": 200}, {"service": "s3", "expect": "allowed"})["ok"], "an S3 read answered")
    nb = [p({"error": {"code": "NoSuchBucket"}}, {"kind": "cluster_write", "service": "s3", "action": "GetBucketVersioning",
                                                   "bucket": "backup", "expect": e}) for e in ("allowed", "denied")]
    check(all(v["ok"] and v["verdict"] == "unproven" for v in nb),
          "no bucket yet: unproven either way, never a mismatch (S3 may answer it before the policy)")
    sl = ops.aws_ops_smoke_line("cluster_write", nb + [p({"error": {"code": "DryRunOperation"}},
                                                         {"kind": "cluster_write", "service": "ec2", "action": "X",
                                                          "expect": "allowed"})], "mainbus-a-", "1")
    check("1/3 probes as expected" in sl and "not proven until mainbus up has made the bucket" in sl
          and "UNEXPECTED" not in sl, f"the smoke line names what is not proven yet: {sl}")
    check(p({"error": {"code": "AccessDenied"}}, {"service": "s3", "expect": "denied"})["ok"], "S3 AccessDenied")
    check(not p({"error": {"code": "AuthFailure"}}, {"service": "ec2", "expect": "allowed"})["ok"]
          and not p({"failed": True, "msg": "x"}, {"service": "ec2", "expect": "denied"})["ok"], "anything else: unclear")
    ev = [{"EventTime": 1, "Username": "u", "EventName": "TerminateInstances", "Resources": [{"ResourceName": "i-1"}]},
          {"EventTime": 2, "Username": "u", "EventName": "RunInstances", "Resources": [{"ResourceName": "i-77"}]}]
    check(ops.aws_ops_event_lines(ev, ["i-1"]) == ["1 u TerminateInstances i-1"], "only events that touch the env")


def drift_xml(status):
    return ("<DescribeStackDriftDetectionStatusResponse xmlns=\"http://cloudformation.amazonaws.com/doc/2010-05-15/\">"
            "<DescribeStackDriftDetectionStatusResult><StackId>x</StackId><StackDriftDetectionId>d</StackDriftDetectionId>"
            f"<StackDriftStatus>{status}</StackDriftStatus><DetectionStatus>DETECTION_COMPLETE</DetectionStatus>"
            "<DriftedStackResourceCount>1</DriftedStackResourceCount><Timestamp>2026-12-09T00:00:00Z</Timestamp>"
            "</DescribeStackDriftDetectionStatusResult><ResponseMetadata><RequestId>r</RequestId></ResponseMetadata>"
            "</DescribeStackDriftDetectionStatusResponse>")


RESOURCE_DRIFTS = (
    "<DescribeStackResourceDriftsResponse xmlns=\"http://cloudformation.amazonaws.com/doc/2010-05-15/\">"
    "<DescribeStackResourceDriftsResult><StackResourceDrifts><member><StackId>x</StackId>"
    "<LogicalResourceId>NodesSecurityGroup</LogicalResourceId><PhysicalResourceId>sg-1</PhysicalResourceId>"
    "<ResourceType>AWS::EC2::SecurityGroup</ResourceType><StackResourceDriftStatus>MODIFIED</StackResourceDriftStatus>"
    "<PropertyDifferences><member><PropertyPath>/SecurityGroupIngress/0/CidrIp</PropertyPath>"
    "<ExpectedValue>0.0.0.0/0</ExpectedValue><ActualValue>192.0.2.7/32</ActualValue>"
    "<DifferenceType>NOT_EQUAL</DifferenceType></member></PropertyDifferences>"
    "<Timestamp>2026-12-09T00:00:00Z</Timestamp></member></StackResourceDrifts></DescribeStackResourceDriftsResult>"
    "<ResponseMetadata><RequestId>r</RequestId></ResponseMetadata></DescribeStackResourceDriftsResponse>")


def vpn_state(lab):
    ec2 = lab.boto("ec2")
    out = lab.outputs()
    eip = ec2.describe_addresses(AllocationIds=[out["VpnAllocationId"]])["Addresses"][0]
    holders = []
    for node in NODES:
        lid = "".join(p[:1].upper() + p[1:] for p in node.split("-"))
        eni = ec2.describe_network_interfaces(NetworkInterfaceIds=[out[f"{lid}NetworkInterfaceId"]])
        ips = [a["PrivateIpAddress"] for a in eni["NetworkInterfaces"][0]["PrivateIpAddresses"] if not a["Primary"]]
        if VPN_IP in ips:
            holders.append(node)
        if eni["NetworkInterfaces"][0]["NetworkInterfaceId"] == eip.get("NetworkInterfaceId"):
            eip_node = node
    return {"eip_node": locals().get("eip_node"), "eip_ip": eip.get("PrivateIpAddress"), "floating": holders}


def runs():
    lab = Lab(prefix="mainbus-aws-ops-test-")
    ec2 = lab.boto("ec2")
    try:
        r = lab.play("aws-drift.yml", ["cluster_read"])
        check(r.rc != 0 and "stack: add Vpc (AWS::EC2::VPC)" in r.out and "node mainbus-node-1: no instance" in r.out
              and r.writes == [], f"drift before mainbus reserve lists the stack to create and reads only: {r.writes}")

        r = lab.play("05-aws-reserve.yml", ["cluster_write"])
        check(r.rc == 0, f"mainbus reserve {r if r.rc else ''}")
        ids = seed_instances(lab)

        r = lab.play("aws-status.yml", ["cluster_read"], verbose=3)
        check(r.rc == 0 and r.writes == [], f"status reads only: {r.writes} {r if r.rc else ''}")
        check("CREATE_COMPLETE, termination protection on" in r.out
              and all(f"Node {n}: {ids[n]} running c6a.2xlarge" in r.out for n in NODES)
              and "associated to nothing" in r.out and "mainbus-asample-https: 10.0.1.11:443" in r.out,
              "status shows the stack, each node's instance, the VPN address and the targets")

        r = lab.play("aws-drift.yml", ["cluster_read"])
        check(r.rc == 0 and "no drift" in r.out and r.writes == [], f"no drift, exit 0, reads only: {r.writes}")

        lab.override("cloudformation", "DescribeStackDriftDetectionStatus", drift_xml("DRIFTED"))
        lab.override("cloudformation", "DescribeStackResourceDrifts", RESOURCE_DRIFTS)
        r = lab.play("aws-drift.yml", ["cluster_read"])
        check(r.rc != 0 and "resource NodesSecurityGroup (AWS::EC2::SecurityGroup) MODIFIED by hand: "
              "/SecurityGroupIngress/0/CidrIp NOT_EQUAL: 0.0.0.0/0 -> 192.0.2.7/32" in r.out,
              "a resource changed behind the stack's back is named")
        lab.override("cloudformation", "DescribeStackDriftDetectionStatus", None)
        lab.override("cloudformation", "DescribeStackResourceDrifts", None)

        ec2.stop_instances(InstanceIds=[ids["mainbus-node-2"]])
        r = lab.play("aws-drift.yml", ["cluster_read"])
        check(r.rc != 0 and f"node mainbus-node-2: instance {ids['mainbus-node-2']} is stopped" in r.out,
              "a stopped instance is named")

        provider = lab.provider_file.read_text()
        host = [line for line in provider.splitlines() if "ansible_host" in line][0].split(": ")[1]
        lab.provider_file.write_text(provider.replace(host, "192.0.2.99", 1))
        r = lab.play("aws-drift.yml", ["cluster_read"])
        check(r.rc != 0 and "provider.yml: all.children.mainbus_nodes.hosts.mainbus-node-1.ansible_host is"
              f" 192.0.2.99, the stack says {host}" in r.out, "provider.yml edited by hand is named")
        lab.provider_file.write_text(provider)
        check(lab.refused() == [], f"status and drift: every call is one cluster_read's policy allows {lab.refused()}")

        r = lab.play("aws-failover.yml", ["cluster_failover"], {"mainbus_failover_to": "mainbus-node-2"})
        check(r.rc != 0 and "mainbus-node-2 has no running instance" in r.out and r.writes == [],
              "failover to a node that is not running is refused before any write")
        ec2.start_instances(InstanceIds=[ids["mainbus-node-2"]])
        r = lab.play("aws-failover.yml", ["cluster_failover"], {"mainbus_failover_to": "nope"})
        check(r.rc != 0 and "nope is not a node of the inventory" in r.out and r.writes == [],
              "failover to an unknown node is refused")

        before = {a["AllocationId"]: a.get("NetworkInterfaceId") for a in ec2.describe_addresses()["Addresses"]}
        r = lab.play("aws-failover.yml", ["cluster_failover"], verbose=3)
        check(r.rc == 0 and r.writes == ["AssignPrivateIpAddresses", "AssociateAddress"],
              f"failover assigns, then associates: {r.writes} {r if r.rc else ''}")
        s = vpn_state(lab)
        check(s == {"eip_node": "mainbus-node-1", "eip_ip": VPN_IP, "floating": ["mainbus-node-1"]},
              f"the first running node holds both: {s}")
        r = lab.play("aws-failover.yml", ["cluster_failover"], {"mainbus_failover_to": "mainbus-node-3"})
        s = vpn_state(lab)
        check(r.rc == 0 and s == {"eip_node": "mainbus-node-3", "eip_ip": VPN_IP, "floating": ["mainbus-node-3"]}
              and "moved from mainbus-node-1" in r.out, f"to the node named, taken from the holder: {s}")
        after = {a["AllocationId"]: a.get("NetworkInterfaceId") for a in ec2.describe_addresses()["Addresses"]}
        vpn = lab.outputs()["VpnAllocationId"]
        check({k: v for k, v in before.items() if k != vpn} == {k: v for k, v in after.items() if k != vpn},
              "the nodes' own Elastic IPs stay where they were")
        r = lab.play("aws-failover.yml", ["cluster_failover"], {"mainbus_failover_to": "mainbus-node-3"})
        check(r.rc == 0 and r.writes == [], f"the holder named again: nothing written {r.writes}")
        r = lab.play("aws-status.yml", ["cluster_read"])
        check("associated to mainbus-node-3 (10.0.1.10); floating 10.0.1.10 on mainbus-node-3" in r.out,
              "status names the holder")
        check(lab.refused() == [], f"failover: every call is one cluster_failover's policy allows {lab.refused()}")

        lab.call("/enforce", {"on": True})
        lab.call("/reset-log", {})
        r = lab.play("aws-smoke.yml", KINDS, verbose=3)
        check(r.rc == 0 and r.writes == [], f"aws-smoke passes and creates nothing: {r.writes} {r if r.rc else ''}")
        for kind in KINDS:
            check(f"{kind}: mainbus-{ENV}-{kind.replace('_', '-')} in {ACCOUNT};" in r.out
                  and "UNEXPECTED" not in r.out, f"one line for {kind}")
        check("cluster_failover: mainbus-asample-cluster-failover in 123456789012; 5/5" in r.out,
              "the probes that name the stack's objects run once provider.yml has them")
        denied = sorted((e["kind"], e["bucket"]) for e in r.log if e["service"] == "s3" and e["status"] == 403)
        check(denied == [("backup_write", "mainbusasamplelogs"), ("cluster_failover", "mainbusasample"),
                         ("cluster_write", "mainbusasample")], f"the buckets refuse who they must: {denied}")
        lab.fail("ec2", "DescribeInstances", "UnauthorizedOperation", 403, 1)
        r = lab.play("aws-smoke.yml", KINDS)
        check(r.rc != 0 and "UNEXPECTED: ec2:DescribeInstances answered UnauthorizedOperation (expected allowed)"
              in r.out, "a probe denied that its policy allows fails the smoke test")
        r = lab.play("aws-smoke.yml", KINDS[:3])
        check(r.rc != 0 and r.writes == [], "a missing key fails the smoke test")
        lab.call("/enforce", {"on": False})
        # As before the first mainbus up: no bucket yet, and an S3 that
        # answers NoSuchBucket before it judges the policy.
        r = lab.play("aws-smoke.yml", KINDS)
        check(r.rc == 0 and r.writes == [] and "UNEXPECTED" not in r.out
              and r.out.count("not proven until mainbus up has made the bucket") == 4,
              f"before the buckets exist, NoSuchBucket proves nothing and fails nothing {r if r.rc else ''}")

        r = lab.play("aws-status.yml", ["cluster_read"],
                     inventory=REPO / "examples/environments/libvirt-sample/inventory")
        check(r.rc != 0 and r.log == [] and "is for an environment on AWS" in r.out,
              "an environment on another provider is refused before any call")
    finally:
        lab.close()


if __name__ == "__main__":
    judgements()
    runs()
    finish("aws_ops")
