"""The first mainbus up of an AWS environment from nothing, in the order
https://docs.hardstaq.com/mainbus/aws.html ("The first mainbus up") gives the operator, against the
tests' local AWS (tests/aws_stub with moto's CloudFormation taught the
stack, tests/aws_reserve/moto_cfn.py, as a process) and the stub ssh of
the nodes (tests/aws_nodes/stub_ssh.py). Part of mainbus test (--suite
aws_up); offline, no AWS API, no credential but the harness's fixed fake
keys (tests/aws_stub/keys.py):

    uv run --group aws-test python tests/aws_up/test_aws_up.py

On a copy of examples/environments/aws-sample named asample in a
temporary data root, each playbook run as bin/mainbus runs it for its
verb: the shared inventory and the environment's, only the keys of the
kinds the verb table gives (cli/src/run/aws.rs) as MAINBUS_AWS_<KIND>_*,
the operator's AWS_* decoys that must never be used, the json-less
default callback. The steps:

1. which playbooks up.yml runs on each of the three providers;
2. mainbus aws-bootstrap (no key): the IAM template in the environment,
   cfn-lint clean;
3. mainbus aws-smoke (the four keys): identities and DryRun probes,
   nothing created;
4. mainbus reserve (cluster_write): the stack and provider.yml;
5. vpn.endpoint set from provider.yml's VPN Elastic IP, as the operator
   does;
6. mainbus node-image (cluster_write) from a tiny raw.xz served on
   127.0.0.1, through a copy of the release file naming it;
7. mainbus up's provider part (cluster_write and backup_write): the
   preflight's aws and objectstore groups (with the typed keys encrypted
   to a throwaway age key when the pinned sops is there), 10-aws-nodes.yml,
   16-aws-buckets.yml;
8. each of reserve, node-image, the preflight, the nodes and the buckets
   again: it passes and writes nothing (the harness's log holds reads and
   DryRun only);
9. mainbus drift (cluster_read): no drift; mainbus status (cluster_read);
   mainbus failover (cluster_failover): the VPN address to a node, then
   to another, the nodes' own Elastic IPs left alone;
10. mainbus down, then mainbus purge (cluster_write): nothing tagged for
    the environment is left in EC2 or CloudFormation, the buckets are
    kept (MainBus never deletes a bucket), provider.yml is gone.

Every call of every run is one its kind's policy allows (policies.yml
through tests/aws_stub/policy.py; aws-smoke's refused probes aside), and
no key of any kind is in any output, the first run of each step with
-vvv.
"""

import hashlib
import json
import lzma
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "aws_reserve"))
sys.path.insert(0, str(HERE.parent / "aws_stub"))
from driver import DECOYS, ENV, FAST, NODES, REPO, Lab, Run, check, finish, tags  # noqa: E402
import keys  # noqa: E402
sys.path.append(str(HERE.parent))
import newest_release  # noqa: E402

KINDS = ["cluster_read", "cluster_write", "cluster_failover", "backup_write"]
# The verb table (cli/src/run/aws.rs,
# https://docs.hardstaq.com/mainbus/aws.html#how-a-run-gets-the-keys).
VERB = {"aws-bootstrap": (), "aws-smoke": tuple(KINDS), "reserve": ("cluster_write",),
        "node-image": ("cluster_write",), "up": ("cluster_write", "backup_write"), "down": ("cluster_write",),
        "status": ("cluster_read",), "drift": ("cluster_read",), "failover": ("cluster_failover",)}
BUCKETS = (f"mainbus{ENV}", f"mainbus{ENV}logs")
BIN = Path(os.environ.get("MAINBUS_BIN") or subprocess.run(
    [str(REPO / "scripts/tools-bin.sh")], capture_output=True, text=True).stdout.strip() or "/nonexistent")
SOPS, AGE_KEYGEN = BIN / "sops", BIN / "age-keygen"
BLOCK = 524288


def up_imports():
    """Step 1: which playbooks up.yml imports, and on which provider."""
    plays = yaml.safe_load((REPO / "ansible/playbooks/up.yml").read_text())
    names = [p["ansible.builtin.import_playbook"] for p in plays]
    when = {p["ansible.builtin.import_playbook"]: p.get("when", "always") for p in plays}
    only = {"libvirt": ["10-vms.yml", "15-backup-store.yml"],
            "hcloud": ["10-hcloud-nodes.yml", "16-object-store.yml"],
            "aws": ["10-aws-nodes.yml", "16-aws-buckets.yml"]}
    check(names[:2] == ["preflight.yml", "00-hypervisor.yml"],
          f"up.yml: the preflight first, then the hypervisor's {names[:2]}")
    for provider, books in only.items():
        check(all(when.get(b) == f"mainbus_provider == '{provider}'" for b in books),
              f"up.yml: {books} run on {provider} only { {b: when.get(b) for b in books} }")
    provider_books = [b for bs in only.values() for b in bs]
    check([b for b in names if b not in provider_books and when[b] != "always"] == [],
          "up.yml: every other playbook runs on every provider")
    check(all(names.index(b) < names.index("20-nodes.yml") for b in provider_books),
          "up.yml: each provider's nodes and buckets before 20-nodes.yml, which all three share")
    check(names.index("10-aws-nodes.yml") < names.index("16-aws-buckets.yml") < names.index("40-flux.yml"),
          "up.yml on aws: the nodes, then the buckets, before Flux")


class Files(BaseHTTPRequestHandler):
    """The release's raw image on 127.0.0.1."""
    files = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = self.files.get(self.path)
        self.send_response(200 if body is not None else 404)
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        self.wfile.write(body or b"")


class UpLab(Lab):
    """D's lab (tests/aws_reserve/driver.py) with the environment the stub
    ssh needs, the release file of the copy, and every run's refused calls
    kept."""

    def __init__(self):
        super().__init__(prefix="mainbus-aws-up-test-")
        self.extra = {}
        self.environ = {"STUB_AWS_STATE": str(self.tmp / "aws.json"),
                        "STUB_SSH_LOG": str(self.tmp / "ssh/log.jsonl"), "STUB_SSH_DIR": str(self.tmp / "ssh")}
        (self.tmp / "ssh").mkdir()
        self.denied = []

    def play(self, playbook, kinds=(), extra=None, verbose=0, inventory=None, smoke=False):
        venv = Path(sys.executable).parent
        env = {"PATH": f"{venv}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ.get("HOME", str(self.tmp)),
               "MAINBUS_CODE_DIR": str(REPO), "MAINBUS_REPOS": "", "ANSIBLE_CONFIG": str(REPO / "ansible.cfg"),
               "ANSIBLE_NO_TARGET_SYSLOG": "True", "ANSIBLE_LOCALHOST_WARNING": "False",
               "ANSIBLE_FORCE_COLOR": "0", "ANSIBLE_NOCOLOR": "1", **DECOYS, **self.environ}
        if os.environ.get("MAINBUS_BIN"):
            env["MAINBUS_BIN"] = os.environ["MAINBUS_BIN"]
        for kind in kinds:
            env.update(keys.env(kind))
        variables = {"mainbus_aws_endpoint_override": self.url, "mainbus_aws_imds_endpoint": self.state["imds"],
                     **FAST, **self.extra, **(extra or {})}
        argv = [str(venv / "ansible-playbook"), "-i", str(REPO / "ansible/inventory"), "-i",
                str(inventory or self.inventory), str(REPO / "ansible/playbooks" / playbook),
                "-e", json.dumps(variables)] + (["-" + "v" * verbose] if verbose else [])
        self.call("/reset-log", {})
        t = time.monotonic()
        p = subprocess.run(argv, cwd=REPO, env=env, capture_output=True, text=True, timeout=900)
        out = p.stdout + p.stderr
        run = Run(p.returncode, out, self.log())
        leaked = [k for kind in keys.KEYS for k in keys.KEYS[kind] if k in out]
        check(not leaked, f"{playbook}: no key in its output{' with -vvv' if verbose else ''} ({len(leaked)} found)"
              f" [{time.monotonic() - t:.0f} s]")
        if not smoke:
            self.denied += [f"{playbook}: {e.get('kind')} {e.get('service')}:{e.get('action')}" for e in self.refused()]
        return run


def release_file(lab):
    """A copy of the release file whose node image is a tiny raw.xz served
    on 127.0.0.1: 8 blocks of 512 KiB, 3 of them not zeros."""
    doc = yaml.safe_load(newest_release.PATH.read_text())
    raw_name = doc["nodes"]["os"]["raw"]["image"]
    raw = bytearray(7 * BLOCK + 4096)
    raw[0:8] = b"LEAPMICR"
    raw[4 * BLOCK + 11] = 7
    raw[7 * BLOCK + 4095] = 9
    xz = lzma.compress(bytes(raw), preset=1)
    sha = hashlib.sha256(xz).hexdigest()
    Files.files = {"/" + raw_name: xz}
    server = ThreadingHTTPServer(("127.0.0.1", 0), Files)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    doc["nodes"]["os"]["raw"].update(url=f"http://127.0.0.1:{server.server_address[1]}/{raw_name}", sha256=sha)
    path = lab.tmp / "release.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    return str(path), sha, server


def typed_files(lab):
    """backup-store and logs-store, the IAM users' keys of the cluster,
    encrypted by the pinned sops to a throwaway age key of the
    environment, as mainbus secret-set leaves them. False without the
    pinned tools."""
    if not (SOPS.is_file() and AGE_KEYGEN.is_file()):
        return False
    age_key = lab.secrets / "age.key"
    subprocess.run([str(AGE_KEYGEN), "-o", str(age_key)], check=True, capture_output=True)
    recipient = subprocess.run([str(AGE_KEYGEN), "-y", str(age_key)], check=True, capture_output=True,
                               text=True).stdout.strip()
    for name, ns, file, kind in (("backup-store", "mainbus-backup", "backup/backup-store.sops.yaml", "backup_store"),
                                 ("logs-store", "mainbus-monitoring", "monitoring/logs-store.sops.yaml",
                                  "logs_store")):
        doc = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": ns},
               "stringData": {"access-key-id": keys.KEYS[kind][0], "secret-access-key": keys.KEYS[kind][1]}}
        out = lab.tmp / "clusters" / ENV / "secrets" / file
        out.parent.mkdir(parents=True, exist_ok=True)
        enc = subprocess.run([str(SOPS), "encrypt", "--age", recipient, "--encrypted-regex", "^(data|stringData)$",
                              "--input-type", "yaml", "--output-type", "yaml", "/dev/stdin"],
                             input=json.dumps(doc), check=True, capture_output=True, text=True)
        out.write_text(enc.stdout)
    return True


def tagged(lab):
    """What EC2 and CloudFormation hold for the environment: instances not
    terminated, volumes, network interfaces, Elastic IPs, AMIs, snapshots,
    stacks."""
    ec2 = lab.boto("ec2")
    f = [{"Name": "tag:mainbus/env", "Values": [ENV]}]
    out = {
        "instances": [i["InstanceId"] for r in ec2.describe_instances(Filters=f)["Reservations"]
                      for i in r["Instances"] if i["State"]["Name"] != "terminated"],
        "volumes": [v["VolumeId"] for v in ec2.describe_volumes(Filters=f)["Volumes"]],
        "interfaces": [n["NetworkInterfaceId"] for n in ec2.describe_network_interfaces(Filters=f)["NetworkInterfaces"]],
        "addresses": [a["AllocationId"] for a in ec2.describe_addresses(Filters=f)["Addresses"]],
        "images": [i["ImageId"] for i in ec2.describe_images(Owners=["self"], Filters=f)["Images"]],
        "snapshots": [s["SnapshotId"] for s in ec2.describe_snapshots(OwnerIds=["self"], Filters=f)["Snapshots"]],
        "stacks": [s["StackName"] for s in lab.boto("cloudformation").list_stacks()["StackSummaries"]
                   if s["StackStatus"] != "DELETE_COMPLETE"],
    }
    return {k: v for k, v in out.items() if v}


def set_vpn_endpoint(lab):
    """Step 5, as the operator does after mainbus reserve: vpn.endpoint is
    the VPN's Elastic IP from provider.yml on 51821."""
    doc = yaml.safe_load(lab.provider_file.read_text())
    vpn = doc["all"]["vars"]["mainbus_provider_addresses"]["vpn"]
    env_file = lab.inventory / "environment.yml"
    text = env_file.read_text()
    check("endpoint: 198.51.100.20:51821" in text, "the copy names the sample's VPN endpoint before reserve")
    env_file.write_text(text.replace("endpoint: 198.51.100.20:51821", f"endpoint: {vpn}:51821"))
    return vpn


def administrator_deploys_bootstrap(lab, template):
    """What the administrator's deploy of the bootstrap stack gives the nodes (in
    the CloudFormation console, never by MainBus): the role and instance
    profile mainbus-<env>-node, made here with boto3 as the template names
    them (the IAM users are the harness's fixed keys)."""
    name = f"mainbus-{ENV}-node"
    check(f"InstanceProfileName: {name}" in template or f'"InstanceProfileName": "{name}"' in template,
          f"the bootstrap template names the instance profile {name}")
    iam = lab.boto("iam", region="us-east-1")
    iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps({
        "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"},
                                                "Action": "sts:AssumeRole"}]}))
    iam.create_instance_profile(InstanceProfileName=name)
    iam.add_role_to_instance_profile(InstanceProfileName=name, RoleName=name)


def placement_group(lab, name):
    """moto keeps no placement groups (tests/aws_reserve/moto_cfn.py gives
    the stack's a name only): DescribePlacementGroups answers the stack's,
    as AWS would, test side (as tests/aws_nodes/seed.py does)."""
    item = (f"<item><groupName>{name}</groupName><groupId>pg-0a1b2c3d4e5f60001</groupId><strategy>spread"
            f"</strategy><state>available</state><tagSet><item><key>mainbus/env</key><value>{ENV}</value></item>"
            "</tagSet></item>")
    lab.override("ec2", "DescribePlacementGroups",
                 "<DescribePlacementGroupsResponse xmlns=\"http://ec2.amazonaws.com/doc/2016-11-15/\"><requestId>"
                 f"00000000-0000-4000-8000-000000000001</requestId><placementGroupSet>{item}</placementGroupSet>"
                 "</DescribePlacementGroupsResponse>")


def again(lab, label, playbook, kinds, extra=None):
    """Step 8: a step run again passes and writes nothing."""
    r = lab.play(playbook, kinds, extra)
    check(r.rc == 0 and r.writes == [], f"{label} again passes and writes nothing: {r.writes} {r if r.rc else ''}")
    return r


def main():
    up_imports()
    lab = UpLab()
    server = None
    try:
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"mainbus-{ENV}", "-f",
                        str(lab.secrets / "id_ed25519")], check=True)
        release, sha, server = release_file(lab)
        lab.extra = {"mainbus_release_file": release, "aws_nodes_ssh": str(REPO / "tests/aws_nodes/stub_ssh.py"),
                     "aws_nodes_ssh_retries": 1, "aws_nodes_ssh_delay": 0, "aws_nodes_wait_delay": 0,
                     "aws_nodes_wait_retries": 5}

        # 2. The bootstrap template, rendered with no key at all.
        r = lab.play("aws-bootstrap.yml", VERB["aws-bootstrap"], verbose=3)
        bootstrap = lab.env_dir / "aws/bootstrap.yaml"
        check(r.rc == 0 and r.log == [] and bootstrap.is_file(),
              f"aws-bootstrap writes environments/{ENV}/aws/bootstrap.yaml and calls nothing {r if r.rc else ''}")
        lint = subprocess.run([str(Path(sys.executable).parent / "cfn-lint"), "--regions", "eu-central-1", "--",
                               str(bootstrap)], capture_output=True, text=True)
        check(lint.returncode == 0, f"the bootstrap template passes cfn-lint {lint.stdout[-800:]}")
        administrator_deploys_bootstrap(lab, bootstrap.read_text() if bootstrap.is_file() else "")

        # 3. aws-smoke: every key's identity and least privilege, nothing created.
        lab.call("/enforce", {"on": True})
        r = lab.play("aws-smoke.yml", VERB["aws-smoke"], verbose=3, smoke=True)
        lab.call("/enforce", {"on": False})
        check(r.rc == 0 and r.writes == [] and "UNEXPECTED" not in r.out,
              f"aws-smoke proves the four keys and creates nothing: {r.writes} {r if r.rc else ''}")
        check(all(f"{k}: mainbus-{ENV}-{k.replace('_', '-')} in {keys.ACCOUNT};" in r.out for k in KINDS),
              "aws-smoke: one line per kind, each key its own IAM user's in the account")

        # 4. mainbus reserve, and 5. vpn.endpoint from what it wrote.
        r = lab.play("05-aws-reserve.yml", VERB["reserve"], verbose=3)
        check(r.rc == 0 and r.writes == ["CreateStack"] and lab.provider_file.is_file(),
              f"reserve creates the stack and writes provider.yml: {r.writes} {r if r.rc else ''}")
        vpn = set_vpn_endpoint(lab)
        out = lab.outputs()
        check(vpn == out["VpnAddress"], f"vpn.endpoint is the stack's VPN Elastic IP {vpn}")
        placement_group(lab, out["PlacementGroupName"])

        # 6. mainbus node-image.
        r = lab.play("07-aws-node-image.yml", VERB["node-image"], verbose=3)
        check(r.rc == 0 and r.writes[:1] == ["StartSnapshot"] and r.writes.count("PutSnapshotBlock") == 3
              and "RegisterImage" in r.writes,
              f"node-image uploads the non-zero blocks and registers the AMI: {r.writes} {r if r.rc else ''}")
        ec2 = lab.boto("ec2")
        images = ec2.describe_images(Owners=["self"], Filters=[{"Name": "tag:mainbus/env", "Values": [ENV]}])["Images"]
        check(len(images) == 1 and tags(images[0].get("Tags")).get("mainbus/sha256") == sha,
              f"one AMI of the environment, of the release's image {[i['ImageId'] for i in images]}")

        # 7. mainbus up's provider part: the preflight, the nodes, the buckets.
        typed = typed_files(lab)
        if not typed:
            print(f"skip the typed keys' identities: no pinned sops and age-keygen in {BIN} (mainbus tools)")
        preflight = {"preflight_checks": ["aws", "objectstore"], "aws_buckets_check_typed_reported": not typed}
        r = lab.play("preflight.yml", VERB["up"], preflight, verbose=3)
        check(r.rc == 0 and r.writes == [],
              f"the preflight's aws and objectstore groups pass with reads and DryRun only: {r.writes} "
              f"{r if r.rc else ''}")
        check(r.actions.count("RunInstances") == 3, "the preflight asks RunInstances in DryRun for each node")
        r = lab.play("10-aws-nodes.yml", VERB["up"], verbose=3)
        check(r.rc == 0 and r.writes.count("RunInstances") == 3
              and r.writes.count("StartSnapshot") == 3,
              f"the nodes: three seeds uploaded, three instances launched {r.writes} {r if r.rc else ''}")
        running = [i for res in ec2.describe_instances(Filters=[{"Name": "tag:mainbus/env", "Values": [ENV]}])
                   ["Reservations"] for i in res["Instances"] if i["State"]["Name"] == "running"]
        check(sorted(tags(i.get("Tags")).get("mainbus/node") for i in running) == NODES
              and not [i for i in running if "mainbus/first-boot" in tags(i.get("Tags"))],
              "an instance per node, running, its first boot done (no pending tag)")
        check(not [s for s in ec2.describe_snapshots(OwnerIds=["self"])["Snapshots"]
                   if tags(s.get("Tags")).get("mainbus/role") == "seed"],
              "the seeds' snapshots are deleted after the first boot")
        r = lab.play("16-aws-buckets.yml", VERB["up"], verbose=3)
        check(r.rc == 0 and r.writes.count("CreateBucket") == 2,
              f"the buckets: both created, each with its kind {r.writes} {r if r.rc else ''}")
        made = {e["bucket"]: e["kind"] for e in r.log if e.get("action") == "CreateBucket"}
        check(made == {BUCKETS[0]: "backup_write", BUCKETS[1]: "cluster_write"},
              f"the backup bucket with backup_write, the logs bucket with cluster_write {made}")

        # 8. Each step again: nothing written.
        again(lab, "reserve", "05-aws-reserve.yml", VERB["reserve"])
        again(lab, "node-image", "07-aws-node-image.yml", VERB["node-image"])
        again(lab, "the preflight", "preflight.yml", VERB["up"], preflight)
        again(lab, "the nodes", "10-aws-nodes.yml", VERB["up"])
        again(lab, "the buckets", "16-aws-buckets.yml", VERB["up"])

        # 9. drift, status, failover.
        r = lab.play("aws-drift.yml", VERB["drift"], verbose=3)
        check(r.rc == 0 and "no drift" in r.out and r.writes == [],
              f"drift reports none and reads only: {r.writes} {r if r.rc else ''}")
        r = lab.play("aws-status.yml", VERB["status"], verbose=3)
        check(r.rc == 0 and r.writes == [] and all(f"Node {n}: " in r.out and " running c6a.2xlarge" in r.out
                                                    for n in NODES),
              f"status shows each node running and reads only {r.writes} {r if r.rc else ''}")
        before = {a["AllocationId"]: a.get("NetworkInterfaceId") for a in ec2.describe_addresses()["Addresses"]}
        r = lab.play("aws-failover.yml", VERB["failover"], verbose=3)
        check(r.rc == 0 and r.writes == ["AssignPrivateIpAddresses", "AssociateAddress"],
              f"failover assigns the floating address, then associates the VPN's Elastic IP {r.writes} "
              f"{r if r.rc else ''}")
        r = lab.play("aws-failover.yml", VERB["failover"], {"mainbus_failover_to": "mainbus-node-3"})
        eip = [a for a in ec2.describe_addresses()["Addresses"] if a["AllocationId"] == out["VpnAllocationId"]][0]
        check(r.rc == 0 and eip.get("NetworkInterfaceId") == out["MainbusNode3NetworkInterfaceId"]
              and eip.get("PrivateIpAddress") == "10.0.1.10",
              f"failover to mainbus-node-3: the VPN's Elastic IP on its interface, on 10.0.1.10 {r if r.rc else ''}")
        after = {a["AllocationId"]: a.get("NetworkInterfaceId") for a in ec2.describe_addresses()["Addresses"]}
        check({k: v for k, v in before.items() if k != out["VpnAllocationId"]}
              == {k: v for k, v in after.items() if k != out["VpnAllocationId"]},
              "the nodes' own Elastic IPs stay where they were")
        r = lab.play("aws-status.yml", VERB["status"])
        check("associated to mainbus-node-3 (10.0.1.10)" in r.out, "status names the holder")

        # 10. mainbus down, then mainbus purge.
        lab.override("ec2", "DescribePlacementGroups", None)
        r = lab.play("aws-down.yml", VERB["down"], {"mainbus_down_confirmed": True}, verbose=3)
        left = tagged(lab)
        check(r.rc == 0 and "TerminateInstances" in r.writes and "instances" not in left
              and len(left.get("addresses", [])) == 5 and left.get("stacks") == [f"mainbus-{ENV}"],
              f"down terminates the instances and keeps the stack and the five Elastic IPs {left} {r if r.rc else ''}")
        again(lab, "down", "aws-down.yml", VERB["down"], {"mainbus_down_confirmed": True})
        r = lab.play("aws-down.yml", VERB["down"], {"mainbus_down_confirmed": True, "mainbus_purge": True},
                     verbose=3)
        left = tagged(lab)
        check(r.rc == 0 and left == {} and not lab.provider_file.exists(),
              f"purge leaves nothing tagged for the environment and removes provider.yml: {left} {r if r.rc else ''}")
        check(not [e for e in r.log if e.get("service") == "s3"], "down and purge call no S3 API")
        again(lab, "purge", "aws-down.yml", VERB["down"], {"mainbus_down_confirmed": True, "mainbus_purge": True})

        check(lab.denied == [], f"every call of every run is one its kind's policy allows {lab.denied}")
        buckets = [b["Name"] for b in lab.boto("s3", "backup_write", "eu-west-1").list_buckets()["Buckets"]]
        check(set(BUCKETS) <= set(buckets), f"both buckets are kept: MainBus never deletes a bucket {buckets}")
    finally:
        if server:
            server.shutdown()
        lab.close()


if __name__ == "__main__":
    main()
    finish("aws_up")
