"""The workstation's preparation for every libvirt environment, offline.
Part of mainbus test.

scripts/libvirt-network-hook.sh, the libvirt network hook
scripts/prepare-workstation.sh installs, is run here with the XML libvirt
hands it on stdin and a fake resolvectl on PATH:

- a network MainBus defined (its metadata) that starts: its domain is sent
  to the gateway's dnsmasq, on its bridge, whatever the network's name;
- the network `mainbus` without the metadata (local's, defined before it):
  the same, as the hook did before;
- another network, or another operation: nothing.

prepare-workstation.sh --bridges, which lists what its ufw rules allow,
reads each libvirt environment's bridge and alerts port: on the samples'
environments (examples/environments: the libvirt sample's virbr-mbsample
and 9095) and on a throwaway directory with two libvirt environments and
an hcloud one.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "scripts/libvirt-network-hook.sh"
PREPARE = ROOT / "scripts/prepare-workstation.sh"
NS = "https://hardstaq.com/ns/mainbus/1"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def network(name, bridge, gateway, domain, env=None):
    """A network's XML as libvirt hands it to a hook: the metadata through
    libxml2, in double quotes, the rest in single quotes."""
    meta = (f'  <metadata>\n    <mainbus:network xmlns:mainbus="{NS}">\n'
            f"      <mainbus:environment>{env}</mainbus:environment>\n"
            f"    </mainbus:network>\n  </metadata>\n") if env else ""
    return (f"<hookData>\n<network>\n  <name>{name}</name>\n{meta}"
            f"  <forward mode='nat'/>\n  <bridge name='{bridge}' stp='on' delay='0'/>\n"
            f"  <domain name='{domain}' localOnly='yes'/>\n"
            f"  <dns>\n    <host ip='10.1.2.10'>\n      <hostname>api.{domain}</hostname>\n    </host>\n  </dns>\n"
            f"  <ip address='{gateway}' netmask='255.255.255.0'>\n"
            f"    <dhcp><host mac='52:54:00:00:00:01' name='n1' ip='10.1.2.11'/></dhcp>\n  </ip>\n"
            f"</network>\n</hookData>\n")


def hook(name, op, xml):
    with tempfile.TemporaryDirectory() as d:
        fake = Path(d)
        (fake / "resolvectl").write_text('#!/bin/sh\necho "$*" >> "$FAKE/calls"\n')
        (fake / "resolvectl").chmod(0o755)
        env = dict(os.environ, FAKE=str(fake), PATH=f"{fake}:{os.environ['PATH']}")
        r = subprocess.run([str(HOOK), name, op, "begin", "-"], input=xml, capture_output=True, text=True, env=env)
        calls = (fake / "calls").read_text().splitlines() if (fake / "calls").exists() else []
        return r.returncode, calls


rc, calls = hook("lab2", "started", network("lab2", "virbr-lab2", "10.78.0.1", "lab2.example.test", "lab2"))
check(rc == 0 and calls == ["dns virbr-lab2 10.78.0.1", "domain virbr-lab2 ~lab2.example.test"],
      f"a MainBus network that starts gets its domain routed to its dnsmasq on its bridge {calls}")
rc, calls = hook("mainbus", "started", network("mainbus", "virbr-mainbus", "10.77.0.1", "local.mainbus.test"))
check(rc == 0 and calls == ["dns virbr-mainbus 10.77.0.1", "domain virbr-mainbus ~local.mainbus.test"],
      f"local's network defined before the metadata is served as before {calls}")
rc, calls = hook("default", "started", network("default", "virbr0", "192.168.122.1", "default.test"))
check(rc == 0 and calls == [], f"another libvirt network is left alone {calls}")
for op in ("start", "stopped", "port-created"):
    rc, calls = hook("lab2", op, network("lab2", "virbr-lab2", "10.78.0.1", "lab2.example.test", "lab2"))
    check(rc == 0 and calls == [], f"the {op} operation does nothing {calls}")
check("virsh" not in HOOK.read_text().split("hooks documentation")[-1],
      "the hook never runs virsh (a hook calling back into libvirtd hangs it)")
_text = PREPARE.read_text()
check("virbr-mainbus" not in _text.split("set -euo pipefail")[-1]
      and "local.mainbus.test" not in _text and "10.77.0.1" not in _text
      and "libvirt-network-hook.sh\" /etc/libvirt/hooks/network.d/mainbus-dns" in _text,
      "prepare-workstation.sh names no environment's bridge, domain or address, and installs the hook file")


def bridges(*args):
    r = subprocess.run([str(PREPARE), "--bridges", *args], capture_output=True, text=True)
    return r.returncode, r.stdout.splitlines()


rc, out = bridges(str(ROOT / "examples/environments"))
check(rc == 0 and out == ["virbr-mbsample 9095"], f"--bridges lists the libvirt sample's bridge and alerts port {out}")

LIBVIRT = """---
# A libvirt environment.
all:
  vars:
    mainbus_env:
      domain: {name}.example.test
      # bridge: virbr-commented
      alerting:
        webhook:
          url: http://10.1.2.1:{port}/alertmanager
          port: {port}
      text: >-
        A long value
        port: 1
      libvirt:
        uri: qemu:///system
        network:
          name: {name}
          bridge: "virbr-{name}"   # its own
        macs:
          - not: a bridge
  children:
    mainbus_nodes:
      hosts:
        {name}-node-1:
          ansible_host: 10.1.2.11
"""
HCLOUD = """all:
  vars:
    mainbus_env:
      domain: h.example.test
      alerting:
        webhook:
          port: 9095
      hcloud:
        location: hel1
"""
with tempfile.TemporaryDirectory() as d:
    envs = Path(d)
    for name, text in (("lab2", LIBVIRT.format(name="lab2", port=9096)),
                       ("lab3", LIBVIRT.format(name="lab3", port=9095).replace("      alerting:\n        webhook:\n"
                                                                              "          url: http://10.1.2.1:9095/"
                                                                              "alertmanager\n          port: 9095\n",
                                                                              "")),
                       ("cloud", HCLOUD)):
        (envs / name / "inventory").mkdir(parents=True)
        (envs / name / "inventory/environment.yml").write_text(text)
    rc, out = bridges(str(envs))
    check(rc == 0 and out == ["virbr-lab2 9096", "virbr-lab3 -"],
          f"--bridges reads each libvirt environment's bridge and alerts port, none for hcloud {out}")

if failures:
    print(f"\n{len(failures)} check(s) failed")
    sys.exit(1)
print("\nworkstation: all checks passed")
