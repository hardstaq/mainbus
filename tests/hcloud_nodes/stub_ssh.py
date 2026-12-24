#!/usr/bin/env python3
"""A stub ssh for tests/hcloud_nodes: answers as the server at the address
would, from what the stub Hetzner API (tests/hcloud_stub/serve.py) says of
it. Never connects anywhere.

    stub_ssh.py [options] root@<ip> <command>

A server that is not running refuses the connection (exit 255), and so does
one running its own system whose address is in STUB_SSH_NODE_DOWN (its sshd
not up yet). One whose last boot was into the rescue system
answers as the rescue system: "rescue" to the role's question, and takes the
seed script on standard input for "bash -s" (saved as seed-<server id>.sh
in STUB_SSH_DIR). One whose last boot was from its disk answers as the node
only if a seed was written for it, as Combustion would take it: "node", and
its first-boot marker; without a seed it refuses the key, as an image booted
without its first boot would. After a rebuild (a boot the stub marks
"rebuilt", the disk written again) the disk is new: it answers as the node
only if a seed was written in the rescue system between the old system's
last boot and the rebuild, and with a host key of its own. Each system has
its own host key, recorded
in the UserKnownHostsFile ssh is given the way StrictHostKeyChecking=
accept-new does: added when the address has none, refused when it has
another. Every call is logged to STUB_SSH_LOG as a JSON line (the address,
the known_hosts file, the command, the standard input).
"""

import base64
import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path

PROBE = "if test -e /etc/mainbus-firstboot; then echo node; else echo rescue; fi"
MARKER = "cat /etc/mainbus-firstboot"


def control(path):
    with urllib.request.urlopen(os.environ["STUB_CONTROL"] + path, timeout=10) as r:
        return json.load(r)


def host_key(name):
    """A well-formed ssh-ed25519 public key, distinct per name."""
    kind = b"ssh-ed25519"
    raw = hashlib.sha256(name.encode()).digest()
    blob = len(kind).to_bytes(4, "big") + kind + len(raw).to_bytes(4, "big") + raw
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


def accept_new(path, host, key):
    """StrictHostKeyChecking=accept-new: True when host's key is key or new."""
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
    with open(os.environ["STUB_SSH_LOG"], "a") as log:
        log.write(json.dumps({"host": host, "known_hosts": known_hosts, "command": command, "stdin": stdin}) + "\n")

    servers = [s for s in control("/objects")["servers"] if (s["public_net"]["ipv4"] or {}).get("ip") == host]
    if not servers or servers[0]["status"] != "running":
        print(f"ssh: connect to host {host} port 22: Connection refused", file=sys.stderr)
        return 255
    server = servers[0]
    entries = [b for b in control("/boots")["boots"] if b["server"] == server["id"]]
    boots = [b["into"] for b in entries]
    ssh_dir = Path(os.environ["STUB_SSH_DIR"])
    seeded = ssh_dir / f"seed-{server['id']}.sh"
    # The boot each seed was written in (its index in boots), one per line.
    seed_boots = ssh_dir / f"seed-{server['id']}.boots"
    written = [int(n) for n in seed_boots.read_text().split()] if seed_boots.exists() else []
    rebuilds = [i for i, b in enumerate(entries) if b.get("rebuilt")]
    into = boots[-1] if boots else "disk"
    if into == "disk" and host in os.environ.get("STUB_SSH_NODE_DOWN", "").split():
        print(f"ssh: connect to host {host} port 22: Connection refused", file=sys.stderr)
        return 255
    if rebuilds:
        # The disk the last rebuild wrote: its Combustion took a seed written
        # after the old system last booted and before that rebuild.
        last = rebuilds[-1]
        before = max([i for i in range(last) if boots[i] == "disk"], default=-1)
        has_seed = any(before < n < last for n in written)
    else:
        has_seed = seeded.exists()
    if into == "disk" and not has_seed:
        print(f"root@{host}: Permission denied (publickey).", file=sys.stderr)
        return 255
    disk = f"node-{server['id']}" + (f"-r{len(rebuilds)}" if rebuilds else "")
    system = f"{into}-{server['id']}-{len(boots)}" if into == "rescue" else disk
    if not accept_new(known_hosts, host, host_key(system)):
        print(f"Host key verification failed for {host}.", file=sys.stderr)
        return 255
    if command == PROBE:
        print("rescue" if into == "rescue" else "node")
        return 0
    if into == "rescue" and command == "bash -s":
        if os.environ.get("STUB_SEED_FAIL"):
            print("mkfs.ext4: Device or resource busy", file=sys.stderr)
            return 1
        seeded.write_text(stdin)
        with seed_boots.open("a") as f:
            f.write(f"{len(boots) - 1}\n")
        print(f"mainbus seed written for {server['name']}")
        return 0
    if into == "disk" and command == MARKER:
        print("mainbus v0.1.0 combustion done")
        return 0
    print(f"stub ssh: no answer for {command!r} on the {into} system", file=sys.stderr)
    return 127


if __name__ == "__main__":
    sys.exit(main())
