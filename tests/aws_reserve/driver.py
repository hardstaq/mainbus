"""What every suite of the aws provider plays shares (tests/aws_reserve,
tests/aws_image, tests/aws_teardown, tests/aws_ops): a lab of its own.

Lab() makes a temporary data root with a copy of
examples/environments/aws-sample named asample (its buckets renamed by the
naming rule, mainbusasample and mainbusasamplelogs), starts the local AWS
(tests/aws_stub, with moto's CloudFormation and EC2 patched by moto_cfn.py)
as a process, and runs playbooks as bin/mainbus does: ansible-playbook with
the shared inventory and the environment's, the keys of the kinds the verb
gets as MAINBUS_AWS_<KIND>_*, and nothing else of the operator's shell but
decoys (AWS_ENDPOINT_URL, AWS_ACCESS_KEY_ID, AWS_PROFILE) that must never
be used. Every run is checked for the keys in its output; every logged call
can be checked against the kind's policy (policies.yml through
tests/aws_stub/policy.py).

Test side only: boto3 seeds AWS as mainbus up would have (instances, AMIs)
with the fixed fake keys of tests/aws_stub/keys.py.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/aws_stub"))
import keys  # noqa: E402

ENV = "asample"
ACCOUNT = keys.ACCOUNT
REGION = "eu-central-1"
SAMPLE = REPO / "examples/environments/aws-sample/inventory"
NODES = ["mainbus-node-1", "mainbus-node-2", "mainbus-node-3"]
NODE_IPS = {"mainbus-node-1": "10.0.1.11", "mainbus-node-2": "10.0.1.12", "mainbus-node-3": "10.0.1.13"}
READ_PREFIXES = ("Describe", "Get", "List", "Head", "Lookup", "Detect")
DECOYS = {
    "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
    "AWS_ACCESS_KEY_ID": "AKIADECOYDECOYDECOY0",
    "AWS_SECRET_ACCESS_KEY": "decoy/decoy/decoy/decoy/decoy/decoy/0000",
    "AWS_PROFILE": "decoy",
    "AWS_DEFAULT_REGION": "us-east-1",
}
# Short waits: the harness answers at once.
FAST = {"aws_reserve_poll_delay": 0, "aws_reserve_poll_retries": 3, "aws_image_poll_delay": 0,
        "aws_image_poll_retries": 3, "aws_teardown_poll_delay": 0, "aws_teardown_poll_retries": 3,
        "aws_ops_poll_delay": 0, "aws_ops_poll_retries": 3}

FAILED = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        FAILED.append(what)
    return ok


def finish(name):
    if FAILED:
        print(f"{name}: {len(FAILED)} failed:", *FAILED, sep="\n  ")
        sys.exit(1)
    print(f"{name}: all passed")


def is_write(entry):
    action = entry.get("action") or ""
    return not (action.startswith(READ_PREFIXES) or action == "GetCallerIdentity" or entry.get("dry_run"))


class Run:
    def __init__(self, rc, out, log):
        self.rc, self.out, self.log = rc, out, log
        self.writes = [e["action"] for e in log if is_write(e)]
        self.actions = [e["action"] for e in log]

    def __repr__(self):
        return f"rc {self.rc}, writes {self.writes}\n{self.out[-3000:]}"


class Lab:
    def __init__(self, provider=False, prefix="mainbus-aws-test-"):
        self.tmp = Path(tempfile.mkdtemp(prefix=prefix))
        self.env_dir = self.tmp / "environments" / ENV
        self.inventory = self.env_dir / "inventory"
        shutil.copytree(SAMPLE, self.inventory)
        env_file = self.inventory / "environment.yml"
        env_file.write_text(env_file.read_text().replace("mainbusawssample", "mainbusasample"))
        if not provider:
            (self.inventory / "provider.yml").unlink()
        self.provider_file = self.inventory / "provider.yml"
        self.secrets = self.env_dir / ".secrets"
        self.secrets.mkdir(mode=0o700)
        state = self.tmp / "aws.json"
        self.proc = subprocess.Popen(
            [sys.executable, str(REPO / "tests/aws_reserve/moto_cfn.py"), str(state)],
            env={**os.environ, "STUB_ENV": ENV, "STUB_ACCOUNT": ACCOUNT, "STUB_LIFETIME": "900"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(300):
            if state.exists():
                break
            time.sleep(0.1)
        self.state = json.loads(state.read_text())
        self.url = self.state["url"]

    # >>> the harness's control API >>>
    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.state["control"] + path, data=data, method="GET" if data is None else "POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")

    def log(self):
        return self.call("/log")

    def refused(self):
        return self.call("/refused")

    def override(self, service, action, body, status=200, times=None):
        self.call("/override", {"service": service, "action": action, "status": status, "body": body,
                                "times": times})

    def fail(self, service, action, code, status=400, times=1):
        self.call("/fail", {"service": service, "action": action, "status": status, "code": code, "times": times})
    # <<< control <<<

    def boto(self, service, kind="cluster_write", region=REGION):
        import boto3
        key_id, secret = keys.KEYS[kind]
        return boto3.client(service, region_name=region, endpoint_url=self.url, aws_access_key_id=key_id,
                            aws_secret_access_key=secret)

    def play(self, playbook, kinds=(), extra=None, verbose=0, inventory=None):
        """ansible-playbook <playbook> as bin/mainbus runs it, with the keys
        of kinds only; a Run of its rc, its output and the calls it made."""
        venv = Path(sys.executable).parent
        env = {
            "PATH": f"{venv}:/usr/bin:/bin",
            "HOME": os.environ.get("HOME", str(self.tmp)),
            "MAINBUS_CODE_DIR": str(REPO),
            "MAINBUS_REPOS": "",
            "ANSIBLE_CONFIG": str(REPO / "ansible.cfg"),
            "ANSIBLE_NO_TARGET_SYSLOG": "True",
            "ANSIBLE_LOCALHOST_WARNING": "False",
            "ANSIBLE_FORCE_COLOR": "0",
            "ANSIBLE_NOCOLOR": "1",
            **DECOYS,
        }
        for kind in kinds:
            env.update(keys.env(kind))
        variables = {"mainbus_aws_endpoint_override": self.url, "mainbus_aws_imds_endpoint": self.state["imds"],
                     **FAST, **(extra or {})}
        argv = [str(venv / "ansible-playbook"), "-i", str(REPO / "ansible/inventory"), "-i",
                str(inventory or self.inventory), str(REPO / "ansible/playbooks" / playbook),
                "-e", json.dumps(variables)] + (["-" + "v" * verbose] if verbose else [])
        self.call("/reset-log", {})
        p = subprocess.run(argv, cwd=REPO, env=env, capture_output=True, text=True, timeout=600)
        out = p.stdout + p.stderr
        run = Run(p.returncode, out, self.log())
        leaked = [k for kind in keys.KEYS for k in keys.KEYS[kind] if k in out]
        check(not leaked, f"{playbook}: no key in its output ({len(leaked)} found)")
        return run

    def outputs(self):
        cf = self.boto("cloudformation")
        stack = cf.describe_stacks(StackName=f"mainbus-{ENV}")["Stacks"][0]
        return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}

    def close(self):
        try:
            self.call("/quit", {})
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        shutil.rmtree(self.tmp, ignore_errors=True)


def tags(items, key="Key", value="Value"):
    return {t[key]: t[value] for t in items or []}


def seed_ami(lab, name="seed", env=ENV, os_tag="openSUSE-Leap-Micro.x86_64-6.2-Base-Build12.9",
             sha256="0" * 64, disk="1"):
    """An AMI and its snapshot tagged as mainbus node-image would make them
    (boto3, test side)."""
    ec2 = lab.boto("ec2")
    vol = ec2.create_volume(AvailabilityZone="eu-central-1b", Size=1)
    snap = ec2.create_snapshot(VolumeId=vol["VolumeId"])["SnapshotId"]
    ec2.delete_volume(VolumeId=vol["VolumeId"])
    t = [{"Key": "mainbus/env", "Value": env}, {"Key": "mainbus/os", "Value": os_tag},
         {"Key": "mainbus/arch", "Value": "x86_64"}, {"Key": "mainbus/sha256", "Value": sha256},
         {"Key": "mainbus/disk-size", "Value": disk}, {"Key": "mainbus/role", "Value": "image"}]
    ec2.create_tags(Resources=[snap], Tags=t)
    image = ec2.register_image(
        Name=f"mainbus-{env}-{name}", Architecture="x86_64", VirtualizationType="hvm", EnaSupport=True,
        RootDeviceName="/dev/xvda",
        BlockDeviceMappings=[{"DeviceName": "/dev/xvda", "Ebs": {"SnapshotId": snap, "VolumeType": "gp3"}}],
        TagSpecifications=[{"ResourceType": "image", "Tags": t}])["ImageId"]
    return image, snap


def seed_instances(lab, nodes=NODES, image=None, env=ENV):
    """One instance per node on its network interface (the stack's), as
    mainbus up would make it: protected from API termination, a data volume
    deleted with it, tagged. {node: instance id}."""
    ec2 = lab.boto("ec2")
    out = lab.outputs()
    if image is None:
        image, _ = seed_ami(lab)
    ids = {}
    for node in nodes:
        lid = "".join(p[:1].upper() + p[1:] for p in node.split("-"))
        t = [{"Key": "mainbus/env", "Value": env}, {"Key": "mainbus/node", "Value": node},
             {"Key": "Name", "Value": f"{env}-{node}"}]
        r = ec2.run_instances(
            ImageId=image, MinCount=1, MaxCount=1, InstanceType="c6a.2xlarge", DisableApiTermination=True,
            NetworkInterfaces=[{"DeviceIndex": 0, "NetworkInterfaceId": out[f"{lid}NetworkInterfaceId"]}],
            BlockDeviceMappings=[{"DeviceName": "/dev/sdf", "Ebs": {"VolumeSize": 1, "VolumeType": "gp3",
                                                                    "DeleteOnTermination": True}}],
            TagSpecifications=[{"ResourceType": "instance", "Tags": t},
                               {"ResourceType": "volume", "Tags": t + [{"Key": "mainbus/role", "Value": "data"}]}])
        ids[node] = r["Instances"][0]["InstanceId"]
    return ids


def instances(lab, env=ENV):
    ec2 = lab.boto("ec2")
    found = {}
    for r in ec2.describe_instances(Filters=[{"Name": "tag:mainbus/env", "Values": [env]}])["Reservations"]:
        for i in r["Instances"]:
            found[i["InstanceId"]] = i["State"]["Name"]
    return found
