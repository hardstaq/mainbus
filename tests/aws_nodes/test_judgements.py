"""The judgements of the nodes on AWS, pure (roles/aws_nodes,
filter_plugins/aws_nodes.py): mainbus_aws_nodes_plan (create, resume or
keep per node, the AMI, every refusal at once) and mainbus_aws_up_problems
(the preflight's group aws). Fixtures in the shapes the module mainbus_aws
answers (EC2's XML names, the query protocol's members). Part of mainbus
test (--suite aws_nodes); no harness, no Ansible run.

    uv run python tests/aws_nodes/test_judgements.py
"""

import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ansible/roles/aws_nodes/filter_plugins"))
sys.path.insert(0, str(Path(__file__).parent))
import aws_nodes as fl  # noqa: E402
from runner import check, finish  # noqa: E402

ENV = "asample"
NODES = {"mainbus-node-1": "10.0.1.11", "mainbus-node-2": "10.0.1.12", "mainbus-node-3": "10.0.1.13"}
OS_TAGS = {"mainbus/os": "openSUSE-Leap-Micro.x86_64-6.2-Base-Build12.9", "mainbus/arch": "x86_64",
           "mainbus/sha256": "7631c18a7bee561812e468a06eb67080f6bcdd7b3fcb2b87820059feee50fd60"}


def lid(node):
    return "".join(p.capitalize() for p in node.split("-"))


def tags(d):
    return [{"key": k, "value": v} for k, v in d.items()]


def num(node):
    return node.rsplit("-", 1)[1]


def spec():
    n = list(NODES)
    return {"env": ENV, "region": "eu-central-1", "account": "123456789012", "nodes": n, "node_ips": dict(NODES),
            "hosts": {x: f"198.51.100.1{num(x)}" for x in n},
            "enis": {x: f"eni-0{num(x)}" for x in n},
            "allocations": {x: f"eipalloc-0{num(x)}" for x in n},
            "provider": {"stack_id": "arn:stack/mainbus-asample/1", "vpc_id": "vpc-1", "nodes_subnet_id": "subnet-1",
                         "loadbalancer_subnet_id": "subnet-2", "nodes_security_group_id": "sg-1",
                         "loadbalancer_security_group_id": "sg-2", "placement_group": "mainbus-asample",
                         "loadbalancer_arn": "arn:lb", "vpn_allocation_id": "eipalloc-vpn",
                         "ingress_allocation_id": "eipalloc-in"},
            "addresses": {"loadbalancer": "198.51.100.10", "vpn": "198.51.100.20"},
            "os_tags": dict(OS_TAGS), "instance_type": "c6a.2xlarge", "zone_id": "euc1-az2", "root_gb": 40}


def outputs(s):
    p = s["provider"]
    o = {"VpcId": p["vpc_id"], "NodesSubnetId": p["nodes_subnet_id"], "LoadBalancerSubnetId": p["loadbalancer_subnet_id"],
         "NodesSecurityGroupId": p["nodes_security_group_id"],
         "LoadBalancerSecurityGroupId": p["loadbalancer_security_group_id"], "PlacementGroupName": p["placement_group"],
         "LoadBalancerArn": p["loadbalancer_arn"], "VpnAllocationId": p["vpn_allocation_id"],
         "IngressAllocationId": p["ingress_allocation_id"], "IngressAddress": s["addresses"]["loadbalancer"],
         "VpnAddress": s["addresses"]["vpn"]}
    for n in s["nodes"]:
        o[f"{lid(n)}NetworkInterfaceId"] = s["enis"][n]
        o[f"{lid(n)}Address"] = s["hosts"][n]
        o[f"{lid(n)}AllocationId"] = s["allocations"][n]
    return [{"OutputKey": k, "OutputValue": v} for k, v in o.items()]


def instance(node, iid, state="running", extra_tags=None, itype="c6a.2xlarge", eni=None, s=None):
    s = s or spec()
    t = {"Name": f"{ENV}-{node}", "mainbus/env": ENV, "mainbus/node": node, "mainbus/role": "server",
         **(extra_tags or {})}
    return {"instanceId": iid, "instanceState": {"name": state}, "instanceType": itype, "tagSet": tags(t),
            "rootDeviceName": "/dev/sda1",
            "blockDeviceMapping": [{"deviceName": d, "ebs": {"volumeId": f"vol-{iid}{i}"}}
                                   for i, d in enumerate(["/dev/sda1", "/dev/sdf", "/dev/sdg"])],
            "networkInterfaceSet": [{"networkInterfaceId": eni or s["enis"][node], "attachment": {"deviceIndex": "0"}}],
            "metadataOptions": {"httpTokens": "required", "httpPutResponseHopLimit": "1", "httpEndpoint": "enabled",
                                "instanceMetadataTags": "disabled"}}


def found(s=None, instances=(), attached=None):
    """What a reserved environment with an AMI and no instance answers;
    instances as given, each ENI attached to attached[node] if set."""
    s = s or spec()
    attached = attached or {}
    stack = {"StackId": s["provider"]["stack_id"], "StackName": f"mainbus-{ENV}", "StackStatus": "CREATE_COMPLETE",
             "Tags": [{"Key": "mainbus/env", "Value": ENV}], "Outputs": outputs(s)}
    enis = [{"networkInterfaceId": s["enis"][n], "privateIpAddress": ip, "subnetId": "subnet-1",
             "tagSet": tags({"mainbus/env": ENV, "mainbus/node": n}),
             **({"attachment": {"instanceId": attached[n]}} if n in attached else {})} for n, ip in NODES.items()]
    eips = [{"allocationId": s["allocations"][n], "publicIp": s["hosts"][n], "networkInterfaceId": s["enis"][n],
             "tagSet": tags({"mainbus/env": ENV})} for n in NODES]
    image = {"imageId": "ami-1", "name": "mainbus-asample-x", "imageState": "available", "rootDeviceName": "/dev/sda1",
             "creationDate": "2026-12-09T00:00:00.000Z",
             "tagSet": tags({"mainbus/env": ENV, **OS_TAGS, "mainbus/disk-size": "3"})}
    return {"stack": {"result": {"Stacks": [stack]}},
            "instances": {"result": {"reservationSet": [{"instancesSet": list(instances)}] if instances else []}},
            "interfaces": {"result": {"networkInterfaceSet": enis}},
            "addresses": {"result": {"addressesSet": eips}},
            "subnets": {"result": {"subnetSet": [{"subnetId": "subnet-1", "availabilityZoneId": "euc1-az2"}]}},
            "security_groups": {"result": {"securityGroupInfo": [{"groupId": "sg-1"}]}},
            "placement_groups": {"result": {"placementGroupSet": [{"groupName": "mainbus-asample"}]}},
            "images": {"result": {"imagesSet": [image]}},
            "offerings": {"result": {"instanceTypeOfferingSet": [{"instanceType": "c6a.2xlarge"}]}},
            "seeds": {"result": {"snapshotSet": ""}}}


def plan(f, s=None):
    return fl.mainbus_aws_nodes_plan(f, s or spec())


def has(refusals, *words):
    return any(all(w in r for w in words) for r in refusals)


# >>> create, resume, keep >>>
p = plan(found())
check(p["refusals"] == [] and set(p["actions"].values()) == {"create"} and p["image"]["id"] == "ami-1"
      and p["image"]["root_device"] == "/dev/sda1" and p["image"]["disk_size"] == 3,
      f"a reserved environment without instances: every node created from the AMI {p['refusals']}")
i1 = instance("mainbus-node-1", "i-1", extra_tags={"mainbus/first-boot": "pending"})
i2 = instance("mainbus-node-2", "i-2", state="stopped")
i3 = instance("mainbus-node-3", "i-3", itype="m6a.2xlarge")
p = plan(found(instances=[i1, i2, i3], attached={"mainbus-node-1": "i-1", "mainbus-node-2": "i-2",
                                                 "mainbus-node-3": "i-3"}))
check(p["refusals"] == [] and p["actions"] == {"mainbus-node-1": "resume", "mainbus-node-2": "keep",
                                               "mainbus-node-3": "keep"},
      f"pending first boot resumed, a stopped node and one of another type kept {p['actions']} {p['refusals']}")
check(len(p["warnings"]) == 1 and "m6a.2xlarge" in p["warnings"][0] and "never changes" in p["warnings"][0],
      "a changed instance_type is a warning only")
check(p["instances"]["mainbus-node-2"]["state"] == "stopped" and p["instances"]["mainbus-node-1"]["id"] == "i-1",
      "the plan carries each instance as found")
gone = instance("mainbus-node-1", "i-9", state="terminated")
p = plan(found(instances=[gone]))
check(p["actions"]["mainbus-node-1"] == "create" and p["refusals"] == [], "a terminated instance counts as gone")
# The AMI is not needed when nothing is created.
f = found(instances=[i1, i2, instance("mainbus-node-3", "i-3")],
          attached={"mainbus-node-1": "i-1", "mainbus-node-2": "i-2", "mainbus-node-3": "i-3"})
f["images"]["result"]["imagesSet"] = ""
check(plan(f)["refusals"] == [], "no AMI and no node to create: nothing refused")
# <<< create, resume, keep <<<

# >>> refusals, every one at once >>>
f = found()
f["stack"] = {"result": {}, "error": {"code": "ValidationError"}}
r = plan(f)["refusals"]
check(has(r, "No stack mainbus-asample", "mainbus reserve -e asample"), f"no stack: run mainbus reserve {r}")
f = found()
st = f["stack"]["result"]["Stacks"][0]
st["StackStatus"], st["Tags"] = "UPDATE_ROLLBACK_FAILED", []
r = plan(f)["refusals"]
check(has(r, "UPDATE_ROLLBACK_FAILED") and has(r, "no tag mainbus/env=asample"),
      f"a stack failed and not tagged: both said {r}")
s = spec()
s["provider"]["nodes_security_group_id"] = "sg-9"
r = plan(found(), s)["refusals"]
check(has(r, "provider.yml differs", "nodes_security_group_id is sg-9", "NodesSecurityGroupId sg-1")
      and has(r, "No security group sg-9"), f"provider.yml against the Outputs, named key by key {r}")
s = spec()
s["hosts"]["mainbus-node-2"] = "198.51.100.99"
r = plan(found(), s)["refusals"]
check(has(r, "mainbus-node-2's ansible_host is 198.51.100.99", "MainbusNode2Address"),
      f"a node's address against the Outputs {r}")

f = found()
f["subnets"]["result"]["subnetSet"][0]["availabilityZoneId"] = "euc1-az3"
f["placement_groups"]["result"]["placementGroupSet"] = ""
f["interfaces"]["result"]["networkInterfaceSet"][0]["privateIpAddress"] = "10.0.1.99"
f["interfaces"]["result"]["networkInterfaceSet"][1]["tagSet"] = []
del f["interfaces"]["result"]["networkInterfaceSet"][2]
f["addresses"]["result"]["addressesSet"][0]["publicIp"] = "203.0.113.1"
f["addresses"]["result"]["addressesSet"][1]["networkInterfaceId"] = ""
f["images"]["result"]["imagesSet"] = []
f["offerings"]["result"]["instanceTypeOfferingSet"] = ""
r = plan(f)["refusals"]
expect = [("euc1-az3", "one Availability Zone"), ("No placement group mainbus-asample",),
          ("mainbus-node-1", "10.0.1.99", "not its mainbus_node_ip 10.0.1.11"),
          ("mainbus-node-2", "no tag mainbus/env=asample", "not MainBus's"),
          ("mainbus-node-3: no network interface eni-03",),
          ("mainbus-node-1: the Elastic IP eipalloc-01 is 203.0.113.1",),
          ("mainbus-node-2: the Elastic IP eipalloc-02 is not associated",),
          ("No AMI tagged mainbus/env=asample", "mainbus node-image -e asample"),
          ("c6a.2xlarge is not offered in euc1-az2",)]
missing = [e for e in expect if not has(r, *e)]
check(not missing and len(r) == len(expect), f"every refusal at once, each with its fix: missing {missing}, got {r}")

foreign = instance("mainbus-node-1", "i-f")
foreign["tagSet"] = tags({"Name": "someone-else"})
f = found(instances=[foreign], attached={"mainbus-node-1": "i-f"})
r = plan(f)["refusals"]
check(has(r, "mainbus-node-1", "in use by the instance i-f (someone-else)", "Nothing was changed"),
      f"a network interface in use by a foreign instance is refused {r}")
named = instance("mainbus-node-2", "i-n")
named["tagSet"] = tags({"Name": f"{ENV}-mainbus-node-2"})
two = [instance("mainbus-node-3", "i-a"), instance("mainbus-node-3", "i-b")]
f = found(instances=[named, *two], attached={"mainbus-node-2": "i-n", "mainbus-node-3": "i-a"})
r = plan(f)["refusals"]
check(has(r, "i-n is named asample-mainbus-node-2 but carries no tag mainbus/env=asample")
      and has(r, "2 instances are named asample-mainbus-node-3"), f"a foreign namesake and two of one node {r}")
f = found(instances=[instance("mainbus-node-1", "i-s", state="shutting-down")], attached={"mainbus-node-1": "i-s"})
check(has(plan(f)["refusals"], "i-s is being terminated"), "an instance shutting down: run again later")
f = found(instances=[instance("mainbus-node-1", "i-e", eni="eni-other")])
check(has(plan(f)["refusals"], "i-e has the network interface eni-other, not its own eni-01"),
      "an instance on another network interface is refused")
s = spec()
s["root_gb"] = 2
check(has(plan(found(), s)["refusals"], "ami-1 needs a root volume of 3 GiB", "root_gb 2"),
      "root_gb below the AMI's disk-size is refused")
f = found()
img = f["images"]["result"]["imagesSet"][0]
f["images"]["result"]["imagesSet"] = [dict(img, tagSet=tags({"mainbus/env": ENV, **OS_TAGS, "mainbus/sha256": "0" * 64}))]
check(has(plan(f)["refusals"], "No AMI"), "an AMI of another image (sha256) is not this release's")
f = found()
f["images"]["result"]["imagesSet"].append(dict(copy.deepcopy(img), imageId="ami-2",
                                               creationDate="2026-12-10T00:00:00.000Z"))
check(plan(f)["image"]["id"] == "ami-2", "the newest available AMI is used")
# <<< refusals <<<

# >>> the seed of an earlier run >>>
seeds = [{"id": "snap-1", "state": "pending", "description": "d"}, {"id": "snap-2", "state": "completed",
                                                                     "description": "d"},
         {"id": "snap-3", "state": "completed", "description": "other script"}]
check(fl.mainbus_aws_seed_snapshot(seeds, "d")["id"] == "snap-2" and fl.mainbus_aws_seed_snapshot(seeds, "x") is None,
      "an earlier seed is used again only completed and with the same script's digest")
check(fl.mainbus_aws_seed_snapshot([{**s, "launched": "i-1"} if s["id"] == "snap-2" else s for s in seeds], "d")
      is None, "a seed an instance was launched from is never used again (its ClientToken is spent)")
f = found()
f["seeds"]["result"]["snapshotSet"] = [{"snapshotId": "snap-5", "status": "completed", "description": "d",
                                        "tagSet": tags({"mainbus/env": ENV, "mainbus/role": "seed",
                                                        "mainbus/node": "mainbus-node-2"})},
                                       {"snapshotId": "snap-6", "status": "completed", "description": "d",
                                        "tagSet": tags({"mainbus/env": "other", "mainbus/role": "seed",
                                                        "mainbus/node": "mainbus-node-2"})}]
check(plan(f)["seeds"]["mainbus-node-2"] == [{"id": "snap-5", "state": "completed", "description": "d",
                                              "launched": ""}],
      "the seeds of earlier runs, by node, of this environment only")
# <<< seed <<<

# >>> the preflight's group aws >>>
ok_id = {k: {"result": {"Account": "123456789012", "Arn": f"arn:aws:iam::123456789012:user/mainbus-{ENV}-{u}"}}
         for k, u in (("cluster_write", "cluster-write"), ("backup_write", "backup-write"))}


def up(**extra):
    f = found()
    f.update({"missing": [], "identities": ok_id, "errors": [], "quotas": {"L-1216C47A": 32.0, "L-0263D0A3": 5.0},
              "vcpus": 8, "dry_runs": {n: "DryRunOperation" for n in NODES}, "mkfs": "mke2fs 1.47.4 (6-Mar-2025)"})
    f.update(extra)
    return fl.mainbus_aws_up_problems(f, spec())


check(up() == [], f"a reserved environment with every key, quota and permission: no problem {up()}")
r = up(missing=["backup_write"])
check(len(r) == 1 and "MAINBUS_AWS_BACKUP_WRITE_* (backup_write)" in r[0] and "aws-key-set -e asample" in r[0],
      f"a missing kind is named with its fix {r}")
other = {"cluster_write": {"result": {"Account": "210987654321", "Arn": "arn:aws:iam::210987654321:user/x"}},
         "backup_write": {"result": {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/mainbus-"
                                                                       f"{ENV}-cluster-write"}}}
r = up(identities=other)
check(len(r) == 2 and has(r, "cluster_write key belongs to the account 210987654321")
      and has(r, "backup_write key is", "mainbus-asample-backup-write"), f"another account, another user {r}")
r = up(identities={"cluster_write": {"error": {"code": "InvalidClientTokenId"}, "failed": True}})
check(len(r) == 1 and "InvalidClientTokenId" in r[0] and "--force" in r[0], f"a revoked key {r}")
r = up(quotas={"L-1216C47A": 16.0, "L-0263D0A3": 4.0})
check(has(r, "On-Demand Standard vCPUs", "is 16", "need 24") and has(r, "Elastic IPs", "is 4", "holds 5"),
      f"quotas below what the environment needs {r}")
r = up(dry_runs={"mainbus-node-1": "UnauthorizedOperation", "mainbus-node-2": "DryRunOperation",
                 "mainbus-node-3": "DryRunOperation"})
check(len(r) == 1 and "mainbus-node-1 (UnauthorizedOperation)" in r[0] and "iam:PassRole" in r[0],
      f"RunInstances in DryRun refused {r}")
r = up(mkfs="mke2fs 1.42.9 (28-Dec-2013)")
check(len(r) == 1 and "e2fsprogs 1.43" in r[0], f"an mkfs.ext4 without -d {r}")
r = up(errors=["Look up the stack: AccessDenied"])
check(len(r) == 1 and "AccessDenied" in r[0], f"a lookup AWS refused stops the judgement there {r}")
# <<< preflight <<<

finish()
