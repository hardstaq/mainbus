"""mainbus down and mainbus purge on aws (roles/aws_teardown,
playbooks/aws-down.yml) against the local AWS (tests/aws_stub with
tests/aws_reserve/moto_cfn.py), on a copy of examples/environments/aws-sample
named asample.

First the judgement on fixtures. Then, in order on one local AWS: mainbus
reserve makes the stack; the instances, their volumes, a detached seed
volume, the AMI and a seed snapshot mainbus up and node-image would make
are seeded with boto3 (with another environment's AMI and both buckets);
without the typed code's variable nothing is called; an instance in the VPC
not tagged for the environment refuses down and purge before any write;
a purge mainbus reserve's absent would refuse (the environment, a stack
being changed) stops before any call or write, the instances left;
down terminates the instances (termination protection lifted first),
deletes the detached volume and the seed snapshot and keeps the stack, its
addresses, the AMI and provider.yml; a second down reads only; purge deletes the stack, every
address, provider.yml, the environment's AMIs and snapshots, .secrets but
the age key and the root CA, and leaves another environment's AMI; a second
purge reads only; no run makes an S3 call or touches a bucket. Every call
is one the cluster_write policy allows; no key is in any output (one run
with -vvv).

    uv run --group aws-test python tests/aws_teardown/test_aws_teardown.py
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "aws_reserve"))
sys.path.insert(0, str(HERE.parents[1] / "ansible/roles/aws_teardown/filter_plugins"))
from driver import ENV, NODES, Lab, check, finish, instances, seed_ami, seed_instances  # noqa: E402
from aws_teardown import aws_teardown_judge, aws_teardown_tagged  # noqa: E402

CONFIRMED = {"mainbus_down_confirmed": True}
PURGE = {"mainbus_down_confirmed": True, "mainbus_purge": True}
SECRETS = ["age.key", "mainbus-ca.crt", "mainbus-ca.key.age", "kubeconfig", "known_hosts", "rke2-token"]


def instance(iid, env, state="running", vpc="vpc-1", node=""):
    t = [{"key": "mainbus/env", "value": env}] if env else []
    if node:
        t.append({"key": "mainbus/node", "value": node})
    return {"instanceId": iid, "instanceState": {"name": state}, "vpcId": vpc, "tagSet": t}


def stack_in(lab, status):
    """DescribeStacks' answer for the environment's stack in status."""
    stack_id = lab.boto("cloudformation").describe_stacks(StackName=f"mainbus-{ENV}")["Stacks"][0]["StackId"]
    return ("<DescribeStacksResponse xmlns=\"http://cloudformation.amazonaws.com/doc/2010-05-15/\">"
            f"<DescribeStacksResult><Stacks><member><StackName>mainbus-{ENV}</StackName><StackId>{stack_id}"
            f"</StackId><StackStatus>{status}</StackStatus><CreationTime>2026-12-09T00:00:00Z</CreationTime>"
            f"<Tags><member><Key>mainbus/env</Key><Value>{ENV}</Value></member></Tags></member></Stacks>"
            "</DescribeStacksResult><ResponseMetadata><RequestId>r</RequestId></ResponseMetadata>"
            "</DescribeStacksResponse>")


def judgements():
    res = {"reservationSet": [{"instancesSet": [
        instance("i-1", ENV, node="mainbus-node-1"), instance("i-2", ENV, "terminated", node="mainbus-node-2"),
        instance("i-3", ENV, "shutting-down", node="mainbus-node-3"), instance("i-4", ENV, node="old-node"),
        instance("i-5", "other"), instance("i-6", ""), instance("i-7", "other", vpc="vpc-2"),
        instance("i-8", "", "terminated")]}]}
    j = aws_teardown_judge([res, res], ENV, "vpc-1", NODES)
    check([i["id"] for i in j["targets"]] == ["i-1", "i-3", "i-4"], f"targets: the environment's live ones {j}")
    check([i["id"] for i in j["foreign"]] == ["i-5", "i-6"],
          "foreign: live ones in the VPC of another environment or untagged; another VPC's not")
    check(j["unlisted"] == ["i-4"] and j["waiting"] == ["i-3"], "unlisted and waiting named")
    check(aws_teardown_judge(res, ENV, "", NODES)["foreign"] == [], "no VPC known: nothing is foreign")
    vols = {"volumeSet": [{"volumeId": "vol-1", "tagSet": [{"key": "mainbus/env", "value": ENV}]},
                          {"volumeId": "vol-2", "tagSet": [{"key": "mainbus/env", "value": "other"}]},
                          {"volumeId": "vol-3"}]}
    check(aws_teardown_tagged(vols, ENV, "volumeSet", "volumeId") == ["vol-1"], "only what is tagged for it")


def runs():
    lab = Lab(prefix="mainbus-aws-teardown-test-")
    ec2 = lab.boto("ec2")
    try:
        r = lab.play("05-aws-reserve.yml", ["cluster_write"])
        check(r.rc == 0, f"mainbus reserve makes the stack {r if r.rc else ''}")
        ami, ami_snap = seed_ami(lab)
        other_ami, other_snap = seed_ami(lab, name="other", env="other")
        ids = seed_instances(lab, image=ami)
        seed = ec2.create_volume(AvailabilityZone="eu-central-1b", Size=1, TagSpecifications=[
            {"ResourceType": "volume", "Tags": [{"Key": "mainbus/env", "Value": ENV},
                                                {"Key": "mainbus/role", "Value": "seed"}]}])["VolumeId"]
        seed_snap = ec2.create_snapshot(VolumeId=seed, TagSpecifications=[
            {"ResourceType": "snapshot", "Tags": [{"Key": "mainbus/env", "Value": ENV},
                                                  {"Key": "mainbus/role", "Value": "seed"}]}])["SnapshotId"]
        s3 = lab.boto("s3", "backup_write", "eu-west-1")
        for bucket in ("mainbusasample", "mainbusasamplelogs"):
            s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})
        for name in SECRETS:
            (lab.secrets / name).write_text(name + "\n")
        provider = lab.provider_file.read_text()

        for what, extra in (("down", {}), ("purge", {"mainbus_purge": True})):
            r = lab.play("aws-down.yml", ["cluster_write"], extra)
            check(r.rc != 0 and r.log == [] and "asks for a typed code" in r.out,
                  f"a {what} without the typed code calls nothing")

        out = lab.outputs()
        foreign = ec2.run_instances(
            ImageId=ami, MinCount=1, MaxCount=1, InstanceType="t3.micro", SubnetId=out["NodesSubnetId"],
            TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "mainbus/env", "Value": "other"}]}]
        )["Instances"][0]["InstanceId"]
        for what, extra in (("down", CONFIRMED), ("purge", PURGE)):
            r = lab.play("aws-down.yml", ["cluster_write"], extra)
            check(r.rc != 0 and r.writes == [] and foreign in r.out and "not tagged mainbus/env=asample" in r.out,
                  f"a {what} with another environment's instance in the VPC writes nothing: {r.writes}")
        check(all(s == "running" for s in instances(lab).values()), "the instances are left running")
        ec2.terminate_instances(InstanceIds=[foreign])

        # A purge mainbus reserve's absent would refuse stops before anything
        # changes (as on hcloud), never after the instances are gone.
        env_file = lab.inventory / "environment.yml"
        original = env_file.read_text()
        env_file.write_text(original.replace("operator_sources:\n          - 0.0.0.0/0", "operator_sources: []"))
        r = lab.play("aws-down.yml", ["cluster_write"], PURGE)
        check(r.rc != 0 and r.log == [] and "operator_sources" in r.out and "Nothing was called" in r.out,
              f"a purge of an environment reserve would refuse calls nothing: {r.actions}")
        env_file.write_text(original)
        lab.override("cloudformation", "DescribeStacks", stack_in(lab, "UPDATE_IN_PROGRESS"))
        r = lab.play("aws-down.yml", ["cluster_write"], PURGE)
        lab.override("cloudformation", "DescribeStacks", None)
        check(r.rc != 0 and r.writes == [] and "is UPDATE_IN_PROGRESS" in r.out,
              f"a purge of a stack reserve's absent would refuse writes nothing: {r.writes}")
        check(all(s == "running" for s in instances(lab).values()), "the instances are left running")

        r = lab.play("aws-down.yml", ["cluster_write"], CONFIRMED, verbose=3)
        check(r.rc == 0, f"down runs {r if r.rc else ''}")
        check(r.writes.count("ModifyInstanceAttribute") == 3 and r.writes.count("TerminateInstances") == 1
              and r.writes.index("ModifyInstanceAttribute") < r.writes.index("TerminateInstances")
              and r.writes[-2:] == ["DeleteVolume", "DeleteSnapshot"]
              and set(r.writes) == {"ModifyInstanceAttribute", "TerminateInstances", "DeleteVolume", "DeleteSnapshot"},
              f"protection lifted, the instances terminated, the detached volume and the seed snapshot deleted:"
              f" {r.writes}")
        check(all(instances(lab).get(i) == "terminated" for i in ids.values()), "the instances are terminated")
        check(not [v for v in ec2.describe_volumes()["Volumes"] if v["VolumeId"] == seed], "the seed volume is gone")
        check(lab.outputs() and lab.provider_file.read_text() == provider,
              "the stack and provider.yml are kept")
        check(len(ec2.describe_addresses(Filters=[{"Name": "tag:mainbus/env", "Values": [ENV]}])["Addresses"]) == 5,
              "the five Elastic IPs are kept")
        check(ec2.describe_images(ImageIds=[ami])["Images"], "the AMI is kept")
        snaps = [s["SnapshotId"] for s in ec2.describe_snapshots(OwnerIds=["self"])["Snapshots"]]
        check(seed_snap not in snaps and ami_snap in snaps,
              "the seed snapshot is deleted (its launch token spent), the AMI's kept")
        check(not (lab.secrets / "known_hosts").exists() and (lab.secrets / "kubeconfig").exists(),
              "the host keys are forgotten, the other secrets kept")
        check(not [e for e in r.log if e["service"] == "s3"], "no S3 call")

        r = lab.play("aws-down.yml", ["cluster_write"], CONFIRMED)
        check(r.rc == 0 and r.writes == [], f"a second down reads only: {r.writes} {r if r.rc else ''}")

        r = lab.play("aws-down.yml", ["cluster_write"], PURGE)
        check(r.rc == 0, f"purge runs {r if r.rc else ''}")
        check("DeleteStack" in r.writes and "UpdateTerminationProtection" in r.writes
              and r.writes.count("DeregisterImage") == 1 and r.writes.count("DeleteSnapshot") == 1
              and r.writes.index("DeleteStack") < r.writes.index("DeregisterImage")
              < r.writes.index("DeleteSnapshot"), f"the stack, then the AMI, then the snapshots: {r.writes}")
        cf = lab.boto("cloudformation")
        stacks = [s for s in cf.list_stacks()["StackSummaries"] if s["StackStatus"] != "DELETE_COMPLETE"]
        check(stacks == [], "the stack is deleted")
        left = (ec2.describe_addresses(Filters=[{"Name": "tag:mainbus/env", "Values": [ENV]}])["Addresses"]
                + ec2.describe_network_interfaces(Filters=[{"Name": "tag:mainbus/env", "Values": [ENV]}])
                ["NetworkInterfaces"]
                + ec2.describe_images(Owners=["self"], Filters=[{"Name": "tag:mainbus/env", "Values": [ENV]}])
                ["Images"]
                + ec2.describe_snapshots(OwnerIds=["self"], Filters=[{"Name": "tag:mainbus/env", "Values": [ENV]}])
                ["Snapshots"])
        check(left == [], f"nothing tagged for the environment is left: {left}")
        snaps = [s["SnapshotId"] for s in ec2.describe_snapshots(OwnerIds=["self"])["Snapshots"]]
        check(ami_snap not in snaps and seed_snap not in snaps, "the AMI's and the seed's snapshots are deleted")
        check(ec2.describe_images(ImageIds=[other_ami])["Images"] and other_snap in snaps,
              "another environment's AMI and snapshot are left")
        check(not lab.provider_file.exists(), "provider.yml is removed")
        kept = sorted(p.name for p in lab.secrets.iterdir())
        check(kept == ["age.key", "mainbus-ca.crt", "mainbus-ca.key.age"],
              f".secrets keeps the age key and the root CA only: {kept}")
        check(not [e for e in r.log if e["service"] == "s3"], "no S3 call")

        r = lab.play("aws-down.yml", ["cluster_write"], PURGE)
        check(r.rc == 0 and r.writes == [], f"a second purge reads only: {r.writes} {r if r.rc else ''}")

        r = lab.play("aws-down.yml", ["cluster_write"], {**PURGE, "mainbus_purge_age_key": True})
        check(r.rc == 0 and r.writes == [] and not (lab.secrets / "age.key").exists(),
              "purge with mainbus_purge_age_key deletes the age key too")

        check(lab.refused() == [], f"every call is one cluster_write's policy allows: {lab.refused()}")
        # Test side, after the last check of the log.
        buckets = [b["Name"] for b in s3.list_buckets()["Buckets"]]
        check({"mainbusasample", "mainbusasamplelogs"} <= set(buckets), f"both buckets are untouched: {buckets}")

        r = lab.play("aws-down.yml", ["cluster_write"], CONFIRMED,
                     inventory=Path(__file__).resolve().parents[2] / "examples/environments/libvirt-sample/inventory")
        check(r.rc != 0 and r.log == [] and "mainbus down and mainbus purge on AWS" in r.out,
              "an environment on another provider is refused before any call")
    finally:
        lab.close()


if __name__ == "__main__":
    judgements()
    runs()
    finish("aws_teardown")
