#!/usr/bin/env python3
"""A stub ssh for tests/aws_nodes: answers as the instance at the address
would, from what the tests' local AWS (tests/aws_stub) says of it. Never
connects anywhere; standard library only (it asks the harness with
ansible/library/mainbus_aws.py's signer and the cluster_read key, which
the role itself never uses, so its calls are told apart in the log).

    stub_ssh.py [options] root@<ip> <command>

No running instance whose Elastic IP is the address: the connection is
refused (exit 255), and so it is for an address in STUB_SSH_NODE_DOWN (its
sshd not up yet). An instance launched without a seed at /dev/sdh refuses
the key (exit 255), as an image booted without its first boot would:
Combustion found no config drive. One launched with it answers as the
node's own system, Combustion's marker for "cat /etc/mainbus-firstboot",
and takes the format script on standard input for "bash -s": each
format_volume line must name a volume attached to that instance by its
NVMe by-id path, at /dev/sdf (ext4 longhorn) or /dev/sdg (xfs
rke2-images); a volume without a filesystem gets one (a line in
STUB_SSH_DIR/mkfs.log), one with the same is kept, one listed in
STUB_SSH_FOREIGN (another filesystem; an address there: that node's data volume) is
refused. Each instance has its
own host key, recorded in the UserKnownHostsFile ssh is given the way
StrictHostKeyChecking=accept-new does. Every call is logged to
STUB_SSH_LOG as a JSON line (the address, the known_hosts file, the
command, the standard input).
"""

import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ansible/library"))
sys.path.insert(0, str(ROOT / "tests/aws_stub"))
import keys  # noqa: E402
import mainbus_aws  # noqa: E402

MARKER = "cat /etc/mainbus-firstboot"
FORMAT = re.compile(r"^format_volume '([^']+)' (\S+) (\S+)$", re.M)
DEVICES = {"/dev/sdf": ("ext4", "longhorn"), "/dev/sdg": ("xfs", "rke2-images")}


def instances():
    state = json.loads(Path(os.environ["STUB_AWS_STATE"]).read_text())
    client = mainbus_aws.Client(mainbus_aws.Credentials("cluster_read", keys.env("cluster_read")), "eu-central-1",
                                state["url"], retries=0)
    out = mainbus_aws.Call(client, "ec2", "DescribeInstances", {}).run()
    found = []
    for r in out["result"].get("reservationSet") or []:
        found += r.get("instancesSet") or []
    return found


def host_key(name):
    kind = b"ssh-ed25519"
    raw = hashlib.sha256(name.encode()).digest()
    blob = len(kind).to_bytes(4, "big") + kind + len(raw).to_bytes(4, "big") + raw
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


def accept_new(path, host, key):
    if not path:
        return False
    file = Path(path)
    lines = file.read_text().splitlines() if file.exists() else []
    known = [ln.split(None, 1)[1] for ln in lines if ln.split(None, 1)[:1] == [host]]
    if known:
        return key in known
    with file.open("a") as f:
        f.write(f"{host} {key}\n")
    return True


def main():
    args = sys.argv[1:]
    known_hosts, dest, i = None, None, 0
    while i < len(args):
        a = args[i]
        if a in ("-F", "-i", "-o", "-l", "-p"):
            if a == "-o" and args[i + 1].startswith("UserKnownHostsFile="):
                known_hosts = args[i + 1].split("=", 1)[1]
            i += 2
            continue
        dest = a
        break
    command = " ".join(args[i + 1:])
    host = dest.split("@", 1)[-1] if dest else ""
    stdin = sys.stdin.read() if command == "bash -s" else ""
    ssh_dir = Path(os.environ["STUB_SSH_DIR"])
    with open(os.environ["STUB_SSH_LOG"], "a") as log:
        log.write(json.dumps({"host": host, "known_hosts": known_hosts, "command": command, "stdin": stdin}) + "\n")

    running = [i for i in instances() if (i.get("instanceState") or {}).get("name") == "running"
               and i.get("ipAddress") == host]
    if not running or host in os.environ.get("STUB_SSH_NODE_DOWN", "").split():
        print(f"ssh: connect to host {host} port 22: Connection refused", file=sys.stderr)
        return 255
    inst = running[0]
    iid = inst["instanceId"]
    volumes = {b["deviceName"]: b["ebs"]["volumeId"] for b in inst.get("blockDeviceMapping") or []}
    # Whether it booted with its seed: fixed when the instance is first seen
    # (the run detaches the seed later; Combustion ran in that first boot).
    boot = ssh_dir / f"boot-{iid}.json"
    if not boot.exists():
        boot.write_text(json.dumps({"seeded": "/dev/sdh" in volumes}))
    if not json.loads(boot.read_text())["seeded"]:
        print(f"root@{host}: Permission denied (publickey).", file=sys.stderr)
        return 255
    if not accept_new(known_hosts, host, host_key(iid)):
        print(f"Host key verification failed for {host}.", file=sys.stderr)
        return 255
    if command == MARKER:
        print("mainbus v0.2.0 combustion done")
        return 0
    if command == "bash -s":
        fs_file = ssh_dir / "filesystems.json"
        filesystems = json.loads(fs_file.read_text()) if fs_file.exists() else {}
        foreign = os.environ.get("STUB_SSH_FOREIGN", "").split()
        lines = FORMAT.findall(stdin)
        if not lines or "blkid -p" not in stdin:
            print("stub ssh: no format_volume line, or no blkid -p probe, in the script", file=sys.stderr)
            return 2
        for path, fs, label in lines:
            device = next((d for d, v in volumes.items() if mainbus_aws_path(v) == path), None)
            if device not in DEVICES or DEVICES[device] != (fs, label):
                print(f"no volume at {path}: is it attached to {inst.get('instanceId')}?", file=sys.stderr)
                return 1
            if path in foreign or (device == "/dev/sdf" and host in foreign):
                print(f"{path} holds btrfs labelled data, not {fs} labelled {label}: nothing was formatted.",
                      file=sys.stderr)
                return 1
            if filesystems.get(path) == [fs, label]:
                print(f"kept {path} {fs} {label}")
                continue
            filesystems[path] = [fs, label]
            with (ssh_dir / "mkfs.log").open("a") as f:
                f.write(f"{iid} {fs} {label} {path}\n")
            print(f"formatted {path} {fs} {label}")
        fs_file.write_text(json.dumps(filesystems))
        return 0
    print(f"stub ssh: no answer for {command!r}", file=sys.stderr)
    return 127


def mainbus_aws_path(volume_id):
    return "/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_" + volume_id.replace("-", "")


if __name__ == "__main__":
    sys.exit(main())
