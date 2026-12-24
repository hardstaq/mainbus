"""The nodes on AWS against the tests' local AWS (roles/aws_nodes,
playbooks/10-aws-nodes.yml, and the preflight's group aws), offline. Part
of mainbus test (--suite aws_nodes):

    uv run --group aws-test python tests/aws_nodes/test_aws_nodes.py

tests/aws_stub/serve.py as a process (moto behind the verifying proxy), a
copy of examples/environments/aws-sample named asample, mainbus reserve's
objects and mainbus node-image's AMI seeded with boto3 (seed.py) and a
provider.yml written to match, a stub ssh (stub_ssh.py) answering from
the harness's state, and the real mkfs.ext4 behind mkfs_keep.sh, which
keeps each seed for this test to open. Each playbook runs as bin/mainbus
runs it, with only the keys of the kinds mainbus up needs in its
environment. The cases:

- the preflight's group aws: passes on a reserved environment with only
  reads and RunInstances in DryRun; refuses a missing key, a key of
  another account, no stack, provider.yml unlike the stack's Outputs, no
  AMI, a low vCPU quota and RunInstances refused in DryRun, each with
  reads only and its fix;
- the first run: the identity first, then each node in turn (its seed
  built and uploaded, RunInstances with the ClientToken
  <env>-<node>-<seed snapshot>, the volumes tagged, the node's own SSH and
  Combustion's marker, the format script by volume id, the seed detached
  and deleted with its snapshot, the pending tag removed); the instance
  as ADR-0046 launches it; each seed an ext4 labelled combustion holding
  combustion/script with root's public key and no secret;
- a second run reads only, boots nothing, formats nothing;
- a stopped node with drifted tags and metadata options is converged and
  started, nothing else;
- runs stopped at RunInstances, after it, at the node's SSH and at a
  foreign filesystem, each finished by the next run without a second
  seed or instance for a node, each seed an instance was launched from
  tagged mainbus/launched (never used again: a new seed, a new token);
- every call of the role's kinds allowed by its policy (policies.yml,
  tests/aws_stub/policy.py), and no key in any output.
"""

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import runner  # noqa: E402
import seed  # noqa: E402
from runner import ROOT, actions, check, finish, no_key  # noqa: E402

ENV = "asample"
NODES = list(seed.NODES)
KINDS = ("cluster_write", "backup_write")
WRITE = ("cluster_write",)
reads_only = {"Describe", "Get", "List", "Head"}


def results(r, name):
    """Every host result of the tasks whose name ends with name."""
    out = []
    for play in r["doc"].get("plays", []):
        for task in play.get("tasks", []):
            if task["task"]["name"].endswith(name):
                out += list(task["hosts"].values())
    return out


def launches(r):
    """The parameters of each RunInstances the run sent (not in DryRun)."""
    return [p for p in runner.calls(r["requests"], "RunInstances") if p.get("DryRun") != "true"]


def run_tokens(r):
    return [p.get("ClientToken") for p in launches(r)]


def mapping(p):
    """RunInstances's BlockDeviceMapping by device: {name: {key: value}}."""
    out = {}
    for k, v in p.items():
        m = re.fullmatch(r"BlockDeviceMapping\.([0-9]+)\.(.+)", k)
        if m:
            out.setdefault(m.group(1), {})[m.group(2)] = v
    return {d.pop("DeviceName"): d for d in out.values()}


class Case:
    """One harness, one environment, its stub ssh and seeds."""

    def __init__(self, tmp, name):
        self.dir = Path(tmp) / name
        self.dir.mkdir()
        self.aws = runner.Aws(self.dir, ENV)
        self.env_dir = seed.environment(self.dir, ENV)
        self.seed = seed.Seed(self.aws.state, ENV).reserve().image()
        self.seed.write_provider(self.env_dir)
        self.ssh = self.dir / "ssh"
        self.seeds = self.dir / "seeds"
        self.ssh.mkdir()
        self.seeds.mkdir()
        self.calls = []

    def run(self, playbook="10-aws-nodes.yml", kinds=KINDS, extra=None, environ=None):
        extra = {"aws_nodes_ssh": str(ROOT / "tests/aws_nodes/stub_ssh.py"), "aws_nodes_ssh_retries": 1,
                 "aws_nodes_ssh_delay": 0, "aws_nodes_wait_delay": 0, "aws_nodes_wait_retries": 5,
                 "aws_nodes_mkfs": str(ROOT / "tests/aws_nodes/mkfs_keep.sh"), **(extra or {})}
        environ = {"STUB_SSH_LOG": str(self.ssh / "log.jsonl"), "STUB_SSH_DIR": str(self.ssh),
                   "STUB_SEED_DIR": str(self.seeds), **(environ or {})}
        r = runner.run(playbook, self.env_dir, self.aws, kinds=kinds, extra=extra, environ=environ)
        self.calls += r["log"]
        return r

    def preflight(self, kinds=KINDS):
        return self.run("preflight.yml", kinds=kinds, extra={"preflight_checks": ["aws"]})

    def ec2(self):
        return self.seed.client("ec2", "cluster_read")

    def instances(self):
        out = []
        for res in self.ec2().describe_instances()["Reservations"]:
            out += [i for i in res["Instances"] if i["State"]["Name"] != "terminated"]
        return out

    def ssh_log(self):
        f = self.ssh / "log.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def mkfs_log(self):
        f = self.ssh / "mkfs.log"
        return f.read_text().splitlines() if f.exists() else []

    def stop(self):
        self.aws.stop()


def tag(i, key):
    return {t["Key"]: t["Value"] for t in i.get("Tags", [])}.get(key)


def name_of(i):
    return tag(i, "Name")


def preflight_cases(c):
    r = c.preflight()
    check(r["rc"] == 0 and actions(r["log"], KINDS, writes_only=True) == []
          and actions(r["log"], KINDS).count("RunInstances") == 3
          and all(e["dry_run"] for e in r["log"] if e["action"] == "RunInstances"),
          f"preflight: a reserved environment passes with reads and RunInstances in DryRun only {r['failed']}")
    check(actions(r["log"], KINDS)[:2] == ["GetCallerIdentity", "GetCallerIdentity"],
          "preflight: each key's identity is asked before anything else")

    def refused(label, words, kinds=KINDS):
        r = c.preflight(kinds)
        msg = " ".join(r["failed"])
        check(r["rc"] != 0 and all(w in msg for w in words) and actions(r["log"], KINDS, writes_only=True) == []
              and no_key(r["text"]), f"preflight refuses {label}, reads only, no key in the output: {msg[:600]}")
        return r

    r = refused("a missing key", ["backup_write", "aws-key-set -e asample"], kinds=("cluster_write",))
    check(actions(r["log"]) == ["GetCallerIdentity"], "preflight: nothing is looked up while a key is missing")
    other = ("<GetCallerIdentityResponse xmlns=\"https://sts.amazonaws.com/doc/2011-06-15/\"><GetCallerIdentityResult>"
             "<Arn>arn:aws:iam::210987654321:user/mainbus-asample-cluster-write</Arn><UserId>AIDAX</UserId>"
             "<Account>210987654321</Account></GetCallerIdentityResult></GetCallerIdentityResponse>")
    c.aws.override("sts", "GetCallerIdentity", other)
    r = refused("a key of another account", ["belongs to the account 210987654321", "aws.account_id 123456789012"])
    check("DescribeStacks" not in actions(r["log"]), "preflight: nothing else is read with a key of another account")
    c.aws.override("sts", "GetCallerIdentity", None)
    missing = ("<ErrorResponse><Error><Type>Sender</Type><Code>ValidationError</Code><Message>Stack with id "
               "mainbus-asample does not exist</Message></Error><RequestId>1</RequestId></ErrorResponse>")
    c.aws.override("cloudformation", "DescribeStacks", missing, status=400)
    refused("no stack", ["No stack mainbus-asample", "mainbus reserve -e asample"])
    c.aws.override("cloudformation", "DescribeStacks", None)
    good = c.seed.provider()
    bad = json.loads(json.dumps(good))
    bad["all"]["vars"]["mainbus_provider_aws"]["nodes_security_group_id"] = "sg-0000000000000dead"
    c.seed.write_provider(c.env_dir, bad)
    refused("provider.yml unlike the stack", ["provider.yml differs", "nodes_security_group_id is sg-0000000000000dead"])
    c.seed.write_provider(c.env_dir, good)
    no_images = ("<DescribeImagesResponse xmlns=\"http://ec2.amazonaws.com/doc/2016-11-15/\"><requestId>1</requestId>"
                 "<imagesSet/></DescribeImagesResponse>")
    c.aws.override("ec2", "DescribeImages", no_images)
    refused("no AMI", ["No AMI tagged mainbus/env=asample", "mainbus node-image -e asample"])
    c.aws.override("ec2", "DescribeImages", None)
    quota = {"Quota": {"ServiceCode": "ec2", "QuotaCode": "L-1216C47A", "Value": 16.0}}
    c.aws.override("servicequotas", "GetServiceQuota", quota, times=1)
    refused("a low vCPU quota", ["On-Demand Standard vCPUs", "is 16", "need 24"])
    denied = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response><Errors><Error><Code>UnauthorizedOperation</Code>"
              "<Message>You are not authorized to perform this operation.</Message></Error></Errors><RequestID>1"
              "</RequestID></Response>")
    c.aws.override("ec2", "RunInstances", denied, status=403)
    refused("RunInstances refused in DryRun", ["RunInstances in DryRun was refused", "UnauthorizedOperation",
                                               "iam:PassRole"])
    c.aws.override("ec2", "RunInstances", None)


def first_run_cases(c):
    r = c.run()
    check(r["rc"] == 0, f"first run: every node created {r['failed']}")
    seq = actions(r["log"], WRITE)
    check(seq[0] == "GetCallerIdentity", "first run: the key's identity is asked before anything else")
    writes = actions(r["log"], WRITE, writes_only=True)
    # The seed marked launched (one CreateTags), then the four volumes' roles.
    one = ["StartSnapshot", "CompleteSnapshot", "RunInstances", "CreateTags", "CreateTags", "CreateTags", "CreateTags",
           "CreateTags", "DetachVolume", "DeleteVolume", "DeleteSnapshot", "DeleteTags"]
    squeezed = [w for w in writes if w != "PutSnapshotBlock"]
    check(squeezed == one * 3, f"first run: each node's writes in order, one node after the other {squeezed}")
    check(writes.count("PutSnapshotBlock") >= 3, "first run: each seed's non-zero blocks uploaded")
    check(actions(r["log"], ["backup_write"]) == [], "first run: the nodes use cluster_write only")
    tokens = run_tokens(r)
    snaps = [h.get("snapshot_id", "") for n in NODES
             for h in results(r, f"Upload the seed as a snapshot of a 1 GiB volume ({n})")]
    check(tokens == [f"{ENV}-{n}-{s}" for n, s in zip(NODES, snaps)] and all(s.startswith("snap-") for s in snaps),
          f"first run: RunInstances's ClientToken is <env>-<node>-<seed snapshot> {tokens}")
    for n, p, snap in zip(NODES, launches(r), snaps):
        m = mapping(p)
        want = {"DisableApiTermination": "true", "MetadataOptions.HttpTokens": "required",
                "MetadataOptions.HttpPutResponseHopLimit": "1", "MetadataOptions.HttpEndpoint": "enabled",
                "MetadataOptions.InstanceMetadataTags": "disabled", "MaintenanceOptions.AutoRecovery": "default",
                "IamInstanceProfile.Name": f"mainbus-{ENV}-node", "Placement.GroupName": f"mainbus-{ENV}",
                "NetworkInterface.1.DeviceIndex": "0",
                "NetworkInterface.1.NetworkInterfaceId": c.seed.hosts[n]["mainbus_node_eni"],
                "InstanceType": "c6a.2xlarge", "ImageId": c.seed.ami, "MinCount": "1", "MaxCount": "1"}
        wrong = {k: p.get(k) for k, v in want.items() if p.get(k) != v}
        devices = {d: (e.get("Ebs.VolumeSize"), e.get("Ebs.VolumeType"), e.get("Ebs.Encrypted"),
                       e.get("Ebs.DeleteOnTermination"), e.get("Ebs.SnapshotId")) for d, e in m.items()}
        check(not wrong and devices == {"/dev/sda1": ("40", "gp3", "true", "true", None),
                                        "/dev/sdf": ("100", "gp3", "true", "true", None),
                                        "/dev/sdg": ("40", "gp3", "true", "true", None),
                                        "/dev/sdh": ("1", "gp3", "true", "true", snap)}
              and m["/dev/sdf"].get("Ebs.Iops") == "3000" and m["/dev/sdf"].get("Ebs.Throughput") == "125",
              f"{n}: RunInstances as ADR-0046 has it (its interface, the node role, IMDSv2 with one hop, termination"
              f" protection, automatic recovery, gp3 encrypted volumes, the seed at /dev/sdh) {wrong} {devices}")
        tagged = {v for k, v in p.items() if re.fullmatch(r"TagSpecification\.1\.Tag\.[0-9]+\.Value", k)}
        check(p.get("TagSpecification.1.ResourceType") == "instance" and "pending" in tagged
              and f"{ENV}-{n}" in tagged and p.get("TagSpecification.2.ResourceType") == "volume",
              f"{n}: launched with its Name and mainbus/first-boot=pending, its volumes tagged at launch")
    insts = {name_of(i): i for i in c.instances()}
    check(sorted(insts) == [f"{ENV}-{n}" for n in NODES], f"first run: one instance per node {sorted(insts)}")
    ec2 = c.ec2()
    for n in NODES:
        i = insts[f"{ENV}-{n}"]
        eni = i["NetworkInterfaces"][0]
        md = i["MetadataOptions"]
        devices = {b["DeviceName"]: b["Ebs"]["VolumeId"] for b in i["BlockDeviceMappings"]}
        vols = {v["VolumeId"]: v for v in ec2.describe_volumes(VolumeIds=list(devices.values()))["Volumes"]}
        dat = vols[devices["/dev/sdf"]]
        check(eni["NetworkInterfaceId"] == c.seed.hosts[n]["mainbus_node_eni"] and eni["PrivateIpAddress"]
              == seed.NODES[n] and i["PublicIpAddress"] == c.seed.hosts[n]["ansible_host"]
              and i["InstanceType"] == "c6a.2xlarge" and i["ImageId"] == c.seed.ami
              and i["IamInstanceProfile"]["Arn"].endswith(f"instance-profile/mainbus-{ENV}-node")
              and (md["HttpTokens"], md["HttpPutResponseHopLimit"], md["HttpEndpoint"], md["InstanceMetadataTags"])
              == ("required", 1, "enabled", "disabled"),
              f"{n}: running on its own network interface and Elastic IP, from the AMI, with the node role and"
              f" IMDSv2 with one hop {i.get('IamInstanceProfile')} {md}")
        check(sorted(devices) == ["/dev/sda1", "/dev/sdf", "/dev/sdg"]
              and all(v["VolumeType"] == "gp3" and v["Encrypted"] for v in vols.values())
              and (dat["Size"], dat["Iops"]) == (100, 3000) and vols[devices["/dev/sdg"]]["Size"] == 40
              and vols[devices["/dev/sda1"]]["Size"] == 40
              and {tag(v, "mainbus/role") for v in vols.values()} == {"root", "data", "images"}
              and all(tag(v, "mainbus/node") == n and tag(v, "mainbus/env") == ENV for v in vols.values()),
              f"{n}: root, data and images gp3 and encrypted, tagged with their node and role; the seed is gone")
        check(tag(i, "mainbus/first-boot") is None and tag(i, "mainbus/role") == "server"
              and tag(i, "mainbus/node") == n and tag(i, "mainbus/env") == ENV,
              f"{n}: tagged, its first-boot pending tag removed")
        script = next((e["stdin"] for e in c.ssh_log() if e["command"] == "bash -s"
                       and e["host"] == i["PublicIpAddress"]), "")
        paths = [seed_path(devices["/dev/sdf"]), seed_path(devices["/dev/sdg"])]
        check(f"format_volume '{paths[0]}' ext4 longhorn" in script and f"format_volume '{paths[1]}' xfs rke2-images"
              in script and "blkid -p" in script and "/dev/sd" not in script.split("set -euo pipefail")[1]
              and "/dev/nvme" not in script,
              f"{n}: data and images formatted by their volume ids only when blank, never by a device name")
    mk = c.mkfs_log()
    check(len(mk) == 6 and sum("ext4 longhorn" in m for m in mk) == 3 and sum("xfs rke2-images" in m for m in mk) == 3,
          f"first run: each node's two volumes formatted once {mk}")
    seeds_left = ec2.describe_snapshots(OwnerIds=["self"], Filters=[{"Name": "tag:mainbus/role", "Values": ["seed"]}])
    vols_left = ec2.describe_volumes(Filters=[{"Name": "tag:mainbus/role", "Values": ["seed"]}])
    check(seeds_left["Snapshots"] == [] and vols_left["Volumes"] == [], "first run: every seed volume and snapshot deleted")
    markers = [e for e in c.ssh_log() if e["command"] == "cat /etc/mainbus-firstboot"]
    check({e["host"] for e in markers} == {i["PublicIpAddress"] for i in insts.values()}
          and all(e["known_hosts"].endswith(f"environments/{ENV}/.secrets/known_hosts") for e in c.ssh_log()),
          "first run: each node's own SSH and first-boot marker, its host key recorded in the environment's known_hosts")
    check_seeds(c)
    check(no_key(r["text"]), "first run: no key in the output")
    return r


def seed_path(volume_id):
    return "/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_" + volume_id.replace("-", "")


def check_seeds(c):
    pub = (c.env_dir / ".secrets/id_ed25519.pub").read_text().strip()
    images = sorted(c.seeds.glob("seed-*.img"))
    ok = len(images) == 3
    for img in images:
        probe = subprocess.run(["blkid", "-p", "-o", "export", str(img)], capture_output=True, text=True).stdout
        ls = subprocess.run(["debugfs", "-R", "ls -p /combustion", str(img)], capture_output=True, text=True).stdout
        script = subprocess.run(["debugfs", "-R", "cat /combustion/script", str(img)], capture_output=True,
                                text=True).stdout
        names = sorted(x.split("/")[5] for x in ls.splitlines() if x.count("/") >= 6 and x.split("/")[5] not in
                       (".", ".."))
        ok = ok and ("TYPE=ext4" in probe and "LABEL=combustion" in probe and img.stat().st_size == 16 << 20
                     and names == ["script"] and script.startswith("#!/bin/bash\n# combustion: network")
                     and pub in script and "PRIVATE KEY" not in script and "combustion done" in script)
    check(ok, f"each seed: a 16 MiB ext4 labelled combustion with only combustion/script, root's public key, no secret"
              f" ({len(images)} seeds)")


def second_run_cases(c):
    ssh_before, mkfs_before = len(c.ssh_log()), len(c.mkfs_log())
    r = c.run()
    check(r["rc"] == 0 and actions(r["log"], KINDS, writes_only=True) == [],
          f"second run: reads only {actions(r['log'], KINDS, writes_only=True)} {r['failed']}")
    check(len(c.ssh_log()) == ssh_before and len(c.mkfs_log()) == mkfs_before and len(c.instances()) == 3,
          "second run: no boot, no SSH, no format, no instance")
    r = c.preflight()
    check(r["rc"] == 0 and "RunInstances" not in actions(r["log"]),
          f"preflight on running nodes: passes, no DryRun (nothing to create) {r['failed']}")


def keep_cases(c):
    ec2 = c.seed.client("ec2")
    insts = {name_of(i): i for i in c.instances()}
    i2 = insts[f"{ENV}-mainbus-node-2"]["InstanceId"]
    i3 = insts[f"{ENV}-mainbus-node-3"]["InstanceId"]
    ec2.stop_instances(InstanceIds=[i2])
    ec2.create_tags(Resources=[i3], Tags=[{"Key": "mainbus/role", "Value": "drifted"}])
    ec2.modify_instance_metadata_options(InstanceId=i3, HttpTokens="optional", HttpPutResponseHopLimit=2)
    r = c.run()
    writes = actions(r["log"], WRITE, writes_only=True)
    check(r["rc"] == 0 and sorted(writes) == ["CreateTags", "ModifyInstanceMetadataOptions", "StartInstances"],
          f"keep: a stopped node started, drifted tags and metadata options converged, nothing else {writes}"
          f" {r['failed']}")
    now = {name_of(i): i for i in c.instances()}
    md = now[f"{ENV}-mainbus-node-3"]["MetadataOptions"]
    check(now[f"{ENV}-mainbus-node-2"]["State"]["Name"] == "running"
          and tag(now[f"{ENV}-mainbus-node-3"], "mainbus/role") == "server"
          and (md["HttpTokens"], md["HttpPutResponseHopLimit"]) == ("required", 1), "keep: as ADR-0046 has them again")
    r = c.run()
    check(r["rc"] == 0 and actions(r["log"], KINDS, writes_only=True) == [], "keep: the run after reads only")


def stopped_cases(c):
    denied = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response><Errors><Error><Code>UnauthorizedOperation</Code>"
              "<Message>Injected.</Message></Error></Errors><RequestID>1</RequestID></Response>")
    # 1: RunInstances refused once: the seed is uploaded, no instance.
    c.aws.override("ec2", "RunInstances", denied, status=403, times=1)
    r1 = c.run()
    check(r1["rc"] != 0 and any("Nothing is lost" in f for f in r1["failed"]) and c.instances() == [],
          f"stopped at RunInstances: no instance, the run says the next one goes on {r1['failed']}")
    t1 = run_tokens(r1)
    # 2: the seed of run 1 is used again with the same ClientToken; stopped after RunInstances.
    c.aws.override("ec2", "CreateTags", denied, status=403, times=1)
    r2 = c.run()
    w2 = actions(r2["log"], WRITE, writes_only=True)
    t2 = run_tokens(r2)
    check(r2["rc"] != 0 and "StartSnapshot" not in w2 and w2[:2] == ["RunInstances", "CreateTags"] and t1 == t2
          and len(t2) == 1 and len(c.instances()) == 1,
          f"the next run uses run 1's seed and the same ClientToken {t2}, launches, and stops after it {w2}")
    i1 = c.instances()[0]
    check(tag(i1, "mainbus/first-boot") == "pending", "an instance stopped in its first boot keeps the pending tag")
    # 3: node 1 resumed without a second instance; node 2's SSH does not answer.
    host2 = c.seed.hosts["mainbus-node-2"]["ansible_host"]
    r3 = c.run(environ={"STUB_SSH_NODE_DOWN": host2})
    w3 = actions(r3["log"], WRITE, writes_only=True)
    check(r3["rc"] != 0 and w3.count("RunInstances") == 1 and w3.count("DeleteTags") == 1
          and any("did not answer SSH" in f and "mainbus/first-boot=pending" in f for f in r3["failed"]),
          f"resumed: node 1 finished with no second RunInstances, node 2 launched and stopped at its SSH {w3}")
    # Node 2's seed is spent with that launch: should its instance go before
    # its first boot ends, the next run builds a new seed and token
    # (test_judgements.py: a launched seed is never used again). moto cannot
    # take a terminated instance's primary interface off, so the relaunch
    # itself is not run here.
    seed2 = [x for x in c.ec2().describe_snapshots(OwnerIds=["self"])["Snapshots"]
             if tag(x, "mainbus/role") == "seed" and tag(x, "mainbus/node") == "mainbus-node-2"]
    node2 = [i["InstanceId"] for i in c.instances() if name_of(i) == f"{ENV}-mainbus-node-2"]
    check(len(seed2) == 1 and len(node2) == 1 and tag(seed2[0], "mainbus/launched") == node2[0],
          f"the seed an instance was launched from is tagged mainbus/launched with that instance {seed2} {node2}")
    # 4: a foreign filesystem on node 3's data volume is refused; node 2 resumed.
    r4 = c.run(environ={"STUB_SSH_FOREIGN": c.seed.hosts["mainbus-node-3"]["ansible_host"]})
    w4 = actions(r4["log"], WRITE, writes_only=True)
    check(r4["rc"] != 0 and w4.count("RunInstances") == 1 and w4.count("DeleteTags") == 1
          and any("btrfs" in f or "nothing was formatted" in f for f in r4["failed"]),
          f"resumed: node 2 finished; node 3 launched, its foreign filesystem refused, nothing formatted {r4['failed']}")
    r5 = c.run()
    w5 = actions(r5["log"], WRITE, writes_only=True)
    names = sorted(name_of(i) for i in c.instances())
    ok = [i for i in c.instances() if tag(i, "mainbus/first-boot") is None]
    check(r5["rc"] == 0 and "RunInstances" not in w5 and names == [f"{ENV}-{n}" for n in NODES] and len(ok) == 3,
          f"the last run finishes node 3: one instance per node across five runs {names} {r5['failed']}")
    starts = actions(c.calls, WRITE).count("StartSnapshot")
    check(starts == 3, f"one seed per node across the runs {starts}")
    mk = c.mkfs_log()
    check(len(mk) == 6, f"each volume formatted once across the runs {mk}")


def main():
    tmp = tempfile.mkdtemp(prefix="mainbus-aws-nodes-test-")
    cases = []
    try:
        c = Case(tmp, "main")
        cases.append(c)
        preflight_cases(c)
        first_run_cases(c)
        second_run_cases(c)
        keep_cases(c)
        s = Case(tmp, "stopped")
        cases.append(s)
        stopped_cases(s)
        for x in cases:
            bad = x.aws.refused([e for e in x.calls if e.get("kind") in KINDS])
            check(bad == [], f"every call of {x.dir.name} allowed by its kind's policy (policies.yml) {bad[:5]}")
    finally:
        for x in cases:
            x.stop()
        shutil.rmtree(tmp, ignore_errors=True)
    finish()


if __name__ == "__main__":
    main()
