"""Checks the output of tests/render/render.yml.

Fails loudly on: unparseable XML or YAML, a Combustion script that is not
valid bash or does not survive being embedded in the domain XML, missing
MainBus metadata (which teardown relies on), an RKE2 config whose join
logic is wrong, a Secret in clear under clusters/ or platform/, a
generated-secrets declaration the generator would reject, an authentik
blueprint that reads a variable the worker does not have or does not match
its client's configuration, an API server authentication configuration, authentik
client, RBAC binding or cluster UI that drift apart, an environment value (address, network, domain)
written anywhere but the environment's environment.yml, a Flux variable
the ConfigMap mainbus-environment does not provide, a workload without CPU
and memory requests, or a CRD policy on a chart without a crds/ directory.
"""

import argparse
import base64
import copy
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.parse
import xml.etree.ElementTree as ET
from ipaddress import ip_address, ip_network
from pathlib import Path

import yaml

from flux_build import KUBECTL, cluster_files, flux_kustomizations, flux_kustomize, layout_files, platform_doc

ROOT = Path(__file__).parents[2]
# Flux's substitution, shared by every tool that substitutes (ADR-0044).
sys.path.insert(0, str((ROOT / "scripts/flux_subst.py").parent))
import flux_subst  # noqa: E402

# Sizing per environment (ADR-0044): the registry, the section's ConfigMap
# keys and the rules, shared with the preflight.
_sz_spec = importlib.util.spec_from_file_location("mainbus_sizing", ROOT / "ansible/filter_plugins/mainbus_sizing.py")
SIZING = importlib.util.module_from_spec(_sz_spec)
_sz_spec.loader.exec_module(SIZING)
# The CI runners' cap and quota (platform/ci-runners), from environment.yml and the
# effective sizing.
_ci_spec = importlib.util.spec_from_file_location("mainbus_ci", ROOT / "ansible/filter_plugins/mainbus_ci.py")
CI = importlib.util.module_from_spec(_ci_spec)
_ci_spec.loader.exec_module(CI)
# Report-only until every request and memory limit of platform/ is a sizing
# variable and platform/sizing.md and platform/sizing-defaults.yml are generated
# (the sizing change's integration, ADR-0044): then True, and a literal left
# behind or a stale generated doc fails mainbus test.
SIZING_ENFORCE = True
# What a run reads (tests/README.md, "The samples"). The code is always this
# checkout, ROOT. The environments come from a data root, laid out as an
# environment repository (ADR-0040: .sops.yaml, environments/<env>/,
# clusters/<env>/): by default the code's samples, examples/, which mainbus
# test renders into tests/render/out. Every environments/ and clusters/ path
# below goes through DATA_ROOT, never through ROOT.
#   --data-root DIR  another data root: an environment repository, in this
#                    checkout or anywhere else (scripts/mainbus_check.py).
#   --out DIR        where render.yml wrote that data root's environments:
#                    one libvirt environment at DIR itself, each hcloud or
#                    aws one at DIR/<env> (mainbus test: the hcloud sample
#                    at DIR/hcloud-sample, the aws sample at
#                    DIR/aws-sample). Without a libvirt render (a data root
#                    of cloud environments only) the checks that read it
#                    are skipped and said so; an hcloud or aws environment
#                    without a render (no provider.yml yet) gets the
#                    checks of its files only.
#   --env-only       only the checks of the environments: those of the code
#                    alone (docs, pins, registers, the CLI, CI, the
#                    samples themselves) are skipped, said so, and count for
#                    nothing. The code's own mainbus test runs them.
_cli = argparse.ArgumentParser(description="Checks the rendered templates, the environments and the repository.")
_cli.add_argument("--data-root", help="the environments' data root (default: examples/)")
_cli.add_argument("--out", help="render.yml's output (default: tests/render/out)")
_cli.add_argument("--env-only", action="store_true", help="skip the checks of the code alone")
ARGS = _cli.parse_args()


def _under_root(arg):
    """arg as a path, relative to ROOT where it is inside it (so that
    relative_to(ROOT) keeps working and messages name repository paths)."""
    q = Path(arg).resolve()
    try:
        return ROOT / q.relative_to(ROOT.resolve())
    except ValueError:
        return q


DATA_ROOT = _under_root(ARGS.data_root) if ARGS.data_root else ROOT / "examples"
OUT = _under_root(ARGS.out) if ARGS.out else Path(__file__).parent / "out"
ENV_ONLY = ARGS.env_only
# The renders (render.yml's output): one libvirt environment's at OUT itself
# (mainbus test's libvirt sample), and each hcloud or aws environment's at
# OUT/<env>. A data root without a libvirt environment (an environment
# repository of Hetzner Cloud or AWS environments only, mainbus check) has
# no libvirt render:
# the checks that read it are skipped, said so, and count for nothing.
LV = (OUT / "mainbus-environment.yaml").is_file()


def shown(p):
    """A path as the messages name it: relative to this checkout where it is
    in it, else to the directory holding the data root or the render (an
    environment repository elsewhere, mainbus check's temporary render:
    mainbus-env-<name>/clusters/<name>/...), else as it is."""
    p = Path(p)
    for base in (ROOT, DATA_ROOT.parent, OUT.parent):
        try:
            return p.relative_to(base)
        except ValueError:
            pass
    return p


# The samples are checked as mainbus test's fixture (what each must be) only
# where they are the data root.
SAMPLES = DATA_ROOT.resolve() == (ROOT / "examples").resolve()
LIBVIRT_SAMPLE, HCLOUD_SAMPLE, AWS_SAMPLE = "libvirt-sample", "hcloud-sample", "aws-sample"
NS = "https://hardstaq.com/ns/mainbus/1"
failures = []
skipped = []
# True between code_wide(True) and code_wide(False): checks of the code
# alone, skipped with --env-only.
_code_wide = False


def code_wide(on):
    global _code_wide
    _code_wide = on


def check(cond, msg):
    if ENV_ONLY and _code_wide:
        skipped.append(msg)
        print("skip " + msg)
        return
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def tree(top):
    """A top directory as Flux and the tools see it: clusters/ in the data
    root, everything else (platform/, ansible/, scripts/, docs/...) in the
    code."""
    return DATA_ROOT / top if top in ("clusters", "environments") else ROOT / top


def _flux_view():
    """The Flux Kustomizations each environment runs, one directory per
    environment, as the checks below read them (tests/README.md, "The
    samples"). The Kustomization platform of clusters/<env>/platform.yaml
    (ADR-0040) applies one of the code's layouts/, so the layout's files
    (its path, its components appended) are copied to OUT/flux/<env>/ with
    a kustomization.yaml listing them, with the same substitution (the
    platform Kustomization substitutes from the ConfigMap). An environment
    without platform.yaml is refused below; its clusters/<env>/*.yaml are
    read as they are. Their secrets/ stay in the data root, where
    flux_path finds them; checks of what is on disk there (the SOPS rules,
    the Secrets in clear, the generated secrets) read the data root's
    clusters/ itself."""
    real = DATA_ROOT / "clusters"
    envs = sorted(p.name for p in real.iterdir() if p.is_dir()) if real.is_dir() else []
    if not any(platform_doc(DATA_ROOT, e) is not None for e in envs):
        return real
    view = OUT / "flux"
    shutil.rmtree(view, ignore_errors=True)
    for env in envs:
        files = cluster_files(DATA_ROOT, env)
        (view / env).mkdir(parents=True)
        names = [f.name for f in files]
        if len(set(names)) != len(names):
            sys.exit(f"{env}: its layout has two files of one name ({sorted(names)}); validate.py reads them by name")
        for f in files:
            shutil.copyfile(f, view / env / f.name)
        if platform_doc(DATA_ROOT, env) is not None:
            (view / env / "kustomization.yaml").write_text(yaml.safe_dump(
                {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization", "resources": names},
                sort_keys=False))
    return view


# What Flux applies per environment (above): read every Flux Kustomization
# of an environment from FLUX / <env>, never from the data root's clusters/.
FLUX = _flux_view()


def flux_path(doc, base=None):
    """A Flux Kustomization's spec.path on disk, resolved in its sourceRef:
    the GitRepository mainbus is the code (ROOT); flux-system is the
    environment's repository (the data root). A path outside clusters/ is
    the code's whatever the source (tests/render/test_layouts.py refuses a
    layout Kustomization that reads it from flux-system)."""
    spec = doc.get("spec") or {}
    path = str(spec.get("path", "")).removeprefix("./")
    source = (spec.get("sourceRef") or {}).get("name", "flux-system")
    if source == "mainbus" or not path.startswith("clusters/"):
        return ROOT / path
    return (base or DATA_ROOT) / path


# authentik blueprints use their own YAML tags (!Find, !Env, !KeyOf, ...).
class TaggedLoader(yaml.SafeLoader):
    pass


# A tagged node becomes ("!<Tag>", value).
TaggedLoader.add_multi_constructor("!", lambda loader, suffix, node: ("!" + suffix, (
    loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
    else loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode)
    else loader.construct_mapping(node, deep=True))))


if LV:
    for name in ("network.xml", "pool.xml", "domain.xml"):
        try:
            ET.parse(OUT / name)
            check(True, f"{name} is well-formed XML")
        except ET.ParseError as e:
            check(False, f"{name} is well-formed XML ({e})")

    network = ET.parse(OUT / "network.xml").getroot()
    api = network.find("dns/host")
    check(api is not None and api.get("ip") and api.findtext("hostname", "").startswith("api."),
          "network resolves the API name to the VIP")
    # libvirt keys a DNS host by its address: a second <host> with the same ip
    # is refused ("there is already at least one DNS HOST record with a
    # matching field", seen with net-update), so names that share
    # an address go in one <host>.
    dns_ips = [h.get("ip") for h in network.findall("dns/host")]
    check(len(dns_ips) == len(set(dns_ips)),
          f"network has one DNS <host> per address, names grouped under it {dns_ips}")
DNSMASQ = "http://libvirt.org/schemas/network/dnsmasq/1.0"
if LV:
    dnsmasq = [o.get("value") for o in network.findall(f"{{{DNSMASQ}}}options/{{{DNSMASQ}}}option")]
    # Two wildcards: the domain to the ingress, and int.<domain> to
    # traefik-vpn (checked with the platform names below).
    net_wildcards = {v.split("/")[1]: v.split("/")[2] for v in dnsmasq
                     if v.startswith("address=/") and v.count("/") == 2}
    _net_domain = network.find("domain").get("name")
    check(len(net_wildcards) == len([v for v in dnsmasq if v.startswith("address=")]) == 2
          and set(net_wildcards) == {_net_domain, f"int.{_net_domain}"},
          f"network has two wildcard address=, the domain and int.<domain> {sorted(net_wildcards)}")
    ingress_ip = net_wildcards.get(_net_domain, "")
    # libvirt adds this range to the running definition; written out, the
    # persistent one has it too and the two compare equal when nothing changed
    # (libvirt_network tasks/pending.yml).
    nat_port = network.find("forward/nat/port")
    check(nat_port is not None and (nat_port.get("start"), nat_port.get("end")) == ("1024", "65535"),
          "network spells out libvirt's NAT port range 1024-65535")
    # Without an existing network there is no uuid or mac to keep: libvirt makes them.
    check(network.find("uuid") is None and network.find("mac") is None,
          "network renders no uuid or mac of its own")

    domain = ET.parse(OUT / "domain.xml").getroot()
    # Whose network it is: libvirt_network and env_teardown act only on one
    # whose metadata names the environment (the nodes' own), and the
    # workstation's DNS hook serves every network that carries it
    # (scripts/libvirt-network-hook.sh).
    _net_env = network.findtext(f"metadata/{{{NS}}}network/{{{NS}}}environment")
    check(_net_env is not None and _net_env == domain.findtext(f"metadata/{{{NS}}}node/{{{NS}}}environment"),
          f"network carries MainBus metadata naming its environment, the nodes' ({_net_env})")
    entry = domain.find("sysinfo/entry")
    script = (OUT / "combustion.sh").read_text()
    wrapper = (OUT / "combustion-fwcfg.sh").read_text()
    check(entry is not None and entry.get("name") == "opt/org.opensuse.combustion/script",
          "domain carries the Combustion script in fw_cfg")
    check(entry is not None and entry.text == wrapper,
          "embedded fw_cfg text is byte-identical to the rendered wrapper")
# libvirt 12.7 passes inline fw_cfg text to QEMU as
# -fw_cfg name=...,string=<text>, XML-escaped and with commas unescaped: a
# comma makes QEMU refuse to start the VM ("Invalid parameter"), and
# " ' & < > reach the guest as &quot; &apos; &amp; &lt; &gt;.
FWCFG_FORBIDDEN = set(",\"'&<>")
if LV:
    for e in domain.findall("sysinfo[@type='fwcfg']/entry"):
        bad = sorted(FWCFG_FORBIDDEN & set(e.text or ""))
        check(e.get("file") is not None or not bad,
              f"fw_cfg string entry {e.get('name')} has none of , \" ' & < > (found: {''.join(bad) or 'none'})")
    b64 = re.search(r"echo ([A-Za-z0-9+/=]+) \| base64 -d", wrapper)
    check(b64 is not None and base64.b64decode(b64.group(1)).decode() == script,
          "wrapper's base64 payload decodes to the rendered Combustion script")
    check(wrapper.splitlines()[1].startswith("# combustion:")
          and "network" in wrapper.splitlines()[1] and "network" in script.splitlines()[1],
          "wrapper keeps the Combustion network flag of the script")
    wbash = subprocess.run(["bash", "-n", str(OUT / "combustion-fwcfg.sh")], capture_output=True, text=True)
    check(wbash.returncode == 0, f"fw_cfg wrapper is valid bash {wbash.stderr.strip()}")
    check(domain.find(f"metadata/{{{NS}}}node/{{{NS}}}environment") is not None,
          "domain carries MainBus metadata (teardown depends on it)")
    check(domain.find("cpu").get("mode") == "host-passthrough",
          "CPU is host-passthrough (needed for KubeVirt)")
    # node_recovery
    # (https://docs.hardstaq.com/mainbus/maintenance.html#a-node-cut-off-from-the-network):
    # one watchdog, the q35 chipset's, which resets the VM when systemd stops
    # feeding it.
    _wd = domain.findall("devices/watchdog")
    check(domain.find("os/type").get("machine") == "q35"
          and [(w.get("model"), w.get("action")) for w in _wd] == [("itco", "reset")],
          f"the node domain has one watchdog, q35's itco, that resets the VM "
          f"({[(w.get('model'), w.get('action')) for w in _wd]})")
    # The backup store VM (ADR-0031): the same fw_cfg rules, valid bash, a data
    # disk named by its serial, and metadata the node selection never matches
    # (env_teardown matches mainbus_vm_namespace and <mainbus:environment>;
    # stop and start power the store apart,
    # https://docs.hardstaq.com/mainbus/backups.html#the-store).
    acc_domain_text = (OUT / "backup-store-domain.xml").read_text()
    acc_domain = ET.fromstring(acc_domain_text)
    acc_wrapper = (OUT / "backup-store-combustion-fwcfg.sh").read_text()
    acc_entry = acc_domain.find("sysinfo[@type='fwcfg']/entry")
    check(acc_entry is not None and acc_entry.text == acc_wrapper
          and not FWCFG_FORBIDDEN & set(acc_wrapper),
          "the backup store VM carries its first-boot wrapper in fw_cfg, free of the characters QEMU mangles")
    for _f in ("backup-store-combustion.sh", "backup-store-combustion-fwcfg.sh"):
        _r = subprocess.run(["bash", "-n", str(OUT / _f)], capture_output=True, text=True)
        check(_r.returncode == 0, f"{_f} is valid bash {_r.stderr.strip()}")
    check(NS not in acc_domain_text and "<mainbus:environment>" not in acc_domain_text
          and acc_domain.find("metadata/{https://hardstaq.com/ns/mainbus-backup-store/1}store") is not None,
          "the backup store VM has its own metadata: mainbus down and purge never select it, nor stop and start as a node")
    _acc_disks = acc_domain.findall("devices/disk[@device='disk']")
    check([d.findtext("serial") for d in _acc_disks][1:] == ["backup-store-data"]
          and len({d.find("source").get("pool") for d in _acc_disks}) == 1
          and all(d.find("source").get("pool").endswith("-backup-store") for d in _acc_disks)
          and not {d.find("source").get("pool") for d in _acc_disks}
          & {d.find("source").get("pool") for d in domain.findall("devices/disk[@device='disk']")},
          "the backup store VM's disks are in its own pool (<pool>-backup-store), the data disk named by its serial")
# Every node has a root, a Longhorn data and a container images disk, each a
# volume <node>-<kind>.qcow2 of mainbus_node_volume_kinds (which teardown and
# rebuild delete). The images disk carries the serial node_base finds it by,
# within the 20 bytes virtio-blk keeps.
_gv = yaml.safe_load((Path(__file__).parents[2] / "ansible/inventory/group_vars/all.yml").read_text())
if LV:
    _node = domain.find("name").text
    _disks = domain.findall("devices/disk[@device='disk']")
    _vols = [d.find("source").get("volume") for d in _disks]
    check(_vols == [f"{_node}-{k}.qcow2" for k in _gv["mainbus_node_volume_kinds"]]
          and _gv["mainbus_node_volume_kinds"] == ["root", "data", "images"],
          f"domain has the root, data and images disks, named by mainbus_node_volume_kinds ({_vols})")
    _serials = {d.find("source").get("volume"): (d.findtext("serial") or "") for d in _disks}
_serial = _gv["mainbus_node_images_disk_serial"]
if LV:
    check(_serials.get(f"{_node}-images.qcow2") == _serial and len(_serial.encode()) <= 20
          and re.fullmatch(r"[A-Za-z0-9_-]+", _serial) is not None,
          f"images disk has serial {_serial!r} (20 bytes at most, safe in a by-id name)")
_nb_defaults = yaml.safe_load((Path(__file__).parents[2] / "ansible/roles/node_base/defaults/main.yml").read_text())
check(_nb_defaults["node_base_images_disk"] == "{{ mainbus_node_images_disk }}"
      and _nb_defaults["node_base_data_disk"] == "{{ mainbus_node_data_disk }}"
      and "('/dev/disk/by-id/virtio-' ~ mainbus_node_images_disk_serial) if mainbus_provider == 'libvirt'"
          in _gv["mainbus_node_images_disk"]
      and "else '/dev/disk/by-label/rke2-images'" in _gv["mainbus_node_images_disk"]
      and "'/dev/vdb' if mainbus_provider == 'libvirt' else '/dev/disk/by-label/longhorn'" in _gv["mainbus_node_data_disk"]
      and _nb_defaults["node_base_images_label"] == "rke2-images"
      and _nb_defaults["node_base_rke2_images_dir"] == "/var/lib/rancher/rke2/agent/containerd"
      and len(_nb_defaults["node_base_images_label"]) <= 12,
      "node_base finds the images disk by its serial on libvirt and by its label on hcloud (the data disk /dev/vdb or"
      " by label longhorn) and mounts it at RKE2's containerd directory (XFS label <= 12)")
_lv_node = yaml.safe_load((Path(__file__).parents[2] / "ansible/roles/libvirt_vm/tasks/node.yml").read_text())
_lv_vols = next((t for t in _lv_node if t.get("ansible.builtin.include_tasks") == "volume.yml"), {})
check([v["name"].split("}}-")[-1] for v in _lv_vols.get("loop", [])]
      == [f"{k}.qcow2" for k in _gv["mainbus_node_volume_kinds"]]
      and all(not v["backing"] for v in _lv_vols.get("loop", [])[1:])
      and "not in libvirt_vm_existing.list_vms" in str(_lv_vols.get("when")),
      "libvirt_vm creates the volumes of mainbus_node_volume_kinds, only for a new domain; only root has a backing image")
for _f in ("ansible/roles/env_teardown/tasks/main.yml", "ansible/roles/node_rebuild/tasks/libvirt.yml"):
    check("mainbus_node_volume_kinds" in (Path(__file__).parents[2] / _f).read_text(),
          f"{_f} deletes every volume of mainbus_node_volume_kinds")

if LV:
    bash = subprocess.run(["bash", "-n", str(OUT / "combustion.sh")], capture_output=True, text=True)
    check(bash.returncode == 0, f"Combustion script is valid bash {bash.stderr.strip()}")
    check(script.splitlines()[1].startswith("# combustion:"), "Combustion header on line 2")
    # ADR-0014: off in the first snapshot, before the node ever boots, so every
    # later snapshot inherits it
    # (https://docs.hardstaq.com/mainbus/maintenance.html#unattended-updates).
    check(re.search(r"^systemctl disable transactional-update\.timer\b", script, re.M) is not None,
          "Combustion disables transactional-update.timer")
    check(re.search(r"^systemctl disable rebootmgr\.service\b", script, re.M) is not None,
          "Combustion disables rebootmgr.service")
    check("REBOOT_METHOD=none" in script and "/etc/transactional-update.conf" in script,
          "Combustion sets REBOOT_METHOD=none in /etc/transactional-update.conf")

    configs = sorted(OUT.glob("rke2-config-*.yaml"))
    check(len(configs) == 2, "two RKE2 configs rendered")
    first, joiner = (yaml.safe_load(p.read_text()) for p in configs)
    check("server" not in first, "first server initialises the cluster (no server:)")
    check(joiner.get("server", "").endswith(":9345"), "joining server points at the first one on 9345")
    check(first["cni"] == ["multus", "canal"], "CNI is Multus plus Canal (ADR-0013)")
    check(first.get("selinux") is True, "SELinux enabled")
    check(first.get("ingress-controller") == ["traefik"], "ingress controller set explicitly to Traefik")
    # Monitoring (ADR-0012) scrapes these; RKE2 binds them to localhost by default.
    check(first.get("etcd-expose-metrics") is True
          and "bind-address=0.0.0.0" in first.get("kube-scheduler-arg", [])
          and "bind-address=0.0.0.0" in first.get("kube-controller-manager-arg", [])
          and f"metrics-bind-address={first['node-ip']}:10249" in first.get("kube-proxy-arg", []),
          "control-plane metrics exposed for monitoring")

    # The network gives the nodes its domain as DHCP search domain, and the
    # wildcard answers every name under it. Pods inherit the node's search list
    # with ndots:5, so github.com would resolve as github.com.<domain>, to the
    # ingress. Pods must get a resolv.conf without the node's search domains.
    if ingress_ip and network.find("domain") is not None:
        resolv = OUT / "rke2-resolv.conf"
        lines = [ln.split() for ln in resolv.read_text().splitlines()
                 if ln.strip() and not ln.startswith("#")] if resolv.exists() else []
        check(first.get("resolv-conf") == "/etc/rancher/rke2/resolv.conf" and resolv.exists(),
              "pods get their own resolv.conf (the network's wildcard covers the nodes' search domain)")
        check(bool(lines) and all(ln[0] == "nameserver" for ln in lines),
              "pods' resolv.conf has nameservers and no search or domain line")

# >>> Non-root block devices (platform/vms/README.md) >>>
# Kubernetes gives raw block devices no fsGroup: CDI's importer and KubeVirt
# (uid 107) need containerd's device_ownership_from_security_context, which
# RKE2 v1.36.5 sets from its nonroot-devices flag.
RKE2_ROLE = Path(__file__).parents[2] / "ansible/roles/rke2_server"
if LV:
    nonroot = yaml.safe_load((OUT / "rke2-nonroot-devices.yaml").read_text())
    check(nonroot == {"nonroot-devices": True},
          "RKE2 drop-in sets nonroot-devices: true and nothing else")
    check(not (set(nonroot) & set(first)) and {**first, **nonroot}.get("nonroot-devices") is True,
          "merged over config.yaml, the drop-in adds nonroot-devices without overriding a key")


def _hr_values_early(path):
    return next(d for d in yaml.safe_load_all((ROOT / path).read_text())
                if isinstance(d, dict) and d.get("kind") == "HelmRelease")["spec"]["values"]


rke2_vars = yaml.safe_load((RKE2_ROLE / "vars/main.yml").read_text())
check(re.fullmatch(r"\{\{ rke2_server_dropin_dir \}\}/[^/]+\.yaml", rke2_vars["rke2_server_nonroot_devices_dropin"])
      is not None and rke2_vars["rke2_server_dropin_dir"] == "/etc/rancher/rke2/config.yaml.d",
      "drop-in is a .yaml file in /etc/rancher/rke2/config.yaml.d, where RKE2 reads it")
rke2_main = (RKE2_ROLE / "tasks/main.yml").read_text()
check(0 <= rke2_main.find("src: nonroot-devices.yaml.j2") < rke2_main.find("- name: Install RKE2\n"),
      "drop-in is written before RKE2 is installed, so a new server starts with it")
check("device_ownership_from_security_context" in rke2_vars["rke2_server_nonroot_devices_running"]
      and "rke2_server_nonroot_devices_running" in rke2_main and "include_tasks: restart.yml" in rke2_main,
      "a running server is restarted when its containerd lacks device_ownership_from_security_context")
rke2_restart = (RKE2_ROLE / "tasks/restart.yml").read_text()
health = [m.start() for m in re.finditer(r"tasks_from: health\b", rke2_restart)]
restart = rke2_restart.find("state: restarted")
check(len(health) == 2 and health[0] < restart < health[1],
      "RKE2 restart checks the cluster's health before and after")
# A handler restarts each server at the end of its serial batch with no
# health check, and the next server starts at once: back to back restarts,
# etcd quorum at risk. Every restart goes through tasks/restart.yml, once per
# run, after a changed config.yaml or resolv.conf too.
check(not (RKE2_ROLE / "handlers").exists()
      and not any("notify:" in p.read_text() for p in (RKE2_ROLE / "tasks").glob("*.yml")),
      "rke2_server has no handlers and notifies none")
rke2_main_tasks = yaml.safe_load(rke2_main)
rke2_restarts = [t for t in rke2_main_tasks if t.get("ansible.builtin.include_tasks") == "restart.yml"]
rke2_registered = {t.get("ansible.builtin.template", {}).get("src"): t.get("register") for t in rke2_main_tasks}
rke2_restart_when = str(rke2_restarts[0].get("when")) if len(rke2_restarts) == 1 else ""
check(len(rke2_restarts) == 1 and "state: restarted" not in rke2_main
      and all(rke2_registered.get(s) and f"{rke2_registered[s]} is changed" in rke2_restart_when
              for s in ("config.yaml.j2", "resolv.conf.j2"))
      and "rke2_server_rpm.rc == 0" in rke2_restart_when,
      "a changed config.yaml or resolv.conf restarts a server that was installed before this run through restart.yml")
# Every file these two roles write is read by RKE2, the kubelet or the API
# server: a change restarts RKE2 (config.yaml, resolv.conf, the drop-ins),
# recreates kube-vip, or reloads the API server's authentication. The release
# in a header would change all of them on every release bump.
restart_templates = sorted(p for r in (RKE2_ROLE, RKE2_ROLE.parent / "cluster_access")
                           for p in (r / "templates").glob("*.j2"))
with_release = [p.name for p in restart_templates if "mainbus_release" in p.read_text()]
check(len(restart_templates) >= 6 and not with_release,
      "no RKE2 or cluster access template names the release, so a release bump restarts nothing"
      + (f" ({', '.join(with_release)})" if with_release else ""))
check(all(p.read_text().startswith("# Managed by MainBus. Changes here are overwritten.\n") for p in restart_templates),
      "every RKE2 and cluster access template starts with the plain Managed by MainBus header")
# A key containerd renamed must stop the run, not read as "off" (a restart of
# every server on every run) or as "on" (render.yml, last play).
if LV:
    verdicts = json.loads((OUT / "rke2-nonroot-devices-verdicts.json").read_text())
    check(verdicts == {"on": True, "off": False, "renamed": "error"},
          f"the containerd option is read as on, off, and an error when its key is missing ({verdicts})")
rke2_play = yaml.safe_load((Path(__file__).parents[2] / "ansible/playbooks/30-rke2.yml").read_text())[0]
check(rke2_play.get("serial") == 1 and rke2_play.get("any_errors_fatal") is True
      and rke2_play.get("max_fail_percentage") == 0,
      "RKE2 servers run one at a time and fail fast")
# A containerd config template (config.toml.tmpl, config-v3.toml.tmpl) would
# replace RKE2's generated config: it must keep the base template, and must
# not declare the CRI runtime table again (the base declares it, and TOML
# rejects a table declared twice, so containerd would not start).
toml_templates = [p for p in (Path(__file__).parents[2] / "ansible").rglob("*") if ".toml.tmpl" in p.name]
for p in toml_templates:
    text = p.read_text()
    check(text.lstrip().startswith('{{ template "base" . }}')
          and "[plugins.'io.containerd.cri.v1.runtime']\n" not in text,
          f"{p.name} keeps RKE2's base template and does not redeclare the CRI runtime table")
# <<< Non-root block devices <<<

if LV:
    pod = yaml.safe_load((OUT / "kube-vip.yaml").read_text())
    env = {e["name"]: e.get("value") for e in pod["spec"]["containers"][0]["env"]}
    check(env.get("cp_enable") == "true" and env.get("vip_arp") == "true", "kube-vip control plane in ARP mode")
    check(env.get("svc_enable") == "true", "kube-vip also serves Services of type LoadBalancer")
    check(pod["spec"]["volumes"][0]["hostPath"]["path"] == "/etc/rancher/rke2/rke2.yaml",
          "kube-vip uses RKE2's admin kubeconfig")

    # One Secret per Git source (ADR-0040): flux-system and mainbus-code, the
    # GitRepository mainbus's secretRef.
    sync_secrets = {d["metadata"]["name"]: d for d in yaml.safe_load_all((OUT / "flux-sync-secret.yaml").read_text()) if d}
    check(sorted(sync_secrets) == ["flux-system", "mainbus-code"],
          f"one Flux sync secret per Git source: flux-system and mainbus-code ({sorted(sync_secrets)})")
    for _sname, _sdoc in sorted(sync_secrets.items()):
        secret = _sdoc["stringData"]
        check(secret["identity"].startswith("-----BEGIN OPENSSH PRIVATE KEY-----")  # gitleaks:allow
              and secret["identity"].rstrip().endswith("-----END OPENSSH PRIVATE KEY-----"),
              f"Flux secret {_sname} carries the whole private key")
        check(all(line.startswith("github.com ") for line in secret["known_hosts"].splitlines()),
              f"Flux secret {_sname} pins GitHub host keys")
    check(len({d["stringData"]["identity"] for d in sync_secrets.values()}) == len(sync_secrets),
          "each Git source has its own deploy key")

    fi = yaml.safe_load((OUT / "flux-instance.yaml").read_text())
    spec = fi["spec"]
    check(fi["metadata"] == {**fi["metadata"], "name": "flux", "namespace": "flux-system"},
          "FluxInstance is flux/flux-system, as the operator requires")
    # Required fields as declared by the CRD of the pinned operator (v0.65.0).
    check({"registry", "version"} <= spec["distribution"].keys(), "FluxInstance distribution has registry and version")
    check({"kind", "path", "ref", "url"} <= spec["sync"].keys(), "FluxInstance sync has kind, path, ref, url")
    check(not spec["distribution"]["version"].startswith("v"), "Flux version is bare semver")

# >>> Environments (https://docs.hardstaq.com/mainbus/environments.html) >>>
# An environment is environments/<env>/inventory/environment.yml (its one
# configuration file, mainbus_env under all.vars) plus clusters/<env>/. Flux
# gets its values from the ConfigMap flux-system/mainbus-environment, which
# the flux role renders from it; the sync Kustomization and every component
# Kustomization substitute from that ConfigMap.


def env_file(env):
    return yaml.safe_load((DATA_ROOT / "environments" / env / "inventory/environment.yml").read_text())


# An environment without a release runs no MainBus yet
# (https://docs.hardstaq.com/mainbus/environments.html#an-environment-without-a-release). It has no clusters/<env>, and the
# platform checks below skip it. ENVS and ENV_DIRS are the environments
# that run the platform.
ALL_ENVS = sorted(p.name for p in (DATA_ROOT / "environments").iterdir() if p.is_dir())
ENVS = [e for e in ALL_ENVS if (env_file(e)["all"]["vars"]["mainbus_env"] or {}).get("release")]
ENV_DIRS = [DATA_ROOT / "environments" / e for e in ENVS]
# The generated secrets of an environment
# (https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets), as
# Ansible resolves mainbus_generated_secrets for its hypervisor: the code's
# one copy in the shared inventory, unless the environment's own inventory
# (named second) sets the variable too, in group_vars/hypervisor/, and so
# replaces it whole.
SHARED_GENERATED = ROOT / "ansible/inventory/group_vars/hypervisor/generated_secrets.yml"


def own_generated(env):
    """The files of env's own inventory that set mainbus_generated_secrets."""
    return [f for f in sorted((DATA_ROOT / "environments" / env / "inventory/group_vars").rglob("*.yml"))
            if "mainbus_generated_secrets" in (yaml.safe_load(f.read_text()) or {})]


def generated_source(env):
    """The file env's mainbus_generated_secrets comes from."""
    own = own_generated(env)
    return own[-1] if own else SHARED_GENERATED


def generated_secrets(env):
    """mainbus_generated_secrets of env, as a run of mainbus secrets-init sees it."""
    return list((yaml.safe_load(generated_source(env).read_text()) or {}).get("mainbus_generated_secrets") or [])

check(ENVS == sorted(p.name for p in (DATA_ROOT / "clusters").iterdir() if p.is_dir()),
      f"every environment with a release has a clusters/<env> directory and the other way round ({ENVS})")
for _env in sorted(set(ALL_ENVS) - set(ENVS)):
    _e = env_file(_env)["all"]["vars"]["mainbus_env"]
    check(("hcloud" in _e or "aws" in _e) and not (DATA_ROOT / "environments" / _env / "inventory/group_vars").exists(),
          f"{_env}: without a release it is a provider-only environment (an hcloud or aws section, no group_vars)")


def vm_component(env):
    """Whether env runs the VM component (platform/vms: KubeVirt and CDI):
    its environment.yml has a virtualization section, as
    mainbus_vm_component in ansible/inventory/group_vars/all.yml says. Only
    then does Flux get virtualization_infra_replicas. Its clusters/ must
    agree (checked below): platform.yaml selects layouts/components/vms."""
    return "virtualization" in (env_file(env)["all"]["vars"]["mainbus_env"] or {})


def lists_vms(env):
    """Whether env's clusters/ selects the VM component: platform.yaml's
    components name ../components/vms."""
    doc = platform_doc(DATA_ROOT, env)
    return doc is not None and "../components/vms" in ((doc.get("spec") or {}).get("components") or [])


for _env in ENVS:
    check(lists_vms(_env) == vm_component(_env),
          f"{_env}: clusters/{_env} selects the VM component exactly where environment.yml has a virtualization"
          f" section ({'selected' if lists_vms(_env) else 'not selected'})")


# The provider (ADR-0038, ADR-0046; group_vars mainbus_provider): libvirt,
# hcloud or aws, from which section environment.yml has, exactly one. An
# hcloud or aws environment's public addresses are in provider.yml (mainbus
# reserve writes it; the samples' are hand written in its shape): the load
# balancer's address and the VPN's (the Floating IP; the Elastic IP on
# aws), and each node's ansible_host.
PROVIDERS = ("libvirt", "hcloud", "aws")
CLOUDS = ("hcloud", "aws")


def provider_of(env):
    e = env_file(env)["all"]["vars"]["mainbus_env"] or {}
    found = [p for p in PROVIDERS if p in e]
    return found[0] if len(found) == 1 else ""


def provider_file(env):
    f = DATA_ROOT / "environments" / env / "inventory/provider.yml"
    return yaml.safe_load(f.read_text()) if f.is_file() else {}


def addresses_of(env):
    """group_vars' mainbus_addresses: what Flux gets as <name>_ip. On aws
    the VPN's is the floating private address its Elastic IP is associated
    to (aws.network.vpn_private_ip, what kube-proxy matches), not the
    Elastic IP."""
    e = env_file(env)["all"]["vars"]["mainbus_env"]
    if provider_of(env) == "libvirt":
        return dict(e["loadbalancer"]["addresses"])
    pa = ((provider_file(env).get("all") or {}).get("vars") or {}).get("mainbus_provider_addresses") or {}
    if provider_of(env) == "aws":
        return {"ingress": pa.get("loadbalancer"), "vpn": str(e["aws"]["network"]["vpn_private_ip"])}
    return {"ingress": pa.get("loadbalancer"), "vpn": pa.get("vpn")}


def api_endpoint_of(env):
    """group_vars' mainbus_api_endpoint: where the API answers outside the
    cluster, the VIP on libvirt, the load balancer's address on hcloud and
    aws (provider.yml)."""
    e = env_file(env)["all"]["vars"]["mainbus_env"]
    if provider_of(env) == "libvirt":
        return str(e["api_vip"])
    pa = ((provider_file(env).get("all") or {}).get("vars") or {}).get("mainbus_provider_addresses") or {}
    return str(pa.get("loadbalancer"))


def nodes_of(env):
    """Each node's hostvars from environment.yml and provider.yml together."""
    nodes = {}
    for data in (env_file(env), provider_file(env)):
        hosts = (((data.get("all") or {}).get("children") or {}).get("mainbus_nodes") or {}).get("hosts") or {}
        for h, v in hosts.items():
            nodes.setdefault(h, {}).update(v or {})
    return nodes


HCLOUD_ENVS = [e for e in ENVS if provider_of(e) == "hcloud"]
AWS_ENVS = [e for e in ENVS if provider_of(e) == "aws"]
# The environments behind a provider's load balancer, with no LoadBalancer
# Service (hcloud and aws).
CLOUD_ENVS = HCLOUD_ENVS + AWS_ENVS
# The hcloud and aws environments render.yml rendered, each at OUT/<env>
# (mainbus test: the hcloud and the aws sample; mainbus check: each it
# renders).
HCLOUD_RENDERED = [e for e in HCLOUD_ENVS if (OUT / e / "mainbus-environment.yaml").is_file()]
AWS_RENDERED = [e for e in AWS_ENVS if (OUT / e / "mainbus-environment.yaml").is_file()]
check(all(provider_of(e) for e in ENVS),
      f"every environment has exactly one provider section, libvirt, hcloud or aws "
      f"({ {e: provider_of(e) for e in ENVS} })")
# The samples are the three mainbus test renders, one per provider; any other
# environment of a data root gets the static checks below as well.
if SAMPLES:
    check(LIBVIRT_SAMPLE in ENVS and provider_of(LIBVIRT_SAMPLE) == "libvirt"
          and HCLOUD_SAMPLE in HCLOUD_ENVS and AWS_SAMPLE in AWS_ENVS,
          f"examples/ has the libvirt, the hcloud and the aws sample, the three mainbus test renders ({ENVS})")


# The shared inventory's plain values (no Jinja), for the few the tests need.
GROUP_VARS_ALL = yaml.safe_load((ROOT / "ansible/inventory/group_vars/all.yml").read_text())
# The platform's hostnames under <domain>, fixed by design
# (https://docs.hardstaq.com/mainbus/naming.html#hostnames): component
# key to name. Each reaches Flux as <key>_host.
HOSTNAMES = GROUP_VARS_ALL.get("mainbus_hostnames") or {}
# Every one a web name behind an Ingress: Git goes over HTTPS only, with no
# SSH name (ADR-0038).
WEB_HOSTNAMES = HOSTNAMES
# ADR-0026: what each exposure value makes the Ingress's entrypoints.
EXPOSURE_ENTRYPOINTS = {"vpn": "vpn", "public": "websecure,vpn"}

# >>> Cluster networks (ADR-0026) >>>
# Each environment's service, pod and VPN peer networks, computed here as
# group_vars derives them (mainbus_network_defaults when a key is absent),
# and the pinned ClusterIPs at their offsets in the service CIDR
# (mainbus_service_ip_offsets), so no test pins an address. A value that is
# no network falls back to the default and fails its own check below.
NET_DEFAULTS = GROUP_VARS_ALL.get("mainbus_network_defaults") or {}
SERVICE_OFFSETS = GROUP_VARS_ALL.get("mainbus_service_ip_offsets") or {}
NET_KEYS = {"service": ("network", "service_cidr", "service_cidr"), "pod": ("network", "pod_cidr", "pod_cidr"),
            "vpn_peer": ("vpn", "peer_cidr", "vpn_peer_cidr")}


def networks_of(env):
    e = env_file(env)["all"]["vars"]["mainbus_env"] or {}
    out = {}
    for name, (section, key, default) in NET_KEYS.items():
        raw = (e.get(section) or {}).get(key) or NET_DEFAULTS.get(default)
        try:
            out[name] = ip_network(str(raw))
        except ValueError:
            out[name] = ip_network(str(NET_DEFAULTS.get(default)))
            out[f"{name}_invalid"] = str(raw)
    for name, offset in SERVICE_OFFSETS.items():
        out[name] = out["service"].network_address + int(offset)
    return out


NETS = {env: networks_of(env) for env in ALL_ENVS}
# <<< Cluster networks <<<


def sizing_flux_vars(e):
    """mainbus_sizing_flux_variables for the environment values e."""
    lg, db, bk = e["logs"], e["db"], e["backups"]
    mem = db["memory_mib"]
    return {"loki_retention": f"{int(str(lg['retention']).removesuffix('d')) * 24}h",
            "loki_volume": f"{lg['volume_gib']}Gi", "logs_bucket": str(lg["bucket"]),
            "db_volume": f"{db['volume_gib']}Gi", "db_wal_volume": f"{db['wal_gib']}Gi",
            "db_memory": f"{mem // 1024}Gi" if mem % 1024 == 0 else f"{mem}Mi",
            "db_shared_buffers": f"{mem // 4}MB", "db_effective_cache_size": f"{mem // 2}MB",
            "vaultwarden_volume": f"{e['vaultwarden']['volume_gib']}Gi",
            "backup_db_retention": f"{bk['db_days']}d",
            "backup_volume_daily_retain": str(bk["volumes"]["daily"]),
            "backup_volume_weekly_retain": str(bk["volumes"]["weekly"]),
            "backup_volume_concurrency": str(bk["volumes"]["concurrency"]),
            "backup_etcd_weekly_min_age": f"{bk['etcd']['weekly'] * 7 - 2}d",
            # The backup bucket's Object Lock check (platform/backup/object-lock):
            # its days, and suspended but on hcloud and aws stage pre and prod
            # (group_vars, mainbus_backup_object_lock_required).
            "backup_object_lock_retention": f"{GROUP_VARS_ALL.get('mainbus_backup_object_lock_days')}d",
            "backup_object_lock_check_suspend": "false" if ("hcloud" in e or "aws" in e) and str(
                e.get("stage", "prod")) in ("pre", "prod") else "true"}


def alerting_receiver(e):
    """The operator's alert receiver, webhook or discord: the key
    environment.yml's alerting has (mainbus_alerting_receiver in
    ansible/inventory/group_vars/all.yml)."""
    a = e.get("alerting")
    return "discord" if isinstance(a, dict) and "discord" in a else "webhook"


# The test domains (ADR-0027): the Mail Relay accepts and discards mail
# for them on stage lab and pre, never on prod (group_vars,
# mainbus_mail_discard_domains; platform/mail-relay/README.md, "Test
# domains: accepted and discarded").
MAIL_DISCARD_DOMAINS = ("nauvis.test",)


def mail_discard_vars(stage):
    """mail_discard_access and mail_discard_transport for a stage, as
    group_vars builds them: inline tables of each domain and its
    subdomains on lab and pre; on prod a lookup that decides nothing and
    no transport_maps."""
    if stage not in ("lab", "pre"):
        return {"mail_discard_access": "static:DUNNO", "mail_discard_transport": ""}

    def table(value):
        return "inline:{ " + ", ".join(f"{d}={value}, .{d}={value}" for d in MAIL_DISCARD_DOMAINS) + " }"
    return {"mail_discard_access": table("test_domain_discard"), "mail_discard_transport": table("discard:test-domain")}


def ci_node_addresses(env):
    """The addresses group_vars hands mainbus_ci_private_peers: each node's
    mainbus_node_ip (ansible_host when it has none) and ansible_host, and
    the VPN's address (mainbus_addresses.vpn)."""
    out = []
    for v in nodes_of(env).values():
        out += [str(v.get("mainbus_node_ip", v.get("ansible_host", ""))), str(v.get("ansible_host", ""))]
    return out + [str(addresses_of(env).get("vpn") or "")]


def flux_vars_of(env):
    """What mainbus_flux_variables gives Flux for env: its name, its domain and
    each LoadBalancer address as <name>_ip. Checked against the rendered
    ConfigMap below, so this stays the same as the Ansible side."""
    e = env_file(env)["all"]["vars"]["mainbus_env"]
    m = e["mail"]
    return {"mainbus_environment": env, "mainbus_domain": e["domain"],
            # The installation's stage (ADR-0027); a missing key is prod.
            "mainbus_stage": str(e.get("stage", "prod")),
            # The operator's authentik user names (ADR-0024), comma separated.
            "operator_usernames": ",".join(str(u) for u in (e.get("operator") or {}).get("usernames") or []),
            # The pinned ClusterIPs of the internal Traefik Service
            # (platform/traefik) and the backup gateway (platform/backup), the
            # service CIDR (wg-portal's firewall) and the peers' network
            # (wg-portal's start_cidr_v4): Cluster networks, above.
            "traefik_vpn_ip": str(NETS[env]["traefik_vpn"]),
            "backup_gateway_ip": str(NETS[env]["backup_gateway"]),
            # The VPN peers' resolver (platform/vpn-dns).
            "vpn_dns_ip": str(NETS[env]["vpn_dns"]),
            "service_cidr": str(NETS[env]["service"]),
            "vpn_peer_cidr": str(NETS[env]["vpn_peer"]),
            # Exposure (ADR-0026): each component's Ingress entrypoints, and
            # the value as written (the MainBus UI's).
            **{f"{k}_entrypoints": EXPOSURE_ENTRYPOINTS.get(v, f"INVALID({v})")
               for k, v in (e.get("exposure") or {}).items()},
            **{f"{k}_exposure": str(v) for k, v in (e.get("exposure") or {}).items()},
            # The fallback support mail (ADR-0025).
            "support_email": str((e.get("support") or {}).get("email")),
            # The API server as a workstation reaches it, as the
            # administrator's kubeconfig has it (the MainBus UI's command
            # line page).
            "api_server_url": f"https://{api_endpoint_of(env)}:6443",
            # Headlamp's in-cluster context is the environment's name; its
            # post-logout URI carries the base64url, without padding.
            "headlamp_context_b64": base64.urlsafe_b64encode(env.encode()).decode().rstrip("="),
            "storage_replicas": str(e["storage"]["replicas"]),
            # KubeVirt's infra replicas, only where the VM component runs.
            **({"virtualization_infra_replicas": str(e["virtualization"]["infra_replicas"])}
               if vm_component(env) else {}),
            # The code's URL and ref (ADR-0040, the code section), which the
            # GitRepository mainbus of platform.yaml reads, and the release.
            "mainbus_code_url": str((e.get("code") or {}).get("url")),
            "mainbus_code_ref": str((e.get("code") or {}).get("ref")),
            "mainbus_release": str(e["release"]),
            # Outbound mail (ADR-0018, platform/mail-relay).
            "mail_upstream_host": str(m["upstream"]["host"]), "mail_upstream_port": str(m["upstream"]["port"]),
            "mail_from": str(m["from"]), "mail_from_name": str(m["from_name"]),
            "mail_reply_to": str(m["reply_to"]), "mail_sender_domain": str(m["sender_domain"]),
            # The relay's discard tables for the test domains, on stage
            # lab and pre only (mainbus_mail_discard_domains).
            **mail_discard_vars(str(e.get("stage", "prod"))),
            # Where Alertmanager sends the operator's alerts
            # (https://docs.hardstaq.com/mainbus/alerts.html#receivers): the
            # receiver's Component, webhook or discord
            # (mainbus_alerting_receiver), and only for a webhook its URL,
            # port and networks, one JSON list of NetworkPolicy peers: cidrs,
            # or the one cidr (mainbus_alerting_webhook_peers).
            "alerting_receiver": alerting_receiver(e),
            **({"alerting_webhook_url": str(e["alerting"]["webhook"]["url"]),
                "alerting_webhook_port": str(e["alerting"]["webhook"]["port"]),
                "alerting_webhook_peers": json.dumps([{"ipBlock": {"cidr": str(c)}} for c in (
                    e["alerting"]["webhook"]["cidrs"] if "cidrs" in e["alerting"]["webhook"]
                    else [e["alerting"]["webhook"]["cidr"]])])}
               if alerting_receiver(e) == "webhook" else {}),
            # The backup store (ADR-0031), and the cluster's id,
            # which the flux role reads from the cluster (empty when rendered
            # offline).
            **{f"backup_store_{k}": str(e["backup_store"][k]) for k in ("endpoint", "bucket", "region")},
            "backup_cluster_id": "",
            # Prometheus (platform/monitoring-metrics): retention as written, the
            # volume, and the size limit, 80% of the volume in whole GB
            # (group_vars, mainbus_prometheus_retention_size).
            "prometheus_retention": str(e["metrics"]["retention"]),
            "prometheus_volume": f"{e['metrics']['volume_gib']}Gi",
            "prometheus_retention_size": f"{e['metrics']['volume_gib'] * 8 // 10}GB",
            # Forgejo's limits (platform/forgejo/README.md, "Limits"): the
            # volume, each owner's quota, the largest LFS object in bytes.
            "forgejo_volume": f"{e['forgejo']['volume_gib']}Gi",
            "forgejo_quota_total": f"{e['forgejo']['quota_gib']}GiB",
            "forgejo_lfs_max_file_size": str(e["forgejo"]["lfs_max_file_mib"] * 1048576),
            # authentik's web workers per server pod
            # (https://docs.hardstaq.com/mainbus/environments.html#the-authentik-section):
            # authentik's default 2 when absent.
            "authentik_web_workers": str((e.get("authentik") or {}).get(
                "web_workers", GROUP_VARS_ALL.get("mainbus_authentik_web_workers_default"))),
            # Sizes and retention (group_vars, mainbus_sizing_flux_variables):
            # Loki's retention in hours, the database's memory in Gi when whole,
            # shared_buffers a quarter of it, the weekly etcd copies pruned at
            # 7n - 2 days.
            **sizing_flux_vars(e),
            # The sizing section's overrides (ADR-0044,
            # mainbus_sizing_overrides): none without one.
            **SIZING.flux_variables(e),
            # The public addresses (mainbus_addresses: the LoadBalancer
            # addresses on libvirt, provider.yml's on hcloud; on aws the
            # load balancer's Elastic IP and the VPN's floating private
            # address).
            **{f"{k}_ip": str(v) for k, v in addresses_of(env).items()},
            # On hcloud and aws only, the proxies Traefik trusts
            # (platform/traefik/hcloud, which platform/traefik/aws includes):
            # the Load Balancer's private address alone on hcloud, the
            # Network Load Balancer's subnet on aws (its address there is
            # AWS's choice).
            **({"ingress_trusted_ips": f"{e['hcloud']['network']['loadbalancer_ip']}/32"}
               if provider_of(env) == "hcloud" else {}),
            **({"ingress_trusted_ips": str(e["aws"]["network"]["loadbalancer"])}
               if provider_of(env) == "aws" else {}),
            # Customer namespaces (ADR-0024): quota defaults and ceilings.
            **{f"customer_{s}_{k}": str(v) for s in ("quota", "max_quota", "container")
               for k, v in e["customer_namespaces"][s].items()},
            # Hostnames (https://docs.hardstaq.com/mainbus/naming.html):
            # <key>_host, the full name.
            **{f"{k}_host": f"{v}.{e['domain']}" for k, v in HOSTNAMES.items()},
            # The CI runners (platform/ci-runners): the cap (ci_runners.jobs, 2 by
            # default) and mainbus-ci's quota at the effective sizing, and
            # the job image in the installation's registry, by digest.
            **CI.mainbus_ci_flux_variables(e, ROOT),
            # What the CI boundary denies after its Pass rules (group_vars
            # mainbus_ci_private_peers): the private networks, and outside
            # them the nodes' networks, each node's addresses and the VPN's.
            "ci_private_peers": CI.mainbus_ci_private_peers(e, ci_node_addresses(env)),
            "ci_job_image": "{}.{}/{}:{}@{}".format(HOSTNAMES.get("forgejo"), e["domain"], *(
                (lambda j: (j.get("repository"), j.get("version"), j.get("digest")))(
                    (yaml.safe_load((ROOT / "releases" / f"{e['release']}.yaml").read_text()).get("ci_runners")
                     or {}).get("job_image", {})))),
            # MainBus's own image (ADR-0029): the release file's, in the
            # installation's own Forgejo registry, by digest.
            "mainbus_image": "{}.{}/{}:{}@{}".format(HOSTNAMES.get("forgejo"), e["domain"], *(
                (lambda mb: (mb.get("repository"), mb.get("version"), mb.get("digest")))(
                    yaml.safe_load((ROOT / "releases" / f"{e['release']}.yaml").read_text()).get("mainbus", {}))))}


FLUX_VARS = {env: flux_vars_of(env) for env in ENVS}
VARNAME = r"[_A-Za-z][_A-Za-z0-9]*"
# The Flux Kustomizations that select the alert receiver's Component
# (components: [${alerting_receiver}],
# https://docs.hardstaq.com/mainbus/alerts.html#receivers).
RECEIVER_KS = ("monitoring-metrics", "monitoring-alerts")

cm = yaml.safe_load((OUT / "mainbus-environment.yaml").read_text()) if LV else {}
RENDERED_ENV = (cm.get("data") or {}).get("mainbus_environment")
# The node render.yml renders as (its first), and the libvirt environment it
# rendered: the libvirt sample in mainbus test. None without a libvirt render.
RENDER_NODE = next(iter(nodes_of(RENDERED_ENV)), "") if RENDERED_ENV in ALL_ENVS else ""
# With --env-only (mainbus check) a run may have rendered only some of them.
check(not SAMPLES or ENV_ONLY or RENDERED_ENV == LIBVIRT_SAMPLE, f"mainbus test rendered the libvirt sample ({RENDERED_ENV})")
if not LV:
    skipped.append("the libvirt render")
    print(f"skip the checks of a libvirt render: no libvirt environment in {shown(DATA_ROOT)}")
if LV:
    check((cm["kind"], cm["metadata"]["name"], cm["metadata"]["namespace"])
          == ("ConfigMap", "mainbus-environment", "flux-system")
          and cm["metadata"].get("labels", {}).get("reconcile.fluxcd.io/watch") == "Enabled",
          "the environment's values are the ConfigMap flux-system/mainbus-environment, watched by Flux")
    check(RENDERED_ENV in FLUX_VARS and cm["data"] == FLUX_VARS[RENDERED_ENV],
          f"ConfigMap holds exactly the environment's name, stage, domain, storage replicas, KubeVirt infra replicas, "
          f"mail settings, LoadBalancer addresses, exposure entrypoints, hostnames and the VPN ingress address "
          f"({RENDERED_ENV})")


def resolve(text):
    """A string with its names resolved as Flux does for the rendered
    environment: the environment's name, the domain, the support mail,
    Headlamp's encoded context and the <key>_host variables, nothing else."""
    values = {k: v for k, v in FLUX_VARS.get(RENDERED_ENV, {}).items()
              if k in ("mainbus_environment", "mainbus_domain", "support_email", "headlamp_context_b64")
              or k.endswith("_host") and k[:-5] in HOSTNAMES}
    return re.sub(r"(?<!\$)\$\{(" + VARNAME + r")\}", lambda m: values.get(m.group(1), m.group(0)), text)


# >>> Hostnames (https://docs.hardstaq.com/mainbus/naming.html#hostnames) >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# Fixed by design: the same names in every installation, only the domain
# changes. One source, mainbus_hostnames in group_vars; the naming page's
# table is the documented standard and must say the same (the
# documentation repository's check compares them, CODE_DIR set to this
# code).
check(bool(HOSTNAMES), f"mainbus_hostnames (group_vars) names the platform's hostnames ({HOSTNAMES})")
check("forgejo_ssh" not in HOSTNAMES and all(re.fullmatch(r"[a-z0-9]+(\.[a-z0-9]+)*", v) for v in HOSTNAMES.values())
      and len(set(HOSTNAMES.values())) == len(HOSTNAMES),
      "mainbus_hostnames: plain DNS labels, none used twice, no SSH name for Forgejo (HTTPS only)")
# int.<domain> is the customers' VPN-only subzone
# (https://docs.hardstaq.com/mainbus/naming.html#reserved-names, ADR-0026
# Corrections): CoreDNS answers every name under it with traefik-vpn's
# address, so no platform hostname may be int or under it.
check(not [v for v in HOSTNAMES.values() if v == "int" or v.endswith(".int")],
      "mainbus_hostnames: none is int.<domain> or under it, the reserved subzone of the naming page")
# Only the names, never the domain, are shared: no platform manifest, Flux
# file, role or script spells a hostname under the domain itself; each reads
# ${<key>_host} (Flux) or mainbus_hosts (Ansible). Not platform tools, so
# not in the map: api.<domain>, the API server's (mainbus_api_name),
# ssh.git.<domain>, kept back from customers since Git over SSH went, the
# customers' reserved subzone int.<domain>
# (https://docs.hardstaq.com/mainbus/naming.html), and the SMTP greeting
# names of the Mail Relay (myhostname) and Alertmanager (smtp_hello), which
# no client resolves.
LITERAL_HOST = re.compile(r"[A-Za-z0-9-]\.(\$\{mainbus_domain\}|\{\{ *mainbus_domain *\}\}|\$DOMAIN\b|\$\{DOMAIN\})")
literal = []
for top in ("platform", "clusters", "layouts", "ansible", "scripts"):
    for f in sorted(q for q in tree(top).rglob("*") if q.is_file() and q.suffix != ".md"):
        for ln in f.read_text(errors="replace").splitlines():
            if re.match(r"\s*(myhostname|smtp_hello):", ln):
                continue
            for m in LITERAL_HOST.finditer(ln):
                if not re.search(r"(^|[^A-Za-z0-9_.-])(api|int|ssh\.git)$", ln[:m.start() + 1]):
                    literal.append(f"{shown(f)}: {ln.strip()}")
check(not literal, f"no hostname is spelled under the domain outside mainbus_hostnames {literal or ''}")
# Names of an older version are gone, everywhere but dated records.
OLD_HOST = re.compile(r"\b(forgejo|k8s|passwords)\.(<domain>|\$\{mainbus_domain\}|\{\{ *mainbus_domain|\$DOMAIN"
                      r"|\$\{DOMAIN\}|local\.mainbus\.test)")
tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True).stdout.split()
# docs/ holds the development tree's own records, when there is one: never
# published, written as they were, and not checked here. The public pages
# live in the documentation repository, which checks its own text.
RECORDS = "docs/"
old = [f"{f}: {m.group(0)}" for f in tracked
       if not f.startswith(RECORDS) and f != "tests/render/validate.py" and (ROOT / f).is_file()
       for m in OLD_HOST.finditer((ROOT / f).read_text(errors="replace"))]
check(not old, f"no file names forgejo.<domain>, ssh.forgejo.<domain>, k8s.<domain> or passwords.<domain> {old or ''}")
# Every network policy MainBus ships comes from git, applied by Flux from
# platform/ and layouts/ (their names are
# tests/render/snapshot.py's): no role, playbook, script or tool writes one
# (a kind: in a template, a k8s task or a document built in code,
# kubectl/calicoctl creating one, or kubectl applying platform/ or layouts/
# itself). The exceptions, by name: the live
# tests' fixtures (their policies are mainbus-*, their test_*.py check it)
# and the public ingress probe, whose mainbus-canary stays applied by the
# test (by design). tests/render/ reads policies and test_*.py only build them
# offline.
POLICY_OUTSIDE_GIT_OK = {"tests/customer_layer/network_live.py", "tests/customer_layer/policy_live.py",
                         "tests/public_ingress/public_ingress_live.py"}
_pol_kinds = (r"(?:Staged(?:Global|Kubernetes)?|Global|Cluster|(?:Baseline)?Admin)?NetworkPolic(?:y|ies)")
# kubectl and calicoctl as the roles call them too: {{ mainbus_rke2_kubectl }},
# release_drill_kubectl ("_" is a word character, so no \b on the left).
_pol_ctl = r"(?<![A-Za-z])(?:kubectl|calicoctl)\b"
_pol_src = r"""['"]?(?:\{\{[^}\n]*\}\}|[^\s'"|;])*?(?<![A-Za-z0-9_.-])(?:platform|layouts)/"""
_pol_make = re.compile(rf"""\bkind['"]?\s*[:=,]\s*['"]?{_pol_kinds}\b"""
                       rf"|{_pol_ctl}[^\n]*\b(?:apply|create|replace)\b[^\n]*"
                       rf"\b(?:{_pol_kinds}|networkpolic(?:y|ies)|netpol|(?:global|cluster)networkpolic(?:y|ies))\b"
                       r"|(?<![A-Za-z])calicoctl\b[^\n]*\b(?:apply|create|replace)\b"
                       # Flux's own sources applied around Flux, policies and all:
                       # -k, -f or --filename on platform/ or layouts/, a kustomize
                       # of them piped into an apply, a k8s task with src: there.
                       rf"|(?<![A-Za-z])kubectl\b[^\n]*\b(?:apply|create|replace)\b[^\n]*"
                       rf"(?:-k|--kustomize|-f|--filename)(?:[ =]|\s+){_pol_src}"
                       rf"|(?:(?<![A-Za-z])kubectl\s+kustomize|(?<![A-Za-z])kustomize\s+build)\b[^\n|]*"
                       rf"\s{_pol_src}[^\n]*\|[^\n]*(?<![A-Za-z])kubectl\b[^\n]*\b(?:apply|create|replace)\b"
                       rf"|\b(?:kubernetes\.core\.)?k8s:[ \t]*\n(?:[ \t]+[^\n]*\n)*?[ \t]+src:[ \t]*{_pol_src}",
                       re.I)
# Each of these must be caught, so the check cannot go quiet again.
_POL_MUST_CATCH = [
    "{{ mainbus_rke2_kubectl }} apply -k {{ repo }}/platform/traefik",
    "{{ mainbus_rke2_kubectl }} apply -f /tmp/networkpolicy.yaml",
    "release_drill_kubectl create -f netpol.yaml",
    "kubectl apply -f platform/traefik/",
    "kubectl apply --filename=layouts/single/",
    "kubectl apply -k platform/traefik",
    "kubectl kustomize platform/traefik | kubectl apply -f -",
    "kustomize build ../layouts/single | {{ mainbus_rke2_kubectl }} apply -f -",
    "- name: policy\n  kubernetes.core.k8s:\n    state: present\n    src: ../platform/traefik/networkpolicy.yaml\n",
    "- k8s:\n    src: \"{{ repo }}/layouts/single/x.yaml\"\n",
    "kind: NetworkPolicy",
    "calicoctl apply -f gnp.yaml",
]
check(all(_pol_make.search(t) for t in _POL_MUST_CATCH),
      f"the outside-git policy check catches each of its known forms "
      f"{[t for t in _POL_MUST_CATCH if not _pol_make.search(t)] or ''}")
_pol_scope = [f for f in tracked if (f.startswith(("ansible/", "scripts/", "bin/", "cli/", "rust/", "tests/"))
                                     or f == "Dockerfile")
              and not f.startswith("tests/render/") and not Path(f).name.startswith("test_")
              and "/target/" not in f and (ROOT / f).is_file()]
_pol_found = sorted({f"{f}: {m.group(0)[:80]}" for f in _pol_scope if f not in POLICY_OUTSIDE_GIT_OK
                     for m in _pol_make.finditer((ROOT / f).read_text(errors="replace"))})
check(not _pol_found and all((ROOT / f).is_file() for f in POLICY_OUTSIDE_GIT_OK)
      and all(_pol_make.search((ROOT / f).read_text()) for f in POLICY_OUTSIDE_GIT_OK - {
          "tests/customer_layer/policy_live.py"}),
      f"no role, playbook, script or tool creates a network policy outside git, but the named live tests "
      f"{sorted(POLICY_OUTSIDE_GIT_OK)} {_pol_found or ''}")
code_wide(False)
# <<< Hostnames <<<
# >>> Flux in the documentation's prose >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# Flux is a proper noun in the prose of any Markdown file (not the records
# under docs/), and flux only in code format (flux-system, fluxcd.io, the
# flux command and role). Prose is what is left without fenced blocks, inline
# code, link targets, URLs and HTML comments.


def md_prose(text):
    """The prose of a Markdown text, same length and lines, code and links blanked."""
    blank = lambda m: re.sub(r"[^\n]", " ", m.group(0))  # noqa: E731
    text = re.sub(r"^[ \t]*(```|~~~)[^\n]*\n.*?^[ \t]*\1[^\n]*$", blank, text, flags=re.M | re.S)
    text = re.sub(r"<!--.*?-->", blank, text, flags=re.S)
    text = re.sub(r"(`+)(?:(?!\1).)+?\1", blank, text, flags=re.S)
    text = re.sub(r"\]\([^)\s]*\)|<https?://[^>\s]*>|https?://[^\s)>\]|]+", blank, text)
    return text


DOC_FILES = [f for f in tracked if f.endswith(".md") and not f.startswith(RECORDS)
             and (ROOT / f).is_file()]
_flux = [f"{_f}:{_i}" for _f in DOC_FILES
         for _i, _ln in enumerate(md_prose((ROOT / _f).read_text()).split("\n"), 1)
         for _m in re.finditer(r"(?<![\w/.$:{\-])flux(?![\w/}\-]|\.\w)", _ln)]
check(not _flux, f"'Flux' is capitalised in the prose of a Markdown file; flux only in code format {_flux or ''}")
code_wide(False)
# <<< Flux in the documentation's prose <<<
# ADR-0027: every installation's stage is lab, pre or prod (a missing key is
# prod, tests/stage/judgements.yml), and the local lab is lab.
STAGES = ("lab", "pre", "prod")
for _env in ENVS:
    _s = env_file(_env)["all"]["vars"]["mainbus_env"].get("stage", "prod")
    check(_s in STAGES, f"{_env}: stage is lab, pre or prod ({_s})")
check(not SAMPLES or env_file(LIBVIRT_SAMPLE)["all"]["vars"]["mainbus_env"].get("stage") == "lab",
      f"{LIBVIRT_SAMPLE}: stage is lab, written in environment.yml")
# ADR-0024: the operator's authentik user names are the environment's data,
# like its domain (operator.usernames, Flux's operator_usernames, read by
# platform/authentik/blueprints/claims.yaml and authentik-alerts.yaml). At least
# one, each a plain lowercase name (no comma, no space: the list travels
# comma separated), never akadmin (always trusted, not listed) nor a
# mainbus-* name (MainBus's service accounts). And, as the domain, written
# nowhere in the shared code: platform/, clusters/, ansible/roles/, scripts/,
# bin/ and tests/.
OPERATOR_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")
_operator_names = set()
for _env in ENVS:
    _u = (env_file(_env)["all"]["vars"]["mainbus_env"].get("operator") or {}).get("usernames")
    check(isinstance(_u, list) and _u and all(isinstance(n, str) and OPERATOR_NAME.fullmatch(n)
                                              and n != "akadmin" and not n.startswith("mainbus-") for n in _u)
          and len(set(_u)) == len(_u),
          f"{_env}: operator.usernames lists at least one authentik user name, each lowercase without commas "
          f"or spaces, none akadmin or mainbus-*, none twice ({_u})")
    _operator_names |= {n for n in (_u or []) if isinstance(n, str) and n}
_named = []
for _f in tracked:
    if not (ROOT / _f).is_file():
        continue
    if not _f.startswith(("platform/", "clusters/", "ansible/roles/", "scripts/", "bin/", "tests/")):
        continue
    _text = (ROOT / _f).read_text(errors="replace")
    _named += [f"{_f}: {n}" for n in sorted(_operator_names)
               if re.search(r"(?<![\w-])" + re.escape(n) + r"(?![\w-])", _text, re.I)]
check(bool(_operator_names) and not _named,
      f"no operator user name of any environment is written in the shared code {_named or ''}")
for _env in ENVS:
    _r = env_file(_env)["all"]["vars"]["mainbus_env"]["storage"]["replicas"]
    check(isinstance(_r, int) and 1 <= _r <= 3,
          f"{_env}: storage.replicas is 1 to 3 (Longhorn spreads replicas across nodes)")
    if vm_component(_env):
        _i = (env_file(_env)["all"]["vars"]["mainbus_env"].get("virtualization") or {}).get("infra_replicas")
        check(isinstance(_i, int) and 1 <= _i <= 3,
              f"{_env}: virtualization.infra_replicas is 1 to 3 (KubeVirt's default is 2)")
# Prometheus's retention (platform/monitoring-metrics/README.md, "Retention"):
# whole days and whole GiB, and at least 7 days where the stage is prod, or
# missing, which is prod (ADR-0027). This is what stops a new environment
# copied from local, once its stage is prod or removed, from keeping the
# lab's 3 days.
for _env in ENVS:
    _e = env_file(_env)["all"]["vars"]["mainbus_env"]
    _m = _e.get("metrics") or {}
    _days = re.fullmatch(r"([1-9][0-9]*)d", str(_m.get("retention", "")))
    check(_days is not None, f"{_env}: metrics.retention is whole days, like 14d ({_m.get('retention')})")
    _gib = _m.get("volume_gib")
    check(isinstance(_gib, int) and not isinstance(_gib, bool) and _gib >= 2,
          f"{_env}: metrics.volume_gib is a whole number of GiB, at least 2, so the size limit is at least 1GB ({_gib})")
    if _e.get("stage", "prod") == "prod":
        check(_days is not None and int(_days.group(1)) >= 7,
              f"{_env}: stage prod keeps metrics at least 7 days ({_m.get('retention')}; 14d recommended)")
if LV:
    check(all(isinstance(v, str) for v in cm["data"].values()) and all(re.fullmatch(VARNAME, k) for k in cm["data"]),
          "ConfigMap values are strings under keys Flux accepts as variable names")
    check(spec["sync"]["path"] == f"clusters/{RENDERED_ENV}", "FluxInstance syncs clusters/<env>")
SUBSTITUTE_FROM = {"substituteFrom": [{"kind": "ConfigMap", "name": "mainbus-environment"}]}
if LV:
    root_patches = [p for p in (spec.get("kustomize") or {}).get("patches", [])
                    if p.get("target", {}).get("kind") == "Kustomization" and p["target"].get("name") == "flux-system"]
    check(len(root_patches) == 1 and root_patches[0]["target"].get("group") == "kustomize.toolkit.fluxcd.io"
          and yaml.safe_load(root_patches[0]["patch"]) == [{"op": "add", "path": "/spec/postBuild", "value": SUBSTITUTE_FROM}],
          "FluxInstance patches its sync Kustomization flux-system to substitute from mainbus-environment")

def applied_components(env):
    """The platform/<component> directories a Flux Kustomization of env
    applies (its spec.path): a component env does not select, like the VM
    component on Hetzner Cloud, is never built for it."""
    out = set()
    for fk in sorted((FLUX / env).glob("*.yaml")):
        for doc in yaml.safe_load_all(fk.read_text()):
            path = ((doc or {}).get("spec") or {}).get("path", "") if isinstance(doc, dict) else ""
            if (doc or {}).get("kind") == "Kustomization" and str(path).startswith("./platform/"):
                out.add(Path(path).parts[1])
    return out


def unselected_components(env):
    """The kustomize Components under platform/ that env does not apply. A
    Component is applied where its parent's kustomization.yaml lists it
    (db/backup), or where a Flux Kustomization of env selects it with
    spec.components (platform/<x>/hcloud, ADR-0038); the others' files are
    no part of what env's Flux sees."""
    selected = {f"{path}/{c}" for _, path, comps in flux_kustomizations(DATA_ROOT, env, values=FLUX_VARS.get(env))
                for c in comps}
    # A selected Component's own components are applied too (platform/<x>/aws
    # includes ../hcloud, ADR-0046), so their ${var} are checked as well.
    todo = list(selected)
    while todo:
        k = ROOT / todo.pop() / "kustomization.yaml"
        if not k.is_file():
            continue
        for c in (yaml.safe_load(k.read_text()) or {}).get("components") or []:
            n = str(shown((k.parent / c).resolve()))
            if n not in selected:
                selected.add(n)
                todo.append(n)
    out = set()
    for k in (ROOT / "platform").rglob("kustomization.yaml"):
        d = k.parent
        if (yaml.safe_load(k.read_text()) or {}).get("kind") != "Component":
            continue
        pk = d.parent / "kustomization.yaml"
        parent = (yaml.safe_load(pk.read_text()) or {}) if pk.is_file() else {}
        if d.name not in (parent.get("components") or []) and str(shown(d)) not in selected:
            out.add(d)
    return out


# Flux 2.9 substitutes strictly: a ${var} without a value fails the
# Kustomization. Every ${...} Flux can see in platform/ (the components the
# environment applies, without the kustomize Components it does not select)
# and clusters/<env>/ (not Markdown, not a PNG: its bytes may hold "${" by chance)
# must be a plain ${key} of the ConfigMap, or a sizing variable with its
# default, ${sizing_...:=<default>} (ADR-0044), or one of NEW_FLUX_DEFAULTS:
# the only variables that may have a key or not. A sizing variable is never
# written without its default, and no other variable has one, so a misspelt
# db_memory still fails here. $${...} is Flux's escape for a literal ${...}.
# NEW_FLUX_DEFAULTS: a variable added after installations exist, with the
# default its consumer reads as "not set yet", so that pushing the code
# before mainbus up has written the key does not fail the Kustomization.
# Each is still a key of every environment's ConfigMap (FLUX_VARS).
FLUX_REF = re.compile(r"(?<!\$)\$\{([^}]*)\}?")
NEW_FLUX_DEFAULTS = {
    # mainbus-ui's command line page: empty leaves the
    # page out (rust/src/bin/mainbus-ui.rs, kubectl_settings).
    "${api_server_url:=}",
}
for env in ENVS:
    bad = []
    _skip = unselected_components(env)
    for top in (*(ROOT / "platform" / c for c in sorted(applied_components(env))),
                *sorted({FLUX / env, DATA_ROOT / "clusters" / env})):
        for f in sorted(p for p in top.rglob("*") if p.is_file() and p.suffix not in (".md", ".png")
                        and not _skip & set(p.parents)):
            for m in FLUX_REF.finditer(f.read_text(errors="replace")):
                if not (re.fullmatch(VARNAME, m.group(1)) and m.group(1) in FLUX_VARS[env]
                        and not m.group(1).startswith("sizing_")
                        or SIZING.SIZING_REF.fullmatch(m.group(0))
                        or m.group(0) in NEW_FLUX_DEFAULTS
                        and m.group(1).split(":=")[0] in FLUX_VARS[env]):
                    bad.append(f"{shown(f)}: {m.group(0)}")
    check(not bad, f"{env}: every Flux variable in the platform/ it applies and clusters/{env}/ is a key of the "
                   f"ConfigMap, or a sizing variable with its default {bad or ''}")


def substituted(fk):
    """A clusters/<env>/ file as the sync Kustomization applies it
    (scripts/flux_subst.py: ${key} from the environment's values, a
    ${key:=default} its value or else its default, $${ a literal ${; a key
    the environment lacks stays as written, for the strict check above to
    name)."""
    values = FLUX_VARS.get(fk.parent.name, {})
    return list(yaml.safe_load_all(flux_subst.substitute(fk.read_text(), values, strict=False, keep_unknown=True)))


def cluster_spec(env, name, substitute=True):
    """The spec of clusters/<env>/<name>.yaml (substituted as Flux applies it,
    or as written), or {} when the environment has no such file: a check that
    needs the file then fails by its own name instead of stopping validate.py
    for every check after it."""
    fk = FLUX / env / f"{name}.yaml"
    if not fk.exists():
        return {}
    return ((substituted(fk) if substitute else list(yaml.safe_load_all(fk.read_text())))[0] or {}).get("spec") or {}


# No environment value outside the environment's file: none of its addresses
# (or any address inside one of its networks), MACs, URLs or its domain
# appears in the shared code, nor in its own clusters/<env>/.
def leaves(node):
    if isinstance(node, dict):
        for v in node.values():
            yield from leaves(v)
    elif isinstance(node, list):
        for v in node:
            yield from leaves(v)
    elif node is not None:
        yield str(node).strip()


IPV4 = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d]|\.\d)(/\d{1,2}(?!\d))?")
MAC = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}", re.I)


for env in ENVS:
    data = env_file(env)
    addresses, networks, strings = set(), [], {data["all"]["vars"]["mainbus_env"]["domain"].lower()}
    # An hcloud or aws environment's provider.yml is its data too; the open
    # operator source 0.0.0.0/0 (ADR-0038, "Firewalls") is no address of its
    # own.
    for s in (x for d in (data, provider_file(env)) for x in leaves(d) if x != "0.0.0.0/0"):
        try:
            if "/" in s:
                networks.append(ip_network(s, strict=False))
            addresses.add(ip_network(s, strict=False).network_address if "/" in s else ip_address(s))
        except ValueError:
            if MAC.fullmatch(s) or "://" in s:
                strings.add(s.lower())
    # Of platform/, the directories the environment runs: an hcloud or aws
    # environment runs no VM component, whose example VM's 10.0.2.2
    # (KubeVirt's masquerade) is no address of its network.
    _dirs = applied_components(env)
    found = []
    for top in ([ROOT / "platform" / d for d in sorted(_dirs)] if provider_of(env) in CLOUDS else [ROOT / "platform"]) \
            + sorted({FLUX / env, DATA_ROOT / "clusters" / env}) + [ROOT / "ansible/roles"]:
        for f in sorted(p for p in top.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
            text = f.read_text(errors="replace")
            for m in IPV4.finditer(text):
                try:
                    a = ip_address(m.group(0).split("/")[0])
                    n = ip_network(m.group(0), strict=False) if m.group(1) else None
                except ValueError:
                    continue
                # A network written in the code (10.0.0.0/8) is a value of
                # the environment only when it lies inside one of its own.
                if n is not None and n.prefixlen < 32:
                    if any(n.subnet_of(x) for x in networks if x.version == n.version):
                        found.append(f"{shown(f)}: {m.group(0)}")
                elif a in addresses or any(a in x for x in networks):
                    found.append(f"{shown(f)}: {m.group(0)}")
            found += [f"{shown(f)}: {s}" for s in sorted(strings) if s in text.lower()]
    check(bool(addresses) and not found,
          f"{env}: no value of environment.yml is written in platform/, clusters/{env}/ or ansible/roles/ {found or ''}")

# The shared groups (ansible/inventory/groups.yml) are the ones group_vars/
# names: a group renamed in one and not the other leaves its variables
# unread and, behind `| default([])`, its plays silently empty.
_shared_groups = set(yaml.safe_load((ROOT / "ansible/inventory/groups.yml").read_text())["all"]["children"])
_group_vars = {p.stem for p in (ROOT / "ansible/inventory/group_vars").glob("*.yml")} - {"all"}
check(_group_vars <= _shared_groups,
      f"ansible/inventory/groups.yml declares every group of group_vars/ {sorted(_group_vars - _shared_groups) or ''}")

# The addresses themselves: every one in the network, none used twice, the
# LoadBalancer pool clear of the nodes, the VIP and the DHCP range, and each
# LoadBalancer address in the pool. kube-vip does not allocate, so a clash
# would only show at run time. On libvirt; hcloud's below.
for env in (e for e in ENVS if provider_of(e) == "libvirt"):
    data = env_file(env)
    e = data["all"]["vars"]["mainbus_env"]
    net = ip_network(e["network"]["cidr"])
    nodes = {h: v["ansible_host"] for h, v in data["all"]["children"]["mainbus_nodes"]["hosts"].items()}
    # The backup store VM (ADR-0031), where there is one.
    stores = {h: v["ansible_host"] for h, v in
              ((data["all"]["children"].get("backup_store") or {}).get("hosts") or {}).items()}
    fixed = {"gateway": e["network"]["gateway"], "api_vip": e["api_vip"], **nodes, **stores}
    lb = e["loadbalancer"]
    lb_addrs = {f"{k}_ip": v for k, v in lb["addresses"].items()}
    pool = range(int(ip_address(lb["pool"]["start"])), int(ip_address(lb["pool"]["end"])) + 1)
    check(len(pool) > 0, f"{env}: the LoadBalancer pool is a range")
    everything = {**fixed, **lb_addrs, "pool start": lb["pool"]["start"], "pool end": lb["pool"]["end"]}
    lv = e.get("libvirt")
    if lv:
        everything |= {"dhcp_start": lv["network"]["dhcp_start"], "dhcp_end": lv["network"]["dhcp_end"]}
    outside = sorted(k for k, v in everything.items() if ip_address(v) not in net)
    check(not outside, f"{env}: every address is inside {net} {outside or ''}")
    for k, v in lb_addrs.items():
        check(int(ip_address(v)) in pool, f"{env}: {k} {v} is in the LoadBalancer pool")
    used = list(fixed.values()) + list(lb_addrs.values())
    check(len(used) == len(set(used)), f"{env}: no address is used twice (nodes, gateway, VIP, LoadBalancers)")
    check(not [k for k, v in fixed.items() if int(ip_address(v)) in pool],
          f"{env}: the LoadBalancer pool holds no node, gateway or VIP")
    if lv:
        dhcp = range(int(ip_address(lv["network"]["dhcp_start"])), int(ip_address(lv["network"]["dhcp_end"])) + 1)
        check(not set(pool) & set(dhcp) and not [v for v in fixed.values() if int(ip_address(v)) in dhcp],
              f"{env}: the DHCP range overlaps neither the LoadBalancer pool nor fixed addresses")
        check(ip_network(f"0.0.0.0/{lv['network']['netmask']}").prefixlen == net.prefixlen,
              f"{env}: the libvirt netmask is the network's ({net.prefixlen} bits)")
        check(sorted(lv["macs"]) == sorted(nodes) and len(set(lv["macs"].values())) == len(nodes),
              f"{env}: every node has its own libvirt MAC")

# An hcloud environment (ADR-0038): the judgement mainbus up's preflight makes
# (mainbus_hcloud_problems, ansible/filter_plugins/mainbus_env.py, whose
# cases are in tests/stage), here on the committed files: environment.yml,
# the nodes' private addresses and provider.yml. None of libvirt's keys.
_spec = importlib.util.spec_from_file_location("mainbus_env_filters", ROOT / "ansible/filter_plugins/mainbus_env.py")
ENV_FILTERS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ENV_FILTERS)

# The environments compared with each other
# (https://docs.hardstaq.com/mainbus/environments.html#environments-side-by-side):
# mainbus up's preflight judges the pairs with its own environment
# (mainbus_env_cross_problems in group_vars), here every pair, every
# environment with or without a release.
_env_docs = ENV_FILTERS.mainbus_env_docs(DATA_ROOT / "environments")
check(sorted(_env_docs) == ALL_ENVS, f"mainbus_env_docs reads every environment ({sorted(_env_docs)})")
_cross = ENV_FILTERS.mainbus_cross_env_problems(_env_docs)
check(not _cross, f"no two environments share what only one may have {_cross or ''}")
# The judgement itself, on copies of the samples: a second libvirt
# environment on the same libvirt that keeps every name of the libvirt
# sample's clashes on each of them, one under its VM name prefix too; on
# another libvirt only what is global (domain, bucket, VPN endpoint); hcloud
# projects anywhere. A check of the code, on its fixture.
if SAMPLES:
    code_wide(True)
    _lv = env_file(LIBVIRT_SAMPLE)
    _twin = copy.deepcopy(_lv)
    _names = {p.split(" share the ")[1].split(" ")[0] for p in ENV_FILTERS.mainbus_cross_env_problems(
        {LIBVIRT_SAMPLE: _lv, "lab2": _twin}, "lab2")}
    _twin_lv = _twin["all"]["vars"]["mainbus_env"]["libvirt"]
    _twin_lv["vm_prefix"] = "mbsample-lab2-"
    _prefix = ENV_FILTERS.mainbus_cross_env_problems({LIBVIRT_SAMPLE: _lv, "lab2": _twin})
    _elsewhere = copy.deepcopy(_twin)
    _elsewhere["all"]["vars"]["mainbus_env"]["libvirt"]["uri"] = "qemu+ssh://elsewhere/system"
    _far = ENV_FILTERS.mainbus_cross_env_problems({LIBVIRT_SAMPLE: _lv, "lab2": _elsewhere})
    _hc = env_file(HCLOUD_SAMPLE)
    _hc_twin = copy.deepcopy(_hc)
    _hc_twin["all"]["vars"]["mainbus_env"] |= {"domain": "other.example", "vpn": {"endpoint": "203.0.113.99:51821"},
                                               "backup_store": {"endpoint": "https://x.example", "bucket": "b"}}
    _hc_twin["all"]["vars"]["mainbus_env"]["hcloud"]["projects"]["backup"] = "mainbus-other-backup"
    _hc_cross = ENV_FILTERS.mainbus_cross_env_problems({HCLOUD_SAMPLE: _hc, "other": _hc_twin})
    # The bucket twice: the backup bucket and Loki's, each its own clash.
    check(_names == {"network", "bridge", "pool", "VM", "MAC", "domain", "bucket", "VPN"}
          and any("VM name prefix mbsample-lab2- and mbsample- on the same libvirt" in p for p in _prefix)
          and not [p for p in _far if "same libvirt" in p] and len(_far) == 4
          and len(_hc_cross) == 1 and "Hetzner project mainbus-hcloud-sample:" in _hc_cross[0]
          and ENV_FILTERS.mainbus_cross_env_problems({LIBVIRT_SAMPLE: _lv, "lab2": _twin}, "other") == [],
          "the cross-environment judgement: on one libvirt every name, range, MAC and prefix; anywhere the "
          f"domain, the bucket, the VPN endpoint and the Hetzner projects; only its own pairs for one environment "
          f"({sorted(_names)}, {len(_far)}, {_hc_cross})")
    code_wide(False)
LIBVIRT_ONLY = ("api_vip", "loadbalancer", "libvirt")
# An hcloud environment that mainbus reserve has not run for (or that mainbus purge
# emptied) has no provider.yml yet: mainbus up refuses it with the same
# judgement, so its address checks wait for the file. The sample must have one.
HCLOUD_RESERVED = [e for e in HCLOUD_ENVS if (DATA_ROOT / "environments" / e / "inventory/provider.yml").is_file()]
check(not SAMPLES or HCLOUD_SAMPLE in HCLOUD_RESERVED,
      f"environments/{HCLOUD_SAMPLE} has its provider.yml (not reserved: {sorted(set(HCLOUD_ENVS) - set(HCLOUD_RESERVED))})")
for env in HCLOUD_RESERVED:
    e = env_file(env)["all"]["vars"]["mainbus_env"]
    _nodes = nodes_of(env)
    _pa = ((provider_file(env).get("all") or {}).get("vars") or {}).get("mainbus_provider_addresses") or {}
    _problems = ENV_FILTERS.mainbus_hcloud_problems(
        e, f"environments/{env}/inventory/environment.yml",
        {h: v.get("mainbus_node_ip", v.get("ansible_host", "")) for h, v in _nodes.items()}, _pa,
        {h: v.get("ansible_host", "") for h, v in _nodes.items()})
    check(not _problems, f"{env}: mainbus up's hcloud judgement finds nothing {_problems or ''}")
    check(not [k for k in LIBVIRT_ONLY if k in e]
          and set(e.get("network") or {}) <= {"encrypt_pod_traffic", "service_cidr", "pod_cidr"},
          f"{env}: none of libvirt's keys (api_vip, loadbalancer, libvirt, network.cidr and .gateway)")
    check(all(v.get("mainbus_node_ip") and v.get("ansible_host") for v in _nodes.values()) and len(_nodes) == 3,
          f"{env}: three nodes, each with its private mainbus_node_ip and, from provider.yml, its ansible_host")

# An aws environment (ADR-0046): the judgement mainbus up's preflight makes
# (mainbus_aws_problems, ansible/filter_plugins/mainbus_aws.py, whose cases
# are in tests/aws_env), on the committed files as for hcloud above; before
# mainbus reserve wrote its provider.yml the same judgement waits for it.
# None of libvirt's keys and none of hcloud's: one provider section.
_aws_spec = importlib.util.spec_from_file_location("mainbus_aws_filters",
                                                   ROOT / "ansible/filter_plugins/mainbus_aws.py")
AWS_FILTERS = importlib.util.module_from_spec(_aws_spec)
_aws_spec.loader.exec_module(AWS_FILTERS)
AWS_RESERVED = [e for e in AWS_ENVS if (DATA_ROOT / "environments" / e / "inventory/provider.yml").is_file()]
check(not SAMPLES or AWS_SAMPLE in AWS_RESERVED,
      f"environments/{AWS_SAMPLE} has its provider.yml (not reserved: {sorted(set(AWS_ENVS) - set(AWS_RESERVED))})")
for env in AWS_RESERVED:
    e = env_file(env)["all"]["vars"]["mainbus_env"]
    _nodes = nodes_of(env)
    _pa = ((provider_file(env).get("all") or {}).get("vars") or {}).get("mainbus_provider_addresses") or {}
    _problems = AWS_FILTERS.mainbus_aws_problems(
        e, f"environments/{env}/inventory/environment.yml",
        {h: v.get("mainbus_node_ip", v.get("ansible_host", "")) for h, v in _nodes.items()}, _pa,
        {h: v.get("ansible_host", "") for h, v in _nodes.items()}, env)
    check(not _problems, f"{env}: mainbus up's aws judgement finds nothing {_problems or ''}")
    check(not [k for k in LIBVIRT_ONLY + ("hcloud",) if k in e]
          and set(e.get("network") or {}) <= {"encrypt_pod_traffic", "service_cidr", "pod_cidr"},
          f"{env}: none of libvirt's or hcloud's keys (api_vip, loadbalancer, libvirt, hcloud, network.cidr and"
          " .gateway)")
    _pv = ((provider_file(env).get("all") or {}).get("vars") or {}).get("mainbus_provider_aws") or {}
    check(all(v.get("mainbus_node_ip") and v.get("ansible_host") and v.get("mainbus_node_eni")
              and v.get("mainbus_node_allocation_id") for v in _nodes.values())
          and len(_nodes) == int(e["aws"]["nodes"])
          and str(_pv.get("vpn_allocation_id", "")).startswith("eipalloc-"),
          f"{env}: aws.nodes nodes, each with its private mainbus_node_ip and, from provider.yml, its ansible_host,"
          " network interface and Elastic IP allocation; the VPN's allocation in provider.yml")

# Stage prod (ADR-0027;
# https://docs.hardstaq.com/mainbus/environments.html#stage-prod): the
# judgement mainbus up makes (mainbus_stage_problems, the same filters;
# tests/stage has its cases), here on the committed files and with nothing
# accepted, since an -e flag accepts a clause for one run, never in Git: a
# prod in Git has at least 3 Longhorn replicas (2 on hcloud) and 2 KubeVirt
# infra replicas where it runs the VM component, its host firewall on, and
# SSH open to the internet only with firewall.open_accepted. And the
# maintenance section's shape (mainbus_maintenance_problems, ADR-0032)
# wherever there is one.
for env in ALL_ENVS:
    e = env_file(env)["all"]["vars"]["mainbus_env"]
    _f = f"environments/{env}/inventory/environment.yml"
    _stage = e.get("stage", "prod")
    _p = (ENV_FILTERS.mainbus_stage_problems(e, _f, _stage, next((p for p in CLOUDS if p in e), "libvirt"),
                                             env in ENVS and vm_component(env), {})
          + ENV_FILTERS.mainbus_maintenance_problems(e, _f))
    check(not _p, f"{env}: nothing its stage ({_stage}) forbids, and a valid maintenance window if any {_p or ''}")

# Which code each stage runs (ADR-0040;
# https://docs.hardstaq.com/mainbus/environments.html#which-code-each-stage-runs):
# the judgement mainbus up makes (mainbus_code_problems, the same filters;
# tests/stage has its cases), on the committed files: the FluxInstance
# syncs a branch of the environment repository, and the code's ref is one
# the stage may run (on prod the certified release's tag). Every
# environment names its code (code.url and code.ref): the single-source
# mode left with the environments in the code repository (ADR-0040,
# "Migration", step 6).
for env in ALL_ENVS:
    e = env_file(env)["all"]["vars"]["mainbus_env"] or {}
    _f = f"environments/{env}/inventory/environment.yml"
    _stage = e.get("stage", "prod")
    _rel = ROOT / "releases" / f"{e.get('release')}.yaml"
    _status = str((yaml.safe_load(_rel.read_text()) or {}).get("status") or "") if _rel.is_file() else ""
    _code = e.get("code") if isinstance(e.get("code"), dict) else {}
    check(bool(_code.get("url")) and bool(_code.get("ref")),
          f"{env}: environment.yml names its code, code.url and code.ref (two sources, ADR-0040) {_code or ''}")
    _p = ENV_FILTERS.mainbus_code_problems(e, _f, _stage, _code.get("ref", ""), _status)
    check(not _p, f"{env}: its Git refs are ones its stage ({_stage}) may run {_p or ''}")

# Two sources (ADR-0040, layouts/README.md): every environment has
# clusters/<env>/ of two files, kustomization.yaml listing platform.yaml
# (and secrets/), and platform.yaml declares the code's GitRepository
# mainbus and the Kustomization platform on its provider's layout.
_LAYOUT_OF = {"libvirt": "./layouts/libvirt", "hcloud": "./layouts/hcloud", "aws": "./layouts/aws"}
for env in ENVS:
    _cdir = DATA_ROOT / "clusters" / env
    _pf = _cdir / "platform.yaml"
    e = env_file(env)["all"]["vars"]["mainbus_env"]
    _docs = {(d.get("kind"), (d.get("metadata") or {}).get("name")): d
             for d in (yaml.safe_load_all(_pf.read_text()) if _pf.is_file() else []) if isinstance(d, dict)}
    _k = yaml.safe_load((_cdir / "kustomization.yaml").read_text()) or {} if (_cdir / "kustomization.yaml").is_file() else {}
    _extra = sorted(p.name for p in _cdir.iterdir() if p.name not in ("kustomization.yaml", "platform.yaml", "secrets",
                                                                      "README.md"))
    check(_k.get("resources") == ["platform.yaml"] and not _extra and set(_docs) == {("GitRepository", "mainbus"),
                                                                                    ("Kustomization", "platform")},
          f"{env}: clusters/{env} holds kustomization.yaml listing platform.yaml, and"
          f" platform.yaml the GitRepository mainbus and the Kustomization platform, nothing else"
          f" ({sorted(_docs)}, other files: {_extra})")
    _gr = (_docs.get(("GitRepository", "mainbus")) or {})
    _grs = _gr.get("spec") or {}
    check(_gr.get("apiVersion") == "source.toolkit.fluxcd.io/v1"
          and (_gr.get("metadata") or {}).get("namespace") == "flux-system"
          and _grs.get("url") == "${mainbus_code_url}" and _grs.get("ref") == {"name": "${mainbus_code_ref}"}
          and _grs.get("secretRef") == {"name": "mainbus-code"} and _grs.get("interval")
          and [ln.strip() for ln in str(_grs.get("ignore", "")).splitlines() if ln.strip()]
          == ["/*", "!/platform/", "!/layouts/"],
          f"{env}: the GitRepository mainbus reads ${{mainbus_code_url}} at ${{mainbus_code_ref}} (the ConfigMap's)"
          " with the Secret mainbus-code, and fetches only platform/ and layouts/")
    _pk = (_docs.get(("Kustomization", "platform")) or {})
    _pks = _pk.get("spec") or {}
    _want_components = ["../components/vms"] if vm_component(env) else []
    check(_pk.get("apiVersion") == "kustomize.toolkit.fluxcd.io/v1"
          and (_pk.get("metadata") or {}).get("namespace") == "flux-system"
          and _pks.get("sourceRef") == {"kind": "GitRepository", "name": "mainbus"}
          and _pks.get("path") == _LAYOUT_OF.get(provider_of(env))
          and list(_pks.get("components") or []) == _want_components
          and _pks.get("prune") is True and _pks.get("deletionPolicy") == "Orphan"
          and _pks.get("postBuild") == SUBSTITUTE_FROM and _pks.get("retryInterval") == "1m"
          and not {"wait", "healthChecks", "decryption", "dependsOn", "patches"} & set(_pks),
          f"{env}: the Kustomization platform applies {_LAYOUT_OF.get(provider_of(env))} of the code"
          f" (components {_want_components}), prunes, orphans what it applied when it goes"
          " (deletionPolicy: Orphan), substitutes from mainbus-environment only and retries after 1m;"
          " no spec.patches, which a CPU limit of the sizing section adds (ADR-0044)")
    check(str((e.get("code") or {}).get("url", "")).rstrip("/").removesuffix(".git")
          != str((e.get("flux_sync") or {}).get("url", "")).rstrip("/").removesuffix(".git"),
          f"{env}: flux_sync.url names the environment repository, not the code's code.url")

# mainbus_interface_of (the same filters): which interface of a node holds
# its private address, from facts shaped like Ansible's network subset
# (interface names with - and . turned into _ as fact keys).
_facts = {"interfaces": ["lo", "eth0", "enp7s0", "br-x"],
          "lo": {"device": "lo", "ipv4": {"address": "127.0.0.1"}},
          "eth0": {"device": "eth0", "ipv4": {"address": "203.0.113.11"}},
          "enp7s0": {"device": "enp7s0", "ipv4": {"address": "10.0.1.11"}},
          "br_x": {"device": "br-x", "ipv4": {"address": "192.0.2.1"},
                   "ipv4_secondaries": [{"address": "10.0.1.99"}]}}
_iface = ENV_FILTERS.mainbus_interface_of
check(_iface(_facts, "10.0.1.11") == "enp7s0" and _iface(_facts, "10.0.1.99") == "br-x"
      and _iface(_facts, "10.0.1.12") == "" and _iface({}, "10.0.1.11") == "" and _iface(None, "10.0.1.11") == ""
      and _iface(_facts, "") == ""
      and _iface({**_facts, "eth0": {"device": "eth0", "ipv4": {"address": "10.0.1.11"}}}, "10.0.1.11") == "",
      "mainbus_interface_of names the one interface holding an address (primary or secondary), '' for none, "
      "for two, or without facts")

# Every component Kustomization substitutes from the ConfigMap and nothing
# else (no inline values); Kustomizations applying decrypted Secrets do not
# substitute at all, so a generated value can never be rewritten.
for env in ENVS:
    for fk in sorted((FLUX / env).glob("*.yaml")):
        for doc in substituted(fk):
            if isinstance(doc, dict) and doc.get("kind") == "Kustomization" and "spec" in doc:
                path = doc["spec"]["path"].removeprefix("./")
                if path.startswith("platform/"):
                    check(doc["spec"].get("postBuild") == SUBSTITUTE_FROM,
                          f"{shown(fk)} substitutes from mainbus-environment only")
                elif path.startswith(f"clusters/{env}/secrets/"):
                    check("postBuild" not in doc["spec"], f"{shown(fk)} (decrypted Secrets) does not substitute")
# A failed reconciliation is retried after retryInterval, which defaults to
# interval (30m). A first install can lose 30 minutes to one
# webhook call refused while a server's supervisor was not yet listening;
# every Kustomization retries after a minute instead.
for env in ENVS:
    for fk in sorted((FLUX / env).glob("*.yaml")):
        for doc in substituted(fk):
            if isinstance(doc, dict) and doc.get("kind") == "Kustomization" and "spec" in doc:
                check(doc["spec"].get("retryInterval") == "1m",
                      f"{shown(fk)} retries a failed reconciliation after 1m")
# <<< Environments <<<

# Platform manifests (applied by Flux, not rendered by Ansible): every YAML
# parses, every Kustomize resource exists, and pinned versions match the
# release file, which is the bill of materials (ADR-0009).
# The release the rendered environment runs, not whichever file a glob
# returns first once a second release exists (without a libvirt render, the
# first environment's of the data root that has one, else the last file).
_release_env = RENDERED_ENV if LV else next((e for e in ENVS if env_file(e)["all"]["vars"]["mainbus_env"].get("release")), None)
_release_name = (env_file(_release_env)["all"]["vars"]["mainbus_env"]["release"] if _release_env
                 else sorted(p.stem for p in (ROOT / "releases").glob("v*.yaml"))[-1])
release = yaml.safe_load((ROOT / "releases" / f"{_release_name}.yaml").read_text())
for kfile in sorted([*(ROOT / "platform").glob("*/kustomization.yaml"), *(DATA_ROOT / "clusters").glob("*/kustomization.yaml"),
                     *(ROOT / "layouts").rglob("kustomization.yaml"), *FLUX.glob("*/kustomization.yaml")]):
    k = yaml.safe_load(kfile.read_text())
    missing = [r for r in k.get("resources", []) if not (kfile.parent / r).exists()]
    check(not missing, f"{shown(kfile)} resources exist {missing or ''}")
    for r in k.get("resources", []):
        if (kfile.parent / r).is_file():
            list(yaml.safe_load_all((kfile.parent / r).read_text()))
# A secrets directory whose files are all declared but not generated yet
# (mainbus secrets-init, which the operator runs) exists only once they are.
_declared_dirs = set()
for _env_dir in ENV_DIRS:
    _typed = [_e for _f in sorted((_env_dir / "inventory/group_vars").rglob("*.yml"))
              for _e in (yaml.safe_load(_f.read_text()) or {}).get("mainbus_typed_secrets", [])]
    for _e in generated_secrets(_env_dir.name) + _typed:
        _declared_dirs.add(f"clusters/{_env_dir.name}/secrets/{Path(_e['file']).parent}")
for fk in sorted(FLUX.glob("*/*.yaml")):
    for doc in substituted(fk):
        if doc and doc.get("kind") == "Kustomization" and "spec" in doc:
            path = doc["spec"]["path"]
            check(flux_path(doc).is_dir() or path.removeprefix("./") in _declared_dirs,
                  f"{shown(fk)} points at existing {path}")

# Every entry in the release file with a platform_dir must match the chart
# version pinned in that directory's HelmRelease(s), and every platform
# directory with a HelmRelease must be in the release file.
def pinned(node):
    if isinstance(node, dict):
        if "platform_dir" in node:
            yield node
        for v in node.values():
            yield from pinned(v)

entries = {e["platform_dir"]: e for e in pinned(release)}
for d in sorted(p for p in (ROOT / "platform").iterdir() if p.is_dir()):
    docs = [doc for f in sorted(d.glob("*.yaml")) for doc in yaml.safe_load_all(f.read_text()) if doc]
    releases = [doc for doc in docs if doc.get("kind") == "HelmRelease"]
    if not releases:
        continue
    entry = entries.get(d.name)
    check(entry is not None, f"platform/{d.name} is in the release file")
    if not entry:
        continue
    # A chart from a HelmRepository pins spec.chart.spec.version; one from an
    # OCIRepository (spec.chartRef) pins the OCIRepository's tag and digest.
    oci = {doc["metadata"]["name"]: doc for doc in docs if doc.get("kind") == "OCIRepository"}
    versions, digests = set(), set()
    for r in releases:
        ref = r["spec"].get("chartRef")
        if ref:
            src = oci.get(ref["name"]) if ref.get("kind") == "OCIRepository" else None
            check(src is not None, f"platform/{d.name} HelmRelease {r['metadata']['name']} chartRef is an "
                                   "OCIRepository in the same directory")
            if src:
                versions.add(str(src["spec"]["ref"].get("tag")))
                digests.add(str(src["spec"]["ref"].get("digest")))
        else:
            versions.add(str(r["spec"]["chart"]["spec"]["version"]))
    check(versions == {str(entry["chart_version"])},
          f"platform/{d.name} chart version {sorted(versions)} matches the release file ({entry['chart_version']})")
    if digests:
        check(digests == {f"sha256:{entry.get('chart_digest')}"},
              f"platform/{d.name} OCI chart digest matches the release file (chart_digest)")
    # An image pinned by digest in the values must be the release file's
    # (image.digest, or global.image.digest for charts such as authentik's;
    # a chart without a digest value takes it in the tag, tag@sha256:...). So
    # must a tag: an image newer than the chart's own names it.
    for r in releases:
        values = r["spec"].get("values") or {}
        img = values.get("image") or (values.get("global") or {}).get("image") or {}
        img = img if isinstance(img, dict) else {}
        tag, _, in_tag = str(img.get("tag") or "").partition("@")
        digest = img.get("digest") or in_tag
        if digest:
            check(str(entry.get("image", "")).endswith("@" + digest),
                  f"platform/{d.name} image digest matches the release file (image)")
        if digest and tag:
            pinned = str(entry.get("image", "")).partition("@")[0].rpartition(":")[2]
            check(pinned in (tag, tag + "-rootless"), f"platform/{d.name} image tag matches the release file (image)")

# PostgreSQL operand images are pinned in the release file too (ADR-0009):
# every CloudNativePG Cluster under platform/ runs exactly that image.
pg_image = release.get("db", {}).get("postgresql", {}).get("image")
for f in sorted((ROOT / "platform").rglob("*.yaml")):
    for doc in yaml.load_all(f.read_text(), Loader=TaggedLoader):
        if doc and doc.get("kind") == "Cluster" and doc.get("apiVersion", "").startswith("postgresql.cnpg.io/"):
            if "storage" not in doc.get("spec", {}):
                continue  # a patch (every real Cluster declares storage)
            check(doc["spec"].get("imageName") == pg_image,
                  f"{shown(f)} Cluster image matches the release file (db.postgresql.image)")
# And every PgBouncer a CloudNativePG Pooler runs (db.pgbouncer.image).
pgb_image = release.get("db", {}).get("pgbouncer", {}).get("image")
_poolers_seen = 0
for f in sorted((ROOT / "platform").rglob("*.yaml")):
    for doc in yaml.load_all(f.read_text(), Loader=TaggedLoader):
        if doc and doc.get("kind") == "Pooler" and doc.get("apiVersion", "").startswith("postgresql.cnpg.io/"):
            _poolers_seen += 1
            check(bool(pgb_image) and doc["spec"]["pgbouncer"].get("image") == pgb_image,
                  f"{shown(f)} Pooler image matches the release file (db.pgbouncer.image)")
check(_poolers_seen >= 1, "platform/ has a CloudNativePG Pooler, so the PgBouncer pin above is checked")

# The edge: the DNS wildcard points at Traefik's address (in the pool, see
# above); Traefik's Service asks kube-vip for that address, and its health
# check waits for it, both as substituted by Flux.
if LV:
    ingress = FLUX_VARS[RENDERED_ENV]["ingress_ip"]
    check(ingress_ip == ingress, f"the network's wildcard points at Traefik's address ({ingress})")
    traefik_ks = cluster_spec(RENDERED_ENV, "traefik")
# The platform database's health: a node down leaves the third instance Pending (required
# anti-affinity) and CloudNativePG's Ready False; db must stay healthy
# with the primary and one replica, or every Kustomization depending on it
# stops. No CEL library in the repository: this expression
# uses only has(), &&, ==, >= and one ternary, translated to Python here.
def _cel_eval(expr, obj):
    py = re.sub(r"\(([^()?]+) \? ([^():]+) : ([^()]+)\)", r"((\2) if (\1) else (\3))", " ".join(expr.split()))
    py = re.sub(r"has\((\w+)\.(\w+)\)", r"('\2' in \1)", py)
    py = re.sub(r"\b(status|spec)\.(\w+)", r"\1['\2']", py).replace("&&", " and ")
    return bool(eval(py, {}, {"status": obj.get("status", {}), "spec": obj.get("spec", {})}))
if LV:
    _ref_ks = cluster_spec(RENDERED_ENV, "db", substitute=False)
    _ref_expr = next((e["current"] for e in _ref_ks.get("healthCheckExprs", []) if e.get("kind") == "Cluster"), "")
_p = {"currentPrimary": "platform-1", "targetPrimary": "platform-1"}
_ref_cases = [
    ("2 of 3 ready, one node down", {"spec": {"instances": 3}, "status": {**_p, "readyInstances": 2}}, True),
    ("3 of 3 ready", {"spec": {"instances": 3}, "status": {**_p, "readyInstances": 3}}, True),
    ("only the primary of 3", {"spec": {"instances": 3}, "status": {**_p, "readyInstances": 1}}, False),
    ("a switchover under way", {"spec": {"instances": 3}, "status": {"currentPrimary": "platform-1", "targetPrimary": "platform-2", "readyInstances": 3}}, False),
    ("bootstrapping, no status yet", {"spec": {"instances": 3}, "status": {}}, False),
    ("one instance, ready", {"spec": {"instances": 1}, "status": {**_p, "readyInstances": 1}}, True),
]
if LV:
    _ref_bad = [n for n, o, want in _ref_cases if _cel_eval(_ref_expr, o) != want] if _ref_expr else ["no expression"]
    check(not _ref_bad and "Ready" not in _ref_expr,
          f"db is healthy with its primary and one replica, so a node down does not hold GitOps ({_ref_bad})")
    check(bool(traefik_ks.get("healthCheckExprs"))
          and all(f"'{ingress}'" in e["current"] for e in traefik_ks["healthCheckExprs"]),
          "Traefik health check waits for that address")
hcc = yaml.safe_load((ROOT / "platform/traefik/helmchartconfig.yaml").read_text())
check((hcc["metadata"]["name"], hcc["metadata"]["namespace"]) == ("rke2-traefik", "kube-system"),
      "HelmChartConfig targets RKE2's rke2-traefik chart")
tv = yaml.safe_load(hcc["spec"]["valuesContent"])
# MainBusAuthentikSignInSlow
# (https://docs.hardstaq.com/mainbus/alerts.html) reads the bucket
# le="0.3" of Traefik's request durations: the chart's default buckets
# (0.1, 0.3, 1.2, 5), so neither layout sets its own.
_tr_hcloud = yaml.safe_load(yaml.safe_load((ROOT / "platform/traefik/hcloud/helmchartconfig.yaml").read_text())
                            ["spec"]["valuesContent"])
check(all("buckets" not in (((v.get("metrics") or {}).get("prometheus")) or {}) for v in (tv, _tr_hcloud))
      and 'le="0.3"' in (ROOT / "platform/monitoring-alerts/rules.yaml").read_text(),
      "Traefik keeps its default latency buckets in both layouts, the 0.3 s one MainBusAuthentikSignInSlow reads")
check(tv["service"]["spec"]["type"] == "LoadBalancer"
      and tv["service"]["annotations"]["kube-vip.io/loadbalancerIPs"] == "${ingress_ip}",
      "Traefik Service is a LoadBalancer with its address from kube-vip's annotation")
check(tv["ingressClass"]["name"] == "traefik", "ingress class is traefik")
# The web entrypoint only redirects (every request, permanently, to https),
# and no Ingress names it (exposure maps to websecure and vpn only), so no
# tool is served over plain HTTP, from the internet or through the VPN.
check(tv["ports"]["web"]["http"] == {"redirections": {"entryPoint": {"to": "websecure", "scheme": "https",
                                                                      "permanent": True}}}
      and not any("web" in v.split(",") for v in EXPOSURE_ENTRYPOINTS.values()),
      "HTTP redirects to HTTPS and serves nothing else")

# Git over HTTPS only (ADR-0038): Forgejo's SSH is
# off, its built-in server not
# started, and the chart's ssh Service (which chart 17.3.1 renders whatever
# the values say) deleted by a postRenderer patch. No address, no name in
# the network's DNS for it, no Flux variable.
if LV:
    hosts = {n.text: h.get("ip") for h in network.findall("dns/host") for n in h.findall("hostname")}
    domain = FLUX_VARS[RENDERED_ENV]["mainbus_domain"]
    check(f"ssh.git.{domain}" not in hosts and not [k for k in FLUX_VARS[RENDERED_ENV] if k.startswith("forgejo_ssh")],
          f"no Git over SSH name in the network's DNS and no forgejo_ssh Flux variable ({sorted(hosts)})")
fj_doc = next(d for d in yaml.safe_load_all((ROOT / "platform/forgejo/helmrelease.yaml").read_text())
              if d and d.get("kind") == "HelmRelease")
fj_hr = fj_doc["spec"]["values"]
fj_srv = fj_hr["gitea"]["config"]["server"]
check(fj_srv["DOMAIN"] == "${forgejo_host}" and fj_srv["ROOT_URL"] == "https://${forgejo_host}/"
      and fj_srv.get("DISABLE_SSH") is True and fj_srv.get("START_SSH_SERVER") is False
      and not {"SSH_DOMAIN", "SSH_PORT", "SSH_LISTEN_PORT", "SSH_SERVER_USE_PROXY_PROTOCOL"} & set(fj_srv)
      and "ssh" not in (fj_hr.get("service") or {}),
      "Forgejo: DOMAIN and ROOT_URL from ${forgejo_host}, DISABLE_SSH, its SSH server not started, no ssh "
      "Service values")
fj_ssh_patches = [pt for r in fj_doc["spec"].get("postRenderers") or [] for pt in (r.get("kustomize") or {}).get("patches") or []
                  if (pt.get("target") or {}).get("name") == "forgejo-ssh"]
check(len(fj_ssh_patches) == 1 and fj_ssh_patches[0]["target"] == {"kind": "Service", "name": "forgejo-ssh"}
      and yaml.safe_load(fj_ssh_patches[0]["patch"]) == {"$patch": "delete", "apiVersion": "v1", "kind": "Service",
                                                        "metadata": {"name": "forgejo-ssh"}},
      "Forgejo: one postRenderer patch deletes the chart's ssh Service forgejo-ssh")
# Git in flight (platform/forgejo/README.md, "Git in flight"): a second
# Ingress for the Git smart HTTP paths only, on the chart Ingress's host,
# certificate and Service; a header set to one value puts every request in
# one bucket, then inFlightReq counts it. The order of the two matters.
fj_git = {(d["kind"], d["metadata"]["name"]): d
          for d in yaml.safe_load_all((ROOT / "platform/forgejo/git-limit.yaml").read_text()) if d}
fj_git_ing = fj_git.get(("Ingress", "forgejo-git"), {})
fj_git_ann = fj_git_ing.get("metadata", {}).get("annotations") or {}
fj_git_paths = [p for r in (fj_git_ing.get("spec") or {}).get("rules", []) for p in r["http"]["paths"]]
fj_git_re = fj_git_paths[0]["path"] if len(fj_git_paths) == 1 else "^$"
check("git-limit.yaml" in yaml.safe_load((ROOT / "platform/forgejo/kustomization.yaml").read_text())["resources"]
      and fj_git_ann.get("traefik.ingress.kubernetes.io/router.pathmatcher") == "PathRegexp"
      and fj_git_ann.get("traefik.ingress.kubernetes.io/router.middlewares")
      == "mainbus-forgejo-forgejo-git-bucket@kubernetescrd,mainbus-forgejo-forgejo-git-limit@kubernetescrd"
      and len(fj_git_paths) == 1 and fj_git_paths[0].get("pathType") == "ImplementationSpecific"
      and fj_git_paths[0]["backend"]["service"] == {"name": "forgejo-http", "port": {"name": "http"}}
      and fj_git_ing["spec"].get("tls") == [{"secretName": s["secretName"], "hosts": s["hosts"]}
                                            for s in fj_hr["ingress"]["tls"]]
      and all(re.search(fj_git_re, p) for p in ("/o/r.git/info/refs", "/o/r/info/refs", "/o/r.git/git-upload-pack",
                                                "/o/r/git-receive-pack"))
      and not any(re.search(fj_git_re, p) for p in ("/user/events", "/o/r", "/o/r/info/lfs/objects/batch",
                                                    "/api/v1/repos/o/r", "/v2/o/i/blobs/uploads/", "/assets/x.js")),
      "Forgejo: the Ingress forgejo-git takes info/refs, git-upload-pack and git-receive-pack (with and without "
      ".git) and nothing else (not /user/events, LFS, the API, the registry), on the chart Ingress's certificate, "
      "through forgejo-git-bucket then forgejo-git-limit")
fj_git_lim = ((fj_git.get(("Middleware", "forgejo-git-limit")) or {}).get("spec") or {}).get("inFlightReq") or {}
fj_git_hdr = (fj_git_lim.get("sourceCriterion") or {}).get("requestHeaderName")
check(fj_git_lim.get("amount") == 16 and set(fj_git_lim.get("sourceCriterion") or {}) == {"requestHeaderName"}
      and ((fj_git.get(("Middleware", "forgejo-git-bucket")) or {}).get("spec") or {})
      == {"headers": {"customRequestHeaders": {fj_git_hdr: "forgejo"}}},
      "Forgejo: at most 16 Git requests in flight per Traefik pod, counted in one bucket (a header the first "
      "Middleware sets for every request), not per client address or Host spelling")
# Placement (platform/forgejo/README.md, "Configuration choices"): soft only.
fj_aff = fj_hr.get("affinity") or {}
check(set(fj_aff) == {"podAntiAffinity"} and set(fj_aff["podAntiAffinity"]) == {
          "preferredDuringSchedulingIgnoredDuringExecution"}
      and fj_aff["podAntiAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"] == [
          {"weight": 100, "podAffinityTerm": {
              "topologyKey": "kubernetes.io/hostname", "namespaces": ["mainbus-db"],
              "labelSelector": {"matchLabels": {"cnpg.io/cluster": "platform", "cnpg.io/instanceRole": "primary"}}}}],
      "Forgejo: a preferred (soft) anti-affinity against the platform database's primary by hostname, weight 100, "
      "nothing required")

# >>> Exposure and the VPN entrypoint (ADR-0026, platform/traefik/README.md) >>>
# Traefik has a second entrypoint, vpn: no host port, not on the public
# LoadBalancer, published only by the ClusterIP Service traefik-vpn at a
# pinned address, and admitted by a NetworkPolicy only from the VPN gateway's
# namespace, the pods that call authentik in the cluster and customer namespaces
# (the boundary's exception vpn-entrypoint). Every platform Ingress
# names its entrypoints from its component's exposure variable, and CoreDNS
# answers every platform hostname with traefik-vpn's address.
TRAEFIK_LABELS = {"app.kubernetes.io/name": "rke2-traefik",
                  "app.kubernetes.io/instance": "rke2-traefik-kube-system"}
ENTRYPOINTS = "traefik.ingress.kubernetes.io/router.entrypoints"


def platform_ingresses():
    """Every Ingress under platform/: (component, where, annotations, hosts).
    The component is the platform directory, with _ for -, which is also its
    exposure key. Plain Ingress manifests, and every enabled `ingress` section
    of a HelmRelease's values."""
    def sections(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "ingress" and isinstance(v, dict) and v.get("enabled") is True:
                    yield ".".join(path + [k]), v
                yield from sections(v, path + [str(k)])
        elif isinstance(node, list):
            for v in node:
                yield from sections(v, path)

    for f in sorted((ROOT / "platform").rglob("*.yaml")):
        component = f.relative_to(ROOT / "platform").parts[0].replace("-", "_")
        for doc in yaml.load_all(f.read_text(), Loader=TaggedLoader):
            if not isinstance(doc, dict):
                continue
            where = f"{shown(f)} {doc.get('kind')} {doc.get('metadata', {}).get('name')}"
            if doc.get("kind") == "Ingress":
                yield (component, where, doc["metadata"].get("annotations") or {},
                       [r["host"] for r in doc["spec"].get("rules", [])])
            elif doc.get("kind") == "HelmRelease":
                for path, ing in sections(doc["spec"].get("values") or {}, []):
                    yield (component, f"{where} {path}", ing.get("annotations") or {},
                           [h if isinstance(h, str) else h["host"] for h in ing.get("hosts", [])])


INGRESSES = list(platform_ingresses())
EXPOSED = sorted({c for c, *_ in INGRESSES})
check({"authentik", "forgejo", "headlamp", "monitoring_metrics", "vaultwarden"} <= set(EXPOSED),
      f"the platform Ingresses are found: authentik, Forgejo, Headlamp, Grafana, Vaultwarden ({EXPOSED})")
for component, where, _, ing_hosts in INGRESSES:
    check(ing_hosts == [f"${{{component}_host}}"],
          f"{where}: host is ${{{component}_host}}, from mainbus_hostnames.{component} ({ing_hosts})")
# The certificates the Ingresses serve (platform/<component>/certificate/).
for f in sorted((ROOT / "platform").glob("*/certificate/*.yaml")):
    component = f.relative_to(ROOT / "platform").parts[0].replace("-", "_")
    for doc in yaml.safe_load_all(f.read_text()):
        if isinstance(doc, dict) and doc.get("kind") == "Certificate":
            check(doc["spec"].get("dnsNames") == [f"${{{component}_host}}"],
                  f"{shown(f)}: dnsNames is ${{{component}_host}} ({doc['spec'].get('dnsNames')})")
# The root and the intermediate are name-constrained to DNS <domain>, no IP
# address (ADR-0030, "Name constraints"): a certificate of mainbus-ca for
# anything else would not verify. So the platform's certificates of it are
# the ones above and the Ingresses' (ingress-shim), DNS names only, and
# every platform hostname is under the domain.
_mca_certs = [(f, d) for top in ("platform", "clusters", "layouts") for f in sorted(tree(top).rglob("*.yaml"))
              for d in yaml.load_all(f.read_text(), Loader=TaggedLoader)
              if isinstance(d, dict) and d.get("kind") == "Certificate"
              and (d.get("spec") or {}).get("issuerRef", {}).get("name") == "mainbus-ca"]
check(_mca_certs and all(f.parent.name == "certificate" and f.parts[-4] == "platform" for f, _ in _mca_certs)
      and all(set(d["spec"]) == {"secretName", "dnsNames", "issuerRef"} for _, d in _mca_certs),
      "every Certificate of mainbus-ca in the repository is under platform/<component>/certificate/ and names DNS "
      f"names only (no IP, URI, email, common name or CA), as the CA's name constraints require "
      f"{[str(shown(f)) for f, d in _mca_certs if set(d['spec']) != {'secretName', 'dnsNames', 'issuerRef'}]}")
_mca_ingresses = [(w, a) for _, w, a, _ in INGRESSES if a.get("cert-manager.io/cluster-issuer") == "mainbus-ca"]
check(_mca_ingresses and all(not any(k.startswith("cert-manager.io/") and k != "cert-manager.io/cluster-issuer"
                                     for k in a) for _, a in _mca_ingresses),
      f"the Ingresses of mainbus-ca ({len(_mca_ingresses)}) set no other cert-manager annotation (no IP, URI or "
      "email SAN, no common name)")
for env in ENVS:
    _mca_dom = FLUX_VARS[env]["mainbus_domain"]
    _mca_out = {k: v for k, v in FLUX_VARS[env].items()
                if k.endswith("_host") and k[:-5] in HOSTNAMES and not str(v).endswith("." + _mca_dom)}
    check(not _mca_out,
          f"{env}: every platform hostname is under {_mca_dom}, inside the CA's name constraints {_mca_out or ''}")
# The constraints themselves are tests/mainbus_ca's (mainbus test --suite mainbus_ca).
check(GROUP_VARS_ALL["mainbus_ca_script_env"].get("MAINBUS_DOMAIN") == "{{ mainbus_domain }}",
      "mainbus up gives mainbus-ca.sh the environment's domain, the one its CAs are name-constrained to")
for component, where, annotations, _ in INGRESSES:
    check(annotations.get(ENTRYPOINTS) == f"${{{component}_entrypoints}}",
          f"{where}: entrypoints annotation is ${{{component}_entrypoints}}, from exposure.{component} "
          f"({annotations.get(ENTRYPOINTS)})")
# No route around the annotation: Traefik's own route CRDs are not used by
# the platform.
crd_routes = [f"{shown(f)} {d.get('kind')}" for f in sorted((ROOT / "platform").rglob("*.yaml"))
              for d in yaml.load_all(f.read_text(), Loader=TaggedLoader)
              if isinstance(d, dict) and d.get("apiVersion", "").startswith("traefik.")
              and (d.get("kind", "").startswith("IngressRoute") or d.get("kind", "").startswith("ServersTransport"))]
check(not crd_routes, f"no IngressRoute or ServersTransport under platform/ {crd_routes or ''}")

for env in ENVS:
    exposure = env_file(env)["all"]["vars"]["mainbus_env"].get("exposure")
    check(isinstance(exposure, dict) and sorted(exposure) == EXPOSED,
          f"{env}: environment.yml has exposure.<component> for exactly the components with an Ingress "
          f"({sorted(exposure or {})} vs {EXPOSED})")
    exposure = exposure if isinstance(exposure, dict) else {}
    bad = {k: v for k, v in exposure.items() if v not in EXPOSURE_ENTRYPOINTS}
    check(not bad, f"{env}: every exposure value is vpn or public {bad or ''}")
    # ADR-0026: authentik is VPN-only, always.
    check(exposure.get("authentik") == "vpn", f"{env}: exposure.authentik is vpn ({exposure.get('authentik')})")
    check(FLUX_VARS[env].get("authentik_entrypoints") == "vpn",
          f"{env}: authentik's Ingress gets entrypoints vpn only")

# Traefik's values: the vpn entrypoint, the defaults, and what stays as it was.
tp = tv["ports"]
vpn_port = tp.get("vpn") or {}
check(isinstance(vpn_port.get("port"), int) and vpn_port.get("hostPort") is None
      and vpn_port.get("expose") == {"default": False}
      and (vpn_port.get("http") or {}).get("tls", {}).get("enabled") is True,
      "Traefik entrypoint vpn: a container port with TLS, no hostPort, not on the LoadBalancer Service")
check(tp.get("websecure", {}).get("asDefault") is True and vpn_port.get("asDefault") is True
      and not tp.get("web", {}).get("asDefault") and set(tp) == {"web", "websecure", "vpn"},
      "an Ingress without the annotation (a customer's) gets websecure and vpn; web, websecure and metrics "
      "keep the chart's ports, host ports and Service exposure")
check(set(tp.get("websecure", {})) == {"asDefault"} and set(tp.get("web", {})) == {"http"},
      "websecure and web change nothing but asDefault and the redirect")
check("additionalServices" not in tv["service"], "the chart creates no second Service (traefik-vpn is ours)")
prov = tv.get("providers") or {}
check(prov.get("kubernetesCRD", {}).get("allowCrossNamespace") is False
      and prov.get("kubernetesCRD", {}).get("allowExternalNameServices") is False
      and prov.get("kubernetesIngress", {}).get("allowExternalNameServices") is False,
      "Traefik: allowCrossNamespace and ExternalName Services off, explicitly")
# Customers' admin role must never get Traefik's CRDs: an IngressRoute could
# name a platform host past the Ingress policy, and a TLSStore or TLSOption
# named default, in any namespace, replaces the default certificate or the
# TLS options of every router (Traefik v3.8, pkg/provider/kubernetes/crd,
# DefaultTLSResourcesNamespace unset). The chart aggregates its ClusterRole
# only into what rbac.aggregateTo lists (default none), and no Gateway API.
check(not (tv.get("rbac") or {}).get("aggregateTo")
      and not (prov.get("kubernetesGateway") or {}).get("enabled"),
      "Traefik: its ClusterRole is aggregated into no user-facing role, and the Gateway API provider is off")

# The internal Service and its pinned address.
tr_docs = {(d["kind"], d["metadata"]["name"]): d for f in sorted((ROOT / "platform/traefik").glob("*.yaml"))
           for d in yaml.safe_load_all(f.read_text()) if d and "metadata" in d}
svc = tr_docs.get(("Service", "traefik-vpn"), {})
svc_spec = svc.get("spec", {})
check(svc.get("metadata", {}).get("namespace") == "kube-system" and svc_spec.get("type") == "ClusterIP"
      and svc_spec.get("clusterIP") == "${traefik_vpn_ip}" and svc_spec.get("selector") == TRAEFIK_LABELS
      and {(p["port"], p["targetPort"]) for p in svc_spec.get("ports", [])} == {(443, "vpn"), (80, "web")},
      "Service kube-system/traefik-vpn: ClusterIP ${traefik_vpn_ip}, 443 to the vpn entrypoint, 80 to web "
      "(redirect), selecting RKE2's Traefik pods")
check(svc_spec.get("internalTrafficPolicy") == "Local",
      "traefik-vpn sends to the Traefik pod on the caller's node (a node's own traffic is always admitted)")
# The rendered environment's (local's) address, for the DNS checks below.
traefik_vpn_ip = NETS[RENDERED_ENV]["traefik_vpn"] if LV else None
# The pinned ClusterIPs (Cluster networks, above) are derived in group_vars
# from the service CIDR by their offsets, never written: CoreDNS .10,
# traefik-vpn .44, the backup gateway .45, the VPN peers' resolver .53
# (platform/vpn-dns). kube-apiserver allocates dynamic
# ClusterIPs from the upper part of the range first and keeps the first 256
# of a /20 or larger for static assignment; .0 is the network, .1 the
# kubernetes Service.
_derived = {f"mainbus_{k}_ip": GROUP_VARS_ALL.get(f"mainbus_{k}_ip") for k in SERVICE_OFFSETS}
check(set(SERVICE_OFFSETS) == {"cluster_dns", "traefik_vpn", "backup_gateway", "vpn_dns"}
      and SERVICE_OFFSETS.get("cluster_dns") == 10
      and len(set(SERVICE_OFFSETS.values())) == len(SERVICE_OFFSETS)
      and all(isinstance(o, int) and 1 < o < 256 for o in SERVICE_OFFSETS.values())
      and all(re.fullmatch(r"\{\{ mainbus_service_cidr \| mainbus_cidr_address\(mainbus_service_ip_offsets\."
                           + k.removeprefix("mainbus_").removesuffix("_ip") + r"\) \}\}", str(v).strip())
              for k, v in _derived.items()),
      f"group_vars derives CoreDNS (.10), traefik-vpn, the backup gateway and the VPN resolver from the service "
      f"CIDR, each its own "
      f"address in the static band past the kubernetes Service ({SERVICE_OFFSETS}, {_derived})")
check(NET_DEFAULTS == {"service_cidr": "10.43.0.0/16", "pod_cidr": "10.42.0.0/16", "vpn_peer_cidr": "10.44.0.0/24"},
      f"the network defaults are RKE2's service and pod CIDRs and wg-portal's network local has run on "
      f"({NET_DEFAULTS})")
# RKE2's config: the ranges only where they are not RKE2's defaults (a
# cluster on the defaults keeps the file it started with), then all three,
# cluster-dns CoreDNS's address.
_h_rendered = {e: [yaml.safe_load(q.read_text()) for n in sorted(nodes_of(e))[:2]
                   if (q := OUT / e / f"rke2-config-{n}.yaml").exists()] for e in HCLOUD_RENDERED + AWS_RENDERED}
for _env, _cfgs in [*([(RENDERED_ENV, [first, joiner])] if LV else []), *_h_rendered.items()]:
    _n = NETS[_env]
    _default = str(_n["service"]) == NET_DEFAULTS.get("service_cidr") and str(_n["pod"]) == NET_DEFAULTS.get("pod_cidr")
    _want = {} if _default else {"service-cidr": str(_n["service"]), "cluster-cidr": str(_n["pod"]),
                                 "cluster-dns": str(_n["cluster_dns"])}
    _got = [{k: c.get(k) for k in ("service-cidr", "cluster-cidr", "cluster-dns") if k in c} for c in _cfgs]
    check(len(_cfgs) == 2 and all(g == _want for g in _got),
          f"{_env}: RKE2's config names the cluster's networks only where they are not RKE2's defaults "
          f"({_want or 'none'}; {_got})")
check(not SAMPLES or not NETS[HCLOUD_SAMPLE]["service"] == ip_network(NET_DEFAULTS.get("service_cidr", "0.0.0.0/0")),
      "mainbus test renders one environment off RKE2's default networks (hcloud-sample)")

# Each environment's ranges as mainbus_network_problems judges them (mainbus up's
# preflight, the flux role; its cases are in tests/stage), on the committed
# files.
for env in ALL_ENVS:
    _e = env_file(env)["all"]["vars"]["mainbus_env"]
    _np = ENV_FILTERS.mainbus_network_problems(_e, f"environments/{env}/inventory/environment.yml", NET_DEFAULTS,
                                                len(nodes_of(env)))
    check(not _np and not [k for k in NETS[env] if k.endswith("_invalid")],
          f"{env}: its service, pod and VPN peer networks pass mainbus up's judgement {_np or ''}")
    _n = NETS[env]
    check(all(_n[k] in _n["service"] and int(_n[k]) - int(_n["service"].network_address) < 256
              for k in SERVICE_OFFSETS),
          f"{env}: CoreDNS {_n['cluster_dns']}, traefik-vpn {_n['traefik_vpn']}, the backup gateway "
          f"{_n['backup_gateway']} and the VPN resolver {_n['vpn_dns']} are in the static band of {_n['service']}")

# Across environments the ranges may repeat: the
# operator has one tunnel up at a time (bin/mainbus vpn-up), so nothing on
# the workstation routes two environments' networks at once, and nothing
# spreads from one customer's installation to another's through it. Each
# environment's own ranges are judged above, its nodes' networks included.

# >>> backups (ADR-0031) >>>
# The gateway's ClusterIP is pinned (RKE2 uploads etcd snapshots from the
# host network): the Service, group_vars and the etcd Secret's endpoint
# agree, in the same static band as traefik-vpn's, and not on it.
acc_svc = yaml.safe_load((ROOT / "platform/backup/service.yaml").read_text())
check(acc_svc["spec"].get("clusterIP") == "${backup_gateway_ip}",
      "the backup gateway's Service is pinned at ${backup_gateway_ip}, the derived address")
for _env_dir in ENV_DIRS:
    _etcd = [e for e in generated_secrets(_env_dir.name)
             if e.get("namespace") == "kube-system" and e.get("name") == GROUP_VARS_ALL.get("mainbus_etcd_s3_secret")]
    check(len(_etcd) == 1
          and _etcd[0]["data"]["etcd-s3-endpoint"].get("value") == "{{ mainbus_backup_gateway_ip }}:8080"
          and _etcd[0]["data"]["etcd-s3-insecure"].get("value") == "true",
          f"{_env_dir.name}: RKE2's etcd snapshot Secret points at the gateway's pinned address "
          f"(mainbus_backup_gateway_ip, {NETS[_env_dir.name]['backup_gateway']})")
    # Its S3 retention is derived, never written: backups.etcd.daily of
    # each server (group_vars, mainbus_etcd_s3_retention).
    check(len(_etcd) == 1 and _etcd[0]["data"].get("etcd-s3-retention") == {"value": "{{ mainbus_etcd_s3_retention }}"},
          f"{_env_dir.name}: RKE2's etcd snapshot Secret keeps the environment's backups.etcd.daily of each server "
          "in the store (mainbus_etcd_s3_retention)")
# RKE2 reads that Secret only when config.yaml sets no other etcd-s3 key.
rke2_cfg = (ROOT / "ansible/roles/rke2_server/templates/config.yaml.j2").read_text()
_s3_keys = sorted(set(re.findall(r"(?m)^(etcd-s3[a-z-]*):", rke2_cfg)))
check(_s3_keys == ["etcd-s3", "etcd-s3-config-secret"] and 'etcd-snapshot-schedule-cron: "0 2 * * *"' in rke2_cfg,
      f"RKE2 snapshots etcd daily at 02:00 and takes every S3 setting from the Secret {_s3_keys}")
check("etcd-snapshot-retention: {{ mainbus_env.backups.etcd.daily | int }}\n" in rke2_cfg,
      "RKE2 keeps the environment's backups.etcd.daily snapshots on each node")
if LV:
    _rke2_out = yaml.safe_load((OUT / f"rke2-config-{RENDER_NODE}.yaml").read_text())
    check(_rke2_out.get("etcd-snapshot-retention") == env_file(RENDERED_ENV)["all"]["vars"]["mainbus_env"]["backups"]
          ["etcd"]["daily"],
          f"{RENDERED_ENV}: the rendered config.yaml keeps backups.etcd.daily snapshots "
          f"({_rke2_out.get('etcd-snapshot-retention')})")

# Which volumes are backed up is the StorageClass's choice
# (platform/longhorn/README.md): the default class longhorn puts every
# new volume in the recurring job group backup, longhorn-nobackup does
# not. Longhorn's chart (1.12.1, and up to 1.13.1 unchanged) writes
# persistence.recurringJobSelector.jobList verbatim between single quotes
# (templates/storageclass.yaml), so it must be the JSON text itself: a YAML
# list would arrive as Go's "[map[...]]".
_lh_rel = next(d for d in yaml.safe_load_all((ROOT / "platform/longhorn/helmrelease.yaml").read_text())
               if d and d.get("kind") == "HelmRelease")["spec"]["values"]
_sel = (_lh_rel.get("persistence") or {}).get("recurringJobSelector") or {}
try:
    _jobs = json.loads(_sel.get("jobList")) if isinstance(_sel.get("jobList"), str) else None
except ValueError:
    _jobs = None
check(_lh_rel["persistence"].get("defaultClass") is True and _sel.get("enable") is True
      and _jobs == [{"name": "backup", "isGroup": True}],
      "the default class longhorn puts every new volume in the group backup (jobList is JSON text)")
_rjobs = [d for d in yaml.safe_load_all((ROOT / "platform/longhorn/backup/recurringjobs.yaml").read_text()) if d]
check(sorted(d["metadata"]["name"] for d in _rjobs) == ["backup-daily", "backup-weekly"]
      and all(d["spec"]["groups"] == ["backup"] and d["spec"]["task"] == "backup" for d in _rjobs)
      and [(d["spec"]["cron"], d["spec"]["retain"], d["spec"]["concurrency"]) for d in _rjobs]
      == [("0 2 * * *", "${backup_volume_daily_retain}", "${backup_volume_concurrency}"),
          ("0 3 * * 0", "${backup_volume_weekly_retain}", "${backup_volume_concurrency}")],
      "the backup RecurringJobs run for the group backup only (never default): daily and weekly, each keeping "
      "and running as many as the environment's backups.volumes says")
# A Longhorn upgrade moves the volumes to its engine by itself
# (platform/longhorn/helmrelease.yaml): with Longhorn's default 0 a fix in
# the engine reaches no running volume. One per node at a time.
check(_lh_rel["defaultSettings"].get("concurrentAutomaticEngineUpgradePerNodeLimit") == 1,
      "Longhorn upgrades each volume's engine after a chart upgrade, one volume per node at a time")
# No automatic rollback of a Longhorn upgrade (platform/longhorn/README.md,
# "Upgrading Longhorn"): Flux remediates between retries, and an older
# manager refuses to start once a newer one upgraded the resources.
_lh_up = (next(d for d in yaml.safe_load_all((ROOT / "platform/longhorn/helmrelease.yaml").read_text())
               if d and d.get("kind") == "HelmRelease")["spec"].get("upgrade") or {}).get("remediation") or {}
check(_lh_up.get("retries") == 0 and _lh_up.get("remediateLastFailure") is False,
      "a failed Longhorn upgrade is never rolled back by Flux (upgrade retries 0, remediateLastFailure false)")
# Chart 1.13 would let the CSI sidecars read every Secret (the platform CA's
# key included), and opens TCP 3260, every V1 volume's blocks, to the
# addresses it is given (platform/longhorn/README.md, "1.12.2 to 1.13.1").
check((_lh_rel.get("csi") or {}).get("allowControllerSecretAccess") is False
      and "v1DataEngineInitiatorSourceCIDRs" not in (_lh_rel.get("networkPolicies") or {})
      and (_lh_rel.get("networkPolicies") or {}).get("restrictInternalTraffic", True) is True,
      "Longhorn's CSI sidecars read no Secret of the cluster, and its iSCSI port is open to no address")
# The class for what is not backed up. Applied with the chart (platform/longhorn),
# so every Kustomization with state, all after longhorn, finds it. Its
# parameters are the chart's default class's without the selector and
# without numberOfReplicas: Flux substitutes after kustomize drops the quotes,
# so "${storage_replicas}" would arrive as a number and the class be refused
# (see longhorn-migratable); Longhorn's default-replica-count is the same value.
_lh_kust = yaml.safe_load((ROOT / "platform/longhorn/kustomization.yaml").read_text())
_nb_file = ROOT / "platform/longhorn/storageclass-nobackup.yaml"
_nb = yaml.safe_load(_nb_file.read_text()) if _nb_file.exists() else {}
_nb_params = _nb.get("parameters") or {}
check(_nb.get("kind") == "StorageClass" and _nb["metadata"]["name"] == "longhorn-nobackup"
      and "storageclass-nobackup.yaml" in _lh_kust["resources"]
      and _nb.get("provisioner") == "driver.longhorn.io" and _nb.get("allowVolumeExpansion") is True
      and _nb.get("reclaimPolicy") == "Delete" and _nb.get("volumeBindingMode") == "Immediate"
      and "storageclass.kubernetes.io/is-default-class" not in (_nb["metadata"].get("annotations") or {})
      and "recurringJobSelector" not in _nb_params and "numberOfReplicas" not in _nb_params
      and all(isinstance(v, str) and "${" not in v for v in _nb_params.values())
      and _nb_params.get("fsType") == "ext4" and _nb_params.get("dataLocality") == "disabled",
      "longhorn-nobackup: Longhorn like the default class, never backed up, not the default, no Flux variable")
# The class longhorn-backup is gone; the Flux Kustomization keeps the name
# (renaming it would prune and recreate the RecurringJobs).
_lhb = sorted(f"{shown(f)}" for d in ("platform", "scripts", "tests/backup", "clusters", "layouts")
              for f in tree(d).rglob("*") if f.is_file() and f.suffix in (".yaml", ".yml", ".py", ".md")
              and re.search(r"(?i)(class|storageClass(Name)?:|--storage-class)\W{0,3}`?longhorn-backup\b",
                            f.read_text(errors="replace")))
_scs = [(str(shown(f)), d["metadata"]["name"]) for d0 in ("platform", "clusters", "layouts")
        for f in tree(d0).rglob("*.yaml") if "/operators/" not in str(f)
        for d in yaml.load_all(f.read_text(), Loader=TaggedLoader)
        if isinstance(d, dict) and d.get("kind") == "StorageClass"]
check(not _lhb and sorted(n for _, n in _scs) == ["longhorn-migratable", "longhorn-nobackup"],
      f"no StorageClass longhorn-backup, nor a claim or document naming it {_lhb or ''} {_scs}")


# Every volume the platform claims names its class, by the rule: what cannot
# be rebuilt on longhorn (backed up), everything else on longhorn-nobackup.
# the platform database is backed up by Barman (WAL and base backups); a Longhorn backup
# of a running PostgreSQL's volume would not be consistent anyway. A new
# claim fails here until it is added with its class.
STORAGE_CLASS_RULE = {
    # Cannot be rebuilt: repositories, packages, LFS; attachments, rsa_key.pem.
    ("platform/forgejo/helmrelease.yaml", "spec.values.persistence.storageClass"): "longhorn",
    ("platform/vaultwarden/pvc.yaml", "spec.storageClassName"): "longhorn",
    # Barman's archive is the backup.
    ("platform/db/cluster.yaml", "spec.storage.storageClass"): "longhorn-nobackup",
    ("platform/db/cluster.yaml", "spec.walStorage.storageClass"): "longhorn-nobackup",
    # Monitoring: metrics, alert state (silences, notification log), logs.
    ("platform/monitoring-metrics/helmrelease.yaml",
     "spec.values.prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.storageClassName"): "longhorn-nobackup",
    ("platform/monitoring-metrics/helmrelease.yaml",
     "spec.values.alertmanager.alertmanagerSpec.storage.volumeClaimTemplate.spec.storageClassName"):
        "longhorn-nobackup",
    ("platform/monitoring-logs/storage-object-store.yaml", "singleBinary.persistence.storageClass"): "longhorn-nobackup",
    # Mail accepted and not yet delivered, minutes old: a day-old copy would
    # only resend stale notifications.
    ("platform/mail-relay/helmrelease.yaml", "spec.values.persistence.storageClass"): "longhorn-nobackup",
    # The CI runners' actions/cache (platform/ci-runners/cache.yaml): a cache
    # every job rebuilds on a miss.
    ("platform/ci-runners/cache.yaml", "spec.storageClassName"): "longhorn-nobackup",
    # CDI's temporary import space, deleted after each import.
    ("platform/vms/instance/cdi.yaml", "spec.config.scratchSpaceStorageClass"): "longhorn-nobackup",
    # KubeVirt's example VM disk, never applied (platform/vms/README.md).
    ("platform/vms/examples/cirros-vm.yaml", "spec.storage.storageClassName"):
        "longhorn-migratable",
}
CLASS_KEYS = {"storageClass", "storageClassName", "scratchSpaceStorageClass"}


def class_refs(node, path=""):
    """(dotted path, value) of every class key under node, and the paths of
    claims and enabled persistence blocks that name none."""
    found, unnamed = [], []
    if isinstance(node, dict):
        if node.get("kind") == "PersistentVolumeClaim" and "storageClassName" not in (node.get("spec") or {}):
            unnamed.append(path or "<claim>")
        for k, v in node.items():
            p = f"{path}.{k}" if path else str(k)
            if k in CLASS_KEYS and not isinstance(v, dict):
                found.append((p, v))
            if k == "volumeClaimTemplate" and "storageClassName" not in ((v or {}).get("spec") or {}):
                unnamed.append(p)
            if k == "persistence" and isinstance(v, dict) and v.get("enabled") is True and "storageClass" not in v:
                unnamed.append(p)
            f2, u2 = class_refs(v, p)
            found += f2
            unnamed += u2
    elif isinstance(node, list):
        for i, v in enumerate(node):
            f2, u2 = class_refs(v, f"{path}.{i}")
            found += f2
            unnamed += u2
    return found, unnamed


_refs, _unnamed = {}, []
for f in sorted((ROOT / "platform").rglob("*.yaml")):
    if "/operators/" in str(f):
        continue
    for d in yaml.load_all(f.read_text(), Loader=TaggedLoader):
        _f, _u = class_refs(d)
        _refs.update({(str(shown(f)), p): v for p, v in _f})
        _unnamed += [f"{shown(f)}: {p}" for p in _u]
check(_refs == STORAGE_CLASS_RULE,
      "every platform volume names its class by the rule (backed up: Forgejo, Vaultwarden; the rest not) "
      f"{ {k: v for k, v in _refs.items() if STORAGE_CLASS_RULE.get(k) != v} or ''} "
      f"{ {k: v for k, v in STORAGE_CLASS_RULE.items() if _refs.get(k) != v} or ''}")
check(not _unnamed, f"no platform claim falls back to the default class {_unnamed or ''}")
# The class decides, not per-claim labels: a claim with Longhorn's recurring
# job labels would join a group whatever its class.
_rj_labels = sorted(str(shown(f)) for f in (ROOT / "platform").rglob("*.yaml")
                    if "/operators/" not in str(f)
                    and re.search(r"(?m)^\s+recurring-job(-group)?\.longhorn\.io/", f.read_text()))
check(not _rj_labels, f"no platform claim carries Longhorn recurring job labels {_rj_labels or ''}")
# <<< backups <<<

# The NetworkPolicy on Traefik's pods.
np_t = tr_docs.get(("NetworkPolicy", "mainbus-traefik-ingress"), {})
np_spec = np_t.get("spec", {})
open_rules = [r for r in np_spec.get("ingress", []) if "from" not in r]
vpn_rules = [r for r in np_spec.get("ingress", []) if "from" in r]
check(np_t.get("metadata", {}).get("namespace") == "kube-system"
      and np_spec.get("podSelector") == {"matchLabels": TRAEFIK_LABELS} and np_spec.get("policyTypes") == ["Ingress"],
      "NetworkPolicy kube-system/mainbus-traefik-ingress selects Traefik's pods, ingress only")
check(len(open_rules) == 1 and sorted(p["port"] for p in open_rules[0]["ports"])
      == ["metrics", "traefik", "web", "websecure"],
      "web, websecure, metrics (Alloy's scrape, from the host network) and traefik (probes) stay open to every source")
VPN_SOURCES = [
    {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mainbus-vpn"}}},
    # In-cluster OIDC clients of authentik: discovery, token and userinfo calls.
    *({"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": ns}},
       "podSelector": {"matchLabels": {"app.kubernetes.io/name": name}}}
      for ns, name in (("mainbus-forgejo", "forgejo"), ("mainbus-headlamp", "headlamp"), ("mainbus-monitoring", "grafana"),
                       ("mainbus-vaultwarden", "vaultwarden"), ("mainbus-ui", "mainbus-ui"))),
    # The CI runners: every pod of mainbus-ci reaches git.<domain>.
    {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mainbus-ci"}}},
]
# And customer namespaces: the customer
# boundary passes the vpn port on to this policy (its exception
# vpn-entrypoint, "Customer namespaces: the network boundary" below), so a
# customer application reaches authentik by name.
check(len(vpn_rules) == 2 and all(r["ports"] == [{"protocol": "TCP", "port": "vpn"}] for r in vpn_rules)
      and vpn_rules[0]["from"] == VPN_SOURCES
      and vpn_rules[1]["from"] == [{"namespaceSelector": {"matchLabels": {"mainbus.hardstaq.com/layer": "customer"}}}],
      "the vpn entrypoint admits only namespace mainbus-vpn (wg-portal), the pods of authentik's in-cluster clients, "
      "mainbus-ci and customer namespaces")

# Alloy scrapes Traefik (platform/traefik/README.md, "Metrics"): a PodMonitor
# on the metrics port, which the NetworkPolicy above keeps open for Alloy on
# the host network, selecting the same pods. The chart's Service has no port
# 9100, so a ServiceMonitor would select nothing. It is applied by its own
# Kustomization after monitoring-metrics (the CRD); traefik does not wait for
# the monitoring stack, and traefik-monitoring does not wait for traefik.
# The chart is not rendered offline, so the selector is held against
# TRAEFIK_LABELS, not against the chart's pod labels.
tr_mon_dir = ROOT / "platform/traefik/monitoring"
tr_pm = [d for f in sorted(tr_mon_dir.glob("*.yaml")) for d in yaml.safe_load_all(f.read_text())
         if d and d.get("kind") == "PodMonitor"]
check(len(tr_pm) == 1 and tr_pm[0]["metadata"].get("namespace") == "kube-system"
      and tr_pm[0]["spec"].get("selector") == {"matchLabels": TRAEFIK_LABELS}
      and tr_pm[0]["spec"].get("podMetricsEndpoints") == [{"port": "metrics", "path": "/metrics"}]
      and (yaml.safe_load((tr_mon_dir / "kustomization.yaml").read_text()) or {}).get("resources") == ["podmonitor.yaml"],
      "traefik-monitoring: one PodMonitor in kube-system on Traefik's pods (the NetworkPolicy's labels), port metrics")
check("monitoring" not in (yaml.safe_load((ROOT / "platform/traefik/kustomization.yaml").read_text()) or {})
      .get("resources", []), "traefik does not apply the PodMonitor itself (it would wait for the PodMonitor CRD)")
for env in ENVS:
    _tm = FLUX / f"{env}/traefik-monitoring.yaml"
    _tm_spec = substituted(_tm)[0]["spec"] if _tm.exists() else {}
    _tr_deps = {d["name"] for d in cluster_spec(env, "traefik").get("dependsOn", [])}
    check(_tm_spec.get("path") == "./platform/traefik/monitoring"
          and sorted(d["name"] for d in _tm_spec.get("dependsOn", [])) == ["monitoring-metrics", "namespaces"]
          and not _tr_deps & {"monitoring-metrics", "traefik-monitoring"},
          f"{env}: traefik-monitoring applies the PodMonitor after namespaces and monitoring-metrics only; "
          "traefik does not wait for the monitoring stack")

# CoreDNS: a server block for the domain answers each platform hostname with
# traefik-vpn's address, and everything else is forwarded as before.
cd_hcc = tr_docs.get(("HelmChartConfig", "rke2-coredns"), {})
check(cd_hcc.get("metadata", {}).get("namespace") == "kube-system", "HelmChartConfig for RKE2's rke2-coredns chart")
cd_vals = yaml.safe_load(cd_hcc.get("spec", {}).get("valuesContent", "{}")) or {}
cd_servers = cd_vals.get("servers") or []
check(len(cd_servers) == 3 and cd_servers[0]["zones"] == [{"zone": ".", "use_tcp": True}]
      and [p["name"] for p in cd_servers[0]["plugins"]]
      == ["errors", "health", "ready", "kubernetes", "prometheus", "forward", "cache", "loop", "reload", "loadbalance"],
      "CoreDNS keeps the chart's default server block, plugin for plugin")
dom = cd_servers[1] if len(cd_servers) == 3 else {}
dom_plugins = {p["name"]: p for p in dom.get("plugins", [])}
host_lines = [ln.split() for ln in (dom_plugins.get("hosts", {}).get("configBlock") or "").splitlines() if ln.strip()]
answered = {n for ln in host_lines if ln[0] == "${traefik_vpn_ip}" for n in ln[1:]}
platform_hosts = {h for *_, hosts in INGRESSES for h in hosts}
check(dom.get("zones") == [{"zone": "${mainbus_domain}"}] and dom.get("port") == 53
      and ["fallthrough"] in host_lines and all(ln[0] in ("${traefik_vpn_ip}", "fallthrough", "ttl") for ln in host_lines)
      and dom_plugins.get("forward", {}).get("parameters") == ". /etc/resolv.conf",
      "CoreDNS server block for ${mainbus_domain}: hosts to traefik-vpn with fallthrough, the rest forwarded")
check(answered == platform_hosts, f"CoreDNS answers exactly the platform Ingress hosts {sorted(platform_hosts)} "
      f"(answers {sorted(answered)})")
# VPN-only customer names (ADR-0026, Corrections): every name under
# int.<domain> is traefik-vpn's; every other type answers NOERROR with no
# record; nothing is forwarded, so no public wildcard answers them.
cd_int = cd_servers[2] if len(cd_servers) == 3 else {}
cd_int_plugins = [(p["name"], p.get("parameters"), p.get("configBlock")) for p in cd_int.get("plugins", [])]
check(cd_int.get("zones") == [{"zone": "int.${mainbus_domain}"}] and cd_int.get("port") == 53
      and cd_int_plugins == [("errors", None, None),
                             ("template", "IN A", 'answer "{{ .Name }} 30 IN A ${traefik_vpn_ip}"'),
                             ("template", "ANY ANY", "rcode NOERROR"),
                             ("prometheus", "0.0.0.0:9153", None)],
      "CoreDNS server block for int.${mainbus_domain}: A is traefik-vpn's for every name, any other type NOERROR "
      "and empty, nothing forwarded")
# The nodes and the workstation resolve through the network's DNS, not
# CoreDNS: the API server calls authentik as auth.<domain> (ADR-0017), and the
# workstation's VPN and libvirt resolvers must agree.
if LV:
    lab_hosts = {resolve(h) for h in platform_hosts}
    check(all(hosts.get(h) == str(traefik_vpn_ip) for h in lab_hosts),
          f"the network's DNS resolves every platform hostname to traefik-vpn's address {traefik_vpn_ip}")
    # And int.<domain>, as the CoreDNS block above: the network's wildcard
    # for the domain sent it to the ingress, so the workstation, which asks
    # both, got 10.77.0.20 or 10.43.0.44. dnsmasq takes
    # the most specific address=, whatever the order.
    _int_ip = net_wildcards.get(f"int.{_net_domain}")
    check(_int_ip == str(traefik_vpn_ip) and _int_ip != ingress_ip,
          f"the network's DNS sends every name under int.<domain> to traefik-vpn's address {traefik_vpn_ip}, "
          f"not the ingress {ingress_ip} (got {_int_ip})")
check({f"${{{k}_host}}" for k in WEB_HOSTNAMES} == platform_hosts,
      "the web names of mainbus_hostnames (group_vars) are the platform Ingress hosts")
if LV:
    vpn_names = [n.text for h in network.findall("dns/host") for n in h.findall("hostname")
                 if h.get("ip") == str(traefik_vpn_ip)]
    check(len(vpn_names) == len(WEB_HOSTNAMES) and set(vpn_names) == lab_hosts,
          f"the platform names all resolve to traefik-vpn under one <host> {vpn_names}")
    # Every node, whatever its resolver: /etc/hosts carries the same answers, so
    # the API server (host network) reaches authentik on the vpn entrypoint.
    node_hosts = (OUT / "node-hosts-block.txt").read_text().split() if (OUT / "node-hosts-block.txt").exists() else []
    check(node_hosts[:1] == [str(traefik_vpn_ip)] and set(node_hosts[1:]) == lab_hosts,
          f"the nodes' /etc/hosts block sends every platform hostname to {traefik_vpn_ip}")
ca_tasks = yaml.safe_load((ROOT / "ansible/roles/cluster_access/tasks/main.yml").read_text())
ca_names = [t.get("name", "") for t in ca_tasks]
hosts_i = next((i for i, t in enumerate(ca_tasks)
                if (t.get("ansible.builtin.blockinfile") or {}).get("path") == "/etc/hosts"), None)
check(hosts_i is not None and ca_names.index("Read the snapshot state and stop if one is pending") < hosts_i
      < ca_names.index("Write the authentication configuration"),
      "cluster_access writes the /etc/hosts block after the pending-snapshot check and before the API server's "
      "authentication configuration")
# The kubelet copies /etc/hosts into a host-network pod when it creates
# it: node_base writes the block before RKE2's
# first start, and cluster_access recreates an API server pod whose copy
# lacks it, before the authentication configuration.
_nb_tasks = yaml.safe_load((ROOT / "ansible/roles/node_base/tasks/main.yml").read_text())
_nb_tasks = _nb_tasks + [b for t in _nb_tasks for b in t.get("block", [])]
_nb_hosts = [t for t in _nb_tasks if (t.get("ansible.builtin.blockinfile") or {}).get("path") == "/etc/hosts"]
check(len(_nb_hosts) == 1
      and _nb_hosts[0]["ansible.builtin.blockinfile"]["marker"] == "{{ mainbus_node_hosts_marker }}"
      and _nb_hosts[0]["ansible.builtin.blockinfile"]["block"] == "{{ mainbus_node_hosts_block }}"
      and not _nb_hosts[0].get("when"),
      "node_base writes the platform names into /etc/hosts on every provider, before RKE2's first start")
_ca_read = ca_names.index("Read whether the running API server sees the platform names") if \
    "Read whether the running API server sees the platform names" in ca_names else -1
_ca_recreate = next((i for i, t in enumerate(ca_tasks)
                     if (t.get("ansible.builtin.include_tasks") or "") == "recreate.yml"), -1)
check(0 <= hosts_i < _ca_read < _ca_recreate < ca_names.index("Write the authentication configuration")
      and ca_tasks[_ca_recreate].get("when") == "cluster_access_apiserver_hosts.stdout == 'stale'"
      and "/proc/$pid/root/etc/hosts" in str(ca_tasks[_ca_read]),
      "cluster_access recreates an API server pod whose copy of /etc/hosts lacks the platform names, "
      "before the authentication configuration")
_rc = yaml.safe_load((ROOT / "ansible/roles/cluster_access/tasks/recreate.yml").read_text())
_rc_names = [t.get("name", "") for t in _rc]
check(_rc_names[0].startswith("Check that the cluster is healthy before")
      and _rc_names[-1].startswith("Check that the cluster is healthy after")
      and "Remove the API server's pod sandbox" in _rc_names
      and "rmp" in str(_rc[_rc_names.index("Remove the API server's pod sandbox")]),
      "recreating the API server's pod is health-checked before and after")
# <<< Exposure and the VPN entrypoint <<<

# authentik (ADR-0008): the blueprints it mounts exist and parse, and
# every !Env a blueprint reads is set on the worker, which is the one
# applying blueprints. A missing variable would make authentik refuse the
# blueprint at run time.
ak_k = yaml.safe_load((ROOT / "platform/authentik/kustomization.yaml").read_text())
ak_hr = next(d for d in yaml.safe_load_all((ROOT / "platform/authentik/helmrelease.yaml").read_text())
             if d and d.get("kind") == "HelmRelease")["spec"]["values"]
generated = {g["name"]: g for g in ak_k.get("configMapGenerator", [])}
check(set(ak_hr["blueprints"]["configMaps"]) <= set(generated) and ak_k["generatorOptions"]["disableNameSuffixHash"],
      "authentik mounts only blueprint ConfigMaps its kustomization generates, under a fixed name")
worker_env = {e["name"] for e in ak_hr["global"].get("env", []) + ak_hr["worker"].get("env", [])}
# The server's and the worker's liveness and readiness probes (README.md,
# "Liveness"): every 10 s, a 10 s timeout and 6 failures, so a pod saturated
# by sign-ins is neither killed nor taken out of the Service with its twin;
# startup stays the chart's. Readiness is the chart's check, which needs the
# database. Liveness does not: the server's asks the Rust front for the
# embedded outpost's ping (answered by the front itself, so the embedded
# outpost must stay on), the worker's asks its Rust supervisor on port 9000
# for any HTTP answer, so a database outage takes pods out of the Service
# and restarts none.


def _ak_patient(probe, handler):
    probe = probe or {}
    return (probe.get("httpGet" if "path" in handler else "exec") == handler and probe.get("periodSeconds") == 10
            and probe.get("timeoutSeconds") == 10 and probe.get("failureThreshold") == 6)


_ak_web = "{{ .Values.authentik.web.path }}"
_ak_worker_live = " ".join(((ak_hr["worker"].get("livenessProbe") or {}).get("exec") or {}).get("command", []))
check(_ak_patient(ak_hr["server"].get("livenessProbe"), {"path": "/outpost.goauthentik.io/ping", "port": "http"})
      and _ak_patient(ak_hr["server"].get("readinessProbe"), {"path": f"{_ak_web}-/health/ready/", "port": "http"})
      and _ak_patient(ak_hr["worker"].get("readinessProbe"), {"command": ["ak", "healthcheck"]})
      and _ak_patient(ak_hr["worker"].get("livenessProbe"),
                      {"command": ak_hr["worker"]["livenessProbe"]["exec"]["command"]})
      and _ak_worker_live.startswith("bash -c exec 3<>/dev/tcp/127.0.0.1/9000 ")
      and ak_hr["worker"].get("containerPorts", {}).get("http", 9000) == 9000
      and "ak healthcheck" not in _ak_worker_live and "/-/health/" not in _ak_worker_live
      and "startupProbe" not in ak_hr["server"] and "startupProbe" not in ak_hr["worker"],
      "authentik's liveness asks only the Rust processes (the server's front for the outpost ping, the worker's "
      "supervisor on port 9000), readiness is the chart's database check; every 10 s with a 10 s timeout and 6 "
      "failures; startup is the chart's")
check(not [e for e in ak_hr["global"].get("env", []) + ak_hr["server"].get("env", [])
           if e.get("name") == "AUTHENTIK_OUTPOSTS__DISABLE_EMBEDDED_OUTPOST"]
      and "disable_embedded_outpost" not in str((ak_hr.get("authentik") or {}).get("outposts", {})),
      "authentik's embedded outpost stays on: the server's liveness probe is its ping")
# Placement (platform/authentik/README.md, "Placement"): the chart's own
# soft spread of the servers, plus a soft keep-off from the platform
# database's primary, as Forgejo's. Nothing required: with a node drained
# one server must still land next to the primary.
_ak_aff = ak_hr["server"].get("affinity") or {}
check(set(_ak_aff) == {"podAntiAffinity"} and set(_ak_aff["podAntiAffinity"]) == {
          "preferredDuringSchedulingIgnoredDuringExecution"}
      and _ak_aff["podAntiAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"] == [
          {"weight": 100, "podAffinityTerm": {
              "topologyKey": "kubernetes.io/hostname",
              "labelSelector": {"matchLabels": {"app.kubernetes.io/name": "authentik",
                                                "app.kubernetes.io/instance": "authentik",
                                                "app.kubernetes.io/component": "server"}}}},
          {"weight": 100, "podAffinityTerm": {
              "topologyKey": "kubernetes.io/hostname", "namespaces": ["mainbus-db"],
              "labelSelector": {"matchLabels": {"cnpg.io/cluster": "platform", "cnpg.io/instanceRole": "primary"}}}}]
      and "affinity" not in ak_hr["worker"],
      "authentik's server: a preferred (soft) anti-affinity against its own pods (the chart's preset) and against "
      "the platform database's primary, by hostname, weight 100, nothing required; the worker keeps the preset")


def tags(node, name):
    if isinstance(node, tuple) and node[0] == name:
        yield node[1]
    for v in (node.values() if isinstance(node, dict) else node if isinstance(node, (list, tuple)) else []):
        yield from tags(v, name)


for g in generated.values():
    for bp in g["files"]:
        path = ROOT / "platform/authentik" / bp
        check(path.is_file() and bp.endswith(".yaml"), f"authentik blueprint {bp} exists and ends in .yaml")
        doc = yaml.load(path.read_text(), Loader=TaggedLoader)
        check(doc.get("version") == 1 and doc.get("entries"), f"authentik blueprint {bp} is a version 1 blueprint")
        envs = {e if isinstance(e, str) else e[0] for e in tags(doc, "!Env")}
        check(envs <= worker_env, f"authentik blueprint {bp} reads only variables set on the worker "
                                  f"{sorted(envs - worker_env) or ''}")

# Grafana's side of its OIDC client matches the blueprint: same client ID,
# authentik's endpoints on authentik's Ingress host, the redirect URI under
# Grafana's root URL, and the client secret from the generated Secret.
if LV:
    ak_host = resolve(ak_hr["server"]["ingress"]["hosts"][0])
gf = next(d for d in yaml.safe_load_all((ROOT / "platform/monitoring-metrics/helmrelease.yaml").read_text())
          if d and d.get("kind") == "HelmRelease")["spec"]["values"]["grafana"]
if LV:
    gf = yaml.safe_load(resolve(yaml.safe_dump(gf)))
    oauth = gf["grafana.ini"]["auth.generic_oauth"]
bp = yaml.load((ROOT / "platform/authentik/blueprints/grafana.yaml").read_text(), Loader=TaggedLoader)
provider = next(e["attrs"] for e in bp["entries"] if e["model"] == "authentik_providers_oauth2.oauth2provider")
if LV:
    check(oauth["client_id"] == provider["client_id"], "Grafana and its authentik blueprint use the same OIDC client ID")
    check(all(oauth[k].startswith(f"https://{ak_host}/application/o/") for k in ("auth_url", "token_url", "api_url")),
          f"Grafana reaches authentik at authentik's Ingress host ({ak_host})")
    check([resolve(u["url"]) for u in provider["redirect_uris"]]
          == [gf["grafana.ini"]["server"]["root_url"].rstrip("/") + "/login/generic_oauth"],
          "the blueprint's redirect URI is Grafana's root URL plus /login/generic_oauth")
    check(gf["envValueFrom"]["GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET"]["secretKeyRef"]["name"] == "grafana-oauth",
          "Grafana reads its client secret from the generated Secret grafana-oauth")

# authentik 2026.8 allows a provider only the grants it lists, and a provider
# created without grant_types gets an empty list: every OIDC client must list
# the authorization code grant, or its sign-in is refused.
blueprints = {bp: yaml.load((ROOT / "platform/authentik" / bp).read_text(), Loader=TaggedLoader)
              for g in generated.values() for bp in g["files"]}
# Every provider's profile scope is MainBus's (blueprints/claims.yaml,
# ADR-0024): the groups claim carries mainbus-* groups only for the operator.
PROFILE_MAPPING = "MainBus: OpenID 'profile'"
providers = {e["identifiers"]["name"]: (bp, e) for bp, doc in blueprints.items() for e in doc["entries"]
             if e["model"] == "authentik_providers_oauth2.oauth2provider"}
# The one exception is mainbus kubeconfig's kubernetes-device, which signs in
# with the device code grant alone (checked with cluster access, below).
for name, (bp, e) in sorted(providers.items()):
    want = ["urn:ietf:params:oauth:grant-type:device_code"] if name == "kubernetes-device" else None
    check((e["attrs"].get("grant_types") or []) == want if want
          else "authorization_code" in (e["attrs"].get("grant_types") or []),
          f"authentik provider {name} ({bp}) allows the authorization code grant (grant_types)" if not want
          else f"authentik provider {name} ({bp}) allows the device code grant alone (grant_types)")

# An entry for an object that exists is a partial update, but some
# serializers validate across fields from the submitted attributes alone,
# never from the stored object (authentik 2026.8.4). An identification stage
# entry without user_fields or sources fails with "When no user fields are
# selected, at least one source must be selected" even when the stage has
# them (stages/identification/api.py), and the whole blueprint is refused:
# the brand then never gets its
# recovery flow. Such an entry restates the fields, with the values of
# authentik's own blueprint when it changes an object that blueprint owns,
# so the two do not revert each other.
AK_RESTATE = {"authentik_stages_identification.identificationstage": ("user_fields", "sources")}
AK_DEFAULT_OBJECTS = {  # authentik 2026.8.4, blueprints/default/*.yaml
    ("authentik_stages_identification.identificationstage", "default-authentication-identification"):
        {"user_fields": ["email", "username"]},
}
for bp, doc in sorted(blueprints.items()):
    for e in doc["entries"]:
        if e["model"] in AK_RESTATE:
            attrs = e.get("attrs") or {}
            name = e["identifiers"].get("name")
            check(any(attrs.get(f) for f in AK_RESTATE[e["model"]]),
                  f"authentik {e['model']} {name} ({bp}) sets one of {'/'.join(AK_RESTATE[e['model']])}")
            own = AK_DEFAULT_OBJECTS.get((e["model"], name), {})
            check(all(attrs.get(k) == v for k, v in own.items()),
                  f"authentik {e['model']} {name} ({bp}) keeps authentik's default blueprint values {own or ''}")
# The default brand is the one authentik's Default - Brand creates,
# identified by its domain.
for bp, doc in sorted(blueprints.items()):
    for e in doc["entries"]:
        if e["model"] == "authentik_brands.brand":
            check(e["identifiers"] in ({"domain": "authentik-default"}, {"domain": "authentik-default", "default": True}),
                  f"authentik brand entry ({bp}) targets the default brand (domain authentik-default)")

# >>> branding: authentik >>>
# MainBus's logo, title, favicon, sign-in heading and application icons in authentik
# (platform/authentik/README.md, "Branding"): configuration, files of a ConfigMap and
# blueprint settings, never custom CSS and never anything that touches a sign-in form.
AK_BR = ROOT / "platform/authentik/branding"
AK_BR_PATH = "/static/dist/assets/branding/"
AK_BR_TITLE, AK_BR_HEADING = "MainBus", "Sign in to MainBus"
AK_BR_FLOW_ENTRY = ("authentik_flows.flow", "default-authentication-flow")
# The default blueprints that set the flow's heading (authentik 2026.8.4): applying either one
# applies the other again, so the heading goes back to "Welcome to authentik!".
AK_BR_RESETS = {"Default - Brand", "Default - Authentication flow"}
# Font Awesome SOLID icons that authentik's bundle has (AppIcon renders "fas <name>"): a brand or
# regular icon would show an empty box.
AK_BR_FA_SOLID = {"fa-code-branch", "fa-chart-line", "fa-cubes", "fa-key", "fa-network-wired", "fa-terminal"}
AK_BR_NAMES = {"forgejo": "Git hosting", "grafana": "Monitoring", "headlamp": "Cluster UI",
               "vaultwarden": "Password manager", "wg-portal": "VPN", "mainbus-ui": "MainBus",
               "kubernetes": "Kubernetes API", "kubernetes-device": "Kubernetes API (device code)"}
ak_br_k = yaml.safe_load((AK_BR / "kustomization.yaml").read_text()) if (AK_BR / "kustomization.yaml").is_file() else {}
ak_br_gens = ak_br_k.get("configMapGenerator") or []
ak_br_cm = ak_br_gens[0] if len(ak_br_gens) == 1 else {}
ak_br_files = set(ak_br_cm.get("files") or [])
check(ak_br_cm.get("name") == "authentik-branding" and ak_br_cm.get("namespace") == "mainbus-authentik"
      and (ak_br_k.get("generatorOptions") or {}).get("disableNameSuffixHash") is True
      and (ak_br_cm.get("options") or {}).get("annotations") == {"kustomize.toolkit.fluxcd.io/substitute": "disabled"},
      "authentik branding: one ConfigMap authentik-branding in mainbus-authentik under a fixed name, Flux's "
      "variable substitution disabled on it (a binary file may hold a dollar sign)")
check(ak_k.get("resources", []).count("branding") == 1
      and not any(f.startswith("branding/") for g in ak_k.get("configMapGenerator", []) for f in g.get("files", [])),
      "authentik branding: a nested kustomization listed as a resource, not a second generator (every file of a "
      "generator is read as a blueprint)")
check(bool(ak_br_files) and all((AK_BR / f).is_file() for f in ak_br_files)
      and ak_br_files == {p.name for p in AK_BR.iterdir() if p.name not in ("kustomization.yaml", "README.md")}
      and sum((AK_BR / f).stat().st_size for f in ak_br_files if (AK_BR / f).is_file()) < 900_000,
      "authentik branding: every file of the directory is in the ConfigMap and the ConfigMap stays under 1 MiB")
_ak_br_bad = []
for _f in sorted(ak_br_files):
    _p = AK_BR / _f
    if not _p.is_file():
        continue
    _raw = _p.read_bytes()
    if _p.suffix == ".svg":
        try:
            _txt = _raw.decode("utf-8")
            _ok = (ET.fromstring(_txt).tag == "{http://www.w3.org/2000/svg}svg" and "$" not in _txt
                   and "<!--" not in _txt and not re.search("[\u2013\u2014\u00b7]", _txt))
        except (UnicodeDecodeError, ET.ParseError):
            _ok = False
    else:
        _ok = _raw[:8] == b"\x89PNG\r\n\x1a\n"
    if not _ok:
        _ak_br_bad.append(_f)
check(bool(ak_br_files) and not _ak_br_bad,
      f"authentik branding: each SVG is valid UTF-8 SVG without a dollar sign, an XML comment, a dash or a middle "
      f"dot, and favicon.png is a PNG {_ak_br_bad or ''}")
_ak_br_readme = (AK_BR / "README.md").read_text() if (AK_BR / "README.md").is_file() else ""
check(bool(ak_br_files) and all(hashlib.sha256((AK_BR / f).read_bytes()).hexdigest() in _ak_br_readme
                                for f in ak_br_files if (AK_BR / f).is_file())
      and "branding_prime/kit/02-logo/mainbus/" in _ak_br_readme
      and "branding_prime/kit/05-web/favicons-mainbus/favicon-32.png" in _ak_br_readme
      and "branding_prime/kit/05-web/tool-icons/hardstaq-icon-square.svg" in _ak_br_readme,
      "authentik branding: the README names the kit path of each file and its sha256, so a copy that was edited shows")
# The volume: a directory (no subPath, which leaves debris), optional (a missing ConfigMap must never keep a
# server or worker pod from starting: a broken image is the worst case), read-only, on server and worker.
_ak_vols = [v for v in ak_hr["global"].get("volumes", [])
            if (v.get("configMap") or {}).get("name") == "authentik-branding"]
_ak_mnts = [m for m in ak_hr["global"].get("volumeMounts", []) if _ak_vols and m.get("name") == _ak_vols[0].get("name")]
check(len(_ak_vols) == 1 and _ak_vols[0]["configMap"].get("optional") is True
      and len(_ak_mnts) == 1 and _ak_mnts[0].get("mountPath") == "/web/dist/assets/branding"
      and _ak_mnts[0].get("readOnly") is True and "subPath" not in _ak_mnts[0],
      "authentik branding: the ConfigMap is an optional volume mounted read-only as a directory at "
      "/web/dist/assets/branding (global.volumes, so the server and the worker both have it), never by subPath")
# The brand: one blueprint sets the branding fields and the heading, on the default brand only.
_ak_brand = {bp: (e.get("attrs") or {}) for bp, doc in blueprints.items() for e in doc["entries"]
             if e["model"] == "authentik_brands.brand"}
_ak_brand_set = {bp: a for bp, a in _ak_brand.items() if any(k.startswith("branding_") for k in a)}
_ak_a = next(iter(_ak_brand_set.values()), {})
_ak_ref = {a[k] for a in _ak_brand_set.values() for k in a if k.startswith("branding_") and k != "branding_title"}
_ak_refs_ok = bool(_ak_ref)
for _v in _ak_ref:
    _names = ([_v.removeprefix(AK_BR_PATH).replace("%(theme)s", t) for t in ("light", "dark")]
              if "%(theme)s" in str(_v) else [str(_v).removeprefix(AK_BR_PATH)])
    _ak_refs_ok &= str(_v).startswith(AK_BR_PATH) and all(n in ak_br_files for n in _names)
check(list(_ak_brand_set) == ["blueprints/recovery.yaml"] and _ak_a.get("branding_title") == AK_BR_TITLE
      and _ak_a.get("branding_logo") == AK_BR_PATH + "logo-%(theme)s.svg"
      and _ak_a.get("branding_favicon") == AK_BR_PATH + "favicon.png"
      and _ak_a.get("branding_default_flow_background") == AK_BR_PATH + "background.svg"
      and _ak_refs_ok,
      "authentik branding: one blueprint (recovery.yaml, which re-applies the default brand) sets the brand's title "
      "MainBus, a themed logo, the favicon and a flat background (one file: the flow page does not replace "
      "%(theme)s in it), and every file it names is in the ConfigMap")
check(all(not (a.keys() & {"branding_custom_css", "attributes", "default", "domain"}) for a in _ak_brand.values()),
      "authentik branding: no brand entry sets custom CSS, attributes (replaced as a whole: the user email permission "
      "reads them) or the default flag, and nothing hides or disables a sign-in form")
# The heading: a blueprint that applies authentik's default brand or authentication flow blueprint again resets the
# flow's title, so each of them sets it AFTER its last such entry, in the same blueprint.
for bp, doc in sorted(blueprints.items()):
    _ents = doc["entries"]
    _last = max((i for i, e in enumerate(_ents) if e["model"] == "authentik_blueprints.metaapplyblueprint"
                 and ((e.get("attrs") or {}).get("identifiers") or {}).get("name") in AK_BR_RESETS), default=-1)
    if _last >= 0:
        _head = [i for i, e in enumerate(_ents)
                 if (e["model"], (e.get("identifiers") or {}).get("slug")) == AK_BR_FLOW_ENTRY
                 and (e.get("attrs") or {}).get("title") == AK_BR_HEADING and e.get("state") == "present"]
        check(len(_head) == 1 and _head[0] > _last,
              f"authentik branding: {bp} applies a default blueprint that sets the sign-in heading, so it sets "
              f"\"{AK_BR_HEADING}\" after it")
check(sum(1 for doc in blueprints.values() for e in doc["entries"]
          if (e["model"], (e.get("identifiers") or {}).get("slug")) == AK_BR_FLOW_ENTRY) == 1,
      "authentik branding: the authentication flow's heading is set in exactly one blueprint")
# The tiles: the words of the MainBus UI and
# https://docs.hardstaq.com/mainbus/naming.html, a solid Font Awesome
# icon (or the MainBus tile's own icon from the ConfigMap), at most two
# groups.
_ak_apps = {(e.get("identifiers") or {}).get("slug"): e.get("attrs") or {} for doc in blueprints.values()
            for e in doc["entries"] if e["model"] == "authentik_core.application"}
check({s: a.get("name") for s, a in _ak_apps.items()} == AK_BR_NAMES,
      f"authentik branding: the application tiles are named as the MainBus UI and the naming page name the tools "
      f"({sorted((s, a.get('name')) for s, a in _ak_apps.items() if a.get('name') != AK_BR_NAMES.get(s))})")
_ak_icons = {s: a.get("meta_icon") for s, a in _ak_apps.items()}
check(set(_ak_icons) == set(AK_BR_NAMES)
      and all(i is not None and (i.removeprefix("fa://") in AK_BR_FA_SOLID if i.startswith("fa://")
                                 else i == AK_BR_PATH + "mainbus-icon.svg" and "mainbus-icon.svg" in ak_br_files)
              for i in _ak_icons.values())
      and len({i for i in _ak_icons.values() if i and i.startswith("fa://")}) == len(AK_BR_FA_SOLID),
      f"authentik branding: every application has a solid Font Awesome icon (fa://) or the MainBus tile's own file, "
      f"each tool its own {_ak_icons}")
check(len({a.get("group") for s, a in _ak_apps.items() if not a.get("meta_hide")}) <= 2,
      "authentik branding: the library shows at most two groups")
# <<< branding: authentik <<<

# >>> Cluster access through authentik (ADR-0017) >>>
# The API server's authentication configuration (ansible/roles/cluster_access),
# rendered with a test CA: one JWT authenticator per OIDC client line, each on
# its authentik application's issuer with its client ID as audience, and the same
# claim mappings for all, so RBAC never depends on the client. Each line has a
# blueprint: a provider with that client ID, attached to an application with
# that slug, with the per-application issuer and the same subject.
ca_role = ROOT / "ansible/roles/cluster_access"
ca_defaults = yaml.safe_load((ca_role / "defaults/main.yml").read_text())
ca_vars = yaml.safe_load((ca_role / "vars/main.yml").read_text())
ca_clients = ca_defaults["cluster_access_oidc_clients"]
prefix = ca_vars["cluster_access_prefix"]
if LV:
    authn = yaml.safe_load((OUT / "authentication-config.yaml").read_text())
    check(authn["apiVersion"] == release["cluster_access"]["authentication_config_api"]
          and authn["kind"] == "AuthenticationConfiguration",
          f"API server authentication configuration is {release['cluster_access']['authentication_config_api']}")
    check([j["issuer"]["url"] for j in authn["jwt"]]
          == [f"https://{ak_host}/application/o/{c['application']}/" for c in ca_clients]
          and [j["issuer"]["audiences"] for j in authn["jwt"]] == [[c["client_id"]] for c in ca_clients],
          f"API server trusts one authentik issuer per client, with its client ID as audience ({[c['client_id'] for c in ca_clients]})")
    check(all(j["issuer"]["certificateAuthority"].startswith("-----BEGIN CERTIFICATE-----") for j in authn["jwt"]),
          "API server reaches authentik with the platform CA inline")
    mappings = [j["claimMappings"] for j in authn["jwt"]]
    check(all(m == mappings[0] for m in mappings) and mappings[0]["username"] == {"claim": "sub", "prefix": prefix}
          and mappings[0]["groups"] == {"claim": "groups", "prefix": prefix} and prefix.endswith(":")
          and not prefix.startswith("system"),
          f"every authentik client maps sub and groups the same way, prefixed {prefix}")
applications = {e["identifiers"]["slug"]: e["attrs"] for doc in blueprints.values() for e in doc["entries"]
                if e["model"] == "authentik_core.application"}
by_client = {e["attrs"]["client_id"]: e for _, e in providers.values()}
# Every authentik application opens its tool at its own name (mainbus_hostnames).
launch = {s: a.get("meta_launch_url") for s, a in applications.items() if a.get("meta_launch_url")}
check(bool(launch) and all(re.fullmatch(r"https://\$\{(" + "|".join(WEB_HOSTNAMES) + r")_host\}/", u)
                           for u in launch.values()),
      f"every authentik application's launch URL is https://${{<key>_host}}/ ({launch})")
for c in ca_clients:
    p = by_client.get(c["client_id"])
    app = applications.get(c["application"], {})
    check(p is not None and app.get("provider") == ("!KeyOf", p.get("id")),
          f"authentik client {c['client_id']} is the provider of application {c['application']} in a blueprint")
    if p:
        a = p["attrs"]
        scopes = {m[1][1][1] for m in a.get("property_mappings", []) if isinstance(m, tuple)}
        check(a.get("issuer_mode") == "per_provider" and a.get("sub_mode") == "hashed_user_id"
              and a.get("include_claims_in_id_token") is True
              and PROFILE_MAPPING in scopes,
              f"authentik client {c['client_id']}: per-application issuer, hashed user ID as sub, groups in the ID token")
public = [c for c in ca_clients if by_client.get(c["client_id"], {}).get("attrs", {}).get("client_type") == "public"]
check([c["client_id"] for c in public] == ["kubernetes", "kubernetes-device"]
      and {u["url"] for u in by_client["kubernetes"]["attrs"]["redirect_uris"]}
      == {"http://localhost:8000", "http://localhost:18000"},
      "the public clients are kubelogin's kubernetes, with kubelogin's loopback redirect URIs, and mainbus "
      "kubeconfig's kubernetes-device")
# The command line's two clients (ADR-0017).
# A device code can be started by anyone and handed to a
# signed-in person as a link (https://auth.<domain>/device?code=...), so: the
# device code grant on kubernetes-device alone, which has nothing else (no
# authorization code, no redirect URI, no refresh token: no offline_access
# mapping) and 24-hour tokens; kubelogin's kubernetes keeps its code and refresh
# grants and offline_access, never the device code grant; and both authorize
# through MainBus's own flow, whose one stage is a consent stage in mode
# always_require (authentik's default consent stage remembers a consent for 4
# weeks, the implicit consent flow asks nothing).
_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_OFFLINE = "goauthentik.io/providers/oauth2/scope-offline_access"
_kb = blueprints.get("blueprints/kubernetes.yaml", {}).get("entries", [])
_kb_by_id = {e.get("id"): e for e in _kb if e.get("id")}
_k_prov = by_client.get("kubernetes", {}).get("attrs", {})
_kd_prov = by_client.get("kubernetes-device", {}).get("attrs", {})


def _scopes(attrs):
    return {m[1][1][1] for m in attrs.get("property_mappings", []) if isinstance(m, tuple) and m[0] == "!Find"}


_k_flow_ref = _k_prov.get("authorization_flow")
_k_flow = _kb_by_id.get(_k_flow_ref[1], {}) if isinstance(_k_flow_ref, tuple) and _k_flow_ref[0] == "!KeyOf" else {}
_k_bindings = [e for e in _kb if e["model"] == "authentik_flows.flowstagebinding"
               and e["identifiers"].get("target") == _k_flow_ref]
_k_stages = [_kb_by_id.get(b["identifiers"]["stage"][1], {}) for b in _k_bindings
             if isinstance(b["identifiers"].get("stage"), tuple)]
check(_k_flow.get("model") == "authentik_flows.flow"
      and _k_flow.get("attrs", {}).get("designation") == "authorization"
      and _k_flow.get("attrs", {}).get("authentication") == "require_authenticated"
      and _kd_prov.get("authorization_flow") == _k_flow_ref
      and len(_k_stages) == 1 and _k_stages[0].get("model") == "authentik_stages_consent.consentstage"
      and _k_stages[0].get("attrs") == {"mode": "always_require"}
      and all(w in _k_flow.get("attrs", {}).get("title", "")
              for w in ("act as you in Kubernetes", "Approve only if you started it yourself", "do not continue")),
      "cluster access: kubernetes and kubernetes-device authorize through MainBus's own flow (blueprint "
      "kubernetes.yaml), for people signed in, whose one stage is a consent stage in mode always_require, its title "
      "the warning")
check(_kd_prov.get("client_type") == "public" and _kd_prov.get("grant_types") == [_DEVICE_GRANT]
      and not _kd_prov.get("redirect_uris") and _OFFLINE not in _scopes(_kd_prov)
      and _scopes(_kd_prov) == _scopes(_k_prov) - {_OFFLINE} and _kd_prov.get("access_token_validity") == "hours=24"
      and _kd_prov.get("access_code_validity") == "minutes=10",
      "cluster access: kubernetes-device is public, the device code grant only, no redirect URI, kubernetes' scopes "
      "without offline_access (no refresh token), 24-hour tokens, a code good for 10 minutes")
check(_DEVICE_GRANT not in _k_prov.get("grant_types", []) and _OFFLINE in _scopes(_k_prov)
      and _k_prov.get("grant_types") == ["authorization_code", "refresh_token"],
      "cluster access: kubelogin's kubernetes keeps the authorization code and refresh token grants and "
      "offline_access, never the device code grant")
_cli_kc = (ROOT / "cli/src/targets/kubeconfig.rs").read_text()
_ui_kc = (ROOT / "rust/src/ui/kubectl.rs").read_text()
check('pub const CLIENT_ID: &str = "kubernetes-device";' in _cli_kc
      and 'pub const KUBERNETES_CLIENT: &str = "kubernetes-device";' in _ui_kc
      and {"application": "kubernetes-device", "client_id": "kubernetes-device"} in ca_clients,
      "cluster access: mainbus kubeconfig and the MainBus UI's /kubectl/cluster name kubernetes-device, which the API "
      "server trusts (cluster_access_oidc_clients)")
if LV:
    dropin = yaml.safe_load((OUT / "rke2-cluster-access.yaml").read_text())
host_dir, pod_dir = ca_vars["cluster_access_host_dir"], ca_vars["cluster_access_pod_dir"]
if LV:
    check(dropin["kube-apiserver-arg+"] == [f"authentication-config={pod_dir}/{ca_vars['cluster_access_config_name']}"]
          and dropin["kube-apiserver-extra-mount+"] == [f"{host_dir}:{pod_dir}:ro"],
          "RKE2 drop-in appends the API server argument and the directory mount")
# RKE2 mounts any argument's path that exists on the node as a single file,
# which would hide later changes from the API server's reload.
check(pod_dir != host_dir and not pod_dir.startswith(("/etc/rancher", "/var/lib/rancher")),
      f"the API server reads its configuration at a path that does not exist on the node ({pod_dir})")
if LV:
    check(not any(k.removesuffix("+").startswith("kube-apiserver-arg")
                  and any("authentication-config" in str(a) for a in v) for k, v in first.items()),
          "config.yaml leaves the authentication configuration to the cluster_access drop-in")
# The API server starts with --authentication-config from its first boot, so
# 45-cluster-access.yml only rewrites the file (reloaded without a restart):
# rke2_server runs cluster_access's first_start.yml before the installer's
# snapshot. It writes a configuration without authenticators (Kubernetes
# v1.36.5 validation allows zero), and only when none exists, so a later run
# never replaces the real one. The drop-in has one writer, dropin.yml, so
# cluster_access never sees it changed (tests/cluster_access/stub_run.yml
# runs both).


def walk(tasks):
    """Every task in a task list, blocks included."""
    out = []
    for t in tasks:
        out += [t] + walk(t.get("block", []) + t.get("rescue", []) + t.get("always", []))
    return out


if LV:
    empty_authn = yaml.safe_load((OUT / "authentication-config-empty.yaml").read_text())
    check(empty_authn == {"apiVersion": release["cluster_access"]["authentication_config_api"],
                          "kind": "AuthenticationConfiguration", "jwt": []},
          "the first start's authentication configuration has no authenticator and nothing else")
ca_tasks = {p.stem: yaml.safe_load(p.read_text()) for p in (ca_role / "tasks").glob("*.yml")}
ansible_tasks = [t for p in (ROOT / "ansible").rglob("tasks/*.yml") for t in walk(yaml.safe_load(p.read_text()) or [])]
dropin_writers = [t for t in ansible_tasks
                  if (t.get("ansible.builtin.template") or {}).get("src") == "rke2-cluster-access.yaml.j2"]
check(len(dropin_writers) == 1 and dropin_writers[0] in walk(ca_tasks.get("dropin") or [])
      and all(any(t.get("ansible.builtin.include_tasks") == "dropin.yml" for t in walk(ca_tasks.get(f) or []))
              for f in ("main", "first_start")),
      "one task writes the cluster access drop-in (dropin.yml), used by cluster_access and by the first start")
empty_writes = [t.get("ansible.builtin.template") for t in walk(ca_tasks.get("first_start") or [])
                if (t.get("ansible.builtin.template") or {}).get("src") == "authentication-config-empty.yaml.j2"]
real_writes = [t.get("ansible.builtin.template") for t in walk(ca_tasks.get("main") or [])
               if (t.get("ansible.builtin.template") or {}).get("src") == "authentication-config.yaml.j2"]
check(len(empty_writes) == 1 and len(real_writes) == 1 and empty_writes[0].get("force") is False
      and empty_writes[0].get("dest") == real_writes[0].get("dest") and empty_writes[0].get("mode") == real_writes[0].get("mode"),
      "the first start writes the authentication configuration only if none exists, at cluster_access's path and mode")
check(all(any(t.get("ansible.builtin.include_tasks") == "selinux.yml" for t in walk(ca_tasks.get(f) or []))
          for f in ("main", "first_start")),
      "the first start and cluster_access label the directory with the same tasks (selinux.yml)")
first_start_at = rke2_main.find("tasks_from: first_start")
check(0 <= first_start_at < rke2_main.find("- name: Install RKE2\n")
      and any((t.get("ansible.builtin.include_role") or {}) == {"name": "cluster_access", "tasks_from": "first_start"}
              for t in rke2_main_tasks)
      and rke2_vars["rke2_server_dropin_dir"] == ca_vars["cluster_access_dropin_dir"],
      "rke2_server prepares the authentication configuration before the installer's snapshot, in the same drop-in directory")
check("cluster_access" not in rke2_restart_when,
      "the first start's files never restart RKE2 from rke2_server (its restart goes by config.yaml, resolv.conf, containerd, kubelet)")
# After the real configuration: wait until the API server applied it, by
# its sha256 in the metric last_config_info (Kubernetes v1.36.5,
# authenticationconfig/metrics), never by a fixed sleep.
ca_main_tasks = walk(ca_tasks.get("main") or [])
check(any(t.get("ansible.builtin.include_tasks") == "applied.yml" for t in ca_main_tasks)
      and "apiserver_authentication_config_controller_last_config_info" in ca_vars.get("cluster_access_applied_pattern", "")
      and not [t for f in ca_tasks.values() for t in walk(f or []) if "ansible.builtin.pause" in t or "ansible.builtin.wait_for" in t],
      "cluster_access waits for the API server to report the configuration's hash, without a fixed sleep")
up = yaml.safe_load((ROOT / "ansible/playbooks/up.yml").read_text())
order = [p["ansible.builtin.import_playbook"] for p in up]
check("45-cluster-access.yml" in order and order.index("45-cluster-access.yml") > order.index("40-flux.yml"),
      "mainbus up makes the API servers trust authentik after Flux")

# RBAC: each binding names an authentik group the blueprints create, with the prefix.
authentik_groups = {e["identifiers"]["name"] for doc in blueprints.values() for e in doc["entries"]
               if e["model"] == "authentik_core.group"}
rbac_docs = [d for d in yaml.safe_load_all((ROOT / "platform/cluster-access/rbac.yaml").read_text()) if d]
crbs = {d["metadata"]["name"]: d for d in rbac_docs if d["kind"] == "ClusterRoleBinding"}
expected = {"mainbus-admins": "cluster-admin", "mainbus-viewers": "view"}
# The operator's bindings; the customer groups' namespace list is checked in "groups 1B: kubernetes-ui".
check({(s["name"], d["roleRef"]["name"]) for d in crbs.values() if d["roleRef"]["name"] != "mainbus-namespace-list"
       for s in d["subjects"]}
      == {(prefix + g, r) for g, r in expected.items()} and set(expected) <= authentik_groups,
      f"RBAC: {', '.join(f'{prefix}{g} -> {r}' for g, r in expected.items())}, groups created in authentik")
# The MainBus UI's client refuses exactly those operator groups (ADR-0017):
# every UI sign-in passes an ID token through
# the UI's process, so the API server must never take one as more than a
# customer's. No other client refuses anything.
ca_refused = {c["client_id"]: c.get("refused_groups") or [] for c in ca_clients}
check({k: sorted(v) for k, v in ca_refused.items() if v} == {"mainbus-ui": sorted(expected)},
      f"cluster access: only the client mainbus-ui refuses groups, exactly the operator's {sorted(expected)} "
      f"({ca_refused})")
# mainbus kubeconfig --domain refuses to write a token of the same groups
# (cli/src/targets/kubeconfig.rs, OPERATOR_GROUPS): the API server and its
# CA there come from the UI's document. Read from rbac.yaml's cluster-wide
# bindings, so a new operator group there fails here until the CLI has it.
cluster_wide = {s["name"].removeprefix(prefix) for d in crbs.values()
                if d["roleRef"]["name"] != "mainbus-namespace-list" for s in d["subjects"]}
kubeconfig_rs = (ROOT / "cli/src/targets/kubeconfig.rs").read_text()
m = re.search(r"pub const OPERATOR_GROUPS: \[&str; \d+\] = \[([^\]]*)\];", kubeconfig_rs)
cli_operator_groups = sorted(re.findall(r'"([^"]+)"', m.group(1))) if m else None
check(cli_operator_groups == sorted(cluster_wide),
      f"mainbus kubeconfig --domain refuses exactly the groups rbac.yaml binds cluster-wide "
      f"(OPERATOR_GROUPS {cli_operator_groups}, rbac.yaml {sorted(cluster_wide)})")


def ca_refuses(rules, groups):
    """Whether a userValidationRules list of the template's one shape
    refuses a user in groups (already prefixed): None for another shape."""
    if not rules:
        return False
    if len(rules) != 1 or not rules[0].get("message"):
        return None
    m = re.fullmatch(r"!user\.groups\.exists\(g, g in \[((?:'[^']+'(?:, )?)+)\]\)", rules[0].get("expression", ""))
    if not m:
        return None
    return bool(set(re.findall(r"'([^']+)'", m.group(1))) & set(groups))


if LV:
    ca_rules = {j["issuer"]["audiences"][0]: j.get("userValidationRules") for j in authn["jwt"]}
    ca_cases = {c: [ca_refuses(ca_rules.get(c), [prefix + g]) for g in [*expected, "customer-admins",
                                                                      "customer-developers", "mainbus-vpn-users"]]
                for c in ca_rules}
    check(ca_cases.get("mainbus-ui") == [True] * len(expected) + [False] * 3
          and ca_refuses(ca_rules["mainbus-ui"], [prefix + "customer-admins", prefix + "mainbus-admins"]) is True
          and all(v == [False] * (len(expected) + 3) for c, v in ca_cases.items() if c != "mainbus-ui"),
          "API server: a mainbus-ui token is refused for mainbus-admins and mainbus-viewers (alone or with "
          f"customer groups) and accepted for the customer groups; other clients refuse nothing ({ca_cases})")
# The cluster access page installs the kubelogin of the release file: the
# documentation repository's check reads it there (CODE_DIR).
# <<< Cluster access <<<

# >>> Cluster UI: Headlamp (platform/headlamp) >>>
# One client among cluster_access_oidc_clients; no rights of its own; its OIDC
# settings match its blueprint; images are the release file's.
hl_hr = next(d for d in yaml.safe_load_all((ROOT / "platform/headlamp/helmrelease.yaml").read_text())
             if d and d.get("kind") == "HelmRelease")["spec"]["values"]
if LV:
    hl_hr = yaml.safe_load(resolve(yaml.safe_dump(hl_hr)))
hl_rel = release["cluster_ui"]["headlamp"]
if LV:
    hl_img = f"{hl_hr['image']['registry']}/{hl_hr['image']['repository']}:{hl_hr['image']['tag']}"
    check(hl_img == hl_rel["image"], "Headlamp runs the release file's image, by digest")
    # The third init container is the branding's (branding: headlamp-ui, below): it
    # runs the Flux plugin's image again, only for its shell and cp.
    check([c["image"] for c in hl_hr.get("initContainers", [])]
          == [hl_rel["plugins"]["flux"], hl_rel["plugins"]["kubevirt"], hl_rel["plugins"]["flux"]]
          and all("@sha256:" in i for i in hl_rel["plugins"].values()),
          "Headlamp's Flux and KubeVirt plugins are the release file's images, by digest")
    check(all(c["command"][-1] == "cp -r /plugins/. /headlamp/plugins/"
              for c in hl_hr["initContainers"][:2])
          and all(c["securityContext"].get("runAsNonRoot") is True
                  and c["securityContext"].get("allowPrivilegeEscalation") is False
                  for c in hl_hr["initContainers"]),
          "Headlamp's plugin init containers only copy (the plugins' /plugins, the branding's two files), as "
          "non-root without privilege escalation")
    check(hl_hr["clusterRoleBinding"]["create"] is False and hl_hr["config"]["unsafeUseServiceAccountToken"] is False,
          "Headlamp's service account is bound to nothing and never used for requests")
    hl_oidc = hl_hr["config"]["oidc"]
    hl_client = next((c for c in ca_clients if c["client_id"] == hl_oidc["clientID"]), None)
    check(hl_client is not None and hl_oidc["issuerURL"] == f"https://{ak_host}/application/o/{hl_client['application']}/",
          "Headlamp signs in with a client the API server trusts, at that client's issuer")
    hl_p = by_client.get(hl_oidc["clientID"], {}).get("attrs", {})
    hl_uris = {(u.get("redirect_uri_type", "authorization"), resolve(u["url"]))
               for u in hl_p.get("redirect_uris", [])}
    cb = hl_oidc["callbackURL"]
    logout = cb.rsplit("/", 1)[0] + "/encoded-clusters/" + base64.urlsafe_b64encode(
        hl_hr["config"]["inClusterContextName"].encode()).decode().rstrip("=") + "/login"
    check(hl_p.get("client_type") == "confidential" and hl_uris == {("authorization", cb), ("logout", logout)},
          f"Headlamp's blueprint: confidential, redirect {cb}, post-logout {logout}")
    hl_ing = hl_hr["ingress"]
    check([h["host"] for h in hl_ing["hosts"]] == [cb.split("/")[2]] == hl_ing["tls"][0]["hosts"],
          "Headlamp's Ingress serves its callback's host")
    check(cb == resolve("https://${headlamp_host}/oidc-callback"),
          "Headlamp's base URL and callback are ${headlamp_host}, from mainbus_hostnames.headlamp")
    ca_file = next((a.split("=", 1)[1] for a in hl_hr["config"]["extraArgs"] if a.startswith("-oidc-ca-file=")), "")
    ca_vol = next((v for v in hl_hr["volumes"] if "secret" in v), {})
    ca_mnt = next((m for m in hl_hr["volumeMounts"] if m["name"] == ca_vol.get("name")), {})
    check(ca_vol.get("secret", {}).get("secretName") == hl_ing["tls"][0]["secretName"]
          and ca_file == f"{ca_mnt.get('mountPath')}/ca.crt",
          "Headlamp trusts authentik through the ca.crt of its own Ingress certificate")
    hl_ref = next(e["valueFrom"]["secretKeyRef"] for e in hl_hr["env"] if e["name"] == "OIDC_CLIENT_SECRET")
hl_keys = set()
for _env in ENVS:
    for e in generated_secrets(_env):
        hl_keys |= {(e["namespace"], e["name"], k, str(s.get("template", ""))) for k, s in e.get("data", {}).items()}
if LV:
    check(any(k[:3] == ("mainbus-headlamp", hl_ref["name"], hl_ref["key"])
              and k[3] == "${mainbus-authentik/authentik-client-headlamp/client-secret}" for k in hl_keys),
          "Headlamp's client secret is generated from the same value as authentik-client-headlamp")

# The cluster health probe (platform/headlamp/README.md, "The health probe on
# hcloud"). Headlamp 0.47.0 polls GET /clusters/<context>/healthz every 5 s
# (frontend/src/lib/k8s/api/v1/clusterApi.ts, testClusterHealth), also before a
# token exists. The hcloud API server answers anonymous requests on /readyz
# alone (cluster_access, ADR-0038), so that poll gets 401 while someone is on
# the sign-in dialog and the red "Lost connection to the cluster" banner shows
# when the sign-in ends. The fix is a Traefik rewrite of that one path to
# /readyz, on its own Ingress (as Forgejo's git-limit.yaml, so that a missing
# Middleware costs the rewrite and never the console); anonymous access stays
# /readyz alone.
HL_HP_FILE = ROOT / "platform/headlamp/health-probe.yaml"
hl_hp_docs = ({(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(HL_HP_FILE.read_text()) if d}
              if HL_HP_FILE.is_file() else {})
hl_hp_hr = next(d for d in yaml.safe_load_all((ROOT / "platform/headlamp/helmrelease.yaml").read_text())
                if d and d.get("kind") == "HelmRelease")["spec"]["values"]
hl_hp_ctx = hl_hp_hr["config"]["inClusterContextName"]
hl_hp_mw = hl_hp_docs.get(("Middleware", "headlamp-readyz"), {})
hl_hp_ing = hl_hp_docs.get(("Ingress", "headlamp-health"), {})
hl_hp_ann = (hl_hp_ing.get("metadata") or {}).get("annotations") or {}
hl_hp_spec = hl_hp_ing.get("spec") or {}
hl_hp_paths = [p for r in hl_hp_spec.get("rules", []) for p in r["http"]["paths"]]
hl_hp_chart = hl_hp_hr["ingress"]
check(set(hl_hp_docs) == {("Middleware", "headlamp-readyz"), ("Ingress", "headlamp-health")}
      and "health-probe.yaml" in yaml.safe_load((ROOT / "platform/headlamp/kustomization.yaml").read_text())["resources"]
      and all(d["metadata"].get("namespace") == "mainbus-headlamp" for d in hl_hp_docs.values()),
      "Headlamp: platform/headlamp/health-probe.yaml holds the Middleware headlamp-readyz and the Ingress "
      "headlamp-health, in mainbus-headlamp, and the Kustomization lists the file")
check(hl_hp_ctx == "${mainbus_environment}"
      and (hl_hp_mw.get("spec") or {}) == {"replacePath": {"path": f"/clusters/{hl_hp_ctx}/readyz"}},
      "Headlamp: the Middleware headlamp-readyz rewrites the path to /clusters/<context>/readyz and does nothing "
      "else (replacePath only: no header, no redirect, no regex)")
check(hl_hp_ann.get("traefik.ingress.kubernetes.io/router.middlewares")
      == "mainbus-headlamp-headlamp-readyz@kubernetescrd"
      and set(hl_hp_ann) == {"traefik.ingress.kubernetes.io/router.middlewares", ENTRYPOINTS}
      and hl_hp_ann.get(ENTRYPOINTS) == hl_hp_chart["annotations"][ENTRYPOINTS]
      and hl_hp_spec.get("ingressClassName") == hl_hp_chart["ingressClassName"]
      and hl_hp_spec.get("tls") == [{"secretName": t["secretName"], "hosts": t["hosts"]} for t in hl_hp_chart["tls"]]
      and [r["host"] for r in hl_hp_spec.get("rules", [])] == [h["host"] for h in hl_hp_chart["hosts"]],
      "Headlamp: the Ingress headlamp-health has the chart Ingress's class, host, entrypoints and certificate, "
      "and the Middleware headlamp-readyz (<namespace>-<name>@kubernetescrd), no other annotation")
check(len(hl_hp_paths) == 1 and hl_hp_paths[0].get("pathType") == "Exact"
      and hl_hp_paths[0].get("path") == f"/clusters/{hl_hp_ctx}/healthz"
      and hl_hp_paths[0]["backend"]["service"] == {"name": hl_hp_hr["fullnameOverride"], "port": {"name": "http"}},
      "Headlamp: the Ingress headlamp-health takes exactly /clusters/<context>/healthz (Exact, the one path Headlamp "
      "0.47.0 polls), for Headlamp's own Service, and nothing else")
# The fix must not widen what an anonymous caller may ask the API server.
ca_anon_stanza = [
    (ROOT / f"ansible/roles/cluster_access/templates/{n}").read_text().split("\nanonymous:\n", 1)[1].split("{% endif %}")[0]
    if "\nanonymous:\n" in (ROOT / f"ansible/roles/cluster_access/templates/{n}").read_text() else ""
    for n in ("authentication-config.yaml.j2", "authentication-config-empty.yaml.j2")]
check(all(yaml.safe_load("anonymous:\n" + st)["anonymous"] == {"enabled": True, "conditions": [{"path": "/readyz"}]}
          if st else False for st in ca_anon_stanza),
      "cluster_access: both authentication configurations admit anonymous requests on /readyz alone (Headlamp's "
      "health probe is rewritten to it, never opened up)")
# <<< Cluster UI <<<

# >>> branding: headlamp-ui >>>
# MainBus's name and logo in Headlamp (a hand-written plugin delivered by an
# init container from a ConfigMap, platform/headlamp/README.md, "Branding")
# and in the MainBus UI (rust/static). By configuration and mounted files
# only; the brand files are the kit's, byte for byte.
hlb_dir = ROOT / "platform/headlamp/branding"
hlb_doc = next(d for d in yaml.safe_load_all((ROOT / "platform/headlamp/helmrelease.yaml").read_text())
               if d and d.get("kind") == "HelmRelease")["spec"]["values"]
hlb_kust = yaml.safe_load((hlb_dir / "kustomization.yaml").read_text()) if (hlb_dir / "kustomization.yaml").exists() else {}
hlb_gen = next((g for g in hlb_kust.get("configMapGenerator", []) if g.get("name") == "headlamp-branding"), {})
hlb_main = (hlb_dir / "main.js").read_text() if (hlb_dir / "main.js").exists() else ""
hlb_pkg_text = (hlb_dir / "package.json").read_text() if (hlb_dir / "package.json").exists() else "{}"
hlb_pkg = json.loads(hlb_pkg_text)
HLB_BRANDED = {  # data: URI in main.js, in order -> the file of assets/ it is
    "hardstaq-mainbus-lockup-mark-horizontal_for-light-backgrounds.svg": "rust/static/logo-light.svg",
    "hardstaq-mainbus-lockup-mark-horizontal_for-dark-backgrounds.svg": "rust/static/logo-dark.svg",
    "hardstaq-icon-square.svg": None,
}
check("-app-name=MainBus" in hlb_doc["config"]["extraArgs"]
      and not [a for a in hlb_doc["config"]["extraArgs"] if a.startswith("-app-name=") and a != "-app-name=MainBus"],
      "Headlamp is named MainBus (-app-name=MainBus): the tab title and the name it shows")
hlb_flux = next((c for c in hlb_doc.get("initContainers", []) if c["name"] == "plugin-flux"), {})
hlb_ic = next((c for c in hlb_doc.get("initContainers", []) if c["name"] == "plugin-branding"), {})
check([c["name"] for c in hlb_doc.get("initContainers", [])] == ["plugin-flux", "plugin-kubevirt", "plugin-branding"],
      "Headlamp's init containers: the Flux plugin, the KubeVirt plugin (both still copied), then the branding")
check(hlb_ic.get("image") == hlb_flux.get("image") and "@sha256:" in hlb_ic.get("image", "")
      and hlb_ic.get("securityContext") == hlb_flux.get("securityContext")
      and SIZING.SIZING_REF.sub(lambda m: m.group(2), json.dumps(hlb_ic.get("resources")))
      == SIZING.SIZING_REF.sub(lambda m: m.group(2), json.dumps(hlb_flux.get("resources"))),
      "Headlamp's branding init container runs the already pinned Flux plugin image (a shell and cp), by digest, "
      "with that container's security context and resources (their sizing defaults): no new image")
check(hlb_ic.get("command", [])[:2] == ["/bin/sh", "-c"] and len(hlb_ic.get("command", [])) == 3
      and hlb_ic["command"][2] == (
          "if [ -f /branding/main.js ] && [ -f /branding/package.json ]; then "
          "mkdir -p /headlamp/plugins/mainbus-branding && "
          "cp -L /branding/main.js /branding/package.json /headlamp/plugins/mainbus-branding/; fi"),
      "Headlamp's branding init container copies main.js and package.json DEREFERENCED (cp -L: the ConfigMap's "
      "files are symlinks) into /headlamp/plugins/mainbus-branding, and exits 0 when the ConfigMap is absent")
hlb_vol = next((v for v in hlb_doc["volumes"] if v["name"] == "mainbus-branding"), {})
hlb_cm = hlb_vol.get("configMap", {})
check(hlb_cm.get("name") == "headlamp-branding" and hlb_cm.get("optional") is True and "items" not in hlb_cm,
      "Headlamp's branding ConfigMap volume is optional (a missing ConfigMap never stops the console) and whole")
hlb_mounts = [(c["name"], m) for c in hlb_doc["initContainers"] for m in c["volumeMounts"]
              if m["name"] == "mainbus-branding"]
check(hlb_mounts == [("plugin-branding", {"name": "mainbus-branding", "mountPath": "/branding", "readOnly": True})]
      and not [m for m in hlb_doc["volumeMounts"] if m["name"] == "mainbus-branding"],
      "Headlamp's branding ConfigMap is mounted as a directory (no subPath, read only) in the branding init "
      "container only, never in Headlamp itself")
hlb_sum = hashlib.sha256((hlb_dir / "main.js").read_bytes() + (hlb_dir / "package.json").read_bytes()).hexdigest() \
    if hlb_main else ""
check((hlb_doc.get("podAnnotations") or {}).get("checksum/branding") == hlb_sum,
      f"Headlamp's pod annotation checksum/branding is the sha256 of branding/main.js followed by "
      f"branding/package.json ({hlb_sum}): the files are copied at start, so a change restarts the pods")
check(hlb_gen.get("files") == ["main.js", "package.json"] and hlb_kust.get("namespace") == "mainbus-headlamp"
      and (hlb_gen.get("options") or hlb_kust.get("generatorOptions") or {}).get("disableNameSuffixHash") is True
      and ((hlb_gen.get("options") or hlb_kust.get("generatorOptions") or {}).get("annotations") or {}).get(
          "kustomize.toolkit.fluxcd.io/substitute") == "disabled"
      and "branding" in yaml.safe_load((ROOT / "platform/headlamp/kustomization.yaml").read_text())["resources"],
      "Headlamp's ConfigMap headlamp-branding: main.js and package.json, a fixed name, Flux substitution off, "
      "in the platform/headlamp Kustomization")
check(hlb_pkg.get("main") == "main.js" and hlb_pkg.get("name") == "mainbus-branding"
      and re.fullmatch(r"\^?0\.\d+\.\d+", hlb_pkg.get("devDependencies", {}).get("@kinvolk/headlamp-plugin", "")),
      "Headlamp's branding plugin: package.json names it, points at main.js and carries the devDependency "
      "@kinvolk/headlamp-plugin (Headlamp 0.46.0 did not replace the logo without it)")
hlb_uris = re.findall(r"'data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)'", hlb_main)
hlb_files = list(HLB_BRANDED)
hlb_decoded = [base64.b64decode(u) for u in hlb_uris]
check(len(hlb_uris) == 3 and hlb_decoded == [(hlb_dir / "assets" / n).read_bytes() for n in hlb_files],
      "Headlamp's branding plugin inlines the three brand files of branding/assets, byte for byte: the lockup "
      "for a light and for a dark theme, the square icon for the collapsed sidebar")
check("registerAppLogo" in hlb_main and not re.search(r"\b(fetch|XMLHttpRequest|eval|import|require|registerAppTheme|"
                                                        r"innerHTML|document\.write)\b", hlb_main)
      and "${" not in hlb_main and "`" not in hlb_main
      and "logoType === 'small'" in hlb_main and "themeName === 'dark'" in hlb_main
      and "/(^| - )Headlamp$/, '$1MainBus'" in hlb_main and "document.head" in hlb_main,
      "Headlamp's branding plugin only registers the app logo (by logoType and themeName) and renames the "
      "product in the tab title: no request, no theme, no template literal or ${ for Flux, no HTML injected")
check(all(((hlb_dir / "assets" / n).read_bytes().startswith(b"<svg ") and b"<script" not in (hlb_dir / "assets" / n).read_bytes()
           and b"<image" not in (hlb_dir / "assets" / n).read_bytes() and b"href" not in (hlb_dir / "assets" / n).read_bytes()
           and not re.search("[\u2013\u2014\u00b7]", (hlb_dir / "assets" / n).read_text(encoding="utf-8")))
          for n in hlb_files)
      and all((ROOT / target).read_bytes() == (hlb_dir / "assets" / n).read_bytes()
              for n, target in HLB_BRANDED.items() if target),
      "The brand files of platform/headlamp/branding/assets are plain SVG (no script, no link, no dash or middle "
      "dot), and the two lockups are the very files the MainBus UI serves")
check("branding_prime/kit/" in (hlb_dir / "assets/README.md").read_text()
      and all(n in (hlb_dir / "assets/README.md").read_text() for n in hlb_files)
      and "branding_prime/kit/" in (ROOT / "rust/static/README.md").read_text(),
      "Every directory holding brand files has a README naming the kit path they were copied from")
check(not [p for d in ("platform/headlamp", "rust/static")
           for p in (ROOT / d).rglob("*") if p.is_file() and re.search("[\u2013\u2014\u00b7]", p.read_text(errors="replace"))],
      "Headlamp's and the MainBus UI's branding files: no en or em dash and no middle dot")
# The MainBus UI: the lockup in the header (by the scheme), the tab icon, and
# the three files served from the binary with their own content type.
mbu_static = sorted(p.name for p in (ROOT / "rust/static").iterdir())
mbu_mod = re.split(r"^#\[cfg\(test\)\]$", (ROOT / "rust/src/ui/mod.rs").read_text(), flags=re.M)[0]  # not its tests
mbu_pages = (ROOT / "rust/src/ui/pages.rs").read_text()
check(mbu_static == ["README.md", "favicon.svg", "logo-dark.svg", "logo-light.svg", "style.css"]
      and all((ROOT / "rust/static" / n).read_bytes().startswith(b"<svg ") for n in mbu_static if n.endswith(".svg"))
      and mbu_mod.count('"image/svg+xml"') == 3
      and all(f'include_str!("../../static/{n}")' in mbu_mod for n in mbu_static if n != "README.md"),
      "MainBus UI: rust/static holds the stylesheet and three SVG text files, each embedded in the binary and "
      "served as image/svg+xml (no PNG or ICO: the checks read rust/static as text)")
check('<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">' in mbu_pages
      and '<source media="(prefers-color-scheme: dark)" srcset="/static/logo-dark.svg">' in mbu_pages
      and 'src="/static/logo-light.svg" alt="MainBus"' in mbu_pages,
      "MainBus UI: every page carries the tab icon and the lockup for the page's colour scheme (alt MainBus)")
check('Tool { key: "authentik", name: "Identity", function: "Sign-in, password and MFA (authentik)", path: "/if/user/" }' in mbu_mod
      and '"Account"' not in mbu_mod,
      "MainBus UI: the tile that links to authentik is called Identity (the word of the naming page and the website), "
      "with the function line \"Sign-in, password and MFA (authentik)\"")
check("Sign in with authentik" not in (ROOT / "platform/monitoring-metrics/README.md").read_text()
      and re.search(r"Sign in with\s+MainBus", (ROOT / "platform/monitoring-metrics/README.md").read_text()),
      "Grafana's README names its sign-in button as the configuration does (auth.generic_oauth.name): Sign in "
      "with MainBus")
# <<< branding: headlamp-ui <<<

# >>> KubeVirt: virtual machines (platform/vms) >>>
# The operators are the releases' manifests, unchanged; the versions of
# KubeVirt, its operator image and virtctl agree; the migratable StorageClass
# is what ADR-0015 and Longhorn require; the example VM is never applied by
# Flux.
fn = release["vms"]
for name, operator_env in (("kubevirt", "KUBEVIRT_VERSION"), ("cdi", "OPERATOR_VERSION")):
    e = fn[name]
    d = ROOT / "platform" / e["manifests_dir"]
    vendored = d / e["manifest_url"].rsplit("/", 1)[1]
    check(vendored.is_file() and hashlib.sha256(vendored.read_bytes()).hexdigest() == e["manifest_sha256"],
          f"platform/{e['manifests_dir']}/{vendored.name} is the release's manifest, unchanged (manifest_sha256)")
    check(f"/download/{e['version']}/" in e["manifest_url"] and e["image"].split("@")[0].endswith(":" + e["version"]),
          f"vms.{name}: manifest URL and operator image are {e['version']}")
    deploys = [doc for doc in yaml.safe_load_all(vendored.read_text()) if doc and doc.get("kind") == "Deployment"]
    envs = {v["name"]: v.get("value") for doc in deploys
            for c in doc["spec"]["template"]["spec"]["containers"] for v in c.get("env", [])}
    check(envs.get(operator_env) == e["version"],
          f"vms.{name}: the operator deploys {e['version']} ({operator_env})")
    kd = yaml.safe_load((d / "kustomization.yaml").read_text())
    check(kd["resources"] == [vendored.name]
          and any(yaml.safe_load(p["patch"]) == {"$patch": "delete", "apiVersion": "v1", "kind": "Namespace",
                                                  "metadata": {"name": name}} for p in kd.get("patches", []))
          and (ROOT / f"platform/vms/operators/namespace-{name}.yaml").is_file(),
          f"vms.{name}: the manifest's namespace {name} is deleted there and lives in "
          f"platform/vms/operators/namespace-{name}.yaml")
vc = release["toolchain"]["workstation"]["virtctl"]
check(vc["version"] == fn["kubevirt"]["version"]
      and vc["url"].endswith(f"/download/{vc['version']}/virtctl-{vc['version']}-linux-amd64")
      and vc["binaries"] == [{"name": "virtctl", "path": vc["url"].rsplit("/", 1)[1]}]
      and re.fullmatch(r"[0-9a-f]{64}", vc["sha256"]),
      f"virtctl in the workstation tools is KubeVirt's {fn['kubevirt']['version']}, checksum pinned")

# Every namespace MainBus owns is named mainbus-<component>, so a customer
# namespace (ADR-0024, which refuses the prefix) never collides with one.
# Upstream namespaces keep the names their manifests and docs assume:
# KubeVirt's and CDI's, which the VM component itself creates
# (platform/vms/operators), so that an environment without it (Hetzner
# Cloud, ADR-0038) has neither. Listed here, explicitly.
UPSTREAM_NAMESPACES = {"kubevirt", "cdi"}
ns_kustomization = yaml.safe_load((ROOT / "platform/namespaces/kustomization.yaml").read_text())
ns_defined = [doc["metadata"]["name"] for r in ns_kustomization["resources"]
              for doc in yaml.safe_load_all((ROOT / "platform/namespaces" / r).read_text())
              if doc and doc.get("kind") == "Namespace"]
ns_unprefixed = sorted(n for n in ns_defined if not re.match(r"^mainbus-", n))
check(ns_defined and not ns_unprefixed,
      f"platform/namespaces: every namespace starts with mainbus- {ns_unprefixed or ''}")
_vms_ops = yaml.safe_load((ROOT / "platform/vms/operators/kustomization.yaml").read_text())
_vms_ns = [doc["metadata"]["name"] for r in _vms_ops["resources"] if r.endswith(".yaml")
           for doc in yaml.safe_load_all((ROOT / "platform/vms/operators" / r).read_text())
           if doc and doc.get("kind") == "Namespace"]
check(sorted(_vms_ns) == sorted(UPSTREAM_NAMESPACES)
      and [f"namespace-{n}.yaml" for n in _vms_ns] == [r for r in _vms_ops["resources"] if r.startswith("namespace-")],
      f"platform/vms/operators: the upstream namespaces {sorted(UPSTREAM_NAMESPACES)} are its own, "
      f"one namespace-<name>.yaml each ({_vms_ns})")
for env in ENVS:
    _ns_ks = {d["metadata"]["name"]: d["spec"]["path"] for f in sorted((FLUX / env).glob("*.yaml"))
              for d in yaml.safe_load_all(f.read_text())
              if d and d.get("kind") == "Kustomization" and d.get("apiVersion", "").startswith("kustomize.toolkit")}
    check(("./platform/vms/operators" in _ns_ks.values()) == vm_component(env),
          f"{env}: the namespaces kubevirt and cdi (vms-operators) exist exactly where the VM component is selected")
check(sorted(f.name for f in (ROOT / "platform/namespaces").glob("*.yaml") if f.name != "kustomization.yaml")
      == sorted(f"{n}.yaml" for n in ns_defined) == sorted(ns_kustomization["resources"]),
      "platform/namespaces: one file per namespace, named after it, each listed in kustomization.yaml")

# Its replica count is Longhorn's default-replica-count, which is the
# environment's storage.replicas: a numberOfReplicas written here would be a
# number after Flux's substitution, which a StorageClass refuses.
sc = yaml.safe_load((ROOT / "platform/vms/instance/storageclass.yaml").read_text())
lh_values = next(d for d in yaml.safe_load_all((ROOT / "platform/longhorn/helmrelease.yaml").read_text())
                 if d and d.get("kind") == "HelmRelease")["spec"]["values"]
check(sc["kind"] == "StorageClass" and sc["metadata"]["name"] == "longhorn-migratable"
      and sc["provisioner"] == "driver.longhorn.io" and sc.get("allowVolumeExpansion") is True
      and all(isinstance(v, str) for v in sc["parameters"].values())
      and sc["parameters"].get("migratable") == "true" and "fsType" not in sc["parameters"]
      and "numberOfReplicas" not in sc["parameters"]
      and lh_values["defaultSettings"]["defaultReplicaCount"] == "${storage_replicas}",
      "longhorn-migratable: Longhorn, migratable (RWX Block), replicas from Longhorn's default, which is "
      "storage.replicas")
# CDI rates a class degraded unless it has RWX and a smart clone, and its
# alert CDIDefaultStorageClassDegraded fires unless the default or the
# virt-default class is not degraded (CDI 1.67.0,
# pkg/controller/storageprofile-controller.go computeMetrics,
# pkg/monitoring/rules/alerts/operator.go). longhorn-migratable is the
# virt-default class and clones with Longhorn's CSI clone; longhorn stays the
# cluster default for everything else.
sc_ann = sc["metadata"].get("annotations", {})
check(sc_ann.get("storageclass.kubevirt.io/is-default-virt-class") == "true"
      and "storageclass.kubernetes.io/is-default-class" not in sc_ann
      and lh_values["persistence"]["defaultClass"] is True,
      "longhorn-migratable is CDI's default class for VM disks; longhorn stays the cluster default")
check(sc_ann.get("cdi.kubevirt.io/clone-strategy") == "csi-clone",
      "longhorn-migratable: CDI clones with Longhorn's CSI clone (smart clone), not a host-assisted copy")
# CDI takes the newest of several virt-default classes; MainBus declares one.
# Vendored upstream manifests are not MainBus's declarations.
virt_default = sorted(str(shown(f)) for d in ("platform", "clusters", "layouts", "ansible")
                      for f in tree(d).rglob("*") if f.suffix in (".yaml", ".yml", ".j2")
                      and "/operators/" not in str(f) and "is-default-virt-class" in f.read_text())
check(virt_default == ["platform/vms/instance/storageclass.yaml"],
      f"exactly one StorageClass is the virt-default class {virt_default}")
kv_cr = yaml.safe_load((ROOT / "platform/vms/instance/kubevirt.yaml").read_text())
check(kv_cr["spec"]["infra"]["replicas"] == "${virtualization_infra_replicas}"
      and not kv_cr["spec"]["configuration"].get("developerConfiguration", {}).get("useEmulation"),
      "KubeVirt: infra replicas from the environment, hardware virtualisation (no emulation)")
# virt-operator writes its ServiceMonitor, PrometheusRule and monitoring Role
# only if monitorNamespace holds the ServiceAccount monitorAccount when it
# builds the install strategy (KubeVirt release-1.9, getMonitorNamespace),
# and the PrometheusRule only while the VMStatsCollector gate is off. Both
# point at kubevirt and a ServiceAccount vms-operators declares, so it
# exists before vms creates the resource and vms never waits for
# the monitoring stack. No pod runs as it.
_kv_spec = kv_cr["spec"]
_fo_dir = ROOT / "platform/vms/operators"
_fo_res = (yaml.safe_load((_fo_dir / "kustomization.yaml").read_text()) or {}).get("resources", [])
_kv_sa = [d for r in _fo_res if (_fo_dir / r).is_file() for d in yaml.safe_load_all((_fo_dir / r).read_text())
          if d and d.get("kind") == "ServiceAccount"]
check(_kv_spec.get("monitorNamespace") == "kubevirt" and _kv_spec.get("serviceMonitorNamespace") == "kubevirt"
      and len(_kv_sa) == 1 and _kv_sa[0]["metadata"] == {"name": _kv_spec.get("monitorAccount"), "namespace": "kubevirt"}
      and _kv_sa[0].get("automountServiceAccountToken") is False,
      "KubeVirt: monitorNamespace and serviceMonitorNamespace kubevirt, monitorAccount a ServiceAccount there that "
      "vms-operators declares, without a token")
check("VMStatsCollector" not in (_kv_spec["configuration"].get("developerConfiguration", {}).get("featureGates") or []),
      "KubeVirt: the VMStatsCollector gate is off, so virt-operator writes its PrometheusRule")
_kv_sa_users = sorted(str(shown(f)) for f in (ROOT / "platform").rglob("*.yaml")
                      if "/operators/kubevirt/" not in str(f) and f.name != "monitor-account.yaml"
                      and re.search(r"serviceAccount(Name)?:\s*" + re.escape(str(_kv_spec.get("monitorAccount"))) + r"\s*$",
                                    f.read_text(), re.M))
check(not _kv_sa_users, f"KubeVirt: no pod runs as the monitorAccount {_kv_sa_users or ''}")
# Only where the environment runs the VM component (vm_component).
for env in (e for e in ENVS if vm_component(e)):
    _fn_deps = {d["name"] for d in substituted(FLUX / f"{env}/vms.yaml")[0]["spec"].get("dependsOn", [])}
    check(not {n for n in _fn_deps if n.startswith("monitoring-")},
          f"{env}: vms does not wait for the monitoring stack to get KubeVirt's ServiceMonitor and rules {sorted(_fn_deps)}")
cdi_cr = yaml.safe_load((ROOT / "platform/vms/instance/cdi.yaml").read_text())
check(cdi_cr["spec"]["config"].get("scratchSpaceStorageClass") == "longhorn-nobackup",
      "CDI: scratch space on longhorn-nobackup (Filesystem, ReadWriteOnce, never backed up), never longhorn-migratable")
# Turning the VM component off (platform/vms/README.md, "Turning the VM
# component on and off"). Neither operator defaults uninstallStrategy, and an empty
# one lets the resource go with VMs and DataVolumes still there, which the
# uninstall then deletes with their disks (KubeVirt release-1.10
# pkg/virt-operator/webhooks/webhook.go, CDI release-v1.67
# pkg/apiserver/webhooks/cdi-validate.go). Flux runs the two Kustomizations'
# deletions at once, with no order, so it would remove the operators while
# they still uninstall: each leaves what it has installed (Orphan), and
# mainbus up removes it in order (the flux role's tasks/vms-off.yml).
check(kv_cr["spec"].get("uninstallStrategy") == "BlockUninstallIfWorkloadsExist"
      and cdi_cr["spec"].get("uninstallStrategy") == "BlockUninstallIfWorkloadsExist",
      "KubeVirt and CDI: uninstallStrategy BlockUninstallIfWorkloadsExist, so neither goes while VMs, VM instances "
      "or DataVolumes exist")
_vm_ks = {d["metadata"]["name"]: d for f in sorted((ROOT / "layouts/components/vms").glob("vms*.yaml"))
          for d in yaml.safe_load_all(f.read_text()) if d and d.get("kind") == "Kustomization"}
check(sorted(_vm_ks) == ["vms", "vms-operators"]
      and all(d["spec"].get("deletionPolicy") == "Orphan" and d["spec"].get("prune") is True
              for d in _vm_ks.values()),
      "layouts/components/vms: vms and vms-operators prune what they no longer apply, and leave what they "
      f"applied when they are deleted (deletionPolicy: Orphan; mainbus up removes it) {sorted(_vm_ks)}")
# cdi-operator writes its own ServiceMonitor (cdi/service-monitor-cdi), which
# authenticates with the Secret cdi-metrics-reader-token. Alloy has no Secret
# access outside its namespace (platform/monitoring-metrics/README.md), so without
# a Role it never scrapes CDI and the operator's own `or vector(0)` rules
# fire CDIOperatorDown. KubeVirt grants get on that one Secret, nothing else.
fn_inst = ROOT / "platform/vms/instance"
fn_docs = {(d["kind"], d["metadata"]["name"]): d for f in sorted(fn_inst.glob("*.yaml")) if f.name != "kustomization.yaml"
           for d in yaml.safe_load_all(f.read_text()) if d}
alloy_sa = next(s for d in yaml.safe_load_all((ROOT / "platform/monitoring-collector/rbac.yaml").read_text())
                if d and d["kind"] == "RoleBinding" for s in d["subjects"])
cdi_roles = [d for (k, _), d in fn_docs.items() if k == "Role"]
cdi_bindings = [d for (k, _), d in fn_docs.items() if k == "RoleBinding"]
check(len(cdi_roles) == 1 and cdi_roles[0]["metadata"].get("namespace") == "cdi"
      and cdi_roles[0]["rules"] == [{"apiGroups": [""], "resources": ["secrets"],
                                     "resourceNames": ["cdi-metrics-reader-token"], "verbs": ["get"]}]
      and len(cdi_bindings) == 1 and cdi_bindings[0]["metadata"].get("namespace") == "cdi"
      and cdi_bindings[0]["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role",
                                         "name": cdi_roles[0]["metadata"]["name"]}
      and cdi_bindings[0]["subjects"] == [alloy_sa] and alloy_sa == {"kind": "ServiceAccount", "name": "alloy",
                                                                     "namespace": "mainbus-monitoring"}
      and any(r in yaml.safe_load((fn_inst / "kustomization.yaml").read_text())["resources"]
              for r in {f.name for f in fn_inst.glob("*.yaml")
                        if any(d and d.get("kind") == "Role" for d in yaml.safe_load_all(f.read_text()))}),
      "KubeVirt lets Alloy read cdi-metrics-reader-token only, so CDI's ServiceMonitor is scraped")
fn_readme = (ROOT / "platform/vms/README.md").read_text()
check("cdi-metrics-reader-token" in fn_readme,
      "platform/vms/README.md says monitoring scrapes CDI through cdi-metrics-reader-token")
check("KubeVirt is not scraped" not in fn_readme and "monitor-account" in fn_readme,
      "platform/vms/README.md says how KubeVirt is scraped (monitor-account)")

# The example is documentation: no kustomization lists it, and no Flux
# Kustomization's path would pick it up (a path without kustomization.yaml
# applies every YAML below it).
examples = ROOT / "platform/vms/examples"
listed_examples = [str(shown(k)) for k in (ROOT / "platform").rglob("kustomization.yaml")
                   for r in (yaml.safe_load(k.read_text()) or {}).get("resources", [])
                   if (k.parent / r).resolve() == examples.resolve() or examples.resolve() in (k.parent / r).resolve().parents]
flux_paths = [flux_path(doc) for fk in sorted(FLUX.glob("*/*.yaml")) for doc in substituted(fk)
              if isinstance(doc, dict) and doc.get("kind") == "Kustomization" and "spec" in doc]
covering = [str(shown(p)) for p in flux_paths
            if (p.resolve() == examples.resolve() or p.resolve() in examples.resolve().parents)
            and not (p / "kustomization.yaml").exists()]
check(any(examples.glob("*.yaml")) and not listed_examples and not covering,
      f"platform/vms/examples is never applied by Flux {listed_examples or covering or ''}")
ex = [d for f in sorted(examples.glob("*.yaml")) for d in yaml.safe_load_all(f.read_text()) if d]
ex_dv = [d for d in ex if d["kind"] == "DataVolume"]
check(bool(ex_dv) and all(d["spec"]["storage"]["storageClassName"] == sc["metadata"]["name"]
                          and d["spec"]["storage"]["accessModes"] == ["ReadWriteMany"]
                          and d["spec"]["storage"]["volumeMode"] == "Block"
                          and d["spec"]["source"]["http"].get("checksum", "").startswith("sha256:") for d in ex_dv),
      "the example's DataVolume is a migratable volume (ReadWriteMany, Block) imported with a checksum")
# <<< KubeVirt <<<

# >>> Forgejo sign-in through authentik (platform/forgejo/README.md) >>>
# Forgejo's login source "MainBus" (registered by the login-source sidecar, a
# HelmRelease postRenderers patch) and its blueprint agree: client ID,
# issuer and discovery URL, redirect URI, grants, scopes, admin group; the
# secrets are the generated pair; Forgejo trusts mainbus-ca through its own
# Ingress certificate; no account linking by name or email.
if LV:
    fj = yaml.safe_load(resolve(yaml.safe_dump(fj_hr)))
FJ_HR_TEXT = (ROOT / "platform/forgejo/helmrelease.yaml").read_text()
fj_doc = next(d for d in yaml.safe_load_all(FJ_HR_TEXT) if d and d.get("kind") == "HelmRelease")
fj_patches = [p for r in fj_doc["spec"].get("postRenderers") or [] for p in (r.get("kustomize") or {}).get("patches") or []]
fj_dep_ops = [op for p in fj_patches if p.get("target") == {"kind": "Deployment", "name": "forgejo"}
              for op in (yaml.safe_load(p.get("patch", "")) or [])]
fj_sidecars = [op["value"] for op in fj_dep_ops
               if op.get("op") == "add" and op.get("path") == "/spec/template/spec/initContainers/-"]
if LV:
    gs = yaml.safe_load(resolve(yaml.safe_dump(fj_sidecars[0]))) if len(fj_sidecars) == 1 else {}
    gs_env = {e["name"]: e.get("value") for e in gs.get("env", [])}
    gs_refs = {e["name"]: e["valueFrom"].get("secretKeyRef") for e in gs.get("env", []) if "valueFrom" in e}
    # The source's settings, under the chart's former gitea.oauth key names.
    src = {"name": gs_env.get("SOURCE_NAME"), "provider": gs_env.get("PROVIDER"),
           "autoDiscoverUrl": gs_env.get("AUTO_DISCOVER_URL"), "scopes": gs_env.get("SCOPES") or "",
           "groupClaimName": gs_env.get("GROUP_CLAIM_NAME"), "adminGroup": gs_env.get("ADMIN_GROUP"),
           "groupTeamMap": gs_env.get("GROUP_TEAM_MAP") or "",
           "groupTeamMapRemoval": {"true": True, "false": False}.get(gs_env.get("GROUP_TEAM_MAP_REMOVAL"))}
    fj_src = [src]
    check("oauth" not in fj["gitea"] and len(fj_sidecars) == 1 and src["provider"] == "openidConnect"
          and gs_refs.get("OAUTH_KEY") == {"name": "forgejo-oauth", "key": "key", "optional": True}
          and gs_refs.get("OAUTH_SECRET") == {"name": "forgejo-oauth", "key": "secret", "optional": True}
          and not {"OAUTH_KEY", "OAUTH_SECRET"} & set(k for k, v in gs_env.items() if v is not None),
          "Forgejo has one OIDC login source, registered by the login-source sidecar and not the chart (no "
          "gitea.oauth), its client ID and secret only from the Secret forgejo-oauth (optional: the pod starts "
          "without it)")
fj_p = providers.get("forgejo", (None, {}))[1].get("attrs", {})
fj_app = next((s for s, a in applications.items() if a.get("provider") == ("!KeyOf", providers.get(
    "forgejo", (None, {}))[1].get("id"))), None)
if LV:
    check(fj_app is not None and src.get("autoDiscoverUrl")
          == f"https://{ak_host}/application/o/{fj_app}/.well-known/openid-configuration"
          and fj_p.get("issuer_mode") == "per_provider",
          f"Forgejo discovers authentik at its application's issuer (https://{ak_host}/application/o/{fj_app}/)")
    # Forgejo 15.0.10: ROOT_URL + "user/oauth2/" + <source name> + "/callback".
    fj_cb = fj["gitea"]["config"]["server"]["ROOT_URL"].rstrip("/") + "/user/oauth2/" + src.get("name", "") + "/callback"
    check(fj_p.get("client_type") == "confidential"
          and [resolve(u["url"]) for u in fj_p.get("redirect_uris", [])] == [fj_cb],
          f"Forgejo's blueprint: confidential, redirect URI {fj_cb} (root URL and source name)")
check({"authorization_code", "refresh_token"} <= set(fj_p.get("grant_types") or []),
      "Forgejo's authentik provider allows the authorization code and refresh token grants")
fj_scopes = {"profile" if m[1][1][1] == PROFILE_MAPPING else m[1][1][1].rsplit("scope-", 1)[-1]
             for m in fj_p.get("property_mappings", []) if isinstance(m, tuple)}
if LV:
    check(set(src.get("scopes", "").split(",")) == fj_scopes == {"openid", "email", "profile"},
          "Forgejo asks for openid, email and profile (groups), the scopes its provider maps")
    check(src.get("groupClaimName") == "groups" and src.get("adminGroup") == "mainbus-admins"
          and "mainbus-admins" in authentik_groups,
          "Forgejo makes members of authentik's mainbus-admins administrators, from the groups claim")
fj_gen = {}
for _env in ENVS:
    for e in generated_secrets(_env):
        fj_gen[(_env, e["namespace"], e["name"])] = e.get("data", {})
for _env in sorted({k[0] for k in fj_gen}):
    o = fj_gen.get((_env, "mainbus-forgejo", "forgejo-oauth"), {})
    check(o.get("key") == {"value": fj_p.get("client_id")}
          and o.get("secret") == {"template": "${mainbus-authentik/authentik-client-forgejo/client-secret}"}
          and "client-secret" in fj_gen.get((_env, "mainbus-authentik", "authentik-client-forgejo"), {}),
          f"{_env}: forgejo-oauth holds the client ID and the same secret "
          "as authentik-client-forgejo")
check(any(e["name"] == "MAINBUS_FORGEJO_CLIENT_SECRET"
          and e["valueFrom"]["secretKeyRef"] == {"name": "authentik-client-forgejo", "key": "client-secret"}
          for e in ak_hr["worker"].get("env", []))
      and fj_p.get("client_secret") == ("!Env", "MAINBUS_FORGEJO_CLIENT_SECRET"),
      "Forgejo's blueprint reads its client secret on the worker from authentik-client-forgejo")
if LV:
    fj_ca = next((v for v in fj.get("extraVolumes", []) if v.get("name") == "mainbus-ca"), {})
    fj_mnts = [next((m["mountPath"] for m in fj.get(k, []) if m["name"] == "mainbus-ca"), None)
               for k in ("extraInitVolumeMounts", "extraContainerVolumeMounts")]
    fj_dirs = next((e["value"] for e in fj.get("deployment", {}).get("env", []) if e["name"] == "SSL_CERT_DIR"), "")
    check(fj_ca.get("secret", {}).get("secretName") == fj["ingress"]["tls"][0]["secretName"]
          and {i["key"] for i in fj_ca["secret"].get("items", [])} == {"ca.crt"}
          and fj_mnts[0] == fj_mnts[1] and fj_mnts[0] in fj_dirs.split(":") and "/etc/ssl/certs" in fj_dirs.split(":"),
          "Forgejo (init containers and server) trusts authentik through the ca.crt of its own Ingress certificate, "
          "next to the public roots")
    check("cert-manager.io/cluster-issuer" not in (fj["ingress"].get("annotations") or {}),
          "Forgejo's Ingress certificate is declared before the pod, not by ingress-shim")
    fj_cfg = fj["gitea"]["config"]
    check(fj_cfg["service"]["DISABLE_REGISTRATION"] is True
          and fj_cfg["oauth2_client"]["ENABLE_AUTO_REGISTRATION"] is True
          and fj_cfg["oauth2_client"]["ACCOUNT_LINKING"] == "disabled",
          "Forgejo: no local sign-up, accounts created on first authentik sign-in, never linked by name or email")
    check(fj_cfg["service"].get("DEFAULT_USER_VISIBILITY") == "limited"
          and fj_cfg["service"].get("DEFAULT_ORG_VISIBILITY") == "limited"
          and fj_cfg["service"].get("ALLOWED_USER_VISIBILITY_MODES") == "public,limited,private"
          and fj_cfg["service"].get("REQUIRE_SIGNIN_VIEW") is False,
          "Forgejo: new users and organisations are limited (public repositories only for signed-in users), "
          "every mode still selectable, anonymous viewing left as the default")
for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    ks = substituted(env_dir / "forgejo.yaml")[0]["spec"]
    deps = {d["name"] for d in ks["dependsOn"]}
    check({"authentik", "forgejo-certificate"} <= deps,
          f"{env_dir.name}: forgejo waits for authentik (orders the first install) and its certificate")

# >>> The login-source sidecar (platform/forgejo/README.md, "While authentik is down") >>>
# A native sidecar (restartPolicy Always) appended to the chart's init
# containers by the HelmRelease's postRenderers: the chart's image and
# configure-gitea's environment and volumes, so the CLI finds app.ini and
# the database; a loop that never ends on an error (a sidecar that exits
# takes the pod out of Ready: measured on kind, Kubernetes 1.37); a startup
# probe that passes within its bound, so Forgejo's start waits for one
# attempt at most.
if LV:
    check(gs.get("name") == "login-source" and gs.get("restartPolicy") == "Always"
          and gs.get("image") == release["git"]["forgejo"]["image"]
          and gs.get("image", "").endswith("@" + fj_hr["image"]["digest"]),
          "login-source: a native sidecar (restartPolicy Always) on the chart's Forgejo image, the release file's, "
          "by digest")
# Chart 17.3.1's configure-gitea environment (templates/gitea/deployment.yaml,
# rootless), and deployment.env.
GS_CHART_ENV = {"GITEA_APP_INI": "/data/gitea/conf/app.ini", "GITEA_CUSTOM": "/data/gitea",
                "GITEA_WORK_DIR": "/data", "GITEA_TEMP": "/tmp/gitea", "HOME": "/data/gitea/git"}
if LV:
    check(fj_hr["image"].get("rootless") is True
          and all(gs_env.get(k) == v for k, v in GS_CHART_ENV.items())
          and all(gs_env.get(e["name"]) == e["value"] for e in fj.get("deployment", {}).get("env", [])),
          "login-source: configure-gitea's GITEA_* and HOME, and deployment.env (SSL_CERT_DIR)")
    gs_mounts = {m["name"]: m["mountPath"] for m in gs.get("volumeMounts", [])}
    check(gs_mounts.get("data") == "/data" and gs_mounts.get("temp") == "/tmp"
          and gs_mounts.get("mainbus-ca") == fj_mnts[0] and set(gs_mounts) == {"data", "temp", "mainbus-ca"},
          "login-source: the chart's data and temp volumes and mainbus-ca where the init containers have them, "
          "nothing else")
    gs_args = gs.get("args") or [""]
    gs_script = gs_args[0]
    gs_bash = subprocess.run(["bash", "-n"], input=gs_script, capture_output=True, text=True)
    check(gs.get("command") == ["bash", "-c"] and len(gs_args) == 1 and gs_bash.returncode == 0,
          f"login-source: one bash script, valid bash {gs_bash.stderr.strip()}")
    gs_code = [ln.split("#", 1)[0] for ln in gs_script.splitlines()]
    check(not [ln for ln in gs_code if re.search(r"\bset\s+-[a-z]*[eux]|\bset\s+-o\b|\bexit\s+[1-9]", ln)]
          and "trap 'exit 0' TERM" in gs_script and re.search(r"while :; do", gs_script)
          and "sleep \"$1\" & wait $!" in gs_script,
          "login-source: no set -e, -u or -x and no exit on an error: one loop that only SIGTERM ends, at once "
          "(sleep in the background and wait)")
    gs_cli = re.findall(r"(\S+ )?forgejo admin auth (\S+)", gs_script)
    check(sorted({c for _, c in gs_cli}) == ["add-oauth", "list", "update-oauth"]
          and all(t.strip() == '"$COMMAND_TIMEOUT"' for t, _ in gs_cli)
          and "update-oauth --id \"$id\"" in gs_script,
          "login-source: the chart's commands (auth list, add-oauth, update-oauth --id), each under timeout "
          "(goth's discovery has no timeout)")
GS_FLAGS = {"--name": "SOURCE_NAME", "--provider": "PROVIDER", "--key": "OAUTH_KEY", "--secret": "OAUTH_SECRET",
            "--auto-discover-url": "AUTO_DISCOVER_URL", "--scopes": "SCOPES",
            "--group-claim-name": "GROUP_CLAIM_NAME", "--admin-group": "ADMIN_GROUP",
            "--group-team-map": "GROUP_TEAM_MAP", "--group-team-map-removal=": "GROUP_TEAM_MAP_REMOVAL"}
if LV:
    check(all(re.search(re.escape(f) + (r'"\$' if f.endswith("=") else r' "\$') + v + '"', gs_script)
              for f, v in GS_FLAGS.items()) and src["groupTeamMapRemoval"] is not None,
          "login-source: every setting the chart passed, from its variable; removal as =true or =false, so false "
          "turns it off")
    gs_vars = set(re.findall(r"\$([A-Z][A-Z0-9_]*)", gs_script))
    check(gs_vars <= set(gs_env) | set(gs_refs),
          f"login-source: every variable the script reads is in its env {sorted(gs_vars - set(gs_env) - set(gs_refs))}")
    # Flux substitutes the HelmRelease: braces would be Flux's own variables.
    check("${" not in gs_script.replace("$${", ""),
          "login-source: the script writes its variables as $var, never with braces (Flux substitutes the file)")
    check(not [ln for ln in gs_code if "log " in ln and "OAUTH_SECRET" in ln]
          and "grep -vF -e \"$OAUTH_SECRET\"" in gs_script,
          "login-source: never logs the client secret, and drops any output line that holds it")
    gs_probe = gs.get("startupProbe") or {}
gs_marker = "/tmp/login-source/first-pass"
if LV:
    gs_first = int(gs_env.get("FIRST_PASS_SECONDS") or 0)
    check(gs_probe.get("exec", {}).get("command") == ["cat", gs_marker]
          and "dir=/tmp/login-source" in gs_script and 'touch "$dir/first-pass"' in gs_script
          and 0 < gs_first <= 30
          and gs_probe.get("periodSeconds", 10) * gs_probe.get("failureThreshold", 3) >= 2 * gs_first,
          f"login-source: the startup probe reads the first pass's mark, written within FIRST_PASS_SECONDS "
          f"({gs_first} s), and allows at least twice that")
    check(0 < int(gs_env.get("COMMAND_TIMEOUT") or 0) <= 60 and int(gs_env.get("RECHECK_SECONDS") or 0) >= 300,
          "login-source: each command bounded (at most 60 s), the settings re-applied no more often than every 5 min")
    gs_sc = gs.get("securityContext") or {}
    check(gs_sc.get("runAsNonRoot") is True and gs_sc.get("runAsUser") == 1000 and gs_sc.get("runAsGroup") == 1000
          and gs_sc.get("allowPrivilegeEscalation") is False and gs_sc.get("capabilities") == {"drop": ["ALL"]}
          and gs_sc.get("readOnlyRootFilesystem") is True,
          "login-source: the chart's container security context, and a read-only root")
    check({"cpu", "memory"} <= set((gs.get("resources") or {}).get("requests") or {})
          and "memory" in (gs.get("resources") or {}).get("limits", {}),
          "login-source: requests CPU and memory, and a memory limit")
    # <<< The login-source sidecar <<<
    # <<< Forgejo sign-in <<<

    # SOPS (ADR-0003): Flux's key secret, the creation rules, and no Secret in
    # clear anywhere Flux reads from.
    sops_secret = yaml.safe_load((OUT / "sops-age-secret.yaml").read_text())
    check(sops_secret["metadata"] == {"name": "sops-age", "namespace": "flux-system"},
          "SOPS key secret is sops-age in flux-system")
    check(list(sops_secret["stringData"]) == ["age.agekey"],
          "SOPS key secret has one key ending in .agekey (what kustomize-controller reads)")
    check(sops_secret["stringData"]["age.agekey"] == (OUT / "age.key").read_text(),
          "SOPS key secret carries the whole age key file")

# The deploy key and the age key never land on node 1's disk: no flux task
# writes a file from a secret template, the secrets reach kubectl on stdin,
# and every task that sees them is no_log.
KEY_TEMPLATES = ("flux-sync-secret.yaml", "sops-age-secret.yaml")
flux_tasks = {f.name: yaml.safe_load(f.read_text()) or [] for f in sorted((ROOT / "ansible/roles/flux/tasks").glob("*.yml"))}
writes_keys = [f"{f}: {t.get('name')}" for f, ts in flux_tasks.items() for t in ts
               if {"ansible.builtin.template", "ansible.builtin.copy"} & set(t)
               and any(k in yaml.safe_dump(t) for k in KEY_TEMPLATES)]
check(not writes_keys, f"no flux task writes the deploy key or the age key to a file on the node {writes_keys or ''}")
stdin_applies = [t for t in flux_tasks.get("main.yml", []) if t.get("ansible.builtin.include_tasks") == "apply.yml"
                 and all(k in str(t.get("vars", {}).get("flux_apply_stdin", "")) for k in KEY_TEMPLATES)
                 and t["vars"].get("flux_apply_files") == ["-"]]
check(len(stdin_applies) == 1, "the flux role applies the sync secret and the SOPS key secret from stdin (-f -)")
kubectl_tasks = [t for t in flux_tasks.get("apply.yml", []) if "ansible.builtin.command" in t]
check(bool(kubectl_tasks) and all("flux_apply_stdin" in str(t["ansible.builtin.command"].get("stdin", ""))
                                  and t.get("no_log") in (True, "{{ flux_apply_stdin is defined }}")
                                  for t in kubectl_tasks),
      "apply.yml passes flux_apply_stdin to kubectl and hides those tasks' output (no_log)")

sops_rules = yaml.safe_load((DATA_ROOT / ".sops.yaml").read_text())["creation_rules"]
for env_dir in sorted(p for p in (DATA_ROOT / "clusters").iterdir() if p.is_dir()):
    rules = [r for r in sops_rules if r.get("path_regex", "").startswith(f"^clusters/{env_dir.name}/")]
    check(len(rules) == 1, f".sops.yaml has one creation rule for clusters/{env_dir.name}/")
    if len(rules) != 1:
        continue
    rule = rules[0]
    check(rule.get("encrypted_regex") == "^(data|stringData)$",
          f".sops.yaml rule for {env_dir.name} encrypts only data and stringData")
    recipients = [r.strip() for r in str(rule.get("age", "")).split(",") if r.strip()]
    check(recipients == [f"PLACEHOLDER_AGE_RECIPIENT_{env_dir.name}"]
          or (recipients and all(r.startswith("age1") for r in recipients)),
          f".sops.yaml rule for {env_dir.name} names age recipients or the placeholder")
# The provider's credentials (ADR-0038, ADR-0046): an hcloud environment's
# token file and an aws environment's key file each have their own rule,
# encrypted only to the operator's recipients (or the operator's
# placeholder), never to an environment's key, which the cluster holds,
# and with no encrypted_regex: every value is encrypted. The first rule
# that matches the file is the one sops uses.
_cluster_keys = {k.strip() for r in sops_rules if str(r.get("path_regex", "")).startswith("^clusters/")
                 for k in str(r.get("age", "")).split(",") if k.strip()}
for _env in ALL_ENVS:
    _prov = provider_of(_env)
    if _prov not in CLOUDS:
        continue
    _file = f"environments/{_env}/secrets/{_prov}.sops.yaml"
    _rule = next((r for r in sops_rules if re.search(str(r.get("path_regex", "^$")), _file)), None)
    _keys = [k.strip() for k in str((_rule or {}).get("age", "")).split(",") if k.strip()]
    check(_rule is not None and _rule.get("path_regex") == f"^environments/{_env}/secrets/{_prov}\\.sops\\.yaml$"
          and not _rule.get("encrypted_regex") and bool(_keys)
          and all(k == f"PLACEHOLDER_OPERATOR_RECIPIENT_{_env}" or (k.startswith("age1") and k not in _cluster_keys)
                  for k in _keys),
          f"{_env}: {_file} has its own .sops.yaml rule, every value encrypted only to the operator's recipients "
          f"(or PLACEHOLDER_OPERATOR_RECIPIENT_{_env}), never an environment's key {_rule or ''}")


def is_encrypted(doc):
    meta = doc.get("sops")
    return isinstance(meta, dict) and "mac" in meta and all(
        isinstance(v, str) and v.startswith("ENC[")
        for field in ("data", "stringData") for v in (doc.get(field) or {}).values())


plain = []
for f in sorted(p for top in ("clusters", "layouts", "platform") for p in tree(top).rglob("*")
                if p.suffix in (".yaml", ".yml", ".json") and p.is_file()):
    rel = shown(f)
    try:
        docs = [d for d in yaml.load_all(f.read_text(), Loader=TaggedLoader) if isinstance(d, dict)]
    except yaml.YAMLError as e:
        check(False, f"{rel} parses ({e})")
        continue
    is_sops_file = f.name.endswith(".sops.yaml")
    for doc in docs:
        has_values = doc.get("kind") == "Secret" and (doc.get("data") or doc.get("stringData"))
        if is_sops_file and not is_encrypted(doc):
            plain.append(f"{rel} (named .sops.yaml but not encrypted)")
        elif has_values and not (is_sops_file and is_encrypted(doc)):
            plain.append(f"{rel} (Secret {doc.get('metadata', {}).get('name')} in clear)")
check(not plain, f"no Secret with data or stringData in clear under clusters/ or platform/ {plain or ''}")


def has_sops_files(path):
    return path.is_file() and path.name.endswith(".sops.yaml") or path.is_dir() and any(path.rglob("*.sops.yaml"))


for fk in sorted(FLUX.glob("*/*.yaml")):
    for doc in substituted(fk):
        if doc and doc.get("kind") == "Kustomization" and "spec" in doc and has_sops_files(flux_path(doc)):
            check(doc["spec"].get("decryption") == {"provider": "sops", "secretRef": {"name": "sops-age"}},
                  f"{shown(fk)} applies SOPS files and decrypts them with sops-age")
# The FluxInstance's own sync Kustomization has no decryption: encrypted files
# must never be listed directly in clusters/<env>/kustomization.yaml.
for kfile in sorted((DATA_ROOT / "clusters").glob("*/kustomization.yaml")):
    listed = [r for r in yaml.safe_load(kfile.read_text()).get("resources", []) if has_sops_files(kfile.parent / r)]
    check(not listed, f"{shown(kfile)} lists no SOPS files (its sync cannot decrypt) {listed or ''}")

# Every Flux Kustomization applying a clusters/<env>/secrets/ directory
# decrypts, even before the first file is generated into it.
secret_paths = {}
for fk in sorted(FLUX.glob("*/*.yaml")):
    for doc in substituted(fk):
        if doc and doc.get("kind") == "Kustomization" and "spec" in doc:
            path = doc["spec"]["path"].removeprefix("./").rstrip("/")
            if path.startswith(f"clusters/{fk.parent.name}/secrets/"):
                secret_paths[path] = doc["spec"].get("decryption")
for path, dec in sorted(secret_paths.items()):
    check(dec == {"provider": "sops", "secretRef": {"name": "sops-age"}},
          f"Flux Kustomization for {path} decrypts with sops-age")

# Generated secrets (https://docs.hardstaq.com/mainbus/secrets.html): the
# declaration of each environment is valid as the generator itself sees it,
# and every file it declares lands in a directory a decrypting Flux
# Kustomization applies.
spec = importlib.util.spec_from_file_location(
    "mainbus_generated_secrets",
    ROOT / "ansible/roles/generated_secrets/library/mainbus_generated_secrets.py")
generator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(generator)
# The code's one copy is valid on its own, for the environments that have
# none (a new one, every environment repository's).
_shared_decl = (yaml.safe_load(SHARED_GENERATED.read_text()) or {}).get("mainbus_generated_secrets")
_shared_errs = generator.validate(_shared_decl, "acme") if isinstance(_shared_decl, list) and _shared_decl \
    else ["mainbus_generated_secrets is not a list of entries"]
check(not _shared_errs, f"{shown(SHARED_GENERATED)} declares the generated secrets every environment "
                        f"gets, valid {_shared_errs or ''}")
# Files are relative to clusters/<env>/secrets/ and resolved by the
# generator's own secret_path, so this checks the paths a run would write.
declared_envs = []
for env_dir in ENV_DIRS:
    # An environment's own copy replaces the shared one only from
    # group_vars/hypervisor/ (the group the generator runs on): from
    # group_vars/all.yml the shared hypervisor copy would still win, and two
    # files of its own would replace each other, never merge.
    _own = own_generated(env_dir.name)
    check(len(_own) <= 1 and all(f.parent.name == "hypervisor" and f.parent.parent.name == "group_vars" for f in _own),
          f"{env_dir.name}: mainbus_generated_secrets is the shared copy, or one copy of its own in "
          f"inventory/group_vars/hypervisor/ {[str(f.relative_to(env_dir)) for f in _own] if _own else ''}")
    # An environment repository's own copy may differ on purpose.
    declared = generated_secrets(env_dir.name)
    declared_envs.append(env_dir.name)
    errors = generator.validate(declared, env_dir.name)
    check(not errors, f"{env_dir.name}: mainbus_generated_secrets is valid {errors or ''}")
    for e in declared if not errors else []:
        path = generator.secret_path(e, env_dir.name)
        check(str(Path(path).parent) in secret_paths,
              f"{env_dir.name}: {path} is applied by a Flux Kustomization with decryption")
check(bool(declared_envs), f"at least one environment declares generated secrets {declared_envs}")

# The generator refuses a file that names the environment, leaves its
# secrets directory, or is not <component>/<name>.sops.yaml.
for bad, why in (("clusters/local/secrets/x/a.sops.yaml", "carries the environment's path"),
                 ("/abs/x/a.sops.yaml", "is absolute"),
                 ("../x/a.sops.yaml", "contains '..'"),
                 ("x/../a.sops.yaml", "contains '..'"),
                 ("x/y/a.sops.yaml", "must be <component>/<name>.sops.yaml"),
                 ("a.sops.yaml", "must be <component>/<name>.sops.yaml"),
                 ("x/a.yaml", "must end in .sops.yaml"),
                 ("x/b.sops.yaml", "must be named after the Secret")):
    errs = generator.validate([{"file": bad, "name": "a", "namespace": "x",
                                "data": {"k": {"generate": "password"}}}], "local")
    check(len(errs) == 1 and why in errs[0],
          f"generator refuses file {bad} ({why}) {errs if len(errs) != 1 or why not in errs[0] else ''}")
check(not generator.validate([{"file": "x/a.sops.yaml", "name": "a", "namespace": "x",
                               "data": {"k": {"generate": "password"}}}], "local")
      and generator.secret_path({"file": "x/a.sops.yaml"}, "acme") == "clusters/acme/secrets/x/a.sops.yaml",
      "generator resolves <component>/<name>.sops.yaml under clusters/<env>/secrets/")

# What a run generates (plan, groups, resolve), on in-memory entries: an
# existing file is never generated again, a group is generated whole or not
# at all, templates and hashes resolve, and a loop of templates is refused.
def gen_entry(name, **data):
    return {"file": f"x/{name}.sops.yaml", "name": name, "namespace": "x", "data": data}


lone = gen_entry("lone", k={"generate": "password"})
db = gen_entry("db", password={"generate": "password"})
app = gen_entry("app", url={"template": "postgres://app:${x/db/password}@db"})
hashed = gen_entry("admin", token={"generate": "base64"}, token_hash={"template": "${x/admin/token}", "hash": "argon2id"})
gen_group = [lone, db, app]
check(sorted(sorted(e["name"] for e in g) for g in generator.groups(gen_group)) == [["app", "db"], ["lone"]],
      "generator groups entries linked by a template, and only those")
existing = {generator.secret_path(lone, "local")}
create, present, errors, _waiting = generator.plan(gen_group, "local", existing.__contains__)
check([sorted(e["name"] for e in g) for g in create] == [["app", "db"]] and present == list(existing) and not errors,
      "generator plans only the groups whose files are all missing; an existing file is not generated again")
existing = {generator.secret_path(db, "local")}
create, present, errors, _waiting = generator.plan(gen_group, "local", existing.__contains__)
check([e["name"] for g in create for e in g] == ["lone"] and present == [] and len(errors) == 1
      and errors[0].startswith("These files share generated values, but only some exist. Missing: "
                               "clusters/local/secrets/x/app.sops.yaml. Existing: clusters/local/secrets/x/db.sops.yaml."),
      "generator refuses a group where only some files exist" + ("" if len(errors) == 1 else f" {errors}"))
vals = generator.resolve([db, app], gen=lambda spec: "s3cret")
check(vals == {"x/db": {"password": "s3cret"}, "x/app": {"url": "postgres://app:s3cret@db"}},
      "generator resolves a template to the value it refers to")
vals = generator.resolve([hashed], gen=lambda spec: "t0ken")
try:
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    Argon2id.verify_phc_encoded(b"t0ken", vals["x/admin"]["token_hash"])
    hash_ok = vals["x/admin"]["token"] == "t0ken" and vals["x/admin"]["token_hash"].startswith("$argon2id$")
except Exception:  # any failure to verify is the finding
    hash_ok = False
check(hash_ok, "generator resolves a hashed template to an argon2id hash of the value, and keeps the value")
loop = [gen_entry("a", k={"template": "${x/b/k}"}), gen_entry("b", k={"template": "${x/a/k}"})]
try:
    generator.resolve(loop)
    loop_err = None
except ValueError as e:
    loop_err = str(e)
check(loop_err is not None and loop_err.startswith("templates refer to each other in a loop: "),
      "generator refuses templates that refer to each other in a loop" + ("" if loop_err else " (no error)"))

# A file the environment types in (typed_secrets.yml) is never generated,
# even when the shared declaration has it (a
# generated backup-store got 403 InvalidAccessKeyId from Hetzner), and a
# file the provider must issue is refused while it is not typed.
store = gen_entry("backup-store", **{"access-key-id": {"generate": "password"}})
kept, errors = generator.without_typed([lone, store], [store["file"]], {store["file"]: "Hetzner issues it."})
check([e["name"] for e in kept] == ["lone"] and not errors,
      "generator skips a Secret declared in typed_secrets.yml, and a required typed one that is typed passes")
create, present, errors, _waiting = generator.plan(kept, "hsample", set().__contains__)
check([e["name"] for g in create for e in g] == ["lone"] and not errors,
      "generator plans no typed Secret, so mainbus secrets-init never writes random values for it")
kept, errors = generator.without_typed([lone, store], [], {store["file"]: "Hetzner issues it."})
check(len(errors) == 1 and errors[0].startswith("x/backup-store.sops.yaml must be typed in, never generated: "
                                                "Hetzner issues it. Declare it in the environment's typed_secrets.yml"),
      f"generator refuses a required typed Secret that typed_secrets.yml does not declare {errors}")
kept, errors = generator.without_typed(gen_group, [db["file"]])
check(len(errors) == 1 and "x/app, key url: refers to ${x/db/password}, which typed_secrets.yml declares" in errors[0],
      f"generator refuses a template that refers to a typed Secret {errors}")
check(not generator.without_typed(gen_group, [])[1] and generator.without_typed(gen_group, [])[0] == gen_group,
      "generator keeps the whole declaration when nothing is typed")

# A copy (copy:, logs-store of backup-store): generated with its source
# when neither exists, copied from the source's file when that exists or is
# typed in, waiting while a typed source is missing, and never with a key
# of its own or from a copy.
src = gen_entry("src", key={"generate": "password"}, secret={"generate": "password"})
cpy = gen_entry("cpy", key={"copy": "x/src/key"}, secret={"copy": "x/src/secret"}, host={"value": "h"})
check(not generator.validate([src, cpy], "local"), "generator accepts a copy of every key but literals")
_c, _p, _e, _w = generator.plan([src, cpy], "local", set().__contains__)
check([sorted(e["name"] for e in g) for g in _c] == [["cpy", "src"]] and not _e and not _w
      and generator.resolve(_c[0], gen=lambda spec: "v")["x/cpy"] == {"key": "v", "secret": "v", "host": "h"},
      "generator generates a copy with its source when neither exists, the same values")
_have = {generator.secret_path(src, "local")}
_c, _p, _e, _w = generator.plan([src, cpy], "local", _have.__contains__)
check([[e["name"] for e in g] for g in _c] == [["cpy"]] and not _e and not _w
      and generator.resolve(_c[0], read=lambda rid: {"key": "K", "secret": "S"})["x/cpy"]
      == {"key": "K", "secret": "S", "host": "h"},
      "generator copies from the source's file when the source exists, instead of refusing a half group")
_kept, _e = generator.without_typed([src, cpy], [src["file"]])
_c, _p, _e2, _w = generator.plan(_kept, "local", set().__contains__, [src, cpy])
check(not _e and not _c and not _e2 and _w == [generator.secret_path(cpy, "local")],
      "generator lets the copy of a typed Secret wait while that is not typed yet")
_c, _p, _e2, _w = generator.plan(_kept, "local", _have.__contains__, [src, cpy])
check([[e["name"] for e in g] for g in _c] == [["cpy"]] and not _w,
      "generator copies a typed Secret once it is typed in")
# A file is never created for a Secret that another file of the
# environment holds already (a typed logs-store, say): two
# Flux Kustomizations would apply it, each over the other.
_c, _p, _e, _w = generator.plan([src, cpy], "local", _have.__contains__)
_dup = generator.duplicates(_c, "local", {("x", "cpy"): {"clusters/local/secrets/other/cpy.sops.yaml"}})
check(len(_dup) == 1 and "clusters/local/secrets/other/cpy.sops.yaml already holds" in _dup[0]
      and not generator.duplicates(_c, "local", {("x", "cpy"): {generator.secret_path(cpy, "local")}})
      and not generator.duplicates(_c, "local", {}),
      f"generator refuses to create a Secret another file of the environment holds already {_dup}")
_held_root = Path(tempfile.mkdtemp(prefix="mainbus-held-"))
try:
    (_held_root / "clusters/local/secrets/m").mkdir(parents=True)
    (_held_root / "clusters/local/secrets/m/a.sops.yaml").write_text(
        "apiVersion: v1\nkind: Secret\nmetadata:\n  name: a\n  namespace: ns\nstringData:\n  k: ENC[x]\n")
    (_held_root / "clusters/local/secrets/m/README.md").write_text("metadata: {name: b, namespace: ns}\n")
    check(generator.held_secrets(str(_held_root), "local") == {("ns", "a"): {"clusters/local/secrets/m/a.sops.yaml"}},
          "generator reads which Secret each SOPS file of the environment holds from its clear metadata")
finally:
    shutil.rmtree(_held_root)
for _bad, _why in ((gen_entry("m", key={"copy": "x/src/key"}, other={"generate": "password"}),
                    "copies every key but literals"),
                   (gen_entry("m", key={"copy": "x/src/nokey"}), "which is not declared"),
                   (gen_entry("m", key={"copy": "x/cpy/key"}), "which is a copy itself")):
    _errs = generator.validate([src, cpy, _bad], "local")
    check(len(_errs) == 1 and _why in _errs[0], f"generator refuses a copy that {_why} {_errs}")

# Flux ignores spec.healthChecks when spec.wait is true (kustomize-controller
# docs, "Wait"): a Kustomization with both would silently skip its checks.
for fk in sorted(FLUX.rglob("*.yaml")):
    for doc in substituted(fk):
        if isinstance(doc, dict) and doc.get("kind") == "Kustomization" and "spec" in doc:
            s = doc["spec"]
            check(not (s.get("wait") and s.get("healthChecks")),
                  f"{shown(fk)} does not combine wait with healthChecks")


# The Flux dependency graph of each environment, as kustomize-controller sees
# it: every Kustomization is applied by the sync (listed in
# clusters/<env>/kustomization.yaml), every dependsOn names one that exists,
# there is no cycle, each Namespace has one owner, every object lands in a
# namespace that its own Kustomization or one it depends on creates, and
# custom resources applied directly wait for the Kustomization that installs
# their CRDs. A mistake in any of these only shows on a real cluster, as a
# Kustomization that never becomes Ready.
BUILTIN_NAMESPACES = {"default", "kube-system", "kube-public", "flux-system"}
# API groups Flux Kustomizations apply objects of directly, and the Flux
# Kustomization whose HelmRelease installs the CRDs (None: Kubernetes, RKE2 or
# Flux itself). A new group must be added here, with its provider.
CRD_PROVIDERS = {
    "": None, "apps": None, "rbac.authorization.k8s.io": None, "networking.k8s.io": None,
    "helm.cattle.io": None,  # RKE2's helm-controller
    "helm.toolkit.fluxcd.io": None, "source.toolkit.fluxcd.io": None, "kustomize.toolkit.fluxcd.io": None,
    "cert-manager.io": "cert-manager",
    "postgresql.cnpg.io": "cnpg",
    # Backups (ADR-0031): Longhorn's RecurringJobs, the plugin's
    # ObjectStore.
    "longhorn.io": "longhorn", "barmancloud.cnpg.io": "barman-cloud",
    "monitoring.coreos.com": "monitoring-metrics",
    # KubeVirt: the upstream operator manifests and the StorageClass.
    "apiextensions.k8s.io": None, "scheduling.k8s.io": None, "storage.k8s.io": None,
    "kubevirt.io": "vms-operators", "cdi.kubevirt.io": "vms-operators",
    # The support organisation's bootstrap Job (platform/forgejo/support).
    "batch": None,
    # Customer namespaces' ValidatingAdmissionPolicies (ADR-0024).
    "admissionregistration.k8s.io": None,
    # Calico's tiers and the ClusterNetworkPolicy CRD: RKE2's rke2-canal chart.
    "crd.projectcalico.org": None, "policy.networking.k8s.io": None,
    # PodDisruptionBudgets of replicated components (ADR-0032).
    "policy": None,
    # Traefik's Middlewares (Forgejo's Git in flight): RKE2's rke2-traefik
    # chart, on every provider.
    "traefik.io": None,
    # The VolumeSnapshotClass longhorn-offsite (ADR-0045): RKE2's
    # rke2-snapshot-controller-crd chart.
    "snapshot.storage.k8s.io": None,
}


def typed_secrets(env):
    """mainbus_typed_secrets of env: Secrets the operator types in with mainbus
    secret-set (environments/<env>/inventory/group_vars/hypervisor/typed_secrets.yml)."""
    out = []
    for f in sorted((DATA_ROOT / "environments" / env / "inventory/group_vars").rglob("*.yml")):
        out += (yaml.safe_load(f.read_text()) or {}).get("mainbus_typed_secrets", [])
    return out


# On hcloud the backup store's key is typed in, never generated: Hetzner
# Object Storage issues it (generated_secrets defaults, required_typed;
# https://docs.hardstaq.com/mainbus/backups.html#the-store). Declared
# with the keys the generated entry has, which the gateway reads. On aws
# the same: the IAM user mainbus-<env>-backup-store's access key
# (https://docs.hardstaq.com/mainbus/aws.html#the-buckets).
_store_keys = sorted(next(e for e in yaml.safe_load(SHARED_GENERATED.read_text())["mainbus_generated_secrets"]
                          if e["name"] == "backup-store")["data"])
for _env in ENVS:
    _cloud = provider_of(_env)
    if _cloud in CLOUDS:
        _st = [t for t in typed_secrets(_env) if t.get("file") == "backup/backup-store.sops.yaml"]
        check(len(_st) == 1 and _st[0].get("name") == "backup-store" and _st[0].get("namespace") == "mainbus-backup"
              and sorted(_st[0].get("keys") or []) == _store_keys,
              f"{_env}: on {_cloud} typed_secrets.yml declares backup/backup-store.sops.yaml, Secret "
              f"mainbus-backup/backup-store with the keys {_store_keys}, so mainbus secrets-init never generates it")
        # Loki's key too: the logs bucket is in the cluster project, the
        # backup bucket in the backup project
        # (https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets),
        # so logs-store is typed in, never a copy of backup-store; on
        # aws the IAM user mainbus-<env>-logs-store's key.
        _lt = [t for t in typed_secrets(_env) if t.get("file") == "monitoring/logs-store.sops.yaml"]
        check(len(_lt) == 1 and _lt[0].get("name") == "logs-store" and _lt[0].get("namespace") == "mainbus-monitoring"
              and sorted(_lt[0].get("keys") or []) == _store_keys,
              f"{_env}: on {_cloud} typed_secrets.yml declares monitoring/logs-store.sops.yaml, Secret "
              f"mainbus-monitoring/logs-store with the keys {_store_keys}: a key of its own, never a copy")


def flux_objects(path, env_decl, env):
    """The objects a Flux Kustomization at path applies, as (apiVersion, kind,
    namespace, name), without rendering Helm charts."""
    out = []

    def add(doc, ns_override=None):
        if isinstance(doc, dict) and doc.get("kind"):
            meta = doc.get("metadata") or {}
            out.append((doc.get("apiVersion", ""), doc["kind"], ns_override or meta.get("namespace"), meta.get("name")))

    def walk(d):
        kfile = d / "kustomization.yaml"
        if not kfile.exists():
            for f in sorted(p for p in d.rglob("*") if p.suffix in (".yaml", ".yml") and p.is_file()):
                for doc in yaml.safe_load_all(f.read_text()):
                    add(doc)
            return
        k = yaml.safe_load(kfile.read_text()) or {}
        start = len(out)
        for r in k.get("resources", []):
            p = d / r
            if p.is_dir():
                walk(p)
            elif p.is_file():
                for doc in yaml.safe_load_all(p.read_text()):
                    add(doc, k.get("namespace"))
        for g in k.get("configMapGenerator", []):
            add({"apiVersion": "v1", "kind": "ConfigMap", "metadata": g}, k.get("namespace"))
        # A patch "$patch: delete" removes an object of an upstream manifest
        # (platform/vms/operators: the namespaces live in
        # platform/namespaces).
        gone = {(p["kind"], (p.get("metadata") or {}).get("name"))
                for p in (yaml.safe_load(x["patch"]) for x in k.get("patches", []) if "patch" in x)
                if isinstance(p, dict) and p.get("$patch") == "delete"}
        out[start:] = [o for o in out[start:] if (o[1], o[3]) not in gone]

    walk(path)
    rel = str(shown(path))
    for e in env_decl:
        f = generator.secret_path(e, env)
        if str(Path(f).parent) == rel and not (ROOT / f).exists():
            add({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": e["name"], "namespace": e["namespace"]}})
    return out


for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    env = env_dir.name
    listed = set((yaml.safe_load((env_dir / "kustomization.yaml").read_text()) or {}).get("resources", []))
    env_decl = generated_secrets(env)
    # Secrets the operator types in (typed_secrets.yml) are expected the same
    # way as generated ones that are not written yet.
    env_decl += typed_secrets(env)
    ks = {}
    for fk in sorted(env_dir.glob("*.yaml")):
        for doc in substituted(fk):
            if isinstance(doc, dict) and doc.get("kind") == "Kustomization" and "spec" in doc:
                ks[doc["metadata"]["name"]] = doc
                check(fk.name in listed, f"{env}: Flux Kustomization {doc['metadata']['name']} ({fk.name}) "
                                         f"is listed in clusters/{env}/kustomization.yaml")
    deps = {n: [d["name"] for d in k["spec"].get("dependsOn", [])] for n, k in ks.items()}
    for n, ds in deps.items():
        missing = [d for d in ds if d not in ks]
        check(not missing, f"{env}: {n} depends only on existing Kustomizations {missing or ''}")

    def closure(n, seen=None):
        seen = set() if seen is None else seen
        for d in deps.get(n, []):
            if d not in seen:
                seen.add(d)
                closure(d, seen)
        return seen

    cyclic = sorted(n for n in ks if n in closure(n))
    check(not cyclic, f"{env}: the dependsOn graph has no cycle {cyclic or ''}")

    objects = {n: flux_objects(ROOT / k["spec"]["path"], env_decl, env) for n, k in ks.items()}
    owners = {}
    for n, objs in objects.items():
        for api, kind, _, name in objs:
            if kind == "Namespace":
                owners.setdefault(name, []).append(n)
    for ns, own in sorted(owners.items()):
        check(len(own) == 1, f"{env}: namespace {ns} has one owner {own if len(own) > 1 else ''}")
    for n, objs in sorted(objects.items()):
        reach = {n} | closure(n)
        homeless = sorted({ns for _, kind, ns, _ in objs if ns and kind != "Namespace"
                           and ns not in BUILTIN_NAMESPACES
                           and not set(owners.get(ns, [])) & reach})
        check(not homeless, f"{env}: {n} only uses namespaces it or a dependency creates {homeless or ''}")
        groups = {api.rpartition("/")[0] for api, *_ in objs}
        unknown = sorted(g for g in groups if g not in CRD_PROVIDERS)
        check(not unknown, f"{env}: {n} applies only API groups listed in CRD_PROVIDERS {unknown or ''}")
        providers = sorted({CRD_PROVIDERS[g] for g in groups if CRD_PROVIDERS.get(g) and CRD_PROVIDERS[g] != n})
        late = [p for p in providers if p not in reach or not ks[p]["spec"].get("wait")]
        check(not late, f"{env}: {n} depends on the Kustomizations installing its CRDs, which wait {late or ''}")

    # A Secret a Kustomization health-checks must be one it applies, or it
    # never becomes Ready.
    for n, k in sorted(ks.items()):
        applied = {(kind, ns, name) for _, kind, ns, name in objects[n]}
        for hc in k["spec"].get("healthChecks", []):
            if hc.get("kind") == "Secret":
                check(("Secret", hc.get("namespace"), hc.get("name")) in applied,
                      f"{env}: {n} health-checks Secret {hc.get('namespace')}/{hc.get('name')}, which it applies")


# >>> Plain-manifest components (release entries with manifests_dir) >>>
# A component deployed without a chart pins its image in the release file
# like a chart's: every container of every workload in its directory runs
# exactly that image, and every Secret key it reads is one the environments'
# generated secrets declare.
WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"}


def pod_spec(doc):
    spec = doc.get("spec") or {}
    if doc["kind"] == "CronJob":
        spec = spec.get("jobTemplate", {}).get("spec", {})
    return spec.get("template", {}).get("spec", {})


def manifests_dirs(node):
    if isinstance(node, dict):
        if "manifests_dir" in node:
            yield node
        for v in node.values():
            yield from manifests_dirs(v)


declared_keys = {}
for env_dir in ENV_DIRS:
    keys = set()
    for e in generated_secrets(env_dir.name):
        keys |= {(e["namespace"], e["name"], k) for k in e.get("data", {})}
    declared_keys[env_dir.name] = keys

def kustomized(image, k):
    """An image as the kustomization's images: transformer writes it (match on
    the name; newName, newTag, digest), the way platform/vms/operators pins
    an upstream manifest's tag-only image by digest."""
    ref = image.split("@")[0]
    name, tag = ref.rsplit(":", 1) if ":" in ref.rsplit("/", 1)[-1] else (ref, "")
    for t in k.get("images", []):
        if t["name"] == name:
            name, tag = t.get("newName", name), str(t.get("newTag", tag))
            ref = f"{name}:{tag}" if tag else name
            return f"{ref}@{t['digest']}" if t.get("digest") else ref
    return image


for entry in manifests_dirs(release):
    d = ROOT / "platform" / entry["manifests_dir"]
    kust = yaml.safe_load((d / "kustomization.yaml").read_text()) if (d / "kustomization.yaml").exists() else {}
    docs = [doc for f in sorted(d.glob("*.yaml")) for doc in yaml.safe_load_all(f.read_text()) if doc]
    workloads = [doc for doc in docs if doc.get("kind") in WORKLOADS]
    check(bool(workloads), f"platform/{entry['manifests_dir']} (manifests_dir) has a workload")
    for w in workloads:
        ps = pod_spec(w)
        containers = [*ps.get("initContainers", []), *ps.get("containers", [])]
        images = sorted({kustomized(c["image"], kust) for c in containers})
        check(images == [entry["image"]] and "@sha256:" in entry["image"],
              f"platform/{entry['manifests_dir']} {w['kind']} {w['metadata']['name']} runs the release file's "
              "image, by digest")
        ns = w["metadata"].get("namespace")
        secret_refs = sorted({(ns, e["valueFrom"]["secretKeyRef"]["name"], e["valueFrom"]["secretKeyRef"]["key"])
                        for c in containers for e in c.get("env", [])
                        if "secretKeyRef" in (e.get("valueFrom") or {})})
        for env, keys in sorted(declared_keys.items()):
            missing = [f"{n}/{s}/{k}" for n, s, k in secret_refs if (n, s, k) not in keys]
            check(not missing, f"{env}: platform/{entry['manifests_dir']} {w['metadata']['name']} reads only declared "
                               f"generated secret keys {missing or ''}")

# Vaultwarden: the Ingress serves the host DOMAIN names, and
# the admin token reaches the pod only as an Argon2 hash.
vw_docs = [d for f in sorted((ROOT / "platform/vaultwarden").glob("*.yaml"))
           for d in yaml.safe_load_all(f.read_text()) if d]
vw_dep = next(d for d in vw_docs if d["kind"] == "Deployment")
vw_env = {e["name"]: e for e in vw_dep["spec"]["template"]["spec"]["containers"][0]["env"]}
vw_ing = next(d for d in vw_docs if d["kind"] == "Ingress")["spec"]
vw_host = vw_env["DOMAIN"]["value"].removeprefix("https://")
check([r["host"] for r in vw_ing["rules"]] == [vw_host] and vw_ing["tls"][0]["hosts"] == [vw_host],
      f"Vaultwarden Ingress and its certificate serve DOMAIN's host ({vw_host})")
check(vw_env["DOMAIN"]["value"] == "https://${vaultwarden_host}",
      "Vaultwarden's DOMAIN is https://${vaultwarden_host}, from mainbus_hostnames.vaultwarden")
admin_ref = (vw_env["ADMIN_TOKEN"].get("valueFrom") or {}).get("secretKeyRef", {})
for env_dir in ENV_DIRS:
    specs = {(e["namespace"], e["name"], k): s
             for e in generated_secrets(env_dir.name)
             for k, s in e.get("data", {}).items()}
    s = specs.get(("mainbus-vaultwarden", admin_ref.get("name"), admin_ref.get("key")), {})
    check(s.get("hash") == "argon2id", f"{env_dir.name}: Vaultwarden's ADMIN_TOKEN is an Argon2id hash")

# >>> Vaultwarden's sign-in through authentik (ADR-0007) >>>
# Single sign-on is the only way to sign in (SSO_ONLY), through authentik's
# application "vaultwarden". Every value is pinned to what Vaultwarden 1.37.4
# reads (src/config.rs, src/sso.rs, src/api/identity.rs; the variable names and
# defaults are in platform/vaultwarden/README.md, "Sign-in"), so removing
# SSO_ONLY, loosening the e-mail rules or dropping the group restriction
# fails here.
vw_c = vw_dep["spec"]["template"]["spec"]["containers"][0]
vw_vals = {n: e.get("value") for n, e in vw_env.items()}
VW_SSO = {
    "SSO_ENABLED": "true",
    "SSO_ONLY": "true",                           # the only sign-in
    "SSO_SIGNUPS_ALLOWED": "true",                # authentik's policy decides who; no invitation needed
    "SSO_SIGNUPS_MATCH_EMAIL": "false",           # an address never links an existing account (default true)
    "SSO_ALLOW_UNKNOWN_EMAIL_VERIFICATION": "false",
    "SSO_CLIENT_ID": "vaultwarden",
    "SSO_SCOPES": "email profile offline_access",  # openid is implicit; offline_access keeps the session
    "SSO_PKCE": "true",
    "SSO_AUTH_ONLY_NOT_SESSION": "false",         # the session follows authentik's tokens
}
_vw_off = {k: vw_vals.get(k) for k in VW_SSO if vw_vals.get(k) != VW_SSO[k]}
check(not _vw_off,
      "Vaultwarden: single sign-on is on and the only way in (SSO_ONLY), accounts are created at the first sign-in, "
      f"an address never links an existing account, an unverified address is refused {_vw_off or ''}")
check("SSO_CLIENT_CACHE_EXPIRATION" not in vw_env,
      "Vaultwarden: the discovery document is fetched at every sign-in (SSO_CLIENT_CACHE_EXPIRATION unset, 0), "
      "so a pod starts and serves /admin while authentik is down")
# The client secret reaches the pod only from its own generated Secret, never as a literal.
check((vw_env["SSO_CLIENT_SECRET"].get("valueFrom") or {}).get("secretKeyRef")
      == {"name": "vaultwarden-sso", "key": "client-secret"} and "value" not in vw_env["SSO_CLIENT_SECRET"],
      "Vaultwarden reads SSO_CLIENT_SECRET from the generated Secret vaultwarden-sso, key client-secret")
# The admin panel knows only the admin token and keeps working with SSO only; settings saved on the panel
# cannot go to the volume (CONFIG_FILE on the read-only root file system), so Git stays the source.
check((vw_env["ADMIN_TOKEN"].get("valueFrom") or {}).get("secretKeyRef") == {"name": "vaultwarden-config",
                                                                            "key": "admin-token-hash"}
      and vw_vals.get("CONFIG_FILE") == "/etc/vaultwarden/config.json"
      and vw_c["securityContext"].get("readOnlyRootFilesystem") is True
      and not any(m["mountPath"].startswith("/etc/vaultwarden") for m in vw_c["volumeMounts"]),
      "Vaultwarden: the admin token still opens /admin, and settings saved there cannot be written to the volume "
      "(CONFIG_FILE on the read-only root file system)")
check(vw_vals.get("SIGNUPS_ALLOWED") == "false" and "SIGNUPS_DOMAINS_WHITELIST" not in vw_env,
      "Vaultwarden: nobody registers with a password, and no domain whitelist opens sign-ups")
# authentik's side: the issuer is the application's, with the trailing slash Vaultwarden compares with iss.
vw_prov_entry = next((e for e in blueprints["blueprints/vaultwarden.yaml"]["entries"]
                      if e["model"] == "authentik_providers_oauth2.oauth2provider"), {})
vw_prov = vw_prov_entry.get("attrs", {})
vw_app_slug = next((s for s, a in applications.items() if a.get("provider") == ("!KeyOf", vw_prov_entry.get("id"))), None)
check(vw_app_slug == "vaultwarden"
      and vw_vals.get("SSO_AUTHORITY") == f"https://${{authentik_host}}/application/o/{vw_app_slug}/"
      and vw_prov.get("issuer_mode") == "per_provider" and vw_prov.get("client_id") == vw_vals.get("SSO_CLIENT_ID"),
      "Vaultwarden's SSO_AUTHORITY is the issuer of its authentik application (https://${authentik_host}"
      "/application/o/vaultwarden/, trailing slash) and SSO_CLIENT_ID is the blueprint's client ID")
if LV:
    check(resolve(vw_vals["SSO_AUTHORITY"]).startswith(f"https://{ak_host}/application/o/"),
          f"Vaultwarden reaches authentik at authentik's Ingress host ({ak_host})")
# The callback Vaultwarden builds from DOMAIN is the only redirect URI, matched strictly.
check([(u.get("matching_mode"), u.get("url")) for u in vw_prov.get("redirect_uris", [])]
      == [("strict", vw_env["DOMAIN"]["value"] + "/identity/connect/oidc-signin")]
      and vw_prov.get("client_type") == "confidential"
      and vw_prov.get("client_secret") == ("!Env", "MAINBUS_VAULTWARDEN_CLIENT_SECRET")
      and {"authorization_code", "refresh_token"} <= set(vw_prov.get("grant_types") or [])
      and vw_prov.get("sub_mode") == "hashed_user_id",
      "Vaultwarden's blueprint: confidential, redirect URI exactly DOMAIN/identity/connect/oidc-signin, "
      "authorization code and refresh token grants, a stable hashed subject")
check(any(e["name"] == "MAINBUS_VAULTWARDEN_CLIENT_SECRET"
          and e["valueFrom"]["secretKeyRef"] == {"name": "authentik-client-vaultwarden", "key": "client-secret"}
          for e in ak_hr["worker"].get("env", [])),
      "the authentik worker reads Vaultwarden's client secret from authentik-client-vaultwarden")


# Tokens: RS256 (a signing key; without one authentik signs with the client secret, HS256), no JWE,
# an access token above the 5 minutes the Bitwarden clients treat as expiring, a session that renews.
def _seconds(duration):
    unit = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400, "weeks": 604800}
    return sum(int(n) * unit[k] for k, n in (p.split("=") for p in str(duration).split(";")))


check(vw_prov.get("signing_key") and "encryption_key" not in vw_prov
      and _seconds(vw_prov.get("access_token_validity", "minutes=5")) > 300
      and _seconds(vw_prov.get("refresh_token_validity", "days=0")) >= 86400
      and _seconds(vw_prov.get("refresh_token_threshold", "seconds=999")) == 0,
      "Vaultwarden's blueprint: a signing key (RS256), no encryption key, an access token valid longer than 5 "
      "minutes, a refresh token valid at least a day and renewed on every use")
vw_maps = list(vw_prov.get("property_mappings", []))
vw_own = {x.get("id"): x for x in blueprints["blueprints/vaultwarden.yaml"]["entries"]
          if x["model"] == "authentik_providers_oauth2.scopemapping"}
vw_scopes = []
for m in vw_maps:
    if m[0] == "!KeyOf":
        vw_scopes.append(vw_own[m[1]]["attrs"]["scope_name"])
    elif m[1][1][0] == "managed":
        vw_scopes.append(m[1][1][1].rsplit("scope-", 1)[1])
    else:
        vw_scopes.append("profile" if m[1][1][1] == PROFILE_MAPPING else m[1][1][1])
check(sorted(vw_scopes) == sorted(["openid", *vw_vals["SSO_SCOPES"].split()]),
      f"Vaultwarden's provider has one scope mapping for each scope it asks for ({sorted(vw_scopes)})")
check(("!Find", ["authentik_providers_oauth2.scopemapping", ["name", PROFILE_MAPPING]]) in vw_maps
      and ("!KeyOf", "vaultwarden-email-scope") in vw_maps
      and ("!Find", ["authentik_providers_oauth2.scopemapping",
                     ["managed", "goauthentik.io/providers/oauth2/scope-email"]]) not in vw_maps,
      "Vaultwarden's provider uses MainBus's profile scope and its own email scope, never authentik's default "
      "email scope (email_verified false)")
# email_verified: true only for what authentik knows (an active internal user who cannot change their own
# address); never a constant True. "Cannot change" is decided as authentik's user settings flow decides it
# (blueprints/default/flow-default-user-settings-flow.yaml, 2026.11.0): the attribute USER_ATTRIBUTE_CHANGE_EMAIL
# (goauthentik.io/user/can-change-email) read from user.group_attributes(http_request), which merges the brand's,
# the groups' and the user's attributes, with the system setting default_user_change_email only as the
# fallback. The system setting alone would say true for a person whose group allows the change. authentik 2026.11
# removed authentik.tenants: the setting is read through authentik.admin.utils.get_system_settings(), and only on an
# ImportError (2026.8, which has no authentik.admin.utils) through authentik.tenants.utils.get_current_tenant(), so
# the mapping is right on both sides of the upgrade (the 2026.8 mapping alone left 2026.11
# without an email claim, and Vaultwarden refuses every SSO sign-in without one). Both imports sit inside the outer
# try, so a failed import fails closed instead of dropping the email claim; authentik.tenants appears nowhere else.
# tests/customer_layer/test_vaultwarden_email.py runs the expression.
VW_EMAIL_IMPORTS = """try:
    try:
        from authentik.admin.utils import get_system_settings
    except ImportError:
        from authentik.tenants.utils import get_current_tenant as get_system_settings
"""
vw_email = vw_own.get("vaultwarden-email-scope", {})
vw_email_expr = (vw_email.get("attrs") or {}).get("expression", "")
check(vw_email.get("identifiers") == {"name": "MainBus: OpenID 'email' (Vaultwarden)"}
      and vw_email["attrs"].get("scope_name") == "email"
      and "default_user_change_email" in vw_email_expr and "is_active" in vw_email_expr
      and '"goauthentik.io/user/can-change-email"' in vw_email_expr
      and "user.group_attributes(request.http_request)" in vw_email_expr
      and "except Exception:\n    users_set_own_email = True" in vw_email_expr
      and VW_EMAIL_IMPORTS in vw_email_expr
      and "get_system_settings().default_user_change_email" in vw_email_expr
      and vw_email_expr.count("authentik.tenants") == 1 and vw_email_expr.count("import") == 2
      and '"internal"' in vw_email_expr and re.search(r'"email_verified":\s*(True|true)\b', vw_email_expr) is None,
      "Vaultwarden's email scope asserts email_verified only for an active internal user who cannot change their "
      "own address (the permission read as authentik's user settings flow reads it: brand, groups and user, the "
      "system setting only as the fallback, read from authentik 2026.11's system settings or, on an ImportError, "
      "2026.8's tenant, failing closed, the imports included), never as a "
      "constant")
# Who may sign in: the same three groups as the VPN portal, by a policy bound to the application. The
# expression is compared as a whole (a changed or short-circuited expression, "return True or ...", must fail),
# every object must be present (state: absent removes it), and nothing else may be bound to the application
# (the application's policy_engine_mode any would OR another binding in).
VW_ACCESS_EXPRESSION = """return any(
    ak_is_group_member(request.user, name=group)
    for group in ("mainbus-vpn-users", "mainbus-admins", "customer-admins")
)"""
vw_entries = blueprints["blueprints/vaultwarden.yaml"]["entries"]
vw_pol = [e for e in vw_entries if e["model"] == "authentik_policies_expression.expressionpolicy"]
vw_bind = [e for e in vw_entries if e["model"] == "authentik_policies.policybinding"]
vw_app_entries = [e for e in vw_entries if e["model"] == "authentik_core.application"]
vw_stray = sorted(f"{bp}: {e['model']}" for bp, doc in blueprints.items() for e in doc.get("entries", [])
                  if e["model"] == "authentik_policies.policybinding"
                  and (bp != "blueprints/vaultwarden.yaml" or e not in vw_bind)
                  and "vaultwarden" in str(e.get("identifiers", {}).get("target", "")))
check(len(vw_pol) == 1 and len(vw_bind) == 1 and not vw_stray
      and str((vw_pol[0].get("attrs") or {}).get("expression", "")).strip() == VW_ACCESS_EXPRESSION
      and vw_bind[0]["identifiers"].get("policy") == ("!KeyOf", vw_pol[0].get("id"))
      and vw_bind[0]["identifiers"].get("target") == ("!KeyOf", "vaultwarden-application")
      and vw_bind[0]["attrs"].get("enabled") is True and vw_bind[0]["attrs"].get("negate") is False
      and all(e.get("state") == "present"
              for e in (*vw_pol, *vw_bind, *vw_app_entries, vw_prov_entry, vw_email))
      and applications.get("vaultwarden", {}).get("policy_engine_mode") == "any",
      "authentik: the Vaultwarden application is bound to one policy, present, that admits only "
      f"mainbus-vpn-users, mainbus-admins and customer-admins (exact expression), and no other binding "
      f"targets the application {vw_stray or ''}")
# The CA: the ca.crt of the pod's own Ingress certificate, added to the public roots by a directory list.
vw_vols = {v["name"]: v for v in vw_dep["spec"]["template"]["spec"]["volumes"]}
vw_ca = vw_vols.get("mainbus-ca", {})
vw_ca_mnt = next((m for m in vw_c["volumeMounts"] if m["name"] == "mainbus-ca"), {})
vw_certs = [d for f in sorted((ROOT / "platform/vaultwarden/certificate").glob("*.yaml"))
            for d in yaml.safe_load_all(f.read_text()) if d and d.get("kind") == "Certificate"]
check((vw_ca.get("secret") or {}).get("secretName") == vw_ing["tls"][0]["secretName"]
      and {i["key"] for i in vw_ca["secret"].get("items", [])} == {"ca.crt"}
      and vw_ca_mnt.get("readOnly") is True
      and vw_vals.get("SSL_CERT_DIR") == f"/etc/ssl/certs:{vw_ca_mnt.get('mountPath')}"
      and "SSL_CERT_FILE" not in vw_env,
      "Vaultwarden trusts authentik through the ca.crt of its own Ingress certificate, added to the public roots "
      "(SSL_CERT_DIR lists /etc/ssl/certs first; SSL_CERT_FILE would replace them)")
vw_ing_meta = next(d for d in vw_docs if d["kind"] == "Ingress")["metadata"]
check(len(vw_certs) == 1 and vw_certs[0]["metadata"]["name"] == vw_ing["tls"][0]["secretName"]
      and vw_certs[0]["spec"]["secretName"] == vw_ing["tls"][0]["secretName"]
      and vw_certs[0]["spec"]["dnsNames"] == [vw_host]
      and vw_certs[0]["spec"]["issuerRef"]["name"] == "mainbus-ca"
      and "cert-manager.io/cluster-issuer" not in (vw_ing_meta.get("annotations") or {})
      and "certificate" not in (yaml.safe_load((ROOT / "platform/vaultwarden/kustomization.yaml").read_text())
                                .get("resources") or []),
      "Vaultwarden's Ingress certificate is declared in certificate/ (its own Flux step), for the Ingress's host "
      "and Secret, and not also made by an Ingress annotation")
# Vaultwarden's pod calls authentik as auth.<domain>, which CoreDNS sends to traefik-vpn: admitted by name in
# Traefik's vpn entrypoint policy (VPN_SOURCES above).
check({"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mainbus-vaultwarden"}},
       "podSelector": {"matchLabels": {"app.kubernetes.io/name": "vaultwarden"}}} in VPN_SOURCES
      and vw_dep["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/name"] == "vaultwarden",
      "Traefik's vpn entrypoint admits Vaultwarden's pod, which calls authentik as auth.<domain>")
for env_dir in ENV_DIRS:
    gen = {(e["namespace"], e["name"]): e for e in generated_secrets(env_dir.name)}
    cs = gen.get(("mainbus-authentik", "authentik-client-vaultwarden"), {})
    sso = gen.get(("mainbus-vaultwarden", "vaultwarden-sso"), {})
    cfg = gen.get(("mainbus-vaultwarden", "vaultwarden-config"), {})
    check(cs.get("data", {}).get("client-secret", {}).get("generate") == "password"
          and cs["data"]["client-secret"].get("length", 0) >= 32
          and cs.get("file") == "authentik/authentik-client-vaultwarden.sops.yaml"
          and sso.get("data") == {"client-secret": {
              "template": "${mainbus-authentik/authentik-client-vaultwarden/client-secret}"}}
          and sso.get("file") == "vaultwarden/vaultwarden-sso.sops.yaml",
          f"{env_dir.name}: Vaultwarden's client secret is generated once (authentik-client-vaultwarden) and "
          "the same value is templated into vaultwarden-sso, a file of its own")
    # Not a key of vaultwarden-config: that file exists on a running installation and is never rewritten, so
    # a new key in it would never arrive and the pod would not start.
    check(set(cfg.get("data", {})) == {"database-url", "admin-token-hash"},
          f"{env_dir.name}: vaultwarden-config keeps its two keys (the sign-in's secret is a file of its own)")
for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    env = env_dir.name
    eks = {doc["metadata"]["name"]: doc for fk in sorted(env_dir.glob("*.yaml")) for doc in substituted(fk)
           if isinstance(doc, dict) and doc.get("kind") == "Kustomization" and "spec" in doc}
    vk, vks, vkc = (eks.get(n, {}).get("spec", {}) for n in ("vaultwarden", "vaultwarden-secrets",
                                                             "vaultwarden-certificate"))
    # The Deployment never starts without its Secrets and its certificate (Recreate: the old pod is already
    # gone), and never waits for authentik: the break-glass change must apply while authentik is down.
    check(vk.get("path") == "./platform/vaultwarden" and vk.get("wait") is True
          and {d["name"] for d in vk.get("dependsOn", [])}
          == {"namespaces", "vaultwarden-secrets", "vaultwarden-certificate", "db", "longhorn", "mainbus-ca"},
          f"{env}: vaultwarden waits for its secrets, certificate, database, volume and CA, and not for authentik")
    check({(h["name"], h["namespace"]) for h in vks.get("healthChecks", [])}
          == {("vaultwarden-admin", "mainbus-vaultwarden"), ("vaultwarden-config", "mainbus-vaultwarden"),
              ("vaultwarden-sso", "mainbus-vaultwarden")},
          f"{env}: vaultwarden-secrets health-checks vaultwarden-admin, vaultwarden-config and vaultwarden-sso")
    check(vkc.get("path") == "./platform/vaultwarden/certificate" and vkc.get("wait") is True
          and {d["name"] for d in vkc.get("dependsOn", [])} == {"namespaces", "mainbus-ca"},
          f"{env}: vaultwarden-certificate applies the Certificate after the namespaces and the CA, and waits for it")
    check({"name": "authentik-client-vaultwarden", "namespace": "mainbus-authentik", "apiVersion": "v1", "kind": "Secret"}
          in eks.get("authentik-secrets", {}).get("spec", {}).get("healthChecks", []),
          f"{env}: authentik-secrets health-checks authentik-client-vaultwarden")
# <<< Vaultwarden's sign-in <<<

# The generator's argon2id hash: a PHC string Vaultwarden accepts (the
# parameters of `vaultwarden hash`) that verifies the clear value, with a
# fresh salt each time.
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id  # noqa: E402

h1, h2 = generator.argon2id("render-test-token"), generator.argon2id("render-test-token")
try:
    Argon2id.verify_phc_encoded(b"render-test-token", h1)
    verified = True
except Exception:  # noqa: BLE001
    verified = False
check(verified and h1.startswith("$argon2id$v=19$m=65540,t=3,p=4$") and h1 != h2,
      "generator's argon2id gives a salted PHC string that verifies")
check(bool(generator.validate([{"file": "x/a.sops.yaml", "name": "a", "namespace": "x",
                                "data": {"k": {"generate": "password"},
                                         "h": {"template": "${x/a/k}", "hash": "md5"}}}], "local")),
      "generator refuses an unknown hash")
# <<< Plain-manifest components <<<

# >>> branding: forgejo-vaultwarden >>>
# MainBus's name and mark on Forgejo and Vaultwarden, by configuration, mounted files and each project's own
# extension points, never a rebuilt image and never an edited template or translation
# (https://docs.hardstaq.com/mainbus/licences.html#the-rule-that-follows). What these checks keep from failing
# in production:
#  - Forgejo (one replica, strategy Recreate): the branding ConfigMap is OPTIONAL, so a missing one never stops
#    the pod, and it is mounted as a DIRECTORY (a subPath mount leaves an empty root-owned file in the data
#    volume per target, which a rollback would serve as an empty logo); the sidecar and the init containers do not
#    mount it; "Powered by Forgejo" stays; the local form stays; the login source keeps its name.
#  - Vaultwarden (one replica, Recreate, SSO_ONLY: no other way in): the user stylesheet is a Handlebars template,
#    and a Handlebars parse error PANICS the server at start (src/config.rs, register_templates_directory(..)
#    .unwrap(), 1.37.4: seen on the pinned image), while an SCSS error only falls back to the stock stylesheet.
#    So the file may hold no "{{" (nor "${", which Flux would substitute), only ASCII, and the rules are an exact
#    allowlist (nine flat rules: the one button's text and icon, the logos), so nothing can hide a sign-in control.
# The code's own checks: skipped with --env-only (mainbus check of an environment repository, which may have no
# kubectl: the fresh clone test runs it with none).
code_wide(True)
BR_FJ = ROOT / "platform/forgejo/branding"
BR_VW = ROOT / "platform/vaultwarden/branding"
BR_FJ_FILES = ["apple-touch-icon.png", "favicon.png", "favicon.svg", "logo.png", "logo.svg"]
BR_VW_LOGOS = {"light": "hardstaq-mainbus-lockup-mark-horizontal_for-light-backgrounds.svg",
               "dark": "hardstaq-mainbus-lockup-mark-horizontal_for-dark-backgrounds.svg"}
BR_VW_SCSS = BR_VW / "user.vaultwarden.scss.hbs"
BR_DASH = re.compile("[\\u2013\\u2014\\u00b7]")  # en and em dash, middle dot: the brand rules refuse all three


def br_png(path):
    """(width, height, colour type) of a PNG, or None."""
    b = path.read_bytes() if path.is_file() else b""
    if b[:8] != b"\x89PNG\r\n\x1a\n" or b[12:16] != b"IHDR":
        return None
    return int.from_bytes(b[16:20], "big"), int.from_bytes(b[20:24], "big"), b[25]


def br_build(directory):
    """kubectl kustomize of a platform directory, its documents (empty when the build fails)."""
    if ENV_ONLY:
        return []  # its checks are skipped with --env-only, and kubectl may be missing
    r = flux_kustomize(directory)
    return [d for d in yaml.safe_load_all(r.stdout) if d] if r.returncode == 0 else []


def br_sha(files):
    """What `cd platform/forgejo/branding && LC_ALL=C sha256sum <files, sorted> | sha256sum` prints."""
    lines = "".join(f"{hashlib.sha256((BR_FJ / n).read_bytes()).hexdigest()}  {n}\n" for n in sorted(files)
                    if (BR_FJ / n).is_file())
    return hashlib.sha256(lines.encode()).hexdigest()


# --- Forgejo ----------------------------------------------------------------------------------------------
br_fj_vals = fj_doc["spec"]["values"]
br_fj_cfg = br_fj_vals["gitea"]["config"]
check(br_fj_cfg.get("APP_NAME") == "MainBus" and br_fj_cfg.get("APP_SLOGAN") == ""
      and br_fj_cfg.get("server", {}).get("LANDING_PAGE") == "login"
      and br_fj_cfg.get("other", {}).get("SHOW_FOOTER_TEMPLATE_LOAD_TIME") is False
      and {"AUTHOR", "DESCRIPTION", "KEYWORDS"} <= set(br_fj_cfg.get("ui.meta", {})),
      "Forgejo: named MainBus (APP_NAME, no slogan), anonymous visitors land on the sign-in page, the page "
      "timing is off, ui.meta says MainBus")
check(not {"SHOW_FOOTER_POWERED_BY", "SHOW_FOOTER_VERSION"} & set(br_fj_cfg.get("other", {}))
      and not {"THEMES", "DEFAULT_THEME"} & set(br_fj_cfg.get("ui", {}))
      and "ENABLE_INTERNAL_SIGNIN" not in br_fj_cfg.get("service", {}),
      "Forgejo: 'Powered by Forgejo' and its version stay, no forced theme, the local sign-in form (the "
      "break-glass login) stays")
br_fj_vols = [v for v in br_fj_vals.get("extraVolumes", []) if v.get("name") == "forgejo-branding"]
br_fj_mnt = [m for m in br_fj_vals.get("extraContainerVolumeMounts", []) if m.get("name") == "forgejo-branding"]
check(br_fj_vols == [{"name": "forgejo-branding", "configMap": {"name": "forgejo-branding", "optional": True}}],
      "Forgejo: the branding ConfigMap forgejo-branding is an optional volume (a missing one cannot stop the "
      "only Git, registry and web pod)")
check(len(br_fj_mnt) == 1 and br_fj_mnt[0].get("mountPath") == "/data/gitea/public/assets/img"
      and "subPath" not in br_fj_mnt[0] and br_fj_mnt[0].get("readOnly") is True
      and not [m for m in br_fj_vals.get("extraInitVolumeMounts", []) if m["name"] == "forgejo-branding"]
      and "forgejo-branding" not in yaml.safe_dump(fj_sidecars),
      "Forgejo: the images are mounted as a DIRECTORY at /data/gitea/public/assets/img (no subPath, which "
      "leaves empty files in the data volume), read-only, in the server container only")
check(sorted(p.name for p in BR_FJ.glob("*") if p.is_file() and p.suffix in (".svg", ".png")) == BR_FJ_FILES,
      f"Forgejo: platform/forgejo/branding holds exactly the images Forgejo reads {BR_FJ_FILES}")
_png = {n: br_png(BR_FJ / n) or (0, 0, -1) for n in BR_FJ_FILES if n.endswith(".png")}
check(_png["logo.png"][:2] == (512, 512) and _png["favicon.png"][:2] == (32, 32)
      and _png["apple-touch-icon.png"][:2] == (180, 180)
      and _png["apple-touch-icon.png"][2] in (0, 2),  # no alpha channel: some phones paint transparency black
      "Forgejo: logo.png 512x512, favicon.png 32x32, apple-touch-icon.png 180x180 without transparency")
_svg_ok = True
for _n in ("logo.svg", "favicon.svg"):
    _t = (BR_FJ / _n).read_text() if (BR_FJ / _n).is_file() else ""
    try:
        _svg_ok = _svg_ok and ET.fromstring(_t).tag.endswith("svg") and "<script" not in _t and "${" not in _t \
            and not BR_DASH.search(_t) and "<!--" not in _t
    except ET.ParseError:
        _svg_ok = False
check(_svg_ok, "Forgejo: logo.svg and favicon.svg are plain SVG (no script, no comment, no ${, no dash or middle dot)")
br_fj_docs = br_build(ROOT / "platform/forgejo")
br_fj_cm = next((d for d in br_fj_docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "forgejo-branding"), {})
_bin = br_fj_cm.get("binaryData", {})
_txt = br_fj_cm.get("data", {})
check(br_fj_cm.get("metadata", {}).get("namespace") == "mainbus-forgejo"
      and br_fj_cm["metadata"].get("annotations", {}).get("kustomize.toolkit.fluxcd.io/substitute") == "disabled"
      and sorted({*_bin, *_txt}) == BR_FJ_FILES
      and all(base64.b64decode(_bin[n]) == (BR_FJ / n).read_bytes() for n in _bin)
      and all(_txt[n].encode() == (BR_FJ / n).read_bytes() for n in _txt)
      and {n for n in BR_FJ_FILES if n.endswith(".png")} <= set(_bin)
      if br_fj_cm else False,
      "Forgejo: the build has the ConfigMap forgejo-branding (fixed name, Flux does not substitute it) with "
      "the five files byte for byte, the PNGs as binaryData")
_pa = (br_fj_vals["gitea"].get("podAnnotations") or {}).get("mainbus.hardstaq.com/branding")
check(_pa == br_sha(BR_FJ_FILES),
      "Forgejo: the pod annotation mainbus.hardstaq.com/branding is the digest of the images, so a change "
      "restarts the pod: cd platform/forgejo/branding && LC_ALL=C sha256sum apple-touch-icon.png favicon.png "
      "favicon.svg logo.png logo.svg | sha256sum")
br_fj_script = (fj_sidecars[0].get("args") or [""])[0] if len(fj_sidecars) == 1 else ""
br_fj_senv = {e["name"]: e.get("value") for e in fj_sidecars[0].get("env", [])} if len(fj_sidecars) == 1 else {}
check(br_fj_senv.get("ICON_URL") == "/assets/img/logo.svg" and 'icon-url "$ICON_URL"' in br_fj_script
      and br_fj_senv.get("SOURCE_NAME") == "MainBus" and "logo.svg" in {*_bin, *_txt},
      "Forgejo: the login source's button shows the mounted logo (--icon-url from ICON_URL, one icon for both "
      "themes), and the source keeps its name MainBus (it is in the redirect URI)")
_br_fj_readme = (BR_FJ / "README.md").read_text() if (BR_FJ / "README.md").is_file() else ""
check(all(n in _br_fj_readme for n in BR_FJ_FILES) and "05-web/tool-icons" in _br_fj_readme
      and "05-web/favicons-mainbus" in _br_fj_readme and not BR_DASH.search(_br_fj_readme),
      "Forgejo: platform/forgejo/branding/README.md names the kit path every file was copied from")

# --- Vaultwarden ------------------------------------------------------------------------------------------
br_vw_docs = br_build(ROOT / "platform/vaultwarden")
br_vw_cm = next((d for d in br_vw_docs if d["kind"] == "ConfigMap"
                 and re.fullmatch(r"vaultwarden-branding-[0-9a-z]+", d["metadata"]["name"])), {})
br_vw_built = next((d for d in br_vw_docs if d["kind"] == "Deployment"), {"spec": {"template": {"spec": {}}}})
br_vw_bpod = br_vw_built["spec"]["template"]["spec"]
br_vw_vol = [v for v in br_vw_bpod.get("volumes", []) if "vaultwarden-branding" in str(v.get("configMap", {}))]
br_vw_mnt = [m for m in vw_c["volumeMounts"] if m.get("mountPath", "").startswith("/etc/mainbus-branding")]
check(vw_vals.get("TEMPLATES_FOLDER") == "/etc/mainbus-branding" and vw_vals.get("INVITATION_ORG_NAME") == "MainBus"
      and len(br_vw_mnt) == 1 and br_vw_mnt[0]["mountPath"] == "/etc/mainbus-branding/scss"
      and br_vw_mnt[0].get("readOnly") is True and "subPath" not in br_vw_mnt[0],
      "Vaultwarden: TEMPLATES_FOLDER is /etc/mainbus-branding (not under /etc/vaultwarden, where CONFIG_FILE "
      "is protected), the ConfigMap is its scss directory, read-only, no subPath; invitations name MainBus")
check(len(br_vw_vol) == 1 and len(br_vw_mnt) == 1 and br_vw_vol[0]["configMap"].get("optional") is True
      and br_vw_vol[0]["name"] == br_vw_mnt[0]["name"],
      "Vaultwarden: the branding ConfigMap is an optional volume (a missing one leaves an empty directory and "
      "Vaultwarden starts with its stock stylesheet)")
check(len(br_vw_vol) == 1 and br_vw_cm != {} and br_vw_vol[0]["configMap"]["name"] == br_vw_cm["metadata"]["name"]
      and br_vw_cm["metadata"].get("namespace") == "mainbus-vaultwarden"
      and br_vw_cm["metadata"].get("annotations", {}).get("kustomize.toolkit.fluxcd.io/substitute") == "disabled"
      and list(br_vw_cm.get("data", {})) == ["user.vaultwarden.scss.hbs"]
      and br_vw_cm["data"]["user.vaultwarden.scss.hbs"] == (BR_VW_SCSS.read_text() if BR_VW_SCSS.is_file() else None),
      "Vaultwarden: the build has one ConfigMap vaultwarden-branding-<hash> (the Deployment names it, so a change "
      "rolls the pod) in the namespace, Flux does not substitute it, its only key is user.vaultwarden.scss.hbs "
      "and it is the committed file")
br_vw_src = BR_VW_SCSS.read_text() if BR_VW_SCSS.is_file() else "{{"
try:
    BR_VW_SCSS.read_bytes().decode("ascii")
    br_vw_ascii = True
except (UnicodeDecodeError, FileNotFoundError):
    br_vw_ascii = False
# The characters that stop the server: Handlebars reads "{{" (also "{{{" and "\{{") as an expression, and a
# malformed one is a parse error at start, which panics. "${" is Flux's.
check("{{" not in br_vw_src and "${" not in br_vw_src and "{%" not in br_vw_src and br_vw_ascii
      and not BR_DASH.search(br_vw_src) and br_vw_src.count("{") == br_vw_src.count("}") and BR_VW_SCSS.is_file(),
      "Vaultwarden's stylesheet holds no double opening brace (a Handlebars parse error panics the server at "
      "start), no ${, only ASCII, balanced braces")
# An exact allowlist, not a list of forbidden declarations (a blacklist cannot name every way to hide a
# control: transform, max-height, an off-screen position, a transparent colour, content: none). The file is
# read as flat rules, and what is left of it after the comments, the two $logo lines and the rules must be
# nothing, so a nested rule or an @-rule (@media, @font-face, @import) cannot hide in it. The rules, as
# (selector, sorted declarations), must be EXACTLY the nine below: the button's text shrunk, its icon
# hidden, its new label, the two loading-screen logos, the two stock header logos hidden, the two drawn ones.
BR_VW_BTN = "button.vw-sso-login > span > span > div"
BR_VW_HEAD = "auth-anon-layout bit-landing-header bit-svg"


def br_vw_read(src):
    """(rules, left over): the flat rules as (selector, sorted declarations) and what no rule or comment holds."""
    bare = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    bare = re.sub(r'(?m)^\$logo-(?:light|dark): url\("data:image/svg\+xml;base64,[A-Za-z0-9+/=]+"\);[ \t]*$', "", bare)
    rules = []
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", bare):
        decls = sorted((k.strip(), " ".join(v.split())) for k, _, v in
                       (d.partition(":") for d in body.split(";") if d.strip()))
        rules.append((" ".join(sel.split()), decls))
    return sorted(rules), re.sub(r"([^{}]+)\{([^{}]*)\}", "", bare).strip()


def br_vw_expected():
    def box(theme, logo):
        return (f".theme_{theme} {BR_VW_HEAD}::before", sorted([
            ("display", "block !important"), ("content", '"" !important'), ("width", "100% !important"),
            ("height", "42px !important"), ("background", f"{logo} no-repeat left center !important"),
            ("background-size", "contain !important")]))
    out = [(BR_VW_BTN, [("font-size", "0 !important")]),
           (f"{BR_VW_BTN} > bit-icon", [("display", "none !important")]),
           (f"{BR_VW_BTN}::after", sorted([("content", '"Sign in with MainBus"'), ("font-size", "0.875rem")])),
           box("light", "$logo-light"), box("dark", "$logo-dark")]
    for t in ("light", "dark"):
        out.append((f".theme_{t} app-root img.new-logo-themed", [("content", f"$logo-{t} !important")]))
        out.append((f".theme_{t} {BR_VW_HEAD} > svg", [("display", "none !important")]))
    return sorted(out)


br_vw_rules, br_vw_rest = br_vw_read(br_vw_src)
check(br_vw_rules == br_vw_expected() and br_vw_rest == "" and len(br_vw_rules) == 9,
      "Vaultwarden's stylesheet is exactly the nine allowed flat rules (the one sign-in button's text and icon, "
      "the loading-screen and header logos) and nothing else: no other declaration, selector, nested rule or "
      "@-rule, so nothing can hide, shrink, move, disable or blank a sign-in control")
check([s for s, b in br_vw_rules if ("content", '"Sign in with MainBus"') in b] == [f"{BR_VW_BTN}::after"]
      and "Use single sign-on" not in br_vw_src and (BR_VW_BTN, [("font-size", "0 !important")]) in br_vw_rules,
      "Vaultwarden's stylesheet relabels the one button, 'Use single sign-on' to 'Sign in with MainBus', and the "
      "rule that shrinks the stock text is on the same selector (both apply or neither: a changed page keeps the "
      "stock label)")
br_vw_files = {k: (BR_VW / n).read_bytes() if (BR_VW / n).is_file() else None for k, n in BR_VW_LOGOS.items()}
br_vw_vars = dict(re.findall(r'\$logo-(light|dark)\s*:\s*url\("data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)"\)', br_vw_src))
check(set(br_vw_vars) == {"light", "dark"} and br_vw_src.count('url("data:') == 2
      and all(br_vw_files[k] and base64.b64decode(br_vw_vars[k]) == br_vw_files[k] for k in br_vw_vars),
      "Vaultwarden's stylesheet embeds the kit's two lockups (the original mark, reading A) as quoted base64 data URIs, "
      "byte for byte the SVG files next to it")
_theme = {t: [(s, str(b)) for s, b in br_vw_rules if s.startswith(f".theme_{t} ")] for t in ("light", "dark")}
check(all(any("img.new-logo-themed" in s and f"$logo-{t}" in b for s, b in _theme[t])
          and any(s.endswith("bit-svg::before") and f"$logo-{t}" in b for s, b in _theme[t])
          and not any(f"$logo-{'dark' if t == 'light' else 'light'}" in b for _, b in _theme[t]) for t in _theme),
      "Vaultwarden's stylesheet shows the lockup on the loading screen and the sign-in header, the file for light "
      "backgrounds under .theme_light and the one for dark backgrounds under .theme_dark")
for _k, _n in BR_VW_LOGOS.items():
    _b = br_vw_files[_k] or b""
    check(len(_b) < 10_000 and b"<script" not in _b and b"${" not in _b and b"{{" not in _b and _b.startswith(b"<svg"),
          f"Vaultwarden: {_n} is a small plain SVG with no script and no brace pair that could stop Vaultwarden")
_br_vw_readme = (BR_VW / "README.md").read_text() if (BR_VW / "README.md").is_file() else ""
check(all(n in _br_vw_readme for n in BR_VW_LOGOS.values()) and "02-logo/mainbus" in _br_vw_readme
      and not BR_DASH.search(_br_vw_readme),
      "Vaultwarden: platform/vaultwarden/branding/README.md names the kit path the lockups were copied from")
# The single sign-on settings are Vaultwarden's own checks above: this package touches no SSO_* value.
check(not _vw_off and vw_vals.get("SSO_ONLY") == "true",
      "Vaultwarden: branding leaves every SSO_* value as it was (SSO_ONLY stays the only way in)")
code_wide(False)
# <<< branding: forgejo-vaultwarden <<<

# >>> branding: original mark >>>
# The ORIGINAL hardstaq mark, only resized, at every size, in every
# MainBus piece; the small-size cut of the mark (a simplified drawing with white bars) is never used. A file
# "contains the original mark" when the longest path of the kit's hardstaq-logo-orange.svg occurs in it, and
# "contains the small cut" when the longest path of hardstaq-logo-small-orange.svg does. The two paths are
# kept here as constants, so the check needs no kit on the machine. It reads every SVG under
# platform/*/branding and rust/static, decodes the SVGs that any tracked text file under platform/ or rust/
# inlines as a data URI (today Vaultwarden's stylesheet and Headlamp's plugin), and pins the sha256 of every
# raster file (PNG, ICO, ...), which has no path to look for.
# The longest path of branding_prime/kit/02-logo/mark/hardstaq-logo-orange.svg:
BR_MARK_ORIGINAL = (
    "M154.04 0 128.27 0 0 222.17 12.88 244.49 269.42 244.49 282.31 222.17ZM93.89 98.96 96.86 93.81 153.71"
    " 0.81 103.34 93.51 124 93.5 154.63 40.44 157.78 45.89 193.62 113.43 154.63 51.35 144.3 69.25 173.53 "
    "119.87 195.54 122.61 176.68 125.34 173.54 125.34 144.3 175.97 154.28 193.24 194.06 129.81 159 195.99"
    " 183.16 195.98 213.8 142.92 216.77 148.07 268.88 243.79 213.79 153.82 203.47 171.72 234.1 224.78 "
    "227.81 224.78 151.4 222.05 224.66 219.32 214.32 201.43 155.86 201.43 142.49 219.12 149.56 201.42 "
    "151.13 198.71 121.9 148.07 101.94 148.07 136.99 214.24 97.21 150.79 85.14 171.72 115.77 224.78 "
    "109.83 224.78 0.87 222.05 106.33 219.32 95.99 201.43 34.73 201.43 37.87 195.98 78.44 131.18 44.17 "
    "195.99 64.84 195.98 94.06 145.35 85.43 124.93 97.22 139.9 98.79 142.62 157.26 142.62 167.23 125.35 "
    "92.41 122.61 167.25 119.88 155.16 98.96Z"
)
# The longest path of branding_prime/kit/02-logo/mark/hardstaq-logo-small-orange.svg (refused everywhere):
BR_MARK_SMALL = (
    "M154.04 0 128.27 0 0 222.17 12.88 244.49 269.42 244.49 282.31 222.17ZM136.04 25.95 140.77 28.68 "
    "103.34 93.51 124 93.5 154.63 40.44 186.43 95.52 181.71 98.25 154.63 51.35 144.3 69.25 173.53 119.87 "
    "190.04 119.88 190.04 125.34 173.54 125.34 144.3 175.97 154.28 193.24 182.14 144.99 186.87 147.72 159"
    " 195.99 183.16 195.98 213.8 142.92 255.95 215.93 251.22 218.66 213.79 153.82 203.47 171.72 234.1 "
    "224.78 170.5 224.78 170.5 219.32 224.66 219.32 214.32 201.43 155.87 201.43 147.61 215.72 142.88 "
    "212.99 151.13 198.71 121.9 148.07 101.96 148.07 129.81 196.33 125.08 199.06 97.21 150.79 85.14 "
    "171.72 115.77 224.78 31.47 224.78 31.47 219.32 106.33 219.32 95.99 201.43 34.73 201.43 66.53 146.35 "
    "71.26 149.08 44.17 195.99 64.84 195.98 94.06 145.35 85.82 131.06 90.54 128.33 98.79 142.62 157.26 "
    "142.62 167.23 125.35 111.51 125.34 111.51 119.88 167.25 119.88 155.16 98.96 93.89 98.96Z"
)
BR_MARK_FILES = sorted({*(ROOT / "platform").glob("*/branding/**/*"), *(ROOT / "rust/static").glob("*")})
# A flat rectangle with no mark in it (authentik's flow background): the one SVG that does not show the mark.
BR_MARK_NO_MARK = {"platform/authentik/branding/background.svg"}
# Every raster brand file, by the sha256 of the kit file it is a byte for byte copy of. A path-and-pixel-size
# check cannot tell the original mark from the small cut (both are 32 x 32 at the same file name), so the
# bytes are pinned. To change one, copy a new kit file (never edit one) and put its digest here:
BR_MARK_RASTER = {
    # 05-web/favicons-mainbus/favicon-32.png (transparent, the mark fills the icon)
    "platform/authentik/branding/favicon.png": "a2f8335f2955781ea8c07d90d084309d9eebb03ac2a948454b09d15a8c54c5dc",
    "platform/forgejo/branding/favicon.png": "a2f8335f2955781ea8c07d90d084309d9eebb03ac2a948454b09d15a8c54c5dc",
    # 05-web/tool-icons/hardstaq-icon-square_512.png
    "platform/forgejo/branding/logo.png": "20c9c08d246475a7119ff6bcc77db80d335744ec348a7481c424b2b9ef6404f3",
    # 05-web/tool-icons/hardstaq-touch-icon-opaque_180.png
    "platform/forgejo/branding/apple-touch-icon.png": "d5b2e020c71e0ef7835c964457417e67ec08bbe00209f363f7b786e7ed545a24",
}
BR_MARK_RASTER_EXT = {".png", ".ico", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".bmp", ".tif", ".tiff"}
BR_MARK_RASTER_MAGIC = (b"\x89PNG", b"\x00\x00\x01\x00", b"\xff\xd8\xff", b"GIF8", b"BM", b"II*\x00", b"MM\x00*")


def br_mark_is_raster(p):
    if p.suffix.lower() in BR_MARK_RASTER_EXT:
        return True
    head = p.read_bytes()[:12]
    return head.startswith(BR_MARK_RASTER_MAGIC) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")


def br_mark_svgs():
    """(label, text) of every SVG that is a brand file, and of every SVG that any tracked text file under
    platform/ or rust/ inlines as a data URI (base64 or URL encoded), as the tools receive it."""
    out = []
    for p in BR_MARK_FILES:
        if p.is_file() and p.suffix == ".svg":
            out.append((str(p.relative_to(ROOT)), p.read_text(encoding="utf-8", errors="replace")))
    for rel in tracked:
        if not rel.startswith(("platform/", "rust/")) or rel.endswith(".svg") or not (ROOT / rel).is_file():
            continue
        raw = (ROOT / rel).read_bytes()
        if b"data:image/svg" not in raw:
            continue
        found = re.findall(r"data:image/svg\+xml(?:;charset=[A-Za-z0-9-]+)?(;base64)?,([^\"'`)\s]+)",
                           raw.decode("utf-8", errors="replace"))
        for i, (b64, u) in enumerate(found):
            body = (base64.b64decode(u + "=" * (-len(u) % 4)) if b64
                    else urllib.parse.unquote(u).encode())
            out.append((f"{rel} (data URI {i + 1})", body.decode("utf-8", errors="replace")))
    return out


br_mark_all = br_mark_svgs()
br_mark_lost = [n for n, t in br_mark_all if BR_MARK_ORIGINAL not in t and n not in BR_MARK_NO_MARK]
check(len(br_mark_all) >= 15 and sum(1 for n, _ in br_mark_all if "data URI" in n) == 5,
      "Original mark: the check sees every brand SVG (platform/*/branding, rust/static) and the five SVGs inlined as "
      "data URIs (two in Vaultwarden's stylesheet, three in Headlamp's plugin), in whatever tracked file under "
      "platform/ or rust/ they are inlined, base64 or URL encoded")
check(not [n for n, t in br_mark_all if BR_MARK_SMALL in t],
      f"Original mark: no brand file and no inlined SVG contains the small cut of the mark (the "
      f"original mark at every size, only resized) "
      f"{[n for n, t in br_mark_all if BR_MARK_SMALL in t]}")
check(not br_mark_lost,
      f"Original mark: every brand SVG that shows the mark contains the original mark's path {br_mark_lost}")
check(not [str(p.relative_to(ROOT)) for p in BR_MARK_FILES if "-small" in p.name],
      "Original mark: no brand file is named -small (that name is the small cut's)")
# A raster file has no path to look for, so it is pinned by its bytes. This is not a digest to refresh: a
# failure here means the file is not the kit's original-mark file (it may be the small cut, which has the same
# size and name), so copy the kit file again; only a deliberate new kit file changes the constant.
br_mark_rasters = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in BR_MARK_FILES if p.is_file() and br_mark_is_raster(p)}
br_mark_bad_raster = sorted(
    [f"{n} is not a pinned raster brand file" for n in br_mark_rasters if n not in BR_MARK_RASTER]
    + [f"{n} is not the kit's original-mark file" for n, d in br_mark_rasters.items()
       if n in BR_MARK_RASTER and d != BR_MARK_RASTER[n]]
    + [f"{n} is missing" for n in BR_MARK_RASTER if n not in br_mark_rasters])
check(not br_mark_bad_raster,
      "Original mark: every PNG, ICO or other raster brand file under platform/*/branding and rust/static is one of "
      "the four pinned kit files, byte for byte (the mark itself, not a digest to refresh: the small cut has the "
      f"same size and name) {br_mark_bad_raster}")
# <<< branding: original mark <<<

# >>> Mail Relay and outbound mail (ADR-0018, platform/mail-relay) >>>
# One relay inside the cluster: its upstream, sender and sender domain come
# from the environment; every component sends to it, from the environment's
# sender, without credentials; only those components' namespaces reach it;
# its upstream credential is the operator's typed-in Secret, which it waits for,
# and nothing waits for the relay.
mr_docs = [d for f in sorted((ROOT / "platform/mail-relay").glob("*.yaml")) for d in yaml.safe_load_all(f.read_text()) if d]
mr_hr = next(d for d in mr_docs if d.get("kind") == "HelmRelease")
mr = mr_hr["spec"]["values"]
mr_rel = release["mail_relay"]["postfix"]
RELAY_HOST = f"{mr['fullnameOverride']}.{mr_hr['metadata']['namespace']}.svc"
RELAY_PORT = mr["service"]["port"]
check(RELAY_HOST == "mail-relay.mainbus-mail-relay.svc" and RELAY_PORT == 587 and mr["service"]["type"] == "ClusterIP",
      f"Mail Relay is the ClusterIP Service {RELAY_HOST}:{RELAY_PORT}, inside the cluster only")
check(f"{mr['image']['repository']}:{mr['image']['tag']}" == mr_rel["image"] and "@sha256:" in mr_rel["image"]
      and mr_hr["spec"]["chart"]["spec"]["chart"] == mr_rel["chart_name"],
      "Mail Relay runs the release file's chart and image, by digest")
mr_gen, mr_pf = mr["config"]["general"], mr["config"]["postfix"]
check(mr_gen.get("RELAYHOST") == "[${mail_upstream_host}]:${mail_upstream_port}"
      and mr_gen.get("ALLOWED_SENDER_DOMAINS") == "${mail_sender_domain}"
      and "ALLOW_EMPTY_SENDER_DOMAINS" not in mr_gen,
      "Mail Relay: upstream and allowed sender domain from the environment (mail section)")
check(mr_pf.get("smtp_tls_security_level") == "secure",
      "Mail Relay requires TLS to the upstream and verifies its certificate (smtp_tls_security_level secure)")
# The credential: the Secret mounted whole (kubelet refreshes it; a subPath
# would not), the password only as a file, and sasl-watch.sh, run by the
# image from /docker-init.d/, picking up a rotation (README.md, "Rotating
# the upstream credential").
mr_env = {e["name"]: e for e in mr.get("extraEnv") or []}
mr_vols = {v["name"]: v for v in mr.get("extraVolumes") or []}
mr_mounts = {m["name"]: m for m in mr.get("extraVolumeMounts") or []}
UPSTREAM = (mr_vols.get("upstream", {}).get("secret") or {}).get("secretName")
UPSTREAM_DIR = mr_mounts.get("upstream", {}).get("mountPath")
check(UPSTREAM == "mail-relay-upstream" and not mr.get("secret") and not mr.get("existingSecret")
      and not any(re.search(r"user|pass|secret|token", k, re.I) for k in [*mr_gen, *mr_pf]),
      "Mail Relay's upstream credential comes only from the Secret mail-relay-upstream, as a volume")
check(mr_env.get("RELAYHOST_USERNAME", {}).get("valueFrom") == {"secretKeyRef": {"name": UPSTREAM,
                                                                                 "key": "RELAYHOST_USERNAME"}}
      and mr_env.get("RELAYHOST_PASSWORD_FILE", {}).get("value") == f"{UPSTREAM_DIR}/RELAYHOST_PASSWORD"
      and "RELAYHOST_PASSWORD" not in mr_env,
      "Mail Relay: the password reaches the image only as a file (RELAYHOST_PASSWORD_FILE), never as a variable")
check(UPSTREAM_DIR == "/run/secrets/mail-relay-upstream" and mr_mounts["upstream"].get("readOnly") is True
      and "subPath" not in mr_mounts["upstream"],
      "Mail Relay mounts the upstream Secret read-only and whole (no subPath), so kubelet refreshes it")
mr_watch = ROOT / "platform/mail-relay/sasl-watch.sh"
mr_watch_text = mr_watch.read_text()
mr_kust = yaml.safe_load((ROOT / "platform/mail-relay/kustomization.yaml").read_text())
mr_init = mr_vols.get("init", {}).get("configMap") or {}
check(mr_init.get("name") == "mail-relay-init" and mr_init.get("defaultMode") == 0o444
      and mr_mounts.get("init", {}).get("mountPath") == "/docker-init.d"
      and any(g["name"] == mr_init.get("name") and g.get("files") == ["sasl-watch.sh"]
              and g.get("options", {}).get("disableNameSuffixHash") is True
              for g in mr_kust.get("configMapGenerator", [])),
      "Mail Relay: sasl-watch.sh is mounted at /docker-init.d/ from the ConfigMap mail-relay-init, not executable "
      "(the image runs it with bash instead of sourcing it)")
mr_sum = hashlib.sha256(mr_watch.read_bytes()).hexdigest()
check((mr.get("pod", {}).get("annotations") or {}).get("checksum/sasl-watch") == mr_sum,
      f"Mail Relay: the pod's checksum/sasl-watch annotation is sasl-watch.sh's sha256 ({mr_sum}), "
      "so a change to the script restarts the pod")
check(f"DIR={UPSTREAM_DIR}\n" in mr_watch_text and "SELF=/docker-init.d/sasl-watch.sh\n" in mr_watch_text
      and "set -x" not in mr_watch_text
      and not [ln for ln in mr_watch_text.splitlines() if re.search(r"\b(log|echo)\b.*\$(pass|want)\b", ln)]
      and subprocess.run(["bash", "-n", str(mr_watch)], check=False).returncode == 0,
      "Mail Relay: sasl-watch.sh is valid bash, reads the mounted Secret's directory and never traces the password")
check(not mr["config"].get("opendkim") and not [k for k in mr_gen if k.startswith("DKIM")]
      and not (mr.get("mountSecret") or {}).get("enabled"),
      "Mail Relay does not sign (no DKIM): the upstream signs")
check(mr["persistence"].get("enabled") is True and mr["persistence"].get("storageClass") == "longhorn-nobackup",
      "Mail Relay keeps its queue on a Longhorn volume, not backed up")

# The test domains (README.md, "Test domains: accepted and discarded"):
# the relay's settings with each environment's values, as Postfix gets
# them. On lab and pre every recipient in a test domain or below it is
# accepted from the allowed sender domain only and goes to the discard
# transport, never to the relayhost; on prod the domain appears nowhere and
# the restrictions are the image's own (a domain without DNS refused, the
# sender domain required, the rest refused).
ALLOWED_SENDERS = "check_sender_access lmdb:/etc/postfix/allowed_senders"
check(mr_pf.get("smtpd_restriction_classes") == "test_domain_discard"
      and mr_pf.get("test_domain_discard") == f"{ALLOWED_SENDERS}, reject"
      and mr_pf.get("smtpd_recipient_restrictions")
      == f"reject_non_fqdn_recipient, check_recipient_access ${{mail_discard_access}}, reject_unknown_recipient_domain, "
         f"{ALLOWED_SENDERS}, reject"
      and mr_pf.get("transport_maps") == "${mail_discard_transport}",
      "Mail Relay: the recipient restrictions are the image's, with the discard lookup before the DNS check of the "
      "recipient's domain, and transport_maps from mail_discard_transport")


def postfix_inline(value):
    """A Postfix inline:{ k=v, ... } table as a dict; None for anything else."""
    found = re.fullmatch(r"inline:\{ (.+) \}", value)
    return dict(kv.split("=", 1) for kv in found.group(1).split(", ")) if found else None


for env in ENVS:
    fv = FLUX_VARS[env]
    pf = {k: re.sub(r"\$\{(" + VARNAME + r")\}", lambda m: fv.get(m.group(1), m.group(0)), str(v))
          for k, v in mr_pf.items()}
    stage = fv["mainbus_stage"]
    if stage in ("lab", "pre"):
        access = postfix_inline(fv["mail_discard_access"]) or {}
        transport = postfix_inline(fv["mail_discard_transport"]) or {}
        want = {k for d in MAIL_DISCARD_DOMAINS for k in (d, "." + d)}
        check(set(access) == set(transport) == want and set(access.values()) == {"test_domain_discard"}
              and set(transport.values()) == {"discard:test-domain"}
              and pf["transport_maps"] == fv["mail_discard_transport"]
              and f"check_recipient_access {fv['mail_discard_access']}, reject_unknown_recipient_domain"
              in pf["smtpd_recipient_restrictions"],
              f"{env} (stage {stage}): the Mail Relay accepts and discards every recipient under "
              f"{', '.join(MAIL_DISCARD_DOMAINS)}, nothing for it reaches the relayhost")
    else:
        check(fv["mail_discard_access"] == "static:DUNNO" and fv["mail_discard_transport"] == ""
              and not [d for d in MAIL_DISCARD_DOMAINS for v in pf.values() if d in v],
              f"{env} (stage {stage}): the Mail Relay has no discard rule for the test domains")

# The environment's mail values: substituted as plain strings (Flux
# substitutes into YAML text), safe in INI files (Forgejo, Grafana: # and ;
# start comments, " quotes), the sender inside the allowed domain, and none
# of them written anywhere Flux reads from.
MAIL_VARS = ("mail_upstream_host", "mail_upstream_port", "mail_from", "mail_from_name", "mail_reply_to",
             "mail_sender_domain")
ADDRESS = re.compile(r"[^@\s<>\"]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
for env in ENVS:
    fv = FLUX_VARS[env]
    m = env_file(env)["all"]["vars"]["mainbus_env"]["mail"]
    unsafe = [k for k in MAIL_VARS if k != "mail_upstream_port"
              and (yaml.safe_load(f"k: {fv[k]}") != {"k": fv[k]} or set(fv[k]) & set("#;\"\n"))]
    check(not unsafe, f"{env}: mail values substitute as plain strings and are INI-safe {unsafe or ''}")
    check(isinstance(m["upstream"]["port"], int) and 0 < m["upstream"]["port"] < 65536
          and re.fullmatch(r"[A-Za-z0-9.-]+", str(m["upstream"]["host"])) is not None,
          f"{env}: mail.upstream is a host name and a port")
    check(ADDRESS.fullmatch(fv["mail_from"]) is not None and ADDRESS.fullmatch(fv["mail_reply_to"]) is not None
          and fv["mail_from"].lower().endswith("@" + fv["mail_sender_domain"].lower()),
          f"{env}: mail.from and mail.reply_to are addresses, mail.from in mail.sender_domain")
    literal = []
    for top in (ROOT / "platform", *sorted({FLUX / env, DATA_ROOT / "clusters" / env})):
        for f in sorted(p for p in top.rglob("*") if p.is_file() and p.suffix != ".md"):
            text = f.read_text(errors="replace").lower()
            literal += [f"{shown(f)}: {fv[k]}" for k in ("mail_upstream_host", "mail_from", "mail_reply_to")
                        if fv[k].lower() in text]
    check(not literal, f"{env}: no mail value of environment.yml is written in platform/ or clusters/{env}/ {literal or ''}")
    # The fallback support mail (ADR-0025): an address, plain in YAML, JSON
    # (authentik's footer links) and a mailto: link, and written only in
    # environment.yml (the Flux variable support_email everywhere else, the
    # MainBus UI's MAINBUS_UI_SUPPORT_EMAIL included).
    sup_mail = fv["support_email"]
    check(re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}", sup_mail) is not None
          and yaml.safe_load(f"k: {sup_mail}") == {"k": sup_mail},
          f"{env}: support.email is one mail address ({sup_mail})")
    literal = [str(shown(f))
               for top in (ROOT / "platform", *sorted({FLUX / env, DATA_ROOT / "clusters" / env}), ROOT / "rust/src",
                           ROOT / "rust/static")
               for f in sorted(p for p in top.rglob("*") if p.is_file())
               if sup_mail.lower() in f.read_text(errors="replace").lower()]
    check(not literal, f"{env}: support.email ({sup_mail}) is written in no file of platform/, rust/ or "
                       f"clusters/{env}/ {literal or ''}")


def no_credentials(settings):
    return not [k for k in settings if re.search(r"user|pass|secret|token|auth", str(k), re.I) and settings[k]]


# Each component: host and port of the relay, the environment's sender, no
# credential, no TLS on the hop (the relay offers none inside the cluster).
FROM_WITH_NAME = '"${mail_from_name}" <${mail_from}>'
mail_senders = {}
if LV:
    fj_mail = fj_cfg.get("mailer", {})
fj_ns = next(d for d in yaml.safe_load_all((ROOT / "platform/forgejo/helmrelease.yaml").read_text())
             if d and d.get("kind") == "HelmRelease")["metadata"]["namespace"]
if LV:
    mail_senders["Forgejo"] = (fj_ns, fj_mail.get("ENABLED") is True and fj_mail.get("PROTOCOL") == "smtp"
                               and fj_mail.get("SMTP_ADDR") == RELAY_HOST and fj_mail.get("SMTP_PORT") == RELAY_PORT
                               and fj_mail.get("FROM") == FROM_WITH_NAME
                               and fj_cfg.get("mailer.override_header", {}).get("Reply-To") == "${mail_reply_to}",
                               no_credentials(fj_mail) and not [e for e in fj["gitea"].get("additionalConfigFromEnvs", [])
                                                                if e["name"].startswith("FORGEJO__MAILER__")])
ak_mail = ak_hr["authentik"].get("email", {})
ak_ns = next(d for d in yaml.safe_load_all((ROOT / "platform/authentik/helmrelease.yaml").read_text())
             if d and d.get("kind") == "HelmRelease")["metadata"]["namespace"]
ak_envs = [e["name"] for part in ("global", "server", "worker") for e in (ak_hr.get(part) or {}).get("env", [])]
if LV:
    mail_senders["authentik"] = (ak_ns, ak_mail.get("host") == RELAY_HOST and ak_mail.get("port") == RELAY_PORT
                                 and ak_mail.get("use_tls") is False and ak_mail.get("use_ssl") is False
                                 and ak_mail.get("from") == FROM_WITH_NAME,
                                 no_credentials(ak_mail) and not [n for n in ak_envs if n.startswith("AUTHENTIK_EMAIL__")])
vw_vals = {k: e.get("value") for k, e in vw_env.items()}
if LV:
    mail_senders["Vaultwarden"] = (vw_dep["metadata"]["namespace"],
                                   vw_vals.get("SMTP_HOST") == RELAY_HOST and vw_vals.get("SMTP_PORT") == str(RELAY_PORT)
                                   and vw_vals.get("SMTP_SECURITY") == "off" and vw_vals.get("SMTP_FROM") == "${mail_from}"
                                   and vw_vals.get("SMTP_FROM_NAME") == "${mail_from_name}",
                                   not [k for k in vw_env if k.startswith("SMTP_") and not no_credentials({k: True})])
monitoring_hr = next(d for d in yaml.safe_load_all((ROOT / "platform/monitoring-metrics/helmrelease.yaml").read_text())
                if d and d.get("kind") == "HelmRelease")
if LV:
    gf_smtp = gf["grafana.ini"].get("smtp", {})
    mail_senders["Grafana"] = (monitoring_hr["metadata"]["namespace"],
                               gf_smtp.get("enabled") is True and gf_smtp.get("host") == f"{RELAY_HOST}:{RELAY_PORT}"
                               and gf_smtp.get("from_address") == "${mail_from}"
                               and gf_smtp.get("from_name") == "${mail_from_name}"
                               and gf_smtp.get("startTLS_policy") == "NoStartTLS",
                               no_credentials(gf_smtp) and not (gf.get("smtp") or {}).get("existingSecret")
                               and not [k for k in [*(gf.get("envValueFrom") or {}), *(gf.get("env") or {})]
                                        if k.startswith("GF_SMTP_")])
am_global = monitoring_hr["spec"]["values"]["alertmanager"].get("config", {}).get("global", {})
if LV:
    mail_senders["Alertmanager"] = (monitoring_hr["metadata"]["namespace"],
                                    am_global.get("smtp_smarthost") == f"{RELAY_HOST}:{RELAY_PORT}"
                                    and am_global.get("smtp_from") == "${mail_from}"
                                    and am_global.get("smtp_require_tls") is False,
                                    no_credentials({k.removeprefix("smtp_"): v for k, v in am_global.items()
                                                    if k.startswith("smtp_")}))
# wg-portal (platform/wg-portal): its config.yaml, mail section. The sender
# with its name in one string, as Forgejo and authentik take it.
_wgp_cfg_path = ROOT / "platform/wg-portal/config.yaml"
_wgp_cfg = yaml.safe_load(_wgp_cfg_path.read_text()) if _wgp_cfg_path.exists() else {}
_wgp_mail = (_wgp_cfg or {}).get("mail") or {}
mail_senders["wg-portal"] = ("mainbus-vpn",
                             _wgp_mail.get("host") == RELAY_HOST and _wgp_mail.get("port") == RELAY_PORT
                             and _wgp_mail.get("encryption") == "none" and _wgp_mail.get("from") == FROM_WITH_NAME,
                             no_credentials(_wgp_mail))
if LV:
    for name, (ns, settings_ok, no_creds) in mail_senders.items():
        check(settings_ok, f"{name} sends through the Mail Relay ({RELAY_HOST}:{RELAY_PORT}) from the environment's sender")
        check(no_creds, f"{name}'s mail settings carry no credential")
# The sender as a component parses it: the quoted display name keeps its
# parentheses (Python's parser, like Go's net/mail, reads "..." as the name).
from email.utils import parseaddr  # noqa: E402

for env in ENVS:
    fv = FLUX_VARS[env]
    parsed = parseaddr(FROM_WITH_NAME.replace("${mail_from_name}", fv["mail_from_name"]).replace("${mail_from}", fv["mail_from"]))
    check(parsed == (fv["mail_from_name"], fv["mail_from"]),
          f"{env}: the sender with its name parses back to {fv['mail_from_name']!r} and {fv['mail_from']}")

# The NetworkPolicy: exactly the namespaces of the components above, on the
# relay's port; the relay's own egress only to DNS and the upstream's port.
np = next(d for d in mr_docs if d.get("kind") == "NetworkPolicy")
np_from = [s for r in np["spec"]["ingress"] for s in r["from"]]
np_ns = {v for s in np_from for x in s.get("namespaceSelector", {}).get("matchExpressions", [])
         if x["key"] == "kubernetes.io/metadata.name" and x["operator"] == "In" for v in x["values"]}
if LV:
    check(np_ns == {ns for ns, *_ in mail_senders.values()}
          == {"mainbus-forgejo", "mainbus-authentik", "mainbus-vaultwarden", "mainbus-monitoring", "mainbus-vpn"}
          and all(set(s) == {"namespaceSelector"} for s in np_from) and len(np["spec"]["ingress"]) == 1
          and np["spec"]["ingress"][0]["ports"] == [{"protocol": "TCP", "port": RELAY_PORT}],
          f"Mail Relay NetworkPolicy admits exactly the sending namespaces {sorted(np_ns)} on {RELAY_PORT}")
check(np["metadata"]["namespace"] == mr_hr["metadata"]["namespace"]
      and np["spec"]["podSelector"] == {"matchLabels": {"app.kubernetes.io/name": mr_rel["chart_name"],
                                                       "app.kubernetes.io/instance": mr_hr["metadata"]["name"]}}
      and set(np["spec"]["policyTypes"]) == {"Ingress", "Egress"},
      "Mail Relay NetworkPolicy selects the relay's pods (the chart's selector labels), ingress and egress")
np_egress_ports = sorted((p["protocol"], str(p["port"])) for r in np["spec"]["egress"] for p in r["ports"])
check(np_egress_ports == sorted([("UDP", "53"), ("TCP", "53"), ("TCP", "${mail_upstream_port}")]),
      "Mail Relay reaches only DNS and the upstream's port")

# Flux: the relay waits for the operator's Secret; no component waits for the
# relay (mail is not needed to run).
for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    env = env_dir.name
    eks = {doc["metadata"]["name"]: doc for fk in sorted(env_dir.glob("*.yaml")) for doc in substituted(fk)
           if isinstance(doc, dict) and doc.get("kind") == "Kustomization" and "spec" in doc}
    mrs, mrk = eks.get("mail-relay-secrets", {}).get("spec", {}), eks.get("mail-relay", {}).get("spec", {})
    check(mrs.get("path") == f"./clusters/{env}/secrets/mail-relay"
          and {"apiVersion": "v1", "kind": "Secret", "name": UPSTREAM,
               "namespace": mr_hr["metadata"]["namespace"]} in mrs.get("healthChecks", [])
          and "mail-relay-secrets" in {d["name"] for d in mrk.get("dependsOn", [])},
          f"{env}: mail-relay waits for mail-relay-secrets, which health-checks {UPSTREAM}")
    waiting = sorted(n for n, k in eks.items() if "mail-relay" in {d["name"] for d in k["spec"].get("dependsOn", [])})
    check(not waiting, f"{env}: no Kustomization depends on mail-relay {waiting or ''}")

# Typed-in secrets (typed_secrets.yml): each lands in a directory a decrypting
# Kustomization applies and health-checks, and once written holds exactly its
# keys. The relay's upstream credential is one of them.
for env in ENVS:
    typed = typed_secrets(env)
    eks = {doc["metadata"]["name"]: doc for fk in sorted((FLUX / env).glob("*.yaml"))
           for doc in substituted(fk) if isinstance(doc, dict) and doc.get("kind") == "Kustomization" and "spec" in doc}
    # A file typed_secrets.yml declares is never generated (the module's
    # without_typed), even when the shared declaration has it (backup-store).
    typed_files = {t["file"] for t in typed}
    generated_names = {(e["namespace"], e["name"]) for e in generated_secrets(env) if e["file"] not in typed_files}
    for t in typed:
        path = generator.secret_path(t, env)
        d = str(Path(path).parent)
        # Health-checked by name, or applied by a Kustomization that waits
        # for every object it applies (wait: true, as backup-secrets does for
        # backup-store on hcloud); that the file exists is the preflight's
        # check ("Check that every typed secret exists").
        hc = [k for k in eks.values() if k["spec"]["path"].removeprefix("./").rstrip("/") == d
              and k["spec"].get("decryption", {}).get("provider") == "sops"
              and ({"apiVersion": "v1", "kind": "Secret", "name": t["name"], "namespace": t["namespace"]}
                   in k["spec"].get("healthChecks", []) or k["spec"].get("wait") is True)]
        check(Path(path).name == f"{t['name']}.sops.yaml" and d in secret_paths and hc
              and (t["namespace"], t["name"]) not in generated_names and len(set(t["keys"])) == len(t["keys"]) > 0,
              f"{env}: typed-in secret {path} is applied with decryption and health-checked")
        if (DATA_ROOT / path).exists():
            doc = yaml.safe_load((DATA_ROOT / path).read_text())
            check(doc.get("kind") == "Secret" and is_encrypted(doc)
                  and (doc["metadata"].get("name"), doc["metadata"].get("namespace")) == (t["name"], t["namespace"])
                  and set(doc.get("stringData") or doc.get("data") or {}) == set(t["keys"]),
                  f"{env}: {path} is encrypted and holds exactly {t['keys']}")
    upstream = next((t for t in typed if (t["namespace"], t["name"]) == (mr_hr["metadata"]["namespace"],
                                                                       UPSTREAM)), {})
    check(set(upstream.get("keys", [])) == {"RELAYHOST_USERNAME", "RELAYHOST_PASSWORD"},
          f"{env}: the relay's upstream credential is a typed-in secret with RELAYHOST_USERNAME and RELAYHOST_PASSWORD "
          "(the variables docker-postfix reads)")
# <<< Mail Relay <<<

# The RKE2 installer maps Leap Micro to its Tumbleweed ("microos") repository
# unless told it is SL Micro; that repository's rke2-selinux policy does not
# load on Leap Micro 6.2, and etcd then cannot start (install.yml).
rke2_install = yaml.safe_load((ROOT / "ansible/roles/rke2_server/tasks/install.yml").read_text())
installer = next((t for t in rke2_install if "rke2-install.sh" in str(t.get("ansible.builtin.command", ""))), {})
check(installer.get("environment", {}).get("VARIANT_ID") == "sle-micro",
      "RKE2 installer runs with VARIANT_ID=sle-micro (slemicro RPM repository, not microos)")
check(any("semodule -l" in str(t.get("ansible.builtin.command", "")) for t in rke2_install),
      "RKE2 install checks the rke2 SELinux module made it into the snapshot")

# >>> Versions and release tags (ADR-0022, scripts/release.py) >>>
_rspec = importlib.util.spec_from_file_location("release", ROOT / "scripts/release.py")
rel = importlib.util.module_from_spec(_rspec)
_rspec.loader.exec_module(rel)
GOOD = ("v0.1.0", "v0.1.0-alpha.1", "v0.1.0-beta.12", "v0.1.0-rc.3", "v1.0.0", "v10.20.30-rc.1")
BAD = ("0.1.0", "v0.1", "v0.1.0.0", "v01.1.0", "v0.01.0", "v0.1.00", "v0.1.0-alpha", "v0.1.0-alpha.0",
       "v0.1.0-alpha.01", "v0.1.0-alpha1", "v0.1.0-dev.1", "v0.1.0-ALPHA.1", "v0.1.0+build.1",
       "v0.1.0-rc.1+b", "v0.1.0-alpha.1.2", " v0.1.0", "v0.1.0\n", "V0.1.0")
check(all(rel.parse(v) for v in GOOD), f"release: SemVer with -alpha.N, -beta.N, -rc.N is accepted {GOOD}")
_wrong = [v for v in BAD if rel.parse(v)]
check(not _wrong, f"release: everything else is refused {_wrong or ''}")
# Pre-releases sort before their release, numerically, alpha < beta < rc.
ORDER = ["v0.1.0-alpha.1", "v0.1.0-alpha.2", "v0.1.0-alpha.10", "v0.1.0-beta.1", "v0.1.0-rc.1",
         "v0.1.0-rc.2", "v0.1.0", "v0.1.1-alpha.1", "v0.1.1", "v0.2.0-alpha.1", "v0.2.0", "v0.10.0", "v1.0.0-rc.1",
         "v1.0.0"]
check(sorted(reversed(ORDER), key=rel.sort_key) == ORDER, "release: tags sort in SemVer order")
check(rel.previous("v0.1.0", ORDER) == "v0.1.0-rc.2" and rel.previous("v0.1.0-alpha.1", ORDER) is None
      and rel.previous("v0.3.0-alpha.1", ORDER + ["not-a-version"]) == "v0.2.0",
      "release: the previous tag is the greatest that sorts before")
check(not rel.order_errors("v0.1.0-alpha.3", ["v0.1.0-alpha.2", "other"])
      and rel.order_errors("v0.1.0-alpha.2", ["v0.1.0-alpha.2"])
      and rel.order_errors("v0.1.0-alpha.9", ["v0.1.0-beta.1"])
      and rel.order_errors("v0.1.0-rc.1", ["v0.1.0"]),
      "release: a new tag must be greater than every existing one")
check(rel.base("v0.1.0-rc.2") == "v0.1.0" and rel.release_file("v0.1.0-beta.1") == ROOT / "releases/v0.1.0.yaml",
      "release: a tag maps to releases/<vX.Y.Z>.yaml without its suffix")
DRAFT, CERT = "release: v0.1.0\nstatus: draft\n", "release: v0.1.0\nstatus: certified\n"
check(not rel.release_file_errors("v0.1.0-alpha.1", DRAFT) and not rel.release_file_errors("v0.1.0", CERT),
      "release: a pre-release tags a draft file, a plain version a certified one")
check(any("must be certified" in e for e in rel.release_file_errors("v0.1.0", DRAFT)),
      "release: a plain version needs status: certified")
check(any("must be draft" in e for e in rel.release_file_errors("v0.1.0-rc.1", CERT)),
      "release: a pre-release of a certified file is refused")
check(rel.release_file_errors("v0.1.0", "release: v0.1.0\nstatus: final\n")
      and rel.release_file_errors("v0.1.0-alpha.1", "release: v0.2.0\nstatus: draft\n")
      and rel.release_file_errors("v0.1.0-alpha.1", "- a list\n"),
      "release: an unknown status, a mismatched release: or a malformed file is refused")
# The changelog
# (https://docs.hardstaq.com/mainbus/releasing.html#the-changelog): mainbus
# release-tag and the release workflow refuse a tag without its own dated,
# non-empty entry.
_CL = ("# Changelog\n\n## [Unreleased]\n\n### Added\n\n- Next.\n\n"
       "## [v0.1.1-alpha.1] - 2026-11-25\n\n### Fixed\n\n- A bug, with its symptom.\n\n"
       "## [v0.1.1-alpha.0] - 2026-11-24\n\nNothing here.\n")
check(not rel.changelog_errors("v0.1.1-alpha.1", _CL)
      and rel.changelog_entry("v0.1.1-alpha.1", _CL) == "### Fixed\n\n- A bug, with its symptom.",
      "release: a tag with a dated entry and at least one item passes, and the notes get that entry alone")
check(any("has no entry" in e for e in rel.changelog_errors("v0.1.1-alpha.2", _CL))
      and rel.changelog_entry("v0.1.1-alpha.2", _CL) is None,
      "release: a tag without its CHANGELOG.md entry is refused")
check(any("is empty" in e for e in rel.changelog_errors("v0.1.1-alpha.0", _CL)),
      "release: an entry without a ### section and an item is refused")
check(any("no date" in e for e in rel.changelog_errors("v0.1.1-rc.1", "## [v0.1.1-rc.1]\n\n### Fixed\n\n- X.\n"))
      and any("2 entries" in e for e in rel.changelog_errors("v0.1.1", "## [v0.1.1] - 2026-12-01\n\n### Added\n\n- X.\n"
                                                                     "## [v0.1.1] - 2026-12-02\n\n### Added\n\n- Y.\n")),
      "release: an entry without a date, or two for one tag, is refused")
check(any("has no entry" in e for e in rel.changelog_errors("v0.1.1", _CL)),
      "release: a pre-release's entry does not stand for its release (v0.1.1 needs its own)")
_cl_text = (ROOT / "CHANGELOG.md").read_text() if (ROOT / "CHANGELOG.md").is_file() else ""
_cl_heads = [m.group(1) for m in rel.ENTRY_RE.finditer(_cl_text)]
check(_cl_text.startswith("# Changelog\n") and _cl_heads
      and all(h == "Unreleased" or (rel.parse(h) and not rel.changelog_errors(h, _cl_text)) for h in _cl_heads)
      and [h for h in _cl_heads if h != "Unreleased"] == sorted((h for h in _cl_heads if h != "Unreleased"),
                                                                 key=rel.sort_key, reverse=True),
      f"CHANGELOG.md: every entry is Unreleased or a release tag, dated, not empty, newest first {_cl_heads}")
# CHANGELOG.md starts at v0.2.0: the tags of the 0.1 line, which was never
# public, are not checked against it.
for _t in sorted((t for t in subprocess.run(["git", "-C", str(ROOT), "tag", "--list", "v*"], capture_output=True,
                                            text=True).stdout.split() if rel.parse(t)
                  and rel.parse(t)[:3] >= (0, 2, 0)), key=rel.sort_key):
    check(_t in _cl_heads, f"CHANGELOG.md has an entry for the tag {_t}")
for f in sorted((ROOT / "releases").glob("*.yaml")):
    check(bool(rel.parse(f.stem)) and not rel.is_prerelease(f.stem)
          and not [e for e in rel.release_file_errors(f.stem + "-alpha.1", f.read_text()) if "must be draft" not in e],
          f"{shown(f)} is named vX.Y.Z, with release: {f.stem} and a known status")
for _env in ENVS:
    _r = env_file(_env)["all"]["vars"]["mainbus_env"]["release"]
    check(bool(rel.parse(_r)) and not rel.is_prerelease(_r),
          f"{_env}: release is a version without suffix ({_r}), as the release file is named")
# A certified release file is frozen: once vX.Y.Z is tagged, its file never
# changes. Only checks tags present in this clone (CI's checkout has none).
_tags = subprocess.run(["git", "-C", str(ROOT), "tag", "--list", "v*"], capture_output=True, text=True).stdout.split()
# The 0.1 line was never published: its files are at its tags alone.
for _t in [t for t in _tags if rel.parse(t) and not rel.is_prerelease(t) and rel.parse(t)[:2] != rel.parse("v0.1.0")[:2]]:
    _at = subprocess.run(["git", "-C", str(ROOT), "show", f"{_t}:releases/{_t}.yaml"],
                         capture_output=True, text=True).stdout
    _f = ROOT / "releases" / f"{_t}.yaml"
    check(_f.is_file() and _f.read_text() == _at, f"releases/{_t}.yaml is unchanged since tag {_t} certified it")
# <<< Versions and release tags <<<

# >>> Grafana's start without a dependency on db (platform/monitoring-metrics/README.md, "Start order") >>>
# The HelmRelease's timeout bounds Grafana's wait for db: past it, Helm's
# remediation uninstalls or rolls back the whole release. It covers db's own
# timeout, a pod's 5 minute back-off and the migrations, and stays under the
# Kustomization's, which only marks it not Ready.
def _minutes(v):
    return int(str(v or "0m").rstrip("m") or 0)
_mm_hr = next(d for d in yaml.safe_load_all((ROOT / "platform/monitoring-metrics/helmrelease.yaml").read_text())
              if d and d.get("kind") == "HelmRelease")["spec"]
_mm_ks = yaml.safe_load((ROOT / "layouts/base/monitoring-metrics.yaml").read_text())["spec"]
_db_ks = yaml.safe_load((ROOT / "layouts/base/db.yaml").read_text())["spec"]
check(_minutes(_mm_hr.get("timeout")) >= _minutes(_db_ks.get("timeout")) + 5 + 4
      and _minutes(_mm_hr.get("timeout")) < _minutes(_mm_ks.get("timeout"))
      and "db" not in [d["name"] for d in _mm_ks.get("dependsOn", [])],
      "kube-prometheus-stack's HelmRelease timeout covers db's timeout, a Grafana pod's back-off and its "
      "migrations before its remediation acts, and is under the Kustomization monitoring-metrics' timeout")
# <<< Grafana's start without a dependency on db <<<

# >>> log gates: query limits >>>
# before anyone but the operator may use
# Grafana's Explore, Loki cannot delete on request and neither Loki nor
# Prometheus can be exhausted by one query. The values are in
# platform/monitoring-logs/helmrelease.yaml (Loki), platform/monitoring-metrics/
# helmrelease.yaml (Prometheus, Grafana) and each README's "Query limits". The
# ceilings are written here: raising a limit past one is a decision, not an edit.
# Loki reads 0 as unlimited, so a zero or a missing limit fails.
def _lq_values(path):
    return next(d for d in yaml.safe_load_all((ROOT / path).read_text())
                if isinstance(d, dict) and d.get("kind") == "HelmRelease")["spec"]["values"]


def _lq_seconds(v):
    """A Go duration (Loki, Prometheus: 168h, 30s, 1m30s) or a number of seconds, in seconds; None if neither."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h|d|w|y)", v) if isinstance(v, str) else []
    if not parts or "".join(n + u for n, u in parts) != v:
        return None
    return sum(float(n) * {"ms": .001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}[u]
               for n, u in parts)


def _lq_bytes(v):
    """Loki's byte size (4GB, 512MB, base 2) or a number of bytes; None if neither."""
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    m = re.fullmatch(r"(\d+)\s*([KMGT]?)B?", v) if isinstance(v, str) else None
    return int(m.group(1)) << {"": 0, "K": 10, "M": 20, "G": 30, "T": 40}[m.group(2)] if m else None


_LQ_LOKI = _lq_values("platform/monitoring-logs/helmrelease.yaml")["loki"]
_LQ_LIMITS = _LQ_LOKI.get("limits_config") or {}


def _lq_count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


# What each Loki limit may be at most, so that a
# later doubling is a change of this table too, reviewed with it (a lower value passes, the accepted 48h alternative for
# the two query ranges included; the README's "Query limits" says why each value).
_LQ_CEIL = {
    "max_query_length": (_lq_seconds, 168 * 3600),
    "max_query_range": (_lq_seconds, 168 * 3600),
    "max_entries_limit_per_query": (_lq_count, 2000),
    "max_query_series": (_lq_count, 500),
    "max_streams_matchers_per_query": (_lq_count, 100),
    "max_chunks_per_query": (_lq_count, 50_000),
    "max_query_bytes_read": (_lq_bytes, 2 << 30),
    "max_querier_bytes_read": (_lq_bytes, 256 << 20),
    "query_timeout": (_lq_seconds, 60),
}


def _lq_loki_refusals(loki):
    """What is wrong with a Loki config's deletes and limits: each name a check refuses."""
    limits, found = loki.get("limits_config") or {}, []
    if limits.get("deletion_mode") != "disabled" or "allow_deletes" in limits \
            or "allow_deletes" in (loki.get("compactor") or {}):
        found.append("deletion_mode")
    if (loki.get("compactor") or {}).get("retention_enabled") is not True \
            or limits.get("retention_period") != "${loki_retention}":
        found.append("retention")
    for k, (conv, ceil) in _LQ_CEIL.items():
        v = conv(limits.get(k))
        if v is None or not 0 < v <= ceil:
            found.append(k)
    conc = _lq_count((loki.get("querier") or {}).get("max_concurrent"))
    if conc is None or not 0 < conc <= 16:
        found.append("max_concurrent")
    return found


# One message per question, so that a removed limit does not point the reader at the delete API.
_lq_refused = _lq_loki_refusals(_LQ_LOKI)
check("deletion_mode" not in _lq_refused,
      "Loki's delete API is off (limits_config.deletion_mode disabled, no allow_deletes; filter-only and"
      " filter-and-delete let whoever reaches :3100 delete logs)")
check("retention" not in _lq_refused,
      "Loki's retention stays on (compactor.retention_enabled, limits_config.retention_period)")
check(not [k for k in _lq_refused if k not in ("deletion_mode", "retention")],
      f"every Loki query limit is set, not zero (0 is unlimited) and within its ceiling (refused: "
      f"{[k for k in _lq_refused if k not in ('deletion_mode', 'retention')]})")
for _k, (_conv, _ceil) in _LQ_CEIL.items():
    check(_conv(_LQ_LIMITS.get(_k)) is not None and 0 < _conv(_LQ_LIMITS.get(_k)) <= _ceil,
          f"Loki limits_config.{_k} is set, not zero and at most {_ceil} ({_LQ_LIMITS.get(_k)!r})")
check(_lq_count((_LQ_LOKI.get("querier") or {}).get("max_concurrent")) in range(1, 17),
      f"Loki querier.max_concurrent is set, from 1 to 16 ({(_LQ_LOKI.get('querier') or {}).get('max_concurrent')!r})")


# The check refuses what it must: each mutation of the real values is named.
def _lq_mutated(path, value="<gone>"):
    m = copy.deepcopy(_LQ_LOKI)
    node = m
    for part in path[:-1]:
        node = node.setdefault(part, {})
    if value == "<gone>":
        node.pop(path[-1], None)
    else:
        node[path[-1]] = value
    return _lq_loki_refusals(m)


_lq_mut = {
    "deletion_mode filter-only": _lq_mutated(["limits_config", "deletion_mode"], "filter-only") == ["deletion_mode"],
    "deletion_mode filter-and-delete": _lq_mutated(["limits_config", "deletion_mode"], "filter-and-delete") == ["deletion_mode"],
    "deletion_mode absent": _lq_mutated(["limits_config", "deletion_mode"]) == ["deletion_mode"],
    "allow_deletes": _lq_mutated(["compactor", "allow_deletes"], True) == ["deletion_mode"],
    "retention_enabled false": _lq_mutated(["compactor", "retention_enabled"], False) == ["retention"],
    "a limit removed": all(_lq_mutated(["limits_config", k]) == [k] for k in _LQ_CEIL),
    "a limit zeroed": all(_lq_mutated(["limits_config", k], 0) == [k] for k in _LQ_CEIL),
    "a limit '0' or 0s": _lq_mutated(["limits_config", "query_timeout"], "0s") == ["query_timeout"]
    and _lq_mutated(["limits_config", "max_query_bytes_read"], "0") == ["max_query_bytes_read"],
    "a limit above its ceiling": _lq_mutated(["limits_config", "max_query_length"], "169h") == ["max_query_length"]
    and _lq_mutated(["limits_config", "max_entries_limit_per_query"], 2001) == ["max_entries_limit_per_query"]
    and _lq_mutated(["limits_config", "max_querier_bytes_read"], "5GB") == ["max_querier_bytes_read"]
    and _lq_mutated(["limits_config", "query_timeout"], "61s") == ["query_timeout"],
    "a doubled limit": all(_lq_mutated(["limits_config", k], v) == [k] for k, v in
                           [("max_query_series", 1000), ("max_chunks_per_query", 100_000), ("max_query_bytes_read", "4GB"),
                            ("max_streams_matchers_per_query", 200), ("query_timeout", "120s")]),
    "the accepted 48h alternative": _lq_mutated(["limits_config", "max_query_length"], "48h") == []
    and _lq_mutated(["limits_config", "max_query_range"], "48h") == [],
    "max_concurrent removed or 0": _lq_mutated(["querier", "max_concurrent"]) == ["max_concurrent"]
    and _lq_mutated(["querier", "max_concurrent"], 0) == ["max_concurrent"],
}
check(all(_lq_mut.values()), f"the Loki limits check refuses a removed, zeroed or raised limit and any delete mode"
      f" but disabled, and accepts the 48h alternative ({sorted(k for k, v in _lq_mut.items() if not v) or 'all'})")
check(_lq_seconds("1m30s") == 90 and _lq_seconds("168h") == 604800 and _lq_seconds("abc") is None
      and _lq_seconds("30") is None and _lq_bytes("4GB") == 4 << 30 and _lq_bytes("2gb") is None,
      "the duration and byte size readers of these checks agree with Loki's")

_LQ_MM = _lq_values("platform/monitoring-metrics/helmrelease.yaml")
_lq_pq = ((_LQ_MM.get("prometheus") or {}).get("prometheusSpec") or {}).get("query") or {}
# The approved values, as the Loki ceilings above: a doubling (40 million samples, 60 s) is refused too.
_LQ_PROM_CEIL = {"timeout": (_lq_seconds, 30), "maxSamples": (_lq_count, 20_000_000), "maxConcurrency": (_lq_count, 20)}


def _lq_prom_refusals(query):
    return [k for k, (conv, ceil) in _LQ_PROM_CEIL.items() if conv(query.get(k)) is None or not 0 < conv(query.get(k)) <= ceil]


check(_lq_prom_refusals(_lq_pq) == [],
      "Prometheus prometheusSpec.query has a timeout of at most 30s, maxSamples above 0 and at most 20000000 (40% of "
      f"the default 50 million) and maxConcurrency of at most 20 (refused: {_lq_prom_refusals(_lq_pq)}; {_lq_pq})")
check(_lq_prom_refusals({**_lq_pq, "maxSamples": 40_000_000}) == ["maxSamples"]
      and _lq_prom_refusals({**_lq_pq, "maxSamples": 50_000_000}) == ["maxSamples"]
      and _lq_prom_refusals({**_lq_pq, "maxSamples": 0}) == ["maxSamples"]
      and _lq_prom_refusals({k: v for k, v in _lq_pq.items() if k != "maxSamples"}) == ["maxSamples"]
      and _lq_prom_refusals({**_lq_pq, "timeout": "60s"}) == ["timeout"]
      and _lq_prom_refusals({**_lq_pq, "maxConcurrency": 40}) == ["maxConcurrency"]
      and _lq_prom_refusals({**_lq_pq, "maxSamples": 10_000_000, "timeout": "20s"}) == [],
      "the Prometheus query ceilings refuse a doubled maxSamples (40 million), the default 50 million, a zero or a "
      "missing one, a doubled timeout and maxConcurrency, and accept a lower value")
_LQ_GRAFANA = _LQ_MM.get("grafana") or {}
_lq_dp = (_LQ_GRAFANA.get("grafana.ini") or {}).get("dataproxy") or {}
# A number in the values reaches grafana.ini through Helm as a float, and the
# chart prints 16777216 as 1.6777216e+07, which Grafana does not read as a
# number (it would stay unlimited): the limit is a string of decimal figures.
check(isinstance(_lq_dp.get("response_limit"), str) and re.fullmatch(r"[1-9][0-9]*", _lq_dp["response_limit"])
      and isinstance(_lq_dp.get("timeout"), int) and 0 < _lq_dp["timeout"] <= 60,
      "Grafana's [dataproxy] has a response_limit above 0, written as a string of figures (Helm prints a number"
      f" of this size as 1.6777216e+07), and a timeout of at most 60 seconds ({_lq_dp})")
_lq_ds = (_LQ_GRAFANA.get("sidecar") or {}).get("datasources") or {}
_lq_prom_q = _lq_seconds((_lq_ds.get("extraJsonData") or {}).get("queryTimeout"))
check(isinstance(_lq_ds.get("timeout"), int) and 0 < _lq_ds["timeout"] <= 60
      and _lq_prom_q is not None and 0 < _lq_prom_q <= 60,
      "Grafana's Prometheus data source has a timeout and a queryTimeout of at most 60 seconds"
      f" (sidecar.datasources: timeout {_lq_ds.get('timeout')!r}, extraJsonData {_lq_ds.get('extraJsonData')!r})")
_lq_loki_ds = [d for d in _LQ_GRAFANA.get("additionalDataSources") or [] if d.get("type") == "loki"]
_lq_maxlines = ((_lq_loki_ds or [{}])[0].get("jsonData") or {}).get("maxLines")
check(len(_lq_loki_ds) == 1 and isinstance(_lq_maxlines, int)
      and 0 < _lq_maxlines <= (_LQ_LIMITS.get("max_entries_limit_per_query") or 0)
      and isinstance(_lq_loki_ds[0]["jsonData"].get("timeout"), int) and 0 < _lq_loki_ds[0]["jsonData"]["timeout"] <= 60,
      f"Grafana's Loki data source has a maxLines ({_lq_maxlines!r}) within Loki's max_entries_limit_per_query"
      f" ({_LQ_LIMITS.get('max_entries_limit_per_query')!r}) and a timeout of at most 60 seconds")
# Explore for Viewers (users.viewers_can_edit) is opened by stage 1B, after these
# limits: its check is in "groups 1B: grafana-network" below.
# The dashboards stay within the limits they are shown under: no Loki target
# asks for more lines than Loki returns (Grafana's own default is 1000), and no
# dashboard opens on a longer range than a query may span.
_lq_max_len = _lq_seconds(_LQ_LIMITS.get("max_query_length")) or 0
_lq_ds_files = sorted((ROOT / "platform/monitoring-metrics/dashboards").glob("*.json"))
check(len(_lq_ds_files) >= 20, f"platform/monitoring-metrics/dashboards has the dashboards ({len(_lq_ds_files)})")


def _lq_loki_targets(panels):
    for p in panels or []:
        for t in p.get("targets") or []:
            if "loki" in json.dumps(t.get("datasource") or p.get("datasource") or {}).lower():
                yield t
        yield from _lq_loki_targets(p.get("panels"))


for _f in _lq_ds_files:
    _d = json.loads(_f.read_text())
    _over = [t.get("refId") for t in _lq_loki_targets(_d.get("panels"))
             if (t.get("maxLines") or 1000) > (_LQ_LIMITS.get("max_entries_limit_per_query") or 0)]
    _from = (_d.get("time") or {}).get("from", "")
    _span = _lq_seconds(_from[len("now-"):]) if _from.startswith("now-") else None
    check(not _over and _span is not None and _span <= _lq_max_len,
          f"{shown(_f)}: no Loki target asks for more lines than max_entries_limit_per_query ({_over or 'ok'}) and"
          f" the default range ({_from!r}) is within max_query_length")
# <<< log gates: query limits <<<

# >>> Waiting for the database (platform/db/README.md, "Start order") >>>
# Every component with a Database on the platform database waits, before it starts, until
# platform-rw.mainbus-db.svc:5432 accepts a TCP connection: the Service has
# endpoints only once the primary is ready. Without it, after `mainbus start`
# authentik exited and restarted 4 times while Longhorn and CloudNativePG
# came up. The wait runs in the component's own image (no other image to pin,
# no RBAC) with bash's /dev/tcp, which all three images have.
DB_WAIT = "/dev/tcp/platform-rw.mainbus-db.svc/5432"
db_owners = sorted(d["spec"]["owner"] for f in sorted((ROOT / "platform/db").glob("db-*.yaml"))
                   for d in yaml.safe_load_all(f.read_text()) if d and d.get("kind") == "Database")


def waits_for_db(c, image):
    """An init container that runs `image` and loops on the TCP connect, with
    small requests and a memory limit."""
    script = " ".join(c.get("command", []) + c.get("args", []))
    res = c.get("resources", {})
    return (c.get("image") == image and DB_WAIT in script and "until " in script
            and set(res.get("requests", {})) == {"cpu", "memory"} and "memory" in res.get("limits", {}))


db_waits = {}
# authentik: the chart's server.initContainers and worker.initContainers
# (rendered through tpl), in the image the chart gives server and worker.
ak_image = "{{ .Values.global.image.repository }}:{{ .Values.global.image.tag }}@{{ .Values.global.image.digest }}"
# It also waits for its Pooler (the host of every ORM query), so a new pod
# of a rolling update does not crash-loop while PgBouncer is not ready.
AK_POOLER_WAIT = "/dev/tcp/platform-pooler-authentik.mainbus-db.svc/5432"
db_waits["authentik"] = all(
    [c["name"] for c in ak_hr[part].get("initContainers", [])] == ["wait-for-database"]
    and waits_for_db(ak_hr[part]["initContainers"][0], ak_image)
    and AK_POOLER_WAIT in " ".join(ak_hr[part]["initContainers"][0].get("command", []))
    for part in ("server", "worker"))
# Forgejo: chart 17.3.1 has no extra init containers; initPreScript runs at
# the start of its first init container, init-directories, in Forgejo's
# image, before configure-gitea runs `gitea migrate`.
fj_pre = fj_hr.get("initPreScript", "")
db_waits["forgejo"] = DB_WAIT in fj_pre and "until " in fj_pre
# Vaultwarden: a plain Deployment; the DSN (Secret vaultwarden-config) names
# platform-rw.mainbus-db.svc:5432, which the generated secret's template shows.
vw_ps = vw_dep["spec"]["template"]["spec"]
db_waits["vaultwarden"] = ([c["name"] for c in vw_ps.get("initContainers", [])] == ["wait-for-database"]
                           and waits_for_db(vw_ps["initContainers"][0], vw_ps["containers"][0]["image"]))
# wg-portal: a plain Deployment; the DSN (Secret wg-portal-config) names the
# same host and port (checked in the VPN section).
_wgp_dep = next((d for f in sorted((ROOT / "platform/wg-portal").glob("*.yaml"))
                 for d in yaml.safe_load_all(f.read_text()) if d and d.get("kind") == "Deployment"), None)
if _wgp_dep:
    _wgp_ps = _wgp_dep["spec"]["template"]["spec"]
    _wgp_waits = [c for c in _wgp_ps.get("initContainers", []) if c["name"] == "wait-for-database"]
    db_waits["wgportal"] = (len(_wgp_waits) == 1
                            and waits_for_db(_wgp_waits[0], _wgp_ps["containers"][0]["image"]))
# Grafana: its image is distroless (no shell), so the wait runs in the
# chart's sidecar image, which the pod pulls anyway, through tpl as the
# customer dashboards' sidecar: Python's socket instead of /dev/tcp.
_gf_vals = next(d for d in yaml.safe_load_all(
    (ROOT / "platform/monitoring-metrics/helmrelease.yaml").read_text())
    if d and d.get("kind") == "HelmRelease")["spec"]["values"]["grafana"]
# Grafana's image is the release file's, not the chart's: the distroless
# variant, by digest (platform/monitoring-metrics/README.md, "Grafana's version").
_gf_img = _gf_vals.get("image") or {}
_gf_rel = (release.get("monitoring") or {}).get("grafana") or {}
check(_gf_rel.get("image") == f"{_gf_img.get('registry')}/{_gf_img.get('repository')}:{_gf_img.get('tag')}"
                              f"@sha256:{_gf_img.get('sha')}"
      and _gf_img.get("tag") == f"{_gf_rel.get('version')}-distroless",
      f"Grafana runs the release file's image, distroless and by digest (monitoring.grafana.image, {_gf_img})")
_gf_init = _gf_vals.get("extraInitContainers") or []
_gf_wait = " ".join(_gf_init[0].get("command", [])) if _gf_init else ""
_gf_res = (_gf_init[0].get("resources") or {}) if _gf_init else {}
db_waits["grafana"] = ([c.get("name") for c in _gf_init] == ["wait-for-database"]
                       and _gf_init[0].get("image", "").startswith(
                           "{{ .Values.sidecar.image.registry }}/{{ .Values.sidecar.image.repository }}:"
                           "{{ .Values.sidecar.image.tag }}")
                       and 'create_connection(("platform-rw.mainbus-db.svc", 5432)' in _gf_wait
                       and "while True" in _gf_wait
                       and set(_gf_res.get("requests", {})) == {"cpu", "memory"} and "memory" in _gf_res.get("limits", {}))
check(sorted(db_waits) == db_owners,f"every owner of a platform database has a wait for the database ({db_owners})")
for name, ok in sorted(db_waits.items()):
    check(ok, f"{name} waits for {DB_WAIT.removeprefix('/dev/tcp/').replace('/', ':')} before it starts, "
              "in its own image")
for env_dir in ENV_DIRS:
    urls = [s.get("template", "") for e in generated_secrets(env_dir.name)
            if (e["namespace"], e["name"]) == ("mainbus-vaultwarden", "vaultwarden-config")
            for k, s in e.get("data", {}).items() if k == "database-url"]
    check(len(urls) == 1 and "@platform-rw.mainbus-db.svc:5432/" in urls[0],
          f"{env_dir.name}: Vaultwarden's database URL is the host and port it waits for")
# authentik waits for the primary, which its direct connections reach; the
# rest goes through its Pooler (below, "Connection budget").
check(_gf_vals["grafana.ini"].get("database", {}).get("host") == "platform-rw.mainbus-db.svc:5432",
      "Grafana connects to the host and port it waits for")
check(ak_hr["authentik"]["postgresql"].get("direct", {}).get("host") == "platform-rw.mainbus-db.svc"
      and ak_hr["authentik"]["postgresql"].get("direct", {}).get("port") == 5432
      and fj_hr["gitea"]["config"]["database"]["HOST"] == "platform-rw.mainbus-db.svc:5432",
      "authentik's direct connections and Forgejo connect to the host and port they wait for")
# <<< Waiting for the database <<<

# >>> Connection budget (platform/db/README.md, "Connection budget") >>>
# In a load test authentik alone took 86 of the platform database's 100
# connections under a sign-in load and locked Forgejo, the metrics exporter
# and replication out. Every client of the platform database now has a
# bounded pool, every role a connectionLimit at least that pool, and the
# limits, CloudNativePG's own connections and the superuser reserve fit in
# max_connections with headroom.
_dbc_spec = yaml.safe_load((ROOT / "platform/db/cluster.yaml").read_text())["spec"]
_dbc_params = _dbc_spec["postgresql"]["parameters"]
DB_MAX_CONNECTIONS = int(_dbc_params.get("max_connections", 100))
DB_SUPERUSER_RESERVED = int(_dbc_params.get("superuser_reserved_connections", 3))
# CloudNativePG's own, not limitable by a role of ours: streaming_replica
# (two replicas, one more while a replica joins; an overcount since
# PostgreSQL 12, walsenders take no max_connections slot, kept as margin),
# the auth_query pool of each Pooler instance (below), and postgres for the
# instance manager, the metrics exporter and a base backup, which beyond the
# reserve take ordinary slots.
DB_INTERNAL = {"streaming_replica": 3, "postgres": 5}
# Free slots that no limit claims, for a hand-run psql or a surprise.
DB_HEADROOM = 5
_role_limit = {r["name"]: r.get("connectionLimit", -1) for r in _dbc_spec["managed"]["roles"]
               if r.get("ensure", "present") == "present" and r.get("login")}
check(sorted(_role_limit) == db_owners,
      f"every login role of the platform database owns a Database, and every owner is a login role ({db_owners})")
check(all(isinstance(n, int) and n > 0 for n in _role_limit.values()),
      f"every login role of the platform database has a connectionLimit ({_role_limit})")
# Every CloudNativePG Pooler in platform/ is in the budget; today there is
# one, authentik's.
_poolers = [d for f in sorted((ROOT / "platform").rglob("*.yaml"))
            for d in yaml.load_all(f.read_text(), Loader=TaggedLoader)
            if d and d.get("kind") == "Pooler" and d.get("apiVersion", "").startswith("postgresql.cnpg.io/")]
check(len(_poolers) == 1 and _poolers[0]["metadata"]["name"] == "platform-pooler-authentik",
      f"the one CloudNativePG Pooler is authentik's ({[d['metadata']['name'] for d in _poolers]}); "
      "another one needs its rows in the connection budget")
_ak_pooler = _poolers[0] if _poolers else {"metadata": {"name": ""}, "spec": {"pgbouncer": {}}}
_pgb = _ak_pooler["spec"]["pgbouncer"]
_pgb_par = _pgb.get("parameters", {})
_pgb_instances = _ak_pooler["spec"].get("instances", 1)
# A Pooler instance opens at most max_db_connections to each database, the
# reserve pool included: so it must be set, and the pools fit under it.
_pgb_server = int(_pgb_par.get("max_db_connections", 0))
_pgb_pool = int(_pgb_par.get("default_pool_size", 20))
check(_pgb.get("poolMode") == "transaction" and _ak_pooler["spec"].get("type") == "rw" and _pgb_server > 0
      and _pgb_pool + int(_pgb_par.get("reserve_pool_size", 0)) <= _pgb_server
      and _pgb.get("pg_hba", [None])[0] == "hostssl authentik authentik 0.0.0.0/0 scram-sha-256"
      and "host all all 0.0.0.0/0 reject" in _pgb.get("pg_hba", []),
      "authentik's Pooler is PgBouncer in transaction mode on the primary, its server connections capped by "
      "max_db_connections, and it lets only authentik in, to its own database")
# auth_query (CloudNativePG's template: auth_user cnpg_pooler_pgbouncer,
# auth_dbname) runs through an ordinary PgBouncer pool for that database
# and user: up to min(default_pool_size, max_db_connections) per instance.
DB_INTERNAL["cnpg_pooler_pgbouncer"] = _pgb_instances * min(_pgb_pool, _pgb_server)
# No surge pod in the Pooler's rolling update: a third PgBouncer would add
# its server connections and its auth pool beyond the budget.
_pgb_roll = _ak_pooler["spec"].get("deploymentStrategy", {})
check(_pgb_roll.get("type") == "RollingUpdate" and _pgb_roll.get("rollingUpdate", {}).get("maxSurge") == 0
      and _pgb_roll["rollingUpdate"].get("maxUnavailable") == 1 and _pgb_instances >= 2,
      "authentik's Pooler rolls one pod at a time with no surge (maxSurge 0, maxUnavailable 1, 2 or more instances)")
_pgb_ctr = [c for c in _ak_pooler["spec"].get("template", {}).get("spec", {}).get("containers", [])
            if c.get("name") == "pgbouncer"]
check(len(_pgb_ctr) == 1 and {"cpu", "memory"} <= set(_pgb_ctr[0].get("resources", {}).get("requests", {}))
      and "memory" in _pgb_ctr[0]["resources"].get("limits", {}),
      "authentik's Pooler requests CPU and memory for PgBouncer, with a memory limit")
_ak_pg = ak_hr["authentik"]["postgresql"]
check(_ak_pg.get("host") == f"{_ak_pooler['metadata']['name']}.mainbus-db.svc" and _ak_pg.get("port") == 5432
      and _ak_pg.get("use_pgbouncer") is True,
      "authentik connects through its Pooler, with use_pgbouncer (no server-side cursors behind transaction pooling)")
# Under ASGI every request runs on a new thread (asgiref's per-request
# executor), so use_pgbouncer's persistent connections (CONN_MAX_AGE None)
# would linger unused until the thread is collected: 0 closes them at the
# request's end. Health checks for the worker's long-lived threads.
check(_ak_pg.get("conn_max_age") == 0 and _ak_pg.get("conn_health_checks") is True,
      "authentik closes its pooled connections at each request's end (conn_max_age 0) and checks reused ones")
# authentik's direct connections (postgresql.direct), from authentik 2026.8.4's
# code (platform/db/README.md, "authentik's bound"):
# - per web worker process (web.workers per server pod): the channel layer's
#   AsyncConnectionPool, max_size 4 (hard-coded,
#   django_channels_postgres/layer.py), and its receiver's LISTEN;
# - per worker process (worker.processes per worker pod): the broker
#   consumer's LISTEN and lock connections, its own thread's alias (the
#   scheduler's advisory lock), and one per worker thread (worker.threads:
#   advisory locks, group_send_blocking);
# - a rolling update with the chart's default strategy (25%, on 2 replicas
#   maxSurge 1, maxUnavailable 0) runs one extra server and one extra worker
#   pod at once, each also holding the start-up migration lock;
# - request threads that write to the channel layer (group_send_blocking on
#   a sign-out, authentik/providers/rac/signals.py): one per such request in
#   flight, which nothing upstream bounds. An allowance; the role's limit is
#   their only bound.
AK_CHANNEL_POOL, AK_CHANNEL_LISTEN, AK_CONSUMER, AK_MIGRATION_LOCK, AK_REQUEST_ALLOWANCE = 4, 1, 3, 1, 10
_ak_cfg = ak_hr["authentik"]
# web.workers is each environment's (environment.yml authentik.web_workers,
# https://docs.hardstaq.com/mainbus/environments.html#the-authentik-section),
# through the Flux variable authentik_web_workers; authentik's default 2
# when absent (mainbus_authentik_web_workers_default). The arithmetic below
# is the default's, which the README states; every environment's own value
# is judged after it.
AK_WEB_WORKERS_DEFAULT = GROUP_VARS_ALL.get("mainbus_authentik_web_workers_default")
AK_WEB_WORKERS_MAX = GROUP_VARS_ALL.get("mainbus_authentik_web_workers_max")
check(_ak_cfg.get("web", {}).get("workers") == "${authentik_web_workers}" and AK_WEB_WORKERS_DEFAULT == 2,
      "authentik's web workers are the environment's (${authentik_web_workers}), authentik's default 2 when absent")
_ak_web_workers = AK_WEB_WORKERS_DEFAULT if isinstance(AK_WEB_WORKERS_DEFAULT, int) else 2
_ak_wk_procs = int(_ak_cfg.get("worker", {}).get("processes", 1))
_ak_wk_threads = int(_ak_cfg.get("worker", {}).get("threads", 2))
AK_SERVER_POD = _ak_web_workers * (AK_CHANNEL_POOL + AK_CHANNEL_LISTEN)
AK_WORKER_POD = _ak_wk_procs * (AK_CONSUMER + _ak_wk_threads)


def _surge(part):
    """Extra pods of a rolling update: the chart's deploymentStrategy, or
    Kubernetes' default 25% rounded up."""
    roll = (ak_hr[part].get("deploymentStrategy") or {}).get("rollingUpdate", {})
    surge = roll.get("maxSurge", "25%")
    reps = ak_hr[part]["replicas"]
    return -(-reps * int(surge[:-1]) // 100) if isinstance(surge, str) else int(surge)


AK_DIRECT = AK_SERVER_POD * ak_hr["server"]["replicas"] + AK_WORKER_POD * ak_hr["worker"]["replicas"]
AK_SURGE = (_surge("server") * (AK_SERVER_POD + AK_MIGRATION_LOCK)
            + _surge("worker") * (AK_WORKER_POD + AK_MIGRATION_LOCK))
AK_POOLED = _pgb_instances * _pgb_server
AK_NEED = AK_POOLED + AK_DIRECT + AK_SURGE + AK_REQUEST_ALLOWANCE
_fj_db = fj_hr["gitea"]["config"]["database"]
# Grafana 13.2.4 opens one pool for its main store and, with [database]
# type set, another for unified storage from the same section
# (pkg/storage/unified/sql/db/dbimpl/dbimpl.go): each bounded by
# max_open_conn, which must be set (0 is unbounded).
GF_POOLS, GF_CLI = 2, 2
_gf_db = _gf_vals["grafana.ini"].get("database", {})
GF_MAX_OPEN = int(_gf_db.get("max_open_conn", 0))
_gf_roll = (_gf_vals.get("deploymentStrategy") or {}).get("rollingUpdate", {})
_gf_surge = _gf_roll.get("maxSurge", "25%")
GF_PODS = _gf_vals.get("replicas", 1) + (-(-_gf_vals.get("replicas", 1) * int(_gf_surge[:-1]) // 100)
                                         if isinstance(_gf_surge, str) else int(_gf_surge))
check(_gf_db.get("type") == "postgres" and _gf_db.get("name") == "grafana" and _gf_db.get("user") == "grafana"
      and GF_MAX_OPEN > 0 and _gf_roll.get("maxSurge") == 0 and _gf_roll.get("maxUnavailable") == 1,
      "Grafana uses its own database and role on the platform database, a bounded pool, and rolls one pod at a "
      "time with no surge pod")
_vw_max = int(vw_env.get("DATABASE_MAX_CONNS", {}).get("value", 0))
_pools = {
    # role: (the client's own bound, what the role's limit must cover)
    "authentik": (AK_POOLED + AK_DIRECT + AK_SURGE, AK_NEED),
    "forgejo": (int(_fj_db.get("MAX_OPEN_CONNS", 0)), int(_fj_db.get("MAX_OPEN_CONNS", 0)) + 2),
    "vaultwarden": (_vw_max, _vw_max + 1),
    # wg-portal 2.4.0 has no pool setting for PostgreSQL: its role's limit
    # is its bound, and must leave room for the 2 it uses, plus one.
    "wgportal": (_role_limit.get("wgportal", 0), 3),
    # Grafana (platform/db/README.md, "Grafana's bound"): two pools per pod
    # (the main store and unified storage, each max_open_conn), its pods
    # plus a rollout's surge, and 2 for a hand-run grafana cli.
    "grafana": (GF_POOLS * GF_MAX_OPEN * GF_PODS, GF_POOLS * GF_MAX_OPEN * GF_PODS + GF_CLI),
}
for _r, (_bound, _need) in sorted(_pools.items()):
    check(_bound > 0 and _role_limit.get(_r, 0) >= _need,
          f"{_r}: a bounded pool ({_bound}) under its role's connectionLimit ({_role_limit.get(_r)}, at least {_need})")
# The README states authentik's arithmetic; it must be this one.
_ak_terms = {"pooled": AK_POOLED, "server pod": AK_SERVER_POD, "worker pod": AK_WORKER_POD,
             "direct": AK_DIRECT, "surge": AK_SURGE, "requests": AK_REQUEST_ALLOWANCE, "need": AK_NEED}
_budget = sum(n for n in _role_limit.values() if n > 0) + sum(DB_INTERNAL.values()) + DB_SUPERUSER_RESERVED
check(_budget + DB_HEADROOM <= DB_MAX_CONNECTIONS,
      f"the platform database's connection budget fits: roles {_role_limit}, CloudNativePG {DB_INTERNAL}, superuser "
      f"reserve {DB_SUPERUSER_RESERVED}, total {_budget}, plus {DB_HEADROOM} free, within max_connections "
      f"{DB_MAX_CONNECTIONS}")
check(_dbc_params.get("idle_in_transaction_session_timeout") == "60s",
      "the platform database ends sessions idle in a transaction for a minute (they would pin a pooled connection)")
# The README's budget table is the same numbers, every row.
_db_readme = (ROOT / "platform/db/README.md").read_text()
_rows = dict(re.findall(r"(?m)^\| `?([a-z_ ()]+?)`? \| (\d+) \|", _db_readme))
_want = {**{r: n for r, n in _role_limit.items()}, **DB_INTERNAL,
         "superuser_reserved_connections": DB_SUPERUSER_RESERVED,
         "(free)": DB_MAX_CONNECTIONS - _budget, "max_connections": DB_MAX_CONNECTIONS}
check(all(_rows.get(r) == str(n) for r, n in _want.items()),
      f"platform/db/README.md's connection budget table matches cluster.yaml and the Pooler ({_rows}, want {_want})")
_gf_rows = dict(re.findall(r"(?m)^\| Grafana ([a-z ]+) \| (\d+) \|", _db_readme))
_gf_terms = {"pools per pod": GF_POOLS, "connections per pool": GF_MAX_OPEN, "pods": GF_PODS, "cli": GF_CLI,
             "need": GF_POOLS * GF_MAX_OPEN * GF_PODS + GF_CLI}
check(_gf_rows == {k: str(v) for k, v in _gf_terms.items()},
      f"platform/db/README.md's Grafana bound table matches the arithmetic ({_gf_rows}, want {_gf_terms})")
_ak_rows = dict(re.findall(r"(?m)^\| authentik ([a-z ]+) \| (\d+) \|", _db_readme))
check(all(_ak_rows.get(k) == str(v) for k, v in _ak_terms.items()),
      f"platform/db/README.md's authentik bound table matches the arithmetic ({_ak_rows}, want {_ak_terms})")


def ak_need(web_workers):
    """authentik's need with web_workers per server pod, the rest as above:
    each web worker adds a channel layer pool and its LISTEN to every server
    pod, the rolling update's extra one included."""
    per_worker = AK_CHANNEL_POOL + AK_CHANNEL_LISTEN
    return AK_NEED + (web_workers - _ak_web_workers) * per_worker * (ak_hr["server"]["replicas"] + _surge("server"))


# The most web workers that fit: under the role's connectionLimit (which
# PostgreSQL enforces), and, with that limit raised to the need, within
# max_connections with the headroom. group_vars' mainbus_authentik_web_workers_max,
# which the preflight enforces, is the first; the README states both.
_ak_limit = _role_limit.get("authentik", 0)
AK_FIT_LIMIT = max((w for w in range(1, 33) if ak_need(w) <= _ak_limit), default=0)
AK_FIT_MAX_CONN = max((w for w in range(1, 33)
                       if _budget - _ak_limit + max(_ak_limit, ak_need(w)) + DB_HEADROOM <= DB_MAX_CONNECTIONS),
                      default=0)
check(AK_WEB_WORKERS_MAX == AK_FIT_LIMIT >= 1,
      f"mainbus_authentik_web_workers_max ({AK_WEB_WORKERS_MAX}) is the most web workers authentik's "
      f"connectionLimit {_ak_limit} holds ({AK_FIT_LIMIT})")
_ak_fit_text = re.sub(r"\s+", " ", _db_readme)
check(f"at most {AK_FIT_LIMIT} web workers under the role's limit" in _ak_fit_text
      and f"at most {AK_FIT_MAX_CONN} within `max_connections` {DB_MAX_CONNECTIONS}" in _ak_fit_text,
      f"platform/db/README.md says how many web workers fit ({AK_FIT_LIMIT} under the role's limit, "
      f"{AK_FIT_MAX_CONN} within max_connections)")
for env in ENVS:
    _ak_env = env_file(env)["all"]["vars"]["mainbus_env"].get("authentik")
    _w = (_ak_env or {}).get("web_workers", AK_WEB_WORKERS_DEFAULT) if isinstance(_ak_env, dict) or _ak_env is None \
        else None
    _w_ok = isinstance(_w, int) and not isinstance(_w, bool) and _w >= 1
    check((_ak_env is None or isinstance(_ak_env, dict) and set(_ak_env) == {"web_workers"}) and _w_ok,
          f"{env}: authentik is absent or has only web_workers, a whole number of at least 1 ({_ak_env})")
    check(_w_ok and ak_need(_w) <= _ak_limit
          and _budget - _ak_limit + max(_ak_limit, ak_need(_w)) + DB_HEADROOM <= DB_MAX_CONNECTIONS,
          f"{env}: authentik's {_w} web workers fit the connection budget: a need of "
          f"{ak_need(_w) if _w_ok else '?'} under the role's connectionLimit {_ak_limit}, within max_connections "
          f"{DB_MAX_CONNECTIONS} with {DB_HEADROOM} free (at most {AK_FIT_LIMIT})")
# <<< Connection budget <<<

# >>> Stop and start (https://docs.hardstaq.com/mainbus/local-environment.html#stop-and-start) >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# `stop` hibernates the platform database before the VMs power off, so PostgreSQL shuts
# down cleanly instead of running crash recovery at the next boot; `start`
# wakes it once the VMs are up and finishes only when the cluster is healthy.
def power_plays(name):
    """Each play of a playbook as (index, what it does with env_power)."""
    out = []
    for i, play in enumerate(yaml.safe_load((ROOT / "ansible/playbooks" / name).read_text())):
        for r in play.get("roles", []):
            if isinstance(r, dict) and r.get("role") == "env_power":
                out.append((i, "state:" + str((r.get("vars") or {}).get("env_power_state"))))
        for t in play.get("tasks", []):
            inc = t.get("ansible.builtin.include_role") or t.get("ansible.builtin.import_role") or {}
            if inc.get("name") == "env_power":
                out.append((i, "tasks:" + str(inc.get("tasks_from"))))
    return out


stop_plays, start_plays = power_plays("stop.yml"), power_plays("start.yml")
check([w for _, w in stop_plays] == ["tasks:stop_needed", "tasks:hibernate", "tasks:quiesce", "state:shutdown"]
      and stop_plays[0][0] == stop_plays[1][0] == stop_plays[2][0] < stop_plays[3][0],
      "stop.yml reads whether any VM runs, hibernates the platform database and stops what uses Longhorn "
      "volumes, in that order, in a play before the one that shuts the VMs down")
check([w for _, w in start_plays] == ["state:running", "tasks:wake"] and start_plays[0][0] < start_plays[1][0],
      "start.yml wakes the platform database and waits for health in a play after the one that boots the VMs")
# A code push that adds a Flux variable left the ConfigMap without it, and
# `start` waited 1200 s on Kustomizations that cannot substitute it: start.yml,
# and only start, has wake.yml add the keys the
# ConfigMap lacks (the flux role's tasks/missing.yml) before that wait; a
# drill's health check, which changes nothing, does not.
_start_wake = [t for p in yaml.safe_load((ROOT / "ansible/playbooks/start.yml").read_text())
               for t in p.get("tasks", []) if (t.get("ansible.builtin.include_role") or {}).get("name") == "env_power"]
_drill_wake = [t for t in yaml.safe_load((ROOT / "ansible/roles/release_drill/tasks/health.yml").read_text())
               if (t.get("ansible.builtin.include_role") or {}).get("tasks_from") == "wake"]
_wake = yaml.safe_load((ROOT / "ansible/roles/env_power/tasks/wake.yml").read_text())
_missing_at = [i for i, t in enumerate(_wake) if (t.get("ansible.builtin.include_role") or {})
               == {"name": "flux", "tasks_from": "missing"}]
_wait_at = [i for i, t in enumerate(_wake) if "block" in t and "start-state.sh" in str(t["block"])]
check(len(_start_wake) == 1 and (_start_wake[0].get("vars") or {}).get("env_power_flux_missing") is True
      and _drill_wake and all("env_power_flux_missing" not in (t.get("vars") or {}) for t in _drill_wake)
      and len(_missing_at) == 1 and len(_wait_at) == 1 and _missing_at[0] < _wait_at[0]
      and _wake[_missing_at[0]].get("when") == "env_power_flux_missing | bool",
      "mainbus start, and not a drill, adds the Flux variables the ConfigMap lacks before its health wait")
# `up` on a stopped environment would boot the VMs (libvirt_vm wants them
# running) but leave the platform database hibernated: it refuses instead, in its
# preflight (preflight.yml, roles/preflight), before anything changes. The
# preflight reads it (env_power not_stopped) and reports it with the rest.
hyp = yaml.safe_load((ROOT / "ansible/playbooks/00-hypervisor.yml").read_text())
_hyp_roles = [r if isinstance(r, str) else r.get("role") for r in hyp[0].get("roles", [])]
_hyp_includes = [t["ansible.builtin.include_role"]["name"] for t in walk(hyp[0].get("tasks", [])) if "ansible.builtin.include_role" in t]
check(not {"libvirt_network", "libvirt_pool", "base_image"} & set(_hyp_roles)
      and _hyp_includes == ["libvirt_network", "libvirt_pool", "base_image"]
      and hyp[0]["tasks"][0].get("when") == "mainbus_provider == 'libvirt'",
      "libvirt's roles are included only on libvirt, so hcloud never renders their task names")
pf_role_tasks = walk(yaml.safe_load((ROOT / "ansible/roles/preflight/tasks/main.yml").read_text()) or [])
pf_includes = [(t.get("ansible.builtin.include_role") or {}) for t in pf_role_tasks]
check(order[:2] == ["preflight.yml", "00-hypervisor.yml"] and power_plays("00-hypervisor.yml") == []
      and {"name": "env_power", "tasks_from": "not_stopped"} in pf_includes
      and {"name": "hypervisor_check"} in pf_includes
      and not [t for t in walk(yaml.safe_load((ROOT / "ansible/roles/env_power/tasks/not_stopped.yml").read_text()) or [])
               if "ansible.builtin.assert" in t],
      "mainbus up's preflight reads whether the environment is stopped (env_power tasks_from not_stopped) and "
      "the hypervisor, before anything changes; 00-hypervisor.yml no longer does")
POWER = ROOT / "ansible/roles/env_power"


def power_file(rel, empty):
    path = POWER / rel
    check(path.is_file(), f"env_power has {rel}")
    return (yaml.safe_load(path.read_text()) if path.is_file() else None) or empty


hib_tasks, wake_tasks = power_file("tasks/hibernate.yml", []), power_file("tasks/wake.yml", [])
not_stopped_tasks = power_file("tasks/not_stopped.yml", [])
power_defaults = power_file("defaults/main.yml", {})


def flat(tasks):
    for t in tasks:
        yield t
        yield from flat(t.get("block", []) + t.get("rescue", []) + t.get("always", []))


def cmds(tasks):
    return [str((t.get("ansible.builtin.command") or {}).get("cmd", "")) for t in flat(tasks)]


# Flux's kustomize-controller takes over fields of managers whose name starts
# with "kubectl" (its apply cleanup: kubectl-annotate, kubectl-edit, ...) and
# then drops what its manifests do not set: an annotation added by a plain
# `kubectl annotate` is removed at the next reconcile. A manager of its own
# keeps the annotation out of Flux's hands.
manager = power_defaults.get("env_power_field_manager", "")
check(bool(manager) and not manager.startswith("kubectl") and not manager.startswith("kustomize-controller"),
      f"stop and start annotate with a field manager Flux leaves alone ({manager!r})")
hib_cmds, wake_cmds = cmds(hib_tasks), cmds(wake_tasks)
check(any("annotate" in c and "=on" in c and "--overwrite" in c and "--field-manager" in c for c in hib_cmds)
      and any("cnpg.io/podRole=instance" in c for c in hib_cmds),
      "stop sets cnpg.io/hibernation=on and waits for the instance pods to go")
api_check = next((t for t in flat(hib_tasks) if "/readyz" in str((t.get("ansible.builtin.command") or {}))), {})
check(api_check.get("failed_when") is False and "until" not in api_check,
      "stop checks the API once and does not fail when it does not answer (it warns and shuts down)")
check(not [t for t in flat(hib_tasks) if "ansible.builtin.fail" in t or "ansible.builtin.assert" in t],
      "nothing in stop's hibernation fails the run: the VMs are shut down regardless")
check(any("annotate" in c and "-" in c.split("hibernation")[-1][:1] and "--field-manager" in c for c in wake_cmds),
      "start removes cnpg.io/hibernation with the same field manager")
poll = next((t for t in flat(wake_tasks) if "ansible.builtin.script" in t), {})
check("start-state.sh" in str(poll.get("ansible.builtin.script")) and "env_power_start_problems" in str(poll.get("until")),
      "start polls files/start-state.sh until no problem is left")
check(any("env_power_start_timeout_message" in str((t.get("ansible.builtin.assert") or {}).get("fail_msg"))
          for t in flat(wake_tasks)),
      "start fails with the timeout message naming what is still missing")
power_judge = yaml.safe_load((ROOT / "tests/env_power/judgements.yml").read_text())[0]
fixture_map = {k: v for k, v in power_judge["vars"].items() if k.startswith("node_maintenance_")}
fixture_map |= {k: v for t in power_judge["tasks"] for k, v in (t.get("ansible.builtin.set_fact") or {}).items()}
wake_map = next((t["vars"] for t in wake_tasks if "block" in t and t.get("vars")), {})
check(bool(wake_map) and wake_map == fixture_map,
      "start hands node_maintenance's judgements the reading the way tests/env_power/judgements.yml does")
# Only reads: teardown's selection, virsh domstate, then the judgement the preflight reports.
ns_modules = [k for t in flat(not_stopped_tasks) for k in t if k.startswith("ansible.builtin.")]
check(bool(not_stopped_tasks)
      and set(ns_modules) <= {"ansible.builtin.import_role", "ansible.builtin.command", "ansible.builtin.set_fact"}
      and not_stopped_tasks[0].get("ansible.builtin.import_role") == {"name": "env_teardown", "tasks_from": "targets"}
      and [c for c in cmds(not_stopped_tasks) if c]
      and all(c.startswith("virsh --connect") and " domstate --reason " in c for c in cmds(not_stopped_tasks) if c),
      "the preflight's stopped check only reads: env_teardown's selection and virsh domstate --reason")
for script in ("start-state.sh", "domain-states.sh"):
    check((POWER / "files" / script).is_file()
          and subprocess.run(["bash", "-n", str(POWER / "files" / script)]).returncode == 0,
          f"env_power files/{script} is valid shell")
# Stopping what uses Longhorn volumes never fails the run, like the
# hibernation; the shutdown fails when a VM is still running after its wait
# (https://docs.hardstaq.com/mainbus/local-environment.html#a-vm-that-does-not-power-off),
# and start refuses such a VM before it boots anything.
quiesce_tasks, shutdown_tasks = power_file("tasks/quiesce.yml", []), power_file("tasks/shutdown.yml", [])
unfinished_tasks = power_file("tasks/unfinished.yml", [])
check(not [t for t in flat(quiesce_tasks) if "ansible.builtin.fail" in t or "ansible.builtin.assert" in t]
      and all(t.get("failed_when") is False for t in flat(quiesce_tasks) if "ansible.builtin.command" in t),
      "nothing in stop's quiesce fails the run: the VMs are shut down regardless")
check(any("env_power_not_off" in str((t.get("ansible.builtin.assert") or {}).get("that"))
          for t in flat(shutdown_tasks))
      and any("env_power_unfinished" in str((t.get("ansible.builtin.assert") or {}).get("that"))
              for t in flat(unfinished_tasks)),
      "stop fails when a VM did not power off, and start refuses a VM that never finished its stop")
# The refusal is worth something only before anything boots: after a
# destroy the next start then boots every VM together.
main_tasks = power_file("tasks/main.yml", [])
unfinished_at = [i for i, t in enumerate(main_tasks) if t.get("ansible.builtin.include_tasks") == "unfinished.yml"]
boot_at = [i for i, t in enumerate(main_tasks)
           if (t.get("community.libvirt.virt") or {}).get("state") == "running"]
check(len(unfinished_at) == 1 and len(boot_at) == 1 and unfinished_at[0] < boot_at[0],
      "start refuses a VM that never finished its stop before it boots any VM (env_power tasks/main.yml)")
check(any("--live" in c and "--set" in c for c in cmds(shutdown_tasks))
      and all("--config" not in c for c in cmds(shutdown_tasks)),
      "stop's mark is live metadata only, which libvirt drops when the domain stops")
code_wide(False)
# <<< Stop and start <<<

# >>> Defined once >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# Values several roles share live in one place, the inventory's group_vars:
# a second copy can drift from the first and teardown, power or the render
# test would then look for something MainBus no longer writes.
ANSIBLE_FILES = sorted(p for p in (ROOT / "ansible").rglob("*") if p.is_file()) + [ROOT / "tests/render/render.yml"]


def defined_in(needle):
    return [f"{shown(p)}:{n}" for p in ANSIBLE_FILES
            for n, line in enumerate(p.read_text(errors="replace").splitlines(), 1) if needle in line]


for needle, home in ((NS, "ansible/inventory/group_vars/all.yml"),
                     ("base-{{ release.nodes.os.image }}", "ansible/inventory/group_vars/all.yml"),
                     ("/var/lib/rancher/rke2/bin/kubectl", "ansible/inventory/group_vars/all.yml")):
    found = defined_in(needle)
    check(len(found) == 1 and found[0].startswith(home + ":"),
          f"{needle} is written once, in {home}" + ("" if len(found) == 1 else f" {found}"))

# Power uses teardown's domain selection and nothing else of teardown: only
# its targets task file, never its tasks that destroy domains and volumes.
power_tasks = yaml.safe_load((ROOT / "ansible/roles/env_power/tasks/main.yml").read_text())
power_text = (ROOT / "ansible/roles/env_power/tasks/main.yml").read_text()
def role_uses(tasks):
    return [t.get(k) for t in tasks for k in ("ansible.builtin.import_role", "ansible.builtin.include_role",
                                              "import_role", "include_role") if k in t]


uses = [u for u in role_uses(power_tasks) if u.get("name") == "env_teardown"]
check(len(uses) == 1 and uses == [{"name": "env_teardown", "tasks_from": "targets"}]
      and "mainbus_vm_namespace" not in power_text and "<mainbus:environment>" not in power_text,
      "env_power takes its domains from env_teardown tasks_from targets only, with no selection of its own")
# The network's restart check is libvirt_network's own (tasks/pending.yml),
# shared with `up`; env_power uses nothing else of that role.
check([u for u in role_uses(power_tasks) if u.get("name") != "env_teardown"]
      == [{"name": "libvirt_network", "tasks_from": "pending"}],
      "env_power uses libvirt_network's tasks_from pending only")
# libvirt_network finds the VMs a restart would cut the same way.
NETWORK = ROOT / "ansible/roles/libvirt_network"
network_main = yaml.safe_load((NETWORK / "tasks/main.yml").read_text())
network_text = "".join((NETWORK / "tasks" / f).read_text() for f in ("main.yml", "network.yml", "pending.yml"))
check(role_uses(network_main) == [{"name": "env_teardown", "tasks_from": "targets"}]
      and "mainbus_vm_namespace" not in network_text and "<mainbus:environment>" not in network_text,
      "libvirt_network takes its domains from env_teardown tasks_from targets only")

# After a workstation reboot the network and the pool are inactive (neither
# is autostarted, by design) and `up` refuses a stopped environment, so
# `start` must bring them up before the domains, or the VMs cannot start
# ("network 'mainbus' is not active").
names = [t.get("name", "") for t in power_tasks]
def _task_index(pred):
    return next((i for i, t in enumerate(power_tasks) if pred(t)), None)
net_i = _task_index(lambda t: (t.get("community.libvirt.virt_net") or {}).get("state") == "active"
                    and "running" in str(t.get("when")))
pool_i = _task_index(lambda t: (t.get("community.libvirt.virt_pool") or {}).get("state") == "active"
                     and "running" in str(t.get("when")))
start_i = names.index("Start the domains") if "Start the domains" in names else None
check(None not in (net_i, pool_i, start_i) and max(net_i, pool_i) < start_i,
      "start activates the environment's network and pool before it starts the domains")
# The backup store is off after a workstation reboot too, and nothing else
# starts it before the next `up`
# (https://docs.hardstaq.com/mainbus/backups.html#the-store): start boots
# it, its own pool active first, in the one loop that boots the nodes,
# with the network active even when the store is the only domain left, and
# forgets the boot epoch only when no node was booted.
store_pool_i = _task_index(lambda t: "mainbus_backup_store_vm.pool.name"
                           in str((t.get("community.libvirt.virt_pool") or {}).get("name"))
                           and "env_power_store" in str(t.get("when")))
check(None not in (store_pool_i, start_i) and store_pool_i < start_i
      and power_tasks[start_i].get("loop") == "{{ env_power_start_domains }}",
      "start activates the backup store's pool and boots the store with the nodes (env_power_start_domains)")
check(net_i is not None and "env_power_start_domains" in str(power_tasks[net_i].get("when")),
      "start activates the network whenever it boots a domain, the store alone included (env_power_start_domains)")
forget_i = names.index("Forget it when every node already ran") if "Forget it when every node already ran" in names else None
check(None not in (forget_i, start_i) and forget_i > start_i
      and "env_power_started_nodes" in str(power_tasks[forget_i].get("when")),
      "start forgets the boot epoch only when it booted no node (env_power_started_nodes), not no domain")
# Stop shuts the store down last, in its own task file, once the nodes'
# shutdown found every node off; every other task file stop or start runs
# selects the nodes only, so the nodes' wait never waits for the store.
stop_i = names.index("Stop the domains") if "Stop the domains" in names else None
store_stop_i = names.index("Stop the backup store") if "Stop the backup store" in names else None
check(None not in (stop_i, store_stop_i) and stop_i < store_stop_i
      and "env_teardown_targets" in str(power_tasks[stop_i].get("when"))
      and "env_power_store" not in str(power_tasks[stop_i].get("when"))
      and (power_tasks[stop_i].get("ansible.builtin.include_tasks")) == "shutdown.yml"
      and "env_power_store" in str(power_tasks[store_stop_i].get("when"))
      and "shutdown" in str(power_tasks[store_stop_i].get("when"))
      and (power_tasks[store_stop_i].get("ansible.builtin.include_tasks")) == "store_shutdown.yml",
      "stop shuts the nodes down (env_teardown_targets, shutdown.yml), then the backup store (store_shutdown.yml)")
_node_files = sorted(p.name for p in (POWER / "tasks").glob("*.yml") if p.name not in ("main.yml", "store_shutdown.yml"))
_node_text = "".join((POWER / "tasks" / f).read_text() for f in _node_files)
check(len(_node_files) >= 8 and "env_power_store" not in _node_text and "env_power_start_domains" not in _node_text
      and "env_power_stop_domains" not in _node_text and "env_teardown_store" not in _node_text,
      "env_power's task files but main.yml and store_shutdown.yml select the nodes only, never the backup store")
_store_tasks = yaml.safe_load((POWER / "tasks" / "store_shutdown.yml").read_text())
_store_text = (POWER / "tasks" / "store_shutdown.yml").read_text()
check("env_teardown_targets" not in _store_text and "env_power_asked" not in _store_text
      and [t.get("loop") for t in _store_tasks if "ansible.builtin.command" in t] == ["{{ env_power_store_running }}"],
      "store_shutdown.yml shuts down only the backup store (env_power_store_running), never a node")
# A store still running when start restarts the network would lose the
# bridge (libvirt does not reattach it), so start counts it as attached.
check(_task_index(lambda t: (t.get("ansible.builtin.include_role") or {}).get("tasks_from") == "pending"
                  and (t.get("vars") or {}).get("libvirt_network_pending_also") == "{{ env_power_store }}") is not None,
      "start's network restart check counts the running backup store (libvirt_network_pending_also)")
check('loop: "{{ env_teardown_targets + libvirt_network_pending_also }}"' in (NETWORK / "tasks/pending.yml").read_text(),
      "libvirt_network's restart check reads env_teardown_targets and libvirt_network_pending_also")
# `stop` leaves the network running, so a definition `up` replaced while the
# VMs ran would never reach it: start restarts it first, while the VMs are
# off (libvirt_network tasks/pending.yml).
pending_i = _task_index(lambda t: (t.get("ansible.builtin.include_role") or {}).get("tasks_from") == "pending"
                        and "running" in str(t.get("when")))
check(None not in (pending_i, net_i) and pending_i < net_i,
      "start runs libvirt_network's pending check before it activates the network")

# A role uses another role's tasks through include_role/import_role
# (tasks_from), never by a path into that role's directory.
ROLES = sorted(p.name for p in (ROOT / "ansible/roles").iterdir() if p.is_dir())
reach_in = [f"{shown(p)}: ../{o}/" for r in ROLES for p in sorted((ROOT / "ansible/roles" / r).rglob("*"))
            if p.is_file() for o in ROLES if o != r and f"../{o}/" in p.read_text(errors="replace")]
check(not reach_in, "no role reads files from another role's directory" + (f" {reach_in}" if reach_in else ""))
code_wide(False)
# <<< Defined once <<<

# >>> Resource requests >>>
# Every workload MainBus deploys asks for CPU and memory, so the scheduler
# places it knowing what it needs. Three sources, checked three ways:
#
# 1. Plain manifests (platform/**, the kube-vip static pod): every container
#    of every Deployment, StatefulSet, DaemonSet, Job and CronJob.
# 2. Helm charts: the charts are not rendered offline, so the check reads the
#    values keys below, one per workload the chart renders with MainBus's
#    values (listed with helm template at the pinned versions). It is only as
#    complete as this table: a workload a chart upgrade
#    adds is not seen until it is added here. Workloads a chart renders with
#    no resources key at all cannot be listed: in longhorn 1.13.1,
#    pre-pull-share-manager-image (in the manager DaemonSet),
#    longhorn-driver-deployer, longhorn-ui and the post-upgrade and uninstall
#    Jobs. What longhorn-manager creates takes them through Longhorn's
#    settings: the CSI sidecars and plugin through
#    defaultSettings.systemManagedCSIComponentsResourceLimits (checked
#    below), instance-manager CPU only through
#    defaultSettings.guaranteedInstanceManagerCPU, engine-image and
#    share-manager none (platform/longhorn/README.md, "Resources").
# 3. Operator custom resources: the CloudNativePG Clusters' spec.resources,
#    and the KubeVirt and CDI operands through customizeComponents patches.
#    virt-operator and cdi-operator are Deployments of the vendored manifests
#    and fall under 1.
def has_requests(resources):
    r = (resources or {}).get("requests") or {}
    return "cpu" in r and "memory" in r


def unrequested(ps):
    return [c["name"] for c in [*ps.get("initContainers", []), *ps.get("containers", [])]
            if not has_requests(c.get("resources"))]


for f in sorted((ROOT / "platform").rglob("*.yaml")):
    for doc in yaml.load_all(f.read_text(), Loader=TaggedLoader):
        if isinstance(doc, dict) and doc.get("kind") in WORKLOADS and pod_spec(doc).get("containers"):
            missing = unrequested(pod_spec(doc))
            check(not missing, f"{shown(f)} {doc['kind']} {doc['metadata']['name']} requests CPU and "
                               f"memory for every container {missing or ''}")
if LV:
    missing = unrequested((yaml.safe_load((OUT / "kube-vip.yaml").read_text()))["spec"])
    check(not missing, f"the kube-vip static pod requests CPU and memory {missing or ''}")

# platform dir: (kind, values keys whose value is a resources block, each a workload or container).
CHART_REQUESTS = {
    "authentik": ("HelmRelease", ["server.resources", "worker.resources"]),
    "cert-manager": ("HelmRelease", ["resources", "webhook.resources", "cainjector.resources",
                                     "startupapicheck.resources"]),
    "cnpg": ("HelmRelease", ["resources"]),
    "barman-cloud": ("HelmRelease", ["resources"]),
    # The chart's init containers keep its own default requests.
    "forgejo": ("HelmRelease", ["resources"]),
    "headlamp": ("HelmRelease", ["resources", "initContainers.0.resources", "initContainers.1.resources",
                                 "initContainers.2.resources"]),
    "longhorn": ("HelmRelease", ["longhornManager.resources", "longhornGlobalManager.resources"]),
    "mail-relay": ("HelmRelease", ["resources"]),
    "monitoring-collector": ("HelmRelease", ["alloy.resources", "configReloader.resources"]),
    "monitoring-logs": ("HelmRelease", ["singleBinary.resources"]),
    "monitoring-metrics": ("HelmRelease", [
        "kube-state-metrics.resources", "prometheusOperator.resources",
        # The admission webhook's certificate Jobs (create and patch).
        "prometheusOperator.admissionWebhooks.patch.resources",
        # config-reloader and init-config-reloader in Prometheus and Alertmanager.
        "prometheusOperator.prometheusConfigReloader.resources",
        "prometheus.prometheusSpec.resources", "alertmanager.alertmanagerSpec.resources",
        "grafana.resources", "grafana.sidecar.resources", "grafana.extraInitContainers.0.resources"]),
    # RKE2's rke2-traefik, configured through its HelmChartConfig.
    "traefik": ("HelmChartConfig", ["resources"]),
}


def at(values, dotted):
    node = values
    for part in dotted.split("."):
        node = node[int(part)] if isinstance(node, list) and part.isdigit() and int(part) < len(node) else (
            node.get(part) if isinstance(node, dict) else None)
    return node


charted = {}
for f in sorted((ROOT / "platform").glob("*/*.yaml")):
    for doc in yaml.safe_load_all(f.read_text()):
        if doc and doc.get("kind") in ("HelmRelease", "HelmChartConfig"):
            spec = doc["spec"]
            charted[f.parent.name] = (doc["kind"], spec.get("values") or yaml.safe_load(spec.get("valuesContent") or "{}"))
check(sorted(charted) == sorted(CHART_REQUESTS),
      f"every platform directory with a chart lists its workloads' requests here ({sorted(set(charted) ^ set(CHART_REQUESTS))})")
for d, (kind, keys) in sorted(CHART_REQUESTS.items()):
    if d in charted:
        missing = [k for k in keys if not has_requests(at(charted[d][1], k))]
        check(charted[d][0] == kind and not missing,
              f"platform/{d} {kind} requests CPU and memory for each workload {missing or ''}")

# Longhorn's CSI pods: the setting is a JSON object by container name, and
# longhorn-manager ignores a name it does not know without an error
# (types/setting.go, ComponentResourceLimits in 1.13.1), so every one of the
# seven it knows is there, with requests and no limits.
LONGHORN_CSI = {"csi-attacher", "csi-provisioner", "csi-resizer", "csi-snapshotter", "longhorn-csi-plugin",
                "node-driver-registrar", "longhorn-liveness-probe"}
_lh_csi_raw = at((charted.get("longhorn") or ("", {}))[1], "defaultSettings.systemManagedCSIComponentsResourceLimits")
try:
    _lh_csi = json.loads(_lh_csi_raw) if isinstance(_lh_csi_raw, str) else None
except ValueError:
    _lh_csi = None
check(isinstance(_lh_csi, dict) and set(_lh_csi) == LONGHORN_CSI
      and all(isinstance(v, dict) and set(v) == {"requests"} and has_requests(v) for v in _lh_csi.values()),
      "platform/longhorn requests CPU and memory, no limits, for each of Longhorn's seven CSI containers "
      f"(defaultSettings.systemManagedCSIComponentsResourceLimits: {sorted(set(_lh_csi or {}) ^ LONGHORN_CSI) or 'ok'})")

for f in sorted((ROOT / "platform").rglob("*.yaml")):
    for doc in yaml.load_all(f.read_text(), Loader=TaggedLoader):
        if (isinstance(doc, dict) and doc.get("kind") == "Cluster"
                and doc.get("apiVersion", "").startswith("postgresql.cnpg.io/") and "storage" in doc.get("spec", {})):
            check(has_requests(doc["spec"].get("resources")),
                  f"{shown(f)} Cluster {doc['metadata']['name']} requests CPU and memory")

# KubeVirt and CDI: one strategic merge patch per operand, naming its
# container, with CPU and memory requests (and no CPU limit).
OPERANDS = {
    "platform/vms/instance/kubevirt.yaml": {
        ("Deployment", "virt-api"): "virt-api", ("Deployment", "virt-controller"): "virt-controller",
        ("Deployment", "virt-exportproxy"): "exportproxy", ("DaemonSet", "virt-handler"): "virt-handler"},
    "platform/vms/instance/cdi.yaml": {
        ("Deployment", "cdi-apiserver"): "cdi-apiserver", ("Deployment", "cdi-deployment"): "cdi-deployment",
        ("Deployment", "cdi-uploadproxy"): "cdi-uploadproxy"},
}
for path, operands in OPERANDS.items():
    cr = yaml.safe_load((ROOT / path).read_text())
    patches = {(p["resourceType"], p["resourceName"]): p
               for p in ((cr["spec"].get("customizeComponents") or {}).get("patches") or [])}
    for (rtype, rname), container in operands.items():
        p = patches.get((rtype, rname))
        body = yaml.safe_load(p["patch"]) if p else {}
        cs = {c.get("name"): c for c in at(body, "spec.template.spec.containers") or []}
        res = (cs.get(container) or {}).get("resources")
        check(p is not None and p.get("type") == "strategic" and has_requests(res)
              and "cpu" not in ((res or {}).get("limits") or {}),
              f"{path} patches {rtype} {rname} ({container}) with CPU and memory requests, no CPU limit")
# <<< Resource requests <<<

# >>> Sizing per environment (ADR-0044; ansible/filter_plugins/mainbus_sizing.py) >>>
# Every CPU request, memory request and memory limit of the code is a
# sizing variable with today's value as its default,
# ${sizing_<dir>_<workload>_<requests|limits>_<cpu|memory>:=<default>}, so an
# environment's sizing section overrides it and without one Flux applies what
# it always did (tests/render/effective.sha256 proves it for the samples).
# The code's own checks: skipped with --env-only.
code_wide(True)
SZ = SIZING.scan(str(ROOT))
check(not SZ.errors, "every sizing variable is ${sizing_<dir>_<workload>_<requests|limits>_<cpu|memory>:=<default>}, "
                     "named after its file's platform/ directory (kube-vip and flux for the two templates), one "
                     f"default per variable, no CPU limit {SZ.errors or ''}")
check(not SIZING.cpu_limit_sites(str(ROOT)),
      f"the code sets no CPU limit anywhere; an environment may (ADR-0044) {SIZING.cpu_limit_sites(str(ROOT)) or ''}")
check(not SIZING.default_problems(str(ROOT)),
      "every sizing default passes the section's own rules: a quantity above zero, a memory request not above its "
      f"limit {SIZING.default_problems(str(ROOT)) or ''}")
check(not SIZING.name_problems(str(ROOT)),
      "every sizing variable's workload names the container (or the chart key, the setting's key) it sizes, or "
      f"<workload>-<container> {SIZING.name_problems(str(ROOT)) or ''}")
check(not SIZING.substitute_disabled_problems(str(ROOT)),
      "no sizing variable in an object Flux does not substitute (substitute: disabled) "
      f"{SIZING.substitute_disabled_problems(str(ROOT)) or ''}")
# kube-vip and the Flux controllers are rendered by Ansible, not Flux: their
# templates carry the same variables, read by mainbus_sizing_value and the
# FluxInstance's patches (mainbus_sizing_flux_patches).
check(sorted(SZ.workloads.get("kube-vip", {})) == ["kube-vip"]
      and set(SZ.workloads["kube-vip"]["kube-vip"]) == {("requests", "cpu"), ("requests", "memory")}
      and sorted(SZ.workloads.get("flux", {})) == ["helm-controller", "kustomize-controller",
                                                    "notification-controller", "source-controller"]
      and all(set(v) == set(SIZING.VARIABLE_FIELDS) for v in SZ.workloads["flux"].values()),
      "kube-vip's requests and the four Flux controllers' requests and memory limits are in the registry")
# The CPU limit of an environment is patched in by adding spec.patches to
# the Kustomizations platform and those of the layouts (mainbus_sizing.py,
# flux_instance_patches): an add would replace patches already there, so
# there are none.
_sz_patched = sorted(f"{shown(f)}: {(d.get('metadata') or {}).get('name')}"
                     for top in ("layouts", "examples/clusters") for f in sorted((ROOT / top).rglob("*.yaml"))
                     for d in yaml.safe_load_all(f.read_text()) if isinstance(d, dict)
                     and d.get("kind") == "Kustomization" and str(d.get("apiVersion", "")).startswith(
                         "kustomize.toolkit.fluxcd.io/") and "patches" in (d.get("spec") or {}))
check(not _sz_patched, "no Flux Kustomization of the layouts or the samples' clusters/ has spec.patches, which an "
                       f"environment's CPU limit adds (ADR-0044) {_sz_patched or ''}")
# Completeness: no request or limit is left a literal (${db_memory} aside,
# db.memory_mib), in plain manifests, chart values, post-renderer patches,
# customizeComponents patches, Longhorn's CSI setting and the CNPG
# resources alike; and the generated docs are current. Report-only until the
# integration of the sizing change sets SIZING_ENFORCE.
_sz_literals = SIZING.literal_problems(str(ROOT))
_sz_stale = SIZING.stale_docs(str(ROOT))
if SIZING_ENFORCE:
    check(not _sz_literals, f"every request and memory limit of platform/ is its sizing variable {_sz_literals or ''}")
    check(not _sz_stale, f"{SIZING.DOC} and {SIZING.DEFAULTS_DOC} are current (python3 "
                         f"ansible/filter_plugins/mainbus_sizing.py --write) {_sz_stale or ''}")
else:
    print(f"report sizing (not enforced yet): {len(_sz_literals)} request and limit values of platform/ are not yet "
          f"sizing variables; generated docs stale or missing: {', '.join(_sz_stale) or 'none'}")
code_wide(False)
# Each environment's sizing section as the preflight judges it, its keys in
# the ConfigMap (flux_vars_of above), and only known top-level keys.
for _env in ALL_ENVS:
    _e = env_file(_env)["all"]["vars"]["mainbus_env"] or {}
    _ef = f"environments/{_env}/inventory/environment.yml"
    _j = SIZING.judgement(_e, _ef, _e.get("stage", "prod"), str(ROOT), next((p for p in CLOUDS if p in _e), "libvirt"))
    _k = ENV_FILTERS.mainbus_env_key_problems(_e, _ef)
    check(not _j["problems"] and not _k, f"{_env}: its sizing section and top-level keys pass the preflight's judgement "
                                         f"{_j['problems'] + _k or ''}")
# <<< Sizing per environment <<<

# >>> Support organisation (ADR-0025, platform/forgejo/README.md) >>>
# The organisation mainbus-support and its repository support, declared in
# platform/forgejo/support and created by an idempotent Job through Forgejo's
# API: the Job, the files it pushes (issue forms, labels, README), authentik
# group to team mapping, and its Flux Kustomization agree with each other.
SUP = ROOT / "platform/forgejo/support"
sup_k = yaml.safe_load((SUP / "kustomization.yaml").read_text()) if (SUP / "kustomization.yaml").exists() else {}
sup_docs = [d for r in sup_k.get("resources", []) if (SUP / r).is_file()
            for d in yaml.safe_load_all((SUP / r).read_text()) if d]
sup_job = next((d for d in sup_docs if d.get("kind") == "Job"), {})
sup_ps = pod_spec(sup_job) if sup_job else {}
sup_c = (sup_ps.get("containers") or [{}])[0]
sup_env = {e["name"]: e.get("value") for e in sup_c.get("env", [])}
sup_gens = {g["name"]: g for g in sup_k.get("configMapGenerator", [])}
sup_vols = {v["name"]: v for v in sup_ps.get("volumes", [])}
sup_mounts = {m["name"]: m["mountPath"] for m in sup_c.get("volumeMounts", [])}
check(sup_k.get("namespace") == fj_ns and not [d for d in sup_docs if (d.get("metadata") or {}).get("namespace")],
      f"support: the kustomization sets the namespace once ({fj_ns}, Forgejo's), no manifest names one")
check(sup_job.get("metadata", {}).get("name") == "forgejo-support-bootstrap"
      and (sup_job["metadata"].get("annotations") or {}).get("kustomize.toolkit.fluxcd.io/force") == "enabled"
      and "ttlSecondsAfterFinished" not in sup_job.get("spec", {}),
      "support: one Job, re-created by Flux when its template changes (force), never garbage-collected (no TTL)")
check(sup_c.get("image") == release["git"]["forgejo"]["image"]
      and len(sup_ps.get("containers", [])) == 1 and not sup_ps.get("initContainers"),
      "support: the Job runs Forgejo's own image, the release file's, by digest")
sup_psc, sup_csc = sup_ps.get("securityContext") or {}, sup_c.get("securityContext") or {}
check(sup_psc.get("runAsNonRoot") is True and sup_psc.get("seccompProfile") == {"type": "RuntimeDefault"}
      and sup_csc.get("allowPrivilegeEscalation") is False and sup_csc.get("readOnlyRootFilesystem") is True
      and sup_csc.get("capabilities") == {"drop": ["ALL"]}
      and sup_ps.get("automountServiceAccountToken") is False and sup_ps.get("restartPolicy") == "Never",
      "support: the Job is restricted (non-root, RuntimeDefault, no escalation, no capabilities, read-only root, "
      "no service account token)")
check(has_requests(sup_c.get("resources")) and "memory" in (sup_c.get("resources", {}).get("limits") or {}),
      "support: the Job requests CPU and memory and limits memory")
# The content reaches the Job through generated ConfigMaps with a hash in
# their names: a change to any file changes the Job's template, which Flux
# then re-creates (force), so the Job runs again exactly when its content
# changes.
sup_cm_refs = {v["configMap"]["name"] for v in sup_vols.values() if "configMap" in v}
check(set(sup_gens) == sup_cm_refs and sup_gens
      and not (sup_k.get("generatorOptions") or {}).get("disableNameSuffixHash")
      and not any((g.get("options") or {}).get("disableNameSuffixHash") for g in sup_gens.values()),
      "support: every generated ConfigMap is mounted by the Job, under a hashed name")
sup_files = {g["name"]: {Path(f.split("=", 1)[-1]) for f in g.get("files", [])} for g in sup_gens.values()}
sup_all = sorted(p for fs in sup_files.values() for p in fs)
check(bool(sup_all) and all((SUP / p).is_file() for p in sup_all),
      "support: every file of the generated ConfigMaps exists")
# Flux substitutes the generated ConfigMaps too: ${...} would be replaced (or
# fail strict substitution), $var is left alone.
check(not [p for p in sup_all if "${" in (SUP / p).read_text()],
      "support: no ${...} in the Job's files (Markdown included), so a hand apply and Flux deliver the same text")
# The fallback mail (support.email) reaches the files through the Job's
# SUPPORT_EMAIL, which bootstrap.sh writes in for @SUPPORT_EMAIL@ in every
# file it pushes, the wiki's first page included; a new address changes the
# Job's template, so it runs again.
_sup_sh = (SUP / "bootstrap.sh").read_text()
check(sup_env.get("SUPPORT_EMAIL") == "${support_email}"
      and 'fill() { sed "s|@SUPPORT_EMAIL@|$SUPPORT_EMAIL|g" "$1"; }' in _sup_sh
      and 'fill "$f" > "$TMP/file"' in _sup_sh and 'fill "$SETTINGS_DIR/wiki-home.md" | base64' in _sup_sh
      and "cat \"$f\"" not in _sup_sh and "< \"$f\"" not in _sup_sh,
      "support: the Job gets support.email as SUPPORT_EMAIL, and bootstrap.sh fills it into every file it pushes")
sup_admin = (sup_vols.get("admin") or {}).get("secret") or {}
if LV:
    check(sup_admin.get("secretName") == fj["gitea"]["admin"]["existingSecret"]
          and sup_mounts.get("admin", "").startswith("/run/secrets/")
          and not [e for e in sup_c.get("env", []) if "valueFrom" in e],
          "support: the Job reads the admin credentials as files from the chart's admin Secret, not as variables")
for env, keys in sorted(declared_keys.items()):
    check({(fj_ns, sup_admin.get("secretName"), k) for k in ("username", "password")} <= keys,
          f"{env}: the admin Secret declares the username and password the Job reads")
# The in-cluster address of Forgejo: the chart's HTTP Service, same namespace.
if LV:
    check(sup_env.get("FORGEJO_URL") == f"http://forgejo-http:{fj['service']['http']['port']}",
          "support: the Job talks to the chart's HTTP Service in its own namespace (forgejo-http)")
check(sup_env.get("ORG") == "mainbus-support" and sup_env.get("REPO") == "support"
      and sup_env.get("ORG_VISIBILITY") == "limited",
      "support: organisation mainbus-support, visibility limited, repository support (ADR-0025)")
SAFE_JSON = re.compile(r"[^\"\\<>&\n\x00-\x1f]*")
check(all(SAFE_JSON.fullmatch(str(v or "")) for v in sup_env.values()),
      "support: the Job's settings need no JSON escaping (no quote, backslash, <, > or &)")

# The script: valid bash, strict, quiet about the credentials, and only
# creates and updates: no DELETE except the admin's own watch and the old
# branch main once master holds it (platform/forgejo/README.md, "Branch
# master"), no user endpoint that writes.
sup_script_cm = next((n for n, fs in sup_files.items() if Path("bootstrap.sh") in fs), None)
sup_sh = SUP / "bootstrap.sh"
sup_text = sup_sh.read_text() if sup_sh.exists() else ""
check(sup_sh.exists() and subprocess.run(["bash", "-n", str(sup_sh)], check=False).returncode == 0
      and "set -euo pipefail" in sup_text and "set -x" not in sup_text
      and sup_c.get("command") == ["bash", f"{sup_mounts.get('script', '?')}/bootstrap.sh"]
      and sup_vols.get("script", {}).get("configMap", {}).get("name") == sup_script_cm,
      "support: bootstrap.sh is valid bash, strict (set -euo pipefail), never traced, and is what the Job runs")
check(not [ln for ln in sup_text.splitlines()
           if re.search(r"\b(echo|printf|log)\b", ln) and re.search(r"\$(pass|password|auth|basic)\b", ln, re.I)
           and "> \"$auth\"" not in ln],
      "support: bootstrap.sh never prints the password or the authorization header")
# The quota group (platform/forgejo/README.md, "Limits") is the one admin
# API the script writes: quota rules and groups only, never a user, and it
# deletes nothing. The rest is checked without it.
_sup_quota = re.search(r"^# >>> Quota group .*?^# <<< Quota group <<<$", sup_text, re.M | re.S)
_sup_quota_calls = [(m, re.sub(r"[\"()]", "", path)) for m, path in
                    re.findall(r"\bapi (GET|POST|PATCH|PUT|DELETE) (\S+)", _sup_quota.group(0) if _sup_quota else "")]
check(bool(_sup_quota_calls) and all(m != "DELETE" and p.startswith("/admin/quota/") for m, p in _sup_quota_calls),
      "support: its quota group calls touch /admin/quota/ only, and delete nothing")
sup_calls = [(m, re.sub(r"[\"()]", "", path))
             for m, path in re.findall(r"\bapi (GET|POST|PATCH|PUT|DELETE) (\S+)",
                                       sup_text.replace(_sup_quota.group(0), "") if _sup_quota else sup_text)]
check(bool(sup_calls) and all(m != "DELETE" or p.endswith(("/subscription", "/branches/main")) for m, p in sup_calls)
      and all(m in ("GET", "POST", "PATCH", "DELETE") for m, _ in sup_calls),
      "support: bootstrap.sh creates and updates through the API, and deletes nothing but the admin's watch"
      " and the old branch main")
check(not [p for m, p in sup_calls if m != "GET" and re.match(r"/(admin|users)\b", p)],
      "support: bootstrap.sh never creates or changes users")

# The labels: JSON lines, each exactly the body of a label create or edit.
SUP_LABELS = {"status/new", "status/triaged", "status/waiting-customer", "status/resolved",
              "type/incident", "type/request", "type/question",
              "priority/p1", "priority/p2", "priority/p3", "priority/p4"}
sup_lbl_path = SUP / "labels.jsonl"
sup_labels = []
for ln in (sup_lbl_path.read_text().splitlines() if sup_lbl_path.exists() else []):
    try:
        sup_labels.append(json.loads(ln))
    except ValueError:
        sup_labels.append({"invalid": ln})
check(bool(sup_labels) and {lb.get("name") for lb in sup_labels} == SUP_LABELS
      and len(sup_labels) == len(SUP_LABELS),
      f"support: labels.jsonl declares each of {', '.join(sorted(SUP_LABELS))} once")
check(all(list(lb) == ["name", "color", "description", "exclusive"] and lb["exclusive"] is True
          and re.fullmatch(r"#[0-9a-f]{6}", lb["color"]) and lb["description"].strip()
          and SAFE_JSON.fullmatch(lb["description"]) and len(lb["description"]) <= 200
          for lb in sup_labels),
      "support: every label is scoped (exclusive), has a lower-case #rrggbb colour and a plain description")
check(sup_lbl_path in {SUP / p for p in sup_all}, "support: labels.jsonl reaches the Job")

# The repository's files: mounted at repo/ in the Job, which pushes that tree.
sup_repo_vol = (sup_vols.get("repo") or {}).get("configMap") or {}
sup_items = {i["key"]: i["path"] for i in sup_repo_vol.get("items", [])}
sup_repo_files = {p for p in (SUP / "repo").rglob("*") if p.is_file()} if (SUP / "repo").is_dir() else set()
check(bool(sup_items) and {SUP / "repo" / p for p in sup_items.values()} == sup_repo_files
      and all(Path(p).name == k for k, p in sup_items.items())
      and {SUP / p for p in sup_files.get(sup_repo_vol.get("name"), set())} == sup_repo_files,
      "support: the Job mounts every file under repo/ at its path in the repository, and nothing else")
SUP_FORMS = SUP / "repo/.forgejo/issue_template"
sup_forms = {p.stem: yaml.safe_load(p.read_text()) for p in sorted(SUP_FORMS.glob("*.yaml")) if p.stem != "config"}
check(set(sup_forms) == {"incident", "request", "question"},
      "support: issue forms incident, request and question in .forgejo/issue_template/")


# Forgejo 15.0.10's rules (modules/issue/template/template.go, Validate): an
# invalid form is left out of the chooser without an error to the user.
def form_errors(t):
    errs = []
    if not (isinstance(t, dict) and str(t.get("name", "")).strip() and str(t.get("about", "")).strip()):
        return ["name and about are required"]
    ids = set()
    for i, f in enumerate(t.get("body") or []):
        a, typ = f.get("attributes") or {}, f.get("type")
        if typ not in ("markdown", "textarea", "input", "dropdown", "checkboxes"):
            errs.append(f"{i}: unknown type {typ}")
        if typ == "markdown":
            errs += [] if str(a.get("value", "")).strip() else [f"{i}: markdown needs a value"]
            continue
        if not (f.get("id") and re.fullmatch(r"[A-Za-z0-9_-]+", f["id"]) and f["id"] not in ids):
            errs.append(f"{i}: id missing, not alphanumeric, '-' or '_', or not unique")
        ids.add(f.get("id"))
        if not str(a.get("label", "")).strip():
            errs.append(f"{i}: label is required")
        opts = a.get("options")
        if typ == "dropdown" and not (opts and all(isinstance(o, str) for o in opts)):
            errs.append(f"{i}: a dropdown needs options, strings")
        if typ == "checkboxes" and not (opts and all(isinstance(o, dict) and o.get("label") for o in opts)):
            errs.append(f"{i}: checkboxes need options with a label")
        req = (f.get("validations") or {}).get("required")
        if req is not None and not isinstance(req, bool):
            errs.append(f"{i}: validations.required must be a bool")
    return errs or ([] if t.get("body") else ["body is required"])


for stem, t in sorted(sup_forms.items()):
    errs = form_errors(t)
    check(not errs, f"support: issue form {stem} is valid for Forgejo 15 {errs or ''}")
    labels = (t or {}).get("labels") or []
    check(set(labels) <= SUP_LABELS and f"type/{stem}" in labels and "status/new" in labels
          and not [lb for lb in labels if lb.startswith("priority/")],
          f"support: issue form {stem} applies type/{stem} and status/new, labels that exist (priority at triage)")
    check(any(f.get("type") == "checkboxes" and any(o.get("required") is True for o in f["attributes"]["options"])
              for f in (t or {}).get("body") or []),
          f"support: issue form {stem} makes the reporter confirm there are no secrets in it")
sup_cfg_path = SUP_FORMS / "config.yaml"
sup_cfg = yaml.safe_load(sup_cfg_path.read_text()) if sup_cfg_path.exists() else {}
check(sup_cfg.get("blank_issues_enabled") is False
      and [lk.get("url") for lk in sup_cfg.get("contact_links", [])] == ["mailto:@SUPPORT_EMAIL@"]
      and all(lk.get("name") and lk.get("about") for lk in sup_cfg.get("contact_links", [])),
      "support: no blank issues; one contact link, the fallback mail (@SUPPORT_EMAIL@)")
sup_readme = (SUP / "repo/README.md").read_text() if (SUP / "repo/README.md").exists() else ""
check("@SUPPORT_EMAIL@" in sup_readme and "@SUPPORT_EMAIL@" in (SUP / "wiki-home.md").read_text()
      and all(f"priority/p{n}" in sup_readme for n in range(1, 5))
      and re.search(r"secret", sup_readme, re.I) and re.search(r"wiki", sup_readme, re.I)
      and not re.search(r"\b(hours?|minutes?|business days?|response times?)\b", sup_readme, re.I),
      "support: README.md names the fallback mail, the priorities (no response times), secrets and the wiki")
sup_text_files = [p for p in SUP.rglob("*") if p.is_file()] + [FLUX / e / "forgejo-support.yaml"
                                                                for e in ENVS]
check(not [p for p in sup_text_files if p.exists() and re.search("[\u2013\u2014]", p.read_text())],
      "support: no en or em dashes in its files")

# The authentik group to team mapping (the login-source sidecar's GROUP_TEAM_MAP
# and GROUP_TEAM_MAP_REMOVAL: --group-team-map and
# --group-team-map-removal=<true|false> of `forgejo admin auth add-oauth`
# and `update-oauth`).
if LV:
    try:
        sup_map = json.loads(fj_src[0].get("groupTeamMap", ""))
    except ValueError:
        sup_map = None
    check(isinstance(sup_map, dict) and set(sup_map) == {"mainbus-admins"}
          and (sup_map["mainbus-admins"] or {}).get(sup_env.get("ORG")) == ["Owners"] and "mainbus-admins" in authentik_groups,
          "support: authentik's mainbus-admins are mapped to the team Owners of the support organisation")
    check(fj_src[0].get("groupTeamMapRemoval") is True,
          "support: team membership is removed when a user leaves mainbus-admins (groupTeamMapRemoval)")
for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    f = env_dir / "forgejo-support.yaml"
    ks = substituted(f)[0] if f.exists() else {}
    sspec = ks.get("spec", {})
    check(ks.get("kind") == "Kustomization" and sspec.get("path") == "./platform/forgejo/support"
          and [d["name"] for d in sspec.get("dependsOn", [])] == ["forgejo"]
          and sspec.get("wait") is True and sspec.get("prune") is True,
          f"{env_dir.name}: forgejo-support applies platform/forgejo/support after forgejo and waits for the Job")
# <<< Support organisation <<<

# >>> Support links on authentik's login page (ADR-0025, platform/authentik/README.md) >>>
# Two footer links on authentik's flow pages, for people without an account:
# the support repository in Forgejo and the fallback mail. They are a system
# setting (footer_links; the tenant's up to authentik 2026.8) that no
# blueprint can set (SystemSettings is internally managed in authentik
# 2026.11.0, as Tenant was), so an idempotent Job PATCHes it through
# authentik's API, like the support organisation's Job above.
AKS = ROOT / "platform/authentik/support"
ak_ns = next(d for d in yaml.safe_load_all((ROOT / "platform/authentik/helmrelease.yaml").read_text())
             if d and d.get("kind") == "HelmRelease")["metadata"]["namespace"]
aks_k = yaml.safe_load((AKS / "kustomization.yaml").read_text()) if (AKS / "kustomization.yaml").exists() else {}
aks_docs = [d for r in aks_k.get("resources", []) if (AKS / r).is_file()
            for d in yaml.safe_load_all((AKS / r).read_text()) if d]
aks_job = next((d for d in aks_docs if d.get("kind") == "Job"), {})
aks_ps = pod_spec(aks_job) if aks_job else {}
aks_c = (aks_ps.get("containers") or [{}])[0]
aks_env = {e["name"]: e.get("value") for e in aks_c.get("env", [])}
aks_gens = {g["name"]: g for g in aks_k.get("configMapGenerator", [])}
aks_vols = {v["name"]: v for v in aks_ps.get("volumes", [])}
aks_mounts = {m["name"]: m["mountPath"] for m in aks_c.get("volumeMounts", [])}
check(bool(aks_job) and aks_k.get("namespace") == ak_ns
      and not [d for d in aks_docs if (d.get("metadata") or {}).get("namespace")],
      f"support links: the kustomization sets the namespace once ({ak_ns}, authentik's), no manifest names one")
check(aks_job.get("metadata", {}).get("name") == "authentik-tenant-settings"
      and (aks_job["metadata"].get("annotations") or {}).get("kustomize.toolkit.fluxcd.io/force") == "enabled"
      and "ttlSecondsAfterFinished" not in aks_job.get("spec", {}),
      "support links: one Job, re-created by Flux when its template changes (force), never garbage-collected (no TTL)")
check(aks_c.get("image") == release["identity"]["authentik"]["image"]
      and len(aks_ps.get("containers", [])) == 1 and not aks_ps.get("initContainers"),
      "support links: the Job runs authentik's own image, the release file's, by digest")
aks_psc, aks_csc = aks_ps.get("securityContext") or {}, aks_c.get("securityContext") or {}
check(aks_psc.get("runAsNonRoot") is True and aks_psc.get("seccompProfile") == {"type": "RuntimeDefault"}
      and aks_csc.get("allowPrivilegeEscalation") is False and aks_csc.get("readOnlyRootFilesystem") is True
      and aks_csc.get("capabilities") == {"drop": ["ALL"]}
      and aks_ps.get("automountServiceAccountToken") is False and aks_ps.get("restartPolicy") == "Never",
      "support links: the Job is restricted (non-root, RuntimeDefault, no escalation, no capabilities, read-only root, "
      "no service account token)")
check(has_requests(aks_c.get("resources")) and "memory" in (aks_c.get("resources", {}).get("limits") or {}),
      "support links: the Job requests CPU and memory and limits memory")
aks_cm_refs = {v["configMap"]["name"] for v in aks_vols.values() if "configMap" in v}
check(set(aks_gens) == aks_cm_refs and aks_gens
      and not (aks_k.get("generatorOptions") or {}).get("disableNameSuffixHash")
      and not any((g.get("options") or {}).get("disableNameSuffixHash") for g in aks_gens.values()),
      "support links: every generated ConfigMap is mounted by the Job, under a hashed name")
aks_files = {g["name"]: {Path(f.split("=", 1)[-1]) for f in g.get("files", [])} for g in aks_gens.values()}
aks_all = sorted(p for fs in aks_files.values() for p in fs)
check(bool(aks_all) and all((AKS / p).is_file() for p in aks_all)
      and not [p for p in aks_all if "${" in (AKS / p).read_text()],
      "support links: every file of the generated ConfigMaps exists, and none holds ${...}")
# Its own service account's token (blueprints/tenant-settings.yaml), as a
# file from its generated Secret, never akadmin's bootstrap token (ADR-0024):
# no key of authentik-config reaches the pod.
aks_tok = (aks_vols.get("token") or {}).get("secret") or {}
check(aks_tok.get("secretName") == "authentik-tenant-settings"
      and [i.get("key") for i in aks_tok.get("items", [])] == ["token"]
      and aks_mounts.get("token", "").startswith("/run/secrets/")
      and aks_env.get("TOKEN_FILE") == f"{aks_mounts.get('token')}/{(aks_tok.get('items') or [{}])[0].get('path')}"
      and not [e for e in aks_c.get("env", []) if "valueFrom" in e]
      and not [v for v in aks_vols.values() if (v.get("secret") or {}).get("secretName") == "authentik-config"],
      "tenant settings: the Job reads only its service account's token, as a file from authentik-tenant-settings, "
      "never akadmin's bootstrap token or a variable")
for env, keys in sorted(declared_keys.items()):
    check((ak_ns, "authentik-tenant-settings", "token") in keys,
          f"{env}: authentik-tenant-settings declares the token the tenant settings Job reads")
# The service account itself (blueprints/tenant-settings.yaml): a role with
# the two system settings permissions, the account holding it directly, and
# its API token, whose key the worker reads from the same Secret.
ts_bp = blueprints.get("blueprints/tenant-settings.yaml", {"entries": []})
ts_by = {(e["model"], e.get("state", "present")): e for e in ts_bp["entries"]}
ts_role = ts_by.get(("authentik_rbac.role", "present"), {})
ts_user = ts_by.get(("authentik_core.user", "present"), {})
ts_tok = ts_by.get(("authentik_core.token", "present"), {})
check(len(ts_by) == len(ts_bp["entries"]) == 3,
      "tenant settings: its blueprint declares a role, a service account and its token, nothing else")
check(ts_role.get("identifiers") == {"name": "mainbus-tenant-settings"}
      and sorted((ts_role.get("attrs") or {}).get("permissions") or [])
      == ["authentik_rbac.edit_system_settings", "authentik_rbac.view_system_settings"],
      "tenant settings: its role holds view_system_settings and edit_system_settings, nothing else")
check(ts_user.get("identifiers") == {"username": "mainbus-tenant-settings"}
      and (ts_user.get("attrs") or {}).get("roles") == [("!KeyOf", ts_role.get("id"))]
      and (ts_user.get("attrs") or {}).get("groups") == [],
      "tenant settings: the service account mainbus-tenant-settings holds that role alone, directly, in no group")
check(ts_tok.get("identifiers") == {"identifier": "mainbus-tenant-settings"}
      and (ts_tok.get("attrs") or {}).get("key") == ("!Env", "MAINBUS_TENANT_SETTINGS_TOKEN")
      and ts_tok["attrs"].get("intent") == "api" and ts_tok["attrs"].get("expiring") is False
      and ts_tok["attrs"].get("user") == ("!KeyOf", ts_user.get("id")),
      "tenant settings: the API token mainbus-tenant-settings (the key from the worker, non-expiring) is the "
      "service account's")
ts_worker = {e["name"]: e.get("valueFrom", {}).get("secretKeyRef") for e in ak_hr["worker"].get("env", [])}
check(ts_worker.get("MAINBUS_TENANT_SETTINGS_TOKEN") == {"name": "authentik-tenant-settings", "key": "token"}
      and "blueprints/tenant-settings.yaml" in generated.get("authentik-blueprints", {}).get("files", []),
      "tenant settings: the worker reads the token's key from authentik-tenant-settings and mounts the blueprint")
check("mainbus-tenant-settings" not in str(blueprints.get("blueprints/claims.yaml")),
      "tenant settings: the service account is not an operator name the groups claim trusts")
for env in ENVS:
    ts_gen = {(e["namespace"], e["name"]): e.get("data", {}) for e in generated_secrets(env)}
    ts_data = ts_gen.get((ak_ns, "authentik-tenant-settings"), {})
    check(set(ts_data) == {"token"} and ts_data["token"].get("generate") == "password"
          and ts_data["token"].get("length", 32) >= 32,
          f"{env}: the tenant settings token is generated (32+ letters and digits), never typed")
    hc = [(c.get("kind"), c.get("name"), c.get("namespace"))
          for c in cluster_spec(env, "authentik-secrets", substitute=False).get("healthChecks", [])]
    check(("Secret", "authentik-tenant-settings", ak_ns) in hc,
          f"{env}: authentik-secrets waits for authentik-tenant-settings before the worker that reads it")
# The link to the support repository is Forgejo's single sign-on start with the
# repository as redirect_to: Forgejo answers 404 to a person who is not signed
# in (REQUIRE_SIGNIN_VIEW stays false), and /user/oauth2/<source> starts the
# sign-in at once and returns the person to the path (measured on the lab). The
# source's name is the
# HelmRelease's SOURCE_NAME (it is in the redirect URI and must not change); it
# is read from there, so the copies in authentik's footer and in the UI cannot
# drift from it. Path only: each place prefixes its own host.
_fj_source_name = next((e.get("value") for sc in fj_sidecars for e in sc.get("env", [])
                        if e.get("name") == "SOURCE_NAME"), None)
SUPPORT_SIGNIN_PATH = (f"/user/oauth2/{_fj_source_name}?redirect_to="
                       + urllib.parse.quote(f"/{sup_env.get('ORG')}/{sup_env.get('REPO')}", safe=""))
check(_fj_source_name == "MainBus"
      and SUPPORT_SIGNIN_PATH == "/user/oauth2/MainBus?redirect_to=%2Fmainbus-support%2Fsupport",
      f"support links: the sign-on start is {SUPPORT_SIGNIN_PATH} (the login source's name from the Forgejo "
      f"HelmRelease's SOURCE_NAME, the support organisation and repository percent-encoded)")
check(aks_env.get("AUTHENTIK_URL") == "http://authentik-server",
      "support links: the Job talks to the chart's Service authentik-server in its own namespace, plain HTTP")
# The links: exactly the two of ADR-0025, the Forgejo one at Forgejo's root
# URL. authentik 2026.8.4 stores footer_links as a list of {name, href} and
# its settings form accepts http://, https:// and mailto: only
# (web/src/admin/admin-settings/AdminSettingsFooterLinks.ts).
if LV:
    try:
        aks_links = json.loads(resolve(str(aks_env.get("FOOTER_LINKS", ""))))
    except ValueError:
        aks_links = None
    aks_forgejo = fj["gitea"]["config"]["server"]["ROOT_URL"].rstrip("/") + SUPPORT_SIGNIN_PATH
    check(aks_links == [{"name": "Support: open a ticket in Forgejo", "href": aks_forgejo},
                        {"name": f"No account, or Forgejo down: {resolve('${support_email}')}",
                         "href": f"mailto:{resolve('${support_email}')}"}],
          f"support links: footer_links are the single sign-on start that returns to the support repository "
          f"({aks_forgejo}) and the fallback mail, in that order")
    check(isinstance(aks_links, list)
          and all(re.match(r"(https?://|mailto:)", lk.get("href", "")) for lk in aks_links),
          "support links: every href is http, https or mailto (authentik's footer link rule)")
# The script: Python (authentik's image has no curl), compiles, is what the
# Job runs, touches only the settings endpoint and the readiness probe, and
# PATCHes footer_links and impersonation alone (the latter off, ADR-0024).
aks_script_cm = next((n for n, fs in aks_files.items() if Path("tenant_settings.py") in fs), None)
aks_py = AKS / "tenant_settings.py"
aks_text = aks_py.read_text() if aks_py.exists() else ""
check(aks_py.exists() and subprocess.run([sys.executable, "-c", "import ast,sys; ast.parse(open(sys.argv[1]).read())",
                                          str(aks_py)], check=False).returncode == 0
      and aks_c.get("command") == ["python3", "-I", f"{aks_mounts.get('script', '?')}/tenant_settings.py"]
      and aks_vols.get("script", {}).get("configMap", {}).get("name") == aks_script_cm,
      "tenant settings: tenant_settings.py is valid Python and is what the Job runs (isolated mode)")
check(set(re.findall(r"\"(/(?:api|-)/[^\"]*)\"", aks_text)) == {"/-/health/ready/", "/api/v3/admin/settings/"}
      and set(re.findall(r"\"(GET|POST|PUT|PATCH|DELETE)\"", aks_text)) == {"GET", "PATCH"}
      and ("wanted = {\"footer_links\": wanted_links(), \"impersonation\": False, "
           "\"base_url\": wanted_base_url()}") in aks_text
      and "api(\"PATCH\", SETTINGS, changes)" in aks_text
      and "changes = {k: v for k, v in wanted.items() if settings.get(k) != v}" in aks_text,
      "tenant settings: tenant_settings.py reads the settings and PATCHes only footer_links, impersonation "
      "(off, ADR-0024) and base_url, and only those that differ")
# authentik's base URL (the system setting base_url, required since authentik
# 2026.11): authentik's own Ingress host, the same value in two places. authentik
# seeds it from AUTHENTIK_WEB__BASE_URL (the chart's authentik.web.base_url)
# while it is empty, and since 2026.11 does not start without it (an automated
# install with no AUTHENTIK_WEB__BASE_URL fails); the Job sets it back when it
# differs. No trailing slash: authentik strips it.
if LV:
    ak_base = f"https://{ak_host}"
    check(resolve(str(aks_env.get("BASE_URL", ""))) == ak_base
          and resolve(str((ak_hr["authentik"].get("web") or {}).get("base_url", ""))) == ak_base
          and set(ak_hr["authentik"].get("web") or {}) == {"base_url", "workers"},  # workers: the connection budget
          f"tenant settings: authentik's base URL is its Ingress host ({ak_base}), in the Job's BASE_URL and in the "
          "chart's authentik.web.base_url")
check(not [ln for ln in aks_text.splitlines() if re.search(r"\b(print|log)\(", ln) and re.search(r"\btoken\b", ln)],
      "tenant settings: tenant_settings.py never prints the token")
aks_text_files = [p for p in AKS.rglob("*") if p.is_file()] + [FLUX / e / "authentik-support.yaml"
                                                                for e in ENVS]
check(not [p for p in aks_text_files if p.exists() and re.search("[\u2013\u2014]", p.read_text())],
      "support links: no en or em dashes in its files")
for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    f = env_dir / "authentik-support.yaml"
    ks = substituted(f)[0] if f.exists() else {}
    sspec = ks.get("spec", {})
    check(ks.get("kind") == "Kustomization" and sspec.get("path") == "./platform/authentik/support"
          and [d["name"] for d in sspec.get("dependsOn", [])] == ["authentik"]
          and sspec.get("wait") is True and sspec.get("prune") is True
          and (sspec.get("postBuild") or {}) == SUBSTITUTE_FROM
          and "authentik-support.yaml" in yaml.safe_load((env_dir / "kustomization.yaml").read_text())["resources"],
          f"{env_dir.name}: authentik-support applies platform/authentik/support after authentik, with the "
          "environment's variables, and waits for the Job")
    check(int(str(sspec.get("timeout", "0m")).rstrip("m") or 0) * 60
          > aks_job.get("spec", {}).get("activeDeadlineSeconds", 10**6),
          f"{env_dir.name}: authentik-support waits longer than the Job may run (activeDeadlineSeconds)")
# <<< Support links on authentik's login page <<<

# >>> VPN: wg-portal (ADR-0026, platform/wg-portal/README.md) >>>
# One pod with kernel WireGuard: NET_ADMIN and nothing else, forwarding on in
# its own network namespace only, a UDP LoadBalancer at vpn_ip, sign-in
# through authentik by group, its database on the platform database, generated secrets, the
# wireguard module on every node, and the operator's peer created by `mainbus up`
# through the Kubernetes API (never through the VPN-only ingress).
WGP = ROOT / "platform/wg-portal"
WGP_NS = "mainbus-vpn"
wgp_rel = release.get("vpn", {}).get("wg_portal", {})
check(wgp_rel.get("manifests_dir") == "wg-portal"
      and re.fullmatch(r"ghcr\.io/h44z/wg-portal:v2\.\d+\.\d+@sha256:[0-9a-f]{64}", str(wgp_rel.get("image"))) is not None
      and str(wgp_rel.get("image", "")).split("@")[0].endswith(":" + str(wgp_rel.get("version"))),
      "release file pins wg-portal v2 by digest (vpn.wg_portal, manifests_dir wg-portal)")
check(WGP_NS in ns_defined, f"namespace {WGP_NS} is defined in platform/namespaces")
wgp_k = yaml.safe_load((WGP / "kustomization.yaml").read_text()) if (WGP / "kustomization.yaml").exists() else {}
wgp_docs = [d for r in wgp_k.get("resources", []) if (WGP / r).is_file()
            for d in yaml.safe_load_all((WGP / r).read_text()) if d]
check(bool(wgp_docs) and all((d.get("metadata") or {}).get("namespace") == WGP_NS for d in wgp_docs),
      f"platform/wg-portal: every object is in {WGP_NS}")


def wgp_kind(kind):
    return [d for d in wgp_docs if d.get("kind") == kind]


wgp_dep = (wgp_kind("Deployment") or [{}])[0]
wgp_ps = pod_spec(wgp_dep) if wgp_dep else {}
wgp_inits = {c["name"]: c for c in wgp_ps.get("initContainers", [])}
wgp_main = next((c for c in wgp_ps.get("containers", []) if c["name"] == "wg-portal"), {})
wgp_all = [*wgp_inits.values(), *wgp_ps.get("containers", [])]
check(wgp_main.get("image") == wgp_rel.get("image") and all(c.get("image") == wgp_rel.get("image") for c in wgp_all),
      "wg-portal and its init containers run the release file's image")
check(wgp_dep.get("spec", {}).get("replicas") == 1 and wgp_dep["spec"].get("strategy", {}).get("type") == "Recreate",
      "wg-portal: one replica, Recreate (one WireGuard endpoint, kernel state in one pod)")
NET_ADMIN_ONLY = {"drop": ["ALL"], "add": ["NET_ADMIN"]}
check(not wgp_ps.get("hostNetwork") and not wgp_ps.get("hostPID") and not wgp_ps.get("hostIPC")
      and wgp_ps.get("automountServiceAccountToken") is False,
      "wg-portal: no host network, PID or IPC, no service account token")
check(bool(wgp_all) and not [c["name"] for c in wgp_all if (c.get("securityContext") or {}).get("privileged")]
      and all((c.get("securityContext") or {}).get("allowPrivilegeEscalation") is False for c in wgp_all),
      "wg-portal: no privileged container, no privilege escalation")
check((wgp_main.get("securityContext") or {}).get("capabilities") == NET_ADMIN_ONLY
      and (wgp_inits.get("firewall", {}).get("securityContext") or {}).get("capabilities") == NET_ADMIN_ONLY
      and (wgp_inits.get("wait-for-database", {}).get("securityContext") or {}).get("capabilities") == {"drop": ["ALL"]},
      "wg-portal: NET_ADMIN only, for the WireGuard interface and the firewall; the database wait has none")
check(all((c.get("securityContext") or {}).get("readOnlyRootFilesystem") is True for c in wgp_all)
      and (wgp_ps.get("securityContext") or {}).get("seccompProfile") == {"type": "RuntimeDefault"},
      "wg-portal: read-only root file systems, RuntimeDefault seccomp")
check((wgp_ps.get("securityContext") or {}).get("sysctls") == [{"name": "net.ipv4.ip_forward", "value": "1"}],
      "wg-portal: IPv4 forwarding in the pod's own network namespace (sysctls), nothing else")
check(bool(wgp_all) and all(has_requests(c.get("resources")) and "memory" in ((c.get("resources") or {}).get("limits") or {})
                            and "cpu" not in ((c.get("resources") or {}).get("limits") or {}) for c in wgp_all),
      "wg-portal: CPU and memory requests and a memory limit on every container, no CPU limit")
# Fast replacement (platform/wg-portal/README.md, "When the pod's node dies"): the pod is
# replaced after a lost node as fast as CloudNativePG's operator is, by its own tolerations (the
# cluster default is rke2_server_pod_eviction_seconds, 60 s), and comes back as soon as it
# answers. A readiness that is quicker to turn ready must not be quicker to turn unready: a pod
# that leaves the Service takes the tunnel with it though only the web UI was slow.
_wgp_tol = [{"key": k, "operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 10}
            for k in ("node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable")]
_cnpg_tol = _hr_values_early("platform/cnpg/helmrelease.yaml").get("tolerations")
check(wgp_ps.get("tolerations") == _wgp_tol and _cnpg_tol == _wgp_tol,
      "wg-portal: leaves a NotReady or unreachable node after 10 s (tolerationSeconds, both taints), the form and the "
      "value CloudNativePG's operator uses, not the cluster's 60 s")
_wgp_sprobe = wgp_main.get("startupProbe") or {}
_wgp_rprobe = wgp_main.get("readinessProbe") or {}
check(_wgp_sprobe.get("periodSeconds") == 1 and _wgp_sprobe.get("failureThreshold") == 300
      and (_wgp_sprobe.get("httpGet") or {}) == {"path": "/app/", "port": "http"},
      "wg-portal: the startup probe asks every second and still allows 300 s for the start (1 s x 300)")
check(_wgp_rprobe.get("periodSeconds") == 2 and _wgp_rprobe.get("failureThreshold") == 15
      and (_wgp_rprobe.get("httpGet") or {}) == {"path": "/app/", "port": "http"},
      "wg-portal: the readiness probe asks every 2 s but turns unready only after 15 failures in a row: "
      "30 s for failures that return at once, as before (10 s x 3), longer (about 75 s) for a hanging /app/")
# Placement, as Forgejo's and authentik's: soft, so the pod is never left Pending.
_wgp_aff = wgp_ps.get("affinity") or {}
check(set(_wgp_aff) == {"podAntiAffinity"} and set(_wgp_aff["podAntiAffinity"]) == {
          "preferredDuringSchedulingIgnoredDuringExecution"}
      and _wgp_aff["podAntiAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"] == [
          {"weight": 100, "podAffinityTerm": {
              "topologyKey": "kubernetes.io/hostname", "namespaces": ["mainbus-db"],
              "labelSelector": {"matchLabels": {"cnpg.io/cluster": "platform", "cnpg.io/instanceRole": "primary"}}}}],
      "wg-portal: a preferred (soft) anti-affinity against the platform database's primary by hostname, weight 100, "
      "nothing required")
# The image is on every server before a failover needs it: the role pulls the release file's pin (the image
# every container above runs) with RKE2's own crictl, once the node is as it will run (tests/rke2_server runs it
# on a stub crictl).
def _flat(t):
    return " ".join(t.split())


_wgp_pull = _flat((RKE2_ROLE / "tasks/wg_portal_image.yml").read_text())
check(rke2_vars.get("rke2_server_wg_portal_image") == "{{ release.vpn.wg_portal.image }}"
      and "{{ rke2_server_crictl }} pull {{ rke2_server_wg_portal_image }}" in _wgp_pull
      and "failed_when: false" in _wgp_pull
      and rke2_main.rstrip().endswith("ansible.builtin.include_tasks: wg_portal_image.yml")
      and rke2_main.find("include_tasks: restart.yml") < rke2_main.find("include_tasks: wg_portal_image.yml"),
      "every RKE2 server pulls the release file's wg-portal image (by digest) at the end of the role, so a failover "
      "does not wait for a registry")
check("timeout {{ rke2_server_wg_portal_image_pull_timeout }} {{ rke2_server_crictl }} pull" in _wgp_pull
      and isinstance((yaml.safe_load((RKE2_ROLE / "defaults/main.yml").read_text()) or {}).get(
          "rke2_server_wg_portal_image_pull_timeout"), int)
      and "three attempts" in (RKE2_ROLE / "defaults/main.yml").read_text()
      and "three attempts" in _wgp_pull,
      "the image pull is cut off by a timeout (crictl pull has none of its own), and the retries are said to be "
      "tries after the first (2 means three attempts)")
# What the pod's replacement costs is written for both triggers (README, "When the pod's node dies"): a node that
# sends no heartbeats (45 s, then 10 s) and a kubelet that reports itself NotReady (at once, then 10 s: a
# container runtime down, or an rke2-server restart by mainbus up), and for both states of the old pod: cut off
# from the database, and still reaching it (two processes on one database).
WGP_DEPLOY_TEXT = re.sub(r"^\s*#\s?", "", (ROOT / "platform/wg-portal/deployment.yaml").read_text(), flags=re.M)
_wgp_readme = _flat((ROOT / "platform/wg-portal/README.md").read_text())
_wgp_price = _wgp_readme[_wgp_readme.index("**The price: a node that is NotReady"):].split(" ## ", 1)[0]
check("No heartbeats." in _wgp_price and "The kubelet says so itself." in _wgp_price
      and "container runtime is down" in _wgp_price
      and "no grace period of 45 to 50 s" in _wgp_price,
      "wg-portal README: the price names both ways a node is noticed, silence and a kubelet that reports NotReady")
check("The old pod is cut off from the database." in _wgp_price and "The old pod still reaches the database." in _wgp_price
      and "two wg-portal processes on one database" in _wgp_price
      and "keeps the tunnel of a leaver" in _wgp_price,
      "wg-portal README: the price states the old pod that still reaches the database, not only the one cut off")
check("only if the node stayed NotReady past 10 s after the controller manager's" not in _wgp_readme
      and "kubelet reports the node NotReady for more than 10 s, or if the node is silent past the grace period"
      in _wgp_readme and "is not a planned move" in _wgp_readme
      and "a node that is only cut off" not in _wgp_readme,
      "wg-portal README: an rke2-server restart by mainbus up moves the pod on a NotReady report of more than 10 s "
      "or on silence past the grace plus 10 s, not only the second")
check("about 15 x 5 = 75 s" in _wgp_readme and "an upper bound" in _wgp_readme
      and "about 15 x 5 s = 75 s" in _flat(WGP_DEPLOY_TEXT) and "by at most about 7 s" in _flat(WGP_DEPLOY_TEXT)
      and "about 7.5 s on average" not in _wgp_readme and "same 30 s" not in _wgp_readme,
      "wg-portal: the unready time is 30 s only for fast failures (75 s for a hanging /app/) and the readiness "
      "saving is an upper bound, in the README and the Deployment's comment")
check("not one in three" not in WGP_DEPLOY_TEXT,
      "wg-portal: the anti-affinity comment is worded without 'not one in three'")
# The cluster-wide timing is not touched for this: one place, the API server's default
# tolerations, which are not shortened, and no node-monitor-grace-period anywhere.
check(not [p.name for p in (RKE2_ROLE / "templates").glob("*.j2") if "node-monitor-grace-period" in p.read_text()]
      and "node-monitor-grace-period" not in (RKE2_ROLE / "vars/main.yml").read_text()
      and "node-monitor-grace-period" not in (RKE2_ROLE / "defaults/main.yml").read_text(),
      "the controller manager's node-monitor-grace-period is not set: a lost node is still noticed after the "
      "cluster's default, only wg-portal leaves it sooner")
# The firewall: masquerade out of eth0, and from VPN clients only DNS and
# HTTPS into the service range the peers route (the operator role's
# AllowedIPs), plus HTTP to traefik-vpn alone (Traefik's web entrypoint,
# which only redirects to HTTPS), everything else dropped.
vop_defaults_path = ROOT / "ansible/roles/vpn_operator_peer/defaults/main.yml"
vop_defaults = yaml.safe_load(vop_defaults_path.read_text()) if vop_defaults_path.exists() else {}
fw_text = " ".join(wgp_inits.get("firewall", {}).get("command", []) + wgp_inits.get("firewall", {}).get("args", []))
# Both read the service CIDR: the peers' AllowedIPs mainbus_service_cidr
# (Ansible), the firewall ${service_cidr} (Flux), one value.
allowed = vop_defaults.get("vpn_operator_peer_allowed_ips") or ["?"]
fw_accepts = set(re.findall(r"iptables -A FORWARD -i wg\+ (.*?) -j ACCEPT", fw_text))
check(allowed == ["{{ mainbus_service_cidr }}"]
      and "POSTROUTING -o eth0 -j MASQUERADE" in fw_text and "iptables -A FORWARD -i wg+ -j DROP;" in fw_text
      and fw_accepts == {f"-d ${{service_cidr}} -p {p} --dport {port}"
                         for p, port in (("udp", 53), ("tcp", 53), ("tcp", 443))}
      | {"-d ${traefik_vpn_ip}/32 -p tcp --dport 80"}
      and fw_text.rfind("-j ACCEPT") < fw_text.find("iptables -A FORWARD -i wg+ -j DROP"),
      f"wg-portal firewall: masquerade out of eth0; clients reach only DNS and 443 in the service CIDR the peers "
      f"route ({allowed}) and 80 at traefik-vpn, the rest is dropped")
# The pod's own ports (INPUT) are not forwarded traffic, so the rules above
# do not reach them: the metrics port, which lists every peer's name and
# owner, is dropped from the VPN's interfaces, and nothing else is touched
# there (the web UI, ICMP). Measured with the pinned image
# (platform/wg-portal/README.md, "How it works").
fw_input = re.findall(r"iptables -A INPUT (.*?);", fw_text)
check(fw_input == ["-i wg+ -p tcp --dport 8787 -j DROP"] and "iptables -F INPUT;" in fw_text
      and fw_text.find("iptables -F INPUT;") < fw_text.find("iptables -A INPUT"),
      "wg-portal firewall: the metrics port 8787 is dropped from wg+ (INPUT, flushed first), the only INPUT rule")
check(all(NETS[env]["traefik_vpn"] in NETS[env]["service"] for env in ENVS),
      "the peers route traefik-vpn's address (AllowedIPs), so http:// reaches the firewall's port 80 rule")
_wgp_start = ((_wgp_cfg or {}).get("advanced") or {}).get("start_cidr_v4")
check(_wgp_start == "${vpn_peer_cidr}",
      f"wg-portal gives peers the environment's vpn.peer_cidr (${{vpn_peer_cidr}}, {_wgp_start})")
# The UDP endpoint: its own LoadBalancer address from environment.yml.
wgp_svcs = {s["metadata"]["name"]: s for s in wgp_kind("Service")}
wg_lb = [s for s in wgp_svcs.values() if s["spec"].get("type") == "LoadBalancer"]
sel = (wgp_dep.get("spec", {}).get("selector") or {}).get("matchLabels") or {}
check(len(wg_lb) == 1 and (wg_lb[0]["metadata"].get("annotations") or {}).get("kube-vip.io/loadbalancerIPs") == "${vpn_ip}"
      and [(p.get("protocol"), p.get("port")) for p in wg_lb[0]["spec"]["ports"]] == [("UDP", 51820)]
      and wg_lb[0]["spec"].get("selector") == sel,
      "wg-portal: one LoadBalancer Service, UDP 51820 only, at ${vpn_ip}")
for env in ENVS:
    check("vpn_ip" in FLUX_VARS[env], f"{env}: loadbalancer.addresses has vpn (Flux variable vpn_ip)")
    # What clients connect to is its own setting (a cloud provider layer may
    # put a floating IP or a load balancer in front): host:port.
    _ep = str((env_file(env)["all"]["vars"]["mainbus_env"].get("vpn") or {}).get("endpoint", ""))
    check(re.fullmatch(r"[A-Za-z0-9.-]+:\d{1,5}", _ep) is not None and 0 < int(_ep.rsplit(":", 1)[1]) < 65536,
          f"{env}: vpn.endpoint is host:port ({_ep})")
# The web UI: a platform Ingress whose entrypoint is the exposure variable
# (default vpn; the exposure map is ADR-0026's environment.yml setting).
wgp_ing = (wgp_kind("Ingress") or [{}])[0]
wgp_cfg_text = (WGP / "config.yaml").read_text() if (WGP / "config.yaml").exists() else ""
wgp_cfg = yaml.safe_load(wgp_cfg_text) or {} if wgp_cfg_text else {}
wgp_host = str((wgp_cfg.get("web") or {}).get("external_url", "")).removeprefix("https://")
check((wgp_ing.get("metadata", {}).get("annotations") or {}).get("traefik.ingress.kubernetes.io/router.entrypoints")
      == "${wg_portal_entrypoints}",
      "wg-portal Ingress: entrypoints from exposure.wg_portal (${wg_portal_entrypoints})")
check(wgp_host == "${wg_portal_host}" and [r["host"] for r in wgp_ing.get("spec", {}).get("rules", [])] == [wgp_host]
      and wgp_ing["spec"]["tls"][0]["hosts"] == [wgp_host],
      "wg-portal Ingress and its certificate serve external_url's host (${wg_portal_host})")
wgp_cmg = {g["name"]: g for g in wgp_k.get("configMapGenerator", [])}
check(list(wgp_cmg) == ["wg-portal-settings"] and wgp_cmg["wg-portal-settings"].get("files") == ["config.yaml"]
      and not (wgp_k.get("generatorOptions") or {}).get("disableNameSuffixHash"),
      "wg-portal: config.yaml is a generated ConfigMap with a hashed name, so a change restarts the pod")
# Its configuration: authentik (OIDC) with group-based access and admin, self
# service for users, Postgres, no ping checks (no NET_RAW), IPv4 only.
oidc = ((wgp_cfg.get("auth") or {}).get("oidc") or [{}])
p0 = oidc[0]
# The blueprints' OAuth2 providers by name (the name providers is reused above).
ak_providers = {e["identifiers"]["name"]: e for doc in blueprints.values() for e in doc["entries"]
                if e["model"] == "authentik_providers_oauth2.oauth2provider"}
wgp_bp = ak_providers.get("wg-portal", {}).get("attrs", {})
wgp_app = next((s for s, a in applications.items()
                if a.get("provider") == ("!KeyOf", ak_providers.get("wg-portal", {}).get("id"))), None)
if LV:
    check(len(oidc) == 1 and p0.get("base_url") == f"https://${{authentik_host}}/application/o/{wgp_app}/"
          and resolve("${authentik_host}") == ak_host and p0.get("client_id") == wgp_bp.get("client_id"),
          f"wg-portal signs in at its authentik application's issuer ({wgp_app}) with the blueprint's client ID")
check("client_secret: $${WG_PORTAL_OIDC_CLIENT_SECRET}" in wgp_cfg_text
      and any(e["name"] == "WG_PORTAL_OIDC_CLIENT_SECRET" and "secretKeyRef" in (e.get("valueFrom") or {})
              for e in wgp_main.get("env", [])),
      "wg-portal reads its client secret from the environment (wg-portal-config), never from the ConfigMap")
check([u["url"] for u in wgp_bp.get("redirect_uris", [])]
      == [f"https://{wgp_host}/api/v0/auth/login/{p0.get('provider_name')}/callback"]
      and wgp_bp.get("client_type") == "confidential" and "authorization_code" in (wgp_bp.get("grant_types") or [])
      and wgp_bp.get("client_secret") == ("!Env", "MAINBUS_WG_PORTAL_CLIENT_SECRET"),
      "wg-portal's blueprint: confidential, redirect URI external_url/api/v0/auth/login/<provider>/callback")
check(any(e["name"] == "MAINBUS_WG_PORTAL_CLIENT_SECRET"
          and e["valueFrom"]["secretKeyRef"] == {"name": "authentik-client-wg-portal", "key": "client-secret"}
          for e in ak_hr["worker"].get("env", [])),
      "the authentik worker reads wg-portal's client secret from authentik-client-wg-portal")
check(set(p0.get("allowed_user_groups") or []) == {"mainbus-vpn-users", "mainbus-admins", "customer-admins"}
      and (p0.get("field_map") or {}).get("user_groups") == "groups"
      and (p0.get("admin_mapping") or {}).get("admin_group_regex") == "^(mainbus-admins|customer-admins)\\z",
      "wg-portal's own configuration: allowed groups are the leavers job's groups, mainbus-admins and customer-admins are its admins")
# wg-portal v2.3.1 sends exactly extra_scopes as the scope: an empty list
# asked authentik for openid alone, so no email claim came back and every authentik
# sign-in failed with "empty user identifier". The claims
# its field_map reads need their scopes: email for the identifier, profile
# for name and groups.
_needed = {"email": {"email"}, "name": {"profile"}, "groups": {"profile"}}
_scopes = set(p0.get("extra_scopes") or [])
check("openid" in _scopes
      and all(_needed.get(claim, set()) <= _scopes for claim in (p0.get("field_map") or {}).values()),
      f"wg-portal requests the scopes its field_map needs (openid, email, profile) {sorted(_scopes)}")
check("mainbus-vpn-users" in authentik_groups, "authentik group mainbus-vpn-users is declared by a blueprint")
# Who signs in to the VPN portal (the
# second one of that day, ADR-0026's second amendment): users are born from a
# sign-in through authentik (an administrator's, as that person, once) and an
# administrator gives them their peers, so the policy admits exactly the three
# groups. Without mainbus-vpn-users that first sign-in is refused and the
# person has to be created in wg-portal by hand, as a local "db" user with a
# local password.
wgp_policy = [e for doc in blueprints.values() for e in doc["entries"]
              if e["model"] == "authentik_policies_expression.expressionpolicy"
              and e["identifiers"].get("name") == "mainbus-wg-portal-access"
              and set(re.findall(r'"([^"]+)"', str(e.get("attrs", {}).get("expression", ""))))
              == {"mainbus-vpn-users", "mainbus-admins", "customer-admins"}]
wgp_bind = [e for doc in blueprints.values() for e in doc["entries"] if e["model"] == "authentik_policies.policybinding"
            and wgp_policy and e["identifiers"].get("policy") == ("!KeyOf", wgp_policy[0].get("id"))]
check(len(wgp_policy) == 1 and len(wgp_bind) == 1 and wgp_app is not None
      and wgp_bind[0]["identifiers"].get("target") == ("!KeyOf", next(
          (e.get("id") for doc in blueprints.values() for e in doc["entries"]
           if e["model"] == "authentik_core.application" and e["identifiers"].get("slug") == wgp_app), None)),
      "authentik: the wg-portal application is bound to a policy that admits its three groups only "
      "(mainbus-vpn-users too: the person's first sign-in, by an administrator, is what creates their wg-portal user without a local password)")
# No human authentik user is created by automation (ADR-0024):
# a blueprint may declare only a service account of one of
# MainBus's own jobs, listed here, with no password, no groups and roles
# only from the same blueprint.
# Each with the exact global permissions of its role (authentik 2026.8.4
# codenames, unchanged in 2026.11.0: authentik/core/models.py,
# authentik/rbac/models.py SystemPermission). The tenant settings Job reads and
# PATCHes /api/v3/admin/settings/, which checks view_system_settings on GET and
# edit_system_settings otherwise (SettingsView.get_permissions,
# authentik/admin/api/settings.py since 2026.11).
SERVICE_ACCOUNTS = {
    ("blueprints/vpn-leavers.yaml", "mainbus-vpn-leavers"):
        {"authentik_core.view_user", "authentik_core.view_group"},
    ("blueprints/tenant-settings.yaml", "mainbus-tenant-settings"):
        {"authentik_rbac.view_system_settings", "authentik_rbac.edit_system_settings"},
}
bp_users = [(bp, e) for bp, doc in blueprints.items() for e in doc["entries"] if e["model"] == "authentik_core.user"]
check(bp_users and {(bp, e["identifiers"].get("username")) for bp, e in bp_users} == set(SERVICE_ACCOUNTS)
      and all(set(e["identifiers"]) == {"username"} for _, e in bp_users),
      f"authentik: the only users a blueprint declares are the listed service accounts "
      f"({sorted((bp, e['identifiers']) for bp, e in bp_users)})")
for bp, e in bp_users:
    a = e.get("attrs") or {}
    bp_role_ids = {x.get("id") for x in blueprints[bp]["entries"] if x["model"] == "authentik_rbac.role"}
    check(a.get("type") == "service_account" and a.get("path") == "goauthentik.io/service-accounts"
          and a.get("groups") == [] and e.get("state", "present") == "present"
          and not {"password", "password_hash", "permissions", "email", "is_active"} & set(a)
          and "permissions" not in e
          and all(isinstance(r, tuple) and r[0] == "!KeyOf" and r[1] in bp_role_ids for r in a.get("roles", [])),
          f"authentik: {e['identifiers']['username']} ({bp}) is a service account (no password, authentik's "
          "service account path), in no group (pinned empty), with roles only from its own blueprint")
wgp_core, wgp_adv, wgp_stats = (wgp_cfg.get(k) or {} for k in ("core", "advanced", "statistics"))
check(wgp_core.get("self_provisioning_allowed") is False and wgp_core.get("import_existing") is False
      and wgp_stats.get("use_ping_checks") is False and wgp_adv.get("use_ip_v6") is False
      and (wgp_cfg.get("database") or {}).get("type") == "postgres" and "dsn" not in (wgp_cfg.get("database") or {}),
      "wg-portal: self provisioning off (a signed-in user views and downloads their own peers; only an administrator "
      "creates, changes or deletes one, which the expiry rule and the address pool depend on), Postgres (DSN from the "
      "Secret), no ping checks, IPv4 only")
check(p0.get("registration_enabled") is True,
      "wg-portal: registration_enabled stays true: a person's first sign-in through authentik is what creates their "
      "wg-portal user (source oauth, no local password); with it off the sign-in is refused (\"registration disabled, "
      "cannot create missing user\") and the only way to make a user is the form, a local password")
wgp_env = {e["name"]: e for e in wgp_main.get("env", [])}
WGP_SECRET_ENV = ("WG_PORTAL_CORE_ADMIN_PASSWORD", "WG_PORTAL_CORE_ADMIN_API_TOKEN", "WG_PORTAL_WEB_SESSION_SECRET",
                  "WG_PORTAL_WEB_CSRF_SECRET", "WG_PORTAL_DATABASE_DSN", "WG_PORTAL_DATABASE_ENCRYPTION_PASSPHRASE",
                  "WG_PORTAL_OIDC_CLIENT_SECRET")
check(all("secretKeyRef" in (wgp_env.get(n, {}).get("valueFrom") or {}) for n in WGP_SECRET_ENV)
      and not [k for k in ("password", "secret", "token", "passphrase", "dsn")
               if re.search(rf"^\s*\w*{k}\w*:\s*\S", wgp_cfg_text.replace("client_secret: $${", ""), re.M | re.I)],
      "wg-portal: every secret comes from a generated Secret as a variable; config.yaml holds none")
# Generated secrets: the database role, the client secret on both sides, the
# break-glass admin for people, and what the pod reads.
for env_dir in ENV_DIRS:
    gen = {(e["namespace"], e["name"]): e.get("data", {}) for e in generated_secrets(env_dir.name)}
    cfg = gen.get((WGP_NS, "wg-portal-config"), {})
    adm = gen.get((WGP_NS, "wg-portal-admin"), {})
    check(set(adm) == {"username", "password", "api-token"}
          and "password" in gen.get(("mainbus-db", "db-wgportal"), {})
          and "client-secret" in gen.get(("mainbus-authentik", "authentik-client-wg-portal"), {})
          and cfg.get("oidc-client-secret") == {"template": "${mainbus-authentik/authentik-client-wg-portal/client-secret}"}
          and cfg.get("admin-password") == {"template": f"${{{WGP_NS}/wg-portal-admin/password}}"}
          and cfg.get("admin-api-token") == {"template": f"${{{WGP_NS}/wg-portal-admin/api-token}}"}
          and "${mainbus-db/db-wgportal/password}@platform-rw.mainbus-db.svc:5432/wgportal"
          in str(cfg.get("database-dsn", {}).get("template"))
          and {"session-secret", "csrf-secret", "encryption-passphrase"} <= set(cfg),
          f"{env_dir.name}: wg-portal's generated secrets are declared (role, client secret, admin, config)")
# The platform database: role and database, as for Vaultwarden.
ref_cluster = yaml.safe_load((ROOT / "platform/db/cluster.yaml").read_text())
# Grafana's: the role's password, and what Grafana reads, generated together.
for env_dir in ENV_DIRS:
    gen = {(e["namespace"], e["name"]): e.get("data", {}) for e in generated_secrets(env_dir.name)}
    gcfg = gen.get(("mainbus-monitoring", "grafana-config"), {})
    check("password" in gen.get(("mainbus-db", "db-grafana"), {})
          and gcfg.get("database-password") == {"template": "${mainbus-db/db-grafana/password}"}
          and gcfg.get("secret-key", {}).get("generate") == "password",
          f"{env_dir.name}: Grafana's generated secrets are declared (role, database password, secret key)")
_gf_refdb = ROOT / "platform/db/db-grafana.yaml"
_gf_refdbd = yaml.safe_load(_gf_refdb.read_text()) if _gf_refdb.exists() else {}
check({r["name"]: r for r in ref_cluster["spec"]["managed"]["roles"]}.get("grafana", {}).get("passwordSecret")
      == {"name": "db-grafana"}
      and _gf_refdbd.get("spec", {}).get("owner") == "grafana" and _gf_refdbd["spec"].get("name") == "grafana"
      and _gf_refdbd["spec"].get("databaseReclaimPolicy") == "retain"
      and "db-grafana.yaml" in yaml.safe_load((ROOT / "platform/db/kustomization.yaml").read_text())["resources"],
      "The platform database: role grafana (password from db-grafana) owns database grafana, retained")
ref_roles = {r["name"]: r for r in ref_cluster["spec"]["managed"]["roles"]}
ref_db = ROOT / "platform/db/db-wgportal.yaml"
ref_dbd = yaml.safe_load(ref_db.read_text()) if ref_db.exists() else {}
check(ref_roles.get("wgportal", {}).get("passwordSecret") == {"name": "db-wgportal"}
      and ref_dbd.get("spec", {}).get("owner") == "wgportal" and ref_dbd["spec"].get("name") == "wgportal"
      and ref_dbd["spec"].get("databaseReclaimPolicy") == "retain"
      and "db-wgportal.yaml" in yaml.safe_load((ROOT / "platform/db/kustomization.yaml").read_text())["resources"],
      "The platform database: role wgportal (password from db-wgportal) owns database wgportal, retained")
# NetworkPolicy: WireGuard from anywhere, the UI from Traefik, metrics from
# monitoring; egress only to DNS, Traefik, the platform database and the Mail Relay.
wgp_np = (wgp_kind("NetworkPolicy") or [{}])[0]
wgp_np_in = wgp_np.get("spec", {}).get("ingress", [])
wgp_np_out = wgp_np.get("spec", {}).get("egress", [])
check(set(wgp_np.get("spec", {}).get("policyTypes", [])) == {"Ingress", "Egress"}
      and wgp_np["spec"].get("podSelector") == {"matchLabels": sel}
      and any(not r.get("from") and r.get("ports") == [{"protocol": "UDP", "port": 51820}] for r in wgp_np_in)
      and [r.get("ports") for r in wgp_np_in if not r.get("from")]
      == [[{"protocol": "UDP", "port": 51820}], [{"protocol": "TCP", "port": 8787}]]
      and all(r.get("from") for r in wgp_np_in if r.get("ports") not in
              ([{"protocol": "UDP", "port": 51820}], [{"protocol": "TCP", "port": 8787}])),
      "wg-portal NetworkPolicy: UDP 51820 and the metrics port 8787 (Alloy, on the host network) from anywhere, "
      "everything else only from named sources")
out_ns = sorted({x.get("namespaceSelector", {}).get("matchLabels", {}).get("kubernetes.io/metadata.name")
                 for r in wgp_np_out for x in r.get("to", [])})
check(out_ns == sorted({"kube-system", "mainbus-db", "mainbus-mail-relay", "mainbus-vpn-dns"})
      and all(r.get("to") for r in wgp_np_out),
      f"wg-portal NetworkPolicy: egress only to kube-system (DNS, Traefik), the platform database, the Mail Relay "
      f"and the VPN resolver {out_ns}")
# Flux: secrets, certificate, then the component after the platform database and authentik.
for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    env = env_dir.name
    eks = {doc["metadata"]["name"]: doc for fk in sorted(env_dir.glob("*.yaml")) for doc in substituted(fk)
           if isinstance(doc, dict) and doc.get("kind") == "Kustomization" and "spec" in doc}
    w, ws = eks.get("wg-portal", {}).get("spec", {}), eks.get("wg-portal-secrets", {}).get("spec", {})
    check(w.get("path") == "./platform/wg-portal" and w.get("wait") is True
          and {"namespaces", "wg-portal-secrets", "wg-portal-certificate", "db", "authentik"}
          <= {d["name"] for d in w.get("dependsOn", [])},
          f"{env}: wg-portal waits for its secrets, certificate, the platform database and authentik")
    check(ws.get("path") == f"./clusters/{env}/secrets/wg-portal"
          and {(h["name"], h["namespace"]) for h in ws.get("healthChecks", [])}
          == {("wg-portal-admin", WGP_NS), ("wg-portal-config", WGP_NS)},
          f"{env}: wg-portal-secrets health-checks wg-portal-admin and wg-portal-config")
    aks = eks.get("authentik-secrets", {}).get("spec", {})
    check({"name": "authentik-client-wg-portal", "namespace": "mainbus-authentik", "apiVersion": "v1", "kind": "Secret"}
          in aks.get("healthChecks", []),
          f"{env}: authentik-secrets health-checks authentik-client-wg-portal")
    # Alloy scrapes wg-portal after the monitoring stack and the VPN; the VPN never waits for monitoring.
    wm = eks.get("wg-portal-monitoring", {}).get("spec", {})
    check(wm.get("path") == "./platform/wg-portal/monitoring"
          and sorted(d["name"] for d in wm.get("dependsOn", [])) == ["monitoring-metrics", "wg-portal"]
          and not {"monitoring-metrics", "wg-portal-monitoring"} & {d["name"] for d in w.get("dependsOn", [])},
          f"{env}: wg-portal-monitoring applies the PodMonitor after wg-portal and monitoring-metrics; "
          "wg-portal does not wait for the monitoring stack")
# Scraped through a PodMonitor on the container port metrics (8787, wg-portal's statistics.listening_address),
# which the NetworkPolicy opens; it drops the labels that name people (name, user, addresses) before storing,
# and keeps id, the only one that tells peers apart. The Flux Kustomization wg-portal-monitoring applies it, not
# wg-portal (the CRD comes with the monitoring stack).
_wgp_mon = [d for f in sorted((WGP / "monitoring").glob("*.yaml")) for d in yaml.safe_load_all(f.read_text())
            if d and d.get("kind") == "PodMonitor"]
_wgp_ports = {p.get("name"): p.get("containerPort") for p in wgp_main.get("ports", [])}
check(len(_wgp_mon) == 1 and _wgp_mon[0]["metadata"].get("namespace") == WGP_NS
      and _wgp_mon[0]["spec"].get("selector") == {"matchLabels": sel}
      and _wgp_mon[0]["spec"]["podMetricsEndpoints"] == [
          {"port": "metrics", "path": "/metrics", "interval": "60s",
           "metricRelabelings": [{"action": "labeldrop", "regex": "name|user|addresses"}]}]
      and _wgp_ports.get("metrics") == 8787
      and str(((_wgp_cfg or {}).get("statistics") or {}).get("listening_address")) == ":8787"
      and (_wgp_cfg.get("statistics") or {}).get("collect_peer_data") is True
      and (_wgp_cfg["statistics"]).get("collect_interface_data") is True
      and (yaml.safe_load((WGP / "monitoring/kustomization.yaml").read_text()) or {}).get("resources")
      == ["podmonitor.yaml"] and "monitoring" not in wgp_k.get("resources", []),
      "wg-portal-monitoring: one PodMonitor on the container port metrics (8787, peer and interface data on), "
      "dropping the labels name, user and addresses; wg-portal does not apply it itself")
# Nodes: the wireguard module, loaded now and at every boot.
# A recreated VM has a new host key: only its own known_hosts entry goes.
# Deleting the whole file would leave a
# `mainbus rebuild` with only the rebuilt node's key, so the other nodes' pinned
# keys were lost and mainbus smoke (no accept-new) could not reach them.
_lv_node = yaml.safe_load((ROOT / "ansible/roles/libvirt_vm/tasks/node.yml").read_text())
_lv_forget = [t for t in _lv_node if "ansible.builtin.known_hosts" in t]
_lv_handlers = ROOT / "ansible/roles/libvirt_vm/handlers/main.yml"
check(len(_lv_forget) == 1 and _lv_forget[0]["ansible.builtin.known_hosts"].get("state") == "absent"
      and "libvirt_vm_node" in str(_lv_forget[0]["ansible.builtin.known_hosts"].get("name"))
      and not (_lv_handlers.exists() and "state: absent" in _lv_handlers.read_text())
      and "notify" not in (ROOT / "ansible/roles/libvirt_vm/tasks/node.yml").read_text(),
      "a recreated VM forgets only its own host key, never the whole known_hosts")
nb_tasks = yaml.safe_load((ROOT / "ansible/roles/node_base/tasks/main.yml").read_text())
check(any((t.get("ansible.builtin.copy") or {}).get("dest") == "/etc/modules-load.d/wireguard.conf"
          and "wireguard" in str((t.get("ansible.builtin.copy") or {}).get("content", "")) for t in nb_tasks)
      and any((t.get("community.general.modprobe") or {}).get("name") == "wireguard"
              and (t.get("community.general.modprobe") or {}).get("state") == "present" for t in nb_tasks),
      "node_base loads the wireguard module now and at every boot (modules-load.d)")
# Nodes: the images disk, mounted at containerd's directory from fstab by
# label, nofail with rke2-server requiring the mount; never on a legacy node;
# refusals before any change; and before RKE2 in mainbus up and mainbus rebuild.
nb_images = next((t for t in nb_tasks if t.get("name") == "Put RKE2's images on their own disk"), {})
nb_block = nb_images.get("block", [])
nb_mount = next((t["ansible.posix.mount"] for t in nb_block if "ansible.posix.mount" in t), {})
nb_fs = next((t["community.general.filesystem"] for t in nb_block if "community.general.filesystem" in t), {})
nb_dropin = next((t["ansible.builtin.copy"] for t in nb_block if "ansible.builtin.copy" in t), {})
nb_names = [t.get("name") for t in nb_tasks]
check(nb_images.get("when") == "node_base_images_state != 'legacy'"
      and nb_mount.get("path") == "{{ node_base_rke2_images_dir }}"
      and nb_mount.get("src") == "LABEL={{ node_base_images_label }}" and nb_mount.get("fstype") == "xfs"
      and "nofail" in nb_mount.get("opts", "").split(",") and nb_mount.get("state") == "mounted"
      and nb_fs.get("fstype") == "xfs" and "ftype=1" in nb_fs.get("opts", "")
      and "RequiresMountsFor={{ node_base_rke2_images_dir }}" in nb_dropin.get("content", ""),
      "node_base mounts the images disk (XFS, ftype=1) at containerd's directory by label, nofail, and rke2-server requires it")
# SELinux: containerd's directory is labelled by rke2_server after
# rke2-selinux is installed and before RKE2 starts, never by node_base,
# which runs before the policy exists and would give it var_lib_t.
_rk_names = [t.get("name") for t in rke2_main_tasks]
_rk_relabel = next((t for t in rke2_main_tasks if t.get("name") == "Label containerd's directory as RKE2's policy says"), {})
check("restorecon" not in (ROOT / "ansible/roles/node_base/tasks/main.yml").read_text()
      and rke2_vars["rke2_server_containerd_dir"] == _nb_defaults["node_base_rke2_images_dir"]
      and "Label containerd's directory as RKE2's policy says" in _rk_names
      and _rk_names.index("Install RKE2") < _rk_names.index("Label containerd's directory as RKE2's policy says")
          < _rk_names.index("Enable and start rke2-server")
      and (_rk_relabel.get("ansible.builtin.command") or {}).get("argv", [None])[0] == "restorecon"
      and "rke2_server_containerd_policy_label" in str(_rk_relabel.get("when")),
      "containerd's directory gets RKE2's SELinux label after rke2-selinux is installed and before RKE2 starts")
check(nb_names.index("Check where RKE2's images can go") < nb_names.index("Wait for an update already running to finish"),
      "node_base refuses a node without an images disk, or with images on / beside one, before any change")
_up = (ROOT / "ansible/playbooks/up.yml").read_text()
_rebuild = (ROOT / "ansible/playbooks/rebuild.yml").read_text()
check(_up.find("20-nodes.yml") < _up.find("30-rke2.yml")
      and 0 <= _rebuild.find("    - node_base\n") < _rebuild.find("name: rke2_server"),
      "node_base (the images disk) runs before rke2_server in mainbus up and in mainbus rebuild")
_nodes_play = yaml.safe_load((ROOT / "ansible/playbooks/20-nodes.yml").read_text())[0]
check(_nodes_play.get("any_errors_fatal") is True,
      "a node that fails node_base stops mainbus up before RKE2 (no server joins a first server that never started)")
# RKE2: the kubelet allows exactly that one sysctl, and a running server
# whose kubelet does not is restarted.
if LV:
    fwd = OUT / "rke2-ip-forward.yaml"
    fwd_doc = yaml.safe_load(fwd.read_text()) if fwd.exists() else {}
    check(fwd_doc == {"kubelet-arg+": ["allowed-unsafe-sysctls=net.ipv4.ip_forward"]},
          "RKE2 drop-in lets pods set net.ipv4.ip_forward (their own namespace) and nothing else")
check(re.fullmatch(r"\{\{ rke2_server_dropin_dir \}\}/[^/]+\.yaml", str(rke2_vars.get("rke2_server_ip_forward_dropin")))
      is not None and 0 <= rke2_main.find("src: ip-forward.yaml.j2") < rke2_main.find("- name: Install RKE2\n")
      and "rke2_server_ip_forward_running" in rke2_restart_when,
      "the drop-in is written before RKE2 is installed, and a kubelet without it restarts RKE2")
if LV:
    fwd_verdicts_path = OUT / "rke2-ip-forward-verdicts.json"
    fwd_verdicts = json.loads(fwd_verdicts_path.read_text()) if fwd_verdicts_path.exists() else {}
    check(fwd_verdicts == {"on": True, "other": False, "none": False},
          f"the running kubelet's allowedUnsafeSysctls is read as on, off, and off when absent ({fwd_verdicts})")
check("rke2_server_ip_forward_running" in rke2_restart,
      "restart.yml checks the kubelet allows the sysctl after the restart")
# The kubelet's image garbage collection: earlier than its hard eviction
# (imagefs.available<15%), with a wider pass than its defaults; a running
# kubelet with other thresholds restarts RKE2.
if LV:
    gc = OUT / "rke2-image-gc.yaml"
    gc_doc = yaml.safe_load(gc.read_text()) if gc.exists() else {}
    gc_args = dict(a.split("=", 1) for a in (gc_doc or {}).get("kubelet-arg+", []))
    check(set(gc_doc or {}) == {"kubelet-arg+"} and set(gc_args) == {"image-gc-high-threshold", "image-gc-low-threshold"}
          and int(gc_args["image-gc-low-threshold"]) < int(gc_args["image-gc-high-threshold"]) < 85,
          f"RKE2 drop-in sets the kubelet's image GC thresholds below the eviction at 85% and nothing else ({gc_args})")
check(re.fullmatch(r"\{\{ rke2_server_dropin_dir \}\}/[^/]+\.yaml", str(rke2_vars.get("rke2_server_image_gc_dropin")))
      is not None and 0 <= rke2_main.find("src: image-gc.yaml.j2") < rke2_main.find("- name: Install RKE2\n")
      and "rke2_server_image_gc_running" in rke2_restart_when and "rke2_server_image_gc_running" in rke2_restart,
      "the image GC drop-in is written before RKE2 is installed, a kubelet without it restarts RKE2, checked after")
if LV:
    gc_verdicts_path = OUT / "rke2-image-gc-verdicts.json"
    gc_verdicts = json.loads(gc_verdicts_path.read_text()) if gc_verdicts_path.exists() else {}
    check(gc_verdicts == {"defaults": False, "on": True, "high_only": False},
          f"the running kubelet's image GC thresholds are read as on only when both match ({gc_verdicts})")
# The kubelet's reservations and memory eviction (environment.yml's kubelet
# section;
# https://docs.hardstaq.com/mainbus/environments.html#the-kubelet-section): the drop-in holds exactly the six flags, from the
# environment's values; eviction-hard names memory and keeps RKE2's two
# disk signals (the flag replaces RKE2's map, and the kubelet sets what it
# does not name to 0), which stay above the image garbage collection; no
# reservation is enforced on a cgroup of its own; a running kubelet without
# them restarts RKE2, after the node's pods were checked against the new
# Allocatable, and the restart checks them after.
if LV:
    kr = OUT / "rke2-kubelet-reserves.yaml"
    kr_doc = yaml.safe_load(kr.read_text()) if kr.exists() else {}
    kr_args = dict(a.split("=", 1) for a in (kr_doc or {}).get("kubelet-arg+", []))
    kr_env = ((env_file(RENDERED_ENV)["all"]["vars"]["mainbus_env"] or {}).get("kubelet") or {}) if RENDERED_ENV else {}

    def _kr_map(text, sep):
        return dict(p.split(sep, 1) for p in str(text).split(",")) if text else {}
    _kr_hard = _kr_map(kr_args.get("eviction-hard"), "<")
    _kr_disk = {k: int(str(v).rstrip("%")) for k, v in (rke2_vars.get("rke2_server_eviction_hard_disk") or {}).items()}
    check(set(kr_doc or {}) == {"kubelet-arg+"}
          and set(kr_args) == {"system-reserved", "kube-reserved", "eviction-hard", "eviction-soft",
                               "eviction-soft-grace-period", "eviction-max-pod-grace-period"}
          and _kr_map(kr_args.get("system-reserved"), "=") == {k: str(v) for k, v in kr_env.get("system_reserved", {}).items()}
          and _kr_map(kr_args.get("kube-reserved"), "=") == {k: str(v) for k, v in kr_env.get("kube_reserved", {}).items()}
          and _kr_hard == {"memory.available": str(kr_env.get("eviction", {}).get("hard_memory")),
                           **{k: f"{v}%" for k, v in _kr_disk.items()}}
          and _kr_map(kr_args.get("eviction-soft"), "<") == {"memory.available": str(kr_env.get("eviction", {}).get("soft_memory"))}
          and _kr_map(kr_args.get("eviction-soft-grace-period"), "=")
          == {"memory.available": f"{kr_env.get('eviction', {}).get('soft_grace_seconds')}s"}
          and kr_args.get("eviction-max-pod-grace-period") == str(kr_env.get("eviction", {}).get("max_pod_grace_seconds")),
          f"RKE2 drop-in sets the kubelet's reservations and memory eviction from the environment, and nothing else ({kr_args})")
    check(set(_kr_disk) == {"nodefs.available", "imagefs.available"}
          and all(int(rke2_vars.get("rke2_server_image_gc_high", 100)) < 100 - v for v in _kr_disk.values()),
          f"eviction-hard keeps RKE2's disk signals, above the image garbage collection ({_kr_disk})")
    kr_judged_path = OUT / "rke2-kubelet-reserves-judged.json"
    kr_judged = json.loads(kr_judged_path.read_text()) if kr_judged_path.exists() else {}
    def _kr_q(v, unit):
        v = str(v)
        return int(v[:-1]) if unit == "m" else int(v[:-2]) * (1024 if v.endswith("Gi") else 1)
    _kr_want = ({"cpu_m": sum(_kr_q(kr_env[s]["cpu"], "m") for s in ("system_reserved", "kube_reserved")),
                 "memory_mib": sum(_kr_q(kr_env[s]["memory"], "Mi") for s in ("system_reserved", "kube_reserved"))
                 + _kr_q(kr_env["eviction"]["hard_memory"], "Mi")}
                if {"system_reserved", "kube_reserved", "eviction"} <= set(kr_env) else None)
    check(kr_judged.get("problems") == [] and _kr_want is not None and kr_judged.get("reserved") == _kr_want,
          f"the rendered environment's kubelet section passes and takes both reservations (and the hard memory "
          f"threshold) off each node ({kr_judged}, {_kr_want})")
    kr_verdicts_path = OUT / "rke2-kubelet-reserves-verdicts.json"
    kr_verdicts = json.loads(kr_verdicts_path.read_text()) if kr_verdicts_path.exists() else {}
    check(kr_verdicts == {"defaults": False, "on": True, "other_system": False, "other_hard": False,
                          "no_soft": False, "max_grace_zero": False},
          f"the running kubelet's reservations and memory eviction are read as on only when every value matches ({kr_verdicts})")
check(re.fullmatch(r"\{\{ rke2_server_dropin_dir \}\}/[^/]+\.yaml", str(rke2_vars.get("rke2_server_kubelet_reserves_dropin")))
      is not None and 0 <= rke2_main.find("src: kubelet-reserves.yaml.j2") < rke2_main.find("- name: Install RKE2\n")
      and "rke2_server_kubelet_reserves_running" in rke2_restart_when
      and "rke2_server_kubelet_reserves_running" in rke2_restart
      and 0 <= rke2_main.find("rke2_server_kubelet_fit.fits") < rke2_main.find("- name: Restart RKE2 to apply its configuration"),
      "the reservations drop-in is written before RKE2 is installed, a kubelet without them restarts RKE2 once the "
      "node's pods fit the new Allocatable, and the restart checks them after")
check(not re.search(r"enforce-node-allocatable|kube-reserved-cgroup|system-reserved-cgroup",
                    (RKE2_ROLE / "templates/kubelet-reserves.yaml.j2").read_text().split("kubelet-arg+:")[-1]),
      "the reservations only shrink Allocatable and the pods' cgroup: none is enforced on a cgroup of its own")
if LV:
    # Graceful node shutdown
    # (https://docs.hardstaq.com/mainbus/local-environment.html#graceful-node-shutdown, node-2's hung shutdown): the kubelet stops the workloads
    # before Longhorn (longhorn-critical, 1000000000) and Longhorn before the
    # system classes, logind lets it hold the shutdown for the whole table, both
    # drop-ins are written before RKE2 is installed, and a server whose kubelet
    # lacks the table restarts RKE2; after the restart, and on every run, the
    # kubelet must hold its delay lock.
    sd = OUT / "rke2-kubelet-shutdown.conf"
    sd_doc = yaml.safe_load(sd.read_text()) if sd.exists() else {}
    sd_table = (sd_doc or {}).get("shutdownGracePeriodByPodPriority") or []
    sd_prios = [g.get("priority") for g in sd_table]
    sd_total = sum(int(g.get("shutdownGracePeriodSeconds", 0)) for g in sd_table)
    check(set(sd_doc or {}) == {"apiVersion", "kind", "shutdownGracePeriodByPodPriority"}
          and sd_doc.get("apiVersion") == "kubelet.config.k8s.io/v1beta1" and sd_doc.get("kind") == "KubeletConfiguration"
          and sd_prios == sorted(set(sd_prios)) and sd_prios[:1] == [0]
          and 1000000000 in sd_prios and sd_prios[-2:] == [2000000000, 2000001000]
          and all(int(g.get("shutdownGracePeriodSeconds", 0)) > 0 for g in sd_table),
          "the kubelet's shutdown table: workloads from priority 0, then Longhorn's 1000000000, then the system "
          f"classes, no two-phase settings ({sd_table})")
    lg = OUT / "rke2-logind-shutdown.conf"
    lg_text = lg.read_text() if lg.exists() else ""
    check(re.search(r"^\[Login\]\nInhibitDelayMaxSec=(\d+)$", lg_text, re.M) is not None
          and int(re.search(r"^InhibitDelayMaxSec=(\d+)$", lg_text, re.M).group(1)) == sd_total > 0
          and sd_total + 90 <= int(power_defaults.get("env_power_shutdown_timeout", 0) or 0),
          f"logind lets a delay lock hold a shutdown for the table's {sd_total} s, and that with systemd's 90 s stop "
          "timeout fits mainbus stop's wait for the power off")
check(str(rke2_vars.get("rke2_server_shutdown_dropin", "")).startswith("{{ rke2_server_kubelet_dropin_dir }}/")
      and str(rke2_vars.get("rke2_server_shutdown_dropin")).endswith(".conf")
      and rke2_vars.get("rke2_server_kubelet_dropin_dir") == "/var/lib/rancher/rke2/agent/etc/kubelet.conf.d"
      and str(rke2_vars.get("rke2_server_logind_dropin", "")).startswith("/etc/systemd/logind.conf.d/")
      and 0 <= rke2_main.find("src: logind-shutdown.conf.j2") < rke2_main.find("argv: [systemctl, kill, --signal=SIGHUP")
          < rke2_main.find("src: kubelet-shutdown.conf.j2") < rke2_main.find("- name: Install RKE2\n")
      and "rke2_server_shutdown_running" in rke2_restart_when and "rke2_server_shutdown_running" in rke2_restart,
      "logind's limit (reloaded) and then the kubelet's shutdown drop-in are written before RKE2 is installed, a "
      "kubelet without the table restarts RKE2, checked after")
# The kubelet's ID range per user namespace (templates/kubelet-userns.conf.j2;
# ADR-0042, "The job pod's ID range"): 131072, so rootless BuildKit in a CI
# job pod maps a whole 65536 IDs beside its user, written before RKE2 is
# installed; a running kubelet with another value restarts RKE2, checked
# after, and never while a pod on the node holds a range of the old size
# (the kubelet would not start).
if LV:
    un = OUT / "rke2-kubelet-userns.conf"
    un_doc = yaml.safe_load(un.read_text()) if un.exists() else {}
    check(un_doc == {"apiVersion": "kubelet.config.k8s.io/v1beta1", "kind": "KubeletConfiguration",
                     "userNamespaces": {"idsPerPod": 131072}},
          f"the kubelet gives each pod with its own user namespace 131072 IDs and nothing else changes ({un_doc})")
    un_verdicts_path = OUT / "rke2-userns-verdicts.json"
    un_verdicts = json.loads(un_verdicts_path.read_text()) if un_verdicts_path.exists() else {}
    check(un_verdicts == {"absent": False, "defaults": False, "on": True, "more": False},
          f"the running kubelet's idsPerPod is read as on only at 131072, absent as the default 65536 ({un_verdicts})")
_ids = rke2_vars.get("rke2_server_userns_ids_per_pod")
_un_find = rke2_main.find("- name: Look for pods holding a user namespace range on this node")
_un_refuse = rke2_main.find("- name: Refuse to restart the kubelet with another ID range under such pods")
check(isinstance(_ids, int) and _ids > 65536 and _ids % 65536 == 0
      and str(rke2_vars.get("rke2_server_userns_dropin", "")).startswith("{{ rke2_server_kubelet_dropin_dir }}/")
      and str(rke2_vars.get("rke2_server_userns_dropin")).endswith(".conf")
      and rke2_vars.get("rke2_server_kubelet_pods_dir") == "/var/lib/kubelet/pods"
      and 0 <= rke2_main.find("src: kubelet-shutdown.conf.j2") < rke2_main.find("src: kubelet-userns.conf.j2")
          < rke2_main.find("- name: Install RKE2\n")
      and 0 <= rke2_main.find("- name: Read the running kubelet's configuration") < _un_find < _un_refuse
          < rke2_main.find("- name: Restart RKE2 to apply its configuration")
      and "patterns: userns" in rke2_main[_un_find:_un_refuse]
      and "rke2_server_userns_pods.matched == 0" in rke2_main[_un_refuse:]
      and _un_refuse < rke2_main.find("- name: Give each pod with its own user namespace the CI job pod's ID range on an"
                                       " installed server") < rke2_main.find("- name: Restart RKE2 to apply its configuration")
      and "rke2_server_userns_running" in rke2_restart_when and "rke2_server_userns_running" in rke2_restart,
      "the user namespace drop-in is written before RKE2 is installed, a kubelet without it restarts RKE2, checked "
      "after, and the restart is refused while a pod on the node holds a range (its userns file), before an "
      "installed server's drop-in is written")
# >>> The CI seccomp profile (rke2_server tasks/seccomp.yml; ADR-0042, "The
# CI seccomp profile") >>>
# containerd v2.3.8's RuntimeDefault for amd64 and its default capabilities,
# unchanged (its syscalls hashed as compact JSON with sorted keys; the ADR
# says how it was generated), then the additions for rootless BuildKit, each
# with its reason, and nothing that RuntimeDefault keeps from the kernel
# made reachable. The role installs it under the kubelet's root-dir, which
# no RKE2 file of MainBus moves, after RKE2 runs; installed twice into the
# render, the second run changes nothing.
code_wide(True)
CI_SECCOMP = RKE2_ROLE / "files/mainbus-ci-buildkit.json"
CI_SECCOMP_RUNTIME_DEFAULT = "65bdbc6941305e32b3620e4173e301fe057218c4d00c2e2608e7df2609dfa177"
CI_SECCOMP_ADDED = [(["clone", "unshare"], "SCMP_ACT_ALLOW", None),
                    (["mount", "umount2", "pivot_root"], "SCMP_ACT_ALLOW", None),
                    (["setns"], "SCMP_ACT_ALLOW", None),
                    (["sethostname"], "SCMP_ACT_ALLOW", None),
                    (["keyctl"], "SCMP_ACT_ERRNO", 38)]
CI_SECCOMP_NEVER = {"kexec_load", "kexec_file_load", "bpf", "add_key", "request_key", "keyctl", "init_module",
                    "finit_module", "delete_module", "open_tree", "move_mount", "fsopen", "fsmount", "fsconfig",
                    "fspick", "mount_setattr", "clone3", "userfaultfd", "perf_event_open", "iopl", "ioperm",
                    "swapon", "swapoff", "reboot", "setdomainname", "acct", "quotactl", "umount", "syslog",
                    "settimeofday", "clock_settime", "open_by_handle_at"}
try:
    ci_prof = json.loads(CI_SECCOMP.read_text())
except (OSError, ValueError) as e:
    ci_prof = {}
    check(False, f"the CI seccomp profile {CI_SECCOMP.name} is valid JSON ({e})")
ci_rules = ci_prof.get("syscalls") or []
ci_base, ci_added = ci_rules[:-len(CI_SECCOMP_ADDED)], ci_rules[-len(CI_SECCOMP_ADDED):]
ci_base_sha = hashlib.sha256(json.dumps(ci_base, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
check(set(ci_prof) == {"defaultAction", "architectures", "syscalls"} and ci_prof.get("defaultAction") == "SCMP_ACT_ERRNO"
      and ci_prof.get("architectures") == ["SCMP_ARCH_X86_64", "SCMP_ARCH_X86", "SCMP_ARCH_X32"],
      "the CI seccomp profile refuses every syscall it does not name (SCMP_ACT_ERRNO), for x86_64 and its 32-bit ABIs")
check(ci_base_sha == CI_SECCOMP_RUNTIME_DEFAULT,
      f"the CI seccomp profile starts with containerd v2.3.8's RuntimeDefault, unchanged ({ci_base_sha})")
check([(r.get("names"), r.get("action"), r.get("errnoRet")) for r in ci_added] == CI_SECCOMP_ADDED
      and all(set(r) <= {"names", "action", "errnoRet", "comment"} and not r.get("args")
              and str(r.get("comment", "")).startswith("mainbus-ci: ") for r in ci_added),
      "the CI seccomp profile adds only clone, unshare, mount, umount2, pivot_root, setns and sethostname, and "
      "keyctl refused with ENOSYS, each with its reason")
ci_allowed = {n for r in ci_rules if r.get("action") == "SCMP_ACT_ALLOW" for n in r.get("names", [])}
ci_clone3 = [r for r in ci_rules if "clone3" in r.get("names", [])]
check(not (ci_allowed & CI_SECCOMP_NEVER)
      and [(r.get("action"), r.get("errnoRet")) for r in ci_clone3] == [("SCMP_ACT_ERRNO", 38)],
      "the CI seccomp profile keeps the kernel keyring, kexec, bpf, modules, the new mount API and clone3 out of "
      f"reach ({sorted(ci_allowed & CI_SECCOMP_NEVER) or 'none allowed'})")
rke2_seccomp_tasks = (RKE2_ROLE / "tasks/seccomp.yml").read_text()
rke2_kubelet_root = [p.name for p in (RKE2_ROLE / "templates").glob("*.j2") if "root-dir" in p.read_text()]
check(rke2_vars.get("rke2_server_seccomp_dir") == "/var/lib/kubelet/seccomp"
      and rke2_vars.get("rke2_server_ci_seccomp_profile") == CI_SECCOMP.name
      and "dest: \"{{ rke2_server_seccomp_dir }}/{{ rke2_server_ci_seccomp_profile }}\"" in rke2_seccomp_tasks
      and not rke2_kubelet_root
      and 0 <= rke2_main.find("get --raw /readyz") < rke2_main.find("include_tasks: seccomp.yml"),
      "the CI seccomp profile goes to the kubelet's seccomp directory under its default root-dir, which no RKE2 "
      f"template moves, once RKE2 runs {rke2_kubelet_root or ''}")
# What it was made from (vars rke2_server_ci_seccomp_made_for): the release's
# RKE2 (its containerd's RuntimeDefault is the base) and BuildKit (its
# syscalls are the additions). Another version in the release needs the
# profile generated and run again first.
ci_made = rke2_vars.get("rke2_server_ci_seccomp_made_for") or {}
ci_rel = {"rke2": release["kubernetes"]["rke2"]["version"],
          "buildkit": (release["toolchain"].get("buildkit") or {}).get("version")}
check(set(ci_made) == {"rke2", "containerd", "buildkit"}
      and {k: ci_made.get(k) for k in ci_rel} == ci_rel,
      f"the CI seccomp profile was generated for the release's RKE2 and BuildKit (made for {ci_made}, the release "
      f"has {ci_rel}); after an upgrade, generate it and run BuildKit under it again (ADR-0042, \"When RKE2 or "
      "BuildKit moves\"), then update rke2_server_ci_seccomp_made_for and the hash here")
# Whoever moves either version reads it in the release file itself: each
# release file says so above both, the next one included.
for _rf in sorted((ROOT / "releases").glob("*.yaml")):
    _rt = _rf.read_text()
    check(re.search(r"^  rke2:\n    # The CI seccomp profile moves with it\b", _rt, re.M) is not None
          and re.search(r"^  buildkit:\n    # The CI seccomp profile moves with it too\b", _rt, re.M) is not None,
          f"{shown(_rf)}: kubernetes.rke2 and toolchain.buildkit each say first that the CI seccomp profile moves "
          "with them (ADR-0042, \"When RKE2 or BuildKit moves\")")
ci_arch_task =rke2_seccomp_tasks.find("- name: Check that the node is x86_64, the CI seccomp profile's architecture")
check(rke2_vars.get("rke2_server_ci_seccomp_arch") == "x86_64"
      and "ansible_facts['architecture']" in str(rke2_vars.get("rke2_server_node_arch"))
      and 0 <= ci_arch_task < rke2_seccomp_tasks.find("- name: Create the kubelet's seccomp directory")
      and "rke2_server_node_arch == rke2_server_ci_seccomp_arch" in rke2_seccomp_tasks,
      "the role refuses to install the x86_64 CI seccomp profile on a node of another architecture, before writing")
if LV:
    ci_installed = OUT / "kubelet-seccomp" / CI_SECCOMP.name
    ci_verdicts_path = OUT / "rke2-ci-seccomp-verdicts.json"
    ci_verdicts = json.loads(ci_verdicts_path.read_text()) if ci_verdicts_path.exists() else {}
    check(ci_installed.is_file() and ci_installed.read_bytes() == CI_SECCOMP.read_bytes()
          and ci_verdicts == {"first": True, "second": False,
                              "aarch64": "Check that the node is x86_64, the CI seccomp profile's architecture"}
          and not (OUT / "kubelet-seccomp-aarch64").exists(),
          "the role installs the CI seccomp profile as it is, a second run changes nothing, and an aarch64 node is "
          f"refused before anything is written ({ci_verdicts})")
# The CI job pod (platform/ci-runners/job-pod.yaml, ADR-0042): only the
# `buildkit` container names the CI profile, the `job` container, where
# workflow steps and third-party actions run, gets RuntimeDefault; no
# profile for the whole pod. SELinux, the other way round: the pod alone
# has options, the type container_engine_t (under container_t runc may not
# mount its build steps' /proc, ADR-0042)
# and an explicit level s0:cA,cB, A < B <= 1023 (given a type without a
# level, containerd gives every container a random level of its own, the
# follow-up of the same day); no container has any. BuildKit is a sidecar (an init container that
# keeps running), so the pod ends with the job; its subuid and subgid are
# the ConfigMap's 65536 IDs inside the pod's 131072; a Job owns the pod, so
# a drain evicts it. The spawner's tests hold its pod template to this.
CI_JOB_POD = ROOT / "platform/ci-runners/job-pod.yaml"
try:
    _ci_docs = [d for d in yaml.safe_load_all(CI_JOB_POD.read_text()) if d]
except (OSError, yaml.YAMLError) as e:
    _ci_docs = []
    check(False, f"{shown(CI_JOB_POD)} is valid YAML ({e})")
ci_job = next((d for d in _ci_docs if d.get("kind") == "Job"), {})
# The ConfigMap the job pod mounts is applied with the rest of mainbus-ci
# (config.yaml); the reference Job is not (the spawner creates one per job).
_ci_applied = yaml.safe_load((CI_JOB_POD.parent / "kustomization.yaml").read_text()).get("resources") or []
ci_subid = next((d for d in yaml.safe_load_all((CI_JOB_POD.parent / "config.yaml").read_text())
                 if isinstance(d, dict) and d.get("kind") == "ConfigMap"
                 and (d.get("metadata") or {}).get("name") == "buildkit-subid"), {})
check([d.get("kind") for d in _ci_docs] == ["Job"] and CI_JOB_POD.name not in _ci_applied
      and "config.yaml" in _ci_applied,
      f"{shown(CI_JOB_POD)} holds the job pod's Job alone, which Flux never applies; its ConfigMap buildkit-subid "
      "is applied (config.yaml)")
ci_spec = ((ci_job.get("spec") or {}).get("template") or {}).get("spec") or {}
ci_ctr = {c.get("name"): c for c in (ci_spec.get("containers") or []) + (ci_spec.get("initContainers") or [])}
ci_job_c, ci_bk_c = ci_ctr.get("job") or {}, ci_ctr.get("buildkit") or {}
ci_seccomp = {n: (c.get("securityContext") or {}).get("seccompProfile") for n, c in ci_ctr.items()}
check(ci_job.get("kind") == "Job" and ci_job.get("apiVersion") == "batch/v1"
      and (ci_job.get("spec") or {}).get("backoffLimit") == 0
      and isinstance((ci_job.get("spec") or {}).get("ttlSecondsAfterFinished"), int),
      "The CI job pod is a Job's (backoffLimit 0, ttlSecondsAfterFinished), so a drain evicts it")
check("seccompProfile" not in (ci_spec.get("securityContext") or {})
      and ci_seccomp == {"job": {"type": "RuntimeDefault"},
                         "buildkit": {"type": "Localhost", "localhostProfile": CI_SECCOMP.name}},
      f"The CI job pod: only the buildkit container names {CI_SECCOMP.name}, the job container RuntimeDefault, "
      f"the pod none ({ci_seccomp})")
ci_selinux = {n: (c.get("securityContext") or {}).get("seLinuxOptions") for n, c in ci_ctr.items()}
_ci_pod_selinux = (ci_spec.get("securityContext") or {}).get("seLinuxOptions") or {}
_ci_level = re.fullmatch(r"s0:c(0|[1-9][0-9]{0,3}),c(0|[1-9][0-9]{0,3})", str(_ci_pod_selinux.get("level")))
check(sorted(_ci_pod_selinux) == ["level", "type"] and _ci_pod_selinux.get("type") == "container_engine_t"
      and _ci_level is not None and int(_ci_level[1]) < int(_ci_level[2]) <= 1023
      and ci_selinux == {"job": None, "buildkit": None},
      f"The CI job pod: SELinux options on the pod alone, the type container_engine_t and a level s0:cA,cB with "
      f"A < B <= 1023 ({_ci_pod_selinux}); the containers none ({ci_selinux})")
_bk_mounts = {m.get("mountPath"): m for m in ci_bk_c.get("volumeMounts") or []}
check(ci_spec.get("hostUsers") is False and ci_spec.get("restartPolicy") == "Never"
      and ci_spec.get("automountServiceAccountToken") is False
      and ci_spec.get("priorityClassName") == "mainbus-customer"
      and [c.get("name") for c in ci_spec.get("initContainers") or []] == ["buildkit"]
      and ci_bk_c.get("restartPolicy") == "Always"
      and (ci_bk_c.get("securityContext") or {}).get("procMount") == "Unmasked"
      and (ci_job_c.get("securityContext") or {}).get("allowPrivilegeEscalation") is False
      and all((_bk_mounts.get(f) or {}).get("subPath") == "subid" and (_bk_mounts.get(f) or {}).get("readOnly")
              for f in ("/etc/subuid", "/etc/subgid"))
      and (ci_subid.get("data") or {}).get("subid") == "user:65536:65536\n"
      and all("ephemeral-storage" in ((c.get("resources") or {}).get(k) or {})
              for c in (ci_job_c, ci_bk_c) for k in ("requests", "limits"))
      and all((v.get("emptyDir") or {}).get("sizeLimit") for v in ci_spec.get("volumes") or [] if "emptyDir" in v),
      "The CI job pod: its own user namespace, never restarted, no token, priority mainbus-customer, BuildKit a "
      "sidecar with procMount Unmasked and the subuid and subgid user:65536:65536, the job container without "
      "privilege escalation, ephemeral storage on both and a sizeLimit on every emptyDir")
_ci_args = ci_job_c.get("args") or []
check(_ci_args[:1] == ["one-job"] and "--handle" in _ci_args and "--token-url" in _ci_args
      and _ci_args[_ci_args.index("--label") + 1:][:1] == ["mainbus:host"]
      and _ci_args[_ci_args.index("--url") + 1:][:1] == ["https://git.<domain>"]
      and (ci_job.get("spec") or {}).get("activeDeadlineSeconds", 0) > 3 * 3600,
      "The CI job pod: forgejo-runner one-job for one handle, the label mainbus with the host executor, Forgejo "
      "at https://git.<domain>, and a deadline past the runner's 3 h")
code_wide(False)
# <<< The CI seccomp profile <<<
# >>> CI runners (platform/ci-runners) >>>
# What the release pins: Forgejo Runner, the job image (MainBus's second,
# its version MainBus's), rootless BuildKit of toolchain.buildkit; the job
# image's Dockerfile builds from exactly those, and the spawner runs that
# BuildKit.
code_wide(True)
CI_DIR = CI_JOB_POD.parent
CI_REL = release.get("ci_runners") or {}
_ci_ji = CI_REL.get("job_image") or {}
check(CI_REL.get("platform_dir") == "ci-runners" and _ci_ji.get("repository") == "mainbus-operator/ci-job"
      and _ci_ji.get("version") == (release.get("mainbus") or {}).get("version")
      and re.fullmatch(r"sha256:[0-9a-f]{64}", str(_ci_ji.get("digest"))) is not None
      and re.fullmatch(r"code\.forgejo\.org/forgejo/runner:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}",
                       str(CI_REL.get("runner_image"))) is not None
      and re.fullmatch(rf"docker\.io/moby/buildkit:{re.escape(str((release['toolchain'].get('buildkit') or {}).get('version')))}-rootless@sha256:[0-9a-f]{{64}}",
                       str(CI_REL.get("buildkit_image"))) is not None,
      "release file pins the CI runners: Forgejo Runner by digest, the job image mainbus-operator/ci-job at "
      "MainBus's version and a digest, rootless BuildKit of toolchain.buildkit by digest")
_ci_df = (CI_DIR / "job-image/Dockerfile").read_text()
_ci_from = re.findall(r"^FROM (\S+)", _ci_df, re.M)
check(len(_ci_from) == 5 and _ci_from[0] == CI_REL.get("runner_image") and _ci_from[3] == CI_REL.get("buildkit_image")
      and re.fullmatch(r"docker\.io/library/node:\d+-alpine[0-9.]+@sha256:[0-9a-f]{64}", _ci_from[1]) is not None
      and re.fullmatch(r"docker\.io/library/php:[0-9.]+-cli-alpine[0-9.]+@sha256:[0-9a-f]{64}", _ci_from[2]) is not None
      and _ci_from[4] == "runner" and not re.search(r"^ADD ", _ci_df, re.M)
      and not [r for r in re.findall(r"^RUN (.*)$", _ci_df.replace("\\\n", " "), re.M)
               if re.search(r"\b(apk|apt-get|curl|wget|npm install|git clone)\b",
                            re.sub(r"\bcurl (--version|-V)(?=[ |&])", "", r))],
      f"the CI job image builds from the release's runner and BuildKit, a pinned Node.js and GNU tar, copying files only "
      f"(reproducible, as MainBus's own) {_ci_from}")
# curl, which the README promises jobs and its network checks use:
# copied from the PHP stage, checked in the build to run with HTTPS (its
# libcurl is the runner image's).
_ci_runs = " ".join(re.findall(r"^RUN (.*)$", _ci_df.replace("\\\n", " "), re.M))
check(re.search(r"^COPY --from=gnutar /usr/bin/curl /usr/bin/curl$", _ci_df, re.M) is not None
      and "curl --version" in _ci_runs and re.search(r"curl -V \| grep -q '[^']*https'", _ci_runs) is not None,
      "the CI job image has curl, copied from PHP's Alpine image, and its build checks it runs with HTTPS")
_ci_docs_all = {(d.get("kind"), (d.get("metadata") or {}).get("name")): d
                for r in _ci_applied for d in yaml.safe_load_all((CI_DIR / r).read_text()) if isinstance(d, dict)}
_ci_spawner = _ci_docs_all.get(("Deployment", "runner-spawner"), {})
_ci_cache = _ci_docs_all.get(("Deployment", "runner-cache"), {})
_ci_sp_c = {c["name"]: c for c in pod_spec(_ci_spawner).get("containers", []) + pod_spec(_ci_spawner).get(
    "initContainers", [])}
_ci_sp_args = dict(a.split("=", 1) for a in (_ci_sp_c.get("runner-spawner") or {}).get("args") or [] if "=" in a)
check(_ci_sp_args.get("-buildkit-image") == CI_REL.get("buildkit_image")
      and _ci_sp_args.get("-job-image") == "${ci_job_image}" and _ci_sp_args.get("-max-jobs") == "${ci_jobs}"
      and _ci_sp_args.get("-forgejo-url") == "https://${forgejo_host}" and _ci_sp_args.get("-label") == "mainbus"
      and [c.get("image") for c in pod_spec(_ci_cache).get("containers", [])] == ["${ci_job_image}"]
      and all((d.get("spec") or {}).get("replicas") == 1 and (d.get("spec") or {}).get("strategy") == {"type": "Recreate"}
              for d in (_ci_spawner, _ci_cache))
      and list(_ci_sp_c) == ["runner-spawner", "token"]
      and [m["name"] for m in _ci_sp_c["runner-spawner"].get("volumeMounts", [])] == ["token", "mainbus-ca"],
      "mainbus-ci: one spawner and one cache server (Recreate), the release's BuildKit and job image, the cap from "
      "the environment, Forgejo at git.<domain>; the password reaches the token init container alone")
_ci_role = _ci_docs_all.get(("Role", "runner-spawner"), {})
check({(tuple(r["apiGroups"]), tuple(r["resources"])): r["verbs"] for r in _ci_role.get("rules") or []}
      == {(("batch",), ("jobs",)): ["create", "list", "delete"], (("",), ("secrets",)): ["create"]}
      and not any(k in ("ClusterRole", "ClusterRoleBinding") for k, _ in _ci_docs_all)
      and _ci_role.get("metadata", {}).get("namespace") == "mainbus-ci",
      "the spawner's RBAC: a Role in mainbus-ci alone, the verbs rust/src/ci/kube.rs uses: Jobs create, list "
      "and delete, Secrets create only")
# The Jobs' admission policy (admission.yaml): whoever holds the spawner's
# token creates only the job pod's shape. Its images are the spawner's (the
# same Flux variable, the release's BuildKit), its Secrets those the job
# pod mounts, never the account's password.
_ci_vap = _ci_docs_all.get(("ValidatingAdmissionPolicy", "mainbus-ci-jobs"), {}).get("spec") or {}
_ci_vapb = _ci_docs_all.get(("ValidatingAdmissionPolicyBinding", "mainbus-ci-jobs"), {}).get("spec") or {}
_ci_vap_vars = {v.get("name"): v.get("expression", "") for v in _ci_vap.get("variables") or []}
_ci_vap_text = " ".join(v.get("expression", "") for v in _ci_vap.get("validations") or [])
# The level's pattern: two categories c0 to c1023, no leading zero.
_CI_LEVEL_CAT = "(0|[1-9][0-9]{0,2}|10[01][0-9]|102[0-3])"
_CI_LEVEL_CEL = f"variables.pod.securityContext.seLinuxOptions.level.matches( '^s0:c{_CI_LEVEL_CAT},c{_CI_LEVEL_CAT}$')"
_ci_job_secrets = sorted((v.get("secret") or {}).get("secretName") for v in ci_spec.get("volumes") or [] if "secret" in v)
check(_ci_vap.get("failurePolicy") == "Fail"
      and [(r.get("apiGroups"), r.get("resources"), r.get("operations"))
           for r in (_ci_vap.get("matchConstraints") or {}).get("resourceRules") or []]
      == [(["batch"], ["jobs"], ["CREATE", "UPDATE"])]
      and _ci_vapb.get("policyName") == "mainbus-ci-jobs" and _ci_vapb.get("validationActions") == ["Deny"]
      and (_ci_vapb.get("matchResources") or {}).get("namespaceSelector") == {
          "matchLabels": {"kubernetes.io/metadata.name": "mainbus-ci"}}
      and re.findall(r"'([^']+)'", _ci_vap_vars.get("images", "")) == ["${ci_job_image}", CI_REL.get("buildkit_image")]
      and "v.secret.secretName == object.metadata.name || v.secret.secretName == 'runner-cache'" in _ci_vap_text
      and "v.secret.secretName == 'ci-runners-tls' && has(v.secret.items)" in _ci_vap_text
      and "v.secret.items.all(i, i.key == 'ca.crt')" in _ci_vap_text
      and [(v.get("secret") or {}).get("items") for v in ci_spec.get("volumes") or []
           if (v.get("secret") or {}).get("secretName") == "ci-runners-tls"] == [[{"key": "ca.crt", "path": "ca.crt"}]]
      and "runner-spawner-forgejo" not in _ci_vap_text
      and _ci_job_secrets == sorted([(ci_job.get("metadata") or {}).get("name"), "runner-cache", "ci-runners-tls"])
      and all(w in _ci_vap_text for w in ("hostUsers == false", "automountServiceAccountToken == false",
                                          "!has(c.envFrom)", "'mainbus-customer'", "^ci-[0-9a-f]{16}$",
                                          "variables.pod.securityContext.seLinuxOptions.type == 'container_engine_t'",
                                          "has(variables.pod.securityContext.seLinuxOptions.level)"))
      and _CI_LEVEL_CEL in " ".join(_ci_vap_text.split())
      and all(f"!has(variables.pod.securityContext.seLinuxOptions.{f})" in _ci_vap_text for f in ("user", "role"))
      and "variables.containers.all(c, !has(c.securityContext) || !has(c.securityContext.seLinuxOptions))"
          in " ".join(_ci_vap_text.split())
      and re.fullmatch(_CI_LEVEL_CEL.split("'")[1], _ci_pod_selinux.get("level", "")) is not None
      and "spc_t" not in _ci_vap_text,
      "mainbus-ci's Jobs: an admission policy lets in only the job pod's shape (its user namespace, no token, the "
      "spawner's two images, no Secret in the environment, SELinux options on the pod alone, the type "
      "container_engine_t and a level s0:cA,cB, the Secrets the job pod mounts, of ci-runners-tls the ca.crt "
      "alone, and never the password)")
# The runner's two configurations: the shared cache server, or a cache of
# the job's own without the shared secret (the spawner's choice, by the
# organisations it serves).
_ci_rc = (_ci_docs_all.get(("ConfigMap", "runner-config"), {}).get("data") or {})
_ci_rc_y = {k: yaml.safe_load(v) for k, v in _ci_rc.items()}
check(sorted(_ci_rc_y) == ["config-own-cache.yaml", "config.yaml"]
      and (_ci_rc_y["config.yaml"].get("cache") or {}).get("external_server") == "http://runner-cache.mainbus-ci.svc:4000/"
      and _ci_rc_y["config-own-cache.yaml"].get("cache") == {"enabled": True}
      and {k: v for k, v in _ci_rc_y["config.yaml"].items() if k != "cache"}
      == {k: v for k, v in _ci_rc_y["config-own-cache.yaml"].items() if k != "cache"},
      "the runner's configurations differ only in the cache: the shared server, or one of the job's own")
_ci_ns = yaml.safe_load((ROOT / "platform/namespaces/mainbus-ci.yaml").read_text())
check((_ci_ns.get("metadata") or {}).get("labels") == {"pod-security.kubernetes.io/enforce": "baseline",
                                                       "pod-security.kubernetes.io/warn": "restricted",
                                                       "pod-security.kubernetes.io/audit": "restricted"},
      "mainbus-ci enforces Pod Security baseline, warns and audits restricted, and is no customer namespace")
_ci_cnps = {n: d for (k, n), d in _ci_docs_all.items() if k == "ClusterNetworkPolicy"}
_ci_cnp = _ci_cnps.get("mainbus-ci-boundary", {})
_ci_cnp_s = _ci_cnp.get("spec") or {}
_ci_peers = {k for r in _ci_cnp_s.get("egress") or [] if isinstance(r.get("to"), list) for p in r["to"] for k in p}
_CI_CLUSTER_RULE = {"name": "cluster", "action": "Deny", "to": [{"namespaces": {"matchExpressions": [
    {"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": ["mainbus-ci"]}]}}]}
check(_ci_cnp_s.get("tier") == "Admin" and _ci_cnp_s.get("priority") == 150 and _ci_cnp_s.get("subject") == {
          "namespaces": {"matchLabels": {"kubernetes.io/metadata.name": "mainbus-ci"}}}
      and _ci_peers <= {"pods", "namespaces"} and not _ci_cnp_s.get("ingress")
      and [(r.get("name"), r.get("action")) for r in _ci_cnp_s.get("egress") or []]
      == [("cluster-dns", "Pass"), ("traefik", "Pass"), ("own-namespace", "Pass"), ("cluster", "Deny"),
          ("nodes-and-private-networks", "Deny")]
      and (_ci_cnp_s.get("egress") or [{}, {}])[-2] == _CI_CLUSTER_RULE
      and (_ci_cnp_s.get("egress") or [{}])[-1] == {
          "name": "nodes-and-private-networks", "action": "Deny", "to": "${ci_private_peers}"},
      "mainbus-ci's boundary: an Admin ClusterNetworkPolicy (150), pods and namespaces peers (Calico converts "
      "them), passing DNS, Traefik and its own namespace, then denying every other namespace, and the nodes and "
      "private networks whole (${ci_private_peers}, networks peers), every port")
# The spawner alone reaches the API server, on the nodes' addresses: a policy
# of its own before the boundary, so its Pass never reaches a job pod.
_ci_api = (_ci_cnps.get("mainbus-ci-spawner-api") or {}).get("spec") or {}
check(sorted(_ci_cnps) == ["mainbus-ci-boundary", "mainbus-ci-spawner-api"] and _ci_api == {
          "tier": "Admin", "priority": 149,
          "subject": {"pods": {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mainbus-ci"}},
                               "podSelector": {"matchLabels": {"app.kubernetes.io/name": "runner-spawner"}}}},
          "egress": [{"name": "api-server", "action": "Pass", "to": "${ci_private_peers}",
                      "protocols": [{"tcp": {"destinationPort": {"number": 6443}}}]}]}
      and (((_ci_spawner.get("spec") or {}).get("template") or {}).get("metadata") or {}).get(
          "labels", {}).get("app.kubernetes.io/name") == "runner-spawner",
      "mainbus-ci-spawner-api: an Admin ClusterNetworkPolicy (149, before the boundary) whose subject is the "
      "spawner's pods alone, passing TCP 6443 on the nodes and private networks and nothing else")
# The networks the boundary denies (ansible/filter_plugins/mainbus_ci.py):
# RFC 1918, RFC 6598 and link-local, in this order, then what each
# environment adds. Every environment's own ranges inside them (the
# preflight requires the pod, Service and VPN peer networks private).
check(CI.PRIVATE_NETWORKS == ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16")
      and CI.NETWORKS_PER_PEER == 25,
      f"ci_private_peers starts with RFC 1918, RFC 6598 and link-local ({CI.PRIVATE_NETWORKS}), at most 25 "
      f"networks a peer (the CRD's limit)")
_ci_many = json.loads(CI.mainbus_ci_private_peers(
    {"network": {"cidr": "198.51.100.0/24"}, "firewall": {"node_networks": ["198.51.100.0/25", "10.9.0.0/16"]}},
    [f"203.0.113.{i}" for i in range(1, 31)] + ["198.51.100.7", "10.0.0.5", "node.example", "", "2001:db8::1"]))
check([len(p["networks"]) for p in _ci_many] == [25, 11] and all(set(p) == {"networks"} for p in _ci_many)
      and _ci_many[0]["networks"][:6] == [*CI.PRIVATE_NETWORKS, "198.51.100.0/24"]
      and _ci_many[0]["networks"][6:8] == ["203.0.113.1/32", "203.0.113.2/32"]
      and _ci_many[-1]["networks"][-1] == "203.0.113.30/32"
      and json.loads(CI.mainbus_ci_private_peers({}, [])) == [{"networks": list(CI.PRIVATE_NETWORKS)}],
      f"mainbus_ci_private_peers: a public node network once (not the networks and addresses inside it), every "
      f"public address as a /32 in address order, nothing private twice, no hostname or IPv6, 25 networks a peer "
      f"({_ci_many})")
_ci_dd = _ci_docs_all.get(("NetworkPolicy", "mainbus-ci-default-deny"), {}).get("spec") or {}
check(_ci_dd == {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]},
      "mainbus-ci denies by default, both ways, in its own NetworkPolicies")
_ci_quota = (_ci_docs_all.get(("ResourceQuota", "ci-quota"), {}).get("spec") or {}).get("hard") or {}
check(set(_ci_quota) == {"requests.cpu", "requests.memory", "limits.memory", "requests.ephemeral-storage",
                         "limits.ephemeral-storage", "requests.storage", "persistentvolumeclaims", "pods",
                         "services.loadbalancers", "services.nodeports"}
      and _ci_quota["services.loadbalancers"] == _ci_quota["services.nodeports"] == "0"
      and all(str(_ci_quota[k]).startswith("${ci_quota_") for k in _ci_quota
              if k.split(".")[0] in ("requests", "limits", "pods") and k != "requests.storage")
      and ("LimitRange", "ci-limits") in _ci_docs_all,
      "mainbus-ci's quota: CPU, memory, ephemeral storage, storage, pods, no LoadBalancer or NodePort, the cap's "
      "values from the environment; a LimitRange")
# The code's defaults give 2 jobs of 1 CPU and 2 GiB requested,
# plus the spawner and the cache server.
check(CI.mainbus_ci_flux_variables({}, ROOT) == {
          "ci_jobs": "2", "ci_quota_requests_cpu": "2020m", "ci_quota_requests_memory": "4192Mi",
          "ci_quota_limits_memory": "10560Mi", "ci_quota_requests_ephemeral_storage": "6176Mi",
          "ci_quota_limits_ephemeral_storage": "33088Mi", "ci_quota_pods": "5"}
      and CI.mainbus_ci_flux_variables({"ci_runners": {"jobs": 0}}, ROOT)["ci_quota_requests_cpu"] == "20m"
      and CI.mainbus_ci_problems({"ci_runners": {"jobs": 21}}, "e") and CI.mainbus_ci_problems(
          {"ci_runners": {"jobs": True}}, "e") and not CI.mainbus_ci_problems({"ci_runners": {"jobs": 0}}, "e")
      and CI.mainbus_ci_problems({"ci_runners": {"job": 2}}, "e")
      and CI.mainbus_ci_flux_variables({}, ROOT / "tests/sizing/fixture") == {},
      f"the CI quota by default: two jobs of 1 CPU and 2 GiB requested, the spawner and the cache server "
      f"({CI.mainbus_ci_flux_variables({}, ROOT)}); ci_runners.jobs a whole number from 0 to 20")
_ci_ks = yaml.safe_load((ROOT / "layouts/base/ci-runners.yaml").read_text())
check({x["name"] for x in _ci_ks["spec"].get("dependsOn") or []}
      == {"namespaces", "ci-runners-secrets", "forgejo-certificate", "forgejo-customer-objects", "customer-policy",
          "calico-tiers", "longhorn", "traefik"},
      "ci-runners waits for its secrets, its trust in git.<domain>, the account mainbus-ci, the PriorityClass, "
      "Calico's tiers, Longhorn and Traefik")
code_wide(False)
# <<< CI runners <<<
# Node recovery (node_base tasks/recovery.yml;
# https://docs.hardstaq.com/mainbus/maintenance.html#a-node-cut-off-from-the-network):
# the hung task detector always, its panic and the watchdog only with
# node_recovery on, off by default; the hung task timeout above
# open-iscsi's 120 s replacement timeout, so a path that recovers never
# reboots its node; and the role checks what the node runs. Checks of the
# code and its render, skipped with --env-only.
code_wide(True)


def _recovery(name):
    f = OUT / f"node-recovery-{name}"
    return f.read_text() if f.exists() else ""


def _sysctls(text):
    return dict(tuple(p.strip() for p in line.split("=", 1)) for line in text.splitlines()
                if "=" in line and not line.lstrip().startswith("#"))


_rec_on, _rec_off = _sysctls(_recovery("True-sysctl.conf")), _sysctls(_recovery("False-sysctl.conf"))
_rec_keys = {"kernel.hung_task_timeout_secs", "kernel.hung_task_check_interval_secs", "kernel.hung_task_panic",
             "kernel.panic"}
check(set(_rec_on) == set(_rec_off) == _rec_keys
      and _rec_on["kernel.hung_task_panic"] == "1" and _rec_off["kernel.hung_task_panic"] == "0"
      and _rec_on["kernel.hung_task_timeout_secs"] == _rec_off["kernel.hung_task_timeout_secs"]
      and int(_rec_on["kernel.hung_task_timeout_secs"]) > 128
      and 0 < int(_rec_on["kernel.hung_task_check_interval_secs"]) < int(_rec_on["kernel.hung_task_timeout_secs"])
      and _rec_on["kernel.panic"] == _rec_off["kernel.panic"] == "10",
      f"node recovery's sysctls: the detector on either way, above 128 s, the panic only with node_recovery, "
      f"kernel.panic the kubelet's 10 ({_rec_on}, {_rec_off})")
_wd_on = re.findall(r"^RuntimeWatchdogSec=(\S+)$", _recovery("True-watchdog.conf"), re.M)
_wd_off = re.findall(r"^RuntimeWatchdogSec=(\S+)$", _recovery("False-watchdog.conf"), re.M)
check(_recovery("True-watchdog.conf").count("[Manager]") == 1 and _wd_off == ["0"]
      and len(_wd_on) == 1 and _wd_on[0].isdigit() and int(_wd_on[0]) >= 30,
      f"node recovery arms systemd's watchdog only with node_recovery ({_wd_on}, {_wd_off})")
check(GROUP_VARS_ALL.get("mainbus_node_recovery_default") is False
      and _recovery("env-sysctl.conf") == _recovery("False-sysctl.conf")
      and _recovery("env-watchdog.conf") == _recovery("False-watchdog.conf"),
      "node_recovery is off by default and off in the rendered sample (the maintenance page: the drill decides)")
_nb_main_text = (ROOT / "ansible/roles/node_base/tasks/main.yml").read_text()
_nb_rec_text = (ROOT / "ansible/roles/node_base/tasks/recovery.yml").read_text()
check("ansible.builtin.include_tasks: recovery.yml" in _nb_main_text
      and _nb_main_text.find("include_tasks: recovery.yml") < _nb_main_text.find("include_tasks: hcloud.yml")
      and 0 <= _nb_rec_text.find("src: mainbus-node-recovery.sysctl.conf.j2")
      < _nb_rec_text.find("argv: [sysctl, \"--load=") < _nb_rec_text.find("src: mainbus-watchdog.conf.j2")
      < _nb_rec_text.find("daemon_reexec: true") < _nb_rec_text.find("that: node_base_recovery_problems | length == 0"),
      "node_base writes and applies the recovery sysctls, then the watchdog drop-in with systemd re-executed, "
      "then checks what the node runs, on every provider")
code_wide(False)
_sd_check = next((t for t in rke2_main_tasks
                  if t.get("name") == "Check that a shutdown waits for the kubelet to stop the pods"), {})
check({"rke2_server_logind_delay_ok | bool", "rke2_server_shutdown_lock_held | bool"}
      <= set((_sd_check.get("ansible.builtin.assert") or {}).get("that") or []) and not _sd_check.get("when")
      and rke2_main.find("- name: Restart RKE2 to apply its configuration") < rke2_main.find(
          "- name: Check that a shutdown waits for the kubelet to stop the pods"),
      "every rke2_server run fails a server whose logind limit or kubelet delay lock is missing, after any restart")
# Longhorn's pods are in that 1000000000 group only with the chart's own
# class: longhorn-critical (value 1000000000) unless a value moves them.
_lh_release = (ROOT / "platform/longhorn/helmrelease.yaml").read_text()
check("priorityClass" not in _lh_release,
      "Longhorn keeps its chart's priority class longhorn-critical, the kubelet's shutdown group above the workloads")
if LV:
    sd_verdicts_path = OUT / "rke2-shutdown-verdicts.json"
    sd_verdicts = json.loads(sd_verdicts_path.read_text()) if sd_verdicts_path.exists() else {}
    check(sd_verdicts == {"kubelet": {"defaults": False, "on": True, "two_phase": False, "other_seconds": False},
                          "logind": {"default": False, "on": True, "more": True, "unreadable": False},
                          "inhibit": {"kubelet": True, "none": False, "others": False}, "total": sd_total},
          f"the running kubelet's table, logind's limit and the kubelet's delay lock are read as on only when right "
          f"({sd_verdicts})")
# Pods leave a lost node after rke2_server_pod_eviction_seconds, not the 300 s
# default (measured on the lab: the platform database's failover waited
# for its operator's eviction). One kube-apiserver-arg without +, in
# config.yaml; every drop-in appends to it.
rke2_defaults = yaml.safe_load((RKE2_ROLE / "defaults/main.yml").read_text())
evict_n = rke2_defaults.get("rke2_server_pod_eviction_seconds")
if LV:
    apiserver_args = first.get("kube-apiserver-arg", [])
    check(isinstance(evict_n, int) and 30 <= evict_n < 300
          and f"default-not-ready-toleration-seconds={evict_n}" in apiserver_args
          and f"default-unreachable-toleration-seconds={evict_n}" in apiserver_args
          and apiserver_args == joiner.get("kube-apiserver-arg"),
          f"every server's API server evicts pods from a lost node after {evict_n} s, between 30 and 300")
    apiserver_dropins = [p.name for p in OUT.glob("rke2-*.yaml") if not p.name.startswith("rke2-config-")
                         and "kube-apiserver-arg" in (yaml.safe_load(p.read_text()) or {})]
    check(not apiserver_dropins and "kube-apiserver-arg+" in dropin,
          "the drop-ins append to kube-apiserver-arg (+) and none replaces config.yaml's list"
          + (f" ({', '.join(apiserver_dropins)})" if apiserver_dropins else ""))
check("rke2_server_pod_eviction_running" in rke2_restart_when and "rke2_server_pod_eviction_running" in rke2_restart,
      "an API server started without the eviction timeouts restarts RKE2, checked after the restart")
if LV:
    evict_verdicts_path = OUT / "rke2-pod-eviction-verdicts.json"
    evict_verdicts = json.loads(evict_verdicts_path.read_text()) if evict_verdicts_path.exists() else {}
    check(evict_verdicts == {"on": True, "defaults": False, "one_only": False, "other_container": False},
          f"the running API server's eviction timeouts are read as on only when both are its own flags ({evict_verdicts})")
# The operator's peer: after Flux and cluster access, through the Kubernetes
# API (kubectl exec into the pod), never the VPN-only ingress; written next
# to the kubeconfig, mode 0600; secrets never logged.
check("46-vpn-operator.yml" in order and order.index("46-vpn-operator.yml") > order.index("45-cluster-access.yml"),
      "mainbus up creates the operator's peer after Flux and cluster access")
VOP = ROOT / "ansible/roles/vpn_operator_peer"
vop_text = "\n".join(p.read_text() for p in sorted(VOP.rglob("*")) if p.is_file()) if VOP.is_dir() else ""
vop_tasks = [t for f in sorted((VOP / "tasks").glob("*.yml")) for t in flat(yaml.safe_load(f.read_text()) or [])] \
    if VOP.is_dir() else []
check(vop_defaults.get("vpn_operator_peer_conf") == "{{ mainbus_secrets_dir }}/wg-{{ mainbus_environment }}.conf"
      and any((t.get("ansible.builtin.copy") or {}).get("mode") == "0600"
              and (t.get("ansible.builtin.copy") or {}).get("dest") == "{{ vpn_operator_peer_conf }}"
              and t.get("no_log") is True for t in vop_tasks),
      "the operator's client configuration goes to environments/<env>/.secrets/wg-<env>.conf, mode 0600, unlogged")
# wg-quick and NetworkManager name the interface after that file (bin/mainbus
# vpn-import, cli/src/run/vpn.rs): wg-<env> must fit Linux's 15 characters (IFNAMSIZ less its
# NUL). The samples are mainbus test's own, which nothing brings up (examples/,
# refused by every live verb): their names never become an interface.
_wg_long = [f"wg-{e}" for e in ALL_ENVS if len(f"wg-{e}") > 15 and not (SAMPLES and e in (LIBVIRT_SAMPLE, HCLOUD_SAMPLE))]
check(not _wg_long and 'let conn = run.loc.get("wg_iface")' in (ROOT / "cli/src/run/vpn.rs").read_text()
      and '"wg_iface": f"wg-{name}"' in (ROOT / "scripts/mainbus_locate.py").read_text(),
      f"every environment's VPN interface wg-<env> fits 15 characters (too long: {_wg_long})")
check(vop_defaults.get("vpn_operator_peer_dns") == ["{{ mainbus_vpn_dns_ip }}"]
      and vop_defaults.get("vpn_operator_peer_allowed_ips") == ["{{ mainbus_service_cidr }}"]
      and vop_defaults.get("vpn_operator_peer_endpoint") == "{{ mainbus_env.vpn.endpoint }}",
      "the operator's peer: DNS the VPN resolver (.53 of the service CIDR, not the cluster CoreDNS), AllowedIPs "
      "the service CIDR, endpoint "
      "vpn.endpoint of environment.yml")
check(bool(vop_text) and "https://" not in vop_text and "exec -i deploy/wg-portal" in vop_text
      and "-K <(printf" in vop_text,
      "the operator role reaches wg-portal's API by kubectl exec, with the token from the pod's environment")
vop_calls = [t for t in vop_tasks if "vpn_operator_peer_exec" in str(t.get("ansible.builtin.command", ""))]
vop_facts = [t for t in vop_tasks if "ansible.builtin.set_fact" in t and "vpn_operator_peer_body" in str(t)]
check(len(vop_calls) == 1 and vop_calls[0].get("no_log") is True and vop_facts
      and all(t.get("no_log") is True for t in vop_facts)
      and "vpn_operator_peer_request | to_json" in str(vop_calls[0]["ansible.builtin.command"].get("stdin")),
      "the operator role makes every API call in one no_log task, request bodies on stdin, and logs no answer")
# >>> The VPN clients' resolver (platform/vpn-dns, ADR-0026) >>>
# CoreDNS of its own for wg-portal's peers: RKE2's image by digest, its own
# restricted namespace, a pinned address from its offset, DNS only from
# wg-portal's pod, the platform names and int.<domain> as the cluster CoreDNS
# answers them, and everything else from the node's resolvers, never from
# the cluster CoreDNS.
VDNS = ROOT / "platform/vpn-dns"
VDNS_NS = "mainbus-vpn-dns"
vdns_rel = (release.get("networking") or {}).get("vpn_dns") or {}
_cd_rel_image = str(((release.get("networking") or {}).get("coredns") or {}).get("image"))
check(vdns_rel.get("manifests_dir") == "vpn-dns"
      and re.fullmatch(r"[^@]+@sha256:[0-9a-f]{64}", str(vdns_rel.get("image"))) is not None
      and str(vdns_rel.get("image")).split("@")[0] == _cd_rel_image,
      f"release file pins the VPN resolver to RKE2's CoreDNS image {_cd_rel_image}, by digest (networking.vpn_dns)")
vdns_k = yaml.safe_load((VDNS / "kustomization.yaml").read_text()) if (VDNS / "kustomization.yaml").exists() else {}
vdns_docs = [d for r in vdns_k.get("resources", []) if (VDNS / r).is_file()
             for d in yaml.safe_load_all((VDNS / r).read_text()) if d]


def vdns_kind(kind):
    return [d for d in vdns_docs if d.get("kind") == kind]


check(bool(vdns_docs) and all((d.get("metadata") or {}).get("namespace") == VDNS_NS
                              for d in vdns_docs if d.get("kind") != "Namespace")
      and [d["metadata"]["name"] for d in vdns_kind("Namespace")] == [VDNS_NS]
      and (vdns_kind("Namespace")[0]["metadata"].get("labels") or {}).get("pod-security.kubernetes.io/enforce")
      == "restricted",
      f"platform/vpn-dns: its own namespace {VDNS_NS}, Pod Security restricted enforced, every object in it")
_vcm = vdns_k.get("configMapGenerator") or []
check(_vcm == [{"name": "vpn-dns-corefile", "namespace": VDNS_NS, "files": ["Corefile"]}],
      "platform/vpn-dns: the Corefile is a generated ConfigMap (its hash is taken before Flux substitutes, so a "
      "changed variable rolls no pod: reload, below, reads it again)")


def corefile(text):
    """A Corefile as [(server keys, [(plugin, args, [children])])]: enough of
    CoreDNS's syntax for this file (comments, quoted strings, nested blocks)."""
    toks = []
    for line in text.splitlines():
        line = re.sub(r'^(([^"#]|"[^"]*")*)#.*$', r"\1", line)
        # A Flux variable (${name}) is part of its word, not a block.
        toks += re.findall(r'"[^"]*"|(?:\$\{\w+\}|[^\s{}"])+|[{}]', line) + ["\n"]

    def block(i):
        out = []
        while i < len(toks) and toks[i] != "}":
            if toks[i] == "\n":
                i += 1
                continue
            words = []
            while i < len(toks) and toks[i] not in ("\n", "{", "}"):
                words.append(toks[i])
                i += 1
            kids = []
            if i < len(toks) and toks[i] == "{":
                kids, i = block(i + 1)
                i += 1
            out.append((words[0], words[1:], kids))
        return out, i

    return [(" ".join([k, *a]), kids) for k, a, kids in block(0)[0]]


_vcf_text = (VDNS / "Corefile").read_text() if (VDNS / "Corefile").exists() else ""
_vcf = dict(corefile(_vcf_text))
check(list(_vcf) == ["${mainbus_domain}:1053", "int.${mainbus_domain}:1053", ".:1053"],
      f"VPN resolver: three server blocks, <domain>, int.<domain> and the root, on 1053 ({list(_vcf)})")
_vdom = _vcf.get("${mainbus_domain}:1053", [])
_vint = _vcf.get("int.${mainbus_domain}:1053", [])
_vroot = _vcf.get(".:1053", [])
_vhosts = next((kids for n, _a, kids in _vdom if n == "hosts"), [])
_vanswered = {h for n, a, _k in _vhosts if n == "${traefik_vpn_ip}" for h in a}
check([n for n, _a, _k in _vdom] == ["errors", "hosts", "prometheus", "forward", "cache"]
      and all(n in ("${traefik_vpn_ip}", "ttl", "fallthrough") for n, _a, _k in _vhosts)
      and ("fallthrough", [], []) in _vhosts
      and _vanswered == platform_hosts and _vanswered == answered,
      f"VPN resolver, <domain>: exactly the platform Ingress hosts to traefik-vpn, as the cluster CoreDNS answers "
      f"them ({sorted(_vanswered ^ platform_hosts) or 'same'}); other names under the domain upstream")
check([(n, a, k) for n, a, k in _vint]
      == [("errors", [], []),
          ("template", ["IN", "A"], [("answer", ['"{{ .Name }} 30 IN A ${traefik_vpn_ip}"'], [])]),
          ("template", ["ANY", "ANY"], [("rcode", ["NOERROR"], [])]),
          ("prometheus", [":9153"], [])]
      and [(p, " ".join(a) or None) for p, a, _k in _vint if p == "template"]
      == [(p, a) for p, a, _c in cd_int_plugins if p == "template"],
      "VPN resolver, int.<domain>: A traefik-vpn for every name, any other type NOERROR and empty, nothing "
      "forwarded; the same templates as the cluster CoreDNS")
_vplugins = [(n, a, k) for _s, block_ in _vcf.items() for n, a, k in block_]
_vforwards = [(a, k) for n, a, k in _vplugins if n == "forward"]
check([n for n, _a, _k in _vroot] == ["errors", "health", "ready", "prometheus", "forward", "cache", "loop",
                                      "reload", "loadbalance"]
      and len(_vforwards) == 2
      and all(a == [".", "/etc/resolv.conf"] and k == [("max_concurrent", ["1000"], [])] for a, k in _vforwards)
      and not [n for n, _a, _k in _vplugins if n in ("kubernetes", "file", "auto", "secondary")],
      "VPN resolver: the root and <domain> forward only to /etc/resolv.conf, bounded (max_concurrent), int.<domain> "
      "never; no kubernetes plugin, nothing else served; reload in the root block, so a Flux variable changed "
      "under the ConfigMap's unchanged name is read again")
vdns_dep = (vdns_kind("Deployment") or [{}])[0]
vdns_ps = pod_spec(vdns_dep) if vdns_dep else {}
vdns_c = (vdns_ps.get("containers") or [{}])
vdns_sc = (vdns_c[0].get("securityContext") or {})
vdns_psc = vdns_ps.get("securityContext") or {}
# dnsPolicy Default: /etc/resolv.conf is the node's, so the forwards above
# never reach the cluster CoreDNS (ClusterFirst would send them there).
check(vdns_ps.get("dnsPolicy") == "Default" and len(vdns_c) == 1 and not vdns_ps.get("initContainers"),
      "VPN resolver: dnsPolicy Default, so what it forwards goes to the node's resolvers, not the cluster CoreDNS")
check(vdns_c[0].get("image") == vdns_rel.get("image"),
      "VPN resolver runs the release file's image (networking.vpn_dns)")
check(vdns_psc.get("runAsNonRoot") is True and isinstance(vdns_psc.get("runAsUser"), int) and vdns_psc["runAsUser"] > 0
      and vdns_psc.get("seccompProfile") == {"type": "RuntimeDefault"}
      and vdns_sc.get("allowPrivilegeEscalation") is False and vdns_sc.get("readOnlyRootFilesystem") is True
      and vdns_sc.get("capabilities") == {"drop": ["ALL"]}
      and vdns_ps.get("automountServiceAccountToken") is False
      and not vdns_ps.get("hostNetwork") and not vdns_ps.get("hostPID"),
      "VPN resolver: non-root, no capability, read-only root, RuntimeDefault seccomp, no service account token")
_vres = vdns_c[0].get("resources") or {}
check(has_requests(_vres) and "memory" in (_vres.get("limits") or {}) and "cpu" not in (_vres.get("limits") or {}),
      "VPN resolver: CPU and memory requests, a memory limit, no CPU limit")
_vports = {(p.get("name"), p.get("protocol"), p.get("containerPort")) for p in vdns_c[0].get("ports") or []}
check(_vports == {("dns", "UDP", 1053), ("dns-tcp", "TCP", 1053), ("metrics", "TCP", 9153)},
      f"VPN resolver: the container's ports are the Corefile's 1053 (UDP, TCP) and 9153 ({sorted(_vports)})")
_vsel = (vdns_dep.get("spec", {}).get("selector") or {}).get("matchLabels") or {}
_vpdb = (vdns_kind("PodDisruptionBudget") or [{}])[0].get("spec") or {}
_vtsc = vdns_ps.get("topologySpreadConstraints") or [{}]
check(vdns_dep.get("spec", {}).get("replicas") == 2 and _vpdb.get("minAvailable") == 1
      and _vpdb.get("selector") == {"matchLabels": _vsel}
      and _vtsc[0].get("topologyKey") == "kubernetes.io/hostname"
      and _vtsc[0].get("whenUnsatisfiable") == "DoNotSchedule",
      "VPN resolver: two replicas, a PDB that keeps one, one per node")
vdns_svc = (vdns_kind("Service") or [{}])[0].get("spec") or {}
_vsvc_ports = [(p.get("name"), p.get("protocol"), p.get("port"), p.get("targetPort"))
               for p in vdns_svc.get("ports") or []]
check(vdns_svc.get("clusterIP") == "${vpn_dns_ip}" and vdns_svc.get("selector") == _vsel
      and _vsvc_ports == [("dns", "UDP", 53, "dns"), ("dns-tcp", "TCP", 53, "dns-tcp"),
                          ("metrics", "TCP", 9153, "metrics")],
      f"VPN resolver: its Service at the pinned ${{vpn_dns_ip}}, port 53 to the pods' 1053 ({_vsvc_ports})")
for env in ENVS:
    check(FLUX_VARS[env].get("vpn_dns_ip") == str(NETS[env]["vpn_dns"])
          and NETS[env]["vpn_dns"] in NETS[env]["service"] and NETS[env]["vpn_dns"] != NETS[env]["cluster_dns"],
          f"{env}: the VPN resolver's address {NETS[env]['vpn_dns']} is in the service CIDR the peers route, apart "
          "from the cluster CoreDNS")
# Only wg-portal's pod asks it (every VPN client arrives masqueraded to its
# address); the port after kube-proxy, 1053. Metrics open for Alloy on the
# host network. Out: DNS only.
vdns_np = (vdns_kind("NetworkPolicy") or [{}])[0].get("spec") or {}
_v53 = [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]
_v1053 = [{"protocol": "UDP", "port": 1053}, {"protocol": "TCP", "port": 1053}]
check(vdns_np.get("podSelector") == {"matchLabels": _vsel}
      and sorted(vdns_np.get("policyTypes") or []) == ["Egress", "Ingress"]
      and vdns_np.get("ingress") == [
          {"from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": WGP_NS}},
                     "podSelector": {"matchLabels": sel}}], "ports": _v1053},
          {"ports": [{"protocol": "TCP", "port": 9153}]}]
      and vdns_np.get("egress") == [{"ports": _v53}],
      "VPN resolver NetworkPolicy: DNS (1053) only from wg-portal's pod, metrics from any source, egress DNS only")
check(any(r.get("to") == [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": VDNS_NS}},
                           "podSelector": {"matchLabels": _vsel}}] and r.get("ports") == _v1053
          for r in wgp_np_out),
      "wg-portal NetworkPolicy: egress to the VPN resolver's pods on 1053")
# Scraped through a ServiceMonitor on the Service's metrics port; its own
# Flux Kustomization after vpn-dns (the namespace) and monitoring-metrics
# (the CRD); vpn-dns waits for nothing.
_vsm = [d for f in sorted((VDNS / "monitoring").glob("*.yaml")) for d in yaml.safe_load_all(f.read_text())
        if d and d.get("kind") == "ServiceMonitor"]
_vsvc_labels = ((vdns_kind("Service") or [{}])[0].get("metadata") or {}).get("labels") or {}
check(len(_vsm) == 1 and _vsm[0]["metadata"].get("namespace") == VDNS_NS
      and _vsm[0]["spec"].get("endpoints") == [{"port": "metrics", "path": "/metrics", "interval": "60s"}]
      and all(_vsvc_labels.get(k) == v for k, v in _vsm[0]["spec"]["selector"]["matchLabels"].items())
      and "monitoring" not in vdns_k.get("resources", []),
      "vpn-dns-monitoring: one ServiceMonitor on the Service's metrics port; vpn-dns does not apply it itself")
for env in ENVS:
    _vk, _vm = cluster_spec(env, "vpn-dns"), cluster_spec(env, "vpn-dns-monitoring")
    check(_vk.get("path") == "./platform/vpn-dns" and _vk.get("wait") is True and not _vk.get("dependsOn")
          and _vm.get("path") == "./platform/vpn-dns/monitoring"
          and sorted(d["name"] for d in _vm.get("dependsOn", [])) == ["monitoring-metrics", "vpn-dns"],
          f"{env}: vpn-dns waits for nothing; vpn-dns-monitoring applies the ServiceMonitor after it and "
          "monitoring-metrics")
check(not [p for p in VDNS.rglob("*") if p.is_file() and re.search("[\\u2013\\u2014]", p.read_text())],
      "VPN resolver: no en or em dashes in its files")
# <<< The VPN clients' resolver <<<
# No en or em dashes in what this adds.
vpn_files = [p for p in WGP.rglob("*") if p.is_file()] + [p for p in VOP.rglob("*") if p.is_file()] \
    + [FLUX / e / f for e in ENVS for f in ("wg-portal.yaml", "wg-portal-secrets.yaml",
                                                          "wg-portal-certificate.yaml")]
check(not [p for p in vpn_files if p.exists() and re.search("[\u2013\u2014]", p.read_text())],
      "VPN: no en or em dashes in its files")
# <<< VPN <<<

# >>> CRD policy >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# helm-controller's install.crds and upgrade.crds apply only to a chart's
# crds/ directory (and its subcharts'). Charts that render their CRDs as
# templates carry no policy, so it cannot suggest they are handled there.
# Checked in the pinned tarballs (helm pull): of the charts
# here only kube-prometheus-stack installs one, in its crds subchart
# (charts/crds/crds/). alloy's crds subchart is off (crds.create: false) and
# loki's sits under the disabled rollout-operator. longhorn 1.12.1 to 1.13.1
# (templates/crds.yaml), cloudnative-pg 0.29.1 and 0.29.2 (templates/crds/) and
# cert-manager v1.21.2 to v1.21.4 (templates/crd-*.yaml) have no crds/ at all.
CRDS_DIR = {"monitoring-metrics"}
with_policy = sorted({f.parent.name for f in (ROOT / "platform").glob("*/*.yaml")
                      for doc in yaml.safe_load_all(f.read_text())
                      if doc and doc.get("kind") == "HelmRelease"
                      and any("crds" in (doc["spec"].get(s) or {}) for s in ("install", "upgrade"))})
check(with_policy == sorted(CRDS_DIR),
      f"only charts with a crds/ directory set install.crds or upgrade.crds ({with_policy})")
code_wide(False)
# <<< CRD policy <<<

# >>> Node firewall (ADR-0028, https://docs.hardstaq.com/mainbus/node-firewall.html) >>>
# Every socket a node listens on outside loopback (ss -lntup on the lab's
# three nodes), and who may reach it: nodes (the inventory's
# node addresses and firewall.node_networks), pods (RKE2's pod network, for
# pods on the same node; pods elsewhere arrive masqueraded as their node),
# operators (firewall.operator_sources). An empty set is closed on purpose:
# only loopback reaches it.
FW_LISTENING = {
    ("tcp", 22): {"operators"},                      # sshd
    ("tcp", 6443): {"operators", "nodes", "pods"},   # kube-apiserver, the VIP included
    ("tcp", 9345): {"nodes"},                        # RKE2 supervisor: join, certificates
    ("tcp", 2379): {"nodes"},                        # etcd client, used when a server joins
    ("tcp", 2380): {"nodes"},                        # etcd peers
    ("tcp", 2381): {"nodes"},                        # etcd metrics, scraped by Alloy
    ("tcp", 10249): {"nodes"},                       # kube-proxy metrics, scraped by Alloy
    ("tcp", 10250): {"nodes", "pods"},               # kubelet: API server, metrics-server, Alloy
    ("tcp", 10257): {"nodes"},                       # kube-controller-manager metrics, Alloy
    ("tcp", 10259): {"nodes"},                       # kube-scheduler metrics, Alloy
    ("tcp", 12345): {"nodes"},                       # Alloy's clustering between its instances
    ("udp", 8472): {"nodes"},                        # flannel VXLAN (Canal)
    ("tcp", 2112): set(),                            # kube-vip metrics: nothing scrapes them
    ("tcp", 8081): set(),                            # flannel health: the kubelet probes over loopback
    ("tcp", 9091): set(),                            # Felix metrics: nothing scrapes them
}
if LV:
    FW_RENDERED = OUT / "firewall.nft"
    fw_env = env_file(RENDERED_ENV)
    fw_e = fw_env["all"]["vars"]["mainbus_env"]
    fw_nodes = sorted(v["ansible_host"] for v in fw_env["all"]["children"]["mainbus_nodes"]["hosts"].values())

for env in ENVS:
    fw = env_file(env)["all"]["vars"]["mainbus_env"].get("firewall") or {}
    enabled = fw.get("enabled", True)
    check(isinstance(enabled, bool), f"{env}: firewall.enabled is true or false ({enabled!r})")
    bad = []
    for key in ("operator_sources", "node_networks"):
        for s in fw.get(key) or []:
            try:
                ip_network(str(s), strict=True)
            except ValueError:
                bad.append(s)
    check(not bad, f"{env}: firewall sources are addresses or networks {bad or ''}")
    check(not enabled or bool(fw.get("operator_sources")),
          f"{env}: an enabled firewall has an operator allowlist (firewall.operator_sources), or SSH is closed to everyone")
if LV:
    check(fw_e.get("firewall", {}).get("enabled") is True
          and fw_e["firewall"].get("operator_sources") == [fw_e["network"]["gateway"] + "/32"],
          f"{RENDERED_ENV}: the firewall is on, and the operator is the libvirt gateway (the workstation reaches the nodes "
          "through it)")

    fw_text = FW_RENDERED.read_text() if FW_RENDERED.exists() else ""
    check(fw_text.startswith("#!/usr/sbin/nft -f\n# Managed by MainBus"), "the firewall ruleset is rendered, with the Managed by MainBus header")
    fw_statements = [ln.strip() for ln in fw_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    check(fw_statements[:3] == ["table inet mainbus", "delete table inet mainbus", "table inet mainbus {"],
          "the ruleset replaces only table inet mainbus, in one transaction (create, delete, define)")
    check(not re.search(r"\bflush ruleset\b|\btable (ip|ip6|arp|bridge|netdev) |\btable inet (?!mainbus\b)", fw_text),
          "the ruleset names no other table and never flushes the whole ruleset (kube-proxy's, Calico's, flannel's)")
    # A set declared with `type ipv4_addr` by the node's nft (1.1.2 or later)
    # makes nft 1.1.0, the one in calico-node, segfault on every command that
    # reads the ruleset, so Felix never becomes Ready
    # (https://docs.hardstaq.com/mainbus/node-firewall.html#old-nft-readers).
    # `typeof` keys are read by every nft since 0.9.4.
    fw_set_keys = re.findall(r"^\s*set (\w+) \{\n\s*(\S+) ([^\n]*)$", fw_text, re.M)
    check(fw_set_keys and all(kw == "typeof" and key in ("ip saddr", "ip6 saddr") for _, kw, key in fw_set_keys),
          f"every set is declared with typeof ip saddr or ip6 saddr, never type (nft 1.1.0 in calico-node) {fw_set_keys}")

NFT = subprocess.run(["sh", "-c", "command -v nft && command -v unshare"], capture_output=True, text=True)
if LV:
    if NFT.returncode != 0:
        print("SKIP the firewall ruleset was not loaded: nft or unshare is missing on this workstation")
    else:
        # A user and network namespace of its own: the kernel takes the ruleset
        # (a stronger check than nft -c), and nothing on the workstation changes.
        loaded = subprocess.run(["unshare", "-rn", "sh", "-c", 'nft -f "$1" && nft -j list table inet mainbus', "sh",
                                 str(FW_RENDERED)], capture_output=True, text=True)
        if loaded.returncode != 0 and "Operation not permitted" in loaded.stderr and "unshare" in loaded.stderr:
            print(f"SKIP the firewall ruleset was not loaded: no unprivileged user namespaces ({loaded.stderr.strip()})")
        else:
            check(loaded.returncode == 0, f"the kernel accepts the firewall ruleset {loaded.stderr.strip() or ''}")
            objs = json.loads(loaded.stdout or '{"nftables": []}')["nftables"]
            chains = [o["chain"] for o in objs if "chain" in o]
            sets = {o["set"]["name"]: o["set"] for o in objs if "set" in o}
            rules = [o["rule"] for o in objs if "rule" in o]
            base = [c for c in chains if "hook" in c]
            check([(c["hook"], c["policy"]) for c in base] == [("input", "drop")],
                  f"one base chain, on input, policy drop; forward is not filtered "
                  f"{[(c.get('hook'), c.get('policy')) for c in base]}")

            def merged(spans):
                out = []
                for lo, hi in sorted(spans):
                    if out and lo <= out[-1][1] + 1:
                        out[-1][1] = max(out[-1][1], hi)
                    else:
                        out.append([lo, hi])
                return out

            def span(net):
                n = ip_network(net)
                return int(n.network_address), int(n.broadcast_address)

            # What a set covers, as merged address ranges: auto-merge joins
            # neighbouring addresses into ranges (10.77.0.11-10.77.0.13).
            def covers(name):
                spans = []
                for el in sets.get(name, {}).get("elem", []):
                    if isinstance(el, dict) and "prefix" in el:
                        spans.append(span(f"{el['prefix']['addr']}/{el['prefix']['len']}"))
                    elif isinstance(el, dict) and "range" in el:
                        spans.append((int(ip_address(el["range"][0])), int(ip_address(el["range"][1]))))
                    else:
                        spans.append(span(el))
                return merged(spans)

            def expect(addrs):
                return merged(span(a) for a in addrs)

            check(covers("nodes_v4") == expect(fw_nodes + (fw_e["firewall"].get("node_networks") or [])),
                  "the nodes' set is every inventory node address and firewall.node_networks")
            check(covers("operators_v4") == expect(fw_e["firewall"]["operator_sources"]),
                  "the operators' set is firewall.operator_sources")
            check(covers("pods_v4") == expect([str(NETS[RENDERED_ENV]["pod"])]),
                  f"the pods' set is the cluster's pod network ({NETS[RENDERED_ENV]['pod']})")

            # What each rule accepts: (source set, protocol, port). A rule with
            # neither is one of the generic ones, listed separately.
            allowed, generic = set(), []
            for r in rules:
                src, proto, ports, verdict = None, None, [], None
                for x in r["expr"]:
                    m = x.get("match")
                    if m and m["left"].get("payload", {}).get("field") == "saddr" and str(m["right"]).startswith("@"):
                        src = m["right"][1:].rsplit("_", 1)[0]
                    elif m and m["left"].get("payload", {}).get("field") == "dport":
                        proto = m["left"]["payload"]["protocol"]
                        right = m["right"]
                        ports = right["set"] if isinstance(right, dict) else [right]
                    elif "accept" in x:
                        verdict = "accept"
                if verdict != "accept":
                    continue
                if src:
                    allowed |= {(src, proto, p) for p in ports}
                else:
                    generic.append(r)
            expected = {(s, proto, port) for (proto, port), who in FW_LISTENING.items() for s in who}
            check(allowed == expected,
                  f"every listening port is open to exactly its sources, the rest closed "
                  f"(missing {sorted(expected - allowed)}, extra {sorted(allowed - expected)})")
            # The generic accepts: loopback, established and related, ICMP and
            # ICMPv6 (echo limited), DHCP replies. None of them opens a TCP port.
            generic_ports = [r for r in generic
                             if any(x.get("match", {}).get("left", {}).get("payload", {}).get("protocol") == "tcp"
                                    for x in r["expr"])]
            check(not generic_ports, "no accept rule opens a TCP port without a source set")
            echo_limited = [r for r in rules if "echo-request" in json.dumps(r)]
            check(len(echo_limited) == 2 and all('"limit"' in json.dumps(r) for r in echo_limited),
                  "ICMP and ICMPv6 echo requests are rate limited")
            last = rules[-1] if rules else {"expr": []}
            check(any("log" in x for x in last["expr"]) and any("limit" in x for x in last["expr"]),
                  "the last rule logs what the policy drops, rate limited")

# Pod traffic encryption (note 17b;
# https://docs.hardstaq.com/mainbus/node-firewall.html): off by default; on,
# rke2-canal gets flannel's WireGuard backend on the port the firewall opens
# between nodes, with the pods' MTU lowered to match, and VXLAN's port is
# closed. Off after on, the values say vxlan and the chart's MTU again.
for env in ENVS:
    _enc = (env_file(env)["all"]["vars"]["mainbus_env"].get("network") or {}).get("encrypt_pod_traffic", False)
    check(isinstance(_enc, bool), f"{env}: network.encrypt_pod_traffic is true or false ({_enc!r})")
if LV:
    check((fw_e.get("network") or {}).get("encrypt_pod_traffic") is False,
          f"{RENDERED_ENV}: pod traffic encryption is off, as the sample has it")
_wg_port = GROUP_VARS_ALL.get("mainbus_flannel_wireguard_port")
_overhead = GROUP_VARS_ALL.get("mainbus_flannel_overhead")
_wg_mtu = 1500 - 80
check(_wg_port == 51820 and _overhead == {"wireguard": 80, "vxlan": 50},
      f"flannel's WireGuard port is its default 51820, its overhead 80 bytes for WireGuard and 50 for VXLAN, "
      f"which the pods' MTU leaves out ({_wg_port}, {_overhead})")


def _canal_values(name):
    f = OUT / f"rke2-canal-{name}.yaml"
    d = yaml.safe_load(f.read_text()) if f.exists() else {}
    return d.get("metadata", {}), yaml.safe_load(d.get("spec", {}).get("valuesContent", "{}"))


if LV:
    _cmd_wg, _cv_wg = _canal_values("wireguard")
    _cmd_vx, _cv_vx = _canal_values("vxlan")
    check(_cmd_wg == _cmd_vx == {"name": "rke2-canal", "namespace": "kube-system"}
          and _cv_wg == {"flannel": {"backend": "wireguard", "backendPort": _wg_port}, "calico": {"vethuMTU": _wg_mtu}}
          and _cv_vx == {"flannel": {"backend": "vxlan"}, "calico": {"vethuMTU": 1450}},
          f"rke2-canal's values: WireGuard on {_wg_port} with MTU {_wg_mtu} when encrypted, VXLAN with the chart's "
          f"1450 otherwise ({_cv_wg}, {_cv_vx})")
    _fw_wg = (OUT / "firewall-wireguard.nft").read_text() if (OUT / "firewall-wireguard.nft").exists() else ""
    _fw_plain = FW_RENDERED.read_text() if FW_RENDERED.exists() else ""
_udp = lambda text: re.findall(r"saddr @(\w+)_v4 udp dport \{ ([0-9, ]+) \} accept", text)  # noqa: E731
if LV:
    check(_udp(_fw_wg) == [("nodes", str(_wg_port))] and _udp(_fw_plain) == [("nodes", "8472")],
          f"the node firewall opens flannel's WireGuard port between nodes only when encrypted, VXLAN's otherwise "
          f"({_udp(_fw_wg)}, {_udp(_fw_plain)})")

    fw_unit = (OUT / "mainbus-firewall.service").read_text() if (OUT / "mainbus-firewall.service").exists() else ""
    fw_unit_lines = {ln for ln in fw_unit.splitlines() if not ln.startswith("#")}
    check({"DefaultDependencies=no", "Before=network-pre.target rke2-server.service", "Wants=network-pre.target",
           "WantedBy=sysinit.target", "ExecStart=/usr/sbin/nft -f /etc/mainbus/firewall.nft",
           "ConditionPathExists=/etc/mainbus/firewall.nft"} <= fw_unit_lines
          and not [ln for ln in fw_unit_lines if ln.startswith("ExecStop") or "flush" in ln],
          "the firewall loads at boot before the network and RKE2, loads only its file, and stopping it opens nothing")
    # aaa_base's soft-reboot-cleanup.service runs `nft flush ruleset` on every
    # boot (Before=network-pre.target, WantedBy=multi-user.target); loaded
    # before it, the table is gone (node-1).
    check("After=soft-reboot-cleanup.service" in fw_unit_lines,
          "the firewall loads after soft-reboot-cleanup.service, which flushes the whole ruleset at boot")
    fw_dropin = (OUT / "rke2-server-firewall.conf").read_text() if (OUT / "rke2-server-firewall.conf").exists() else ""
    fw_pre = [ln for ln in fw_dropin.splitlines() if ln.startswith("ExecStartPre=")]
    check({"Wants=mainbus-firewall.service", "After=mainbus-firewall.service"} <= set(fw_dropin.splitlines())
          and "Requires=" not in fw_dropin
          and len(fw_pre) == 2 and "/usr/sbin/nft -f /etc/mainbus/firewall.nft" in fw_pre[0]
          and fw_pre[1] == "ExecStartPre=/usr/sbin/nft -t list table inet mainbus",
          "RKE2 loads a missing table itself and starts only with it loaded "
          "(and a restart of the firewall does not restart RKE2)")

PLAYBOOKS = ROOT / "ansible/playbooks"
up_imports = [p.get("ansible.builtin.import_playbook") for p in yaml.safe_load((PLAYBOOKS / "up.yml").read_text())]
check("25-firewall.yml" in up_imports
      and up_imports.index("20-nodes.yml") < up_imports.index("25-firewall.yml") < up_imports.index("30-rke2.yml"),
      f"mainbus up applies the firewall after preparing the nodes and before RKE2 ({up_imports})")
fw_play = yaml.safe_load((PLAYBOOKS / "25-firewall.yml").read_text())[0] if (PLAYBOOKS / "25-firewall.yml").exists() else {}
maintain_plays = [p for p in yaml.safe_load((PLAYBOOKS / "50-maintain.yml").read_text()) if "ansible.builtin.import_playbook" not in p]
for name, play in (("25-firewall.yml", fw_play), ("50-maintain.yml's first play after the preflight", maintain_plays[0])):
    check(play.get("hosts") == "mainbus_nodes" and play.get("serial") == 1 and play.get("any_errors_fatal") is True
          and play.get("max_fail_percentage") == 0 and "node_firewall" in str(play.get("roles")),
          f"{name} applies the firewall one node at a time and stops at the first failure")
FW_ROLE = ROOT / "ansible/roles/node_firewall"
fw_files = [p for p in FW_ROLE.rglob("*") if p.is_file()] + [PLAYBOOKS / "25-firewall.yml"]
check(FW_ROLE.is_dir() and not [p for p in fw_files if re.search("[\u2013\u2014]", p.read_text())],
      "node firewall: no en or em dashes in its files")
# <<< Node firewall <<<

# >>> No NodePorts on LoadBalancer Services (ADR-0028, https://docs.hardstaq.com/mainbus/node-firewall.html) >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# The node firewall filters input only; a NodePort is DNATed and forwarded,
# so it would be open on every node address. kube-vip (ARP) and kube-proxy
# need only the LoadBalancer address, so no platform LoadBalancer Service
# allocates NodePorts. Three ways a platform Service is declared: a plain
# manifest, a HelmChartConfig's service.spec (RKE2's Traefik), and a
# HelmRelease, whose charts may not pass the field through (Forgejo's does
# not): a post-renderer patch on that Service then sets it.
def lb_values(node, path=""):
    if isinstance(node, dict):
        if node.get("type") == "LoadBalancer":
            yield path, node
        for k, v in node.items():
            yield from lb_values(v, f"{path}.{k}" if path else k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from lb_values(v, f"{path}[{i}]")


def sets_no_nodeports(patch):
    ops = yaml.safe_load(patch) if isinstance(patch, str) else patch
    return isinstance(ops, list) and any(
        o.get("op") in ("add", "replace") and o.get("path") == "/spec/allocateLoadBalancerNodePorts"
        and o.get("value") is False for o in ops)


lb_found = []
for f in sorted((ROOT / "platform").rglob("*.yaml")):
    rel = shown(f)
    for doc in yaml.load_all(f.read_text(), Loader=TaggedLoader):
        if not isinstance(doc, dict) or not isinstance(doc.get("spec"), dict):
            continue
        spec = doc["spec"]
        if doc.get("kind") == "Service" and spec.get("type") == "LoadBalancer":
            lb_found.append(f"{rel} {doc['metadata']['name']}")
            check(spec.get("allocateLoadBalancerNodePorts") is False,
                  f"{rel}: Service {doc['metadata']['name']} sets allocateLoadBalancerNodePorts: false")
        elif doc.get("kind") == "HelmChartConfig":
            svc = (yaml.safe_load(spec.get("valuesContent") or "{}") or {}).get("service") or {}
            if (svc.get("spec") or {}).get("type") == "LoadBalancer":
                lb_found.append(f"{rel} {doc['metadata']['name']}")
                check(svc["spec"].get("allocateLoadBalancerNodePorts") is False,
                      f"{rel}: {doc['metadata']['name']}'s service.spec sets allocateLoadBalancerNodePorts: false")
        elif doc.get("kind") == "HelmRelease":
            for path, _ in lb_values(spec.get("values") or {}):
                name = doc["metadata"]["name"]
                lb_found.append(f"{rel} {name} {path}")
                patched = [p for r in spec.get("postRenderers") or [] for p in (r.get("kustomize") or {}).get("patches", [])
                           if (p.get("target") or {}).get("kind") == "Service" and sets_no_nodeports(p.get("patch"))]
                check(len(patched) >= 1,
                      f"{rel}: HelmRelease {name} ({path}) patches its LoadBalancer Service with "
                      "allocateLoadBalancerNodePorts: false")
# Traefik and wg-portal's WireGuard: fewer means the search broke.
check(len(lb_found) >= 2, f"the NodePort check finds every platform LoadBalancer Service ({lb_found})")
code_wide(False)
# <<< No NodePorts on LoadBalancer Services <<<

# >>> MainBus's own components, in Rust (ADR-0033; platform/mainbus-ui, platform/vpn-leavers) >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# One Cargo package (rust/) and one image for the MainBus UI and the VPN
# leavers job. The toolchain is pinned once (the release file) and the
# Dockerfile builds with the same; the crates are the few ADR-0033 names,
# pinned with their checksums by Cargo.lock; no unsafe code of ours. The
# image is the release file's, and until it is published with a digest its
# Flux Kustomizations stay suspended. Both run as distroless's non-root user
# with nothing granted; the UI's OIDC client and the job's token agree with
# authentik's blueprints and the generated secrets; the UI links every platform
# tool.
RUST_REL = release["toolchain"]["workstation"].get("rust", {})
RUST_VER = str(RUST_REL.get("version", ""))
RUST_TRIPLE = f"rust-{RUST_VER}-x86_64-unknown-linux-gnu"
RUST_COMPONENTS = ["rustc", "cargo", "rust-std-x86_64-unknown-linux-gnu", "clippy-preview", "rustfmt-preview"]
check(re.fullmatch(r"1\.\d+\.\d+", RUST_VER) is not None
      and re.fullmatch(rf"https://static\.rust-lang\.org/dist/\d{{4}}-\d\d-\d\d/{re.escape(RUST_TRIPLE)}\.tar\.xz",
                       str(RUST_REL.get("url"))) is not None
      and re.fullmatch(r"[0-9a-f]{64}", str(RUST_REL.get("sha256"))) is not None
      and RUST_REL.get("install") == {"script": f"{RUST_TRIPLE}/install.sh", "prefix": "toolchain",
                                      "components": RUST_COMPONENTS}
      and set(RUST_REL.get("unpack") or []) == {f"{RUST_TRIPLE}/{c}"
                                                 for c in RUST_COMPONENTS}
      | {f"{RUST_TRIPLE}/{f}" for f in ("install.sh", "components", "rust-installer-version", "version")}
      and {b["name"]: b["path"] for b in RUST_REL.get("binaries", [])}
      == {n: f"toolchain/bin/{n}" for n in ("cargo", "rustc", "rustdoc", "rustfmt", "cargo-fmt", "cargo-clippy",
                                            "clippy-driver")}
      and "go" not in release["toolchain"]["workstation"],
      "release pins Rust (toolchain.workstation.rust): the standalone archive by sha256, its installer, five "
      "components, no Go any more")
pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
check(f"ansible-core=={release['toolchain'].get('ansible_core')}" in pyproject.get("project", {}).get("dependencies", []),
      "release pins ansible-core (toolchain.ansible_core) as pyproject.toml does, the version uv installs")
cargo = tomllib.loads((ROOT / "rust/Cargo.toml").read_text()) if (ROOT / "rust/Cargo.toml").exists() else {}
cargo_pkg = cargo.get("package", {})
# ADR-0033, "The crates": these and no others; a new one needs its line there.
check(cargo_pkg.get("name") == "mainbus" and cargo_pkg.get("publish") is False and "workspace" in cargo
      and cargo_pkg.get("rust-version") == ".".join(RUST_VER.split(".")[:2])
      and sorted(cargo.get("dependencies", {})) == ["base64", "httparse", "ring", "rustls", "serde", "serde_json",
                                                    "signal-hook", "ureq"]
      and sorted(cargo.get("dev-dependencies", {})) == ["rcgen"]
      and cargo.get("lints", {}).get("rust", {}).get("unsafe_code") == "forbid"
      and all(cargo.get("profile", {}).get("release", {}).get(k) == v
              for k, v in (("strip", True), ("lto", True), ("codegen-units", 1))),
      "rust/Cargo.toml: package mainbus, its own workspace, the release's Rust, ADR-0033's crates only, "
      "unsafe forbidden, stripped LTO builds")
lock = tomllib.loads((ROOT / "rust/Cargo.lock").read_text()) if (ROOT / "rust/Cargo.lock").exists() else {}
lock_pkgs = lock.get("package", [])
lock_names = {pk["name"] for pk in lock_pkgs}
check(lock_pkgs and all(pk.get("source") == "registry+https://github.com/rust-lang/crates.io-index"
                        and re.fullmatch(r"[0-9a-f]{64}", pk.get("checksum", "")) for pk in lock_pkgs
                        if pk["name"] != "mainbus")
      and not lock_names & {"openssl", "openssl-sys", "native-tls", "aws-lc-rs", "aws-lc-sys", "tokio", "hyper",
                            "async-std", "smol"},
      "rust/Cargo.lock is committed: every crate from crates.io with its checksum; no OpenSSL, aws-lc or async "
      "runtime")
rust_src = {p: p.read_text() for p in sorted((ROOT / "rust/src").rglob("*.rs"))} \
    if (ROOT / "rust/src").exists() else {}
rust_roots = [ROOT / "rust/src/lib.rs", *sorted((ROOT / "rust/src/bin").glob("*.rs"))]
check(len(rust_roots) == 4 and all(r in rust_src and "\n#![forbid(unsafe_code)]\n" in rust_src[r] for r in rust_roots)
      and not [p for p, t in rust_src.items() if re.search(r"allow\(unsafe_code\)|\bunsafe\s*(\{|fn|impl)", t)],
      "rust/: #![forbid(unsafe_code)] in the library and the three programs, and no unsafe anywhere")
check(not (ROOT / "go.mod").exists() and not (ROOT / "cmd").exists() and not (ROOT / "internal").exists(),
      "no Go left: go.mod, cmd/ and internal/ are gone (ADR-0033)")
dockerfile = (ROOT / "Dockerfile").read_text() if (ROOT / "Dockerfile").exists() else ""
froms = re.findall(r"^FROM (\S+)", dockerfile, re.M)
check(len(froms) == 2 and all(re.search(r"@sha256:[0-9a-f]{64}$", f) for f in froms)
      and froms[0].startswith(f"docker.io/library/rust:{RUST_VER}-alpine@")
      and froms[1].startswith("gcr.io/distroless/static-debian13:nonroot@")
      and f"ARG RUST_VERSION={RUST_VER}\n" in dockerfile and "USER 65532:65532" in dockerfile
      and "cargo build --release --locked" in dockerfile and "program interpreter" in dockerfile
      and "COPY --from=build /out/mainbus-ui /out/vpn-leavers /" in dockerfile
      and 'ENTRYPOINT ["/mainbus-ui"]' in dockerfile,
      "Dockerfile: base images by digest, the release's Rust, --locked, static binaries, distroless static as "
      "uid 65532")
check((ROOT / ".dockerignore").read_text().split("\n")[-6:]
      == ["*", "!rust/Cargo.toml", "!rust/Cargo.lock", "!rust/src", "!rust/static", ""],
      ".dockerignore: the build sees the Cargo package only, never rust/target")
# What the CLI runs (cli/src/targets/, ADR-0043): its lint, its suites
# (tests/suites.toml) and its image build, read from its sources.
cli_targets = (ROOT / "cli/src/targets/mod.rs").read_text()
cli_test_rs = (ROOT / "cli/src/targets/test.rs").read_text()
cli_image = (ROOT / "cli/src/targets/image.rs").read_text()
SUITES_TOML = tomllib.loads((ROOT / "tests/suites.toml").read_text())
check(re.search(r"pub fn lint\(ctx: &mut Ctx\) -> Step \{\n    ctx\.deps_lint\(\)\?;\n    rust_lint\(ctx\)\?;", cli_targets)
      is not None
      and SUITES_TOML.get("rust", {}).get("run") == ['"$MAINBUS" rust-test']
      and 'for dir in ["rust", "cli"] {' in cli_targets
      and '&["fmt", "--check"]' in cli_targets
      and '&["clippy", "--locked", "--all-targets", "--", "-D", "warnings"]' in cli_targets
      and '&["test", "--locked"]' in cli_targets
      and 'self.command(Path::new(&bin).join("cargo"))' in cli_targets
      and all(f'c.env("{v}", format!("{{bin}}/{b}"));' in cli_targets
              for v, b in (("RUSTC", "rustc"), ("RUSTDOC", "rustdoc"), ("RUSTFMT", "rustfmt")))
      and 'c.env("PATH", format!("{bin}:{}", self.path));' in cli_targets and "rewrite-timestamp=true" in cli_image,
      "mainbus lint runs cargo fmt and clippy, mainbus test runs cargo test, with the pinned toolchain only")
# Every run step of every workflow parses as bash (bash -n): a quote inside
# ${VAR:?message}, as in "the runner's .env", would break a run only when it
# reaches the step.
wf_syntax_bad = []
for wf in sorted([*(ROOT / ".github/workflows").glob("*.yml"),
                  *(ROOT / "examples/.github/workflows").glob("*.yml")]):
    for job_id, job in (yaml.safe_load(wf.read_text()).get("jobs") or {}).items():
        for st in job.get("steps") or []:
            if st.get("run"):
                r = subprocess.run(["bash", "-n"], input=st["run"], text=True, capture_output=True)
                if r.returncode:
                    wf_syntax_bad.append((wf.name, job_id, st.get("name"), r.stderr.strip()))
check(not wf_syntax_bad, f"every run step of .github/workflows and examples/.github/workflows parses as bash "
      f"(failing: {wf_syntax_bad})")
# The commands are the CLI's (ADR-0043): every workflow runs bin/mainbus,
# never make.
wf_make = sorted({wf.name for wf in [*(ROOT / ".github/workflows").glob("*.yml"),
                                     *(ROOT / "examples/.github/workflows").glob("*.yml")]
                  for job in (yaml.safe_load(wf.read_text()).get("jobs") or {}).values()
                  for st in job.get("steps") or []
                  if re.search(r"(^|[\s;&|(])make\s", st.get("run") or "")})
check(not wf_make, f"no workflow runs make: each runs bin/mainbus (running make: {wf_make})")
check(any(st.get("run") == "code/bin/mainbus tools"
          for job in (yaml.safe_load((ROOT / "examples/.github/workflows/check.yml").read_text()).get("jobs")
                      or {}).values() for st in job.get("steps") or []),
      "the environment repository's CI installs the tools with the code's own mainbus tools")
# Nor does any file tell the operator to run make: every `make <command>`
# became `mainbus <command>`. Not checked: what records the past (the
# records under docs/, releases/, the CHANGELOG), and the comments inside files the render pins byte for byte
# (tests/render/snapshots.sha256), which would change a ConfigMap, and
# examples/.sops.yaml, which no automated edit touches.
MAKE_GONE_KEPT = {
    "examples/.sops.yaml",
    "platform/authentik/blueprints/authentik-alerts.yaml", "platform/authentik/blueprints/claims.yaml",
    "platform/authentik/blueprints/customer-admins.yaml", "platform/authentik/blueprints/forgejo.yaml",
    "platform/authentik/blueprints/kubernetes.yaml", "platform/authentik/blueprints/mainbus-ui.yaml",
    "platform/authentik/blueprints/wg-portal.yaml", "platform/forgejo/customer-objects/bootstrap.sh",
    "platform/forgejo/support/bootstrap.sh", "platform/traefik/helmchartconfig.yaml",
    "platform/wg-portal/config.yaml",
}
MAKE_GONE_HISTORY = (RECORDS, "releases/", "CHANGELOG.md")
_cli_names = set(re.findall(r'(?:cli|frame|step)\(\s*"([a-z0-9-]+)"', (ROOT / "cli/src/commands.rs").read_text()))
_make_cmd = re.compile(r"(?<![\w/$.-])make\s+(?:(?:" + "|".join(sorted(map(re.escape, _cli_names | {"check"}), key=len,
                                                                     reverse=True)) + r")(?![\w-])|test\.[a-z])")
_tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, text=True).stdout.split("\0")
make_named = []
for _f in _tracked:
    if not _f or _f.startswith(MAKE_GONE_HISTORY) or _f in MAKE_GONE_KEPT or not (ROOT / _f).is_file():
        continue
    try:
        _t = (ROOT / _f).read_text()
    except UnicodeDecodeError:
        continue
    if _make_cmd.search(_t):
        make_named.append(_f)
# And no document outside the history shows any `make <word>` in a code
# span, a command of the CLI's or not (a proposed one is mainbus's too).
make_spans = sorted(_f for _f in _tracked if _f.endswith(".md") and not _f.startswith(MAKE_GONE_HISTORY)
                    and (ROOT / _f).is_file() and re.search(r"`make [a-z]", (ROOT / _f).read_text()))
check(not make_spans, f"no document outside the history shows `make <word>` in a code span ({make_spans[:10]})")
check(len(_cli_names) > 40 and not make_named,
      f"no file outside the history names a make command: each is mainbus's now (naming one: {make_named[:10]})")
check(all((ROOT / f).is_file() and _make_cmd.search((ROOT / f).read_text()) for f in MAKE_GONE_KEPT),
      "each file kept naming make still does, so the list stays exact "
      f"({[f for f in MAKE_GONE_KEPT if not (ROOT / f).is_file() or not _make_cmd.search((ROOT / f).read_text())]})")
# The suite docs_pages skips without MAINBUS_DOCS_DIR (a workstation without
# the documentation's checkout), but fails with MAINBUS_DOCS_REQUIRED=1 (a run
# that must have the checkout), and fails on a directory that
# is not the documentation's checkout. Each case ends before mdbook and cargo.
_dp_cases = []
for _dp_dir, _dp_req, _dp_rc, _dp_out in (("", "", 0, "skip docs_pages:"), ("", "1", 1, "FAIL "),
                                          (str(ROOT / "tests/docs_pages"), "", 1, "FAIL "),
                                          (str(ROOT / "tests/docs_pages"), "1", 1, "FAIL ")):
    _r = subprocess.run(["bash", str(ROOT / "tests/docs_pages/run.sh"), str(ROOT)], capture_output=True, text=True,
                        env={**os.environ, "MAINBUS_DOCS_DIR": _dp_dir, "MAINBUS_DOCS_REQUIRED": _dp_req})
    _dp_cases.append(_r.returncode == _dp_rc and _r.stdout.startswith(_dp_out))
check(all(_dp_cases), f"docs_pages skips without MAINBUS_DOCS_DIR, fails with MAINBUS_DOCS_REQUIRED=1 or on a "
      f"directory that is not the documentation's checkout (cases as expected: {_dp_cases})")
release_ci_runs = [st.get("run") for st in yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
                   ["jobs"]["release"]["steps"]]
check([r for r in release_ci_runs if r and r.startswith(("bin/mainbus tools", "bin/mainbus lint", "bin/mainbus test"))]
      == ["bin/mainbus tools", "bin/mainbus lint", "bin/mainbus test --jobs $(nproc)"]
      and not [r for r in release_ci_runs if r and re.search(r"\bmake\b", r)],
      "release.yml installs the pinned tools (Rust) before mainbus lint, then runs every suite of mainbus test, no make")
# The workflows ci.yml and release.yml run in this repository only, on
# GitHub's hosted runners: every job carries its guard, so a fork or a copy
# of the file runs nothing.
WF_PUBLIC_GUARD = "github.repository == 'hardstaq/mainbus'"
WF_PUBLIC = ("ci.yml", "release.yml")
wf_public_jobs = [(n, j, job) for n in WF_PUBLIC
                  for j, job in (yaml.safe_load((ROOT / ".github/workflows" / n).read_text()).get("jobs") or {}).items()]
wf_guard_bad = [(n, j) for n, j, job in wf_public_jobs if str(job.get("if") or "") != WF_PUBLIC_GUARD]
wf_public_hosted = [(n, j) for n, j, job in wf_public_jobs if job.get("runs-on") != "ubuntu-latest"]
check(wf_public_jobs and not wf_guard_bad and not wf_public_hosted
      and not [n for n in WF_PUBLIC if "self-hosted" in (ROOT / ".github/workflows" / n).read_text()],
      f"every job of ci.yml and release.yml is guarded to its repository and runs on ubuntu-latest (wrong guard: "
      f"{wf_guard_bad}, not hosted: {wf_public_hosted})")
_ci_pub_runs = [st.get("run") for job in yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"].values()
                for st in job.get("steps") or []]
check("bin/mainbus lint" in _ci_pub_runs and "bin/mainbus test --jobs $(nproc)" in _ci_pub_runs
      and "bin/mainbus tools" in _ci_pub_runs,
      "ci.yml installs the pinned tools and runs mainbus lint (with the licence check) and every suite of mainbus test")
check("licence_check(ctx)?;" in cli_targets and '"scripts/licence_check.py"' in cli_targets,
      "mainbus lint runs the dependency licence check (scripts/licence_check.py)")
# The licence texts are verbatim: LICENSE is gnu.org's agpl-3.0.txt and
# LICENSES/Apache-2.0.txt is apache.org's LICENSE-2.0.txt (Apache-2.0 4(a):
# the vendored KubeVirt and CDI manifests and the adapted dashboards come with
# a copy of their licence). NOTICE points at the Apache text.
LICENCE_TEXTS = {"LICENSE": "0d96a4ff68ad6d4b6f1f30f713b18d5184912ba8dd389f86aa7710db079abcb0",
                 "LICENSES/Apache-2.0.txt": "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"}
_lt_bad = [n for n, s in LICENCE_TEXTS.items()
           if not (ROOT / n).is_file() or hashlib.sha256((ROOT / n).read_bytes()).hexdigest() != s]
check(not _lt_bad and "LICENSES/Apache-2.0.txt" in (ROOT / "NOTICE").read_text(),
      f"LICENSE (AGPL-3.0) and LICENSES/Apache-2.0.txt are the verbatim texts by sha256, and NOTICE names the "
      f"Apache text (changed or missing: {_lt_bad})")

# The suites of mainbus test (tests/suites.toml, tests/README.md): one per
# directory of tests/ (playbooks and rust have none), which mainbus
# test-list prints, and whose commands run that directory's tests only, so
# the suite of a test is its directory. Every test file of tests/ is run by
# one; CI and mainbus release-tag run them all, never a --suite.
SUITE_NO_DIR = {"playbooks", "rust"}
suite_rules = [(n, f" ## {v.get('seconds')} | {v.get('what')} | {v.get('paths')}", "\n".join(v.get("run") or []) + "\n")
               for n, v in SUITES_TOML.items()]
suite_names = [n for n, _, _ in suite_rules]
suite_bad = [n for n, meta, _ in suite_rules
             if not re.fullmatch(r" ## [1-9][0-9]* \| [^|]+ \| [^|]+", meta) or re.search("[\u2013\u2014]", meta)
             or sorted(SUITES_TOML[n]) != ["paths", "run", "seconds", "what"]]
check(len(suite_names) > 20 and not suite_bad,
      f"each suite of tests/suites.toml has its seconds, what it covers, its paths and its run (wrong: {suite_bad})")
test_dirs = sorted(d.name for d in (ROOT / "tests").iterdir() if d.is_dir() and d.name != "__pycache__")
check(sorted(set(suite_names) - SUITE_NO_DIR) == test_dirs and len(set(suite_names)) == len(suite_names),
      f"every directory of tests/ is one suite of mainbus test, named after it (no suite: "
      f"{sorted(set(test_dirs) - set(suite_names))}, no directory: {sorted(set(suite_names) - SUITE_NO_DIR - set(test_dirs))})")
suite_stray = [(n, d) for n, _, body in suite_rules for d in re.findall(r"\btests/([a-z0-9_]+)/", body) if d != n]
check(not suite_stray, f"a suite runs only its own directory's tests ({suite_stray})")
suite_bodies = "".join(body for _, _, body in suite_rules)
test_files = sorted(str(shown(p)) for pat in ("test_*.py", "judgements.yml", "*_run.yml")
                    for p in (ROOT / "tests").glob(f"*/{pat}"))
check(test_files and not [f for f in test_files if f not in suite_bodies],
      f"mainbus test runs every test file of tests/ (not run: {[f for f in test_files if f not in suite_bodies]})")

# A suite's paths name every file of the repository its tests read, so that
# the suite of a changed path is found in mainbus test-list: ROOT / "<path>"
# (an f-string's {..} or a variable segment matches anything) in its .py
# files, ../../<path> and include_role in its .yml files. tests/ itself,
# paths that do not exist (checks of absence) and the *_live.py of the live
# commands (mainbus test-customer-*) are left out. A path ending in / covers
# what is under it, and every path names something that exists.
SUITE_OPERAND = r"""\s*/\s*(f?"[^"\n]*"|[A-Za-z_][\w.]*(?:\[[^\]\n]*\])?)"""


def suite_segment(op):
    if op.startswith('f"'):
        return re.sub(r"\{[^}]*\}", "*", op[2:-1])
    return op[1:-1] if op.startswith('"') else "*"


def suite_reads(f):
    text = f.read_text()
    if f.suffix == ".py":
        for m in re.finditer(r"\bROOT((?:" + SUITE_OPERAND + r")+)", text):
            parts = [suite_segment(op) for op in re.findall(SUITE_OPERAND, m.group(1))]
            while parts and parts[-1] == "*":
                parts.pop()
            if parts:
                yield "/".join(parts)
    else:
        for m in re.finditer(r"\.\./\.\./([A-Za-z0-9_.][^\s'\"]*)", text):
            yield re.sub(r"\{\{.*?(\}\}|$)", "*", m.group(1))
        for m in re.finditer(r"(?:include|import)_role:\s*\n\s+name:\s*([a-z0-9_]+)", text):
            yield f"ansible/roles/{m.group(1)}/"


def suite_covers(rel, paths):
    return any(fnmatch.fnmatchcase(rel, t + "*") if t.endswith("/")
               else fnmatch.fnmatchcase(rel, t) or fnmatch.fnmatchcase(rel, t + "/*") for t in paths)


suite_paths = {n: meta.split(" | ")[-1].split() for n, meta, _ in suite_rules}
repo_files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--cached", "--others", "--exclude-standard"],
                            capture_output=True, text=True).stdout.split()
suite_dead = [(n, t) for n, ts in suite_paths.items() for t in ts
              if not any(suite_covers(f, [t]) for f in repo_files)]
check(len(repo_files) > 500 and not suite_dead, f"every path of a suite names a file of the repository ({suite_dead})")
suite_unlisted = []
for n in test_dirs:
    files = [f for f in sorted((ROOT / "tests" / n).iterdir())
             if f.suffix in (".py", ".yml", ".yaml") and not (f.name.endswith("_live.py") and not f.name.startswith("test_"))]
    for r in sorted({r for f in files for r in suite_reads(f)}):
        for h in ROOT.glob(r.rstrip("/")) if r.rstrip("/") and r.split("/")[0] != "tests" else []:
            rel = str(shown(h)) + ("/" if h.is_dir() else "")
            if not suite_covers(rel, suite_paths.get(n, [])):
                suite_unlisted.append((n, rel))
check(not suite_unlisted, f"a suite's paths name every file of the repository its tests read (missing: {suite_unlisted})")
check('ctx.val("SUITE")' in cli_test_rs and 'ctx.values.retain(|(k, _)| k != "SUITE" && k != "JOBS");' in cli_targets
      and not [r for r in _ci_pub_runs + release_ci_runs if r and ("SUITE" in r or "--suite" in r)],
      "mainbus test runs every suite unless --suite names some; CI and mainbus release-tag run them all")

MB_REL = release.get("mainbus", {})
MB_DIRS = MB_REL.get("platform_dirs") or []
# ADR-0029: self-contained per installation, in its own Forgejo registry
# under the operator's organisation, pinned by digest; the build carries the
# release's version and no commit, so the pin can live in the same commit.
check(MB_DIRS == ["ci-runners", "mainbus-ui", "vpn-leavers"] and MB_REL.get("repository") == "mainbus-operator/mainbus"
      and re.fullmatch(r"sha256:[0-9a-f]{64}", str(MB_REL.get("digest"))) is not None
      and "image" not in MB_REL,
      "release file pins MainBus's own image: repository mainbus-operator/mainbus, a digest, platform_dirs")
check(f"ARG VERSION={MB_REL.get('version')}\n" in dockerfile
      and '  SOURCE_DATE_EPOCH=0 docker buildx build --builder "$2" --build-arg SOURCE_DATE_EPOCH --provenance=false \\\n'
          '    --output "$4" -f "$5" "$6"\n' in cli_image
      and '("Dockerfile".to_string(), ".")' in cli_image
      and 'pub const CI_JOB_DIR: &str = "platform/ci-runners/job-image";' in cli_image
      and "--build-arg VERSION" not in cli_image and "git describe" not in cli_image
      and 'format!("type=oci,dest={dest},rewrite-timestamp=true")' in cli_image,
      "mainbus image and image-oci: the release's version, a constant SOURCE_DATE_EPOCH, no commit in the build")
# The digest also depends on BuildKit (its gzip of the layers: the same
# sources gave other digests with docker's built-in BuildKit before and
# after an upgrade), so the builder is pinned like Rust and the base images:
# toolchain.buildkit, a moby/buildkit index digest; mainbus image and
# image-oci build only with their own builder running it, created or
# re-created by scripts/image-builder.sh (tests/image_builder), and CI
# builds through the same commands (image-check).
BK_REL = release["toolchain"].get("buildkit", {})
BK_VER = str(BK_REL.get("version", ""))
check(re.fullmatch(r"v\d+\.\d+\.\d+", BK_VER) is not None
      and re.fullmatch(rf"docker\.io/moby/buildkit:{re.escape(BK_VER)}@sha256:[0-9a-f]{{64}}",
                       str(BK_REL.get("image", ""))) is not None,
      "release pins BuildKit (toolchain.buildkit): moby/buildkit:<version>@<index digest>")
check(re.search(r'^pub const BUILDKIT_IMAGE: &str =\n    "' + re.escape(str(BK_REL.get('image'))) + '";$', cli_image, re.M)
      is not None
      and 'pub const BUILDER: &str = "mainbus";' in cli_image
      and 'scripts/image-builder.sh "$2" "$3" &&\n  SOURCE_DATE_EPOCH=0 docker buildx build' in cli_image
      and 's=$?\ndocker buildx stop "$2"\nexit $s' in cli_image
      and '.arg(LOCK).arg(BUILDER).arg(BUILDKIT_IMAGE).arg(output)' in cli_image
      and '"type=docker,name={},rewrite-timestamp=true,oci-mediatypes=true"' in cli_image,
      "mainbus image and image-oci build with the builder mainbus running the release's BuildKit, stopped after")
# One build at a time on the workstation (the builder is shared, and each
# build stops it): the image commands take the lock themselves, so every
# caller (up's mainbus_image, image-check, CI, a shell) waits for the build
# before it, and no caller wraps them in the same lock again, which would
# wait on itself.
check('pub const LOCK: &str = "/tmp/mainbus-image-builder.lock";' in cli_image
      and cli_image.count('exec 9<"$1" && flock 9 || exit 1\n') == 1 and "9>" not in cli_image
      and 'if [ -z "$4" ]; then exec scripts/image-builder.sh "$2" "$3"; fi' in cli_image
      and "shared_lock_file(Path::new(LOCK));" in cli_image,
      "mainbus image, image-oci and image-builder hold /tmp/mainbus-image-builder.lock, opened read-only")
code_wide(False)
MB_IMAGE = "${mainbus_image}"
for env in ENVS:
    want = FLUX_VARS[env]["mainbus_image"]
    check(want == f"{FLUX_VARS[env]['forgejo_host']}/mainbus-operator/mainbus:{MB_REL.get('version')}@"
                  f"{MB_REL.get('digest')}",
          f"{env}: Flux's mainbus_image is git.<domain>/mainbus-operator/mainbus:<version>@<digest> ({want})")
mb_docs = {}
for d in MB_DIRS:
    k = yaml.safe_load((ROOT / "platform" / d / "kustomization.yaml").read_text())
    mb_docs[d] = [doc for r in k.get("resources", []) for doc in yaml.safe_load_all((ROOT / "platform" / d / r).read_text())
                  if doc]
# In platform/ci-runners, the spawner runs MainBus's image; the cache server
# runs the CI job image (its forgejo-runner cache-server), checked below.
mb_workloads = [(d, w) for d, docs in mb_docs.items() for w in docs if w.get("kind") in WORKLOADS
                and not (d == "ci-runners" and w["metadata"]["name"] != "runner-spawner")]
check(len(mb_workloads) == 3,
      "platform/mainbus-ui has its Deployment, platform/vpn-leavers its CronJob, platform/ci-runners the spawner")
for d, w in mb_workloads:
    ps = pod_spec(w)
    cs = [*ps.get("initContainers", []), *ps.get("containers", [])]
    psc = ps.get("securityContext") or {}
    check(all(c.get("image") == MB_IMAGE for c in cs), f"platform/{d} {w['kind']} runs the release file's image")
    # The UI reads Flux's status with its own service account (below,
    # "Namespaces in self service"); the job has no token.
    sa_ok = (ps.get("serviceAccountName") == d.replace("ci-runners", "runner-spawner")
             and ps.get("automountServiceAccountToken") is True
             if d in ("mainbus-ui", "ci-runners") else ps.get("automountServiceAccountToken") is False)
    check(psc.get("runAsNonRoot") is True and psc.get("runAsUser") == 65532
          and psc.get("seccompProfile") == {"type": "RuntimeDefault"} and sa_ok
          and not ps.get("hostNetwork") and all(
              (c.get("securityContext") or {}) == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                   "capabilities": {"drop": ["ALL"]}} for c in cs),
          f"platform/{d}: non-root (65532), nothing granted, read-only, RuntimeDefault, a token only for the UI's "
          "and the spawner's own service accounts")
    check(all(has_requests(c.get("resources")) and "memory" in (c["resources"].get("limits") or {}) for c in cs),
          f"platform/{d}: requests and a memory limit")
    ns = w["metadata"]["namespace"]
    reads = {(ns, e["valueFrom"]["secretKeyRef"]["name"], e["valueFrom"]["secretKeyRef"]["key"])
             for c in cs for e in c.get("env", []) if "secretKeyRef" in (e.get("valueFrom") or {})}
    reads |= {(ns, v["secret"]["secretName"], i["key"]) for v in ps.get("volumes", []) if "secret" in v
              for i in v["secret"].get("items", [])}
    # Certificates' Secrets (cert-manager) and wg-portal's admin are not new.
    reads = {r for r in reads if not r[1].endswith("-tls")}
    for env, keys in sorted(declared_keys.items()):
        check(reads <= keys, f"{env}: platform/{d} reads only declared generated secret keys "
                             f"{sorted(reads - keys) or ''}")
for env in ENVS:
    for d in MB_DIRS:
        fks = [doc for f in sorted((FLUX / env).glob("*.yaml"))
               for doc in yaml.safe_load_all(f.read_text()) if doc and doc.get("kind") == "Kustomization"
               and doc.get("spec", {}).get("path") == f"./platform/{d}"]
        deps = [x.get("name") for x in (fks[0]["spec"].get("dependsOn") or [])] if len(fks) == 1 else []
        check(len(fks) == 1 and "suspend" not in fks[0]["spec"] and "forgejo-customer-objects" in deps,
              f"{env}: the Flux Kustomization of platform/{d} runs, after the registry account "
              f"(forgejo-customer-objects)")

# >>> MainBus's own image in each installation's registry (ADR-0029) >>>
# The account that pushes and pulls it: generated, made by the customer
# objects Job (never an authentik user), a member of one team in mainbus-operator
# whose one unit is packages.
for env in ENVS:
    gen = {(e["namespace"], e["name"]): e for e in generated_secrets(env)}
    img = gen.get(("mainbus-forgejo", "forgejo-images"), {})
    check(img.get("file") == "customer-objects/forgejo-images.sops.yaml"
          and img.get("type") == "kubernetes.io/basic-auth"
          and img.get("data", {}).get("username") == {"value": "mainbus-images"}
          and img.get("data", {}).get("password", {}).get("generate") == "password",
          f"{env}: the registry account mainbus-images is a generated basic-auth Secret in customer-objects/")
    cos = cluster_spec(env, "customer-objects-secrets", substitute=False)
    check({"apiVersion": "v1", "kind": "Secret", "name": "forgejo-images", "namespace": "mainbus-forgejo"}
          in cos.get("healthChecks", []),
          f"{env}: customer-objects-secrets waits for forgejo-images")
co_job = yaml.safe_load((ROOT / "platform/forgejo/customer-objects/job.yaml").read_text())
co_ps = co_job["spec"]["template"]["spec"]
co_env = {e["name"]: e.get("value") for e in co_ps["containers"][0].get("env", [])}
co_mounts = {m["name"]: m["mountPath"] for m in co_ps["containers"][0].get("volumeMounts", [])}
co_vols = {v["name"]: v for v in co_ps.get("volumes", [])}
check(co_env.get("IMAGES_DIR") == co_mounts.get("images") == "/run/secrets/forgejo-images"
      and co_vols.get("images", {}).get("secret", {}).get("secretName") == "forgejo-images",
      "the customer objects Job reads the registry account from forgejo-images")
co_sh = (ROOT / "platform/forgejo/customer-objects/bootstrap.sh").read_text()
check('account "$images" "$IMAGES_DIR"' in co_sh and '"units_map":{"repo.packages":"write"}' in co_sh
      and '"includes_all_repositories":false' in co_sh and "PUT \"/teams/$team_id/members/$images\"" in co_sh
      and "${" not in co_sh.split("# --- The registry account")[1].split("# --- Files")[0],
      "the Job makes mainbus-images a restricted machine account in a packages-only team of mainbus-operator")

# >>> Forgejo limits (platform/forgejo/README.md, "Limits"; https://docs.hardstaq.com/mainbus/environments.html) >>>
# Each environment sets the volume, the quota per owner and the largest LFS
# object, and they are consistent: one owner at its quota, plus one LFS
# object, plus the operator's reserve, leaves the share free at which
# MainBusForgejoVolumeFillingUp fires. The HelmRelease reads the three Flux
# variables; the quota is on, and the operator's owners (MainBus's image
# among them) are in the quota group without limit.
FJ_FREE = GROUP_VARS_ALL.get("mainbus_forgejo_alert_free_percent")
FJ_RESERVE = GROUP_VARS_ALL.get("mainbus_forgejo_reserve_mib")
for env in ENVS:
    _f = env_file(env)["all"]["vars"]["mainbus_env"].get("forgejo") or {}
    _v, _q, _l = (_f.get(k) for k in ("volume_gib", "quota_gib", "lfs_max_file_mib"))
    _ints = all(isinstance(x, int) and not isinstance(x, bool) and x >= 1 for x in (_v, _q, _l))
    check(_ints and set(_f) == {"volume_gib", "quota_gib", "lfs_max_file_mib"},
          f"{env}: forgejo has volume_gib, quota_gib and lfs_max_file_mib, whole numbers of at least 1 ({_f})")
    check(_ints and isinstance(FJ_FREE, int) and isinstance(FJ_RESERVE, int) and _l <= _q * 1024
          and (_q * 1024 + _l + FJ_RESERVE) * 100 <= _v * 1024 * (100 - FJ_FREE),
          f"{env}: one owner at its quota ({_q} GiB) plus one LFS object ({_l} MiB) plus the operator's "
          f"{FJ_RESERVE} MiB leave {FJ_FREE}% of the {_v} GiB volume free")
fj_cfg_all = fj_hr["gitea"]["config"]
check(fj_hr["persistence"].get("size") == "${forgejo_volume}"
      and fj_cfg_all.get("quota", {}).get("ENABLED") is True
      and fj_cfg_all.get("quota.default", {}).get("TOTAL") == "${forgejo_quota_total}",
      "Forgejo: the volume and the default quota are the environment's; the quota is on")
# The LFS limit is a number: inline, kustomize would drop its quotes before
# Flux substitutes, and Helm would write it into app.ini as a float
# (5.36870912e+08). It comes from a ConfigMap of the chart's
# additionalConfigSources instead, where it is part of a longer string, and
# an annotation restarts the pod when it changes.
_fj_lim = next((d for d in yaml.safe_load_all((ROOT / "platform/forgejo/limits.yaml").read_text())
                if d and d.get("kind") == "ConfigMap"), {})
_fj_kust = yaml.safe_load((ROOT / "platform/forgejo/kustomization.yaml").read_text())
check(_fj_lim.get("metadata", {}).get("name") == "forgejo-limits"
      and _fj_lim.get("data") == {"server": "LFS_MAX_FILE_SIZE=${forgejo_lfs_max_file_size}"}
      and "limits.yaml" in _fj_kust.get("resources", [])
      and {"configMap": {"name": "forgejo-limits"}} in fj_hr["gitea"].get("additionalConfigSources", [])
      and "LFS_MAX_FILE_SIZE" not in fj_cfg_all["server"]
      and "${forgejo_lfs_max_file_size}" in str(fj_hr["gitea"].get("podAnnotations", {})),
      "Forgejo: the LFS limit is the environment's, through the ConfigMap forgejo-limits (never inline, where "
      "it would reach app.ini as a float), and a change restarts the pod (annotation)")
check(not [k for k in fj_cfg_all.get("packages", {}) if k.startswith("LIMIT_")],
      "Forgejo: no packages LIMIT_* (they would bind mainbus-images, which pushes MainBus's image; the quota "
      "exempts it instead)")
_fj_min_quota = min((env_file(e)["all"]["vars"]["mainbus_env"].get("forgejo") or {}).get("quota_gib") or 0
                    for e in ENVS)
_att = fj_cfg_all.get("attachment", {}).get("MAX_SIZE")
_mcl = fj_cfg_all.get("repository", {}).get("MAX_CREATION_LIMIT")
_ard = fj_cfg_all.get("actions", {}).get("ARTIFACT_RETENTION_DAYS")
check(isinstance(_att, int) and 1 <= _att <= _fj_min_quota * 1024 and isinstance(_mcl, int) and _mcl >= 1
      and isinstance(_ard, int) and 1 <= _ard <= 90,
      f"Forgejo: attachments at most {_att} MiB (within every quota), at most {_mcl} repositories per owner, "
      f"artifacts kept {_ard} days by default (under Forgejo's 90)")
# The alert watches the same claim, and fires where the margin above ends.
_fj_alert = next((r for g in yaml.safe_load((ROOT / "platform/monitoring-alerts/rules.yaml").read_text())
                  ["spec"]["groups"] for r in g["rules"] if r.get("alert") == "MainBusForgejoVolumeFillingUp"), {})
_fj_thr = re.search(r"<\s*([0-9.]+)\s*$", _fj_alert.get("expr", "").strip())
check(f'persistentvolumeclaim="{fj_hr["persistence"]["claimName"]}"' in _fj_alert.get("expr", "")
      and f'namespace="{fj_doc["metadata"]["namespace"]}"' in _fj_alert.get("expr", "")
      and _fj_thr is not None and round(float(_fj_thr.group(1)) * 100) == FJ_FREE,
      f"MainBusForgejoVolumeFillingUp watches Forgejo's claim, a share of its capacity whatever "
      f"forgejo.volume_gib, at the {FJ_FREE}% free the limits keep (mainbus_forgejo_alert_free_percent)")
# The quota group: the same code in both Jobs, the same name, and the
# owners that must never be refused.
QUOTA_BLOCK = re.compile(r"^# >>> Quota group .*?^# <<< Quota group <<<$", re.M | re.S)
_sup_sh = (SUP / "bootstrap.sh").read_text()
_qb = [QUOTA_BLOCK.search(t) for t in (co_sh, _sup_sh)]
check(all(_qb) and _qb[0].group(0) == _qb[1].group(0) and "${" not in _qb[0].group(0)
      and '"limit":-1,"subjects":["size:all"]' in _qb[0].group(0)
      and co_env.get("QUOTA_GROUP") == sup_env.get("QUOTA_GROUP") == "mainbus-unlimited",
      "quota group: the support and customer objects Jobs share one quota_group (no limit on size:all) and "
      "the group mainbus-unlimited")
check(re.search(r'^quota_group "\$ORG" "\$images" "\$bot" "\$ui" "\$user"$', co_sh, re.M)
      and re.search(r'^quota_group "\$ORG"$', _sup_sh, re.M)
      and MB_REL.get("repository", "").startswith(co_env.get("ORG", "?") + "/"),
      "quota group: the organisation that owns MainBus's image, its machine accounts, the administrator and "
      "the support organisation have no quota")
# <<< Forgejo limits <<<
# Push: mainbus up, after the operator's VPN peer, from the workstation through
# kubectl port-forward, basic authentication, the release's digest only.
up_pb = yaml.safe_load((ROOT / "ansible/playbooks/up.yml").read_text())
up_order = [x.get("ansible.builtin.import_playbook") for x in up_pb]
check(up_order[-2:] == ["46-vpn-operator.yml", "47-mainbus-image.yml"],
      "mainbus up pushes MainBus's image last, after Forgejo can be reached (47-mainbus-image.yml)")
MI_ROLE = ROOT / "ansible/roles/mainbus_image"
mi_main = (MI_ROLE / "tasks/main.yml").read_text()
mi_push = (MI_ROLE / "tasks/push.yml").read_text()
# Each image (MainBus's own, then the release file's others: the CI job
# image) goes through tasks/push.yml; the checks read both files.
mi_tasks = mi_main + "\n" + mi_push
mi_sh = (MI_ROLE / "files/registry.sh").read_text()
mi_defaults = yaml.safe_load((MI_ROLE / "defaults/main.yml").read_text())
check(mi_defaults.get("mainbus_image_ready_kustomization") == "forgejo-customer-objects"
      and "port-forward" in mi_sh and "git." not in mi_sh.replace("git.<domain>", "")
      and "IFS= read -r password" in mi_sh and "-K <(printf 'user" in mi_sh
      and "mainbus_image_built == mainbus_image_push.digest" in mi_push
      and "ansible.builtin.include_tasks: push.yml" in mi_main and "loop: \"{{ mainbus_image_others }}\"" in mi_main
      and [(o.get("repository"), o.get("digest"), o.get("pin")) for o in mi_defaults.get("mainbus_image_others") or []]
      == [("{{ release.ci_runners.job_image.repository }}", "{{ release.ci_runners.job_image.digest }}",
           "ci_runners.job_image.digest")]
      and "image-oci --ci-job --output {dest}" in mi_defaults["mainbus_image_others"][0]["build_cmd"]
      and mi_tasks.count("no_log: true") >= 4 and "(mainbus_code_dir ~ '/bin/mainbus') | quote }} image-oci --output {dest}" in mi_defaults["mainbus_image_build_cmd"]
      and "image-oci" in mi_defaults["mainbus_image_build_cmd"],
      "mainbus_image waits for the registry account, pushes through port-forward with the password on stdin, "
      "and only the release file's digest")
# The build's scratch directory is not a change to anything: a repeat
# `mainbus up` that has to build again must not look non-idempotent for it.
mi_scratch = {"Create a build directory", "Create the layout directory", "Unpack the OCI layout",
              "Remove the build directory"}


def mi_named(tasks):
    for t in tasks or []:
        yield t
        for k in ("block", "rescue", "always"):
            yield from mi_named(t.get(k))


mi_found = {t["name"]: t.get("changed_when") for t in mi_named(yaml.safe_load(mi_push)) if t.get("name") in mi_scratch}
check(set(mi_found) == mi_scratch and all(v is False for v in mi_found.values()),
      f"mainbus_image's build directory tasks report no change {mi_found}")
# Order (tests/mainbus_image runs both sides): the flux role keeps the image
# Flux runs, and only mainbus_image, after the push, gives Flux the new one.
flux_main = [t.get("ansible.builtin.include_tasks") or t.get("ansible.builtin.template", {}).get("src")
             for t in flux_tasks.get("main.yml", [])]
flux_tpl = (ROOT / "ansible/roles/flux/templates/mainbus-environment.yaml.j2").read_text()
check("image.yml" in flux_main and "mainbus-environment.yaml.j2" in flux_main
      and flux_main.index("image.yml") < flux_main.index("mainbus-environment.yaml.j2")
      and "flux_mainbus_image" in flux_tpl
      and 0 < mi_main.find("The release file's other images") < mi_main.find("patch configmap mainbus-environment")
      and "Stop on a failed push" in mi_push
      and mi_defaults.get("mainbus_image_reference") == "{{ mainbus_own_image }}",
      "a new mainbus_image reaches Flux only from mainbus_image, after the push; 40-flux keeps the live one")
# Pull: the nodes' containerd, as mainbus-images, trusting mainbus-ca.
if LV:
    reg = yaml.safe_load((OUT / "rke2-registries.yaml").read_text())
    forgejo_host = FLUX_VARS[RENDERED_ENV]["forgejo_host"]
    check(reg == {"configs": {forgejo_host: {"auth": {"username": "mainbus-images", "password": "RENDERPASSWORD"},
                                             "tls": {"ca_file": GROUP_VARS_ALL["mainbus_registry_ca_file"]}}}},
          "registries.yaml: only the installation's registry, as mainbus-images, trusting mainbus-ca")
check(GROUP_VARS_ALL["mainbus_registry_ca_file"] == "/etc/rancher/rke2/mainbus-ca.crt"
      and "/var/lib/rancher/rke2/agent/etc/containerd/certs.d/{{ mainbus_own_image_registry }}/hosts.toml"
      in rke2_vars["rke2_server_registry_hosts_toml"]
      and rke2_vars["rke2_server_registries"] == "/etc/rancher/rke2/registries.yaml",
      "the registry's CA file, registries.yaml and the hosts.toml RKE2 renders from it")
reg_tasks = [t for t in rke2_main_tasks if t.get("ansible.builtin.template", {}).get("src") == "registries.yaml.j2"]
check(len(reg_tasks) == 1 and reg_tasks[0].get("no_log") is True
      and reg_tasks[0].get("ansible.builtin.template", {}).get("mode") == "0600"
      and 0 <= rke2_main.find("src: registries.yaml.j2") < rke2_main.find("- name: Install RKE2\n")
      and f"{reg_tasks[0].get('register')} is changed" in rke2_restart_when
      and "not rke2_server_registry_hosts.stat.exists" in rke2_restart_when,
      "registries.yaml (0600, no_log) is written before RKE2 is installed; a change or a containerd without "
      "its hosts.toml restarts RKE2 in the one restart")
ca_main = (ROOT / "ansible/roles/cluster_access/tasks/main.yml").read_text()
check(ca_main.find("check_no_pending_snapshot") < ca_main.find('dest: "{{ mainbus_registry_ca_file }}"')
      < ca_main.find("include_tasks: restart.yml"),
      "cluster_access writes mainbus-ca for containerd after the pending snapshot check, without a restart of its own")
# <<< MainBus's own image <<<

# The UI: every platform tool's host, as the Flux variable, in the
# Deployment and in the UI's own table (rust/src/ui/mod.rs, TOOLS).
ui_dep = next(w for d, w in mb_workloads if d == "mainbus-ui")
ui_c = pod_spec(ui_dep)["containers"][0]
ui_env = {e["name"]: e.get("value") for e in ui_c.get("env", [])}
ui_tool_keys = {k for k in WEB_HOSTNAMES if k != "mainbus_ui"}
ui_hosts = {n[len("MAINBUS_HOST_"):].lower(): v for n, v in ui_env.items() if n.startswith("MAINBUS_HOST_")}
check(ui_hosts == {k: f"${{{k}_host}}" for k in ui_tool_keys},
      f"mainbus-ui gets every platform tool's host as MAINBUS_HOST_<KEY>=${{<key>_host}} ({sorted(ui_hosts)})")
ui_rs = (ROOT / "rust/src/ui/mod.rs").read_text()
_ui_tools_block = re.search(r"^pub const TOOLS: \[Tool; (\d+)\] = \[\n(.*?)^\];", ui_rs, re.M | re.S)
rs_tools = re.findall(r'\bkey: "([a-z_]+)"', _ui_tools_block.group(2)) if _ui_tools_block else []
check(set(rs_tools) == ui_tool_keys and len(rs_tools) == len(set(rs_tools)) == int(_ui_tools_block.group(1)),
      f"rust/src/ui lists exactly the platform tools ({sorted(rs_tools)})")
check(ui_env.get("MAINBUS_UI_EXTERNAL_URL") == "https://${mainbus_ui_host}"
      and ui_env.get("MAINBUS_UI_ISSUER") == "https://${authentik_host}/application/o/mainbus-ui/"
      and ui_env.get("MAINBUS_UI_SUPPORT_URL") == "https://${forgejo_host}/mainbus-support/support"
      and ui_env.get("MAINBUS_UI_SUPPORT_SIGNIN_URL") == "https://${forgejo_host}" + SUPPORT_SIGNIN_PATH
      and ui_env.get("MAINBUS_UI_SUPPORT_EMAIL") == "${support_email}"
      and ui_env.get("SSL_CERT_DIR") == "/etc/ssl/certs:/run/mainbus-ca",
      "mainbus-ui: its own URL, authentik's per-provider issuer, the support repository (what the support page "
      "prints) and the single sign-on start its links go to, the mail (ADR-0025), mainbus-ca trusted")
# The installation and its stage on every page (ADR-0027), and which tools
# need the VPN, from each tool's exposure (ADR-0026).
ui_exposure = {n[len("MAINBUS_EXPOSURE_"):].lower(): v for n, v in ui_env.items() if n.startswith("MAINBUS_EXPOSURE_")}
check(ui_env.get("MAINBUS_UI_INSTALLATION") == "${mainbus_environment}"
      and ui_env.get("MAINBUS_UI_STAGE") == "${mainbus_stage}"
      and ui_exposure == {k: f"${{{k}_exposure}}" for k in ui_tool_keys},
      f"mainbus-ui gets the installation, its stage and every tool's exposure as "
      f"MAINBUS_EXPOSURE_<KEY>=${{<key>_exposure}} ({sorted(ui_exposure)})")
# The command line page: the API server's address
# as the administrator's kubeconfig has it, nothing of kubelogin's (the page
# gives a token, no plugin).
_kubeconfig_role = (ROOT / "ansible/roles/kubeconfig/tasks/main.yml").read_text()
# With an empty default: an installation whose ConfigMap lacks the key yet
# still reconciles, and the UI starts with the page left out.
check(ui_env.get("MAINBUS_UI_KUBECTL_SERVER") == "${api_server_url:=}"
      and "'api_server_url': 'https://' ~ mainbus_api_endpoint ~ ':6443'"
      in str(GROUP_VARS_ALL.get("mainbus_flux_variables"))
      and "'https://' ~ mainbus_api_endpoint ~ ':6443'" in _kubeconfig_role
      and not any(n.startswith("MAINBUS_UI_KUBECTL_") and n != "MAINBUS_UI_KUBECTL_SERVER" for n in ui_env),
      "mainbus-ui's command line page: the API server as the administrator's kubeconfig reaches it "
      "(api_server_url, empty until mainbus up writes it), and no other MAINBUS_UI_KUBECTL_ variable")
ui_ports = {p["name"]: p["containerPort"] for p in ui_c.get("ports", [])}
check(ui_ports == {"http": 8080, "ops": 9090}
      and ui_c.get("readinessProbe", {}).get("httpGet") == {"path": "/readyz", "port": "ops"}
      and ui_c.get("livenessProbe", {}).get("httpGet") == {"path": "/healthz", "port": "ops"},
      "mainbus-ui: the app on 8080, health and metrics on 9090, probes on the ops port")
ui_kinds = {(doc["kind"], doc["metadata"]["name"]): doc for doc in mb_docs["mainbus-ui"]}
ui_svc = ui_kinds.get(("Service", "mainbus-ui"), {})
ui_ing = ui_kinds.get(("Ingress", "mainbus-ui"), {})
check([p["targetPort"] for p in ui_svc.get("spec", {}).get("ports", [])] == ["http"]
      and ui_ing.get("spec", {}).get("rules", [{}])[0].get("http", {}).get("paths", [{}])[0]
      .get("backend", {}).get("service", {}).get("port") == {"name": "http"},
      "mainbus-ui: the Service and the Ingress carry only the app port, never health or metrics")
# The PodMonitor is in monitoring/, applied by mainbus-ui-monitoring, so the
# UI never waits for the monitoring stack's CRDs.
_ui_mon = ROOT / "platform/mainbus-ui/monitoring"
ui_pm = next((d for r in (yaml.safe_load((_ui_mon / "kustomization.yaml").read_text()) or {}).get("resources", [])
              for d in yaml.safe_load_all((_ui_mon / r).read_text()) if d and d.get("kind") == "PodMonitor"), {}) \
    if (_ui_mon / "kustomization.yaml").exists() else {}
check(ui_pm.get("metadata", {}).get("name") == "mainbus-ui" and ("PodMonitor", "mainbus-ui") not in ui_kinds
      and ui_pm.get("spec", {}).get("podMetricsEndpoints") == [{"port": "ops", "path": "/metrics", "interval": "60s"}],
      "mainbus-ui: Alloy scrapes /metrics on the ops port (PodMonitor in monitoring/, not in the UI's own Kustomization)")
check("mainbus-ui" in ns_defined, "namespace mainbus-ui is defined in platform/namespaces")

# Namespaces in self service (README.md, "Namespaces"): the UI commits to
# the customer repository as the Forgejo machine account mainbus-ui (write
# on that repository alone, made by the customer objects Job, never an authentik
# user) and reads one Flux Kustomization. The backups pages (README.md,
# "Backups") write with the person's own token, never the
# account's; the account only reads Longhorn's volumes and backups. Exactly
# these two
# read-only grants, nothing else: ui_rbac_problems names anything more, and
# the mutants below prove it does.
UI_SA_SUBJECT = {"kind": "ServiceAccount", "name": "mainbus-ui", "namespace": "mainbus-ui"}
UI_GRANTS = {
    "mainbus-ui-customer-objects": ("flux-system", [{"apiGroups": ["kustomize.toolkit.fluxcd.io"],
                                                     "resources": ["kustomizations"],
                                                     "resourceNames": ["customer-objects"], "verbs": ["get"]}]),
    "mainbus-ui-longhorn-backups": ("longhorn-system", [{"apiGroups": ["longhorn.io"],
                                                         "resources": ["volumes", "backups"],
                                                         "verbs": ["get", "list"]}]),
}
RBAC_KINDS = ("Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding")


def ui_rbac_problems(ui_docs, other_docs):
    """What the UI's account may do beyond UI_GRANTS: [] when nothing.
    ui_docs are platform/mainbus-ui's documents, other_docs (path, doc) the
    rest of platform/, where no binding may name the account."""
    out = []
    rbac = [d for d in ui_docs if d.get("kind") in RBAC_KINDS]
    seen = sorted((d["kind"], d.get("metadata", {}).get("name")) for d in rbac)
    want = sorted((k, n) for n in UI_GRANTS for k in ("Role", "RoleBinding"))
    if seen != want:
        out.append(f"RBAC objects {seen}, expected {want}")
    for d in rbac:
        name, ns = d.get("metadata", {}).get("name"), d.get("metadata", {}).get("namespace")
        if name not in UI_GRANTS or d["kind"] not in ("Role", "RoleBinding"):
            continue
        want_ns, want_rules = UI_GRANTS[name]
        if ns != want_ns:
            out.append(f"{d['kind']} {name} in {ns}, expected {want_ns}")
        if d["kind"] == "Role" and (d.get("rules") != want_rules or d.get("aggregationRule")):
            out.append(f"Role {name} grants {d.get('rules')}, expected exactly {want_rules}")
        if d["kind"] == "RoleBinding" and (
                d.get("roleRef") != {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": name}
                or d.get("subjects") != [UI_SA_SUBJECT]):
            out.append(f"RoleBinding {name} binds {d.get('subjects')} to {d.get('roleRef')}")
    for path, d in other_docs:
        if d.get("kind") in ("RoleBinding", "ClusterRoleBinding") and any(
                ui_sa_covered(s) for s in d.get("subjects") or []):
            out.append(f"{path}: {d['kind']} {d.get('metadata', {}).get('name')} binds the UI's account")
    return out


# Every subject that covers the UI's account: itself, its user name, and the
# groups the API server puts every service account token in.
UI_SA_GROUPS = ("system:serviceaccounts", "system:serviceaccounts:mainbus-ui", "system:authenticated")


def ui_sa_covered(s):
    return ((s.get("kind") == "ServiceAccount" and s.get("name") == "mainbus-ui"
             and s.get("namespace") == "mainbus-ui")
            or (s.get("kind") == "User" and s.get("name") == "system:serviceaccount:mainbus-ui:mainbus-ui")
            or (s.get("kind") == "Group" and s.get("name") in UI_SA_GROUPS))


_ui_other_rbac = [(str(shown(f)), doc) for f in sorted((ROOT / "platform").rglob("*.yaml"))
                  if "platform/mainbus-ui/" not in str(f)
                  for doc in yaml.load_all(f.read_text(), Loader=TaggedLoader)
                  if isinstance(doc, dict) and doc.get("kind") in RBAC_KINDS]
ui_sa = ui_kinds.get(("ServiceAccount", "mainbus-ui"), {})
_ui_rbac = ui_rbac_problems(mb_docs["mainbus-ui"], _ui_other_rbac)
check(ui_sa.get("metadata", {}).get("namespace") == "mainbus-ui" and ui_sa.get("automountServiceAccountToken") is False
      and not _ui_rbac,
      "mainbus-ui: its service account may get the Kustomization flux-system/customer-objects and get and list "
      f"Longhorn's volumes and backups in longhorn-system, nothing else {_ui_rbac or ''}")


def _ui_lh(docs, kind="Role"):
    return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"] == "mainbus-ui-longhorn-backups")


def _ui_rbac_mutant(change):
    docs = copy.deepcopy(mb_docs["mainbus-ui"])
    change(docs)
    return docs


_ui_mutants = {
    "watch": lambda ds: _ui_lh(ds)["rules"][0]["verbs"].append("watch"),
    "delete": lambda ds: _ui_lh(ds)["rules"][0]["verbs"].append("delete"),
    "settings": lambda ds: _ui_lh(ds)["rules"][0]["resources"].append("settings"),
    "backuptargets": lambda ds: _ui_lh(ds)["rules"][0]["resources"].append("backuptargets"),
    "wildcard": lambda ds: _ui_lh(ds)["rules"][0].update(resources=["*"]),
    "secrets": lambda ds: _ui_lh(ds)["rules"].append({"apiGroups": [""], "resources": ["secrets"], "verbs": ["get"]}),
    "another namespace": lambda ds: _ui_lh(ds)["metadata"].update(namespace="c-shop"),
    "a ClusterRole": lambda ds: ds.append({"kind": "ClusterRole", "metadata": {"name": "mainbus-ui-longhorn-backups"},
                                           "rules": _ui_lh(ds)["rules"]}),
    "a ClusterRoleBinding": lambda ds: _ui_lh(ds, "RoleBinding").update(kind="ClusterRoleBinding"),
    "a bound ClusterRole": lambda ds: _ui_lh(ds, "RoleBinding")["roleRef"].update(kind="ClusterRole", name="view"),
    "another subject": lambda ds: _ui_lh(ds, "RoleBinding")["subjects"].append(
        {"kind": "Group", "name": "system:serviceaccounts"}),
    "a third Role": lambda ds: ds.append({"kind": "Role", "metadata": {"name": "mainbus-ui-extra",
                                                                     "namespace": "longhorn-system"}, "rules": []}),
}
_ui_toothless = [n for n, m in _ui_mutants.items() if not ui_rbac_problems(_ui_rbac_mutant(m), _ui_other_rbac)]
_ui_elsewhere_subjects = [UI_SA_SUBJECT, {"kind": "User", "name": "system:serviceaccount:mainbus-ui:mainbus-ui"},
                          *({"kind": "Group", "name": g} for g in UI_SA_GROUPS)]
_ui_elsewhere_missed = [s for s in _ui_elsewhere_subjects if not ui_rbac_problems(
    mb_docs["mainbus-ui"], _ui_other_rbac + [(
        "platform/x/rbac.yaml", {"kind": "ClusterRoleBinding", "metadata": {"name": "x"}, "subjects": [s],
                                 "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                                             "name": "view"}})])]
check(not _ui_toothless and not _ui_elsewhere_missed,
      "mainbus-ui: the rule on its service account fails on a wider Longhorn Role (watch, delete, settings, "
      "backuptargets, *, Secrets, another namespace), a ClusterRole or ClusterRoleBinding, another subject, "
      "a third Role and a binding elsewhere in platform/ of the account, its user name, or a group it is in "
      f"(system:serviceaccounts, system:serviceaccounts:mainbus-ui, system:authenticated) "
      f"{_ui_toothless or ''}{_ui_elsewhere_missed or ''}")
ui_refs = {e["name"]: (e.get("valueFrom") or {}).get("secretKeyRef") for e in ui_c.get("env", [])}
check(ui_env.get("MAINBUS_UI_FORGEJO_URL") == "http://forgejo-http.mainbus-forgejo.svc:3000"
      and ui_env.get("MAINBUS_UI_CUSTOMER_REPO") == "mainbus-operator/customer-objects"
      and ui_refs.get("MAINBUS_UI_FORGEJO_USERNAME") == {"name": "mainbus-ui-forgejo", "key": "username"}
      and ui_refs.get("MAINBUS_UI_FORGEJO_PASSWORD") == {"name": "mainbus-ui-forgejo", "key": "password"}
      and str(ui_env.get("MAINBUS_UI_QUOTA", "")).split()
      == [f"{k.replace('_', '-').replace('quota-', '')}=${{customer_{k}}}" for k in
          ("quota_cpu", "quota_memory", "quota_storage", "container_cpu", "container_memory")],
      "mainbus-ui: the customer repository through Forgejo's Service as mainbus-ui, the quota defaults from Flux")
ui_np = ui_kinds.get(("NetworkPolicy", "mainbus-ui-isolation"), {})
check({"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mainbus-forgejo"}},
               "podSelector": {"matchLabels": {"app.kubernetes.io/name": "forgejo"}}}],
       "ports": [{"protocol": "TCP", "port": 3000}]} in ui_np.get("spec", {}).get("egress", [])
      and {"ports": [{"protocol": "TCP", "port": 6443}]} in ui_np["spec"]["egress"]
      and len(ui_np["spec"]["egress"]) == 4,
      "mainbus-ui: egress to CoreDNS, Traefik, Forgejo's HTTP port and the API server's port only")
check('account "$ui" "$UI_DIR"' in co_sh and '--data-binary \'{"permission":"write"}\'' in co_sh
      and 'PUT "/repos/$ORG/$REPO/collaborators/$ui"' in co_sh,
      "the Job makes mainbus-ui a restricted machine account that writes mainbus-operator/customer-objects alone")
for env in ENVS:
    gen = {(e["namespace"], e["name"]): e for e in generated_secrets(env)}
    fui = gen.get(("mainbus-forgejo", "forgejo-ui"), {})
    mui = gen.get(("mainbus-ui", "mainbus-ui-forgejo"), {})
    check(fui.get("file") == "customer-objects/forgejo-ui.sops.yaml" and fui.get("type") == "kubernetes.io/basic-auth"
          and fui.get("data", {}).get("username") == {"value": "mainbus-ui"}
          and fui.get("data", {}).get("password", {}).get("generate") == "password"
          and mui.get("file") == "mainbus-ui/mainbus-ui-forgejo.sops.yaml"
          and mui.get("data") == {"username": {"template": "${mainbus-forgejo/forgejo-ui/username}"},
                                  "password": {"template": "${mainbus-forgejo/forgejo-ui/password}"}},
          f"{env}: mainbus-ui's Forgejo password is one generated value, for the Job and for the UI")
    for ks, secret, ns in (("customer-objects-secrets", "forgejo-ui", "mainbus-forgejo"),
                           ("mainbus-ui-secrets", "mainbus-ui-forgejo", "mainbus-ui")):
        check({"apiVersion": "v1", "kind": "Secret", "name": secret, "namespace": ns}
              in cluster_spec(env, ks, substitute=False).get("healthChecks", []), f"{env}: {ks} waits for {secret}")

# The UI's OIDC client: the blueprint and the Deployment agree, the secret is
# the generated pair, and the worker has it.
ui_bp = yaml.load((ROOT / "platform/authentik/blueprints/mainbus-ui.yaml").read_text(), Loader=TaggedLoader)
ui_prov = next((e["attrs"] for e in ui_bp["entries"] if e["model"] == "authentik_providers_oauth2.oauth2provider"), {})
ui_app = next((e for e in ui_bp["entries"] if e["model"] == "authentik_core.application"), {})
check(ui_prov.get("client_id") == ui_env.get("MAINBUS_UI_CLIENT_ID") == "mainbus-ui"
      and ui_prov.get("client_type") == "confidential" and ui_prov.get("grant_types") == ["authorization_code"]
      and ui_prov.get("redirect_uris") == [{"matching_mode": "strict",
                                            "url": ui_env.get("MAINBUS_UI_EXTERNAL_URL") + "/auth/callback"}]
      and ui_prov.get("issuer_mode") == "per_provider" and ui_prov.get("include_claims_in_id_token") is True
      and ui_app.get("identifiers", {}).get("slug") == "mainbus-ui"
      and ui_prov.get("client_secret") == ("!Env", "MAINBUS_UI_CLIENT_SECRET"),
      "authentik's mainbus-ui client: confidential, code grant, the UI's callback, claims in the ID token, slug mainbus-ui")
# The UI's ID token is an API credential only for the backups pages, for
# authentik's default hour, written out so that an installation that applied
# the day of hours=24 goes back to it: the command
# line page shows no token.
# The lifetime the page states is that of mainbus kubeconfig's token, the
# provider kubernetes-device's.
_k8s_prov = by_client.get("kubernetes-device", {}).get("attrs", {})
_kubectl_rs = (ROOT / "rust/src/ui/kubectl.rs").read_text()
_hours = re.search(r"pub const TOKEN_LIFETIME_HOURS: i64 = (\d+);", _kubectl_rs)
check(ui_prov.get("access_token_validity") == "hours=1"
      and _hours is not None
      and _seconds(_k8s_prov.get("access_token_validity", "hours=1")) == int(_hours.group(1)) * 3600,
      "authentik's mainbus-ui provider: access_token_validity hours=1, written out; the command line page states "
      "the lifetime of the provider kubernetes-device's token (TOKEN_LIFETIME_HOURS in rust/src/ui/kubectl.rs)")
# No token on the command line page: no cookie of its own, no file, no
# set-credentials (outside the tests, which check their absence).
check(not any(s in _kubectl_rs.split("#[cfg(test)]")[0] + ui_rs.split("#[cfg(test)]")[0] for s in ("mainbus_ui_kubectl", "KUBECTL_COOKIE", "/kubectl/kubeconfig",
                                                 "set-credentials", "kubectl_cookie"))
      and '(true, _, "/kubectl/cluster") => self.kubectl_cluster(),' in ui_rs,
      "the MainBus UI's command line page gives no token (no cookie, no file, no login command); "
      "/kubectl/cluster stays for mainbus kubeconfig --domain")
check('format!("{external}/auth/callback")' in (ROOT / "rust/src/bin/mainbus-ui.rs").read_text()
      and '(true, _, "/auth/callback") => self.callback(req),' in ui_rs,
      "the UI serves the callback the blueprint registers")
worker_refs = {e["name"]: e.get("valueFrom", {}).get("secretKeyRef") for e in ak_hr["worker"].get("env", [])}
check(worker_refs.get("MAINBUS_UI_CLIENT_SECRET") == {"name": "authentik-client-mainbus-ui", "key": "client-secret"}
      and worker_refs.get("MAINBUS_VPN_LEAVERS_TOKEN") == {"name": "authentik-vpn-leavers", "key": "token"},
      "authentik's worker reads the UI's client secret and the leavers token from their generated Secrets")
check("blueprints/mainbus-ui.yaml" in generated.get("authentik-blueprints", {}).get("files", [])
      and "blueprints/vpn-leavers.yaml" in generated.get("authentik-blueprints", {}).get("files", []),
      "authentik mounts the UI's and the leavers job's blueprints")
for env in ENVS:
    gen = {(e["namespace"], e["name"]): e.get("data", {}) for e in generated_secrets(env)}
    check(gen.get(("mainbus-ui", "mainbus-ui-config"), {}).get("client-secret")
          == {"template": "${mainbus-authentik/authentik-client-mainbus-ui/client-secret}"}
          and gen.get(("mainbus-authentik", "authentik-client-mainbus-ui"), {}).get("client-secret", {})
          .get("generate") == "password"
          and gen.get(("mainbus-ui", "mainbus-ui-config"), {}).get("session-secret", {}).get("generate") == "password"
          and gen[("mainbus-ui", "mainbus-ui-config")]["session-secret"].get("length", 32) >= 32,
          f"{env}: the UI's client secret is one generated value on both sides; its cookie key is generated, 32+")
    check(gen.get(("mainbus-vpn", "vpn-leavers-authentik"), {}).get("token")
          == {"template": "${mainbus-authentik/authentik-vpn-leavers/token}"}
          and gen.get(("mainbus-authentik", "authentik-vpn-leavers"), {}).get("token", {}).get("generate") == "password",
          f"{env}: the leavers job's authentik token is one generated value on both sides")

# The leavers job: authentik's groups are wg-portal's, both APIs through
# traefik-vpn with TLS, secrets only as files, never a delete, dry run first.
lv_job = next(w for d, w in mb_workloads if d == "vpn-leavers")
lv_ps = pod_spec(lv_job)
lv_c = lv_ps["containers"][0]
lv_args = dict(a.lstrip("-").split("=", 1) if "=" in a else (a.lstrip("-"), True) for a in lv_c.get("args", []))
wgp_groups = yaml.safe_load((ROOT / "platform/wg-portal/config.yaml").read_text())["auth"]["oidc"][0][
    "allowed_user_groups"]
check(lv_job["metadata"]["namespace"] == "mainbus-vpn" and lv_job["spec"].get("concurrencyPolicy") == "Forbid"
      and lv_ps.get("restartPolicy") == "Never",
      "vpn-leavers: a CronJob in mainbus-vpn, one run at a time")
check(lv_args.get("authentik-url") == "https://${authentik_host}" and lv_args.get("wg-portal-url") == "https://${wg_portal_host}"
      and lv_args.get("groups", "").split(",") == wgp_groups and lv_args.get("expiry-days") == "90",
      "vpn-leavers: authentik and wg-portal by their hostnames (TLS, traefik-vpn), wg-portal's own groups, 90 days expiry")
check(not [e for e in lv_c.get("env", []) if "valueFrom" in e]
      and {(v["secret"]["secretName"], tuple(i["key"] for i in v["secret"]["items"]))
           for v in lv_ps.get("volumes", []) if "secret" in v}
      == {("vpn-leavers-authentik", ("token",)), ("wg-portal-admin", ("username", "api-token")),
          ("wg-portal-tls", ("ca.crt",))},
      "vpn-leavers: secrets as files only: its authentik token, wg-portal's admin name and API token (not its password)")
lv_bp = yaml.load((ROOT / "platform/authentik/blueprints/vpn-leavers.yaml").read_text(), Loader=TaggedLoader)
lv_by = {(e["model"], e.get("state", "present")): e for e in lv_bp["entries"]}
lv_role = lv_by.get(("authentik_rbac.role", "present"), {})
lv_user = lv_by.get(("authentik_core.user", "present"), {})
lv_tok = lv_by.get(("authentik_core.token", "present"), {})
lv_old = lv_by.get(("authentik_core.token", "absent"), {})
check(len(lv_by) == len(lv_bp["entries"]) == 4,
      "authentik's blueprint for the job declares a role, a service account, its token, and removes akadmin's old one")
check(lv_role.get("identifiers") == {"name": "mainbus-vpn-leavers"}
      and sorted((lv_role.get("attrs") or {}).get("permissions") or [])
      == ["authentik_core.view_group", "authentik_core.view_user"],
      "vpn-leavers: its role holds view_user and view_group, nothing else")
check(lv_user.get("identifiers") == {"username": "mainbus-vpn-leavers"}
      and (lv_user.get("attrs") or {}).get("roles") == [("!KeyOf", lv_role.get("id"))]
      and (lv_user.get("attrs") or {}).get("groups") == [],
      "vpn-leavers: the service account mainbus-vpn-leavers holds that role alone, directly, in no group")
check(lv_tok.get("identifiers") == {"identifier": "mainbus-vpn-leavers"}
      and lv_tok.get("attrs", {}).get("key") == ("!Env", "MAINBUS_VPN_LEAVERS_TOKEN")
      and lv_tok["attrs"].get("intent") == "api" and lv_tok["attrs"].get("expiring") is False
      and lv_tok["attrs"].get("user") == ("!KeyOf", lv_user.get("id")),
      "vpn-leavers: the API token mainbus-vpn-leavers (the key from the worker, non-expiring) is the service "
      "account's, not akadmin's")
check(lv_old.get("identifiers") == {"identifier": "mainbus-vpn-leavers"}
      and lv_old.get("conditions") == [("!Find", ["authentik_core.token", ["identifier", "mainbus-vpn-leavers"],
                                                  ["user__username", "akadmin"]])]
      and lv_old in lv_bp["entries"] and lv_tok in lv_bp["entries"]
      and lv_bp["entries"].index(lv_old) < lv_bp["entries"].index(lv_tok),
      "vpn-leavers: the old token is deleted only while it is still akadmin's, before the new one is declared")
check("mainbus-vpn-leavers" not in str(blueprints["blueprints/claims.yaml"]),
      "vpn-leavers: the service account is not an operator name the groups claim trusts")
# The job's code without its tests (whose fake wg-portal answers a DELETE
# with a failure): every request it sends is a GET, but for the PUT of a peer.
lv_src = re.split(r"^#\[cfg\(test\)\]$", (ROOT / "rust/src/leavers.rs").read_text(), flags=re.M)[0]
lv_methods = re.findall(r'(?:Call::new|self\.call)\("([A-Z]+)"', lv_src)
check(set(lv_methods) == {"GET", "PUT"} and lv_methods.count("PUT") == 1 and '"DELETE"' not in lv_src
      and "DELETE" not in re.split(r"^#\[cfg\(test\)\]$", (ROOT / "rust/src/client.rs").read_text(), flags=re.M)[0],
      "vpn-leavers never deletes: its only write is a peer update (PUT)")
lv_np = next((doc for doc in mb_docs["vpn-leavers"] if doc["kind"] == "NetworkPolicy"), {})
check(lv_np.get("spec", {}).get("policyTypes") == ["Ingress", "Egress"] and "ingress" not in lv_np["spec"]
      and len(lv_np["spec"].get("egress", [])) == 2,
      "vpn-leavers: no ingress; egress to CoreDNS and Traefik only")
mb_files = [p for d in ("rust/src", "rust/static", "platform/mainbus-ui", "platform/vpn-leavers")
            for p in (ROOT / d).rglob("*") if p.is_file()] + [
    ROOT / f for f in ("Dockerfile", ".dockerignore", "rust/Cargo.toml", "rust/rustfmt.toml",
                       "platform/authentik/blueprints/mainbus-ui.yaml",
                       "platform/authentik/blueprints/vpn-leavers.yaml")]
check(not [p for p in mb_files if re.search("[\u2013\u2014]", p.read_text())],
      "MainBus's own components: no en or em dashes in their files")
# <<< MainBus's own components, in Rust <<<
# >>> Customer layer (ADR-0024, platform/customer-namespaces/README.md) >>>
# The core of the customer layer: authentik's customer-admin role and its group,
# the profile scope that keeps mainbus-* groups to the operator, the
# downstream mappings of customer-admins, and customer namespaces (the
# ValidatingAdmissionPolicies, the restricted identity Flux applies the
# customer repository with, the repository's Job and the lab's example).
# The policies' CEL runs on a real API server in
# tests/customer_layer/policy_live.py; the claim expression runs in
# tests/customer_layer/test_claims.py.

# --- authentik: the customer-admin role ------------------------------------------
# Global permissions a customer role may hold (ADR-0024: admin interface,
# create users, see every user and group; NOT create
# groups), and what it must never
# hold: global add_group (authentik's authentik_core.add_group is the one the
# API checks, Django's auth.add_group is a row the role got too up to authentik
# 2026.8, whose role serializer took codenames: either form is refused),
# change_user, delete_user,
# reset_user_password, impersonate,
# change_group, delete_group, any role or initial permissions permission,
# the membership and superuser permissions, the through tables that set
# memberships and roles, and system settings (authentik_admin, where 2026.11
# moved the settings model, and the authentik_rbac system permissions).
# Codenames as in authentik 2026.8.4 and 2026.11.0 (authentik/core/models.py,
# authentik/rbac/models.py, blueprints/schema.json).
CUSTOMER_ROLE_ALLOWED = {"authentik_rbac.access_admin_interface", "authentik_core.add_user",
                         "authentik_core.view_user", "authentik_core.view_group"}
CUSTOMER_FORBIDDEN = re.compile(
    r"^authentik_core\.(add_group|change_user|delete_user|reset_user_password|impersonate|change_group|delete_group"
    r"|add_user_to_group|remove_user_from_group|enable_group_superuser|disable_group_superuser"
    r"|(add|change|delete)_(usergroup|userrole|grouprole))$"
    r"|^auth\.(add|change|delete)_(group|permission)$"
    r"|^authentik_rbac\.(?!access_admin_interface$)"
    r"|^authentik_(blueprints|brands|flows|tenants|admin|crypto)\.")
# On objects a customer admin creates (initial permissions), these and no
# more: managing its own users, never a group (it creates
# none, and change_group on one it made before lets it set the parents, which
# is how the group parents hole worked), impersonation, superuser or roles.
CUSTOMER_INITIAL_ALLOWED = {"change_user", "delete_user", "reset_user_password"}


def customer_initial_problems(codes):
    """Why initial permissions (codename, app label) are refused, if they are."""
    return [f"{a}.{c}" for c, a in codes if c not in CUSTOMER_INITIAL_ALLOWED or a != "authentik_core"]


for _bad in ("change_group", "delete_group", "add_user_to_group", "remove_user_from_group", "add_group",
             "impersonate", "change_role", "enable_group_superuser"):
    check(customer_initial_problems([(c, "authentik_core") for c in sorted(CUSTOMER_INITIAL_ALLOWED)] + [(_bad, "authentik_core")])
          == [f"authentik_core.{_bad}"], f"customer layer: initial permissions holding {_bad} are refused")
check(customer_initial_problems([("change_user", "auth")]) == ["auth.change_user"]
      and customer_initial_problems([(c, "authentik_core") for c in sorted(CUSTOMER_INITIAL_ALLOWED)]) == [],
      "customer layer: initial permissions are accepted for authentik's core app only, and exactly the three user ones")


def customer_role_problems(perms):
    """Why a customer role's global permissions are refused, if they are."""
    out = [p for p in perms if CUSTOMER_FORBIDDEN.search(p)]
    out += [p for p in perms if p not in CUSTOMER_ROLE_ALLOWED and p not in out]
    return out


# The checker itself refuses each forbidden permission (what ADR-0024 means
# by "mainbus test refuses a customer role with a forbidden permission").
for _bad in ("authentik_core.change_user", "authentik_core.delete_user", "authentik_core.reset_user_password",
             "authentik_core.impersonate", "authentik_core.change_group", "authentik_core.delete_group",
             "authentik_core.add_group", "auth.add_group", "auth.change_group", "auth.delete_group",
             "authentik_rbac.add_role", "authentik_rbac.assign_role_permissions",
             "authentik_rbac.change_initialpermissions", "authentik_core.add_usergroup",
             "authentik_core.enable_group_superuser", "authentik_rbac.edit_system_settings"):
    check(customer_role_problems(sorted(CUSTOMER_ROLE_ALLOWED) + [_bad]) == [_bad],
          f"customer layer: a customer role holding {_bad} is refused")
cust_roles = {e["identifiers"]["name"]: (bp, e) for bp, doc in blueprints.items() for e in doc["entries"]
              if e["model"] == "authentik_rbac.role"}
# Besides customer-admin, only service account roles, named after their
# account, in its blueprint, held by no group, each with exactly the
# permissions SERVICE_ACCOUNTS lists for it. Never what makes an account an
# administrator: writing users, groups, memberships, roles, tokens, flows,
# brands, blueprints or certificates, impersonation or superuser.
SA_FORBIDDEN = re.compile(
    r"^authentik_core\.(?!view_)|^authentik_core\.view_token_key$"
    r"|^authentik_rbac\.(?!(view|edit)_system_settings$)"
    r"|^authentik_(blueprints|brands|flows|tenants|admin|crypto|policies)\.")
for _bad in ("authentik_core.change_user", "authentik_core.add_token", "authentik_core.impersonate",
             "authentik_core.enable_group_superuser", "authentik_rbac.assign_role_permissions",
             "authentik_rbac.access_admin_interface", "authentik_brands.change_brand", "authentik_flows.change_flow",
             "authentik_core.view_token_key"):
    check(SA_FORBIDDEN.search(_bad), f"authentik: a service account role holding {_bad} is refused")
sa_roles = {n: v for n, v in cust_roles.items() if n != "customer-admin"}
check("customer-admin" in cust_roles and cust_roles["customer-admin"][0] == "blueprints/customer-admins.yaml"
      and {(bp, n) for n, (bp, _) in sa_roles.items()} == set(SERVICE_ACCOUNTS),
      f"customer layer: authentik's blueprints declare customer-admin (customer-admins.yaml) and one role per service "
      f"account, named after it, in its blueprint ({sorted(cust_roles)})")
for rname, (bp, e) in sorted(sa_roles.items()):
    perms = (e.get("attrs") or {}).get("permissions") or []
    held_by_group = [x for x in blueprints[bp]["entries"] if x["model"] == "authentik_core.group"
                     and ("!KeyOf", e.get("id")) in ((x.get("attrs") or {}).get("roles") or [])]
    check(perms and sorted(perms) == sorted(SERVICE_ACCOUNTS.get((bp, rname), ()))
          and not [p for p in perms if SA_FORBIDDEN.search(p)] and not held_by_group,
          f"authentik: service account role {rname} holds exactly {sorted(SERVICE_ACCOUNTS.get((bp, rname), ()))}, "
          "nothing an administrator holds, and no group holds it")
cust_roles = {n: v for n, v in cust_roles.items() if n == "customer-admin"}
for rname, (bp, e) in sorted(cust_roles.items()):
    perms = (e.get("attrs") or {}).get("permissions") or []
    check(not customer_role_problems(perms) and set(perms) == CUSTOMER_ROLE_ALLOWED,
          f"customer layer: role {rname} holds exactly the admin interface, add_user, view_user and "
          f"view_group: no add_group in either form, nothing forbidden {customer_role_problems(perms) or ''}")
cust_entries = blueprints.get("blueprints/customer-admins.yaml", {}).get("entries", [])
cust_group = next((e for e in cust_entries if e["model"] == "authentik_core.group"), {})
cust_role_id = (cust_roles.get("customer-admin", (None, {}))[1]).get("id")
check(cust_group.get("identifiers") == {"name": "customer-admins"}
      and (cust_group.get("attrs") or {}).get("roles") == [("!KeyOf", cust_role_id)]
      and (cust_group.get("attrs") or {}).get("is_superuser") is False
      and "users" not in (cust_group.get("attrs") or {}) and "parents" not in (cust_group.get("attrs") or {}),
      "customer layer: the group customer-admins holds the role customer-admin, is no superuser, and gets no "
      "members or parents from Git")
cust_init = [e for e in cust_entries if e["model"] == "authentik_rbac.initialpermissions"]
init_codes = [(f[1][1][1], f[1][2][1]) for e in cust_init for f in (e.get("attrs") or {}).get("permissions", [])
              if isinstance(f, tuple) and f[0] == "!Find" and f[1][0] == "auth.permission"]
check(len(cust_init) == 1 and (cust_init[0].get("attrs") or {}).get("role") == ("!KeyOf", cust_role_id)
      and len(init_codes) == len(cust_init[0]["attrs"]["permissions"])
      and {c for c, _ in init_codes} == CUSTOMER_INITIAL_ALLOWED
      and not customer_initial_problems(init_codes) and len(init_codes) == len(CUSTOMER_INITIAL_ALLOWED),
      f"customer layer: initial permissions give customer-admin only management of the users its members "
      f"create, never a group, impersonation, superuser or roles ({sorted(c for c, _ in init_codes)})")
# No blueprint creates a human user or sets a membership (ADR-0024,
# ADR-0027). A token a blueprint declares belongs to a service account of
# the same blueprint, never to akadmin or a person; a token entry with
# state absent only deletes.
sa_ids = {(bp, e.get("id")) for bp, e in bp_users}
check(not [bp for bp, doc in blueprints.items() for e in doc["entries"]
           if (e["model"] == "authentik_core.user" and (bp, e["identifiers"].get("username")) not in SERVICE_ACCOUNTS)
           or (e["model"] == "authentik_core.token" and e.get("state", "present") != "absent"
               and not (isinstance((e.get("attrs") or {}).get("user"), tuple) and e["attrs"]["user"][0] == "!KeyOf"
                        and (bp, e["attrs"]["user"][1]) in sa_ids))
           or (e["model"] == "authentik_core.group" and "users" in (e.get("attrs") or {}))],
      "customer layer: no blueprint creates a human authentik user, a token not owned by its own service account, "
      "or puts anyone in a group")

# --- authentik: the profile scope ------------------------------------------------
claims_doc = blueprints.get("blueprints/claims.yaml", {})
claims_map = next((e for e in claims_doc.get("entries", [])
                   if e["model"] == "authentik_providers_oauth2.scopemapping"), {})
check(claims_doc.get("metadata", {}).get("name") == "MainBus - Claims"
      and claims_map.get("identifiers") == {"name": PROFILE_MAPPING}
      and (claims_map.get("attrs") or {}).get("scope_name") == "profile",
      f"customer layer: claims.yaml declares the scope mapping {PROFILE_MAPPING} for the profile scope")
claims_expr = (claims_map.get("attrs") or {}).get("expression", "")
# The operator's user names are the environment's (operator.usernames in
# environment.yml, the Flux variable operator_usernames), plus akadmin; the
# "if u" keeps an empty list from trusting the empty user name. The invariant
# alert's policy reads the same list (tests/alerts/test_authentik_events.py).
OPERATORS_EXPR = 'operators = {u for u in "${operator_usernames}".split(",") if u} | {"akadmin"}'
check(OPERATORS_EXPR in claims_expr and 'customer_facing = {"mainbus-vpn-users"}' in claims_expr
      and "request.user.groups.all()" in claims_expr and "create" not in claims_expr,
      "customer layer: the operator usernames trusted downstream are akadmin and the environment's "
      "operator_usernames, read in claims.yaml; the expression creates nothing")
_invariant_policy = next((e["attrs"].get("expression", "") for e in blueprints.get("blueprints/authentik-alerts.yaml", {})
                     .get("entries", []) if e["model"] == "authentik_policies_expression.expressionpolicy"), "")
check(OPERATORS_EXPR in _invariant_policy
      and not re.findall(r"^ *operators = .*$", claims_expr + "\n" + _invariant_policy, re.M)[2:],
      "customer layer: the invariant alert's policy (authentik-alerts.yaml) takes the same operator usernames as "
      "claims.yaml, from operator_usernames")
oidc_providers = {e["identifiers"]["name"]: (bp, e) for bp, doc in blueprints.items() for e in doc["entries"]
                  if e["model"] == "authentik_providers_oauth2.oauth2provider"}
for name, (bp, e) in sorted(oidc_providers.items()):
    maps = [m for m in (e["attrs"].get("property_mappings") or []) if isinstance(m, tuple)]
    # !Find [model, [managed|name, value]] names a mapping of authentik's or of
    # MainBus's claims.yaml; !KeyOf <id> one this blueprint declares itself.
    own_ids = {x.get("id"): x["identifiers"]["name"] for x in blueprints[bp]["entries"]
               if x["model"] == "authentik_providers_oauth2.scopemapping" and "name" in x["identifiers"]}
    names = [m[1][1][1] if m[0] == "!Find" else own_ids.get(m[1]) for m in maps]
    meta = [x["attrs"]["identifiers"]["name"] for x in blueprints[bp]["entries"]
            if x["model"] == "authentik_blueprints.metaapplyblueprint"]
    check(PROFILE_MAPPING in names and "goauthentik.io/providers/oauth2/scope-profile" not in names
          and "MainBus - Claims" in meta,
          f"customer layer: provider {name} ({bp}) uses MainBus's profile scope, not authentik's, and applies "
          "MainBus - Claims first")
check(set(oidc_providers) == {"grafana", "forgejo", "headlamp", "kubernetes", "kubernetes-device", "wg-portal",
                              "mainbus-ui", "vaultwarden"},
      f"customer layer: the OIDC providers are Grafana, Forgejo, Headlamp, the API server's two, wg-portal, the "
      f"MainBus UI and Vaultwarden "
      f"({sorted(oidc_providers)})")

# >>> groups 1B: authentik >>>
# The customer's groups customer-developers and customer-viewers, and who may fill them
# (platform/authentik/README.md, "The
# customer's groups"). authentik 2026.8.4 lets a blueprint entry carry object permissions
# ("permissions" beside "attrs": codename as "app_label.codename", and a role): the
# customer-admin role gets add_user_to_group and remove_user_from_group on the two new
# groups and on mainbus-vpn-users, and NOTHING else there, change_group least of all (a
# customer admin may not rename them, set attributes or parents, delete them or make one
# a superuser group). The role's global list, pinned above, does not change.
CG_BP = "blueprints/customer-groups.yaml"
CG_GROUPS = ("customer-developers", "customer-viewers", "mainbus-vpn-users")
CG_ROLE = ("!Find", ["authentik_rbac.role", ["name", "customer-admin"]])
CG_PERMS = ("authentik_core.add_user_to_group", "authentik_core.remove_user_from_group")


def customer_group_problems(entries):
    """Why the object permissions of a blueprint's entries are refused, if they are: only
    the three groups carry any, each exactly the two member permissions for the role
    customer-admin (found by name), and each group is declared with is_superuser false and
    nothing else (no members, parents, attributes or roles)."""
    out = []
    seen = []
    for e in entries:
        perms = e.get("permissions")
        if perms is None:
            continue
        name = (e.get("identifiers") or {}).get("name")
        if e.get("model") != "authentik_core.group" or name not in CG_GROUPS:
            out.append(f"object permissions on {e.get('model')} {name}")
            continue
        seen.append(name)
        if not isinstance(perms, list) or any(not isinstance(p, dict) or set(p) != {"permission", "role"}
                                              for p in perms):
            out.append(f"{name}: a permission entry that is not exactly a permission and a role")
            continue
        got = sorted((p["permission"], repr(p["role"])) for p in perms)
        if got != sorted((c, repr(CG_ROLE)) for c in CG_PERMS):
            out.append(f"{name}: permissions {got}")
        if e.get("state", "present") != "present" or e.get("attrs") != {"is_superuser": False}:
            out.append(f"{name}: declared as {e.get('state')} {e.get('attrs')}")
    out += [f"{n} declared {seen.count(n)} times" for n in CG_GROUPS if seen.count(n) != 1]
    return out


_cg_good = [{"model": "authentik_core.group", "state": "present", "identifiers": {"name": n},
             "attrs": {"is_superuser": False},
             "permissions": [{"permission": c, "role": CG_ROLE} for c in CG_PERMS]} for n in CG_GROUPS]
check(customer_group_problems(_cg_good) == [], "customer groups: the checker accepts the declared shape")
for _what, _bad in (
        ("change_group", lambda g: g[0]["permissions"].append({"permission": "authentik_core.change_group", "role": CG_ROLE})),
        ("delete_group", lambda g: g[1]["permissions"].append({"permission": "authentik_core.delete_group", "role": CG_ROLE})),
        ("enable_group_superuser", lambda g: g[1]["permissions"].append(
            {"permission": "authentik_core.enable_group_superuser", "role": CG_ROLE})),
        ("only one of the two", lambda g: g[2]["permissions"].pop()),
        ("the bare codename", lambda g: g[0]["permissions"][0].update(permission="add_user_to_group")),
        ("a role by !KeyOf", lambda g: g[0]["permissions"][0].update(role=("!KeyOf", "customer-admin"))),
        ("another role", lambda g: g[0]["permissions"][0].update(role=("!Find", ["authentik_rbac.role", ["name", "x"]]))),
        ("a user", lambda g: g[0]["permissions"][0].update(user=1)),
        ("another group", lambda g: g.append({"model": "authentik_core.group", "identifiers": {"name": "mainbus-admins"},
                                              "permissions": g[0]["permissions"], "attrs": {"is_superuser": False}})),
        ("a member list", lambda g: g[0]["attrs"].update(users=[1])),
        ("a parent", lambda g: g[1]["attrs"].update(parents=["x"])),
        ("attributes", lambda g: g[2]["attrs"].update(attributes={"a": 1})),
        ("a superuser group", lambda g: g[0]["attrs"].update(is_superuser=True)),
        ("a role on the group", lambda g: g[0]["attrs"].update(roles=["x"])),
        ("a group deleted by state", lambda g: g[0].update(state="absent")),
        ("a role entry", lambda g: g.append({"model": "authentik_rbac.role", "identifiers": {"name": "customer-admin"},
                                             "permissions": []})),
        ("a group declared twice", lambda g: g.append(copy.deepcopy(g[0])))):
    _cg_try = copy.deepcopy(_cg_good)
    _bad(_cg_try)
    check(customer_group_problems(_cg_try) != [], f"customer groups: the checker refuses {_what}")

_cg_doc = blueprints.get(CG_BP, {})
_cg_entries = _cg_doc.get("entries", [])
check(CG_BP in blueprints and (_cg_doc.get("metadata") or {}).get("name") == "MainBus - Customer groups",
      "customer groups: customer-groups.yaml is one of the blueprints authentik mounts, named MainBus - Customer groups")
check(customer_group_problems(_cg_entries) == [] and sorted(
    (e.get("identifiers") or {}).get("name") for e in _cg_entries if e["model"] == "authentik_core.group")
    == sorted(CG_GROUPS),
      f"customer groups: customer-groups.yaml declares customer-developers, customer-viewers and mainbus-vpn-users, "
      f"each with exactly add_user_to_group and remove_user_from_group for the role customer-admin, no change_group, "
      f"no members, parents or attributes ({customer_group_problems(_cg_entries)})")
_cg_models = [e["model"] for e in _cg_entries]
_cg_meta = [(e.get("attrs") or {}).get("identifiers") for e in _cg_entries
            if e["model"] == "authentik_blueprints.metaapplyblueprint"]
check(_cg_models[:1] == ["authentik_blueprints.metaapplyblueprint"] and _cg_meta == [{"name": "MainBus - Customer admins"}]
      and _cg_entries[0]["attrs"].get("required") is True
      and set(_cg_models) == {"authentik_blueprints.metaapplyblueprint", "authentik_core.group"},
      "customer groups: the blueprint applies MainBus - Customer admins first, required (the role it names is declared "
      "there, and a role not found is skipped without an error), and declares groups only")
# A role that is not found is None and the importer skips its permission with no error
# (authentik/blueprints/v1/importer.py, _apply_permissions), and discovery order is not
# guaranteed: no other blueprint may carry object permissions, and the file the role is
# declared in must stay the one that holds it.
check(not [bp for bp, doc in blueprints.items() if bp != CG_BP
           for e in doc["entries"] if "permissions" in e],
      "customer groups: no other blueprint gives an object permission to anyone (entry level permissions)")
check(not [bp for bp, doc in blueprints.items() for e in doc["entries"]
           if e["model"] == "authentik_core.group" and set(e.get("attrs") or {}) - {"is_superuser", "roles"}],
      "customer groups: no blueprint sets members, parents or attributes of a group")
_cg_grp = {(bp, e["identifiers"]["name"]): e for bp, doc in blueprints.items() for e in doc["entries"]
           if e["model"] == "authentik_core.group"}
check(_cg_grp[("blueprints/groups.yaml", "mainbus-vpn-users")].get("attrs") == {"is_superuser": False}
      and ("blueprints/groups.yaml", "customer-developers") not in _cg_grp
      and ("blueprints/groups.yaml", "customer-viewers") not in _cg_grp,
      "customer groups: groups.yaml declares mainbus-vpn-users as before, the same attributes customer-groups.yaml restates")
_cg_role_perms = set((cust_roles["customer-admin"][1].get("attrs") or {}).get("permissions") or [])
check(_cg_role_perms == CUSTOMER_ROLE_ALLOWED and not [p for p in _cg_role_perms if "user_to_group" in p
                                                       or "change_group" in p or "delete_group" in p],
      "customer groups: the global permissions of customer-admin are unchanged (no member, change or delete right on "
      "any group, only on the three, by object)")
_cg_files = list(generated["authentik-blueprints"]["files"])
check(CG_BP in _cg_files and _cg_files.index(CG_BP) > _cg_files.index("blueprints/customer-admins.yaml")
      and _cg_files.index(CG_BP) < _cg_files.index("blueprints/grafana.yaml"),
      "customer groups: the kustomization generates customer-groups.yaml into authentik-blueprints, after "
      "customer-admins.yaml")
# The groups claim: customer-* names pass for everybody, no change to claims.yaml was needed
# (tests/customer_layer/test_claims.py runs the expression with both).
check('customer_facing = {"mainbus-vpn-users"}' in claims_expr and "customer-" not in claims_expr
      and 'g.startswith("mainbus-")' in claims_expr,
      "customer groups: the groups claim drops mainbus-* only, so customer-developers and customer-viewers pass as "
      "they are (claims.yaml has no list of customer groups)")
# The invariant alert's one exception: member changes of mainbus-vpn-users by a customer admin.
check(all(s in _invariant_policy for s in (
    'name == "mainbus-vpn-users"', 'name.startswith("customer-") and name != "customer-admins"',
    'filled and event.action == "model_updated"', 'http.get("method") == "POST"',
    '"add_user", "remove_user"', 'parts[:5] == ["", "api", "v3", "core", "groups"]',
    'parts[5].replace("-", "") == pk', 'not actor.is_superuser',
    'actor.all_roles().filter(name="customer-admin").exists()',
    # the user side: the user as it stands, roles and customer admins included
    'groups = set(user.all_groups().values_list("name", flat=True))',
    '.exclude(name="customer-admin")', '.exclude(name__startswith="ak-managed-role--")',
    'if "customer-admins" in groups:',
    'return str((event.user or {}).get("pk")) != str(user.pk)',
    # a user that no longer exists: its creation or change fires, its deletion is quiet
    'return event.action != "model_deleted"'))
      and _invariant_policy.count("return False") == 4
      and "mainbus-viewers" not in _invariant_policy and "mainbus-admins" not in _invariant_policy,
      "customer groups: the invariant alert's policy exempts only POST add_user and remove_user of the event's own "
      "group, mainbus-vpn-users or a customer-* group but customer-admins, by a customer-admin who is no superuser "
      "(tests/alerts/test_authentik_events.py); any other group event of a non-operator fires")
# mainbus-viewers is the operator's read-only account and nobody's customer: it stays, and
# the places that name it say so (the claim drops it for anyone but the operator, so a
# customer's person in it would get nothing, and a person of the customer belongs in
# customer-developers or customer-viewers).
# (The cluster access page says so too: the documentation repository's check.)
for _f, _needle in (("platform/authentik/blueprints/groups.yaml", "operator only"),
                    ("platform/authentik/README.md", "operator only")):
    check(_needle in (ROOT / _f).read_text(), f"customer groups: {_f} says mainbus-viewers is for the operator only")
_cg_cred = (ROOT / "scripts/credentials.sh").read_text()
check("mainbus-admins or mainbus-viewers" not in _cg_cred and "customer-developers" in _cg_cred
      and "operator" in next(ln for ln in _cg_cred.splitlines() if "Cluster UI (Headlamp)" in ln),
      "customer groups: credentials.sh does not offer mainbus-viewers to whoever signs in to Headlamp, it names the "
      "operator's accounts and customer-developers")
_cg_ak_readme = (ROOT / "platform/authentik/README.md").read_text()
check("customer-groups.yaml" in _cg_ak_readme and "### The customer's groups" in _cg_ak_readme
      and re.search(r"not removed.{0,80}deleting|deleting.{0,120}stays", _cg_ak_readme, re.S) is not None
      and "enable_group_superuser" in _cg_ak_readme and "hand-made group" in _cg_ak_readme,
      "customer groups: authentik's README documents the groups, that an applied permission stays when it is "
      "deleted from the file, the superuser check and the adoption of a hand-made group of the same name")
# Which member changes of mainbus-vpn-users by a customer admin do not fire is said
# on the alerts page, how the rule works and the runbook: the documentation
# repository's check.
check(not [f for f in ("platform/authentik/blueprints/customer-groups.yaml", "platform/authentik/blueprints/authentik-alerts.yaml",
                       "tests/alerts/test_authentik_events.py", "scripts/credentials.sh")
           if re.search("[\u2013\u2014]", (ROOT / f).read_text())],
      "customer groups: no en or em dashes in the files of this change")
# <<< groups 1B: authentik <<<

# >>> no group creation: authentik >>>
# A customer admin creates no group (ADR-0024;
# platform/authentik/README.md, "Customer admins create no groups").
# The role's list and the initial permissions are pinned above (add_group in neither form, no group
# permission among the initial ones). What follows keeps the rest of the change from drifting: the
# code mainbus smoke runs inside authentik (scripts/authentik_customer_rights.py) holds the same lists
# as the blueprints, smoke reads the live role with it, and the documents say who creates a group.
import ast  # noqa: E402

RIGHTS = ROOT / "scripts/authentik_customer_rights.py"
_rights_consts = {}
for _node in ast.parse(RIGHTS.read_text()).body:
    if (isinstance(_node, ast.Assign) and len(_node.targets) == 1 and isinstance(_node.targets[0], ast.Name)
            and _node.targets[0].id in ("GLOBAL_OK", "GLOBAL_TOLERATED", "INITIAL_OK", "USER_OBJECT_OK",
                                        "GROUP_OBJECT_OK", "DECLARED", "PRIVILEGED", "ROLE", "OPERATOR_GROUPS",
                                        "CUSTOMER_FACING", "CUSTOMER_ROLE", "SERVICE_ACCOUNTS")):
        _rights_consts[_node.targets[0].id] = ast.literal_eval(_node.value)


def rights_pin_problems(consts, role_perms, initial, member_perms, declared_groups):
    """Where the live check's lists differ from what the blueprints declare."""
    out = []
    # GLOBAL_OK is the blueprint's list exactly (authentik 2026.11 assigns only the app_label.codename a role entry
    # names); GLOBAL_TOLERATED is the one leftover of 2026.8's codename-wide assignment an upgraded installation holds.
    if consts.get("GLOBAL_OK") != set(role_perms):
        out.append(f"GLOBAL_OK {sorted(consts.get('GLOBAL_OK', ()))} is not the role's list")
    if consts.get("GLOBAL_TOLERATED") != {"auth.view_group"}:
        out.append(f"GLOBAL_TOLERATED {sorted(consts.get('GLOBAL_TOLERATED', ()))} is not auth.view_group alone")
    if any(p.endswith("add_group") for p in consts.get("GLOBAL_OK", set()) | consts.get("GLOBAL_TOLERATED", set())):
        out.append("GLOBAL_OK or GLOBAL_TOLERATED holds add_group")
    # The service accounts whose own role the check accepts: exactly those the blueprints declare (SERVICE_ACCOUNTS
    # here, each with a role named after it).
    if consts.get("SERVICE_ACCOUNTS") != {name for _bp, name in SERVICE_ACCOUNTS}:
        out.append(f"SERVICE_ACCOUNTS {sorted(consts.get('SERVICE_ACCOUNTS', ()))} is not the blueprints' service accounts")
    if consts.get("INITIAL_OK") != set(initial) or consts.get("USER_OBJECT_OK") != set(initial):
        out.append("INITIAL_OK or USER_OBJECT_OK is not the initial permissions")
    if consts.get("GROUP_OBJECT_OK") != {p.split(".")[1] for p in member_perms}:
        out.append("GROUP_OBJECT_OK is not the member permissions of customer-groups.yaml")
    if not set(declared_groups) <= consts.get("DECLARED", set()):
        out.append(f"DECLARED misses {sorted(set(declared_groups) - consts.get('DECLARED', set()))}")
    if consts.get("ROLE") != "customer-admin" or not {"mainbus-vpn-users", "mainbus-admins", "mainbus-viewers",
                                                       "customer-admins", "authentik Read-only",
                                                       "authentik Agent-Users"} <= consts.get("PRIVILEGED", set()):
        out.append("ROLE is not customer-admin, or PRIVILEGED lacks a group the claim keeps to the operator or one "
                   "of authentik's own that holds a role (authentik Read-only, authentik Agent-Users)")
    if not {"mainbus-admins", "mainbus-viewers", "authentik Admins", "authentik Read-only",
            "authentik Agent-Users"} <= consts.get("OPERATOR_GROUPS", set()) \
            or "customer-admins" in consts.get("OPERATOR_GROUPS", set()) \
            or consts.get("CUSTOMER_FACING") != {"mainbus-vpn-users"} or consts.get("CUSTOMER_ROLE") != "customer-admin":
        out.append("OPERATOR_GROUPS, CUSTOMER_FACING or CUSTOMER_ROLE is not what the invariant alert and the claim say")
    return out


_rights_args = (_cg_role_perms, CUSTOMER_INITIAL_ALLOWED, CG_PERMS,
                {e["identifiers"]["name"] for doc in blueprints.values() for e in doc["entries"]
                 if e["model"] == "authentik_core.group"})
check(rights_pin_problems(_rights_consts, *_rights_args) == [],
      f"no group creation: scripts/authentik_customer_rights.py holds the lists of the blueprints "
      f"({rights_pin_problems(_rights_consts, *_rights_args)})")
for _what, _mut in (
        ("a role list with add_group", lambda c, a: (c, (a[0] | {"authentik_core.add_group"},) + a[1:])),
        ("a global list that holds add_group", lambda c, a: ({**c, "GLOBAL_OK": c["GLOBAL_OK"] | {"auth.add_group"}}, a)),
        ("a service account the blueprints do not declare", lambda c, a: (
            {**c, "SERVICE_ACCOUNTS": c["SERVICE_ACCOUNTS"] | {"customer-admins"}}, a)),
        ("a tolerated list that holds add_group", lambda c, a: (
            {**c, "GLOBAL_TOLERATED": c["GLOBAL_TOLERATED"] | {"auth.add_group"}}, a)),
        ("a global list that requires auth.view_group (a fresh 2026.11 role lacks it)", lambda c, a: (
            {**c, "GLOBAL_OK": c["GLOBAL_OK"] | {"auth.view_group"}}, a)),
        ("initial permissions with change_group", lambda c, a: (c, (a[0], a[1] | {"change_group"}) + a[2:])),
        ("a group declared in Git the check does not know", lambda c, a: (c, a[:3] + (a[3] | {"customer-new"},))),
        ("another role", lambda c, a: ({**c, "ROLE": "x"}, a)),
        ("a PRIVILEGED list without customer-admins", lambda c, a: (
            {**c, "PRIVILEGED": c["PRIVILEGED"] - {"customer-admins"}}, a)),
        ("a PRIVILEGED list without authentik Read-only (the role that reads every event)", lambda c, a: (
            {**c, "PRIVILEGED": c["PRIVILEGED"] - {"authentik Read-only"}}, a)),
        ("a PRIVILEGED list without authentik Agent-Users", lambda c, a: (
            {**c, "PRIVILEGED": c["PRIVILEGED"] - {"authentik Agent-Users"}}, a)),
        ("operator groups without authentik Read-only", lambda c, a: (
            {**c, "OPERATOR_GROUPS": c["OPERATOR_GROUPS"] - {"authentik Read-only"}}, a)),
        ("customer-admins among the operator groups", lambda c, a: (
            {**c, "OPERATOR_GROUPS": c["OPERATOR_GROUPS"] | {"customer-admins"}}, a)),
        ("customer-facing groups that name another group", lambda c, a: (
            {**c, "CUSTOMER_FACING": c["CUSTOMER_FACING"] | {"mainbus-admins"}}, a))):
    _c, _a = _mut(dict(_rights_consts), _rights_args)
    check(rights_pin_problems(_c, *_a) != [], f"no group creation: the pin of the live check's lists refuses {_what}")
_smoke_text = (ROOT / "scripts/smoke.sh").read_text()
_smoke_block = re.search(r"^# >>> authentik customer rights >>>\n(.*?)^# <<< authentik customer rights <<<\n",
                         _smoke_text, re.S | re.M)
check(_smoke_block is not None
      and all(s in _smoke_block.group(1) for s in (
          "MODE = 'check'", "scripts/authentik_customer_rights.py", "exec -i deploy/authentik-worker -- ak shell",
          '"RIGHTS FAIL "*) fail', "RIGHTS done check", "could not be read"))
      and "kubectl" not in _smoke_block.group(1) and " apply" not in _smoke_block.group(1)
      and "revoke" not in _smoke_block.group(1),
      "no group creation: mainbus smoke reads the live role and groups with the check mode of "
      "scripts/authentik_customer_rights.py in authentik's worker, fails on every RIGHTS FAIL line and on an answer it "
      "cannot read, and never runs the revoke mode")
_rights_src = RIGHTS.read_text()
check(all(s in _rights_src for s in (
    "def customer_side_problems", "u.all_roles()", "u.all_groups()", "def operator_names", "def risky_ancestors",
    "a.roles.exists()", "a.is_superuser", "User.objects.exclude(username__in=operators)",
    'own = {u.username} if u.username in SERVICE_ACCOUNTS and u.type == "service_account" else set()',
    "def impostors", 'content_type__model="user"', "impostors(role, operators)")),
      "no group creation: the check reads every person who is not the operator (roles other than customer-admin, groups "
      "of the operator layer, superuser) and the ancestors of an undeclared group for privileged groups, superusers and roles")


# The impostor: a user a customer admin made, appointed customer admin, renames itself to an
# operator name that has no account yet and is then judged as the operator. The check fails on any user with an
# operator's name that the role customer-admin holds an object permission on (only the initial permissions give a role
# a right on one user). The function is run here against fakes of the two models it reads.
class _FakeQS(list):
    def values_list(self, field, flat=False):
        return [getattr(x, field) for x in self]


class _FakeRows:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, **kw):
        assert kw.get("content_type__model") == "user", kw
        return _FakeQS(r for r in self.rows if r.role == kw["role"])


class _FakeUsers:
    def __init__(self, users):
        self.users = users

    def filter(self, **kw):
        assert set(kw) == {"username__in"}, kw
        return [u for u in self.users if u.username in kw["username__in"]]


def _impostor_names(users, rows, operators, role="customer-admin"):
    _fn = next(n for n in ast.parse(RIGHTS.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == "impostors")
    _ns = {
        "RoleObjectPermission": type("ROP", (), {"objects": _FakeRows(rows)}),
        "User": type("U", (), {"objects": _FakeUsers(users)}),
    }
    exec(compile(ast.Module([_fn], []), "authentik_customer_rights.py", "exec"), _ns)  # noqa: S102 (ours)
    return _ns["impostors"](role, operators)


_ns_user = lambda pk, name: type("U", (), {"pk": pk, "username": name})()  # noqa: E731
_ns_row = lambda role, pk: type("R", (), {"role": role, "object_pk": str(pk)})()  # noqa: E731
_imp_users = [_ns_user(1, "akadmin"), _ns_user(2, "op1"), _ns_user(3, "anna"), _ns_user(4, "op2")]
check(_impostor_names(_imp_users, [_ns_row("customer-admin", 2)], {"op1", "op2", "akadmin"}) == ["op1"]
      and _impostor_names(_imp_users, [_ns_row("customer-admin", 3)], {"op1", "op2", "akadmin"}) == []
      and _impostor_names(_imp_users, [_ns_row("another-role", 2)], {"op1", "op2", "akadmin"}) == []
      and _impostor_names(_imp_users, [], {"op1", "op2", "akadmin"}) == []
      and _impostor_names(_imp_users, [_ns_row("customer-admin", 2), _ns_row("customer-admin", 4)],
                          {"op1", "op2"}) == ["op1", "op2"],
      "no group creation: the check names a user with an operator's name that the role customer-admin holds a right on "
      "(a customer admin made it), and no operator the role holds nothing on, nor a customer's person, nor a right of "
      "another role")
check("def revoke" in _rights_src and 'MODE = globals().get("MODE", "check")' in _rights_src
      and 'say("FAIL"' in _rights_src
      and not re.search(r"\.(delete|save|create|clear|remove_perms|assign_perms|update)\(",
                        _rights_src.split("def revoke", 1)[0].split("\nfrom ", 1)[-1])
      and not re.search(r"(Group|User)\.objects\.[a-z_]+\(.*\)\.(delete|update)\(", _rights_src),
      "no group creation: the script's check and show modes only read, and no mode deletes or changes a group, a "
      "member or a user (revoke removes permissions of the role only)")
check(not [f for f in ("tests/customer_layer/authentik_groups_live.py", "tests/customer_layer/authentik_groups_live.expected",
                       "scripts/authentik_customer_rights.py", "platform/authentik/blueprints/customer-admins.yaml",
                       "platform/authentik/blueprints/authentik-alerts.yaml", "tests/alerts/test_authentik_events.py",
                       "platform/customer-namespaces/README.md", "platform/authentik/README.md",
                       "tests/README.md", "platform/customer-namespaces/policy/bindings.yaml",
                       "platform/monitoring-logs/README.md", "scripts/smoke.sh", "tests/suites.toml")
           if re.search("[\u2013\u2014]", (ROOT / f).read_text())],
      "no group creation: no en or em dashes in the files of this change")
_ng_ak_readme = (ROOT / "platform/authentik/README.md").read_text()
check("### Customer admins create no groups" in _ng_ak_readme and "scripts/authentik_customer_rights.py revoke" in _ng_ak_readme
      and "authentik_customer_rights.py" in _ng_ak_readme and "state: absent" in _ng_ak_readme
      and "<-- REPAIR" in _ng_ak_readme and "authentik_groups_live.py" in _ng_ak_readme,
      "no group creation: authentik's README documents the hole, the ways closed, the candidates for removing the "
      "permission by Git, the listing and the repair of old groups and the proof")
# The customer manual says who creates a group, and the alerts page that the alert fires on any
# group a non-operator creates or changes, with the accepted gap: the documentation repository's
# check.
_ng_cn = (ROOT / "platform/customer-namespaces/README.md").read_text()
check("The operator creates the group" in _ng_cn and "recipe" in _ng_cn and "customer-<x>" in _ng_cn,
      "no group creation: the namespaces README has the contractor recipe with the operator creating the group")
check('return event.action != "model_deleted"' in _invariant_policy,
      "no group creation: the invariant policy fires on the creation or change of a user that no longer exists (a puppet "
      "deleted before the worker reads the event) and stays quiet on a deletion")
check("added and removed again" in _ng_ak_readme,
      "no group creation: the README names the accepted gap (a membership added and removed again with the user "
      "kept, inside the worker's seconds)")
_ng_flat = {"README": " ".join(_ng_ak_readme.split())}
check(all("shorter than the worker's latency" in t and "up to 20 s measured under load" in t
          for t in _ng_flat.values()),
      "no group creation: the README says the gap is any window shorter than the worker's latency at that moment, "
      "and that the latency reaches 20 s under load (it is not '1 to 3 s')")
check(not re.search(r"about half a second|about 2 seconds|(inside|within) the worker's 1 to 3 seconds",
                    " ".join(_ng_flat.values()) + " ".join((ROOT / "platform/authentik/blueprints/authentik-alerts.yaml")
                                                           .read_text().replace("#", " ").split())
                    + " ".join((ROOT / "tests/alerts/test_authentik_events.py").read_text().replace("#", " ").split())),
      "no group creation: no README, comment or test says the gap is 'about half a second', 'about 2 seconds' or "
      "'inside the worker's 1 to 3 seconds'")
check('.exclude(name__startswith="ak-managed-role--")' in _invariant_policy.replace("\n", "").replace(" ", ""),
      "no group creation: the invariant policy leaves authentik's managed roles (ak-managed-role--) out, as the check does")
check(not re.search(r"not left silent|within moments", _ng_ak_readme),
      "no group creation: the README does not say the user side is 'not left silent' or read 'within moments'")
check("every name in `operator.usernames` must exist" in " ".join(_ng_ak_readme.replace("**", "").split()),
      "no group creation: operator.usernames: every listed name must exist in authentik before the first customer admin "
      "is appointed (authentik's README; the environments page too), which the impostor's rename needs to be "
      "impossible")
# <<< no group creation: authentik <<<

# --- Downstream mappings ----------------------------------------------------
if LV:
    gf_role = oauth.get("role_attribute_path", "")
    check(gf_role == "contains(groups[*], 'mainbus-admins') && 'Admin' || contains(groups[*], 'customer-admins') && 'Viewer'"
          " || contains(groups[*], 'customer-developers') && 'Viewer' || contains(groups[*], 'customer-viewers') && 'Viewer'"
          and oauth.get("role_attribute_strict") is True and "customer-admins" in authentik_groups,
          "customer layer: Grafana makes mainbus-admins Admin and customer-admins, customer-developers and customer-viewers"
          " Viewer (ADR-0036), and refuses anyone else")
    check(fj_src[0].get("adminGroup") == "mainbus-admins" and "customer" not in str(fj_src[0].get("groupTeamMap", "")),
          "customer layer: Forgejo's site admin stays mainbus-admins; no customer group is mapped to an operator team")
    check(isinstance(sup_map, dict) and (sup_map.get("mainbus-admins") or {}).get("mainbus-operator") == ["Owners"],
          "customer layer: authentik's mainbus-admins are the Owners of the operator's organisation mainbus-operator")

# --- Customer namespaces: the policies --------------------------------------
CN = ROOT / "platform/customer-namespaces"
CO = ROOT / "platform/forgejo/customer-objects"
CUSTOMER_SA = ("flux-system", "customer-objects")
CUSTOMER_USER = f"system:serviceaccount:{CUSTOMER_SA[0]}:{CUSTOMER_SA[1]}"
CUSTOMER_LABEL = "mainbus.hardstaq.com/layer"
# policy/flux.yaml: one policy per Flux kind a customer admin may create
# that applies, or refers to, anything; what each must refuse (the text of its
# expressions, whitespace folded).
CUSTOMER_FLUX_RULES = {
    "mainbus-customer-flux-kustomizations": ("kustomize.toolkit.fluxcd.io", "kustomizations"),
    "mainbus-customer-flux-helmreleases": ("helm.toolkit.fluxcd.io", "helmreleases"),
    "mainbus-customer-flux-resourcesets": ("fluxcd.controlplane.io", "resourcesets"),
    "mainbus-customer-flux-input-providers": ("fluxcd.controlplane.io", "resourcesetinputproviders"),
    "mainbus-customer-flux-alerts": ("notification.toolkit.fluxcd.io", "alerts"),
    "mainbus-customer-flux-receivers": ("notification.toolkit.fluxcd.io", "receivers"),
}
_SA_EXPR = "has(object.spec.serviceAccountName) && object.spec.serviceAccountName != ''"
_KC_EXPR = "!has(object.spec.kubeConfig)"


def _local(path, item=None, required=False):
    """A reference (or every item of a list of them) in the object's own
    namespace: as written in policy/flux.yaml."""
    if item:
        cond = (f"has({item}.namespace) && {item}.namespace == request.namespace" if required else
                f"!has({item}.namespace) || {item}.namespace == '' || {item}.namespace == request.namespace")
        return f"!has(object.spec.{path}) || object.spec.{path}.all({item}, {cond})"
    return (f"!has(object.spec.{path}.namespace) || object.spec.{path}.namespace == '' "
            f"|| object.spec.{path}.namespace == request.namespace")


CUSTOMER_FLUX_EXPRS = {
    "mainbus-customer-flux-kustomizations": [_SA_EXPR, _local("sourceRef"), _local("dependsOn", "d"), _KC_EXPR],
    "mainbus-customer-flux-helmreleases": [
        _SA_EXPR, "!has(object.spec.chart) || " + _local("chart.spec.sourceRef"),
        "!has(object.spec.chartRef) || " + _local("chartRef"),
        _local("dependsOn", "d"), _KC_EXPR],
    "mainbus-customer-flux-resourcesets": [_SA_EXPR, _local("dependsOn", "d", required=True)],
    "mainbus-customer-flux-input-providers": [_local("selectors", "s")],
    "mainbus-customer-flux-alerts": [_local("eventSources", "s")],
    "mainbus-customer-flux-receivers": [_local("resources", "r")],
}
CUSTOMER_FLUX_WHAT = {
    "mainbus-customer-flux-kustomizations": ("a serviceAccountName", "the source and dependencies in its namespace",
                                             "no kubeConfig"),
    "mainbus-customer-flux-helmreleases": ("a serviceAccountName", "the chart's source, chartRef and dependencies "
                                           "in its namespace", "no kubeConfig"),
    "mainbus-customer-flux-resourcesets": ("a serviceAccountName", "every dependency named in its namespace"),
    "mainbus-customer-flux-input-providers": ("ExternalArtifact selectors in its namespace",),
    "mainbus-customer-flux-alerts": ("event sources in its namespace",),
    "mainbus-customer-flux-receivers": ("resources in its namespace",),
}


def cn_docs(sub):
    k = yaml.safe_load((CN / sub / "kustomization.yaml").read_text()) if (CN / sub / "kustomization.yaml").exists() else {}
    return [d for r in k.get("resources", []) for d in yaml.safe_load_all(resolve((CN / sub / r).read_text())) if d]


def by_kind(docs, kind):
    return {d["metadata"]["name"]: d for d in docs if d.get("kind") == kind}


if LV:
    pol_docs = cn_docs("policy")
    vaps, vapbs = by_kind(pol_docs, "ValidatingAdmissionPolicy"), by_kind(pol_docs, "ValidatingAdmissionPolicyBinding")
    check(set(vaps) == {"mainbus-customer-namespace", "mainbus-customer-quota", "mainbus-customer-limits",
                        "mainbus-customer-requires-quota", "mainbus-customer-requires-limits",
                        "mainbus-customer-ingress", "mainbus-customer-certificates",
                        "mainbus-customer-certificate-requests", "mainbus-customer-objects",
                        "mainbus-customer-objects-bindings", "mainbus-customer-priority",
                        "mainbus-customer-dashboards", "mainbus-customer-services",
                        "mainbus-customer-binding-subjects",
                        # Customer databases and snapshots (ADR-0045).
                        "mainbus-customer-databases", "mainbus-customer-object-stores",
                        "mainbus-customer-volume-snapshots", "mainbus-customer-volume-sources"}
          | set(CUSTOMER_FLUX_RULES),
          f"customer namespaces: the twenty-four policies exist ({sorted(vaps)})")
    check(all(v["apiVersion"] == "admissionregistration.k8s.io/v1" and v["spec"].get("failurePolicy") == "Fail"
              for v in vaps.values())
          and {b["spec"]["policyName"] for b in vapbs.values()} == set(vaps) and len(vapbs) == len(vaps)
          and all(b["spec"].get("validationActions") == ["Deny"] for b in vapbs.values()),
          "customer namespaces: every policy is v1, fails closed, and has one binding that denies")
    # Customer namespaces are selected by their label; the namespace policy and
    # the identity's policy match by name or user instead (a namespaceSelector on
    # a Namespace object would read the namespace's own labels).
    for n, b in sorted(vapbs.items()):
        sel = (b["spec"].get("matchResources") or {}).get("namespaceSelector")
        want = (None if n in ("mainbus-customer-namespace", "mainbus-customer-objects", "mainbus-customer-objects-bindings")
                else {"matchLabels": {CUSTOMER_LABEL: "customer"}})
        check(sel == want, f"customer namespaces: binding {n} selects {want or 'no namespaces by label'}")


def cel(v):
    """Every CEL expression of a policy, as one text."""
    s = v["spec"]
    return "\n".join([c["expression"] for c in s.get("matchConditions", [])]
                     + [x["expression"] for x in s.get("variables", [])]
                     + [x["expression"] for x in s.get("validations", [])])


if LV:
    ns_cel = cel(vaps.get("mainbus-customer-namespace", {"spec": {}}))
    ns_match = " ".join(c["expression"] for c in vaps.get("mainbus-customer-namespace", {"spec": {}})["spec"].get(
        "matchConditions", []))
    check("object.metadata.name.startsWith('c-')" in ns_match and f"'{CUSTOMER_LABEL}' in object.metadata.labels" in ns_match
          and f"request.userInfo.username == '{CUSTOMER_USER}'" in ns_match
          and vaps["mainbus-customer-namespace"]["spec"]["matchConstraints"]["resourceRules"][0]["operations"]
          == ["CREATE", "UPDATE"],
          "customer namespaces: the namespace policy judges c-* names, the customer label and the identity's writes, "
          "on create and update only (never platform namespaces or Flux's own applies)")
    # The reserved names: every platform namespace without its prefix, the
    # upstream and Kubernetes ones, and every platform hostname.
    _reserved = set(re.findall(r"'([a-z0-9-]+)'", ns_cel.split("substring(2) in [", 1)[-1].split("]", 1)[0]))
_want_reserved = ({n.removeprefix("mainbus-") for n in ns_defined} | UPSTREAM_NAMESPACES | BUILTIN_NAMESPACES
                  | {"kube-node-lease", "longhorn-system", "cnpg-system", "cert-manager"}
                  | {v.replace(".", "-") for v in HOSTNAMES.values()} | {"api"})
if LV:
    check(_want_reserved <= _reserved, f"customer namespaces: the reserved names cover every platform namespace and "
                                       f"hostname {sorted(_want_reserved - _reserved) or ''}")
    check("^c-[a-z0-9]([-a-z0-9]{0,38}[a-z0-9])?$" in ns_cel and "substring(2).startsWith('mainbus')" in ns_cel
          and f"labels['{CUSTOMER_LABEL}'] == 'customer'" in ns_cel
          and "labels['pod-security.kubernetes.io/enforce'] == 'baseline'" in ns_cel
          and "labels['pod-security.kubernetes.io/warn'] == 'restricted'" in ns_cel
          and "annotations['kustomize.toolkit.fluxcd.io/prune'] == 'disabled'" in ns_cel,
          "customer namespaces: c-<name>, no mainbus prefix, the customer label, Pod Security baseline enforced and "
          "restricted warned, never pruned")
    # The platform hostnames a customer Ingress may not use, with api.<domain>.
    ing_vars = {x["name"]: x["expression"] for x in vaps.get("mainbus-customer-ingress", {"spec": {}})["spec"].get(
        "variables", [])}
    _dom = FLUX_VARS[RENDERED_ENV]["mainbus_domain"]
    check(set(re.findall(r"'([^']+)'", ing_vars.get("platform", "")))
          == {f"{v}.{_dom}" for v in HOSTNAMES.values()} | {f"api.{_dom}", f"ssh.git.{_dom}"},
          "customer namespaces: customer Ingresses may not use any platform hostname, api.<domain> or ssh.git.<domain>")
    # Customer certificates (certificates.yaml): the same reserved hosts, and
    # only mainbus-ca among ClusterIssuers, for names under the domain.
    cert_pol = vaps.get("mainbus-customer-certificates", {"spec": {}})
    cert_vars = {x["name"]: x["expression"] for x in cert_pol["spec"].get("variables", [])}
    check(set(re.findall(r"'([^']+)'", cert_vars.get("platform", "")))
          == {f"{v}.{_dom}" for v in HOSTNAMES.values()} | {f"api.{_dom}", f"ssh.git.{_dom}"},
          "customer namespaces: customer certificates may not name any platform hostname, api.<domain> or ssh.git.<domain>")
    cert_cel = cel(cert_pol)
    check(cert_pol["spec"].get("matchConstraints", {}).get("resourceRules")
          == [{"apiGroups": ["cert-manager.io"], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"],
               "resources": ["certificates"]}]
          and cert_vars.get("domain") == f"'{_dom}'"
          and "object.spec.issuerRef.name == 'mainbus-ca'" in cert_cel
          and "n == variables.domain || n.endsWith('.' + variables.domain)" in cert_cel
          and "n.lowerAscii()" in cert_cel and "!object.spec.isCA" in cert_cel
          and all(f"has(object.spec.{f})" in cert_cel
                  for f in ("ipAddresses", "uris", "emailAddresses", "otherNames", "literalSubject", "nameConstraints"))
          and "'cert sign'" not in cert_cel and "'any'" not in cert_cel,
          "customer namespaces: customer Certificates name their own Issuer or mainbus-ca, and mainbus-ca signs only "
          "TLS certificates for DNS names under the domain, no CA")
    # No customer Certificate names a platform host, whatever its issuer: Traefik
    # picks a certificate by the names in it, from every Ingress's Secret
    # (pkg/tls/certificate_store.go, GetBestCertificate), so one from the
    # customer's own Issuer would be served for authentik's name and break it.
    _cert_platform = [x for x in cert_pol["spec"].get("validations", []) if "platform hostname" in x.get("message", "")]
    check(len(_cert_platform) == 1 and "variables.kind" not in _cert_platform[0]["expression"]
          and "variables.platform.exists" in _cert_platform[0]["expression"],
          "customer namespaces: no customer Certificate names a platform hostname, from mainbus-ca or its own Issuer")
    # CertificateRequests: only cert-manager's controller asks a ClusterIssuer.
    # Its user name follows from the HelmRelease cert-manager/cert-manager with
    # the chart's default ServiceAccount.
    cr_pol = vaps.get("mainbus-customer-certificate-requests", {"spec": {}})
_cm_hr = [d for d in yaml.safe_load_all((ROOT / "platform/cert-manager/helmrelease.yaml").read_text())
          if d and d.get("kind") == "HelmRelease"]
if LV:
    check(len(_cm_hr) == 1 and _cm_hr[0]["metadata"] == {"name": "cert-manager", "namespace": "cert-manager"}
          and not {"releaseName", "targetNamespace"} & set(_cm_hr[0]["spec"])
          and not {"fullnameOverride", "nameOverride", "serviceAccount"} & set(_cm_hr[0]["spec"].get("values") or {})
          and [c["expression"] for c in cr_pol["spec"].get("matchConditions", [])]
          == ["request.userInfo.username != 'system:serviceaccount:cert-manager:cert-manager'"]
          and "object.spec.issuerRef.kind in ['', 'Issuer']" in cel(cr_pol),
          "customer namespaces: only cert-manager's controller (cert-manager/cert-manager) creates CertificateRequests "
          "for a ClusterIssuer in customer namespaces")
    ing_cel = cel(vaps.get("mainbus-customer-ingress", {"spec": {}}))
    check("in ['websecure', 'vpn', 'websecure,vpn', 'vpn,websecure']" in ing_cel
          and "!has(object.spec.defaultBackend)" in ing_cel and "object.spec.rules.all(r, has(r.host))" in ing_cel
          and set(re.findall(r"'([a-z]+)'", "websecure,vpn")) <= set(EXPOSURE_ENTRYPOINTS.values()) | {"websecure", "vpn"},
          "customer namespaces: customer Ingresses use websecure, vpn or both, name a host on every rule, no default "
          "backend")
    check(ing_vars.get("internal") == f"'int.{_dom}'"
          and "variables.entrypoints == 'vpn'" in ing_cel
          and "r.host == variables.internal || r.host.endsWith('.' + variables.internal)" in ing_cel,
          "customer namespaces: a customer Ingress for a name under int.<domain> is on exactly the vpn entrypoint")
    q_cel = cel(vaps.get("mainbus-customer-quota", {"spec": {}}))
    check(all(f"quantity('${{customer_max_quota_{k}}}')" in open(CN / "policy/quota.yaml").read() for k in
              ("cpu", "memory", "storage"))
          and "object.metadata.name == 'customer-quota'" in q_cel
          and "'services.loadbalancers', 'services.nodeports'" in q_cel
          and "!has(object.spec.scopes) && !has(object.spec.scopeSelector)" in q_cel,
          "customer namespaces: one unscoped quota customer-quota, CPU, memory and storage at most the plan's ceiling, "
          "no LoadBalancer or NodePort Service")
    # No customer Service sets externalIPs (policy/service.yaml): kube-proxy
    # would DNAT a platform address to it on every node (CVE-2020-8554). A
    # policy on customer namespaces, not the cluster-wide DenyServiceExternalIPs
    # plugin, so a platform Service may still set them: wg-portal's on hcloud
    # alone (platform/wg-portal/hcloud, ADR-0038; checked as Flux builds it with
    # the hcloud sample below).
    svc_pol = vaps.get("mainbus-customer-services", {"spec": {}})
    check(svc_pol["spec"].get("matchConstraints", {}).get("resourceRules")
          == [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"], "resources": ["services"]}]
          and [v["expression"] for v in svc_pol["spec"].get("validations", [])]
          == ["!has(object.spec.externalIPs) || size(object.spec.externalIPs) == 0",
              "!has(object.spec.type) || object.spec.type in ['ClusterIP', 'ExternalName']"]
          and not svc_pol["spec"].get("matchConditions"),
          "customer namespaces: a customer Service with spec.externalIPs, or of type LoadBalancer or NodePort "
          "(whether or not the quota exists), is refused, on create and update")
if LV:
    # Flux in customer namespaces (policy/flux.yaml, ADR-0024 "Flux in customer
    # namespaces"): Flux's and the operator's roles aggregate into admin, and
    # the FluxInstance has no multitenant lockdown, so these policies are what
    # keeps a customer Kustomization, HelmRelease or ResourceSet from applying
    # as cluster-admin or reading another namespace. Each kind: its rule, any
    # API version, create and update, whoever writes it (no matchConditions).
    for pol, (group, res) in sorted(CUSTOMER_FLUX_RULES.items()):
        fp = vaps.get(pol, {"spec": {}})
        exprs = [v["expression"] for v in fp["spec"].get("validations", [])]
        text = " ".join(" ".join(exprs).split())
        check(fp["spec"].get("matchConstraints", {}).get("resourceRules")
              == [{"apiGroups": [group], "apiVersions": ["*"], "operations": ["CREATE", "UPDATE"],
                   "resources": [res]}]
              and not fp["spec"].get("matchConditions"),
              f"customer namespaces: {pol} judges every {res} written in a customer namespace, any version, "
              "whoever writes it")
        want = CUSTOMER_FLUX_EXPRS[pol]
        check(all(w in text for w in want) and len(exprs) == len(want),
              f"customer namespaces: {pol}: " + ", ".join(CUSTOMER_FLUX_WHAT[pol])
              + f" {[w for w in want if w not in text] or ''}")
    # Every Flux kind admin gets is judged, or cannot be misused: the sources
    # (GitRepository, OCIRepository, HelmRepository, Bucket, HelmChart,
    # ExternalArtifact) apply nothing and refer only to their own namespace,
    # a Provider sends to an address, not to an object. The installed
    # components decide which kinds exist: image automation (ImagePolicy,
    # ImageUpdateAutomation, cross-namespace references of their own) and
    # source-watcher (ArtifactGenerator) need policies here before they are
    # added.
    _fi = yaml.safe_load(re.sub(r"\{\{[^}]*\}\}", "x",
                                (ROOT / "ansible/roles/flux/templates/flux-instance.yaml.j2").read_text()))
    check(_fi["spec"]["components"] == ["source-controller", "kustomize-controller", "helm-controller",
                                        "notification-controller"]
          and not (_fi["spec"].get("cluster") or {}).get("multitenant"),
          "customer namespaces: the FluxInstance runs source, kustomize, helm and notification controllers only "
          "(another component's kinds need a policy in policy/flux.yaml first), without cluster.multitenant "
          "(the platform's objects name no account; ADR-0024)")
# platform/ and clusters/ (what Flux applies) and ansible/ (the manifests
# and HelmChartConfigs RKE2 applies from its templates): the field, or a
# JSON patch's path to it.
EXTERNAL_IPS_ALLOWED = {"platform/wg-portal/hcloud/kustomization.yaml"}
_ext = sorted(str(shown(f)) for d in ("platform", "clusters", "ansible") for f in tree(d).rglob("*")
              if f.suffix in (".yaml", ".yml", ".j2") and f.is_file()
              and re.search(r"^\s*[\"']?externalIPs[\"']?:|/externalIPs\b", f.read_text(), re.M))
check(_ext == sorted(EXTERNAL_IPS_ALLOWED), "no platform manifest sets a Service's externalIPs but wg-portal's hcloud "
      "Component (the customer policy is scoped to customer namespaces; a platform one is a decision of its own)"
      + (f" {_ext}" if _ext != sorted(EXTERNAL_IPS_ALLOWED) else ""))
if LV:
    for pol, param, kind in (("mainbus-customer-requires-quota", "customer-quota", "ResourceQuota"),
                             ("mainbus-customer-requires-limits", "customer-limits", "LimitRange")):
        b = vapbs.get(pol, {}).get("spec", {})
        check(vaps.get(pol, {}).get("spec", {}).get("paramKind") == {"apiVersion": "v1", "kind": kind}
              and b.get("paramRef") == {"name": param, "parameterNotFoundAction": "Deny"},
              f"customer namespaces: {pol}: nothing runs before the namespace's {kind} {param} exists (Deny when missing)")
    check("object.metadata.name == 'customer-limits'" in cel(vaps.get("mainbus-customer-limits", {"spec": {}})),
          "customer namespaces: one LimitRange customer-limits with container defaults")
    # The identity: four kinds, never deleting a namespace, binding only admin,
    # and only into customer namespaces, to oidc:customer-* groups.
    sa = by_kind(pol_docs, "ServiceAccount").get(CUSTOMER_SA[1], {})
    cr = by_kind(pol_docs, "ClusterRole").get("mainbus-customer-objects", {})
    crb = by_kind(pol_docs, "ClusterRoleBinding").get("mainbus-customer-objects", {})
    rules = {(g, r, ",".join(sorted(x.get("resourceNames", [])))): set(x["verbs"])
             for x in cr.get("rules", []) for g in x["apiGroups"] for r in x["resources"]}
    check(sa.get("metadata", {}).get("namespace") == CUSTOMER_SA[0]
          and crb.get("subjects") == [{"kind": "ServiceAccount", "name": CUSTOMER_SA[1], "namespace": CUSTOMER_SA[0]}]
          and crb.get("roleRef", {}).get("name") == "mainbus-customer-objects"
          and set(rules) == {("", "namespaces", ""), ("", "resourcequotas", ""), ("", "limitranges", ""),
                             ("rbac.authorization.k8s.io", "rolebindings", ""),
                             ("rbac.authorization.k8s.io", "clusterroles", "admin,edit,view")}
          and "delete" not in rules.get(("", "namespaces", ""), {"delete"})
          and rules.get(("rbac.authorization.k8s.io", "clusterroles", "admin,edit,view")) == {"bind"},
          "customer namespaces: the identity customer-objects may write namespaces (never delete), quotas, limit ranges "
          "and role bindings, and bind only admin, edit and view")
    obj_cel = cel(vaps.get("mainbus-customer-objects", {"spec": {}})) + cel(vaps.get("mainbus-customer-objects-bindings",
                                                                                   {"spec": {}}))
    check(f"request.userInfo.username == '{CUSTOMER_USER}'" in obj_cel
          and f"s.name.startsWith('{prefix}customer-')" in obj_cel and "object.roleRef.name == 'admin'" in obj_cel
          and "request.namespace.startsWith('c-')" in obj_cel,
          f"customer namespaces: the identity writes only into customer namespaces, binding to {prefix}customer-*")

    # --- Customer namespaces: the priority -------------------------------------
    # Platform pods win over customer pods under pressure (ADR-0024): every customer pod runs at mainbus-customer, below the
    # platform's 0, set by a MutatingAdmissionPolicy when the pod names no class
    # and required by a ValidatingAdmissionPolicy (policy/priority.yaml).
    pcs = by_kind(pol_docs, "PriorityClass")
    pc = pcs.get("mainbus-customer", {})
    check(list(pcs) == ["mainbus-customer"] and pc.get("apiVersion") == "scheduling.k8s.io/v1"
          and isinstance(pc.get("value"), int) and pc["value"] < 0 and pc.get("globalDefault") is False
          and pc.get("preemptionPolicy") == "Never",
          "customer priority: one PriorityClass mainbus-customer, below 0, not the cluster default, never preempting")
# Every other PriorityClass the platform ships is above it (KubeVirt's own).
_platform_pcs = {d["metadata"]["name"]: d.get("value") for f in sorted((ROOT / "platform").rglob("*.yaml"))
                 if "kind: PriorityClass" in f.read_text() and not f.is_relative_to(CN)
                 for d in yaml.safe_load_all(f.read_text()) if isinstance(d, dict) and d.get("kind") == "PriorityClass"}
if LV:
    check(all(isinstance(v, int) and v > pc.get("value", 0) for v in _platform_pcs.values()),
          f"customer priority: every platform PriorityClass is above mainbus-customer ({_platform_pcs})")
# The CI runners (platform/ci-runners) run customers' jobs, so
# every pod of mainbus-ci at mainbus-customer, the spawner's and the cache
# server's too; no other platform manifest.
_named = sorted(str(shown(f)) for f in (ROOT / "platform").rglob("*.yaml")
                if not f.is_relative_to(CN) and not f.is_relative_to(CI_JOB_POD.parent)
                and re.search(r"priorityClassName:\s*['\"]?mainbus-customer", f.read_text()))
check(not _named, f"customer priority: no platform manifest runs at mainbus-customer but mainbus-ci's {_named or ''}")
_ci_pods = [(str(shown(f)), d) for f in sorted(CI_JOB_POD.parent.rglob("*.yaml"))
            for d in yaml.safe_load_all(f.read_text()) if isinstance(d, dict) and d.get("kind") in WORKLOADS]
check(len(_ci_pods) == 3 and all(pod_spec(d).get("priorityClassName") == "mainbus-customer" for _, d in _ci_pods),
      f"customer priority: every pod of mainbus-ci runs at mainbus-customer (the job pod, the spawner, the cache "
      f"server) {[f for f, d in _ci_pods if pod_spec(d).get('priorityClassName') != 'mainbus-customer'] or ''}")
if LV:
    maps = by_kind(pol_docs, "MutatingAdmissionPolicy")
    mapbs = by_kind(pol_docs, "MutatingAdmissionPolicyBinding")
    _map = maps.get("mainbus-customer-priority", {})
    _mapb = mapbs.get("mainbus-customer-priority", {})
    _map_spec = _map.get("spec", {})
    # Two MutatingAdmissionPolicies: this one, and mainbus-customer-snapshot-quota (ADR-0045, checked by
    # tests/customer_data/test_policies.py).
    check(sorted(maps) == ["mainbus-customer-priority", "mainbus-customer-snapshot-quota"] == sorted(mapbs)
          and _map.get("apiVersion") == _mapb.get("apiVersion") == "admissionregistration.k8s.io/v1"
          and _map_spec.get("failurePolicy") == "Fail"
          and _map_spec.get("paramKind") == {"apiVersion": "scheduling.k8s.io/v1", "kind": "PriorityClass"}
          and _map_spec.get("matchConstraints", {}).get("resourceRules") == [
              {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["pods"]}]
          and _mapb.get("spec", {}).get("policyName") == "mainbus-customer-priority"
          and _mapb["spec"].get("paramRef") == {"name": "mainbus-customer", "parameterNotFoundAction": "Deny"}
          and _mapb["spec"].get("matchResources") == {"namespaceSelector": {"matchLabels": {CUSTOMER_LABEL: "customer"}}},
          "customer priority: a MutatingAdmissionPolicy (v1, fails closed) on pod creation in customer namespaces, "
          "its parameter the PriorityClass mainbus-customer; the only other one is the snapshot quota's (ADR-0045)")
    _mut = " ".join(m.get("applyConfiguration", {}).get("expression", "") for m in _map_spec.get("mutations", []))
    check(all(f in _mut for f in ("priorityClassName: params.metadata.name", "priority: params.value",
                                  "preemptionPolicy: params.preemptionPolicy")),
          "customer priority: the mutation sets the class, its value and its preemption policy from the PriorityClass "
          "(the Priority plugin has already run)")
    _pv = vaps.get("mainbus-customer-priority", {}).get("spec", {})
    check("object.spec.priorityClassName == 'mainbus-customer'" in " ".join(v["expression"] for v in _pv.get("validations", []))
          and _pv.get("matchConstraints", {}).get("resourceRules", [{}])[0].get("resources") == ["pods"],
          "customer priority: a customer pod naming any other PriorityClass is refused")

    # --- Customer namespaces: the network boundary ------------------------------
    # A ClusterNetworkPolicy in Calico's tier kube-admin (policy/network.yaml):
    # customer pods reach customer pods, the internet and the nodes, never a
    # platform pod or Service, except DNS, Traefik's public entrypoints and the
    # exceptions the README lists. Only Pass and Deny, so the customer's own
    # NetworkPolicies still apply after it (README, "Network boundary").
    cnps = by_kind(pol_docs, "ClusterNetworkPolicy")
    cnp = cnps.get("mainbus-customer-boundary", {})
    cnp_spec = cnp.get("spec", {})
    cnp_egress = cnp_spec.get("egress", [])
_kube_system = {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}
_tr_np = by_kind([d for d in yaml.safe_load_all((ROOT / "platform/traefik/networkpolicy.yaml").read_text()) if d],
                 "NetworkPolicy").get("mainbus-traefik-ingress", {})
_traefik_pods = (_tr_np.get("spec") or {}).get("podSelector")
if LV:
    check(list(cnps) == ["mainbus-customer-boundary"]
          and cnp.get("apiVersion") == "policy.networking.k8s.io/v1alpha2"
          and cnp_spec.get("tier") == "Admin"
          and cnp_spec.get("subject") == {"namespaces": {"matchLabels": {CUSTOMER_LABEL: "customer"}}}
          and "ingress" not in cnp_spec,
          "customer network boundary: one ClusterNetworkPolicy, tier Admin, on customer namespaces, egress only "
          "(the platform still reaches customer pods)")
    check(cnp_egress and all(r.get("action") in ("Pass", "Deny") for r in cnp_egress)
          and [r["action"] for r in cnp_egress].count("Deny") == 1
          and cnp_egress[-1] == {"name": "platform", "action": "Deny", "to": [{"namespaces": {"matchExpressions": [
              {"key": CUSTOMER_LABEL, "operator": "NotIn", "values": ["customer"]}]}}]},
          "customer network boundary: no rule accepts (the customer's own NetworkPolicies still apply); the last denies "
          "every namespace that is not a customer's")
    _cnp_rules = {r.get("name"): r for r in cnp_egress}
    check(_cnp_rules.get("cluster-dns") == {
              "name": "cluster-dns", "action": "Pass",
              "to": [{"pods": {"namespaceSelector": _kube_system, "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}}],
              "protocols": [{"udp": {"destinationPort": {"number": 53}}}, {"tcp": {"destinationPort": {"number": 53}}}]}
          and _cnp_rules.get("public-ingress") == {
              "name": "public-ingress", "action": "Pass",
              "to": [{"pods": {"namespaceSelector": _kube_system, "podSelector": _traefik_pods}}],
              "protocols": [{"destinationNamedPort": "web"}, {"destinationNamedPort": "websecure"}]}
          and _traefik_pods == {"matchLabels": {"app.kubernetes.io/name": "rke2-traefik",
                                                "app.kubernetes.io/instance": "rke2-traefik-kube-system"}},
          "customer network boundary: customer pods reach CoreDNS on 53 and Traefik's web and websecure entrypoints "
          "(the pods platform/traefik's NetworkPolicy selects)")
# The exceptions: every other Pass rule, each one named in the README's
# table. vpn-entrypoint: Traefik's vpn entrypoint, for customer applications
# calling authentik as auth.<domain>.
# customer-backup-gateway: the customer backup gateway's s3 port, for customer
# databases' archives (ADR-0045).
CUSTOMER_NETWORK_EXCEPTIONS = ["vpn-entrypoint", "customer-backup-gateway"]
if LV:
    check(_cnp_rules.get("vpn-entrypoint") == {
              "name": "vpn-entrypoint", "action": "Pass",
              "to": [{"pods": {"namespaceSelector": _kube_system, "podSelector": _traefik_pods}}],
              "protocols": [{"destinationNamedPort": "vpn"}]},
          "customer network boundary: the exception vpn-entrypoint passes Traefik's vpn port only, on the pods "
          "platform/traefik's NetworkPolicy selects")
    check(_cnp_rules.get("customer-backup-gateway") == {
              "name": "customer-backup-gateway", "action": "Pass",
              "to": [{"pods": {
                  "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mainbus-backup"}},
                  "podSelector": {"matchLabels": {"app.kubernetes.io/name": "customer-backup-gateway"}}}}],
              "protocols": [{"destinationNamedPort": "s3"}]},
          "customer network boundary: the exception customer-backup-gateway passes the customer backup gateway's "
          "s3 port only, never the platform gateway's pods (ADR-0045)")
_cn_readme = (CN / "README.md").read_text()
_exc_section = _cn_readme.split("### Exceptions", 1)[-1].split("\n#", 1)[0] if "### Exceptions" in _cn_readme else ""
_exc_rows = re.findall(r"^\| `([a-z0-9-]+)` \|", _exc_section, re.M)
if LV:
    check([r.get("name") for r in cnp_egress[2:-1]] == CUSTOMER_NETWORK_EXCEPTIONS == _exc_rows
          and ("None." in _exc_section if not CUSTOMER_NETWORK_EXCEPTIONS else True),
          f"customer network boundary: the exceptions are exactly those the README lists "
          f"({[r.get('name') for r in cnp_egress[2:-1]]}, README {_exc_rows})")
# No platform namespace carries the customer label: the boundary denies by
# its absence. (The lab's example c-example is the customer's, in CO.)
_labelled = sorted(d["metadata"]["name"] for f in (ROOT / "platform").rglob("*.yaml")
                   if not f.is_relative_to(CO) and re.search(r"^kind: Namespace$", f.read_text(), re.M)
                   for d in yaml.safe_load_all(f.read_text()) if isinstance(d, dict) and d.get("kind") == "Namespace"
                   and CUSTOMER_LABEL in ((d.get("metadata") or {}).get("labels") or {}))
check(not _labelled, f"customer network boundary: no platform namespace carries {CUSTOMER_LABEL} {_labelled or ''}")
# Calico's tiers (tiers/): what calico-node would create, and never pruned.
if LV:
    tier_docs = by_kind(cn_docs("tiers"), "Tier")
    check({n: (t.get("apiVersion"), t["spec"].get("order"), t["spec"].get("defaultAction"),
               (t["metadata"].get("annotations") or {}).get("kustomize.toolkit.fluxcd.io/prune"))
           for n, t in tier_docs.items()}
          == {"kube-admin": ("crd.projectcalico.org/v1", 1000, "Pass", "disabled"),
              "default": ("crd.projectcalico.org/v1", 1000000, "Deny", "disabled"),
              "kube-baseline": ("crd.projectcalico.org/v1", 10000000, "Pass", "disabled")},
          "customer network boundary: Calico's tiers kube-admin, default and kube-baseline with Calico's own orders "
          "and default actions, never pruned")
check(release.get("networking", {}).get("canal", {}).get("chart_name") == "rke2-canal"
      and release["networking"]["canal"].get("calico_version") == "v3.33.1",
      "customer network boundary: the release file pins the rke2-canal chart whose Calico was read (v3.33.1)")

# --- Customer namespaces: the repository and its sync -----------------------
if LV:
    sync_docs = cn_docs("sync")
    gitrepo = by_kind(sync_docs, "GitRepository").get("customer-objects", {})
    inner = by_kind(sync_docs, "Kustomization").get("customer-objects", {})
co_k = yaml.safe_load((CO / "kustomization.yaml").read_text())
co_job = next(d for d in yaml.safe_load_all((CO / "job.yaml").read_text()) if d)
co_ps = pod_spec(co_job)
co_c = co_ps["containers"][0]
co_env = {e["name"]: e.get("value") for e in co_c.get("env", [])}
co_vols = {v["name"]: v for v in co_ps.get("volumes", [])}
if LV:
    check(gitrepo.get("spec", {}).get("url")
          == f"http://forgejo-http.{fj_ns}.svc:3000/{co_env.get('ORG')}/{co_env.get('REPO')}.git"
          and co_env.get("FORGEJO_URL") == "http://forgejo-http:3000"
          and gitrepo["spec"].get("ref") == {"branch": "master"}
          and gitrepo["spec"].get("secretRef") == {"name": "customer-objects-auth"},
          "customer namespaces: Flux reads the Job's repository from Forgejo's Service, branch master, as mainbus-flux")
    # One branch for the three that name it: what Flux
    # reads, what the UI writes (customer::BRANCH) and what the bootstrap
    # creates and commits to.
    co_script = (CO / "bootstrap.sh").read_text()
    ui_forgejo = (ROOT / "rust/src/customer/forgejo.rs").read_text()
    check('pub const BRANCH: &str = "master";' in ui_forgejo
          and "branch: BRANCH.to_string()," in (ROOT / "rust/src/bin/mainbus-ui.rs").read_text()
          and '"default_branch":"master"' in co_script and '?ref=master")' in co_script
          and """'{"branch":"master",""" in co_script and '"default_branch":"main"' not in co_script,
          "customer namespaces: the UI writes master, the bootstrap creates and commits to master, as Flux reads")
    isp = inner.get("spec", {})
    check(isp.get("serviceAccountName") == CUSTOMER_SA[1] and inner["metadata"]["namespace"] == CUSTOMER_SA[0]
          and isp.get("sourceRef") == {"kind": "GitRepository", "name": "customer-objects"}
          and isp.get("path") == "./namespaces" and isp.get("prune") is True
          and "postBuild" not in isp and "decryption" not in isp and "targetNamespace" not in isp,
          "customer namespaces: the customer repository is applied as customer-objects, without substitution or "
          "decryption")
check(co_env.get("ORG") == "mainbus-operator" and co_env.get("REPO") == "customer-objects"
      and co_env.get("STAGE") == "${mainbus_stage}" and co_env.get("EXAMPLE") == "c-example"
      and co_c.get("image") == release["git"]["forgejo"]["image"]
      and co_ps.get("automountServiceAccountToken") is False
      and (co_c.get("securityContext") or {}).get("readOnlyRootFilesystem") is True
      and has_requests(co_c.get("resources"))
      and (co_job["metadata"].get("annotations") or {}).get("kustomize.toolkit.fluxcd.io/force") == "enabled"
      and co_k.get("namespace") == fj_ns,
      "customer namespaces: the Job creates mainbus-operator/customer-objects with Forgejo's image, restricted, "
      "seeding c-example only by stage")
co_secrets = sorted(v["secret"]["secretName"] for v in co_vols.values() if "secret" in v)
check(co_secrets == ["forgejo-admin", "forgejo-ci", "forgejo-flux", "forgejo-images", "forgejo-ui"],
      f"customer namespaces: the Job reads only the admin's, mainbus-ci's, mainbus-flux's, mainbus-images's and "
      f"mainbus-ui's Secrets ({co_secrets})")
_co_sh = (CO / "bootstrap.sh").read_text()
check(subprocess.run(["bash", "-n", str(CO / "bootstrap.sh")], check=False).returncode == 0
      and '"visibility":"private"' in _co_sh and '"restricted":true' in _co_sh
      and '{"permission":"read"}' in _co_sh and "DELETE \"/repos/$ORG/$REPO\"" not in _co_sh
      and not re.search(r"\$\{", _co_sh) and not re.search(r"log .*password", _co_sh),
      "customer namespaces: bootstrap.sh is valid bash, the organisation private, mainbus-flux restricted and "
      "read-only, no braced variables, no password logged")
for env, keys in sorted(declared_keys.items()):
    check({(fj_ns, "forgejo-flux", "username"), (fj_ns, "forgejo-flux", "password"),
           ("flux-system", "customer-objects-auth", "username"),
           ("flux-system", "customer-objects-auth", "password")} <= keys,
          f"{env}: the generated secrets declare mainbus-flux for Forgejo and for Flux")
# Every environment says how big a customer namespace may be.


def quantity(s):
    m = re.fullmatch(r"([0-9.]+)(m|k|M|G|T|Ki|Mi|Gi|Ti)?", str(s))
    if not m:
        return None
    f = {None: 1, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12,
         "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}[m.group(2)]
    return float(m.group(1)) * f


for _env in ENVS:
    cn = env_file(_env)["all"]["vars"]["mainbus_env"].get("customer_namespaces") or {}
    q, mq, ct = cn.get("quota") or {}, cn.get("max_quota") or {}, cn.get("container") or {}
    check(set(q) == set(mq) == {"cpu", "memory", "storage"} and set(ct) == {"cpu", "memory"}
          and all(isinstance(v, str) and quantity(v) for v in [*q.values(), *mq.values(), *ct.values()])
          and all(quantity(q[k]) <= quantity(mq[k]) for k in q),
          f"{_env}: customer_namespaces sets quota and max_quota (cpu, memory, storage) and container defaults "
          "(cpu, memory) as quantities, the quota within the ceiling")
# The lab's example obeys the policies (the same rules as their CEL, here in
# Python; policy_live.py runs the CEL itself).
if LV:
    _vals = FLUX_VARS[RENDERED_ENV]
    # By kind: access.yaml's RoleBinding (team-access.yaml's two are checked in "groups 1B: kubernetes-ui").
    _ex = {d["kind"]: d for f in sorted((CO / "example").glob("*.yaml")) if f.name != "team-access.yaml"
           for d in yaml.safe_load_all(re.sub(r"(?<!\$)\$\{(" + VARNAME + r")\}", lambda m: _vals.get(m.group(1), m.group(0)),
                                              f.read_text())) if d}
    _ns = _ex.get("Namespace", {}).get("metadata", {})
    _hard = _ex.get("ResourceQuota", {}).get("spec", {}).get("hard", {})
    _rb = _ex.get("RoleBinding", {})
    check(re.fullmatch(r"c-[a-z0-9]([-a-z0-9]{0,38}[a-z0-9])?", _ns.get("name", "")) and _ns["name"] == co_env.get("EXAMPLE")
          and _ns.get("labels") == {CUSTOMER_LABEL: "customer", "pod-security.kubernetes.io/enforce": "baseline",
                                    "pod-security.kubernetes.io/warn": "restricted"}
          and _ns.get("annotations") == {"kustomize.toolkit.fluxcd.io/prune": "disabled"}
          and _ex["ResourceQuota"]["metadata"]["name"] == "customer-quota"
          and _ex["LimitRange"]["metadata"]["name"] == "customer-limits"
          and all(d["metadata"].get("namespace") == _ns["name"] for k, d in _ex.items() if k != "Namespace")
          and set(_hard) == {"requests.cpu", "requests.memory", "limits.memory", "requests.storage",
                             "services.loadbalancers", "services.nodeports"}
          and _hard["services.loadbalancers"] == _hard["services.nodeports"] == "0"
          and all(quantity(_hard[k]) <= quantity(_vals[f"customer_max_quota_{r}"]) for k, r in
                  (("requests.cpu", "cpu"), ("requests.memory", "memory"), ("limits.memory", "memory"),
                   ("requests.storage", "storage")))
          and _rb.get("roleRef", {}).get("name") == "admin"
          and all(s["kind"] == "Group" and s["name"].startswith(f"{prefix}customer-") for s in _rb.get("subjects", [])),
          f"customer namespaces: the lab's example {_ns.get('name')} obeys the policies at the environment's defaults")
# Flux: policies first, then the repository, then the sync.
for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    _ks = {d["metadata"]["name"]: d for f in env_dir.glob("customer-*.yaml") for d in substituted(f)}
    _ks.update({d["metadata"]["name"]: d for d in substituted(env_dir / "forgejo-customer-objects.yaml")}
               if (env_dir / "forgejo-customer-objects.yaml").exists() else {})
    _dep = {n: [x["name"] for x in k["spec"].get("dependsOn", [])] for n, k in _ks.items()}
    check(_dep.get("customer-objects-sync") == ["customer-policy", "forgejo-customer-objects"]
          and _dep.get("forgejo-customer-objects") == ["forgejo", "customer-objects-secrets", "customer-policy"]
          and _ks.get("customer-policy", {}).get("spec", {}).get("wait") is True,
          f"{env_dir.name}: the customer repository is synced only after the policies and the repository's Job")
    _tiers_k = substituted(env_dir / "calico-tiers.yaml")[0] if (env_dir / "calico-tiers.yaml").exists() else {}
    check(_dep.get("customer-policy") == ["calico-tiers"]
          and _tiers_k.get("spec", {}).get("path") == "./platform/customer-namespaces/tiers"
          and _tiers_k["spec"].get("wait") is True,
          f"{env_dir.name}: the network boundary (customer-policy) is applied only after Calico's tiers exist")
_cn_files = [p for p in [*CN.rglob("*"), *CO.rglob("*"), ROOT / "platform/authentik/blueprints/claims.yaml",
                         ROOT / "platform/authentik/blueprints/customer-admins.yaml",
                         *(ROOT / "tests/customer_layer").glob("*")] if p.is_file()]
check(not [p for p in _cn_files if re.search("[\u2013\u2014]", p.read_text())],
      "customer layer: no en or em dashes in its files")
# <<< Customer layer <<<
# >>> groups 1B: kubernetes-ui >>>
# the Kubernetes and MainBus UI package: the customer repository's identity binds
# edit and view by group, no RoleBinding in a customer namespace names a broad subject, the three customer groups
# list namespaces, a namespace is born with team-access.yaml, and the repository Job backfills it.
GRP_DEV, GRP_VIEW, GRP_ADMIN = f"{prefix}customer-developers", f"{prefix}customer-viewers", f"{prefix}customer-admins"
GRP_CEL_ROLES = {
    "admin": "object.subjects.all(s, s.name != 'oidc:customer-developers' && s.name != 'oidc:customer-viewers')",
    "edit": "object.subjects.all(s, s.name == 'oidc:customer-developers')",
    "view": "object.subjects.all(s, s.name in ['oidc:customer-developers', 'oidc:customer-viewers'])",
}
if LV:
    _grp_bindings = " ".join(cel(vaps.get("mainbus-customer-objects-bindings", {"spec": {}})).split())
    check(prefix == "oidc:" and all(f"object.roleRef.name == '{r}'" in _grp_bindings and e in _grp_bindings
                                     for r, e in GRP_CEL_ROLES.items())
          and "s.kind == 'Group' && s.name.startsWith('oidc:customer-')" in _grp_bindings
          and "has(object.subjects) && size(object.subjects) > 0" in _grp_bindings
          and "object.roleRef.kind == 'ClusterRole'" in _grp_bindings,
          "groups 1B: the customer repository binds edit only to customer-developers, view only to customer-developers "
          "or customer-viewers, and admin to any other customer-* group, and only authentik groups")
    # The role is chosen by name in one conditional, so no other name is allowed by falling through.
    check(re.search(r"\(object\.roleRef\.name == 'admin' \? .* : object\.roleRef\.name == 'edit' \? .* : "
                    r"object\.roleRef\.name == 'view' && .*\)", _grp_bindings) is not None,
          "groups 1B: the bindings' role is a three-way choice that refuses every other role (cluster-admin included)")
    # The policy for broad subjects.
    _bs_v = vaps.get("mainbus-customer-binding-subjects", {"spec": {}})
    _bs_b = vapbs.get("mainbus-customer-binding-subjects", {"spec": {}})
    _bs = " ".join(cel(_bs_v).split())
    check(_bs_v["spec"].get("matchConstraints", {}).get("resourceRules") == [
              {"apiGroups": ["rbac.authorization.k8s.io"], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"],
               "resources": ["rolebindings"]}]
          and not _bs_v["spec"].get("matchConditions") and _bs_v["spec"].get("failurePolicy") == "Fail"
          and _bs_b["spec"].get("matchResources") == {"namespaceSelector": {"matchLabels": {CUSTOMER_LABEL: "customer"}}}
          and _bs_b["spec"].get("validationActions") == ["Deny"],
          "groups 1B: RoleBindings in customer namespaces are judged whoever writes them (no user condition), on create "
          "and update, never on delete")
    check("s.kind in ['Group', 'User']" in _bs and "s.name.startsWith('system:')" in _bs
          and "s.name.startsWith('oidc:mainbus-')" in _bs
          and "s.name.matches('^system:serviceaccounts:c-[a-z0-9-]+$')" in _bs and "!has(object.subjects) ||" in _bs
          and "mainbus-" in _bs and "request.userInfo" not in _bs,
          "groups 1B: no system: group or user (system:authenticated, system:unauthenticated, system:serviceaccounts, "
          "a platform namespace's service accounts) and no oidc:mainbus-* group as a subject; "
          "system:serviceaccounts:c-<name> stays")
    _bs_msg = " ".join(v["message"] for v in _bs_v["spec"]["validations"])
    check(all(w in _bs_msg for w in ("system:authenticated", "system:unauthenticated", "system:serviceaccounts",
                                     "oidc:mainbus-*", "customer-*")),
          "groups 1B: the refusal names what is refused and what to use instead")
    check("bindings.yaml" in (CN / "policy/kustomization.yaml").read_text(),
          "groups 1B: the policy file is part of the policy kustomization")

    # The namespace list for the three customer groups: get, list and watch on namespaces, and nothing more.
    _rbac = {(d["kind"], d["metadata"]["name"]): d for d in rbac_docs}
    _nl = _rbac.get(("ClusterRole", "mainbus-namespace-list"), {})
    _nlb = _rbac.get(("ClusterRoleBinding", "authentik-customer-namespace-list"), {})
    check(_nl.get("rules") == [{"apiGroups": [""], "resources": ["namespaces"], "verbs": ["get", "list", "watch"]}]
          and not _nl.get("aggregationRule") and "rules" in _nl,
          "groups 1B: the ClusterRole mainbus-namespace-list is get, list and watch on namespaces, nothing else")
    check([(s["kind"], s["name"]) for s in _nlb.get("subjects", [])] == [("Group", GRP_ADMIN), ("Group", GRP_DEV),
                                                                         ("Group", GRP_VIEW)]
          and _nlb.get("roleRef", {}).get("name") == "mainbus-namespace-list"
          and _nlb.get("roleRef", {}).get("kind") == "ClusterRole"
          and all(s.get("apiGroup") == "rbac.authorization.k8s.io" for s in _nlb.get("subjects", [])),
          "groups 1B: mainbus-namespace-list is bound to oidc:customer-admins, oidc:customer-developers and "
          "oidc:customer-viewers, and to nobody else")
    check(set(_rbac) == {("ClusterRoleBinding", "authentik-mainbus-admins"), ("ClusterRoleBinding", "authentik-mainbus-viewers"),
                         ("ClusterRole", "mainbus-namespace-list"), ("ClusterRoleBinding", "authentik-customer-namespace-list")},
          f"groups 1B: platform/cluster-access/rbac.yaml holds the operator's two bindings and the namespace list "
          f"({sorted(n for _, n in _rbac)})")

# The files a namespace is born with: the UI's (rust/src/customer) and the lab's example agree, and the repository
# Job backfills team-access.yaml from the example's file.
_ta = ROOT / "platform/forgejo/customer-objects/example/team-access.yaml"
_ta_docs = [d for d in yaml.safe_load_all(_ta.read_text()) if d]
check([(d["kind"], d["metadata"]["name"], d["metadata"]["namespace"], d["subjects"], d["roleRef"]["name"])
       for d in _ta_docs] == [
          ("RoleBinding", "customer-developers-edit", "c-example",
           [{"apiGroup": "rbac.authorization.k8s.io", "kind": "Group", "name": "oidc:customer-developers"}], "edit"),
          ("RoleBinding", "customer-viewers-view", "c-example",
           [{"apiGroup": "rbac.authorization.k8s.io", "kind": "Group", "name": "oidc:customer-viewers"}], "view")]
      and all(d["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                               "name": d["roleRef"]["name"]} for d in _ta_docs)
      and sum(ln.count("c-example") for ln in _ta.read_text().splitlines() if not ln.lstrip().startswith("#")) == 2,
      "groups 1B: the example's team-access.yaml is customer-developers-edit and customer-viewers-view, and names "
      "c-example only in the bindings' namespaces (the backfill replaces it with each namespace's name)")
_ak_co = yaml.safe_load((CO / "kustomization.yaml").read_text())
check("example/team-access.yaml" in next(g for g in _ak_co["configMapGenerator"]
                                          if g["name"] == "forgejo-customer-objects-example")["files"],
      "groups 1B: the Job's example ConfigMap carries team-access.yaml")
_co_sh2 = (CO / "bootstrap.sh").read_text()
_bf = _co_sh2.split("backfill_team_access() {")[1].split("\nbackfill_team_access\n")[0]
check(_co_sh2.count("\nbackfill_team_access\n") == 1 and '"operation":"create"' in _bf and '"operation":"update"' not in _bf
      and "present, untouched" in _bf and "$EXAMPLE_DIR/team-access.yaml" in _bf and '"$code" = 404' in _bf
      and "${" not in _bf and "DELETE" not in _bf and " PUT " not in _bf and "PATCH" not in _bf,
      "groups 1B: the repository Job's backfill creates team-access.yaml where it is missing and never updates or "
      "deletes one (create when missing, never touch again; no ${ for Flux's substitution)")
# <<< groups 1B: kubernetes-ui <<<
# >>> SMTP egress (platform/mail-relay/egress; mail-relay README, "SMTP egress") >>>
# No platform pod but the Mail Relay's reaches TCP 25, 465, 587 or 2525
# anywhere, except the relay itself on 587, and nothing else changes. The
# policy's shape (only what Calico converts: a rule it cannot convert
# becomes a deny-all for every platform pod), then its decisions, evaluated
# as Calico's tier kube-admin runs it (first matching rule; none matching:
# the tier's default Pass, so the Kubernetes NetworkPolicies decide as
# before), then the egress the platform has today kept clear of those ports.
SMTP_PORTS = [25, 465, 587, 2525]
SMTP_EGRESS_DIR = ROOT / "platform/mail-relay/egress"
_eg_k = (yaml.safe_load((SMTP_EGRESS_DIR / "kustomization.yaml").read_text()) or {}
         if (SMTP_EGRESS_DIR / "kustomization.yaml").exists() else {})
_eg_docs = [d for r in _eg_k.get("resources", []) for d in yaml.safe_load_all((SMTP_EGRESS_DIR / r).read_text()) if d]
_eg = by_kind(_eg_docs, "ClusterNetworkPolicy").get("mainbus-smtp-egress", {})
_eg_spec = _eg.get("spec") or {}
_eg_rules = _eg_spec.get("egress") or []
# The relay's pods, as its own NetworkPolicy selects them (the chart's
# selector labels).
RELAY_NS = mr_hr["metadata"]["namespace"]
RELAY_POD_LABELS = np["spec"]["podSelector"]["matchLabels"]


def label_match(sel, labels):
    """A Kubernetes label selector against a set of labels."""
    if not isinstance(sel, dict):
        return False
    if any(labels.get(k) != v for k, v in (sel.get("matchLabels") or {}).items()):
        return False
    for x in sel.get("matchExpressions") or []:
        k, op, vals = x.get("key"), x.get("operator"), x.get("values") or []
        if ((op == "In" and labels.get(k) not in vals) or (op == "NotIn" and k in labels and labels[k] in vals)
                or (op == "Exists" and k not in labels) or (op == "DoesNotExist" and k in labels)
                or op not in ("In", "NotIn", "Exists", "DoesNotExist")):
            return False
    return True


def cnp_port_match(protocols, proto, port):
    if not protocols:
        return True
    for p in protocols:
        if proto.lower() not in p:
            continue
        dp = (p[proto.lower()] or {}).get("destinationPort")
        if dp is None or dp.get("number") == port or (
                "range" in dp and dp["range"]["start"] <= port <= dp["range"]["end"]):
            return True
    return False


def cnp_peer_match(peer, dst):
    """dst: {"ip": ..., "ns": namespace labels or None, "pod": pod labels or None}."""
    if "pods" in peer:
        return (dst["pod"] is not None and label_match(peer["pods"].get("namespaceSelector"), dst["ns"])
                and label_match(peer["pods"].get("podSelector"), dst["pod"]))
    if "namespaces" in peer:
        return dst["ns"] is not None and label_match(peer["namespaces"], dst["ns"])
    if "networks" in peer:
        return any(ip_address(dst["ip"]) in ip_network(n) for n in peer["networks"])
    return False


def smtp_egress_decides(src_ns, dst, proto, port):
    """What mainbus-smtp-egress does with a packet from a pod of the namespace
    src_ns (its labels): None when it is not the policy's subject, else the
    first matching rule's (name, action), or (None, "Pass") for the tier's
    default."""
    if not label_match((_eg_spec.get("subject") or {}).get("namespaces"), src_ns):
        return None
    for r in _eg_rules:
        if cnp_port_match(r.get("protocols"), proto, port) and any(cnp_peer_match(p, dst) for p in r.get("to") or []):
            return (r.get("name"), r.get("action"))
    return (None, "Pass")


# >>> CI boundary: what it decides (platform/ci-runners/clusternetworkpolicy.yaml) >>>
# The two Admin policies of mainbus-ci, substituted for each environment, as
# Calico runs them: by priority, the first rule that matches decides (Pass
# leaves the tier for the NetworkPolicies, Deny drops), a packet no rule
# matches goes on to the next Admin policy (the SMTP block), then the
# NetworkPolicies. The destination is what Calico sees, after kube-proxy:
# a Service address arrives as the pod behind it, an address nothing claims
# as itself. Named ports as the Traefik pod's container ports name them.
def ci_port_match(protocols, proto, port, port_name=None):
    if not protocols:
        return True
    for p in protocols:
        if "destinationNamedPort" in p:
            if port_name is not None and p["destinationNamedPort"] == port_name:
                return True
            continue
        if cnp_port_match([p], proto, port):
            return True
    return False


def ci_decides(specs, src_pod, dst, proto, port, port_name=None):
    """(policy, rule, action) of the first match for a packet from a pod of
    mainbus-ci with the labels src_pod, (None, None, "Pass") for none."""
    ns = {"kubernetes.io/metadata.name": "mainbus-ci"}
    for name, spec in sorted(specs.items(), key=lambda x: x[1].get("priority", 1000)):
        subj = spec.get("subject") or {}
        inside = (label_match(subj["namespaces"], ns) if "namespaces" in subj else
                  label_match((subj.get("pods") or {}).get("namespaceSelector"), ns)
                  and label_match((subj.get("pods") or {}).get("podSelector"), src_pod))
        if not inside:
            continue
        for r in spec.get("egress") or []:
            if ci_port_match(r.get("protocols"), proto, port, port_name) and any(
                    cnp_peer_match(p, dst) for p in r.get("to") or []):
                return (name, r.get("name"), r.get("action"))
    return (None, None, "Pass")


# Each environment's, so with --env-only too (mainbus check).
code_wide(False)
_CI_JOB, _CI_SPAWNER = {"app.kubernetes.io/name": "ci-job"}, {"app.kubernetes.io/name": "runner-spawner"}
_CI_KS = {"kubernetes.io/metadata.name": "kube-system"}
_CI_TRAEFIK = {"app.kubernetes.io/name": "rke2-traefik", "app.kubernetes.io/instance": "rke2-traefik-kube-system"}
_CI_TEXT = (ROOT / "platform/ci-runners/clusternetworkpolicy.yaml").read_text()
for _env in ENVS:
    _e = env_file(_env)["all"]["vars"]["mainbus_env"]
    _peers = json.loads(FLUX_VARS[_env]["ci_private_peers"])
    _nets = [n for p in _peers for n in p.get("networks") or []]
    _addrs = {a for a in ci_node_addresses(_env) if a and "/" not in a and CI._ipv4_network(a) is not None}
    _node_nets = [str(v) for v in [(_e.get("network") or {}).get("cidr"),
                                   ((_e.get(provider_of(_env)) or {}).get("network") or {}).get("cidr"),
                                   *((_e.get("firewall") or {}).get("node_networks") or [])] if v]
    # On hcloud and aws without provider.yml (before mainbus reserve) there
    # is no ingress or VPN address yet: their cases are left out.
    _ingress = str(addresses_of(_env).get("ingress") or "")
    _vpn = str(addresses_of(_env).get("vpn") or "")
    _ingress, _vpn = (a if CI._ipv4_network(a) is not None and "/" not in a else "" for a in (_ingress, _vpn))
    check(all(set(p) == {"networks"} and 1 <= len(p["networks"]) <= CI.NETWORKS_PER_PEER for p in _peers)
          and _nets[:5] == list(CI.PRIVATE_NETWORKS) and len(set(_nets)) == len(_nets)
          and all(str(ip_network(n)) == n and ip_network(n).version == 4 for n in _nets)
          and all(any(ip_address(a) in ip_network(n) for n in _nets) for a in _addrs)
          and all(any(ip_network(m).subnet_of(ip_network(n)) for n in _nets) for m in _node_nets)
          and all(any(NETS[_env][k].subnet_of(ip_network(n)) for n in _nets) for k in ("pod", "service", "vpn_peer"))
          and (provider_of(_env) == "libvirt" or not _ingress
               or not any(ip_address(_ingress) in ip_network(n) for n in _nets)),
          f"{_env}: ci_private_peers holds the private networks first, then whatever of the nodes' networks, the "
          f"nodes' addresses and the VPN's falls outside them, as canonical IPv4 networks; it covers the pod, "
          f"Service and VPN peer networks, and never the load balancer's public ingress address ({_nets})")
    _specs = {d["metadata"]["name"]: d["spec"] for d in yaml.safe_load_all(
        flux_subst.substitute(_CI_TEXT, FLUX_VARS[_env])) if isinstance(d, dict)
        and d.get("kind") == "ClusterNetworkPolicy"}
    _pod_ip = str(NETS[_env]["pod"].network_address + 9)

    def _pod(ns, labels):
        return {"ip": _pod_ip, "ns": {"kubernetes.io/metadata.name": ns}, "pod": labels}

    def _ip(a):
        return {"ip": str(a), "ns": None, "pod": None}

    _B, _A = "mainbus-ci-boundary", "mainbus-ci-spawner-api"
    _cases = [
        # What a job needs: DNS, git.<domain> and the registry (traefik-vpn's
        # ClusterIP, the vpn entrypoint), the customers' public applications
        # (websecure), the cache server, the internet.
        ("a job to CoreDNS, UDP 53", _CI_JOB, _pod("kube-system", {"k8s-app": "kube-dns"}), "udp", 53, None,
         (_B, "cluster-dns", "Pass")),
        ("a job to git.<domain> (Traefik's vpn entrypoint)", _CI_JOB, _pod("kube-system", _CI_TRAEFIK), "tcp",
         8444, "vpn", (_B, "traefik", "Pass")),
        ("a job to Traefik's websecure", _CI_JOB, _pod("kube-system", _CI_TRAEFIK), "tcp", 8443, "websecure",
         (_B, "traefik", "Pass")),
        ("a job to the cache server", _CI_JOB, _pod("mainbus-ci", {"app.kubernetes.io/name": "runner-cache"}),
         "tcp", 4000, None, (_B, "own-namespace", "Pass")),
        ("a job to the internet, 443", _CI_JOB, _ip("1.1.1.1"), "tcp", 443, None, (None, None, "Pass")),
        ("a job to the internet, 80", _CI_JOB, _ip("192.0.2.80"), "tcp", 80, None, (None, None, "Pass")),
        # What it does not: every other pod, Traefik's other ports, the nodes,
        # the private networks, the metadata service.
        ("a job to Traefik's web", _CI_JOB, _pod("kube-system", _CI_TRAEFIK), "tcp", 8000, "web",
         (_B, "cluster", "Deny")),
        ("a job to Forgejo's own pod", _CI_JOB, _pod("mainbus-forgejo", {"app.kubernetes.io/name": "forgejo"}),
         "tcp", 3000, None, (_B, "cluster", "Deny")),
        ("a job to a customer's pod", _CI_JOB, _pod("c-shop", {"app": "web"}), "tcp", 8080, None,
         (_B, "cluster", "Deny")),
        ("a job to the metadata service", _CI_JOB, _ip("169.254.169.254"), "tcp", 80, None,
         (_B, "nodes-and-private-networks", "Deny")),
        ("a job to a Service address nothing claims", _CI_JOB, _ip(NETS[_env]["service"].network_address + 4000),
         "tcp", 443, None, (_B, "nodes-and-private-networks", "Deny")),
        ("a job to a VPN peer", _CI_JOB, _ip(NETS[_env]["vpn_peer"].network_address + 5), "tcp", 22, None,
         (_B, "nodes-and-private-networks", "Deny")),
    ]
    if _vpn:
        _cases.append(("a job to the VPN's address", _CI_JOB, _ip(_vpn), "tcp", 10250, None,
                       (_B, "nodes-and-private-networks", "Deny")))
    if _addrs:
        _cases.append(("the spawner to a node's kubelet", _CI_SPAWNER, _ip(sorted(_addrs)[0]), "tcp", 10250, None,
                       (_B, "nodes-and-private-networks", "Deny")))
    for _a in sorted(_addrs):
        for _port in (22, 2379, 2380, 6443, 9345, 10250, 10257, 12345):
            _cases.append((f"a job to {_a}:{_port}", _CI_JOB, _ip(_a), "tcp", _port, None,
                           (_B, "nodes-and-private-networks", "Deny")))
        _cases.append((f"the spawner to the API server at {_a}", _CI_SPAWNER, _ip(_a), "tcp", 6443, None,
                       (_A, "api-server", "Pass")))
    for _m in _node_nets:
        _cases.append((f"a job to the nodes' network {_m}", _CI_JOB, _ip(ip_network(_m).network_address + 1),
                       "tcp", 9100, None, (_B, "nodes-and-private-networks", "Deny")))
    if provider_of(_env) == "libvirt":
        # The ingress address and the API VIP are kube-vip's, on a node: any
        # port kube-proxy does not take in is the node's own.
        for _a in (_ingress, _e.get("api_vip")):
            _cases.append((f"a job to {_a}:10250 (kube-vip's, on a node)", _CI_JOB, _ip(_a), "tcp", 10250, None,
                           (_B, "nodes-and-private-networks", "Deny")))
        _cases.append(("a job to the hypervisor's gateway", _CI_JOB, _ip(_e["network"]["gateway"]), "tcp", 22,
                       None, (_B, "nodes-and-private-networks", "Deny")))
    elif _ingress:
        _cases.append((f"a job to the public ingress {_ingress}:443 (the load balancer)", _CI_JOB, _ip(_ingress),
                       "tcp", 443, None, (None, None, "Pass")))
    _wrong = [(what, got, want) for what, src, dst, proto, port, name, want in _cases
              if (got := ci_decides(_specs, src, dst, proto, port, name)) != want]
    check(sorted(_specs) == [_B, _A] and not _wrong,
          f"{_env}: mainbus-ci's boundary passes CoreDNS, git.<domain>, websecure, the cache server and the "
          f"internet, and denies every other pod, the nodes' ports and addresses, the private networks and the "
          f"metadata service; the spawner alone passes to the API server on 6443 ({len(_cases)} cases; wrong: "
          f"{_wrong})")
    # SMTP from a job: the boundary passes it on to the SMTP block, which
    # denies it.
    check(ci_decides(_specs, _CI_JOB, _ip("1.1.1.1"), "tcp", 25) == (None, None, "Pass")
          and smtp_egress_decides({"kubernetes.io/metadata.name": "mainbus-ci"}, _ip("1.1.1.1"), "tcp", 25)
          == ("smtp", "Deny"),
          f"{_env}: a job's SMTP to the internet passes the CI boundary and the SMTP block denies it")
# <<< CI boundary <<<


code_wide(True)
check(_eg_k.get("resources") == ["smtp.yaml"] and len(_eg_docs) == 1 and _eg
      and _eg.get("apiVersion") == "policy.networking.k8s.io/v1alpha2" and _eg_spec.get("tier") == "Admin"
      and "ingress" not in _eg_spec,
      "SMTP egress: one ClusterNetworkPolicy mainbus-smtp-egress, tier Admin (before every NetworkPolicy), egress only")
_cnp_prio = {d["metadata"]["name"]: d["spec"].get("priority") for d in [*cn_docs("policy"), *_eg_docs]
             if d.get("kind") == "ClusterNetworkPolicy"}
check(len(set(_cnp_prio.values())) == len(_cnp_prio) and _cnp_prio.get("mainbus-smtp-egress") == 200,
      f"SMTP egress: its priority (200) is no other Admin policy's {_cnp_prio}")
check(_eg_spec.get("subject") == {"namespaces": {"matchExpressions": [
          {"key": CUSTOMER_LABEL, "operator": "NotIn", "values": ["customer"]},
          {"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": ["kube-system", RELAY_NS]}]}},
      f"SMTP egress: its subject is every namespace that is not a customer's, but kube-system and {RELAY_NS}")
# Only Pass and Deny (no rule accepts: the NetworkPolicies still apply after
# it); only pods and networks peers and TCP port numbers, which Calico's
# conversion handles; nodes peers or named ports it would turn into deny-all.
check([(r.get("name"), r.get("action")) for r in _eg_rules] == [("mail-relay", "Pass"), ("smtp", "Deny")]
      and all(set(p) <= {"pods", "networks"} and len(p) == 1 for r in _eg_rules for p in r.get("to") or [{}])
      and all(set(p) == {"tcp"} and set(p["tcp"]) == {"destinationPort"} and set(p["tcp"]["destinationPort"]) == {"number"}
              for r in _eg_rules for p in r.get("protocols") or [{}]),
      "SMTP egress: Pass to the relay, then Deny; only pods and networks peers and TCP port numbers "
      "(what Calico's conversion takes; a rule it cannot convert becomes a deny-all)")
check(len(_eg_rules) == 2
      and _eg_rules[0].get("to") == [{"pods": {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": RELAY_NS}},
                                               "podSelector": {"matchLabels": RELAY_POD_LABELS}}}]
      and _eg_rules[0].get("protocols") == [{"tcp": {"destinationPort": {"number": RELAY_PORT}}}]
      and _eg_rules[1].get("to") == [{"networks": ["0.0.0.0/0"]}]
      and _eg_rules[1].get("protocols") == [{"tcp": {"destinationPort": {"number": p}}} for p in SMTP_PORTS],
      f"SMTP egress: the relay's pods (as its NetworkPolicy selects them) on {RELAY_PORT} pass, then TCP "
      f"{SMTP_PORTS} to every IPv4 address is denied")

# The decisions. Every namespace of the platform (a Namespace object or a
# namespace a manifest names), customer namespaces as the customer layer
# labels them, and the senders the Mail Relay admits.
def platform_manifests():
    """Every YAML document under platform/ (the customer repository's
    example aside) with its file; a file YAML cannot load plainly (an alert
    template's custom tags) holds no manifest."""
    for f in sorted((ROOT / "platform").rglob("*.yaml")):
        if f.is_relative_to(CO):
            continue
        try:
            docs = list(yaml.safe_load_all(f.read_text()))
        except yaml.YAMLError:
            continue
        for d in docs:
            if isinstance(d, dict):
                yield f, d


_plat_ns_labels = {}
for _f, d in platform_manifests():
    md = d.get("metadata") or {}
    if d.get("kind") == "Namespace" and re.fullmatch(r"[a-z0-9-]+", str(md.get("name"))):
        _plat_ns_labels.setdefault(md["name"], {}).update(md.get("labels") or {})
    elif re.fullmatch(r"[a-z0-9-]+", str(md.get("namespace"))):
        _plat_ns_labels.setdefault(md["namespace"], {})
for n, lab in _plat_ns_labels.items():
    lab["kubernetes.io/metadata.name"] = n
_senders = sorted({ns for ns, *_ in mail_senders.values()})
check(set(_senders) <= set(_plat_ns_labels) and {"kube-system", RELAY_NS, "flux-system"} <= set(_plat_ns_labels),
      f"SMTP egress: the platform's namespaces are known ({len(_plat_ns_labels)}), the senders' {_senders} among them")
_relay_pod = {"ip": "10.42.1.25", "ns": _plat_ns_labels.get(RELAY_NS, {}), "pod": RELAY_POD_LABELS}
_customer_ns = {"kubernetes.io/metadata.name": "c-shop", CUSTOMER_LABEL: "customer"}
_targets = {
    "an address on the internet": {"ip": "203.0.113.25", "ns": None, "pod": None},
    "a node": {"ip": "192.168.122.11", "ns": None, "pod": None},
    "a customer pod": {"ip": "10.42.2.7", "ns": _customer_ns, "pod": {"app": "shop"}},
    "another platform pod": {"ip": "10.42.3.9", "ns": _plat_ns_labels.get("mainbus-forgejo", {}),
                             "pod": {"app.kubernetes.io/name": "forgejo"}},
    "a pod in the relay's namespace not the relay": {"ip": "10.42.1.26", "ns": _plat_ns_labels.get(RELAY_NS, {}),
                                                     "pod": {"app": "other"}},
}
# Ports the platform uses today (DNS, SSH and Git for mirrors, HTTP and
# HTTPS for OIDC, webhooks and mirrors, Forgejo, Loki, the database and its
# poolers, the API server, Traefik's vpn entrypoint, Prometheus,
# Alertmanager and its gossip, wg-portal), and each SMTP port's neighbours.
OPEN_PORTS = [22, 24, 26, 53, 80, 443, 464, 466, 586, 588, 2524, 2526, 3000, 3100, 5432, 6443, 8080, 8443, 8444, 8787, 8888,
              9090, 9093, 9094, 9418, 51820]
_bad = []
for n, lab in sorted(_plat_ns_labels.items()):
    subject = n not in ("kube-system", RELAY_NS) and lab.get(CUSTOMER_LABEL) != "customer"
    want_relay = ("mail-relay", "Pass") if subject else None
    got = smtp_egress_decides(lab, _relay_pod, "TCP", RELAY_PORT)
    if got != want_relay:
        _bad.append((n, f"relay:{RELAY_PORT}", got))
    for port in SMTP_PORTS:
        for what, dst in [*_targets.items(), ("the relay on another port", _relay_pod)]:
            if what == "the relay on another port" and port == RELAY_PORT:
                continue
            got = smtp_egress_decides(lab, dst, "TCP", port)
            if got != (("smtp", "Deny") if subject else None):
                _bad.append((n, f"{what}:{port}", got))
            got = smtp_egress_decides(lab, dst, "UDP", port)
            if got not in (None, (None, "Pass")):
                _bad.append((n, f"{what}:{port}/udp", got))
    for port in OPEN_PORTS:
        for proto in ("TCP", "UDP"):
            for what, dst in [*_targets.items(), ("the relay", _relay_pod)]:
                got = smtp_egress_decides(lab, dst, proto, port)
                if got != ((None, "Pass") if subject else None):
                    _bad.append((n, f"{what}:{port}/{proto}", got))
check(not _bad,
      f"SMTP egress: from every platform namespace but kube-system and {RELAY_NS}, TCP {SMTP_PORTS} is denied to "
      f"the internet, the nodes and every pod, but the relay on {RELAY_PORT}, which passes; every other port and "
      f"UDP match no rule (the NetworkPolicies decide as before) {_bad[:6] or ''}")
for name, (ns, *_rest) in sorted(mail_senders.items()):
    lab = _plat_ns_labels.get(ns, {"kubernetes.io/metadata.name": ns})
    check(smtp_egress_decides(lab, _relay_pod, "TCP", RELAY_PORT) == ("mail-relay", "Pass")
          and all(smtp_egress_decides(lab, _targets["an address on the internet"], "TCP", p) == ("smtp", "Deny")
                  for p in SMTP_PORTS)
          and all(smtp_egress_decides(lab, _targets["an address on the internet"], "TCP", p) == (None, "Pass")
                  for p in (53, 80, 443, 22, 9418)),
          f"SMTP egress: {name} ({ns}) reaches the relay on {RELAY_PORT}, not {SMTP_PORTS} elsewhere, and the "
          "internet's other ports as before")
for n, lab in (("customer namespace c-shop", _customer_ns),
               ("kube-system", _plat_ns_labels.get("kube-system", {})), (RELAY_NS, _plat_ns_labels.get(RELAY_NS, {}))):
    check(smtp_egress_decides(lab, _targets["an address on the internet"], "TCP", 25) is None,
          f"SMTP egress: {n} is not its subject")
check(not [n for n, lab in _plat_ns_labels.items() if lab.get(CUSTOMER_LABEL) == "customer"],
      "SMTP egress: no platform namespace leaves its subject through the customer label")

# The egress the platform has today stays clear of those ports: no
# in-cluster address in a manifest (<svc>.<namespace>.svc, with :port or
# /port) on an SMTP port but the relay's, no NetworkPolicy egress port among
# them but towards the relay, and no platform Service listening on one but
# the relay's (a pod of the subject could not reach it).
_svc_ports = []
for f in sorted((ROOT / "platform").rglob("*.yaml")):
    for m in re.finditer(r"([a-z0-9-]+)\.([a-z0-9-]+)\.svc(?:\.cluster\.local)?[:/](\d+)", f.read_text()):
        if int(m.group(3)) in SMTP_PORTS and (m.group(1), m.group(2), int(m.group(3))) != (
                mr["fullnameOverride"], RELAY_NS, RELAY_PORT):
            _svc_ports.append(f"{shown(f)}: {m.group(0)}")
check(not _svc_ports, f"SMTP egress: no in-cluster address on {SMTP_PORTS} in platform/ but the relay's {_svc_ports}")
_np_smtp, _svc_smtp = [], []
for _f, d in platform_manifests():
    if d.get("kind") == "NetworkPolicy" and d["metadata"].get("namespace") != RELAY_NS:
        for r in (d.get("spec") or {}).get("egress") or []:
            ports = [p.get("port") for p in r.get("ports") or []]
            to_relay = r.get("to") and all(
                (t.get("namespaceSelector") or {}).get("matchLabels") == {"kubernetes.io/metadata.name": RELAY_NS}
                for t in r["to"])
            if any(p in SMTP_PORTS for p in ports) and not to_relay:
                _np_smtp.append(f"{d['metadata']['namespace']}/{d['metadata']['name']}")
    if d.get("kind") == "Service" and d["metadata"].get("namespace") != RELAY_NS:
        if any(p.get("port") in SMTP_PORTS or p.get("targetPort") in SMTP_PORTS
               for p in (d.get("spec") or {}).get("ports") or []):
            _svc_smtp.append(f"{d['metadata'].get('namespace')}/{d['metadata']['name']}")
check(not _np_smtp, f"SMTP egress: no NetworkPolicy opens {SMTP_PORTS} but towards the relay {_np_smtp}")
check(not _svc_smtp, f"SMTP egress: no platform Service on {SMTP_PORTS} outside {RELAY_NS} {_svc_smtp}")
_eg_readmes = {c: (ROOT / "platform" / c / "README.md").read_text() for c in
               ("forgejo", "authentik", "vaultwarden", "monitoring-metrics", "wg-portal")}
check(not [c for c, t in _eg_readmes.items() if "mail-relay/README.md#smtp-egress" not in t],
      f"SMTP egress: the READMEs of {sorted(_eg_readmes)} point at the Mail Relay's \"SMTP egress\" "
      f"{[c for c, t in _eg_readmes.items() if 'mail-relay/README.md#smtp-egress' not in t] or ''}")
_mr_readme = (ROOT / "platform/mail-relay/README.md").read_text()
check("## SMTP egress" in _mr_readme and "mainbus-smtp-egress" in _mr_readme
      and all(str(p) in _mr_readme.split("## SMTP egress", 1)[-1] for p in SMTP_PORTS),
      "SMTP egress: the Mail Relay's README has its section, the policy and the four ports")
check(not [p for p in [*SMTP_EGRESS_DIR.glob("*"), ROOT / "layouts/base/mail-egress.yaml"]
           if p.is_file() and re.search("[\u2013\u2014]", p.read_text())],
      "SMTP egress: no en or em dashes in its files")
code_wide(False)
# Per environment: its own Flux Kustomization, after Calico's tiers and
# independent of the relay (which waits for the owner's credential); and the
# cluster is IPv4, so 0.0.0.0/0 covers every pod and every address.
for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    _f = env_dir / "mail-egress.yaml"
    _k = substituted(_f)[0] if _f.exists() else {}
    _ks = _k.get("spec") or {}
    check(_ks.get("path") == "./platform/mail-relay/egress" and [d["name"] for d in _ks.get("dependsOn", [])]
          == ["calico-tiers"] and _ks.get("wait") is True and _ks.get("prune") is True,
          f"{env_dir.name}: mail-egress applies platform/mail-relay/egress after calico-tiers, not after mail-relay")
for env in ALL_ENVS:
    check(NETS[env]["pod"].version == 4 and all(NETS[env]["pod"].subnet_of(ip_network(n))
                                                for n in _eg_rules[1].get("to", [{}])[0].get("networks", [])),
          f"{env}: the pod network {NETS[env]['pod']} is IPv4, inside the SMTP egress block's networks")
# <<< SMTP egress <<<
# >>> Rebuild a node (https://docs.hardstaq.com/mainbus/maintenance.html#rebuild-a-node) >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# The evacuation never connects to a node (no delegate_to, no script, no
# kubectl on a server): the API from the workstation, libvirt, etcdctl in
# another server's etcd pod. Every play stops the whole run at the first
# failure, and the node's host is touched only after the evacuation said so.
RB_PLAYS = yaml.safe_load((PLAYBOOKS / "rebuild.yml").read_text()) if (PLAYBOOKS / "rebuild.yml").exists() else []
RB_ROLE = ROOT / "ansible/roles/node_rebuild"
rb_files = sorted(p for p in RB_ROLE.rglob("*.yml")) if RB_ROLE.is_dir() else []
rb_tasks = [t for p in rb_files if "/tasks/" in str(p) for t in flat(yaml.safe_load(p.read_text()) or [])]
check(rb_tasks and not [t for t in rb_tasks if "delegate_to" in t or "ansible.builtin.script" in t
                        or "mainbus_rke2_kubectl" in json.dumps(t)],
      "rebuild: node_rebuild never connects to a node (no delegate_to, script or a server's kubectl)")
rb_defaults = yaml.safe_load((RB_ROLE / "defaults/main.yml").read_text()) if RB_ROLE.is_dir() else {}
check(str(rb_defaults.get("node_rebuild_kubectl", "")).startswith("{{ mainbus_bin_dir }}/kubectl --kubeconfig")
      and "exec etcd-" in str(rb_defaults.get("node_rebuild_etcdctl", "")),
      "rebuild: kubectl is the workstation's, etcdctl runs in another server's etcd pod through the API")
rb_own = [p for p in RB_PLAYS if "import_playbook" not in str(p)]
check([p.get("ansible.builtin.import_playbook") for p in RB_PLAYS[:2]] == ["preflight.yml", "00-hypervisor.yml"]
      and all(p.get("any_errors_fatal") is True for p in rb_own)
      and all(p.get("hosts") in ("hypervisor", "rke2_servers:&{{ mainbus_rebuild_node | default('none') }}") for p in rb_own),
      "rebuild: plays run on the hypervisor or on the one node, and the first failure stops the run")
rb_node_plays = [p for p in rb_own if p.get("hosts") != "hypervisor"]
rb_first = rb_node_plays[0] if rb_node_plays else {}
rb_order = [p.get("name") for p in rb_own]
check(rb_first.get("gather_facts") is False
      and "node_rebuild_removed" in json.dumps((rb_first.get("pre_tasks") or [{}])[0])
      and rb_order.index("Evacuate the node and remove it") < rb_order.index("Create the node's machine again")
      < rb_order.index(rb_first.get("name")),
      "rebuild: the node's host is reached only after the evacuation finished and the machine was created again")
rb_text = json.dumps(RB_PLAYS)
check('"node_firewall_peers": []' in rb_text and "node_rebuild_through" in rb_text
      and '"cluster_access_first": "{{ inventory_hostname }}"' in rb_text,
      "rebuild: no peer checks over SSH, the node joins through the peer, the CA is read on the node")
check(not [p for p in rb_files + [PLAYBOOKS / "rebuild.yml"] if re.search("[\u2013\u2014]", p.read_text())],
      "rebuild: no en or em dashes in its files")
code_wide(False)
# <<< Rebuild a node <<<

# >>> Key material (.gitignore, https://docs.hardstaq.com/mainbus/operator-records.html) >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# A second guard for environments/*/.secrets/: no file git would commit,
# tracked or new, holds a private key or an age secret key, or carries a
# key-like name. The two allowed hits are this file and the render test's
# fake age key. An age secret key is AGE-SECRET-KEY-1... (X25519) or
# AGE-SECRET-KEY-PQ-1... (post-quantum hybrid, age-keygen's default since
# age 1.4.0); both must be found, and scripts/mainbus_check.py's must be the
# same pattern.
KEY_MARKERS = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|AGE-SECRET-KEY-(?:PQ-)?1[0-9A-Z]{20,}")
KEY_NAMES = re.compile(r"(^|/)(id_(rsa|ecdsa|ed25519)[^/]*|age\.key[^/]*|rke2-token[^/]*|credentials\.md|wg-[^/]*\.conf)$"
                       r"|\.(key|pem|age|p12|pfx|jks|keystore|plain|dec)$")
KEY_ALLOWED = {"tests/render/validate.py", "tests/render/render.yml"}
_age_body = "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L" * 2
check(KEY_MARKERS.search("AGE-SECRET-KEY-1" + _age_body[:58]) and KEY_MARKERS.search("AGE-SECRET-KEY-PQ-1" + _age_body[:58])
      and not KEY_MARKERS.search("AGE-PLUGIN-HWKEY-1" + _age_body[:52])
      and re.search(r"^KEY_MARKERS = (.*)$", (ROOT / "scripts/mainbus_check.py").read_text(), re.M).group(1)
      == re.search(r"^KEY_MARKERS = (.*)$", Path(__file__).read_text(), re.M).group(1),
      "the key material scan finds classic and post-quantum age secret keys (not a plugin identity), "
      "the same pattern as mainbus check's")
_seen = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                       capture_output=True, check=True).stdout.decode().split("\0")
_seen = [f for f in _seen if f and (ROOT / f).is_file()]
key_hits = [f for f in _seen if f not in KEY_ALLOWED
            and KEY_MARKERS.search((ROOT / f).read_bytes().decode("utf-8", "replace"))]
check(not key_hits, f"no file git would commit holds a private key or an age secret key {key_hits or ''}")
name_hits = [f for f in _seen if KEY_NAMES.search(f)]
check(not name_hits, f"no file git would commit has a key-like name {name_hits or ''}")
check(len(_seen) > 100, f"the key material check sees the repository ({len(_seen)} files)")
KEY_PATHS = ("x/id_ed25519", "a/root-ca.key.age", "a/age.key", "a/rke2-token", "a/tls.key",
             "a/credentials.md", "a/wg-operator.conf", "a/wg-prod.conf", "environments/new/.secrets/x")
_not_ignored = [f for f in KEY_PATHS
                if subprocess.run(["git", "check-ignore", "-q", "--no-index", f], cwd=ROOT).returncode != 0]
check(not _not_ignored, f".gitignore ignores key material outside environments/*/.secrets/ too {_not_ignored or ''}")
code_wide(False)
# The data root's own .gitignore, alone in a repository of its own as an
# environment repository has it (ADR-0040; examples/.gitignore is the
# template; this checkout's own while it holds environments): every
# environment's .secrets/ and the same key material.
_gi = DATA_ROOT / ".gitignore"
with tempfile.TemporaryDirectory() as _gi_repo:
    subprocess.run(["git", "init", "-q", _gi_repo], check=True)
    if _gi.is_file():
        shutil.copy2(_gi, Path(_gi_repo) / ".gitignore")
    _not_ignored = [f for f in KEY_PATHS
                    if subprocess.run(["git", "check-ignore", "-q", "--no-index", f], cwd=_gi_repo).returncode != 0]
check(_gi.is_file() and not _not_ignored,
      f"{shown(_gi) if _gi.is_relative_to(ROOT) else _gi}: alone, it ignores every environment's "
      f".secrets/ and the key material {_not_ignored or ''}")
# <<< Key material <<<

# >>> Preflight (roles/preflight, https://docs.hardstaq.com/mainbus/local-environment.html#preflight) >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# Every command that changes an environment starts with the preflight, in
# its own play before any other; and the preflight changes nothing: in its
# role and in every task file it includes from another role, only reads,
# judgements and the one assert (the pinned host keys file flux_access
# writes is the exception), each command marked as changing nothing. On
# Hetzner Cloud (its hcloud group, roles/hcloud_nodes tasks/check.yml) only
# the hetzner.hcloud *_info modules, which send GETs, and the placement
# group's module in check mode; a task file it includes is checked too. On
# AWS (its aws group, roles/aws_nodes tasks/check.yml, and the objectstore
# group's roles/aws_buckets tasks/check.yml) only mainbus_aws calls that
# read (Describe, Get, List, Head, Lookup; a looped action only of those)
# or ask in DryRun, never one marked mutates.
for pb in ("up.yml", "rebuild.yml", "50-maintain.yml", "start.yml", "drill.yml"):
    first = (yaml.safe_load((PLAYBOOKS / pb).read_text()) or [{}])[0]
    check(first.get("ansible.builtin.import_playbook") == "preflight.yml",
          f"{pb} imports the preflight first (preflight.yml)")
pf_play = yaml.safe_load((PLAYBOOKS / "preflight.yml").read_text())
check(len(pf_play) == 1 and pf_play[0].get("roles") == ["preflight"] and pf_play[0].get("hosts") == "hypervisor"
      and pf_play[0].get("gather_facts") is False,
      "preflight.yml is one play on the workstation running the preflight role")
PF_READS = {"ansible.builtin.set_fact", "ansible.builtin.stat", "ansible.builtin.debug", "ansible.builtin.assert",
            "ansible.builtin.include_role", "ansible.builtin.import_role", "ansible.builtin.command",
            "ansible.builtin.shell", "community.libvirt.virt", "mainbus_generated_secrets",
            "ansible.builtin.include_tasks", "hetzner.hcloud.placement_group"}
PF_KEYWORDS = {"name", "register", "changed_when", "failed_when", "check_mode", "when", "loop", "loop_control",
               "vars", "environment", "no_log", "args", "until", "retries", "delay", "rescue", "always",
               "module_defaults"}
pf_files = [ROOT / "ansible/roles/preflight/tasks/main.yml"]
for inc in pf_includes:
    if inc.get("name"):
        pf_files.append(ROOT / "ansible/roles" / inc["name"] / "tasks" / (inc.get("tasks_from", "main") + ".yml"))
pf_files.append(ROOT / "ansible/roles/env_teardown/tasks/targets.yml")
pf_bad = []
_AWS_READ = re.compile(r"(Describe|Get|List|Head|Lookup)[A-Z]")


def _aws_reads(t):
    """Whether a mainbus_aws task only reads or asks in DryRun."""
    a = t.get("mainbus_aws") or {}
    act = str(a.get("action", ""))
    if a.get("mutates") is True:
        return False
    if "'DryRun': true" in str(a.get("params", "")) or (isinstance(a.get("params"), dict)
                                                       and a["params"].get("DryRun") is True):
        return True
    if "{{" not in act:
        return bool(_AWS_READ.match(act))
    loop = str(t.get("loop", ""))
    names, attrs = re.findall(r"'([A-Z][A-Za-z]+)'", loop), re.findall(r"attribute='(\w+)'", loop)
    return act.strip() == "{{ item }}" and bool(names or attrs) and all(_AWS_READ.match(n) for n in names) \
        and set(attrs) <= {"get"}


for f in pf_files:
    for t in walk(yaml.safe_load(f.read_text()) or []):
        if "block" in t:
            continue  # its tasks are walked
        mods = [k for k in t if k not in PF_KEYWORDS]
        mod = mods[0] if mods else ""
        if mod == "ansible.builtin.copy" and f.name == "read.yml" and "flux_access" in str(f):
            continue
        if mod == "ansible.builtin.include_tasks" and f.parent / str(t[mod]) not in pf_files:
            pf_files.append(f.parent / str(t[mod]))
        if mod.startswith("hetzner.hcloud.") and mod.endswith("_info"):
            continue
        if mod == "mainbus_aws" and _aws_reads(t):
            continue
        if (mod not in PF_READS
                or (mod == "hetzner.hcloud.placement_group" and t.get("check_mode") is not True)
                or (mod in ("ansible.builtin.command", "ansible.builtin.shell") and t.get("changed_when") is not False)
                or (mod == "mainbus_generated_secrets" and t.get("check_mode") is not True)
                or (mod == "community.libvirt.virt" and t[mod].get("command") != "list_vms")):
            pf_bad.append(f"{shown(f)}: {t.get('name')}")
check(len(pf_files) >= 8 and all(f.is_file() for f in pf_files) and not pf_bad,
      f"the preflight and what it includes change nothing {pf_bad or ''}")
pf_vars = yaml.safe_load((ROOT / "ansible/roles/preflight/vars/main.yml").read_text())
for fact in ("hypervisor_check_problem", "env_power_up_problem", "env_secrets_records_problem",
             "env_secrets_age_problem", "generated_secrets_problem", "flux_access_problem",
             "hcloud_nodes_check_problems"):
    check(fact in pf_vars["preflight_problems"],
          f"the preflight reports {fact}")
check(not [p for p in pf_files + [PLAYBOOKS / "preflight.yml", ROOT / "ansible/roles/preflight/vars/main.yml",
                                  ROOT / "ansible/roles/preflight/defaults/main.yml"]
           if re.search("[\\u2013\\u2014]", p.read_text())],
      "preflight: no en or em dashes in its files")
code_wide(False)
# <<< Preflight <<<

# >>> Prometheus retention (platform/monitoring-metrics/README.md, "Retention") >>>
# The retention, the size limit and the volume are the environment's, never
# a literal: each environment gets its own (environment.yml metrics), and the
# size limit stays below the volume.
_ps = monitoring_hr["spec"]["values"]["prometheus"]["prometheusSpec"]
check(_ps.get("retention") == "${prometheus_retention}"
      and _ps.get("retentionSize") == "${prometheus_retention_size}"
      and _ps["storageSpec"]["volumeClaimTemplate"]["spec"]["resources"]["requests"].get("storage")
      == "${prometheus_volume}",
      "Prometheus's retention, size limit and volume are the environment's (prometheus_retention, "
      "prometheus_retention_size, prometheus_volume)")
for env in ENVS:
    _fv = FLUX_VARS[env]
    _size = re.fullmatch(r"([0-9]+)GB", _fv["prometheus_retention_size"])
    _vol = re.fullmatch(r"([0-9]+)Gi", _fv["prometheus_volume"])
    check(_size is not None and _vol is not None and 1 <= int(_size.group(1)) < int(_vol.group(1)),
          f"{env}: Prometheus's size limit {_fv['prometheus_retention_size']} is below its volume "
          f"{_fv['prometheus_volume']} (GB counts powers of two in Prometheus)")
# <<< Prometheus retention <<<

# >>> Sizes and retention (the environments page: the logs, db, vaultwarden and backups sections) >>>
# What differs between customers and stages is the environment's, never a
# literal of the shared manifests: Loki's retention and volume, the platform
# database's memory and volumes, Vaultwarden's volume, and every backup's
# retention. Each environment's values are whole numbers; stage prod (or no
# stage) keeps at least the floors of group_vars, and on hcloud every backup
# tier keeps at least the bucket's days of Object Lock (ADR-0038). The
# preflight and the flux role judge the same (mainbus_sizing_problems,
# tests/stage/judgements.yml).
_floor = GROUP_VARS_ALL.get("mainbus_backup_prod_floor") or {}
_lock = GROUP_VARS_ALL.get("mainbus_backup_object_lock_days")
_logs_floor = GROUP_VARS_ALL.get("mainbus_logs_prod_floor_days")
check(_floor == {"db_days": 7, "daily": 7, "weekly": 4} and _lock == 14 and _logs_floor == 7,
      f"the floors: on prod 7 days of point in time recovery, 7 daily and 4 weekly, Loki 7 days; on hcloud the "
      f"14 days of Object Lock ({_floor}, {_lock}, {_logs_floor})")


def _whole(*xs, least=1):
    return all(isinstance(x, int) and not isinstance(x, bool) and x >= least for x in xs)


for env in ENVS:
    _e = env_file(env)["all"]["vars"]["mainbus_env"]
    _prod = _e.get("stage", "prod") == "prod"
    _lg, _db, _vw, _bk = (_e.get(k) or {} for k in ("logs", "db", "vaultwarden", "backups"))
    _ld = re.fullmatch(r"([1-9][0-9]*)d", str(_lg.get("retention", "")))
    check(set(_lg) == {"retention", "volume_gib", "bucket"} and _ld is not None and _whole(_lg.get("volume_gib"))
          and (not _prod or int(_ld.group(1)) >= _logs_floor),
          f"{env}: logs.retention is whole days ({_logs_floor}d at least on prod), logs.volume_gib whole GiB, "
          f"logs.bucket set ({_lg})")
    # Loki's bucket: the backup bucket's name rule on every provider, and
    # never the backup bucket (the filter the preflight runs).
    _lb_problems = ENV_FILTERS.mainbus_logs_bucket_problems(_e, "environment.yml")
    check(not _lb_problems, f"{env}: logs.bucket is lowercase letters and digits, not the backup bucket "
                            f"{_lb_problems or ''}")
    check(set(_db) == {"volume_gib", "wal_gib", "memory_mib"} and _whole(_db.get("volume_gib"), _db.get("wal_gib"))
          and _whole(_db.get("memory_mib"), least=512),
          f"{env}: db.volume_gib and db.wal_gib are whole GiB, db.memory_mib whole MiB, at least 512 ({_db})")
    check(set(_vw) == {"volume_gib"} and _whole(_vw.get("volume_gib")),
          f"{env}: vaultwarden.volume_gib is whole GiB ({_vw})")
    _vol, _etcd = _bk.get("volumes") or {}, _bk.get("etcd") or {}
    _ok = (set(_bk) == {"db_days", "volumes", "etcd"} and set(_vol) == {"daily", "weekly", "concurrency"}
           and set(_etcd) == {"daily", "weekly"}
           and _whole(_bk.get("db_days"), *_vol.values(), *_etcd.values()))
    check(_ok, f"{env}: backups has db_days, volumes.daily, .weekly, .concurrency, etcd.daily and .weekly, "
               f"whole numbers of at least 1 ({_bk})")
    if _ok and _prod:
        check(_bk["db_days"] >= _floor["db_days"] and min(_vol["daily"], _etcd["daily"]) >= _floor["daily"]
              and min(_vol["weekly"], _etcd["weekly"]) >= _floor["weekly"],
              f"{env}: stage prod keeps backups at least as long as the floor {_floor} ({_bk})")
    if _ok and provider_of(env) == "hcloud":
        check(min(_bk["db_days"], _vol["daily"], _vol["weekly"] * 7, _etcd["daily"], _etcd["weekly"] * 7) >= _lock,
              f"{env}: on hcloud every backup tier keeps at least the {_lock} days of Object Lock ({_bk})")
    # On aws only where the bucket has Object Lock, stage pre and prod
    # (ADR-0046, mainbus_backup_object_lock_required).
    if _ok and provider_of(env) == "aws" and _e.get("stage", "prod") in ("pre", "prod"):
        check(min(_bk["db_days"], _vol["daily"], _vol["weekly"] * 7, _etcd["daily"], _etcd["weekly"] * 7) >= _lock,
              f"{env}: on aws stage pre and prod every backup tier keeps at least the {_lock} days of Object Lock "
              f"({_bk})")
# The filter's own judgements: a hyphen, a short name and the backup
# bucket itself are refused, wherever the environment runs.
for _bad, _why in (("mainbus-prod-logs", "lowercase letters and digits only"),
                   ("lo", "lowercase letters and digits only"),
                   ("mainbushlab", "must not be backup_store.bucket")):
    _p = ENV_FILTERS.mainbus_logs_bucket_problems({"logs": {"bucket": _bad}, "backup_store": {"bucket": "mainbushlab"}},
                                                  "environment.yml")
    check(len(_p) == 1 and _why in _p[0], f"logs.bucket {_bad} is refused ({_why}) {_p}")
check(ENV_FILTERS.mainbus_logs_bucket_problems({"logs": {"bucket": "mainbushlablogs"},
                                                "backup_store": {"bucket": "mainbushlab"}}, "environment.yml") == [],
      "logs.bucket mainbushlablogs next to the backup bucket mainbushlab passes")
# Loki stores in the object store (ADR-0012): its storage values are the
# object store file, the bucket the environment's and the store the backup
# store's (endpoint, region), its key the Secret logs-store, read from the
# environment, Flux's escape $${...} keeping Loki's ${...} for Loki. The
# compactor deletes in the bucket; the ruler never lists it.
_logs_kust = yaml.safe_load((ROOT / "platform/monitoring-logs/kustomization.yaml").read_text())
_logs_storage_file = ROOT / "platform/monitoring-logs/storage-object-store.yaml"
check([g.get("files") for g in _logs_kust.get("configMapGenerator") or []] == [["values.yaml=storage-object-store.yaml"]]
      and not (ROOT / "platform/monitoring-logs/storage-local-filesystem.yaml").exists(),
      "Loki's storage values are the object store file, and the interim local filesystem file is gone")
# Each manifest reads its variable.
_loki_hr = next(d for d in yaml.safe_load_all((ROOT / "platform/monitoring-logs/helmrelease.yaml").read_text())
                if d and d.get("kind") == "HelmRelease")["spec"]["values"]
_loki_st = yaml.safe_load(_logs_storage_file.read_text())
_loki_s3 = _loki_st["loki"]["storage"]
check(_loki_s3.get("type") == "s3" and _loki_s3.get("bucketNames") == {"chunks": "${logs_bucket}"}
      and {k: _loki_s3["s3"].get(k) for k in ("endpoint", "region", "accessKeyId", "secretAccessKey",
                                               "s3ForcePathStyle")}
      == {"endpoint": "${backup_store_endpoint}", "region": "${backup_store_region}",
          "accessKeyId": "$${LOGS_STORE_ACCESS_KEY_ID}", "secretAccessKey": "$${LOGS_STORE_SECRET_ACCESS_KEY}",
          "s3ForcePathStyle": True}
      and [c.get("object_store") for c in _loki_st["loki"]["schemaConfig"]["configs"]] == ["s3"]
      and _loki_st["loki"]["compactor"].get("delete_request_store") == "s3"
      and _loki_st["loki"]["rulerConfig"]["storage"].get("type") == "local",
      "Loki stores chunks and index in logs_bucket at the backup store's endpoint and region, its compactor's "
      "deletes there too, its ruler on local rules")
_loki_env = {v["name"]: v.get("valueFrom", {}).get("secretKeyRef") for v in _loki_st["singleBinary"].get("extraEnv", [])}
check(_loki_env == {"LOGS_STORE_ACCESS_KEY_ID": {"name": "logs-store", "key": "access-key-id"},
                    "LOGS_STORE_SECRET_ACCESS_KEY": {"name": "logs-store", "key": "secret-access-key"}},
      f"Loki reads its store key from the Secret logs-store ({_loki_env})")
# logs-store is the copy of backup-store (the generated secrets' copy:),
# in monitoring/, applied and health-checked by monitoring-secrets, which
# monitoring-logs waits for: its one home, also when an environment types
# it in at the same file (a key of its own).
_logs_store = next((e for e in (yaml.safe_load(SHARED_GENERATED.read_text()) or {})["mainbus_generated_secrets"]
                    if e.get("name") == "logs-store"), {})
check(_logs_store.get("file") == "monitoring/logs-store.sops.yaml" and _logs_store.get("namespace") == "mainbus-monitoring"
      and _logs_store.get("data") == {"access-key-id": {"copy": "mainbus-backup/backup-store/access-key-id"},
                                      "secret-access-key": {"copy": "mainbus-backup/backup-store/secret-access-key"}},
      "logs-store is declared as the copy of backup-store, in mainbus-monitoring")
_logs_ks = yaml.safe_load((ROOT / "layouts/base/monitoring-logs.yaml").read_text())["spec"]
_mon_secrets = yaml.safe_load((ROOT / "layouts/base/monitoring-secrets.yaml").read_text())["spec"]
check("monitoring-secrets" in [d["name"] for d in _logs_ks.get("dependsOn", [])]
      and _mon_secrets["path"] == "./clusters/${mainbus_environment}/secrets/monitoring"
      and {"apiVersion": "v1", "kind": "Secret", "name": "logs-store", "namespace": "mainbus-monitoring"}
      in _mon_secrets.get("healthChecks", []),
      "monitoring-logs waits for monitoring-secrets, which applies logs-store and health-checks it")
check(_loki_hr["loki"]["limits_config"].get("retention_period") == "${loki_retention}"
      and _loki_hr["loki"].get("compactor", {}).get("retention_enabled") is True
      and _loki_st["singleBinary"]["persistence"].get("size") == "${loki_volume}",
      "Loki's retention and volume are the environment's (loki_retention, loki_volume), and its compactor deletes")
_dbc = yaml.safe_load((ROOT / "platform/db/cluster.yaml").read_text())["spec"]
check(_dbc["storage"].get("size") == "${db_volume}" and _dbc["walStorage"].get("size") == "${db_wal_volume}"
      and _dbc["resources"]["requests"].get("memory") == _dbc["resources"]["limits"].get("memory") == "${db_memory}"
      and _dbc["postgresql"]["parameters"].get("shared_buffers") == "${db_shared_buffers}"
      and _dbc["postgresql"]["parameters"].get("effective_cache_size") == "${db_effective_cache_size}"
      and _dbc["storage"].get("resizeInUseVolumes") is True and _dbc["walStorage"].get("resizeInUseVolumes") is True,
      "the platform database's volumes, memory (request = limit) and shared_buffers are the environment's, and grow "
      "online")
# A primary that fails liveness is killed within its probe's grace period,
# not the pod's stopDelay (1800 s): a failover waits for it (10 min). The grace
# leaves the smart step its time.
_liv = (_dbc.get("probes") or {}).get("liveness") or {}
check(isinstance(_liv.get("terminationGracePeriodSeconds"), int)
      and _dbc["smartShutdownTimeout"] < _liv["terminationGracePeriodSeconds"] <= 30
      and _dbc.get("stopDelay", 1800) >= 1800,
      "the platform database's liveness kills an instance within 30 s of grace, above smartShutdownTimeout, while "
      f"a deleted pod keeps stopDelay ({_liv})")
_vw_pvc = yaml.safe_load((ROOT / "platform/vaultwarden/pvc.yaml").read_text())
check(_vw_pvc["spec"]["resources"]["requests"].get("storage") == "${vaultwarden_volume}",
      "Vaultwarden's volume is the environment's (vaultwarden_volume)")
_obj = yaml.safe_load((ROOT / "platform/db/backup/objectstore.yaml").read_text())["spec"]
_etcd_wk = yaml.safe_load((ROOT / "platform/backup/cronjob-etcd-weekly.yaml").read_text())
_etcd_cmd = _etcd_wk["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["command"][-1]
check(_obj.get("retentionPolicy") == "${backup_db_retention}"
      and "rclone delete --min-age ${backup_etcd_weekly_min_age} gateway:etcd/weekly" in _etcd_cmd
      and _etcd_wk["spec"]["schedule"] == "0 3 * * 0",
      "the platform database's retention and the weekly etcd copies' age are the environment's "
      "(backup_db_retention, backup_etcd_weekly_min_age), the copies made weekly")
# The lab's values are the ones the shared manifests held before they were
# the environment's: moving them changed nothing local runs.
if LV:
    # logs_bucket is the environment's own name (the sample's and the local
    # lab's differ): the manifests never held one, so it is compared with
    # the environment file, not with a literal.
    _sizing_env = env_file(RENDERED_ENV)["all"]["vars"]["mainbus_env"]
    check({k: FLUX_VARS[RENDERED_ENV][k] for k in sizing_flux_vars(_sizing_env)}
          == {"loki_retention": "168h", "loki_volume": "10Gi", "logs_bucket": _sizing_env["logs"]["bucket"],
              "db_volume": "5Gi", "db_wal_volume": "2Gi",
              "db_memory": "1Gi", "db_shared_buffers": "256MB", "db_effective_cache_size": "512MB",
              "vaultwarden_volume": "1Gi",
              "backup_db_retention": "7d", "backup_volume_daily_retain": "7", "backup_volume_weekly_retain": "4",
              "backup_volume_concurrency": "2", "backup_etcd_weekly_min_age": "26d",
              "backup_object_lock_retention": "14d", "backup_object_lock_check_suspend": "true"},
          f"{RENDERED_ENV}: the sizes and retention Flux gets are the ones the manifests held before")
# <<< Sizes and retention <<<

# >>> monitoring dashboards (platform/monitoring-metrics/README.md, "Dashboards") >>>
# The MainBus dashboards: JSON files in platform/monitoring-metrics/dashboards,
# one generated ConfigMap each, loaded by Grafana's sidecar into the folder
# MainBus, read-only, all on the Prometheus datasource.
DASH = ROOT / "platform/monitoring-metrics/dashboards"
MONITORING_DS = {"type": "prometheus", "uid": "prometheus"}
# Loki, as helmrelease.yaml's additionalDataSources provisions it.
LOGS_DS = {"type": "loki", "uid": "loki"}
GRAFANA_BUILTIN_DS = {"grafana", "-- Grafana --", "__expr__", "-- Dashboard --"}
dash_k = yaml.safe_load((DASH / "kustomization.yaml").read_text()) if (DASH / "kustomization.yaml").exists() else {}
dash_gens = dash_k.get("configMapGenerator") or []
dash_files = sorted(DASH.glob("*.json"))
dash_gen_files = [f.split("=", 1)[-1] for g in dash_gens for f in g.get("files", [])]
check(len(dash_files) >= 4 and sorted(dash_gen_files) == sorted(f.name for f in dash_files)
      and all(len(g.get("files", [])) == 1 for g in dash_gens),
      f"dashboards: every JSON file is the one file of its own generated ConfigMap ({len(dash_files)} files)")
# A ConfigMap holds at most 1 MiB; leave room for the object around the data.
check(all(f.stat().st_size < 900 * 1024 for f in dash_files),
      f"dashboards: each file is under 900 KiB {[(f.name, f.stat().st_size) for f in dash_files]}")
dash_opts = dash_k.get("generatorOptions") or {}
check(dash_k.get("namespace") == "mainbus-monitoring"
      and (dash_opts.get("labels") or {}).get("grafana_dashboard") == "1"
      and (dash_opts.get("annotations") or {}).get("grafana_folder") == "MainBus"
      and (dash_opts.get("annotations") or {}).get("kustomize.toolkit.fluxcd.io/substitute") == "disabled"
      and dash_opts.get("disableNameSuffixHash") is True,
      "dashboards: ConfigMaps in mainbus-monitoring, labelled for the sidecar, in folder MainBus, not substituted by Flux")
check("dashboards" in yaml.safe_load((ROOT / "platform/monitoring-metrics/kustomization.yaml").read_text())["resources"],
      "dashboards: platform/monitoring-metrics applies them")
if LV:
    gf_dash = gf["sidecar"]["dashboards"]
    check(gf_dash.get("folderAnnotation") == "grafana_folder"
          and gf_dash.get("provider", {}).get("foldersFromFilesStructure") is True
          and gf_dash.get("provider", {}).get("allowUiUpdates") is False
          and gf_dash.get("label", "grafana_dashboard") == "grafana_dashboard"
          and gf["sidecar"]["datasources"].get("uid", "prometheus") == "prometheus",
          "dashboards: Grafana takes the folder from the annotation, keeps provisioned dashboards read-only, "
          "and the Prometheus datasource keeps uid prometheus")

# Customer dashboards (ADR-0036, helmrelease.yaml "Customer dashboards"): a
# third sidecar, the chart's image, in a volume and a provider of its own,
# without the admin password, and a policy that keeps their uids off the
# platform's. extraContainers is a Helm template: its lines that are only an
# action are dropped and the other {{ }} replaced before it is read as YAML.
CUST_LABEL = "mainbus.hardstaq.com/dashboard"
if LV:
    cust_tpl = gf.get("extraContainers") or ""
    cust_cs = yaml.safe_load(re.sub(r"\{\{-?[^}]*\}\}", "TPL",
                                    re.sub(r"(?m)^\s*\{\{-[^}]*\}\}\s*\n", "", cust_tpl))) or []
    cust = next((c for c in cust_cs if c.get("name") == "grafana-sc-customer-dashboards"), {})
    cust_env = {e["name"]: e.get("value") for e in cust.get("env", [])}
    cust_dir = cust_env.get("FOLDER", "")
    plat_dir = gf_dash.get("folder", "/tmp/dashboards")
    check(len(cust_cs) == 1
          and "{{- with .Values.sidecar.image }}" in cust_tpl and "{{ .repository }}:{{ .tag }}" in cust_tpl
          and "toYaml .Values.sidecar.resources" in cust_tpl and "toYaml .Values.sidecar.securityContext" in cust_tpl,
          "customer dashboards: one extra container, the chart's sidecar image, resources and security context")
    check(cust_env.get("LABEL") == CUST_LABEL and cust_env.get("LABEL_VALUE") == "true"
          and cust_env.get("NAMESPACE") == "ALL" and cust_env.get("RESOURCE") == "configmap"
          and cust_env.get("FOLDER_PER_NAMESPACE") == "true" and cust_env.get("FOLDER_ANNOTATION") == "grafana_folder"
          and cust_env.get("HEALTH_PORT") not in (None, "8080")
          and not {"REQ_URL", "REQ_USERNAME", "REQ_PASSWORD"} & set(cust_env)
          and not [e for e in cust.get("env", []) if "valueFrom" in e],
          f"customer dashboards: ConfigMaps labelled {CUST_LABEL}=true in every namespace, a folder per namespace, "
          "no reload call and no admin password")
    check(cust_dir and not (cust_dir + "/").startswith(plat_dir + "/") and not (plat_dir + "/").startswith(cust_dir + "/")
          and cust.get("volumeMounts") == [{"name": "customer-dashboards", "mountPath": cust_dir}]
          and gf.get("extraVolumes") == [{"name": "customer-dashboards", "emptyDir": {}}]
          and gf.get("extraVolumeMounts") == [{"name": "customer-dashboards", "mountPath": cust_dir, "readOnly": True}],
          f"customer dashboards: the sidecar mounts only its own volume ({cust_dir}), apart from the platform's "
          f"({plat_dir}); Grafana reads it read-only")
    cust_prov = [p for f in (gf.get("dashboardProviders") or {}).values() for p in f.get("providers", [])]
    check(len(cust_prov) == 1 and cust_prov[0].get("options", {}).get("path") == cust_dir
          and cust_prov[0].get("options", {}).get("foldersFromFilesStructure") is True
          and cust_prov[0].get("allowUiUpdates") is False and cust_prov[0].get("orgId") == 1
          and cust_prov[0].get("name") != gf_dash.get("provider", {}).get("name", "sidecarProvider"),
          "customer dashboards: a provider of their own, folders from the files, read-only, in the one organisation")
monitoring_rbac = {(d["kind"], d["metadata"]["name"]): d
              for d in yaml.safe_load_all((ROOT / "platform/monitoring-metrics/rbac.yaml").read_text()) if d}
cust_cr = monitoring_rbac.get(("ClusterRole", "grafana-customer-dashboards"), {})
cust_crb = monitoring_rbac.get(("ClusterRoleBinding", "grafana-customer-dashboards"), {})
check(cust_cr.get("rules") == [{"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get", "list", "watch"]}]
      and cust_crb.get("roleRef", {}).get("name") == "grafana-customer-dashboards"
      and cust_crb.get("subjects") == [{"kind": "ServiceAccount", "name": "grafana",
                                        "namespace": monitoring_hr["metadata"]["namespace"]}],
      "customer dashboards: Grafana may read ConfigMaps in every namespace (ClusterRole grafana-customer-dashboards), "
      "nothing else")
cust_vap = next((d for d in yaml.safe_load_all((ROOT / "platform/customer-namespaces/policy/dashboards.yaml")
                                               .read_text()) if d and d.get("kind") == "ValidatingAdmissionPolicy"), {})
cust_vars = {v["name"]: v["expression"] for v in cust_vap.get("spec", {}).get("variables", [])}
cust_ds = set(re.findall(r"'([^']*)'", cust_vars.get("datasources", "")))
if LV:
    prov_ds = ({gf["sidecar"]["datasources"].get("uid", "prometheus"),
                (gf["sidecar"]["datasources"].get("alertmanager") or {}).get("uid", "alertmanager")}
               | {d.get("uid") for d in gf.get("additionalDataSources", [])})
    check(prov_ds <= cust_ds and len(cust_ds) <= len(prov_ds) + 5,
          f"customer dashboards: the policy allows the provisioned datasources' uids {sorted(prov_ds)} "
          "and Grafana's built-in ones, nothing more")
cust_match = " ".join(c["expression"] for c in cust_vap.get("spec", {}).get("matchConditions", []))
cust_val = " ".join(v["expression"] for v in cust_vap.get("spec", {}).get("validations", []))
if LV:
    check(f"'{CUST_LABEL}' in object.metadata.labels" in cust_match
          and f"object.metadata.annotations['{cust_env.get('FOLDER_ANNOTATION')}']" in cust_val
          and "object.metadata.namespace + '-'" in cust_val and "!has(object.binaryData)" in cust_val
          and "k.endsWith('.json')" in cust_val,
          "customer dashboards: the policy judges the sidecar's label and folder annotation, uids by namespace, "
          "keys and binaryData")
cust_labelled = [f"{shown(f)}" for f in sorted((ROOT / "platform").rglob("*.yaml"))
                 for d in yaml.load_all(f.read_text(), Loader=TaggedLoader)
                 if isinstance(d, dict) and CUST_LABEL in ((d.get("metadata") or {}).get("labels") or {})]
check(not cust_labelled and CUST_LABEL not in json.dumps(dash_k),
      f"customer dashboards: no platform manifest carries {CUST_LABEL} (the platform's use grafana_dashboard) "
      f"{cust_labelled or ''}")


def dash_datasources(node):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "datasource":
                yield v
            else:
                yield from dash_datasources(v)
    elif isinstance(node, list):
        for v in node:
            yield from dash_datasources(v)


def dash_panels(ps):
    for p in ps:
        yield p
        yield from dash_panels(p.get("panels") or [])


dash_uids = []
for f in dash_files:
    text = f.read_text()
    d = json.loads(text)
    dash_uids.append(d.get("uid"))
    check(d.get("uid") == f"mainbus-{f.stem}" and "mainbus" in d.get("tags", []) and d.get("editable") is False,
          f"dashboards: {f.name} has uid mainbus-{f.stem}, the tag mainbus, and is read-only")
    bad_ds = [ds for ds in dash_datasources(d)
              if ds not in (MONITORING_DS, LOGS_DS)
              and not (isinstance(ds, dict) and ds.get("uid") in GRAFANA_BUILTIN_DS)]
    check(not bad_ds and not [v for v in d.get("templating", {}).get("list", []) if v.get("type") == "datasource"],
          f"dashboards: {f.name} queries Prometheus (uid prometheus) and Loki (uid loki) only, no datasource "
          f"variable {bad_ds[:3] or ''}")
    check("${" not in text and not re.search("[\u2013\u2014]", text),
          f"dashboards: {f.name} has no ${{...}} and no en or em dashes")
check(len(dash_uids) == len(set(dash_uids)), f"dashboards: uids are unique {dash_uids}")

# The platform database degraded: the instance status at the top of its dashboard counts
# ready instances against spec.instances (kube-state-metrics' custom
# resource state), not against what reports: a Pending instance exports
# nothing (platform/monitoring-metrics/README.md, "the platform database degraded").
ref_dash = json.loads((DASH / "db.json").read_text()) if (DASH / "db.json").exists() else {"panels": []}
ref_top = {p.get("title"): p for p in ref_dash["panels"] if p.get("gridPos", {}).get("y") == 0}
ref_ready = ref_top.get("Instances ready", {})
ref_ready_expr = " ".join(t.get("expr", "") for t in ref_ready.get("targets", []))
ref_steps = ref_ready.get("fieldConfig", {}).get("defaults", {}).get("thresholds", {}).get("steps", [])
check(ref_ready.get("type") == "stat"
      and "kube_cnpg_cluster_spec_instances" in ref_ready_expr
      and "kube_cnpg_cluster_status_ready_instances" in ref_ready_expr and "or vector(0)" in ref_ready_expr
      and [s.get("color") for s in ref_steps] == ["red", "orange", "green"] and ref_steps[-1].get("value") == 1,
      "dashboards: the platform database shows Instances ready X / Y at the top, ready against spec.instances, "
      "red, orange from half, green at all")
ref_state = ref_top.get("State", {})
ref_state_texts = {r.get("text") for m in ref_state.get("fieldConfig", {}).get("defaults", {}).get("mappings", [])
                   for r in ([m["options"].get("result", {})] if "result" in m.get("options", {})
                             else m.get("options", {}).values())}
check(ref_state.get("type") == "stat" and {"Healthy", "Degraded", "Down"} <= ref_state_texts,
      "dashboards: the platform database's State panel says Healthy, Degraded or Down")
ref_pods_expr = " ".join(t.get("expr", "") for t in ref_top.get("Instance pods", {}).get("targets", []))
check("kube_pod_status_phase" in ref_pods_expr and "or on (pod)" in ref_pods_expr,
      "dashboards: the platform database lists instance pods from their phase, so a Pending one (no Ready condition) shows")

# The metrics those panels read: kube-state-metrics' custom resource state
# for the Cluster, with list and watch on clusters and nothing more.
ksm = monitoring_hr["spec"]["values"]["kube-state-metrics"]
crs = (ksm.get("customResourceState") or {})
crs_res = [r for r in (crs.get("config") or {}).get("spec", {}).get("resources", [])
           if r.get("groupVersionKind") == {"group": "postgresql.cnpg.io", "version": "v1", "kind": "Cluster"}]
crs_metrics = {f"{r.get('metricNamePrefix')}_{m['name']}": m["each"] for r in crs_res for m in r.get("metrics", [])}
check(crs.get("enabled") is True and len(crs_res) == 1
      and crs_res[0].get("labelsFromPath") == {"namespace": ["metadata", "namespace"], "cluster": ["metadata", "name"]}
      and crs_metrics.get("kube_cnpg_cluster_spec_instances", {}).get("gauge", {}).get("path") == ["spec", "instances"]
      and crs_metrics.get("kube_cnpg_cluster_status_ready_instances", {}).get("gauge", {}).get("path")
      == ["status", "readyInstances"]
      and crs_metrics.get("kube_cnpg_cluster_info", {}).get("type") == "Info",
      "dashboards: kube-state-metrics exports the Cluster's spec.instances, status.readyInstances and phase")
used_crs = set(re.findall(r"kube_cnpg_cluster_\w+", json.dumps(ref_dash)))
check(used_crs and used_crs <= set(crs_metrics), f"dashboards: the platform database reads only exported Cluster metrics {used_crs}")
check(ksm.get("rbac", {}).get("extraRules") == [{"apiGroups": [g], "resources": [r], "verbs": ["list", "watch"]}
                                                for g, r in (("postgresql.cnpg.io", "clusters"), ("longhorn.io", "volumes"),
                                                             # The customer backups (ADR-0045).
                                                             ("longhorn.io", "backups"), ("postgresql.cnpg.io", "backups"),
                                                             ("barmancloud.cnpg.io", "objectstores"),
                                                             ("snapshot.storage.k8s.io", "volumesnapshots"))],
      "dashboards: kube-state-metrics may list and watch Clusters, Longhorn Volumes and, for the customer backups, "
      "Longhorn and CNPG Backups, ObjectStores and VolumeSnapshots, nothing else extra")

# The platform database's instances are scraped by a Kustomization of their own, after
# the monitoring stack's CRDs, so the platform database (and everything that waits for it) never waits
# for monitoring.
for env in ENVS:
    rm = substituted(FLUX / f"{env}/db-monitoring.yaml")[0] \
        if (FLUX / f"{env}/db-monitoring.yaml").exists() else {"spec": {}}
    check(rm["spec"].get("path") == "./platform/db/monitoring"
          and {d["name"] for d in rm["spec"].get("dependsOn", [])} >= {"monitoring-metrics"}
          and "monitoring-metrics" not in {d["name"] for d in cluster_spec(env, "db").get("dependsOn", [])},
          f"{env}: db-monitoring applies the platform database's PodMonitor after monitoring-metrics; db does not wait for monitoring")
check("podmonitor.yaml" in yaml.safe_load((ROOT / "platform/db/monitoring/kustomization.yaml").read_text())
      ["resources"] if (ROOT / "platform/db/monitoring/kustomization.yaml").exists() else False,
      "db-monitoring: the PodMonitor of the instances")

# authentik under load (platform/authentik/README.md, "Under load: what to
# read"): authentik's Pooler is scraped the way CloudNativePG's docs say (a
# PodMonitor on cnpg.io/poolerName, port metrics, not the deprecated
# enablePodMonitor), and the dashboard is exactly what its generator writes,
# so the max_db_connections line it draws is the Pooler's.
_dbmon = ROOT / "platform/db/monitoring"
_pool_pm = [d for d in yaml.safe_load_all((_dbmon / "podmonitor-pooler-authentik.yaml").read_text())
            if d and d.get("kind") == "PodMonitor"] if (_dbmon / "podmonitor-pooler-authentik.yaml").exists() else []
_pooler = next((d for d in yaml.safe_load_all((ROOT / "platform/db/pooler-authentik.yaml").read_text())
                if d and d.get("kind") == "Pooler"), {})
check("podmonitor-pooler-authentik.yaml" in yaml.safe_load((_dbmon / "kustomization.yaml").read_text())["resources"]
      and len(_pool_pm) == 1 and _pool_pm[0]["metadata"] == {"name": _pooler["metadata"]["name"],
                                                             "namespace": "mainbus-db"}
      and _pool_pm[0]["spec"] == {"selector": {"matchLabels": {"cnpg.io/poolerName": _pooler["metadata"]["name"]}},
                                  "podMetricsEndpoints": [{"port": "metrics"}]}
      and not (_pooler["spec"].get("monitoring") or {}).get("enablePodMonitor"),
      "db-monitoring: a PodMonitor scrapes authentik's Pooler on its metrics port (cnpg.io/poolerName); "
      "the Pooler's deprecated enablePodMonitor stays off")
_akl_spec = importlib.util.spec_from_file_location("mainbus_dashboard_authentik_load",
                                                   ROOT / "scripts/dashboard-authentik-load.py")
_akl = importlib.util.module_from_spec(_akl_spec)
_akl_spec.loader.exec_module(_akl)
_akl_file = DASH / "authentik-load.json"
check(_akl_file.exists() and _akl_file.read_text() == _akl.render(),
      "dashboards: authentik-load.json is what scripts/dashboard-authentik-load.py writes (run it and commit)")
_akl_text = _akl_file.read_text() if _akl_file.exists() else ""
_akl_maxdb = _pooler["spec"]["pgbouncer"]["parameters"]["max_db_connections"]
check(f"vector({_akl_maxdb})" in _akl_text and f"vector({_akl.scrape_timeout()})" in _akl_text
      and all(m in _akl_text for m in (
          "django_http_requests_latency_seconds_by_view_method_bucket",
          "django_http_responses_total_by_status_view_method_total", "authentik_flows_execution_stage_time_bucket",
          "authentik_policies_engine_time_total_seconds_bucket", "django_db_query_duration_seconds_bucket",
          "django_db_execute_total", "django_db_new_connections_total", "django_db_errors_total",
          "cnpg_pgbouncer_pools_cl_waiting", "cnpg_pgbouncer_pools_maxwait", "cnpg_pgbouncer_pools_maxwait_us",
          "cnpg_pgbouncer_pools_sv_active", "cnpg_pgbouncer_pools_sv_idle", "scrape_duration_seconds",
          "container_cpu_usage_seconds_total", "container_cpu_cfs_throttled_periods_total",
          "container_memory_working_set_bytes", "kube_pod_container_status_restarts_total", "prober_probe_total",
          "cnpg_backends_total")),
      f"dashboards: authentik under load reads authentik, Django, the Pooler, the kubelet, the platform "
      f"database and the scrapes, and draws max_db_connections {_akl_maxdb} from pooler-authentik.yaml and the "
      f"scrape timeout from authentik's ServiceMonitors")
# The component dashboards (scripts/dashboard-components.py): each file is
# exactly what the generator writes, and the Loki datasource their logs
# panels name is the one Grafana provisions.
_dc_spec = importlib.util.spec_from_file_location("mainbus_dashboard_components",
                                                  ROOT / "scripts/dashboard-components.py")
_dc = importlib.util.module_from_spec(_dc_spec)
_dc_spec.loader.exec_module(_dc)
_dc_out = _dc.rendered()
_dc_stale = sorted(n for n, t in _dc_out.items() if not (DASH / n).exists() or (DASH / n).read_text() != t)
check(not _dc_stale,
      f"dashboards: the component dashboards are what scripts/dashboard-components.py writes (run it and commit) "
      f"{_dc_stale or ''}")
_loki_ds = [s for s in monitoring_hr["spec"]["values"]["grafana"].get("additionalDataSources", [])
            if s.get("type") == "loki"]
check([{"type": s["type"], "uid": s.get("uid")} for s in _loki_ds] == [LOGS_DS],
      f"dashboards: Grafana provisions one Loki datasource with uid {LOGS_DS['uid']}, the one the dashboards name")
# Cheap to open (platform/monitoring-metrics/README.md, "Dashboards"): one
# hour by default, and no Loki query outside a logs panel without an
# interval Grafana sizes ($__auto) or the range itself.
for _n, _t in _dc_out.items():
    _d = json.loads(_t)
    _lq = [t["expr"] for p in dash_panels(_d["panels"]) for t in p.get("targets", [])
           if (t.get("datasource") or {}).get("type") == "loki" and p.get("type") != "logs"]
    check(_d["time"] == {"from": "now-1h", "to": "now"}
          and all("[$__auto]" in e or "[$__range]" in e for e in _lq),
          f"dashboards: {_n} opens on the last hour, its Loki metric queries on $__auto or $__range")
# <<< monitoring dashboards <<<

# >>> groups 1B: grafana-network >>>
# Who has Grafana, what a Viewer may do there, the data source filter that is
# Grafana's only way to Loki and Prometheus, and who may reach Loki,
# Prometheus and Alertmanager
# (platform/monitoring-metrics/README.md). Owned by the package
# groups-grafana-network: nothing else edits it.
import itertools

_GN_MM = ROOT / "platform/monitoring-metrics"
_GN_README = (_GN_MM / "README.md").read_text()
_GN_GRAFANA = _lq_values("platform/monitoring-metrics/helmrelease.yaml")["grafana"]
_GN_INI = _GN_GRAFANA.get("grafana.ini") or {}

# --- The role mapping -------------------------------------------------------
# Grafana evaluates role_attribute_path with JMESPath (go-jmespath) on the
# token's claims, and with role_attribute_strict a person it gives no role is
# refused: a mistake in the expression refuses everybody, customer admins and
# the operator included. The expression is therefore held to one form, exact
# group names joined by ||, each giving a role with &&, no pattern, no
# parentheses, and evaluated here for every combination of the groups a
# person can have. The evaluator is JMESPath's own semantics for that form
# (&& binds tighter than ||, contains() is the membership of an element, a
# false left of || falls to the right); it was compared with go-jmespath
# (Grafana's library) and Python's jmespath for all 256 combinations of the
# eight names below, and agrees.
_GN_ROLE = (_GN_INI.get("auth.generic_oauth") or {}).get("role_attribute_path", "")
_GN_CLAUSE = re.compile(r"contains\(groups\[\*\], '([a-z0-9-]+)'\) && '(Admin|Viewer)'")


def _gn_parse(expr):
    """The (group, role) clauses of an expression in the one allowed form, or None."""
    out = []
    for part in " ".join(str(expr).split()).split(" || "):
        m = _GN_CLAUSE.fullmatch(part.strip())
        if not m:
            return None
        out.append(m.groups())
    return out


def _gn_role(expr, groups):
    """The role Grafana gives a token with these groups, None when it gives none (strict: refused)."""
    clauses = _gn_parse(expr)
    return next((role for name, role in clauses if name in groups), None) if clauses else "UNPARSED"


_GN_NAMES = ["mainbus-admins", "mainbus-viewers", "mainbus-vpn-users", "customer-admins", "customer-developers",
             "customer-viewers", "customer-ssh-users", "customer-developers-x"]
# mainbus-admins
# Admin (the claim carries it for the operator only); customer-admins,
# customer-developers and customer-viewers Viewer; everything else no Grafana,
# mainbus-vpn-users, mainbus-viewers (operator only) and every hand-made group
# included, and a name that only contains one of the three is not that group.
_GN_VIEWER_GROUPS = {"customer-admins", "customer-developers", "customer-viewers"}


def _gn_expected(groups):
    return "Admin" if "mainbus-admins" in groups else "Viewer" if _GN_VIEWER_GROUPS & set(groups) else None


_gn_combos = [set(c) for k in range(len(_GN_NAMES) + 1) for c in itertools.combinations(_GN_NAMES, k)]
_gn_wrong = [sorted(c) for c in _gn_combos if _gn_role(_GN_ROLE, c) != _gn_expected(c)]
check(_gn_parse(_GN_ROLE) is not None and not _gn_wrong and len(_gn_combos) == 256,
      f"Grafana: role_attribute_path gives Admin to mainbus-admins and Viewer to customer-admins, customer-developers"
      f" and customer-viewers, and no role to anyone else, for all {len(_gn_combos)} combinations of {_GN_NAMES}"
      f" (in the one form: exact names, ||, &&) {_gn_wrong[:3] or ''}")
check(_GN_INI.get("auth.generic_oauth", {}).get("role_attribute_strict") is True
      and "mainbus-vpn-users" not in _GN_ROLE and "starts_with" not in _GN_ROLE and "Editor" not in _GN_ROLE
      and "GrafanaAdmin" not in _GN_ROLE and "(" not in _GN_ROLE.replace("contains(", "").replace("[*])", ""),
      "Grafana: the role mapping is strict, never names mainbus-vpn-users (a person with that alone has no Grafana),"
      " never gives Editor or Grafana Admin, and has no pattern and no parentheses but contains()")
# The three names reach the token: the claim passes every group that is not mainbus-*, and a
# mainbus-* group only for the operator (platform/authentik/blueprints/claims.yaml).
check(not [n for n in _GN_VIEWER_GROUPS if n.startswith("mainbus-")],
      "Grafana: the groups that give Viewer are customer-*, which the groups claim passes for everyone")
# The check refuses what it must.
_gn_bad = {
    "a pattern": "contains(groups[*], 'mainbus-admins') && 'Admin' || starts_with(groups[0], 'customer-') && 'Viewer'",
    "parentheses": "(contains(groups[*], 'mainbus-admins') && 'Admin') || contains(groups[*], 'customer-viewers') && 'Viewer'",
    "Editor": "contains(groups[*], 'mainbus-admins') && 'Admin' || contains(groups[*], 'customer-developers') && 'Editor'",
    "no default": "contains(groups[*], 'mainbus-admins') && 'Admin' || 'Viewer'",
}
check(all(_gn_parse(e) is None for e in _gn_bad.values())
      and _gn_role(_GN_ROLE.replace("'customer-viewers'", "'customer-viewer'"), {"customer-viewers"}) is None
      and _gn_role(_GN_ROLE.replace(" || contains(groups[*], 'customer-developers') && 'Viewer'", ""),
                   {"customer-developers"}) is None
      and _gn_role(_GN_ROLE.replace("'Admin'", "'Viewer'"), {"mainbus-admins"}) == "Viewer",
      "Grafana: the role check refuses a pattern, parentheses, Editor and a default role, and sees a misspelt, a"
      " missing and a changed clause")

# --- Explore for Viewers ----------------------------------------------------
check((_GN_INI.get("users") or {}) == {"viewers_can_edit": True},
      "Grafana: [users] holds viewers_can_edit = true and nothing else: Explore for every Viewer"
      f" ({_GN_INI.get('users')!r})")
_gn_explore = _GN_README.split("## Explore for Viewers", 1)[-1].split("\n## ", 1)[0] if "## Explore for Viewers" in _GN_README else ""
check(all(w in _gn_explore for w in ("viewers_can_edit", "datasources:explore", "every Viewer", "deprecated", "cannot be saved",
                                    "Editor", "never", "contact points", "removes the key", "mainbus-viewers")),
      "monitoring-metrics README: \"Explore for Viewers\" says what viewers_can_edit grants (Explore over every data"
      " source for every Viewer, edits that cannot be saved), that it is deprecated and what to do when Grafana"
      " removes it, and that Editor is never used")
check("viewers_can_edit` stays absent" not in _GN_README and "refuses the key until then" not in _GN_README,
      "monitoring-metrics README: no longer says that viewers_can_edit stays absent")

# --- The data source filter -------------------------------------------------
_GN_FD = _GN_MM / "datasource-filter"
_gn_conf = (_GN_FD / "nginx.conf").read_text()


def _gn_map(name):
    """The patterns of one allow map of nginx.conf, as Python regexes (nginx's \z is Python's \Z)."""
    m = re.search(r'map "\$request_method \$uri" \$' + name + r" \{\n(.*?)\n    \}", _gn_conf, re.S)
    body = m.group(1) if m else ""
    pats = re.findall(r'^\s*"~(\^[^"]+)" 1;$', body, re.M)
    return pats, body, [re.compile(p.replace(r"\z", r"\Z")) for p in pats]


_gn_loki_pats, _gn_loki_body, _gn_loki = _gn_map("loki_allowed")
_gn_prom_pats, _gn_prom_body, _gn_prom = _gn_map("prometheus_allowed")


def _gn_allowed(rules, method, path):
    return any(r.search(f"{method} {path}") for r in rules)


_GN_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]
_GN_LOKI_READ = ["/loki/api/v1/query", "/loki/api/v1/query_range", "/loki/api/v1/labels", "/loki/api/v1/series",
                 "/loki/api/v1/label/namespace/values", "/loki/api/v1/label/detected_level/values",
                 "/loki/api/v1/index/stats", "/loki/api/v1/index/volume", "/loki/api/v1/index/volume_range",
                 "/loki/api/v1/detected_fields", "/loki/api/v1/detected_labels",
                 "/loki/api/v1/detected_field/msg/values", "/loki/api/v1/patterns", "/loki/api/v1/format_query",
                 "/loki/api/v1/status/buildinfo", "/loki/api/v1/drilldown-limits"]
_GN_LOKI_NOT = ["/ingester/shutdown", "/ingester/prepare_shutdown", "/ingester/flush_shutdown", "/flush", "/config",
                "/ring", "/ready", "/metrics", "/memberlist", "/debug/pprof/heap", "/debug/pprof/profile",
                "/compactor/ring", "/distributor/ring", "/ruler/ring", "/loki/api/v1/delete", "/loki/api/v1/push",
                "/loki/api/v1/rules", "/loki/api/v1/", "/loki/api/v1", "/", "/loki/api/v1/labels/../../../config",
                "/loki/api/v1/label//values", "/loki/api/v1/label/a/b/values", "/loki/api/v1/label/a b/values",
                "/loki/api/v1/query\n", "/loki/api/v1/labels\n/config", "/LOKI/api/v1/query", "/loki/api/v1/query/",
                "/loki/api/v1/label/x/../../config/values", "/loki/api/v1/index/shards", "/loki/api/v1/tail/x"]
_GN_PROM_READ = ["/api/v1/query", "/api/v1/query_range", "/api/v1/query_exemplars", "/api/v1/series", "/api/v1/labels",
                 "/api/v1/label/job/values", "/api/v1/label/__name__/values", "/api/v1/metadata", "/api/v1/rules",
                 "/api/v1/alerts", "/api/v1/format_query", "/api/v1/status/buildinfo"]
_GN_PROM_NOT = ["/-/quit", "/-/reload", "/-/healthy", "/-/ready", "/api/v1/admin/tsdb/delete_series",
                "/api/v1/admin/tsdb/snapshot", "/api/v1/admin/tsdb/clean_tombstones", "/api/v1/status/config",
                "/api/v1/status/flags", "/api/v1/status/tsdb", "/api/v1/targets", "/api/v1/write", "/api/v1/otlp/v1/metrics",
                "/debug/pprof/heap", "/debug/pprof/profile", "/metrics", "/graph", "/", "/api/v1/", "/api/v1/query\n",
                "/api/v1/label/a b/values", "/api/v1/label//values", "/api/v1/label/a/b/values", "/API/v1/query",
                "/api/v1/query/", "/api/v1/query/../../-/quit"]
_gn_loki_wrong = ([f"{m} {p}" for m in ("GET", "POST") for p in _GN_LOKI_READ if not _gn_allowed(_gn_loki, m, p)]
                  + [f"{m} {p}" for m in _GN_METHODS for p in _GN_LOKI_NOT if _gn_allowed(_gn_loki, m, p)]
                  + [f"{m} {p}" for m in _GN_METHODS if m not in ("GET", "POST") for p in _GN_LOKI_READ
                     if _gn_allowed(_gn_loki, m, p)]
                  + [f"{m} /loki/api/v1/tail" for m in _GN_METHODS if _gn_allowed(_gn_loki, m, "/loki/api/v1/tail") != (m == "GET")])
_gn_prom_wrong = ([f"{m} {p}" for m in ("GET", "POST") for p in _GN_PROM_READ if not _gn_allowed(_gn_prom, m, p)]
                  + [f"{m} {p}" for m in _GN_METHODS for p in _GN_PROM_NOT if _gn_allowed(_gn_prom, m, p)]
                  + [f"{m} {p}" for m in _GN_METHODS if m not in ("GET", "POST") for p in _GN_PROM_READ
                     if _gn_allowed(_gn_prom, m, p)])
check(len(_gn_loki) >= 4 and not _gn_loki_wrong,
      f"data source filter: nginx.conf lets through the read endpoints of Loki that Grafana uses by GET and POST (the"
      f" live tail by GET only) and refuses /ingester/*, /flush, /config, /ring, /debug/*, delete, push and every"
      f" other path, and every other method {_gn_loki_wrong[:4] or ''}")
check(len(_gn_prom) >= 2 and not _gn_prom_wrong,
      f"data source filter: nginx.conf lets through the read endpoints of Prometheus that Grafana uses by GET and"
      f" POST and refuses /-/*, /api/v1/admin/*, /debug/*, /metrics, the status config and flags, targets and every"
      f" other path, and every other method {_gn_prom_wrong[:4] or ''}")
# The lists themselves are pinned: a path added to either is a decision (what Grafana needs, and that the path
# cannot damage the upstream), made here and in the README table, not an edit of nginx.conf alone.
_GN_LOKI_PATS = [
    r"^(GET|POST) /loki/api/v1/(query|query_range|labels|series|patterns|format_query|status/buildinfo|drilldown-limits)\z",
    r"^(GET|POST) /loki/api/v1/index/(stats|volume|volume_range)\z",
    r"^(GET|POST) /loki/api/v1/(detected_fields|detected_labels)\z",
    r"^(GET|POST) /loki/api/v1/(label|detected_field)/[A-Za-z0-9_.:-]+/values\z",
    r"^GET /loki/api/v1/tail\z"]
_GN_PROM_PATS = [
    r"^(GET|POST) /api/v1/(query|query_range|query_exemplars|series|labels|metadata|rules|alerts|format_query|status/buildinfo)\z",
    r"^(GET|POST) /api/v1/label/[A-Za-z0-9_.:-]+/values\z"]
check(_gn_loki_pats == _GN_LOKI_PATS and _gn_prom_pats == _GN_PROM_PATS,
      "data source filter: the allowed patterns are exactly the pinned lists of tests/render/validate.py (README, \"The data"
      f" source filter\"): a path added to nginx.conf is a decision made in both {_gn_loki_pats != _GN_LOKI_PATS and _gn_loki_pats or ''}"
      f" {_gn_prom_pats != _GN_PROM_PATS and _gn_prom_pats or ''}")
check(all(p.endswith(r"\z") for p in _gn_loki_pats + _gn_prom_pats)
      and re.search(r"map \"\$request_method \$uri\" \$loki_allowed \{\n\s*default 0;", _gn_conf)
      and re.search(r"map \"\$request_method \$uri\" \$prometheus_allowed \{\n\s*default 0;", _gn_conf),
      "data source filter: every allowed pattern ends in \\z (PCRE's $ also matches before a final newline), each"
      " map's default is refuse")
_gn_servers = re.findall(r"server \{\n\s*listen (\d+);(.*?)\n    \}\n", _gn_conf, re.S)
_gn_listens = [int(p) for p, _ in _gn_servers]
_gn_proxy = re.findall(r"proxy_pass (\S+);", _gn_conf)
check(_gn_listens == [3100, 9090, 8081]
      and _gn_proxy == ["http://$loki_upstream$uri$is_args$args"] * 2 + ["http://$prometheus_upstream$uri$is_args$args"]
      and re.search(r"set \$loki_upstream loki\.mainbus-monitoring\.svc\.cluster\.local:3100;", _gn_conf)
      and re.search(r"set \$prometheus_upstream monitoring-prometheus\.mainbus-monitoring\.svc\.cluster\.local:9090;",
                    _gn_conf)
      and "resolver rke2-coredns-rke2-coredns.kube-system.svc.cluster.local" in _gn_conf,
      f"data source filter: nginx serves 3100 (Loki), 9090 (Prometheus) and 8081 (probes) and forwards the path it"
      f" judged ($uri, normalised), to the Service of Loki and of Prometheus, resolved per request {_gn_listens}")
check(all(re.search(r"if \(\$%s = 0\) \{\n\s*return 403;" % v, blk) for v, blk in
          (("loki_allowed", _gn_servers[0][1]), ("prometheus_allowed", _gn_servers[1][1]))),
      "data source filter: each location answers 403 where the map says refuse, before the proxy")
# Ports: the Service, the container, the policy and the data sources agree.
_gn_docs = {(d["kind"], d["metadata"]["name"]): d for f in ("deployment.yaml", "networkpolicy.yaml")
            for d in yaml.safe_load_all((_GN_FD / f).read_text()) if d}
_gn_dep = _gn_docs.get(("Deployment", "datasource-filter"), {"spec": {"template": {"spec": {"containers": [{}]}}}})
_gn_pod = _gn_dep["spec"]["template"]["spec"]
_gn_ctr = _gn_pod["containers"][0]
_gn_svc = _gn_docs.get(("Service", "datasource-filter"), {"spec": {}})
_gn_np = _gn_docs.get(("NetworkPolicy", "mainbus-datasource-filter"), {"spec": {}})
_gn_release = release
_gn_image = ((_gn_release.get("monitoring") or {}).get("datasource_filter") or {}).get("image")
check(_gn_image and _gn_ctr.get("image") == _gn_image and "@sha256:" in _gn_image and len(_gn_pod["containers"]) == 1
      and not _gn_pod.get("initContainers"),
      f"data source filter: the Deployment runs exactly the release file's image, by digest, one container"
      f" ({_gn_ctr.get('image')} against {_gn_image})")
_gn_sc, _gn_psc = _gn_ctr.get("securityContext") or {}, _gn_pod.get("securityContext") or {}
check(_gn_sc.get("readOnlyRootFilesystem") is True and _gn_sc.get("allowPrivilegeEscalation") is False
      and _gn_sc.get("capabilities") == {"drop": ["ALL"]} and _gn_psc.get("runAsNonRoot") is True
      and (_gn_psc.get("seccompProfile") or {}).get("type") == "RuntimeDefault"
      and _gn_pod.get("automountServiceAccountToken") is False and not _gn_pod.get("hostNetwork")
      and (_gn_ctr.get("resources") or {}).get("requests", {}).get("memory") and (_gn_ctr["resources"].get("limits") or {}).get("memory"),
      "data source filter: non-root, read-only root file system, no capabilities, RuntimeDefault seccomp, no"
      " service account token, requests and a memory limit")
check(_gn_dep["spec"].get("replicas", 1) >= 2 and _gn_docs.get(("PodDisruptionBudget", "datasource-filter"), {})
      .get("spec", {}).get("minAvailable") == 1,
      "data source filter: two replicas and a PodDisruptionBudget that keeps one (one node's maintenance must not"
      " blind every dashboard)")
_gn_ports = {p["name"]: p["containerPort"] for p in _gn_ctr.get("ports", [])}
check(_gn_ports == {"loki": 3100, "prometheus": 9090, "health": 8081}
      and {p["name"]: (p["port"], p["targetPort"]) for p in _gn_svc["spec"].get("ports", [])}
      == {"loki": (3100, "loki"), "prometheus": (9090, "prometheus")}
      and (_gn_svc["spec"].get("sessionAffinity"), (_gn_svc["spec"].get("sessionAffinityConfig") or {}).get("clientIP"))
      == ("ClientIP", {"timeoutSeconds": 10800}),
      "data source filter: the Service has the ports the data sources had (3100, 9090), not the probe port, and"
      " keeps a Grafana pod on one filter pod as monitoring-prometheus keeps it on one replica")
check(_gn_ctr.get("readinessProbe", {}).get("httpGet", {}).get("port") == "health"
      and _gn_ctr.get("livenessProbe", {}).get("httpGet", {}).get("port") == "health",
      "data source filter: the probes use the port no Service names")
_gn_kust = yaml.safe_load((_GN_FD / "kustomization.yaml").read_text())
_gn_gen = (_gn_kust.get("configMapGenerator") or [{}])[0]
check(_gn_kust.get("resources") == ["deployment.yaml", "networkpolicy.yaml"] and _gn_gen.get("name") == "datasource-filter-config"
      and _gn_gen.get("files") == ["nginx.conf"] and not _gn_gen.get("options", {}).get("disableNameSuffixHash")
      and _gn_gen["options"]["annotations"] == {"kustomize.toolkit.fluxcd.io/substitute": "disabled"}
      and [v for v in _gn_pod["volumes"] if v["name"] == "config"][0]["configMap"]["name"] == "datasource-filter-config"
      and "datasource-filter" in yaml.safe_load((_GN_MM / "kustomization.yaml").read_text())["resources"],
      "data source filter: nginx.conf is a ConfigMap whose name carries its hash (a change rolls the pods), not"
      " Flux-substituted, and the monitoring-metrics Kustomization includes the directory")
_gn_ing = (_gn_np["spec"].get("ingress") or [{}])
_gn_egr = _gn_np["spec"].get("egress") or []
check(_gn_np["spec"].get("policyTypes") == ["Ingress", "Egress"]
      and [(p["podSelector"]["matchLabels"], [x["port"] for x in r["ports"]]) for r in _gn_ing for p in r["from"]]
      == [({"app.kubernetes.io/name": "grafana", "app.kubernetes.io/instance": "kube-prometheus-stack"}, [3100, 9090])]
      and sorted(sorted(x["port"] for x in r["ports"]) for r in _gn_egr) == [[53, 53], [3100], [9090]],
      "data source filter: its NetworkPolicy admits Grafana's pods on 3100 and 9090 and nothing else, and lets it"
      " reach CoreDNS, Loki (3100) and Prometheus (9090) only")
# Grafana's data sources point at the filter, and only Alertmanager's stays direct.
_gn_ds_url = _GN_GRAFANA["sidecar"]["datasources"].get("url")
_gn_loki_ds = [d for d in _GN_GRAFANA.get("additionalDataSources", []) if d.get("type") == "loki"]
check(_gn_ds_url == "http://datasource-filter.mainbus-monitoring.svc:9090/"
      and [d.get("url") for d in _gn_loki_ds] == ["http://datasource-filter.mainbus-monitoring.svc:3100"]
      and "alertmanager" not in (_GN_GRAFANA["sidecar"]["datasources"] or {}),
      f"data source filter: Grafana's Prometheus data source (sidecar.datasources.url) and its Loki data source point at"
      f" the filter's Service ({_gn_ds_url!r}, {[d.get('url') for d in _gn_loki_ds]})")
_gn_nolist = [p.relative_to(ROOT) for p in sorted((ROOT / "platform").rglob("*")) if p.is_file()
              and p.suffix in (".yaml", ".yml", ".alloy", ".sh", ".conf") and "datasource-filter" not in p.parts
              and re.search(r"https?://(loki\.mainbus-monitoring|monitoring-prometheus[.:]|prometheus-operated)", p.read_text())
              and p.name not in ("config.alloy",) and not p.match("platform/monitoring-metrics/network/*")]
check(not _gn_nolist,
      f"data source filter: no manifest under platform/ other than Alloy's pipeline (host network) calls Loki or Prometheus"
      f" by its Service {_gn_nolist}")
# The image digest exists in the release file only once, and the Loki chart's own gateway is not enabled next to it.
check(_lq_values("platform/monitoring-logs/helmrelease.yaml").get("gateway", {}).get("enabled") is False,
      "data source filter: Loki's own gateway stays off (nginx is the filter, not a second one)")

# --- Who may reach Loki, Prometheus and Alertmanager ------------------------
_GN_NET = _GN_MM / "network"
_gn_cnps = {d["metadata"]["name"]: d for d in yaml.safe_load_all((_GN_NET / "policy.yaml").read_text()) if d}
_gn_cnp_kust = yaml.safe_load((_GN_NET / "kustomization.yaml").read_text())
_GN_MON = {"matchLabels": {"kubernetes.io/metadata.name": "mainbus-monitoring"}}


def _gn_peer(r):
    """(namespace selector, pod labels) of the one pods peer of an ingress rule, None if it has another kind of peer."""
    peers = r.get("from") or []
    return (peers[0]["pods"].get("namespaceSelector"), (peers[0]["pods"].get("podSelector") or {}).get("matchLabels") or {}) \
        if len(peers) == 1 and list(peers[0]) == ["pods"] else None


def _gn_rules(name):
    """[(rule name, action, namespace, pod labels, [tcp ports])] of a policy; the namespace is None for any."""
    out = []
    for r in (_gn_cnps.get(name, {}).get("spec", {}).get("ingress") or []):
        peer = _gn_peer(r)
        ns = (peer[0] or {}).get("matchLabels", {}).get("kubernetes.io/metadata.name") if peer else "NOPEER"
        out.append((r["name"], r["action"], ns, (peer[1] if peer else None),
                    [p["tcp"]["destinationPort"]["number"] for p in r.get("protocols", [])]))
    return out


_GN_FILTER = {"app.kubernetes.io/name": "datasource-filter"}
_GN_OPERATOR = {"app.kubernetes.io/name": "kube-prometheus-stack-prometheus-operator"}
_GN_EXPECT = {
    "mainbus-loki-ingress": (300, {"app.kubernetes.io/name": "loki", "app.kubernetes.io/component": "single-binary"}, [
        ("datasource-filter", "Pass", "mainbus-monitoring", _GN_FILTER, [3100]),
        ("loki-itself", "Pass", "mainbus-monitoring", {"app.kubernetes.io/name": "loki"}, []),
        ("no-other-pod", "Deny", None, {}, [])]),
    "mainbus-prometheus-ingress": (310, {"app.kubernetes.io/name": "prometheus",
                                         "operator.prometheus.io/name": "monitoring-prometheus"}, [
        ("datasource-filter", "Pass", "mainbus-monitoring", _GN_FILTER, [9090]),
        ("prometheus-operator", "Pass", "mainbus-monitoring", _GN_OPERATOR, []),
        ("no-other-pod", "Deny", None, {}, [])]),
    "mainbus-alertmanager-ingress": (320, {"app.kubernetes.io/name": "alertmanager",
                                           "alertmanager": "monitoring-alertmanager"}, [
        ("prometheus", "Pass", "mainbus-monitoring", {"app.kubernetes.io/name": "prometheus"}, [9093]),
        ("grafana", "Pass", "mainbus-monitoring", {"app.kubernetes.io/name": "grafana"}, [9093]),
        ("authentik", "Pass", "mainbus-authentik", {"app.kubernetes.io/name": "authentik"}, [9093]),
        ("alertmanager-peers", "Pass", "mainbus-monitoring", {"app.kubernetes.io/name": "alertmanager",
                                                              "alertmanager": "monitoring-alertmanager"}, []),
        ("prometheus-operator", "Pass", "mainbus-monitoring", _GN_OPERATOR, []),
        ("no-other-pod", "Deny", None, {}, [])]),
}
for _n, (_prio, _subject, _rules) in _GN_EXPECT.items():
    _spec = _gn_cnps.get(_n, {}).get("spec", {})
    check(_spec.get("tier") == "Admin" and _spec.get("priority") == _prio
          and _spec.get("subject") == {"pods": {"namespaceSelector": _GN_MON, "podSelector": {"matchLabels": _subject}}}
          and _gn_rules(_n) == _rules and not _spec.get("egress"),
          f"{_n}: tier Admin, priority {_prio}, the pods {_subject['app.kubernetes.io/name']} of mainbus-monitoring;"
          f" ingress rules {[r[0] for r in _rules]}, in this order, pods peers only, the last denying every other pod,"
          f" no egress rule ({_gn_rules(_n)})")
check(set(_gn_cnps) == set(_GN_EXPECT) and _gn_cnp_kust.get("resources") == ["policy.yaml"],
      f"monitoring-network: policy.yaml holds exactly the three policies {sorted(_gn_cnps)}")
_gn_all = {n: [r for r in _gn_rules(n)] for n in _gn_cnps}
check(not [n for n, rs in _gn_all.items() if any(ns in ("flux-system", "mainbus-forgejo", "kube-system") or ns == "NOPEER"
                                                  for _, _, ns, _, _ in rs)]
      and not [n for n in ("mainbus-loki-ingress", "mainbus-prometheus-ingress")
               if any(lb == {"app.kubernetes.io/name": "grafana"} for _, a, _, lb, _ in _gn_all[n] if a == "Pass")],
      "monitoring-network: no rule admits flux-system (a customer's Flux Provider or source), and Grafana's pods are"
      " not admitted at Loki or Prometheus, only the filter's")
check(_gn_cnps["mainbus-loki-ingress"]["spec"]["priority"] not in (100, 200)
      and len({d["spec"]["priority"] for d in _gn_cnps.values()}) == len(_gn_cnps)
      and all(d["spec"]["priority"] not in (100, 200) for d in _gn_cnps.values()),
      "monitoring-network: priorities differ from each other and from the customer boundary (100) and the SMTP"
      " egress block (200)")
# Alloy is the one thing that reaches these pods and is not a pod: a pods peer never includes a host-networked pod, so
# the rules above let it through only while it runs on the host network.
_gn_alloy = _lq_values("platform/monitoring-collector/helmrelease.yaml")
check((_gn_alloy.get("controller") or {}).get("hostNetwork") is True,
      "monitoring-network: Alloy runs on the host network (controller.hostNetwork), which is why the policies are"
      " ClusterNetworkPolicies on pods peers and let it through: as a pod it would be denied and logs and metrics"
      " would stop")
# Who calls Alertmanager: the register. authentik's webhook names the Service and the port the policy admits.
_gn_ak = (ROOT / "platform/authentik/blueprints/authentik-alerts.yaml").read_text()
check("webhook_url: http://monitoring-alertmanager.mainbus-monitoring.svc:9093/api/v2/alerts" in _gn_ak,
      "monitoring-network: authentik's invariant alert posts to Alertmanager's port 9093, the pods and the port the policy"
      " admits from mainbus-authentik")
_gn_am_callers = [str(p.relative_to(ROOT)) for p in sorted((ROOT / "platform").rglob("*"))
                  if p.is_file() and p.suffix in (".yaml", ".yml", ".alloy", ".sh", ".conf", ".py")
                  and re.search(r"(monitoring-alertmanager|alertmanager-operated)[.:a-z0-9-]*[:/]", p.read_text())
                  and not p.match("platform/monitoring-metrics/network/*")]
check(_gn_am_callers == ["platform/authentik/blueprints/authentik-alerts.yaml"],
      f"monitoring-network: the only manifest that calls Alertmanager's Service is authentik's alert transport (a new"
      f" caller must be named in mainbus-alertmanager-ingress) {_gn_am_callers}")
for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    _f = env_dir / "monitoring-network.yaml"
    _k = substituted(_f)[0] if _f.exists() else {}
    _ks = _k.get("spec") or {}
    check(_ks.get("path") == "./platform/monitoring-metrics/network"
          and [d["name"] for d in _ks.get("dependsOn", [])] == ["calico-tiers", "monitoring-metrics"]
          and _ks.get("wait") is True and _ks.get("prune") is True,
          f"{env_dir.name}: monitoring-network applies platform/monitoring-metrics/network after calico-tiers and"
          f" monitoring-metrics")
_gn_net_readme = _GN_README.split("## The network of the monitoring stack", 1)[-1].split("\n## ", 1)[0] \
    if "## The network of the monitoring stack" in _GN_README else ""
check(all(w in _gn_net_readme for w in ("mainbus-loki-ingress", "mainbus-prometheus-ingress", "mainbus-alertmanager-ingress",
                                        "host network", "tunnel address", "flux-system", "authentik", "10.42.1.0")),
      "monitoring-metrics README: \"The network of the monitoring stack\" names the three policies, why they are"
      " ClusterNetworkPolicies (Alloy's host network and the tunnel addresses), who is admitted and what is cut")
_gn_filter_readme = _GN_README.split("## The data source filter", 1)[-1].split("\n## ", 1)[0] \
    if "## The data source filter" in _GN_README else ""
check(all(w in _gn_filter_readme for w in ("/ingester/shutdown", "datasources/proxy", "403", "nginx.conf", "3 MiB", "Alertmanager",
                                          "refused")),
      "monitoring-metrics README: \"The data source filter\" says what a Viewer could reach, the lists, the footprint"
      " and that Alertmanager stays direct")

# --- The Application logs dashboard -----------------------------------------
_gn_spec = importlib.util.spec_from_file_location("mainbus_dashboard_application_logs",
                                                  ROOT / "scripts/dashboard-application-logs.py")
_gn_dash_mod = importlib.util.module_from_spec(_gn_spec)
_gn_spec.loader.exec_module(_gn_dash_mod)
_gn_dash_file = _GN_MM / "dashboards/application-logs.json"
check(_gn_dash_file.exists() and _gn_dash_file.read_text() == _gn_dash_mod.render(),
      "dashboards: application-logs.json is what scripts/dashboard-application-logs.py writes (run it and commit)")
_gn_dash = json.loads(_gn_dash_file.read_text()) if _gn_dash_file.exists() else {"templating": {"list": []}, "panels": []}
_gn_vars = {v["name"]: v for v in _gn_dash["templating"]["list"]}
check(list(_gn_vars) == ["scope", "namespace", "container", "pod", "search"]
      and [o["value"] for o in _gn_vars["scope"]["options"]] == ["c-.+", ".+"]
      and _gn_vars["scope"]["current"]["value"] == "c-.+"
      and '$scope' in _gn_vars["namespace"]["definition"] and _gn_vars["namespace"]["datasource"] == LOGS_DS
      and _gn_vars["container"]["datasource"] == LOGS_DS and _gn_vars["pod"]["datasource"] == MONITORING_DS
      and _gn_vars["search"]["type"] == "textbox"
      and all(_gn_vars[v]["multi"] and _gn_vars[v]["includeAll"] for v in ("namespace", "container", "pod")),
      "dashboards: Application logs has the variables scope (customer namespaces c-.+ by default, everything on request),"
      " namespace, container, pod and a search box, the lists of Loki's labels and Prometheus' pods")
_gn_exprs = [t["expr"] for p in dash_panels(_gn_dash["panels"]) for t in p.get("targets", [])]
_gn_kinds = [p["type"] for p in _gn_dash["panels"]]
check(_gn_kinds == ["text", "timeseries", "logs"]
      and all('namespace=~"$namespace"' in e and 'container=~"$container"' in e and '|= "$search"' in e
              and 'pod=~"$pod"' in e for e in _gn_exprs) and len(_gn_exprs) == 2
      and "sum by (detected_level)" in _gn_exprs[0] and "[$__auto]" in _gn_exprs[0]
      and [t.get("maxLines") for p in _gn_dash["panels"] for t in p.get("targets", []) if p["type"] == "logs"] == [500],
      "dashboards: Application logs shows how to use it, the lines per level and the lines, both selected by the namespace,"
      " container, pod and search variables, 500 lines at most")
_gn_kust_dash = yaml.safe_load((_GN_MM / "dashboards/kustomization.yaml").read_text())
check({"name": "dashboard-application-logs", "files": ["application-logs.json"]} in _gn_kust_dash["configMapGenerator"],
      "dashboards: the Kustomization generates the ConfigMap of application-logs.json")
check("Application logs" in _GN_README and "scripts/dashboard-application-logs.py" in _GN_README
      and "application-logs.json" in (ROOT / "scripts/dashboard-application-logs.py").read_text(),
      "monitoring-metrics README: the dashboards table lists Application logs and its generator")
# <<< groups 1B: grafana-network <<<

# >>> groups: operator notes >>>
# What an operator must know of the customer's groups and of the monitoring stack's network is said
# in the READMEs. (The documentation's pages are the documentation repository's check.)
_RF = {n: (ROOT / n).read_text() for n in (
    "platform/customer-namespaces/README.md", "platform/authentik/README.md", "platform/monitoring-metrics/README.md",
    "platform/forgejo/customer-objects/bootstrap.sh", "platform/forgejo/customer-objects/repo/namespaces/README.md",
    "scripts/smoke.sh")}
_rf_flat = {n: " ".join(t.split()) for n, t in _RF.items()}
_rf_cn = _rf_flat["platform/customer-namespaces/README.md"]
_rf_mm = _rf_flat["platform/monitoring-metrics/README.md"]
_rf_ak = _rf_flat["platform/authentik/README.md"]
# Groups a customer admin creates: parents and members, no alert.
check("parents" in _rf_ak.split("**What this does not change.**")[1][:2500]
      and "wg-portal" in _rf_ak.split("**What this does not change.**")[1][:2500]
      and re.search(r"create a group", _rf_ak.split("**What this does not change.**")[1][:3500]),
      "operator notes: the silent ways to the VPN and the password manager (a group with the VPN group as parent) are said")
# Removal from mainbus-vpn-users.
check("removes** any user" in _rf_ak and "leavers" in _rf_ak.split("**What this does not change.**")[1][:3500],
      "operator notes: removal from mainbus-vpn-users without an alert is said in the authentik README")
check("first real onboarding" in _rf_ak and "PATCH" in _rf_ak,
      "operator notes: what to watch at the first real onboarding (the user's page and the alert exception) is said")
# A namespace no developer may enter: never delete the file.
check("never delete" in _rf_cn.split("**A namespace no developer may enter**")[1][:2400].lower()
      and "never delete" in _rf_flat["platform/forgejo/customer-objects/repo/namespaces/README.md"].lower(),
      "operator notes: team-access.yaml of a sensitive namespace is never deleted (the Job would bring the standard one back)")
# The one supported variant of the operator's file, and what the backfill does.
_bs = _RF["platform/forgejo/customer-objects/bootstrap.sh"]
check("no binding at all" not in _bs and "would restore" not in _rf_cn
      and "backfill adds it" not in _RF["scripts/smoke.sh"]
      and "never reads what is inside" in _rf_cn and "viewers-only" in _bs.replace("\n# ", " "),
      "operator notes: the one supported operator file is viewers-only with the annotation, and the backfill only looks for the file")
check("contractor" in _rf_cn.split("Flux Provider")[0][-1200:] and "any URL" in _rf_cn.split("Flux Provider")[-1][:300],
      "operator notes: a contractor with edit can make flux-system fetch any URL")
# Alertmanager's GET side is open, and the filter's log is read after the first week.
check("GET" in _rf_mm.split("**Alertmanager stays direct**")[1][:1800] and "accepted" in _rf_mm.split("**Alertmanager stays direct**")[1][:1800]
      and "api/v2/status" in _rf_mm.split("**Alertmanager stays direct**")[1][:1800],
      "operator notes: the monitoring-metrics README names Alertmanager's GET side and says it is an accepted risk")
check("first week" in _rf_mm and "Drilldown" in _rf_mm.split("first week")[0][-900:],
      "operator notes: the filter's refusal log is read after the first week, Drilldown not part of the checks")
# The release order is enforced by Flux: the Job waits for the policies.
for env_dir in sorted(p for p in FLUX.iterdir() if p.is_dir()):
    _rf_f = env_dir / "forgejo-customer-objects.yaml"
    if _rf_f.exists():
        _rf_d = [x["name"] for x in substituted(_rf_f)[0]["spec"].get("dependsOn", [])]
        check(_rf_d == ["forgejo", "customer-objects-secrets", "customer-policy"],
              f"operator notes: {env_dir.name}: the repository Job waits for the policies, so team-access.yaml is never "
              f"committed before the identity may bind edit and view {_rf_d}")
# <<< groups: operator notes <<<

# >>> Platform monitors (https://docs.hardstaq.com/mainbus/alerts.html#catalog) >>>
# cert-manager, the CloudNativePG operator, Forgejo and the Flux Operator are scraped
# by monitors of their own Flux Kustomizations, after monitoring-metrics (the
# CRDs) and the component (its namespace); the component itself never waits
# for monitoring. Each monitor selects the chart's labels and port, checked in the
# pinned charts and manifest (helm pull).
MONITORS = {
    # Kustomization: (component Kustomization or None, path, kind, namespace,
    #                 selector, port field, port)
    "cert-manager-monitoring": ("cert-manager", "platform/cert-manager/monitoring", "ServiceMonitor", "cert-manager",
                                {"app.kubernetes.io/name": "cert-manager", "app.kubernetes.io/instance": "cert-manager",
                                 "app.kubernetes.io/component": "controller"}, "port", "http-metrics"),
    "cnpg-monitoring": ("cnpg", "platform/cnpg/monitoring", "PodMonitor", "cnpg-system",
                        {"app.kubernetes.io/name": "cloudnative-pg", "app.kubernetes.io/instance": "cloudnative-pg"},
                        "port", "metrics"),
    # The chart 17.3.1's Service forgejo-http (templates/gitea/http-svc.yaml,
    # helm template).
    "forgejo-monitoring": ("forgejo", "platform/forgejo/monitoring", "ServiceMonitor", "mainbus-forgejo",
                           {"app.kubernetes.io/name": "forgejo", "app.kubernetes.io/instance": "forgejo",
                            "app.kubernetes.io/component": "http"}, "port", "http"),
    # The backup gateway's rclone --metrics-addr (platform/backup/deployment.yaml).
    "backup-monitoring": ("backup", "platform/backup/monitoring", "PodMonitor", "mainbus-backup",
                          {"app.kubernetes.io/name": "backup-gateway"}, "port", "metrics"),
    # Flux is Ansible's (ansible/roles/flux): no Kustomization to wait for.
    "flux-monitoring": (None, "platform/flux/monitoring", "ServiceMonitor", "flux-system",
                        {"app.kubernetes.io/name": "flux-operator"}, "port", "http"),
}
for env in ENVS:
    for kname, (comp, path, kind, ns, sel, pfield, port) in MONITORS.items():
        fk = FLUX / f"{env}/{kname}.yaml"
        km = substituted(fk)[0] if fk.exists() else {"spec": {}}
        deps = {d["name"] for d in km["spec"].get("dependsOn", [])}
        comp_deps = {d["name"] for d in cluster_spec(env, comp).get("dependsOn", [])} if comp else set()
        check(km["spec"].get("path") == f"./{path}" and deps == {"monitoring-metrics"} | ({comp} if comp else set())
              and "monitoring-metrics" not in comp_deps,
              f"{env}: {kname} applies {path} after monitoring-metrics{' and ' + comp if comp else ''}; "
              f"{comp or 'Flux'} does not wait for monitoring")
for kname, (comp, path, kind, ns, sel, pfield, port) in MONITORS.items():
    _mk = ROOT / path / "kustomization.yaml"
    _docs = [d for r in (yaml.safe_load(_mk.read_text())["resources"] if _mk.exists() else [])
             for d in yaml.safe_load_all((ROOT / path / r).read_text()) if d]
    _mon = [d for d in _docs if d.get("kind") == kind]
    _eps = (_mon[0]["spec"].get("endpoints") or _mon[0]["spec"].get("podMetricsEndpoints") or []) if _mon else []
    check(len(_mon) == 1 and _mon[0]["metadata"]["namespace"] == ns
          and _mon[0]["spec"].get("selector") == {"matchLabels": sel}
          and [e.get(pfield) for e in _eps] == [port],
          f"{path}: one {kind} in {ns}, selecting {sel} on port {port}")
# The backup gateway serves rclone's counters on the port its PodMonitor names.
_bg = next(d for d in yaml.safe_load_all((ROOT / "platform/backup/deployment.yaml").read_text())
           if d and d.get("kind") == "Deployment")["spec"]["template"]["spec"]["containers"][0]
check("--metrics-addr :9250" in " ".join(_bg["command"])
      and {"name": "metrics", "containerPort": 9250, "protocol": "TCP"} in _bg["ports"],
      "backup gateway: rclone serves its metrics on :9250, container port metrics (backup-monitoring's PodMonitor)")
# On AWS's S3 the gateway's key may not create the store bucket (ADR-0046,
# "Credentials and IAM"), so rclone must not ask for it; on every other
# store rclone keeps its own check. The script's case, run for each
# sample's endpoint.
_bg_case = re.search(r'case "\$STORE_ENDPOINT" in\n.*?\n\s*esac', _bg["command"][-1], re.S)


def _bg_no_check(endpoint):
    if not _bg_case:
        return None
    out = subprocess.run(["sh", "-c", _bg_case.group(0) + '\nprintf %s "${RCLONE_CONFIG_STORE_NO_CHECK_BUCKET:-}"'],
                         env={"STORE_ENDPOINT": endpoint, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    return out.stdout


_bg_endpoints = {s: (yaml.safe_load((ROOT / "examples/environments" / s / "inventory/environment.yml").read_text())
                     ["all"]["vars"]["mainbus_env"]["backup_store"]["endpoint"])
                 for s in ("libvirt-sample", "hcloud-sample", "aws-sample")}
check({s: _bg_no_check(e) for s, e in _bg_endpoints.items()}
      == {"libvirt-sample": "", "hcloud-sample": "", "aws-sample": "true"},
      "backup gateway: rclone never asks AWS's S3 to create the store bucket (no_check_bucket on an amazonaws.com "
      f"endpoint only) {_bg_endpoints}")
# Forgejo's /metrics is open (platform/forgejo/README.md, "Configuration
# choices", Metrics): metrics on,
# no FORGEJO__METRICS__TOKEN, an explicit empty TOKEN (an app.ini written
# with a token keeps it otherwise), and a ServiceMonitor that sends no
# credentials.
_fj_gitea = next(d for d in yaml.safe_load_all((ROOT / "platform/forgejo/helmrelease.yaml").read_text())
                 if d and d.get("kind") == "HelmRelease")["spec"]["values"]["gitea"]
_fj_mon = [d for d in yaml.safe_load_all((ROOT / "platform/forgejo/monitoring/servicemonitor.yaml").read_text())
           if d] if (ROOT / "platform/forgejo/monitoring/servicemonitor.yaml").exists() else []
check(_fj_gitea["metrics"] == {"enabled": True, "serviceMonitor": {"enabled": False}}
      and (_fj_gitea["config"].get("metrics") or {}).get("TOKEN") == ""
      and not [e for e in _fj_gitea.get("additionalConfigFromEnvs", []) if e["name"].startswith("FORGEJO__METRICS__")]
      and bool(_fj_mon) and all(not ({"authorization", "bearerTokenSecret", "bearerTokenFile", "basicAuth"} & set(e))
                                and e.get("path") == "/metrics" for e in _fj_mon[0]["spec"]["endpoints"]),
      "Forgejo: /metrics on without a token (an empty TOKEN, no FORGEJO__METRICS__ env), scraped without "
      "credentials")
# cert-manager's metrics carry the Certificate's namespace: honorLabels
# keeps it as namespace, which the alerts filter on (not c-*).
_cm_mon = [d for d in yaml.safe_load_all((ROOT / "platform/cert-manager/monitoring/servicemonitor.yaml").read_text())
           if d] if (ROOT / "platform/cert-manager/monitoring/servicemonitor.yaml").exists() else []
check(bool(_cm_mon) and all(e.get("honorLabels") is True for e in _cm_mon[0]["spec"]["endpoints"]),
      "cert-manager's ServiceMonitor honours the metrics' namespace label (the Certificate's)")
# Flux's own policies (FluxInstance networkPolicy: true) admit 8080 from pods
# only, and Alloy scrapes from the host network: one policy adds TCP 8080 of
# the operator's pod from any source, ingress only, nothing else.
_fx_np = [d for d in yaml.safe_load_all((ROOT / "platform/flux/monitoring/networkpolicy.yaml").read_text())
          if d] if (ROOT / "platform/flux/monitoring/networkpolicy.yaml").exists() else []
check("networkPolicy: true" in (ROOT / "ansible/roles/flux/templates/flux-instance.yaml.j2").read_text()
      and len(_fx_np) == 1 and _fx_np[0]["kind"] == "NetworkPolicy"
      and _fx_np[0]["metadata"]["namespace"] == "flux-system"
      and _fx_np[0]["spec"] == {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "flux-operator"}},
                                "policyTypes": ["Ingress"],
                                "ingress": [{"ports": [{"protocol": "TCP", "port": 8080}]}]},
      "mainbus-flux-operator-metrics admits TCP 8080 of the Flux Operator's pod from any source (Alloy's host network), "
      "ingress only")
# Longhorn's volumes through kube-state-metrics, not the manager's port 9500:
# that is Longhorn's API too, and the chart's NetworkPolicy longhorn-manager
# admits Longhorn's own pods only (platform/longhorn/README.md, "Monitoring").
_lh_res = [r for r in (crs.get("config") or {}).get("spec", {}).get("resources", [])
           if r.get("groupVersionKind") == {"group": "longhorn.io", "version": "v1beta2", "kind": "Volume"}]
_lh_metrics = {f"{r.get('metricNamePrefix')}_{m['name']}": m["each"] for r in _lh_res for m in r.get("metrics", [])}
check(len(_lh_res) == 1
      and _lh_res[0].get("labelsFromPath") == {"volume": ["metadata", "name"],
                                               "pvc": ["status", "kubernetesStatus", "pvcName"],
                                               "pvc_namespace": ["status", "kubernetesStatus", "namespace"]}
      and _lh_metrics.get("kube_longhorn_volume_robustness", {}).get("type") == "StateSet"
      and _lh_metrics["kube_longhorn_volume_robustness"]["stateSet"] == {
          "labelName": "robustness", "path": ["status", "robustness"],
          "list": ["healthy", "degraded", "faulted", "unknown"]},
      "kube-state-metrics exports each Longhorn Volume's robustness, with its claim")
_rules_text = (ROOT / "platform/monitoring-alerts/rules.yaml").read_text()
check("kube_longhorn_volume_robustness" in _rules_text and not re.search(r"\blonghorn_volume_robustness\b", _rules_text),
      "the Longhorn alerts read kube-state-metrics' kube_longhorn_volume_robustness, not the manager's metric")
# <<< Platform monitors <<<

# The platform database does not wait for the backup gateway: an
# outage of the backup target must not hold GitOps for the platform database and what
# depends on it. The base backups wait for it instead, in a Kustomization of
# their own; the ObjectStore stays with the Cluster (the plugin configures
# the instance pods' sidecar from it).
for env in ENVS:
    _rb_file = FLUX / f"{env}/db-backup.yaml"
    _rb = substituted(_rb_file)[0] if _rb_file.exists() else {"spec": {}}
    _ref_deps = {d["name"] for d in cluster_spec(env, "db").get("dependsOn", [])}
    check(_rb["spec"].get("path") == "./platform/db/scheduled-backup"
          and {d["name"] for d in _rb["spec"].get("dependsOn", [])} >= {"db", "barman-cloud", "backup"}
          and "backup" not in _ref_deps and "barman-cloud" in _ref_deps,
          f"{env}: db-backup applies the ScheduledBackup after db and backup; "
          "db waits for barman-cloud, not for the backup gateway")
_sb_dir = ROOT / "platform/db/scheduled-backup"
_sb_res = (yaml.safe_load((_sb_dir / "kustomization.yaml").read_text()) or {}).get("resources", []) \
    if (_sb_dir / "kustomization.yaml").exists() else []
_bk_res = (yaml.safe_load((ROOT / "platform/db/backup/kustomization.yaml").read_text()) or {}).get("resources", [])
check(_sb_res == ["scheduledbackup.yaml"]
      and [d["kind"] for d in yaml.safe_load_all((_sb_dir / "scheduledbackup.yaml").read_text())] == ["ScheduledBackup"]
      and "objectstore.yaml" in _bk_res and "scheduledbackup.yaml" not in _bk_res,
      "db-backup: only the ScheduledBackup; the ObjectStore is applied with the Cluster")
# >>> Nothing waits for the monitoring stack >>>
# The monitoring stack is the monitoring-* Kustomizations. A component it scrapes
# carries its ServiceMonitors and PodMonitors in platform/<component>/
# monitoring/, applied by a <component>-monitoring Kustomization that
# nothing depends on, so a broken monitoring stack never blocks a fresh
# install or a restore of authentik and of what signs in through it. So:
# no other Kustomization depends on the stack, directly or through another;
# none applies a monitoring.coreos.com object; no manifest outside
# monitoring/ directories and the stack is one; and no chart outside the
# stack is told to render one (its values: a chart's own default is not
# rendered here). ServiceMonitors that operators create at run time
# (cdi-operator's, platform/vms/instance/monitoring-scrape.yaml) are no
# manifest and no dependency, so they pass. No exception today.
MONITORING_EXCEPTIONS = set()


def in_monitoring_stack(name):
    return name.startswith("monitoring-")


def chart_monitors(node, path=()):
    """The values that switch on a monitoring.coreos.com object."""
    if isinstance(node, dict):
        for k, v in node.items():
            p = path + (str(k),)
            low = str(k).lower()
            if v is True and any(m in low for m in ("servicemonitor", "podmonitor", "prometheusrule")):
                yield ".".join(p)
            if (isinstance(v, dict) and v.get("enabled") is True
                    and (any(m in low for m in ("servicemonitor", "podmonitor", "prometheusrule"))
                         or p[-2:] == ("prometheus", "rules"))):
                yield ".".join(p) + ".enabled"
            yield from chart_monitors(v, p)
    elif isinstance(node, list):
        for v in node:
            yield from chart_monitors(v, path)


for env in ENVS:
    _ks = {}
    for fk in sorted((FLUX / env).glob("*.yaml")):
        for doc in substituted(fk):
            if isinstance(doc, dict) and doc.get("kind") == "Kustomization" and "spec" in doc:
                _ks[doc["metadata"]["name"]] = doc
    _deps = {n: {d["name"] for d in k["spec"].get("dependsOn", [])} for n, k in _ks.items()}

    def _reach(n, seen=None):
        seen = set() if seen is None else seen
        for d in _deps.get(n, ()):
            if d not in seen:
                seen.add(d)
                _reach(d, seen)
        return seen

    _mon = {n for n in _ks if n.endswith("-monitoring")}
    _plain = {n for n in _ks if not in_monitoring_stack(n) and n not in _mon and n not in MONITORING_EXCEPTIONS}
    _waits = sorted(f"{n} -> {sorted(d for d in _reach(n) if in_monitoring_stack(d))}" for n in _plain
                    if any(in_monitoring_stack(d) for d in _reach(n)))
    check(not _waits, f"{env}: no Kustomization outside the monitoring stack and the *-monitoring ones waits for "
                      f"the stack, directly or through another {_waits or ''}")
    check(bool(_mon) and not [n for n in _ks for d in _deps[n] if d in _mon]
          and all(_ks[n]["spec"].get("path", "").endswith("/monitoring")
                  and "monitoring-metrics" in _deps[n] for n in _mon),
          f"{env}: each *-monitoring Kustomization applies a monitoring/ directory after monitoring-metrics, and nothing "
          f"depends on one ({sorted(_mon)})")
    _applies = sorted(f"{n}: {kind} {ns}/{name}" for n in _plain
                      for api, kind, ns, name in flux_objects(ROOT / _ks[n]["spec"]["path"], [], env)
                      if api.startswith("monitoring.coreos.com/"))
    check(not _applies, f"{env}: no Kustomization outside the monitoring stack and the *-monitoring ones applies "
                        f"a monitoring.coreos.com object {_applies or ''}")
_stray, _charts = [], []
for f in sorted((ROOT / "platform").rglob("*.yaml")):
    rel = f.relative_to(ROOT / "platform")
    if in_monitoring_stack(rel.parts[0]) or "monitoring" in rel.parts[:-1] or ".sops." in f.name:
        continue
    # TaggedLoader: authentik's blueprints carry their own tags.
    for doc in yaml.load_all(f.read_text(), Loader=TaggedLoader):
        if not isinstance(doc, dict):
            continue
        if str(doc.get("apiVersion", "")).startswith("monitoring.coreos.com/"):
            _stray.append(f"platform/{rel}: {doc.get('kind')}")
        if doc.get("kind") == "HelmRelease":
            _charts += [f"platform/{rel}: {p}" for p in chart_monitors((doc.get("spec") or {}).get("values") or {})]
check(not _stray, f"no monitoring.coreos.com manifest outside monitoring/ directories and the monitoring stack "
                  f"{_stray or ''}")
check(not _charts, f"no chart outside the monitoring stack is told to render a ServiceMonitor, PodMonitor or "
                   f"PrometheusRule {_charts or ''}")
# The chart's ServiceMonitors of authentik, as plain manifests: the same
# names, selectors, port, path, interval and timeout as authentik 2026.8.4's
# chart renders (templates/server/servicemonitor.yaml and worker/), but a
# timeout of 20 s on both (servicemonitors.yaml: under load the server's scrapes time
# out at 3 s and take 7 to 10 s). The dashboard authentik under load draws the same value.
_ak_hr = next(d for d in yaml.safe_load_all((ROOT / "platform/authentik/helmrelease.yaml").read_text())
              if d and d.get("kind") == "HelmRelease")["spec"]["values"]
_ak_mon = ROOT / "platform/authentik/monitoring"
_ak_sm = {d["metadata"]["name"]: d for r in ((yaml.safe_load((_ak_mon / "kustomization.yaml").read_text()) or {})
                                             .get("resources", []) if (_ak_mon / "kustomization.yaml").exists() else [])
          for d in yaml.safe_load_all((_ak_mon / r).read_text()) if d and d.get("kind") == "ServiceMonitor"}
check(all(_ak_hr[c]["metrics"].get("enabled") is True and _ak_hr[c]["metrics"]["serviceMonitor"].get("enabled") is False
          and (_ak_sm.get(f"authentik-{c}") or {}).get("metadata", {}).get("namespace") == "mainbus-authentik"
          and (_ak_sm.get(f"authentik-{c}") or {}).get("spec") == {
              "endpoints": [{"port": "metrics", "interval": "30s",
                             "scrapeTimeout": "20s", "path": "/metrics"}],
              "namespaceSelector": {"matchNames": ["mainbus-authentik"]},
              "selector": {"matchLabels": {"app.kubernetes.io/name": "authentik",
                                           "app.kubernetes.io/instance": "authentik",
                                           "app.kubernetes.io/component": f"{c}-metrics"}}}
          for c in ("server", "worker")) and set(_ak_sm) == {"authentik-server", "authentik-worker"},
      "authentik: metrics on, the chart's ServiceMonitors off, and the same two ServiceMonitors as plain manifests "
      "in monitoring/ (authentik-monitoring)")
# <<< Nothing waits for the monitoring stack <<<


# The MainBus UI's "Sign out" ends the authentik session too (rust/src/ui, logout):
# its provider's invalidation flow is authentik's default-invalidation-flow,
# whose UserLogoutStage logs out of authentik. default-provider-invalidation-flow
# has no stage: it only shows "You've logged out", the authentik session stays,
# and the next visit signs in again silently, so the button seemed to do
# nothing.
_ui_bp = yaml.load((ROOT / "platform/authentik/blueprints/mainbus-ui.yaml").read_text(), Loader=TaggedLoader)
_ui_prov = next((e for e in _ui_bp["entries"] if e.get("model") == "authentik_providers_oauth2.oauth2provider"), {})
_ui_inval = (_ui_prov.get("attrs") or {}).get("invalidation_flow")
_ui_meta = [((e.get("attrs") or {}).get("identifiers") or {}).get("name") for e in _ui_bp["entries"]
            if e.get("model") == "authentik_blueprints.metaapplyblueprint"]
check(_ui_inval == ("!Find", ["authentik_flows.flow", ["slug", "default-invalidation-flow"]])
      and "Default - Invalidation flow" in _ui_meta,
      "the MainBus UI's sign-out ends the authentik session (default-invalidation-flow)")
# The backup store's address comes from a DHCP reservation, as the nodes':
# a static NetworkManager profile from Combustion lost to the DHCP
# connection NetworkManager keeps from the initrd on the first boot (it came
# up on 10.77.0.158, not 10.77.0.5). The reservation is in
# the network's definition and is added to the running network live, so
# the nodes' network is never restarted for it.
_acc_comb = (ROOT / "ansible/roles/backup_store_vm/templates/combustion.sh.j2").read_text()
_net_tpl = (ROOT / "ansible/roles/libvirt_network/templates/network.xml.j2").read_text()
_acc_tasks = yaml.safe_load((ROOT / "ansible/roles/backup_store_vm/tasks/main.yml").read_text())
_acc_names = [t.get("name", "") for t in _acc_tasks]
_acc_upd = next((i for i, t in enumerate(_acc_tasks) if "net-update" in str(t)), -1)
_acc_def = next((i for i, n in enumerate(_acc_names) if n == "Define {{ backup_store_vm_name }}"), -1)
check("nmconnection" not in _acc_comb and "method=manual" not in _acc_comb
      and "groups['backup_store']" in _net_tpl and "mainbus_backup_store_vm.mac" in _net_tpl
      and 0 <= _acc_upd < _acc_def and "--live" in str(_acc_tasks[_acc_upd]) and "--config" not in str(_acc_tasks[_acc_upd]),
      "the backup store gets its address from a DHCP reservation, added live (the definition is libvirt_network's) before it is defined")
# Flux substitutes after kustomize has written the YAML without the quotes,
# so a value that is only a quoted "${var}" arrives as a number when the
# variable is numeric: the API then refuses an env var or a StorageClass
# parameter, which must be strings (mainbus-ui's quota, longhorn-backup's
# replicas). Such a value has to carry more than the
# variable, or not be a variable.
_numeric_vars = {k for env in FLUX_VARS for k, v in FLUX_VARS[env].items() if re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", str(v))}
_whole_var = re.compile(r"""^[^#]*:\s*["']\$\{([a-z0-9_]+)\}["']\s*$""")
_bad_quoted = [f"{shown(f)}:{i}" for d in ("platform", "clusters")
               for f in tree(d).rglob("*.yaml") if ".sops." not in f.name
               # Quantities (ResourceQuota, LimitRange) take a number too.
               and not re.search(r"(?m)^kind: (ResourceQuota|LimitRange)$", f.read_text())
               for i, line in enumerate(f.read_text().splitlines(), 1)
               if (m := _whole_var.match(line)) and m.group(1) in _numeric_vars]
check(not _bad_quoted, f"no value is only a quoted numeric Flux variable, which arrives as a number ({_bad_quoted})")
# In an Ansible condition Jinja reads a single-backslash \b as a backspace:
# the regex never matches (backup_store_garage never applied its layout).
# Conditions use $ or \\b.
_cond = re.compile(r"^\s*(when|until|failed_when|changed_when|that|- ).*\bis (search|match|regex)\(")
_bad_b = [f"{shown(f)}:{i}" for d in ("ansible", "tests") for f in (ROOT / d).rglob("*.yml")
          for i, line in enumerate(f.read_text().splitlines(), 1)
          if _cond.match(line) and re.search(r"(?<!\\)\\b", line)]
check(not _bad_b, f"no Ansible condition uses a single-backslash \\b, which Jinja reads as a backspace ({_bad_b})")
# select() and reject() take a test's name, not "is name": reject('is file')
# fails at run time with "No test named 'is file'" (flux role, first
# two-source mainbus up on local).
_is_arg = re.compile(r"""\b((select|reject)\(\s*|(selectattr|rejectattr)\(\s*['"][^'"]*['"]\s*,\s*)['"]is """)
_bad_is = [f"{shown(f)}:{i}" for d in ("ansible", "tests") for f in (ROOT / d).rglob("*.yml")
           for i, line in enumerate(f.read_text().splitlines(), 1) if _is_arg.search(line)]
check(not _bad_is, f"no select/reject names its test with a leading 'is ' ({_bad_is})")
# Replicas (ADR-0032,
# https://docs.hardstaq.com/mainbus/replication.html): a
# PodDisruptionBudget keeps fewer pods available than its workload runs,
# or it blocks every drain; every replicated component spreads one per
# node, required. Plain manifests: each PDB against the Deployment or
# StatefulSet it selects in the same directory. HelmReleases: the chart
# values that set both.
_pdb_bad, _pdb_seen = [], 0
_kind_re = re.compile(r"(?m)^kind: (PodDisruptionBudget|Deployment|StatefulSet|HelmRelease|Pooler)$")


def _manifests(d):
    """The Deployments, StatefulSets, HelmReleases and PDBs in directory d."""
    return [doc for g in sorted(d.glob("*.yaml")) if ".sops." not in g.name and _kind_re.search(g.read_text())
            for doc in yaml.safe_load_all(g.read_text()) if isinstance(doc, dict)]


for f in sorted({g.parent for g in (ROOT / "platform").rglob("*.yaml")}):
    _docs = _manifests(f)
    for pdb in (d for d in _docs if d.get("kind") == "PodDisruptionBudget"):
        _pdb_seen += 1
        sel = pdb["spec"]["selector"]["matchLabels"]
        wl = [d for d in _docs if d.get("kind") in ("Deployment", "StatefulSet")
              and sel.items() <= d["spec"]["template"]["metadata"]["labels"].items()]
        hr = [d for d in _docs if d.get("kind") == "HelmRelease"]
        pl = [d for d in _docs if d.get("kind") == "Pooler"
              and sel == {"cnpg.io/poolerName": d["metadata"]["name"]}]
        if pl:
            spec = pl[0]["spec"].get("template", {}).get("spec", {})
            spread = any(c.get("whenUnsatisfiable") == "DoNotSchedule" and c.get("topologyKey") == "kubernetes.io/hostname"
                         and c.get("labelSelector", {}).get("matchLabels") == sel
                         for c in spec.get("topologySpreadConstraints", []))
            ok = pl[0]["spec"].get("instances", 1) > pdb["spec"]["minAvailable"] and spread
        elif wl:
            spec = wl[0]["spec"]["template"]["spec"]
            spread = any(c.get("whenUnsatisfiable") == "DoNotSchedule" and c.get("topologyKey") == "kubernetes.io/hostname"
                         for c in spec.get("topologySpreadConstraints", []))
            ok = wl[0]["spec"].get("replicas", 1) > pdb["spec"]["minAvailable"] and spread
        elif hr:
            vals = hr[0]["spec"]["values"]
            aff = vals.get("affinity", {}).get("podAntiAffinity", {}).get("requiredDuringSchedulingIgnoredDuringExecution", [])
            ok = vals.get("replicaCount", 1) > pdb["spec"]["minAvailable"] and any(
                a.get("topologyKey") == "kubernetes.io/hostname" for a in aff)
        else:
            ok = False
        if not ok:
            _pdb_bad.append(f"{shown(f)}/{pdb['metadata']['name']}")
check(_pdb_seen >= 3 and not _pdb_bad,
      f"every PodDisruptionBudget in platform/ keeps fewer pods than its workload runs, spread by hostname ({_pdb_bad})")


def _hr_values(path):
    return next(d for d in yaml.safe_load_all((ROOT / path).read_text())
                if isinstance(d, dict) and d.get("kind") == "HelmRelease")["spec"]["values"]


def _spread(cons):
    return any(c.get("whenUnsatisfiable") == "DoNotSchedule" and c.get("topologyKey") == "kubernetes.io/hostname"
               and c.get("maxSkew") == 1 for c in cons or [])


_ak = _hr_values("platform/authentik/helmrelease.yaml")
_hl = _hr_values("platform/headlamp/helmrelease.yaml")
_cm = _hr_values("platform/cert-manager/helmrelease.yaml")
_am = _hr_values("platform/monitoring-metrics/helmrelease.yaml")["alertmanager"]
_pm = _hr_values("platform/monitoring-metrics/helmrelease.yaml")["prometheus"]
_gfr = _hr_values("platform/monitoring-metrics/helmrelease.yaml")["grafana"]
_lgm = _hr_values("platform/longhorn/helmrelease.yaml")["longhornGlobalManager"]
# The grafana chart passes topologySpreadConstraints as written: the
# selector must be its pods' own labels.
_gf_sel = {"app.kubernetes.io/name": "grafana", "app.kubernetes.io/instance": "kube-prometheus-stack"}
_repl = {
    "authentik server": (_ak["server"]["replicas"], _ak["server"]["pdb"],
                         _spread(_ak["server"].get("topologySpreadConstraints"))),
    "authentik worker": (_ak["worker"]["replicas"], _ak["worker"]["pdb"],
                         _spread(_ak["worker"].get("topologySpreadConstraints"))),
    "Headlamp": (_hl["replicaCount"], _hl["podDisruptionBudget"], _spread(_hl.get("topologySpreadConstraints"))),
    "cert-manager controller": (_cm["replicaCount"], _cm["podDisruptionBudget"],
                                _spread(_cm.get("topologySpreadConstraints"))),
    "cert-manager cainjector": (_cm["cainjector"]["replicaCount"], _cm["cainjector"]["podDisruptionBudget"],
                                _spread(_cm["cainjector"].get("topologySpreadConstraints"))),
    "cert-manager webhook": (_cm["webhook"]["replicaCount"], _cm["webhook"]["podDisruptionBudget"],
                             _spread(_cm["webhook"].get("topologySpreadConstraints"))),
    # Longhorn's chart writes the constraints as they are, so the selector
    # must be its pods' own label.
    "Longhorn global manager": (_lgm["replicas"], _lgm["podDisruptionBudget"],
                                _spread(_lgm.get("topologySpreadConstraints"))
                                and all(c.get("labelSelector", {}).get("matchLabels") == {"app": "longhorn-global-manager"}
                                        for c in _lgm["topologySpreadConstraints"])),
    "Alertmanager": (_am["alertmanagerSpec"]["replicas"], _am["podDisruptionBudget"],
                     _am["alertmanagerSpec"].get("podAntiAffinity") == "hard"),
    "Prometheus": (_pm["prometheusSpec"]["replicas"], _pm["podDisruptionBudget"],
                   _pm["prometheusSpec"].get("podAntiAffinity") == "hard"
                   and _pm["prometheusSpec"].get("podAntiAffinityTopologyKey") == "kubernetes.io/hostname"),
    # The grafana chart writes a PDB whenever podDisruptionBudget is set (no
    # enabled key).
    "Grafana": (_gfr.get("replicas", 1), {"enabled": bool(_gfr.get("podDisruptionBudget")),
                                         **(_gfr.get("podDisruptionBudget") or {})},
                _spread(_gfr.get("topologySpreadConstraints"))
                and all(c.get("labelSelector", {}).get("matchLabels") == _gf_sel
                        for c in _gfr.get("topologySpreadConstraints") or [])),
}
_repl_bad = [n for n, (r, pdb, spread) in _repl.items()
             if not (pdb.get("enabled") and r >= 2 and r > pdb.get("minAvailable", r) and spread)]
check(not _repl_bad and _cm["webhook"]["replicaCount"] >= 3,
      f"the replicated charts run 2 or more (the cert-manager webhook 3), a PDB below that, spread by hostname ({_repl_bad})")
# Alloy's instances split the cluster-wide targets only if they see each
# other: each advertises its pod's address (the node's, hostNetwork), never
# the 127.0.0.1 Alloy falls back to on nodes without eth0 or en0 (targets
# scraped twice, samples refused as out of order).
_alloy_v = _hr_values("platform/monitoring-collector/helmrelease.yaml")["alloy"]
check("--cluster.advertise-address=$(POD_IP):12345" in (_alloy_v.get("extraArgs") or [])
      and {"name": "POD_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}} in _alloy_v.get("extraEnv", [])
      and _alloy_v.get("clustering", {}).get("enabled") is True,
      "Alloy's instances advertise their pod's (the node's) address to their cluster peers, not loopback")
# Each Prometheus replica holds every series, so Alloy writes every sample
# to each by its pod's name, never through the Service (which would split
# them), and Grafana's queries stick to one replica.
_alloy_cfg = (ROOT / "platform/monitoring-collector/config.alloy").read_text()
_rw_urls = re.findall(r'(?m)^\s*url\s*=\s*"(http://[^"]*/api/v1/write)"', _alloy_cfg)
check(_rw_urls == [f"http://prometheus-monitoring-prometheus-{i}.prometheus-operated.mainbus-monitoring.svc:9090/api/v1/write"
                   for i in range(_pm["prometheusSpec"]["replicas"])]
      and _pm.get("service", {}).get("sessionAffinity") == "ClientIP",
      f"Alloy remote-writes to each of the {_pm['prometheusSpec']['replicas']} Prometheus replicas by pod name, "
      f"and the Service Grafana queries sticks a client to one replica ({_rw_urls})")
_gf_ua = _gfr["grafana.ini"].get("unified_alerting", {})
check(_gfr.get("headlessService") is True
      and _gf_ua.get("ha_peers") == "grafana-headless.mainbus-monitoring.svc:9094"
      and _gf_ua.get("ha_advertise_address") == "$__env{POD_IP}:9094",
      "Grafana's replicas gossip their alerting state through the chart's headless Service, each advertising its "
      "pod address (one notification, not one per replica)")
check(_gfr.get("livenessProbe", {}).get("httpGet") == {"path": "/healthz", "port": "grafana"}
      and _gfr.get("readinessProbe", {}).get("httpGet") == {"path": "/api/health", "port": "grafana"}
      and _gfr["readinessProbe"].get("timeoutSeconds", 1) >= 5,
      "Grafana's liveness asks only its web server (/healthz, no database), its readiness the database too "
      "(/api/health), with 5 s to answer")
_gf_env = {e: v for e, v in (_gfr.get("envValueFrom") or {}).items()}
check(_gf_env.get("GF_DATABASE_PASSWORD") == {"secretKeyRef": {"name": "grafana-config", "key": "database-password"}}
      and _gf_env.get("GF_SECURITY_SECRET_KEY") == {"secretKeyRef": {"name": "grafana-config", "key": "secret-key"}}
      and "password" not in _gfr["grafana.ini"].get("database", {}),
      "Grafana reads its database password and secret key from the generated Secret grafana-config, none in its "
      "values")
_hl_svc = _hl.get("service", {}).get("annotations", {})
check(_hl_svc.get("traefik.ingress.kubernetes.io/service.sticky.cookie") == "true",
      "Headlamp's Service carries Traefik's sticky cookie: the OIDC callback must reach the pod that began the login")
_acc_svc = next(d for d in yaml.safe_load_all((ROOT / "platform/backup/service.yaml").read_text()) if d)
check(_acc_svc["spec"].get("sessionAffinity") == "ClientIP",
      "the backup gateway's Service pins a client to one replica: a multipart upload streams inside one")
_cd = yaml.safe_load(tr_docs[("HelmChartConfig", "rke2-coredns")]["spec"]["valuesContent"])
check(_cd.get("podDisruptionBudget") == {"minAvailable": 1}, "CoreDNS has a PDB that keeps one replica")

# >>> Monitoring coverage (platform/monitoring-coverage.yaml) >>>
# The code's own checks: skipped with --env-only.
code_wide(True)
# Every platform/<dir> has an entry saying how it is observed, or a gap with
# its reason; every monitor it names exists and is one; every chart value it
# names is set; every MainBus alert it names is one; and every PodMonitor
# and ServiceMonitor under platform/ is in an entry, so the register cannot
# fall behind what Git declares.
_cov = yaml.safe_load((ROOT / "platform/monitoring-coverage.yaml").read_text()) or {}
_cov_entries = _cov.get("components") or []
_cov_kinds = {"monitor", "chart", "operator", "alloy"}
_cov_status = {"partial", "indirect", "none", "none needed"}
_cov_rules = yaml.safe_load((ROOT / "platform/monitoring-alerts/rules.yaml").read_text())
_cov_alerts = {r["alert"] for g in _cov_rules["spec"]["groups"] for r in g["rules"] if "alert" in r} \
    | {"MainBusAuthentikInvariantChanged"}  # sent by authentik's blueprint
_cov_names = [e.get("name") for e in _cov_entries]
# The components no MainBus alert sees down, each with its gap: nothing runs
# (cluster-access, namespaces), a job the chart's KubeJobFailed watches
# (vpn-leavers), nftables on the nodes (node-firewall), the backup store
# VM, not monitored at all (backup-store). Keep it short.
_COV_NO_DOWN_ALERT = {"cluster-access", "namespaces", "vpn-leavers", "node-firewall", "backup-store"}
check(_COV_NO_DOWN_ALERT <= set(_cov_names),
      f"monitoring coverage: NO_DOWN_ALERT names entries that exist {sorted(_COV_NO_DOWN_ALERT - set(_cov_names)) or ''}")
check(_cov_entries and len(_cov_names) == len(set(_cov_names)) and all(_cov_names),
      f"monitoring coverage: every entry has a name, used once ({len(_cov_entries)} entries)")
_cov_dirs = [d for e in _cov_entries for d in (e.get("dirs") or [])]
_platform_dirs = sorted(p.name for p in (ROOT / "platform").iterdir() if p.is_dir())
check(sorted(_cov_dirs) == _platform_dirs,
      f"monitoring coverage: every platform/<dir> is in exactly one entry "
      f"(missing {sorted(set(_platform_dirs) - set(_cov_dirs))}, unknown or repeated "
      f"{sorted(d for d in set(_cov_dirs) if d not in _platform_dirs or _cov_dirs.count(d) > 1)})")
_cov_monitors = set()


def _cov_value(file, dotted):
    hr = next((d for d in yaml.safe_load_all((ROOT / file).read_text()) if d and d.get("kind") == "HelmRelease"), None)
    node = (hr or {}).get("spec", {}).get("values", {})
    for k in dotted.split("."):
        if not isinstance(node, dict) or k not in node:
            return None
        node = node[k]
    return node


for e in _cov_entries:
    n = e.get("name")
    metrics = e.get("metrics")
    gap = e.get("gap")
    bad = []
    for m in metrics if isinstance(metrics, list) else [None]:
        kind = next(iter(m), None) if isinstance(m, dict) and len(m) == 1 else None
        if kind not in _cov_kinds:
            bad.append(f"unknown metrics item {m}")
        elif kind == "monitor":
            f = ROOT / m["monitor"]
            kinds = {d.get("kind") for d in yaml.safe_load_all(f.read_text()) if d} if f.is_file() else set()
            if not kinds & {"PodMonitor", "ServiceMonitor"}:
                bad.append(f"{m['monitor']} is not a PodMonitor or ServiceMonitor in Git")
            _cov_monitors.add(m["monitor"])
        elif kind == "chart":
            c = m["chart"] if isinstance(m["chart"], dict) else {}
            if not (ROOT / str(c.get("file"))).is_file() or _cov_value(c["file"], str(c.get("value"))) in (None, False):
                bad.append(f"chart value {c.get('value')} is not set in {c.get('file')}")
        elif kind == "alloy" and not (ROOT / m["alloy"]).is_file():
            bad.append(f"{m['alloy']} does not exist")
    unknown_alerts = sorted(set(e.get("alerts") or []) - _cov_alerts)
    if unknown_alerts:
        bad.append(f"not MainBus alerts {unknown_alerts}")
    if e.get("logs") not in ("pods", "journal", "none"):
        bad.append(f"logs is {e.get('logs')!r}")
    if gap is not None and not (isinstance(gap, dict) and gap.get("status") in _cov_status and gap.get("reason")):
        bad.append(f"gap needs a status of {sorted(_cov_status)} and a reason")
    if not metrics and gap is None:
        bad.append("no metrics of its own and no gap saying why")
    # An alert that fires when it is down (no
    # component may fail silently), or an exception of
    # NO_DOWN_ALERT, which has none and a gap saying why.
    if n in _COV_NO_DOWN_ALERT:
        if e.get("alerts") or gap is None:
            bad.append("is in NO_DOWN_ALERT: no alerts, and a gap saying why")
    elif not e.get("alerts"):
        bad.append("no MainBus alert fires when it is down (alerts is empty, and it is not in NO_DOWN_ALERT)")
    check(not bad, f"monitoring coverage: {n} {bad or ''}")
_git_monitors = sorted(str(shown(f)) for f in (ROOT / "platform").rglob("*.yaml")
                       if "/operators/" not in str(f)
                       and re.search(r"(?m)^kind: (PodMonitor|ServiceMonitor)\s*$", f.read_text()))
check(set(_git_monitors) <= _cov_monitors,
      f"monitoring coverage: every PodMonitor and ServiceMonitor under platform/ is in an entry "
      f"{sorted(set(_git_monitors) - _cov_monitors) or ''}")
# A finished component has a dashboard (ADR-0036; platform/README.md, "A
# finished component"): every entry with a platform/<dir> names its
# dashboards (files in platform/monitoring-metrics/dashboards), each
# platform/<dir>'s README links them, and every dashboard file belongs to
# an entry (one may serve several: backup.json is backup's and
# barman-cloud's). The short list below cannot have one, each for its reason.
NO_DASHBOARD = {
    "namespaces": "Namespace objects only, nothing runs",
    "cluster-access": "RBAC objects only, nothing runs; sign-ins are the API server's and authentik's",
    "vms": "KubeVirt's own dashboards (kubevirt/monitoring) are not vendored",
    "ci-runners": "its counters are scraped; Explore reads them",
}
_cov_dash = {}
_plat_rows = [ln for ln in (ROOT / "platform/README.md").read_text().splitlines() if ln.startswith("| `")]


def component_readmes(d):
    """platform/<d>/README.md, or where it has none, the READMEs its row in platform/README.md links."""
    own = ROOT / "platform" / d / "README.md"
    if own.is_file():
        return [own]
    rows = [r for r in _plat_rows if f"`{d}`" in r.split(" | ")[0]]
    return [ROOT / "platform" / m for r in rows for m in re.findall(r"\]\(([\w-]+/README\.md)\)", r)
            if (ROOT / "platform" / m).is_file()]


for e in _cov_entries:
    n, ds = e.get("name"), e.get("dashboards")
    if ds is None:
        check(not e.get("dirs") or n in NO_DASHBOARD,
              f"monitoring coverage: {n} names its dashboards (or is one of {sorted(NO_DASHBOARD)})")
        continue
    check(isinstance(ds, list) and ds and n not in NO_DASHBOARD
          and all(isinstance(f, str) and (DASH / f).is_file() for f in ds),
          f"monitoring coverage: {n}'s dashboards {ds} are files in {shown(DASH)}, and it is not in NO_DASHBOARD")
    for f in ds if isinstance(ds, list) else []:
        _cov_dash.setdefault(f, []).append(n)
    for d in e.get("dirs") or []:
        readmes = component_readmes(d)
        where = [str(shown(r)) for r in readmes] or "none: its own, or one its row in platform/README.md links"
        check(readmes and any(all(f"dashboards/{f}" in r.read_text() for f in ds or []) for r in readmes),
              f"monitoring coverage: platform/{d}'s README ({where}) links its dashboards {ds}")
check(sorted(_cov_dash) == sorted(f.name for f in dash_files),
      f"monitoring coverage: every dashboard file belongs to an entry "
      f"{sorted({f.name for f in dash_files} - set(_cov_dash)) or ''}")
code_wide(False)
# <<< Monitoring coverage <<<
# >>> log gates: collector redaction >>>
# Credentials never reach Loki (platform/monitoring-collector/README.md):
# every line Alloy ships passes loki.process "redact", whose rules are guarded stage.replace blocks. The static
# checks here read config.alloy as text (a small parser for Alloy's syntax) and refuse a pipeline that skips the
# redaction, a rule without a guard, a replacement that is not <redacted>, an expression RE2 would refuse, a
# line dropped for a secret. tests/collector runs the same rules on the pinned Alloy; the Python emulation below
# is the fast pre-check.
code_wide(True)


def _alloy_nodes(text, i=0, end=None):
    """The blocks and attributes of Alloy text between i and end: a list of dicts {name, label, pos, attrs, children}
    (blocks) and (key, raw value) pairs for attributes. Strings, backtick strings and comments are respected."""
    end = len(text) if end is None else end
    nodes = []
    while i < end:
        c = text[i]
        if c.isspace():
            i += 1
        elif text.startswith("//", i):
            i = text.index("\n", i) if "\n" in text[i:end] else end
        elif text.startswith("/*", i):
            i = text.index("*/", i) + 2
        elif c == "}":
            return nodes, i
        else:
            m = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*").match(text, i)
            assert m, f"config.alloy: cannot parse at {text[i:i + 40]!r}"
            name, i = m.group(0), m.end()
            while text[i] in " \t":
                i += 1
            label = None
            if text[i] == '"':
                j = i + 1
                while text[j] != '"':
                    j += 2 if text[j] == "\\" else 1
                label, i = text[i + 1:j], j + 1
                while text[i] in " \t":
                    i += 1
            if text[i] == "{":
                children, j = _alloy_nodes(text, i + 1, end)
                nodes.append({"name": name, "label": label, "pos": m.start(), "children": children})
                i = j + 1
            else:
                assert text[i] == "=", f"config.alloy: {name} is neither a block nor an attribute"
                i += 1
                j, depth = i, 0
                while j < end:
                    d = text[j]
                    if d == '"':
                        j += 1
                        while text[j] != '"':
                            j += 2 if text[j] == "\\" else 1
                    elif d == "`":
                        j = text.index("`", j + 1)
                    elif text.startswith("//", j):
                        j = text.index("\n", j)
                        continue
                    elif d in "([{":
                        depth += 1
                    elif d in ")]}":
                        depth -= 1
                    elif d == "\n" and depth <= 0:
                        break
                    j += 1
                nodes.append((name, text[i:j].strip(), m.start()))
                i = j
    return nodes, i


def _alloy_walk(nodes):
    for n in nodes:
        if isinstance(n, dict):
            yield n
            yield from _alloy_walk(n["children"])


def _alloy_attr(node, key):
    return next((v for k, v, _ in (c for c in node["children"] if isinstance(c, tuple)) if k == key), None)


def _alloy_blocks(node, name):
    return [c for c in node["children"] if isinstance(c, dict) and c["name"] == name]


_cr_text = (ROOT / "platform/monitoring-collector/config.alloy").read_text()
_cr_top, _ = _alloy_nodes(_cr_text)
_cr_blocks = {(n["name"], n["label"]): n for n in _cr_top if isinstance(n, dict)}
_cr_redact = _cr_blocks.get(("loki.process", "redact"))
_cr_forwards = {k: re.findall(r"[A-Za-z0-9_.]+", _alloy_attr(n, "forward_to") or "") for k, n in _cr_blocks.items()
                if _alloy_attr(n, "forward_to") is not None}
check(_cr_redact is not None and _cr_forwards.get(("loki.process", "redact")) == ["loki.write.monitoring.receiver"]
      and _cr_forwards.get(("loki.process", "pod_logs")) == ["loki.process.redact.receiver"]
      and _cr_forwards.get(("loki.source.journal", "node")) == ["loki.process.redact.receiver"],
      "collector: loki.process redact forwards only to loki.write monitoring, and pod_logs and the journal source only "
      "to redact")
check([k for k, f in _cr_forwards.items() if any(x.startswith("loki.write.") for x in f)
       and k != ("loki.process", "redact")] == [],
      "collector: no component but redact forwards to loki.write (a path around the redaction is refused)")
check(len(_alloy_blocks({"children": _cr_top}, "loki.source.file")) == 1
      and _cr_forwards.get(("loki.source.file", "pod_logs")) == ["loki.process.pod_logs.receiver"],
      "collector: the pod log files feed loki.process pod_logs")

_CR_SPECIFIC = {"authentik_email_body", "authentik_identifier", "forgejo_failed_login", "loki_query_text",
                "vaultwarden_sso_state", "vaultwarden_send", "postgres_values", "authentik_token_warnings",
                "authentik_path_token", "forgejo_invite_path"}
_CR_GENERIC = {"query_param", "structured", "bearer_basic", "jwt", "cookie", "url_userinfo", "discord", "age_sops",
               "wg_private", "sigv4", "pem", "explore_state", "pg_key_detail"}
_CR_DROP = "drop_loki_noise"
_CR_DROP_SELECTORS = [
    '{namespace="mainbus-monitoring", container="loki"} |= "error loading cache generation numbers"',
    # the warn twin Loki 3.7.8 writes with it (measured on the lab): one per sub-query, the same count
    '{namespace="mainbus-monitoring", container="loki"} |= "GetCacheGenNumbers" |= "deletion is not available for this tenant"',
]
_cr_bad, _cr_rules, _cr_matches = [], {}, []
if _cr_redact is not None:
    _cr_body_start = _cr_text.index('loki.process "redact" {')
    _cr_markers = sorted((m.start() + _cr_body_start, m.group(1))
                         for m in re.finditer(r"(?m)^\s*// rule: ([a-z_0-9]+)\s*$",
                                              _cr_text[_cr_body_start:_cr_text.index("\n}\n", _cr_body_start)]))
    _cr_names = [n for _, n in _cr_markers]
    if sorted(_cr_names) != sorted(_CR_SPECIFIC | _CR_GENERIC | {_CR_DROP}):
        _cr_bad.append(f"rule markers are {sorted(_cr_names)}")
    for c in _cr_redact["children"]:
        if isinstance(c, tuple):
            if c[0] != "forward_to":
                _cr_bad.append(f"attribute {c[0]}")
            continue
        if c["name"] != "stage.match":
            _cr_bad.append(f"{c['name']} outside a stage.match (lines are redacted by a guarded match)")
            continue
        rule = next((n for p, n in reversed(_cr_markers) if p < c["pos"]), None)
        selector = (_alloy_attr(c, "selector") or "")
        action = (_alloy_attr(c, "action") or '"keep"').strip('"')
        _cr_matches.append((rule, c, selector, action))
    check(not _cr_bad, f"collector: redact holds only stage.match blocks, each under a rule marker ({_cr_bad})")

_cr_drops = [(r, s) for r, c, s, a in _cr_matches if a == "drop"]
check(_cr_drops == [(_CR_DROP, "`" + _s + "`") for _s in _CR_DROP_SELECTORS]
      and not [n for n in _alloy_walk(_cr_top) if n["name"] == "stage.drop"],
      f"collector: the only things dropped are Loki's cache generation noise (the error and its warn twin), scoped to its container ({_cr_drops}); "
      "a secret's line is redacted, never dropped")

_cr_exprs = []  # (rule, selector, expression, parsed selector)
_cr_sel_bad, _cr_expr_bad, _cr_scope_bad = [], [], []


def _cr_selector(s):
    """(label matchers, literal guards) of a LogQL selector in backticks, or None."""
    m = re.fullmatch(r"`(\{[^}]*\})((?: \|= \"[^\"`]+\")*)`", s)
    if not m:
        return None
    return m.group(1), re.findall(r'\|= "([^"`]+)"', m.group(2))


for rule, c, selector, action in _cr_matches:
    if action == "drop":
        continue
    parsed = _cr_selector(selector)
    if parsed is None or not parsed[1]:
        _cr_sel_bad.append((rule, selector[:60]))
        continue
    if rule in _CR_SPECIFIC and not re.search(r'namespace="mainbus-[a-z-]+"', parsed[0]):
        _cr_scope_bad.append((rule, parsed[0]))
    if rule in _CR_GENERIC and parsed[0] != '{job=~".+"}':
        _cr_scope_bad.append((rule, parsed[0]))
    replaces = _alloy_blocks(c, "stage.replace")
    if not replaces:
        _cr_sel_bad.append((rule, "a stage.match with no stage.replace"))
    extra = [x["name"] for x in c["children"] if isinstance(x, dict) and x["name"] != "stage.replace"]
    if extra:
        _cr_sel_bad.append((rule, f"nested {extra}"))
    for rp in replaces:
        expr, repl = _alloy_attr(rp, "expression") or "", _alloy_attr(rp, "replace")
        if not (expr.startswith("`") and expr.endswith("`") and "\n" not in expr):
            _cr_expr_bad.append((rule, "expression is not a one line backtick string"))
            continue
        expr = expr[1:-1]
        groups = len(re.findall(r"(?<!\\)\((?!\?)", re.sub(r"\\\\", "", expr)))
        # one group, the value; R2 (structured) has one per shape of the value (a quoted one in \", " and ', and an
        # unquoted one), in alternatives of which one matches: the group that did not match is left alone
        if groups != 1 and not (rule == "structured" and groups == 4):
            _cr_expr_bad.append((rule, f"{groups} capturing groups"))
        if re.search(r"\(\?(?:=|!|<=|<!)|\\[1-9]", expr):
            _cr_expr_bad.append((rule, "lookaround or backreference (RE2 refuses them)"))
        if repl != '"<redacted>"':
            _cr_expr_bad.append((rule, f"replace is {repl}"))
        _cr_exprs.append((rule, parsed[0], parsed[1], expr))
check(not _cr_sel_bad and len(_cr_matches) > 40,
      f"collector: every rule block has at least one literal |= guard, no |~ alternation, only stage.replace inside "
      f"({_cr_sel_bad})")
check(not _cr_expr_bad,
      f"collector: every expression is a backtick string with exactly one capturing group (R2: one per shape of the "
      f"value, four), no lookaround or backreference, replaced by <redacted> ({_cr_expr_bad})")
check(not _cr_scope_bad and {r for r, *_ in _cr_exprs} == _CR_SPECIFIC | _CR_GENERIC,
      f"collector: the specific rules name their namespace, the generic ones use the selector {{job=~\".+\"}}, and every "
      f"rule of the list has a block ({_cr_scope_bad})")
_cr_qp = [e for r, _, _, e in _cr_exprs if r == "query_param"]
check(_cr_qp and all("token" in e and "code" in e and "state" in e and "%(?:25)*3[Dd]" in e and "%(?:25)*(?:26|3[Ff])" in e
                     and "5[Ff]" in e and "2[DdEe]" in e and "(?i)" in e for e in _cr_qp),
      "collector: query_param reaches flow_token (the token family), code, state, the percent-encoded, "
      "double and triple encoded separators and equals, and a name whose underscore, hyphen or dot is encoded "
      "(%5F, %2D, %2E)")

# Python's re against the sample table of tests/collector (Go's RE2 and Python agree on these expressions): each
# expression compiles, and the whole pipeline, emulated in order, turns each sample into its expected line.
_cr_samples = json.loads((ROOT / "tests/collector/samples/redaction.json").read_text())
_cr_compile_bad = []
_cr_compiled = []
for rule, labels_sel, guards, expr in _cr_exprs:
    try:
        _cr_compiled.append((rule, labels_sel, guards, re.compile(expr)))
    except re.error as e:
        _cr_compile_bad.append((rule, str(e)))
check(not _cr_compile_bad, f"collector: every expression compiles under Python re too ({_cr_compile_bad})")


def _cr_matchers(sel):
    out = []
    for k, op, v in re.findall(r'([a-z_]+)(=~|=)"([^"]*)"', sel):
        out.append((k, op, v))
    return out


def _cr_emulate(sample, skip=None):
    """The sample's line through the pipeline as Python re runs it; skip is the index of one stage.replace left out."""
    line, labels = sample["line"], {k: v for k, v in sample["labels"].items()}
    for _i, (_rule, sel, guards, rx) in enumerate(_cr_compiled):
        if _i == skip:
            continue
        if not all((lab.get(k, "") == v if op == "=" else re.fullmatch(v, labels.get(k, "")) is not None)
                   for k, op, v in _cr_matchers(sel) for lab in [labels]):
            continue
        if not all(g in line for g in guards):
            continue

        def sub(m, rx=rx):
            s, e = m.start(0), m.end(0)
            out, last = "", s
            for gi in range(1, (rx.groups or 0) + 1):
                if m.start(gi) < 0:
                    continue
                out += line[last:m.start(gi)] + "<redacted>"
                last = m.end(gi)
            return out + line[last:e]
        line = rx.sub(sub, line)
    return line


_cr_wrong = []
for _s in _cr_samples["must_redact"] + _cr_samples["accepted_over_redaction"]:
    _got = _cr_emulate(_s)
    if _got not in [_s["expected"]] + _s.get("also_expected", []):
        _cr_wrong.append(_s["name"])
for _s in _cr_samples["must_pass"]:
    if _cr_emulate(_s) != _s["line"]:
        _cr_wrong.append(_s["name"])
check(not _cr_wrong and len(_cr_samples["must_redact"]) > 40,
      f"collector: Python re, with the pipeline's guards in order, redacts every sample of tests/collector/samples "
      f"as expected and leaves the others alone (not: {_cr_wrong})")

# Ablation: a guard or an expression somebody deletes must be noticed. Each stage.replace is left out in turn: at
# least one must_redact sample has to come out differently, so every guard has a sample of its own (a sample that
# combines several names lets another guard mask the one that went missing).
_cr_ablation_bad = []
_cr_full = [_cr_emulate(_s) for _s in _cr_samples["must_redact"]]
for _i, (_rule, _sel, _guards, _rx) in enumerate(_cr_compiled):
    if all(_cr_emulate(_s, skip=_i) == _f for _s, _f in zip(_cr_samples["must_redact"], _cr_full)):
        _cr_ablation_bad.append(f"{_rule} |= {' |= '.join(_guards)}: {_rx.pattern[:40]}")
check(not _cr_ablation_bad and len(_cr_compiled) > 70,
      f"collector: leaving out any one of the {len(_cr_compiled)} stage.replace stages changes the output for at least one "
      f"must_redact sample (every guard has a sample of its own; not: {_cr_ablation_bad})")

_cr_suite = SUITES_TOML.get("collector") or {}
check(sorted(_cr_suite) == ["paths", "run", "seconds", "what"]
      and {"platform/monitoring-collector/", "tests/collector/"} <= set(_cr_suite["paths"].split())
      and _cr_suite["run"] == ["uv run python tests/collector/test_redaction.py",
                               "uv run python tests/collector/test_certificates.py"],
      "collector: tests/suites.toml has the suite collector, over platform/monitoring-collector/ and tests/collector/, "
      "the redaction and the certificate probes")
_cr_ws = release["toolchain"]["workstation"].get("alloy") or {}
_cr_ver = release["monitoring"]["alloy"]["version"]
check(_cr_ws.get("version") == _cr_ver and _cr_ver in _cr_ws.get("url", "")
      and re.fullmatch(r"[0-9a-f]{64}", str(_cr_ws.get("sha256", "")))
      and _cr_ws.get("binaries") == [{"name": "alloy", "path": "alloy-linux-amd64"}],
      f"collector: toolchain.workstation.alloy is pinned to monitoring.alloy.version ({_cr_ver}), by sha256, "
      "unpacking only the alloy binary")
code_wide(False)
# <<< log gates: collector redaction <<<

# >>> The hcloud sample (ADR-0038) >>>
# mainbus test renders environments/hcloud-sample into out/hcloud-sample
# (tests/render/render.yml): what Flux gets there, and that the libvirt
# templates are not rendered for it. The RKE2 config and the node firewall
# with two addresses per node are checked further down. Only
# where the data root has the sample (mainbus test's), which render.yml then
# rendered.
check(not SAMPLES or ENV_ONLY or HCLOUD_SAMPLE in HCLOUD_RENDERED,
      f"mainbus test rendered the hcloud sample ({HCLOUD_RENDERED})")
# The node firewall's evaluator (hcloud and aws samples below): loads a
# ruleset into a network namespace of its own and runs a packet through
# the listed rules.
_PROTO = {"tcp": 6, "udp": 17, "icmp": 1, "vrrp": 112}


def _nft_load(path):
    r = subprocess.run(["unshare", "-rn", "sh", "-c", 'nft -f "$1" && nft -j list table inet mainbus', "sh",
                        str(path)], capture_output=True, text=True)
    return r, (json.loads(r.stdout or '{"nftables": []}')["nftables"] if r.returncode == 0 else [])


def _in_net(addr, el):
    """Whether IPv4 addr is the set element or value el (address, prefix, range)."""
    a = int(ip_address(addr))
    if isinstance(el, dict) and "prefix" in el:
        n = ip_network(f"{el['prefix']['addr']}/{el['prefix']['len']}")
    elif isinstance(el, dict) and "range" in el:
        return int(ip_address(el["range"][0])) <= a <= int(ip_address(el["range"][1]))
    elif ":" in str(el):
        return False
    else:
        n = ip_network(str(el))
    return int(n.network_address) <= a <= int(n.broadcast_address)


def _verdict(objs, pkt):
    """What the listed ruleset does with pkt ({hook, iifname, saddr, proto,
    dport}: a new connection to a unicast address): the first rule whose
    every match holds gives its verdict, else the chain's policy. A match
    this evaluator does not know fails the check."""
    sets = {o["set"]["name"]: o["set"].get("elem", []) for o in objs if "set" in o}
    chain = next((o["chain"] for o in objs if "chain" in o and o["chain"].get("hook") == pkt["hook"]), None)
    if chain is None:
        return "accept"
    for r in (o["rule"] for o in objs if "rule" in o and o["rule"]["chain"] == chain["name"]):
        ok = True
        for x in r["expr"]:
            if "accept" in x or "drop" in x:
                if ok:
                    return "accept" if "accept" in x else "drop"
                break
            m = x.get("match")
            if m is None:
                continue  # limit, counter, log: no verdict of their own
            left, right, op = m["left"], m["right"], m.get("op", "==")
            vals = right["set"] if isinstance(right, dict) and "set" in right else (
                right if isinstance(right, list) else [right])
            payload = left.get("payload") or {}
            if (left.get("meta") or {}).get("key") in ("iif", "iifname"):
                hit = pkt["iifname"] in vals
            elif "ct" in left:
                hit = "new" in vals
            elif "fib" in left:
                hit = "unicast" in vals
            elif (payload.get("protocol"), payload.get("field")) == ("ip", "saddr"):
                hit = (any(_in_net(pkt["saddr"], e) for e in sets.get(right[1:], []))
                       if isinstance(right, str) and right.startswith("@")
                       else any(_in_net(pkt["saddr"], v) for v in vals))
            elif (payload.get("protocol"), payload.get("field")) == ("ip", "protocol"):
                hit = _PROTO.get(pkt["proto"]) in [_PROTO.get(v, v) for v in vals]
            elif payload.get("protocol") in ("tcp", "udp") and payload.get("field") == "dport":
                hit = pkt["proto"] == payload["protocol"] and pkt.get("dport") in vals
            elif payload.get("protocol") in ("tcp", "udp", "icmp", "ip6", "icmpv6"):
                hit = False  # a source port, an ICMP type, IPv6: never these packets
            else:
                check(False, f"the firewall evaluator knows the match {m}")
                hit = False
            ok = hit if op in ("==", "in") else not hit
            if not ok:
                break
    return chain.get("policy", "accept")


for HC in HCLOUD_RENDERED:
    HCLOUD_OUT = OUT / HC
    _h_cm = yaml.safe_load((HCLOUD_OUT / "mainbus-environment.yaml").read_text())
    check(_h_cm["data"] == FLUX_VARS.get(HC),
          f"{HC}: the rendered ConfigMap mainbus-environment holds exactly its Flux variables "
          "(the public addresses from provider.yml)")
    _h_vars = _h_cm["data"]
    _h_pa = provider_file(HC)["all"]["vars"]["mainbus_provider_addresses"]
    check((_h_vars.get("ingress_ip"), _h_vars.get("vpn_ip")) == (str(_h_pa["loadbalancer"]), str(_h_pa["vpn"]))
          and "forgejo_ssh_ip" not in _h_vars,
          f"{HC}: ingress_ip is the Load Balancer's IPv4, vpn_ip the VPN Floating IP, no forgejo_ssh_ip")
    _h_fi = yaml.safe_load((HCLOUD_OUT / "flux-instance.yaml").read_text())
    check(_h_fi["spec"]["sync"]["path"] == f"clusters/{HC}"
          and (not LV or _h_fi["spec"].get("kustomize") == fi["spec"].get("kustomize")),
          f"{HC}: the FluxInstance syncs clusters/{HC} with the same patches as local's")
    for _name in ("flux-sync-secret.yaml", "sops-age-secret.yaml", "authentication-config.yaml",
                  "rke2-cluster-access.yaml", "rke2-canal-wireguard.yaml"):
        check(bool(list(yaml.safe_load_all((HCLOUD_OUT / _name).read_text()))), f"{HC}: {_name} renders")
    _h_libvirt = sorted(n for n in ("network.xml", "pool.xml", "domain.xml", "combustion.sh", "combustion-fwcfg.sh",
                                    "backup-store-domain.xml", "kube-vip.yaml") if (HCLOUD_OUT / n).exists())
    check(not _h_libvirt, f"{HC}: no libvirt template (VMs, network, kube-vip) is rendered {_h_libvirt or ''}")

    # The seed of each server (hcloud_nodes): valid bash, run in
    # the rescue system only, writing the role first_boot's script, the same
    # one libvirt_vm gives a VM (local's combustion.sh, rendered with the same
    # key and release), to the seed labelled combustion, and formatting the
    # data and images Volumes with the labels node_base finds them by.
    _h_seed_nodes = sorted(nodes_of(HC))
    check(sorted(p.name.removesuffix("-seed.sh") for p in HCLOUD_OUT.glob("*-seed.sh")) == _h_seed_nodes,
          f"{HC}: a seed script rendered for every node ({_h_seed_nodes})")
    for _n in _h_seed_nodes:
        _seed_path = HCLOUD_OUT / f"{_n}-seed.sh"
        _seed = _seed_path.read_text() if _seed_path.exists() else ""
        _r = subprocess.run(["bash", "-n", str(_seed_path)], capture_output=True, text=True)
        check(_r.returncode == 0, f"{HC} {_n}: the seed script is valid bash {_r.stderr.strip()}")
        _b64 = re.search(r"^echo ([A-Za-z0-9+/=]+) \| base64 -d > \"\$mnt/combustion/script\"$", _seed, re.M)
        _fb = base64.b64decode(_b64.group(1)).decode() if _b64 else ""
        # The libvirt render has the script a local VM gets, to compare with.
        if LV:
            check(_fb == (OUT / "combustion.sh").read_text().replace(RENDER_NODE, _n),
                  f"{HC} {_n}: the seed carries first_boot's script, the one a local VM gets, for {_n}")
        check(re.search(r"^mkfs\.ext4 -q -F -L combustion \"\$seed\"$", _seed, re.M) is not None
              and re.search(r"^mkfs\.ext4 -q -F -L longhorn \"\$data\"$", _seed, re.M) is not None
              and re.search(r"^mkfs\.xfs -q -f -n ftype=1 -L rke2-images \"\$images\"$", _seed, re.M) is not None,
              f"{HC} {_n}: the seed formats the seed (combustion), data (longhorn) and images (rke2-images)"
              " Volumes, the labels node_base finds")
        check("/etc/mainbus-firstboot" in _seed and "findmnt -n -o SOURCE /" in _seed
              and _seed.index("findmnt -n -o SOURCE /") < _seed.index("mkfs."),
              f"{HC} {_n}: the seed refuses a booted node and a / on a disk before it formats anything")
        check(not re.search(r"/dev/sd|/dev/vd|/dev/nvme", _seed.replace("/dev/sd* | /dev/vd* | /dev/nvme*", "")),
              f"{HC} {_n}: the seed names the Volumes by id, never a server disk")
    _nb_label = yaml.safe_load((ROOT / "ansible/roles/node_base/defaults/main.yml").read_text())["node_base_images_label"]
    check(_nb_label == "rke2-images", "the images Volume's label in the seed is node_base's node_base_images_label")

    # Two addresses per node (ADR-0038, "Network"): RKE2's
    # node-ip, its join address, kube-proxy's metrics and the firewall's nodes
    # set are the private mainbus_node_ip; ansible_host (the Primary IPv4 that
    # SSH uses) is node-external-ip and in tls-san, nowhere else in the config.
    _h_nodes = nodes_of(HC)
    _h_names = sorted(_h_nodes)
    _h_priv = {h: str(v["mainbus_node_ip"]) for h, v in _h_nodes.items()}
    _h_pub = {h: str(v["ansible_host"]) for h, v in _h_nodes.items()}
    _h_e = env_file(HC)["all"]["vars"]["mainbus_env"]
    _h_lb_ip = str(_h_e["hcloud"]["network"]["loadbalancer_ip"])
    _h_cfg = {n: (yaml.safe_load((HCLOUD_OUT / f"rke2-config-{n}.yaml").read_text())
                  if (HCLOUD_OUT / f"rke2-config-{n}.yaml").exists() else {}) for n in _h_names[:2]}
    _h_first, _h_join = (_h_cfg[n] for n in _h_names[:2])
    check(bool(_h_first) and "server" not in _h_first
          and _h_join.get("server") == f"https://{_h_priv[_h_names[0]]}:9345",
          f"{HC}: the first server initialises, the next joins it on its private address "
          f"({_h_join.get('server')})")
    for _n, _c in _h_cfg.items():
        check(_c.get("node-ip") == _h_priv[_n] and _c.get("node-external-ip") == _h_pub[_n]
              and f"metrics-bind-address={_h_priv[_n]}:10249" in (_c.get("kube-proxy-arg") or []),
              f"{HC}: {_n}'s node-ip and kube-proxy's metrics are its private address, node-external-ip "
              f"its public one ({_c.get('node-ip')}, {_c.get('node-external-ip')}, {_c.get('kube-proxy-arg')})")
        # RKE2 advertises node-external-ip as the API server's address when
        # advertise-address is unset (k3s pkg/cli/server/server.go at the commit
        # RKE2 v1.36.5 pins): the kubernetes Service's endpoints, and the
        # supervisor addresses every agent takes from them, would be the public
        # addresses, where Hetzner's Firewall closes 6443 and 9345.
        check(_c.get("advertise-address") == _h_priv[_n],
              f"{HC}: {_n}'s API server advertises its private address, not node-external-ip "
              f"({_c.get('advertise-address')})")
        check(_c.get("tls-san") == [str(_h_pa["loadbalancer"]), f"api.{_h_e['domain']}"]
              + [a for h in _h_names for a in (_h_priv[h], _h_pub[h], h)],
              f"{HC}: {_n}'s tls-san is the Load Balancer's IPv4, the API name and both addresses and "
              f"the name of each server ({_c.get('tls-san')})")
        _h_where = sorted({k for k, v in _c.items() if set(_h_pub.values()) & set(re.findall(r"[\d.]+", str(v)))})
        check(_h_where == ["node-external-ip", "tls-san"],
              f"{HC}: {_n}'s public addresses are only in node-external-ip and tls-san ({_h_where})")
    if LV:
        check(not {"advertise-address", "node-external-ip"} & (set(first) | set(joiner)),
              f"{RENDERED_ENV}: one address per node, so neither advertise-address nor node-external-ip is written")
    # The same in the template: ansible_host is printed only as node-external-ip
    # and in tls-san; everything else takes mainbus_node_ip.
    _cfg_lines = (RKE2_ROLE / "templates/config.yaml.j2").read_text().splitlines()
    _tls_at = _cfg_lines.index("tls-san:") if "tls-san:" in _cfg_lines else -1
    _tls_end = min([i for i, ln in enumerate(_cfg_lines) if i > _tls_at and re.match(r"[a-z]", ln)] or [len(_cfg_lines)])
    _cfg_bad = [ln for i, ln in enumerate(_cfg_lines)
                if re.search(r"\{\{[^}]*ansible_host", ln)
                and not (ln == "node-external-ip: {{ ansible_host }}" or _tls_at < i < _tls_end)]
    check(_tls_at >= 0 and not _cfg_bad and "node-ip: {{ mainbus_node_ip }}" in _cfg_lines,
          f"config.yaml.j2 prints ansible_host only as node-external-ip and in tls-san, node-ip is mainbus_node_ip "
          f"{_cfg_bad or ''}")
    check("ansible_host" not in (RKE2_ROLE / "vars/main.yml").read_text()
          and "hostvars[item].mainbus_node_ip" in rke2_main and "hostvars[item].ansible_host" not in rke2_main,
          "rke2_server joins and probes the other servers on mainbus_node_ip, never ansible_host (vars, tasks)")
    # kube-vip only on libvirt: the hcloud API is on the Load Balancer, and a
    # node that had the static pod loses it.
    _kv_path = "{{ rke2_server_kube_vip_manifest }}"
    _kv = [t for t in rke2_main_tasks if (t.get("ansible.builtin.template") or {}).get("dest") == _kv_path
           or (t.get("ansible.builtin.file") or {}).get("path") == _kv_path]
    check(len(_kv) == 2 and (_kv[0].get("ansible.builtin.template") or {}).get("src") == "kube-vip.yaml.j2"
          and rke2_vars.get("rke2_server_kube_vip_manifest") == "/var/lib/rancher/rke2/agent/pod-manifests/kube-vip.yaml"
          and _kv[0].get("when") == "mainbus_provider == 'libvirt'"
          and (_kv[1].get("ansible.builtin.file") or {}).get("state") == "absent"
          and _kv[1].get("when") == "mainbus_provider != 'libvirt'"
          and not (HCLOUD_OUT / "kube-vip.yaml").exists(),
          "the kube-vip static pod is installed on libvirt only and removed on any other provider")
    # rke2-canal on hcloud, whatever the backend: flannel on the private
    # Network's interface and the pods' MTU from Hetzner's 1450. One
    # HelmChartConfig serves the whole cluster (each server writes the same
    # file), so not an interface name but a regex of every node's private
    # address, which flannel matches against each interface's addresses
    # (flannel v0.28.9, pkg/ipmatch; unchanged in v0.28.11).
    _h_ip_re = "^(" + "|".join(re.escape(_h_priv[h]) for h in _h_names) + ")$"
    for _b, _port, _mtu in (("wireguard", 51820, 1450 - 80), ("vxlan", None, 1450 - 50)):
        _f = HCLOUD_OUT / f"rke2-canal-{_b}.yaml"
        _v = yaml.safe_load(yaml.safe_load(_f.read_text())["spec"]["valuesContent"]) if _f.exists() else {}
        _fl = (_v or {}).get("flannel") or {}
        check(_fl == {"backend": _b, **({"backendPort": _port} if _port else {}), "regexIface": _h_ip_re}
              and (_v or {}).get("calico") == {"vethuMTU": _mtu},
              f"{HC}: rke2-canal with {_b}: flannel on the interface holding the private address, pod MTU "
              f"{_mtu} ({_v})")
        _rx = re.compile(_fl.get("regexIface") or "^$")
        check(all(_rx.search(a) for a in _h_priv.values())
              and not [a for a in list(_h_pub.values()) + [_h_lb_ip, "10.0.1.111", "110.0.1.11"] if _rx.search(a)],
              f"{HC}: flannel's interface regex matches every private node address and no other ({_b})")
    _canal_writes = [t for t in rke2_main_tasks
                     if (t.get("ansible.builtin.template") or {}).get("src") == "canal-config.yaml.j2"]
    check(len(_canal_writes) == 1 and "mainbus_provider == 'hcloud'" in str(_canal_writes[0].get("when")),
          "rke2_server writes rke2-canal's values on hcloud whatever the backend")
    # The kubeconfig and every kubectl of the roles through the API endpoint:
    # the VIP on libvirt, the Load Balancer's IPv4 on hcloud.
    _kc = (ROOT / "ansible/roles/kubeconfig/tasks/main.yml").read_text()
    check("mainbus_api_endpoint" in _kc and "mainbus_vip" not in _kc
          and "{{ mainbus_api_endpoint }}:6443" in str(GROUP_VARS_ALL.get("mainbus_rke2_kubectl_vip")),
          "the kubeconfig and the kubectl of the roles go through mainbus_api_endpoint")
    # Its cluster, user and context are mainbus-<env>, not RKE2's "default", so
    # several environments' kubeconfigs merge without hiding each other.
    _kc_tasks = yaml.safe_load(_kc)
    _kc_write = next((t for t in _kc_tasks
                      if (t.get("ansible.builtin.copy") or {}).get("dest") == "{{ mainbus_kubeconfig }}"), {})
    check((_kc_write.get("vars") or {}).get("kubeconfig_name") == "mainbus-{{ mainbus_environment }}"
          and all(f"'{k}': " in _kc_write["ansible.builtin.copy"]["content"]
                  for k in ("clusters", "users", "contexts", "current-context"))
          and _kc_write.get("no_log") is True,
          "the admin kubeconfig names its cluster, user and context mainbus-<env>, unlogged")

    # The API's health check (ADR-0038, "The API's health check"): RKE2
    # v1.36.5 leaves --anonymous-auth unset when --authentication-config is
    # given, so on hcloud the authentication configuration admits anonymous
    # requests on /readyz alone, for the Load Balancer's http check. The API
    # server refuses a reload that changes `anonymous`, so the first start's
    # configuration carries the same stanza. Not on libvirt: the lab's running
    # API servers would refuse that reload.
    _anon = {"enabled": True, "conditions": [{"path": "/readyz"}]}
    for _d, _want in ((HCLOUD_OUT, _anon), *([(OUT, None)] if LV else [])):
        _real = yaml.safe_load((_d / "authentication-config.yaml").read_text())
        _empty = yaml.safe_load((_d / "authentication-config-empty.yaml").read_text())
        check(_real.get("anonymous") == _empty.get("anonymous") == _want and _empty.get("jwt") == [],
              f"{_d.name}: the authentication configuration and the first start's carry the same anonymous stanza "
              f"({_want}): {_real.get('anonymous')}, {_empty.get('anonymous')}")

    # The node firewall on hcloud: the nodes set from mainbus_node_ip, the
    # operators rule narrowed to SSH, the Load Balancer (10.0.2.10) on 6443
    # only, VRRP from the nodes on the private interface, and a forward chain
    # that drops VRRP from pods. Loaded into a namespace of its own like
    # local's, then each packet is run through the listed ruleset.
    FW_LISTENING_HCLOUD = {**{k: v for k, v in FW_LISTENING.items() if k != ("udp", 8472)},
                           ("tcp", 22): {"operators"},
                           ("tcp", 6443): {"lb", "nodes", "pods"},
                           ("udp", 51820): {"nodes"}}
    _H_PRIVATE_IF = "enp7s0"
    # The run checks the API from the controller on the endpoint alone on
    # hcloud, never on the node's public address, where 6443 is closed; on
    # local on the node (localhost's name in the render) and the VIP.
    _h_targets = json.loads((HCLOUD_OUT / "firewall-api-targets.json").read_text())
    if LV:
        _l_targets = json.loads((OUT / "firewall-api-targets.json").read_text())
        check(_h_targets == [str(_h_pa["loadbalancer"])] and _l_targets == ["localhost", str(fw_e["api_vip"])],
              f"the node firewall checks the API on the Load Balancer alone on hcloud ({_h_targets}), on the node "
              f"and the VIP on {RENDERED_ENV} ({_l_targets})")
    else:
        check(_h_targets == [str(_h_pa["loadbalancer"])],
              f"the node firewall checks the API on the Load Balancer alone on hcloud ({_h_targets})")

    if NFT.returncode != 0:
        print("SKIP the hcloud firewall rulesets were not loaded: nft or unshare is missing on this workstation")
    else:
        _h_loaded, _h_objs = _nft_load(HCLOUD_OUT / "firewall.nft")
        _hr_loaded, _hr_objs = _nft_load(HCLOUD_OUT / "firewall-restricted.nft")
        check(_h_loaded.returncode == 0 and _hr_loaded.returncode == 0,
              f"{HC}: the kernel accepts the firewall rulesets, open and restricted "
              f"{_h_loaded.stderr.strip()} {_hr_loaded.stderr.strip()}")
        _h_base = [(o["chain"]["hook"], o["chain"]["policy"]) for o in _h_objs if "chain" in o and "hook" in o["chain"]]
        check(_h_base == [("input", "drop"), ("forward", "accept")],
              f"{HC}: two base chains, input with policy drop and forward with policy accept ({_h_base})")
        _h_fwd = [o["rule"] for o in _h_objs if "rule" in o and o["rule"]["chain"] == "forward"]
        check(len(_h_fwd) == 1 and any("drop" in x for x in _h_fwd[0]["expr"]),
              f"{HC}: the forward chain has one rule, a drop ({len(_h_fwd)})")
        _h_sets = {o["set"]["name"]: o["set"].get("elem", []) for o in _h_objs if "set" in o}

        def _in_set(name, a):
            return any(_in_net(a, e) for e in _h_sets.get(name, []))

        check(all(_in_set("nodes_v4", a) for a in _h_priv.values())
              and all(_in_set("nodes_v4", str(ip_network(n).broadcast_address)) for n in _h_e["firewall"]["node_networks"])
              and not [a for a in list(_h_pub.values()) + [_h_lb_ip] if _in_set("nodes_v4", a)],
              f"{HC}: the nodes set holds the private addresses and node_networks, no public address and "
              f"not the Load Balancer ({_h_sets.get('nodes_v4')})")
        check(_in_set("lb_v4", _h_lb_ip) and not _in_set("lb_v4", str(ip_address(_h_lb_ip) + 1))
              and not _in_set("lb_v4", str(ip_address(_h_lb_ip) - 1)),
              f"{HC}: the lb set is the Load Balancer's {_h_lb_ip} alone ({_h_sets.get('lb_v4')})")
        # The source-set analysis of local's ruleset, with hcloud's sources.
        _h_allowed = set()
        for _r in (o["rule"] for o in _h_objs if "rule" in o and o["rule"]["chain"] == "input"):
            _src, _proto, _ports = None, None, []
            for _x in _r["expr"]:
                _m = _x.get("match")
                if _m and _m["left"].get("payload", {}).get("field") == "saddr" and str(_m["right"]).startswith("@"):
                    _src = _m["right"][1:].rsplit("_", 1)[0]
                elif _m and _m["left"].get("payload", {}).get("field") == "dport":
                    _proto = _m["left"]["payload"]["protocol"]
                    _ports = _m["right"]["set"] if isinstance(_m["right"], dict) else [_m["right"]]
            if _src and any("accept" in _x for _x in _r["expr"]):
                _h_allowed |= {(_src, _proto, _p) for _p in _ports}
        _h_expected = {(s, pr, po) for (pr, po), who in FW_LISTENING_HCLOUD.items() for s in who}
        check(_h_allowed == _h_expected,
              f"{HC}: every listening port is open to exactly its sources (missing "
              f"{sorted(_h_expected - _h_allowed)}, extra {sorted(_h_allowed - _h_expected)})")

        def _pkt(saddr, proto, dport=None, iif=_H_PRIVATE_IF, hook="input"):
            return {"hook": hook, "iifname": iif, "saddr": saddr, "proto": proto, "dport": dport}

        # A pod on another node: an address of the second /24 of the pod network.
        _node2, _pod, _op = _h_priv[_h_names[1]], str(NETS[HC]["pod"][261]), "198.51.100.7"
        _cases = [
            ("the Load Balancer reaches the API", _h_objs, _pkt(_h_lb_ip, "tcp", 6443), "accept"),
            *[(f"the Load Balancer does not reach {p}", _h_objs, _pkt(_h_lb_ip, "tcp", p), "drop")
              for p in (2379, 2380, 9345, 10250, 2381, 10249, 10257, 10259, 12345)],
            ("the Load Balancer reaches SSH while operator_sources is open", _h_objs, _pkt(_h_lb_ip, "tcp", 22), "accept"),
            ("the Load Balancer does not reach SSH once operator_sources is restricted", _hr_objs,
             _pkt(_h_lb_ip, "tcp", 22), "drop"),
            ("a listed operator reaches SSH", _hr_objs, _pkt(_op, "tcp", 22, "eth0"), "accept"),
            ("a listed operator does not reach the API on a node", _hr_objs, _pkt(_op, "tcp", 6443, "eth0"), "drop"),
            ("nobody reaches the API on a node's public address while operator_sources is open", _h_objs,
             _pkt(_op, "tcp", 6443, "eth0"), "drop"),
            ("another node reaches the API and the supervisor", _h_objs, _pkt(_node2, "tcp", 9345), "accept"),
            ("VRRP from a node on the private interface", _h_objs, _pkt(_node2, "vrrp"), "accept"),
            ("no VRRP from a node's address on the public interface", _h_objs, _pkt(_node2, "vrrp", iif="eth0"), "drop"),
            ("no VRRP from the Load Balancer", _h_objs, _pkt(_h_lb_ip, "vrrp"), "drop"),
            ("no VRRP from a pod on this node", _h_objs, _pkt(_pod, "vrrp", iif="cali1234"), "drop"),
            ("no VRRP from a public address", _h_objs, _pkt(_h_pub[_h_names[1]], "vrrp", iif="eth0"), "drop"),
            ("a pod's VRRP to another node is dropped in forward", _h_objs,
             _pkt(_pod, "vrrp", iif="cali1234", hook="forward"), "drop"),
            ("a pod's other traffic is forwarded", _h_objs, _pkt(_pod, "tcp", 443, "cali1234", "forward"), "accept"),
            ("VRRP that is not a pod's is forwarded", _h_objs, _pkt(_node2, "vrrp", hook="forward"), "accept"),
        ]
        for _what, _objs, _p, _want in _cases:
            _got = _verdict(_objs, _p)
            check(_got == _want, f"{HC} firewall: {_what} ({_got})")
        if LV:
            # Local's ruleset through the same evaluator: the operator (the libvirt
            # gateway) still reaches the API on the nodes, and nothing filters forward.
            _l_loaded, _l_objs = _nft_load(FW_RENDERED)
            _l_op = str(fw_e["firewall"]["operator_sources"][0]).split("/")[0]
            check(_verdict(_l_objs, _pkt(_l_op, "tcp", 6443, "eth0")) == "accept"
                  and _verdict(_l_objs, _pkt(str(NETS[RENDERED_ENV]["pod"][261]), "vrrp", iif="cali1234",
                                             hook="forward")) == "accept"
                  and _verdict(_l_objs, _pkt(_l_op, "tcp", 2379, "eth0")) == "drop",
                  f"{RENDERED_ENV} firewall through the evaluator: the operator reaches the API, not etcd; forward is not "
              "filtered")

# >>> The platform as Flux builds it (ADR-0038, "Addresses") >>>
# Every platform path a Flux Kustomization of the environment applies,
# built with the pinned kubectl as kustomize-controller builds it: its
# spec.components appended to the path's kustomization.yaml
# (tests/render/flux_build.py). Not substituted: ${var} stays literal.
check(os.access(KUBECTL, os.X_OK), f"kubectl at {KUBECTL} (mainbus tools)")


def flux_build(env):
    """{Flux Kustomization name: its documents}, and the failed builds."""
    built, failed = {}, []
    for name, path, comps in flux_kustomizations(DATA_ROOT, env, values=FLUX_VARS.get(env)):
        r = flux_kustomize(ROOT / path, comps)
        if r.returncode != 0:
            failed.append(f"{name} ({path} {comps}): {r.stderr.strip()[:300]}")
            continue
        built[name] = [d for d in yaml.safe_load_all(r.stdout) if isinstance(d, dict)]
    return built, failed


def walk_values(node, path=()):
    """Every (path, dict) in a chart's values."""
    if isinstance(node, dict):
        yield path, node
        for k, v in node.items():
            yield from walk_values(v, path + (str(k),))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from walk_values(v, path + (str(i),))


def chart_values(doc):
    """A HelmRelease's values, or a HelmChartConfig's valuesContent parsed."""
    if doc.get("kind") == "HelmRelease":
        return (doc.get("spec") or {}).get("values") or {}
    if doc.get("kind") == "HelmChartConfig":
        return yaml.safe_load((doc.get("spec") or {}).get("valuesContent") or "") or {}
    return {}


def one(docs, kind, name):
    return next((d for d in docs if d.get("kind") == kind and d["metadata"].get("name") == name), {})


FLUX_BUILT = {}
for env in ENVS:
    FLUX_BUILT[env], _failed = flux_build(env)
    check(len(FLUX_BUILT[env]) >= 20 and not _failed,
          f"{env}: every platform path of its Flux Kustomizations builds with its components "
          f"({len(FLUX_BUILT[env])} built) {_failed or ''}")
    # allocateLoadBalancerNodePorts only on a LoadBalancer Service: the API
    # server refuses it on any other type. In rendered Services, and in a
    # chart's postRenderer patch, which adds it to a Service the chart makes
    # from its values: there some values must still ask for a LoadBalancer.
    _alloc = []
    for name, docs in FLUX_BUILT[env].items():
        for d in docs:
            spec = d.get("spec") or {}
            if d.get("kind") == "Service" and "allocateLoadBalancerNodePorts" in spec \
                    and spec.get("type") != "LoadBalancer":
                _alloc.append(f"{name}: Service {d['metadata'].get('name')} ({spec.get('type')})")
            if d.get("kind") == "HelmRelease":
                _patches = [pt for r in spec.get("postRenderers") or []
                            for pt in (r.get("kustomize") or {}).get("patches") or []]
                _lb_values = [p for p, v in walk_values(chart_values(d)) if v.get("type") == "LoadBalancer"]
                if any("allocateLoadBalancerNodePorts" in str(pt.get("patch", "")) for pt in _patches) \
                        and not _lb_values:
                    _alloc.append(f"{name}: HelmRelease {d['metadata'].get('name')} postRenderer")
    check(not _alloc, f"{env}: allocateLoadBalancerNodePorts only on a Service of type LoadBalancer {_alloc or ''}")
    # externalIPs (CVE-2020-8554, policy/service.yaml above): on hcloud the
    # VPN Floating IP on wg-portal-wireguard alone (on aws the VPN's
    # floating private address, the same ${vpn_ip}), on libvirt none.
    _ext_built = sorted((name, d["metadata"].get("name"), tuple(d["spec"]["externalIPs"]))
                        for name, docs in FLUX_BUILT[env].items() for d in docs
                        if d.get("kind") == "Service" and (d.get("spec") or {}).get("externalIPs"))
    # The customer Flux policies (policy/flux.yaml) never judge the platform:
    # its Flux objects, which name no serviceAccountName, are in flux-system
    # or a platform namespace, never a customer one (no platform namespace
    # carries the customer label, checked above), and each component
    # Kustomization of the environment is in flux-system.
    _flux_groups = {g for g, _ in CUSTOMER_FLUX_RULES.values()} | {"source.toolkit.fluxcd.io"}
    _in_customer = sorted(f"{name}: {d['kind']} {d['metadata'].get('namespace')}/{d['metadata'].get('name')}"
                          for name, docs in FLUX_BUILT[env].items() for d in docs
                          if str(d.get("apiVersion", "")).split("/")[0] in _flux_groups
                          and str(d["metadata"].get("namespace", "")).startswith("c-"))
    _ks_ns = sorted({f"{d['metadata']['name']} in {d['metadata'].get('namespace')}"
                     for fk in cluster_files(DATA_ROOT, env) for d in yaml.safe_load_all(Path(fk).read_text())
                     if isinstance(d, dict) and d.get("kind") == "Kustomization"
                     and str(d.get("apiVersion", "")).startswith("kustomize.toolkit.fluxcd.io/")
                     and d["metadata"].get("namespace") != "flux-system"})
    check(not _in_customer and not _ks_ns,
          f"{env}: the platform's Flux objects are outside customer namespaces, its Kustomizations in flux-system, "
          f"so the customer Flux policies never judge them {_in_customer + _ks_ns or ''}")
    check(_ext_built == ([("wg-portal", "wg-portal-wireguard", ("${vpn_ip}",))] if env in CLOUD_ENVS else []),
          f"{env}: " + ("the only Service with externalIPs is wg-portal-wireguard, with ${vpn_ip}"
                        if env in CLOUD_ENVS else "no Service has externalIPs") + f" {_ext_built or ''}")

# No LoadBalancer Service and no kube-vip annotation on hcloud or aws:
# nothing serves either there (ADR-0038, "Addresses"; ADR-0046, "Ingress and
# the API"). In what Flux applies: the rendered manifests, the charts'
# values (a HelmRelease's, the HelmChartConfig's valuesContent) and the
# postRenderer patches.
LB_TEXT = re.compile(r"""^\s*(["']?type["']?:\s*["']?LoadBalancer\b|["']?kube-vip\.io/loadbalancerIPs["']?:)""", re.M)
for env in CLOUD_ENVS:
    _prov = provider_of(env)
    _lb = []
    for name, docs in FLUX_BUILT[env].items():
        for d in docs:
            where = f"{name}: {d.get('kind')} {d['metadata'].get('name')}"
            if d.get("kind") == "Service" and (d.get("spec") or {}).get("type") == "LoadBalancer":
                _lb.append(where)
            if "kube-vip.io/loadbalancerIPs" in yaml.safe_dump(d) or "allocateLoadBalancerNodePorts" in yaml.safe_dump(d):
                _lb.append(f"{where} (kube-vip annotation or allocateLoadBalancerNodePorts)")
            _vals = chart_values(d)
            if _vals and (LB_TEXT.search(yaml.safe_dump(_vals))
                          or [p for p, v in walk_values(_vals) if v.get("type") == "LoadBalancer"]):
                _lb.append(f"{where} (values)")
    check(not _lb, f"{env}: no LoadBalancer Service, kube-vip annotation or allocateLoadBalancerNodePorts "
                   f"in what Flux applies {sorted(set(_lb)) or ''}")
    _ks = {n: c for n, _, c in flux_kustomizations(DATA_ROOT, env, values=FLUX_VARS.get(env))}
    check(all(_ks.get(n) == [_prov] for n in ("traefik", "wg-portal"))
          and not [n for n, c in _ks.items() if c and n not in ("traefik", "wg-portal") + RECEIVER_KS],
          f"{env}: traefik and wg-portal select their {_prov} Component, and nothing else does but the alert "
          f"receiver's {RECEIVER_KS} { {n: c for n, c in _ks.items() if c} }")
    # The aws Components are the hcloud ones (layouts/README.md): each
    # includes ../hcloud and holds nothing else.
    if _prov == "aws":
        _awsc = {n: yaml.safe_load((ROOT / f"platform/{n}/aws/kustomization.yaml").read_text())
                 for n in ("traefik", "wg-portal")}
        check(all(d.get("kind") == "Component" and d.get("components") == ["../hcloud"]
                  and set(d) == {"apiVersion", "kind", "components"} for d in _awsc.values()),
              f"{env}: platform/traefik/aws and platform/wg-portal/aws include ../hcloud and nothing else {_awsc}")

    # Traefik (platform/traefik/hcloud): the libvirt values but for the
    # service block and the trusted IPs, which are the Load Balancer's /32
    # alone; no host port added (no git-ssh entrypoint).
    _tr = FLUX_BUILT[env].get("traefik", [])
    _htv = chart_values(one(_tr, "HelmChartConfig", "rke2-traefik"))
    _trusted = {"trustedIPs": ["${ingress_trusted_ips}"]}

    def _strip(v):
        v = json.loads(json.dumps(v))
        v.pop("service", None)
        for ep in ("web", "websecure"):
            for k in ("proxyProtocol", "forwardedHeaders"):
                (v.get("ports", {}).get(ep) or {}).pop(k, None)
        return v
    check(bool(_htv) and _strip(_htv) == _strip(tv),
          f"{env}: Traefik's {_prov} values equal the libvirt ones but for service and the trusted IPs")
    check(_htv.get("service") == {"spec": {"type": "ClusterIP"}},
          f"{env}: Traefik's Service is a ClusterIP: no kube-vip annotation, no allocateLoadBalancerNodePorts")
    _hp = _htv.get("ports") or {}
    check(all((_hp.get(ep) or {}).get(k) == _trusted for ep in ("web", "websecure")
              for k in ("proxyProtocol", "forwardedHeaders"))
          and not any("trustedIPs" in json.dumps(tp.get(ep) or {}) for ep in tp)
          and not any(_hp[ep].get(k, {}).get("insecure") for ep in _hp for k in ("proxyProtocol", "forwardedHeaders")),
          f"{env}: web and websecure trust PROXY protocol and forwarded headers from ${{ingress_trusted_ips}} "
          "alone, never insecure; the libvirt values trust no proxy")
    check("git-ssh" not in _hp and {p.get("hostPort") for p in _hp.values()} - {None} == set()
          and {p.get("hostPort") for p in tp.values()} - {None} == set(),
          f"{env}: no git-ssh entrypoint, and the {_prov} values add no host port (web and websecure keep the "
          "chart's 80 and 443)")
    if _prov == "hcloud":
        _h_lb_ip = ip_address(env_file(env)["all"]["vars"]["mainbus_env"]["hcloud"]["network"]["loadbalancer_ip"])
        check(FLUX_VARS[env].get("ingress_trusted_ips") == f"{_h_lb_ip}/32"
              and (not LV or "ingress_trusted_ips" not in FLUX_VARS[RENDERED_ENV]),
              f"{env}: ingress_trusted_ips is the Load Balancer's /32 ({FLUX_VARS[env].get('ingress_trusted_ips')}), "
              "and libvirt has no such variable")
    else:
        # The Network Load Balancer's subnet, never the nodes' (a node's
        # address there would let any pod's traffic through the node claim
        # to be a proxy), and nothing wider than the VPC's.
        _a_net = env_file(env)["all"]["vars"]["mainbus_env"]["aws"]["network"]
        _a_trusted = ip_network(str(FLUX_VARS[env].get("ingress_trusted_ips")), strict=False)
        check(str(_a_trusted) == str(ip_network(str(_a_net["loadbalancer"])))
              and not _a_trusted.overlaps(ip_network(str(_a_net["nodes"])))
              and _a_trusted.subnet_of(ip_network(str(_a_net["cidr"])))
              and (not LV or "ingress_trusted_ips" not in FLUX_VARS[RENDERED_ENV]),
              f"{env}: ingress_trusted_ips is the load balancer subnet aws.network.loadbalancer ({_a_trusted}), "
              "inside the VPC and apart from the nodes' subnet, and libvirt has no such variable")
    _tks = cluster_spec(env, "traefik")
    check(_tks.get("healthChecks") == [{"apiVersion": "apps/v1", "kind": "DaemonSet", "name": "rke2-traefik",
                                        "namespace": "kube-system"}] and not _tks.get("healthCheckExprs"),
          f"{env}: the traefik Kustomization checks Traefik's DaemonSet, not a LoadBalancer Service's status")

    # wg-portal (platform/wg-portal/hcloud): the VPN Floating IP in
    # externalIPs of a ClusterIP Service, public port 51821 to the
    # container's 51820, which is the port vpn.endpoint names.
    _wg = one(FLUX_BUILT[env].get("wg-portal", []), "Service", "wg-portal-wireguard")
    _wgs = _wg.get("spec") or {}
    _ep = str(env_file(env)["all"]["vars"]["mainbus_env"]["vpn"]["endpoint"])
    check(_wgs.get("type") == "ClusterIP" and _wgs.get("externalIPs") == ["${vpn_ip}"]
          and _wgs.get("ports") == [{"name": "wireguard", "port": 51821, "targetPort": "wireguard", "protocol": "UDP"}]
          and not (_wg["metadata"].get("annotations") or {}) and "allocateLoadBalancerNodePorts" not in _wgs
          and _wgs.get("externalTrafficPolicy") == "Cluster",
          f"{env}: wg-portal-wireguard is a ClusterIP with ${{vpn_ip}} in externalIPs, UDP 51821 to the "
          "container's wireguard port, no annotation")
    check(env not in HCLOUD_RESERVED or _ep == f"{FLUX_VARS[env].get('vpn_ip')}:51821",
          f"{env}: vpn.endpoint is the VPN Floating IP on the Service's port 51821 ({_ep})")
    # On aws ${vpn_ip} is the floating private address the Elastic IP is
    # translated to; the peers dial the Elastic IP (provider.yml).
    if _prov == "aws":
        _a_vpn = ((provider_file(env).get("all") or {}).get("vars") or {}).get("mainbus_provider_addresses", {})
        check(env not in AWS_RESERVED or _ep == f"{_a_vpn.get('vpn')}:51821",
              f"{env}: vpn.endpoint is the VPN's Elastic IP on the Service's port 51821 ({_ep})")
        check(FLUX_VARS[env].get("vpn_ip")
              == str(env_file(env)["all"]["vars"]["mainbus_env"]["aws"]["network"]["vpn_private_ip"]),
              f"{env}: vpn_ip is the floating private address aws.network.vpn_private_ip, which kube-proxy matches "
              f"({FLUX_VARS[env].get('vpn_ip')})")

    # Each Component changes only what its README names, and the lab's
    # build of the same path is the rest: Traefik's values; wg-portal's
    # Service. Forgejo has no Component since Git over SSH went: what Flux
    # applies of it is the lab's.
    def _key(d):
        return (d.get("kind"), d["metadata"].get("namespace"), d["metadata"].get("name"))

    _changes = {
        "traefik": ({("HelmChartConfig", "kube-system", "rke2-traefik")}, set()),
        "wg-portal": ({("Service", "mainbus-vpn", "wg-portal-wireguard")}, set()),
        "forgejo": (set(), set()),
    }
    # Without a libvirt render there is no lab build to compare with.
    if LV:
        for _n, (_changed, _added) in _changes.items():
            _lab = {_key(d): d for d in FLUX_BUILT[RENDERED_ENV].get(_n, [])}
            _hc = {_key(d): d for d in FLUX_BUILT[env].get(_n, [])}
            _altered = sorted(str(k) for k in set(_lab) - _changed if _hc.get(k) != _lab[k])
            _unchanged = sorted(str(k) for k in _changed if k not in _hc or _hc[k] == _lab.get(k))
            check(bool(_lab) and set(_hc) - set(_lab) == _added and not _altered and not _unchanged,
                  f"{env}: {_n}'s {_prov} build changes only {sorted(k[2] for k in _changed) or 'nothing'} and adds "
                  f"{sorted(k[0] for k in _added) or 'nothing'}; the rest is the lab's"
                  + (f" (added {sorted(str(k) for k in set(_hc) - set(_lab) - _added)}, changed {_altered}, "
                     f"unchanged {_unchanged})" if set(_hc) - set(_lab) != _added or _altered or _unchanged else ""))
# What the lab gets is untouched: no Component selected but its alert
# receiver's, so the libvirt manifests (and the LoadBalancer Services
# kube-vip announces) as before.
if LV:
    _lab_ks = flux_kustomizations(DATA_ROOT, RENDERED_ENV, values=FLUX_VARS.get(RENDERED_ENV))
    check(not [c for n, _, c in _lab_ks if c and n not in RECEIVER_KS],
          f"{RENDERED_ENV}: no Flux Kustomization selects a Component but the alert receiver's {RECEIVER_KS} "
          "(the libvirt manifests as before)")
# The alert receiver
# (https://docs.hardstaq.com/mainbus/alerts.html#receivers):
# monitoring-metrics and monitoring-alerts select exactly the Component of
# environment.yml's alerting, webhook or discord, through the one variable
# alerting_receiver; the other receiver's files are no part of what the
# environment's Flux sees.
for env in ENVS:
    _ks = {n: (p, c) for n, p, c in flux_kustomizations(DATA_ROOT, env, values=FLUX_VARS.get(env))}
    _raw = {n: c for n, _, c in flux_kustomizations(DATA_ROOT, env)}
    _want = alerting_receiver(env_file(env)["all"]["vars"]["mainbus_env"])
    check(all(_raw.get(n) == ["${alerting_receiver}"] and _ks[n][1] == [_want]
              and (ROOT / _ks[n][0] / _want / "kustomization.yaml").is_file() for n in RECEIVER_KS),
          f"{env}: {RECEIVER_KS} select the receiver's Component {_want} (components: [${{alerting_receiver}}]) "
          f"{ {n: _raw.get(n) for n in RECEIVER_KS} }")
# <<< The platform as Flux builds it <<<

# >>> node_base on hcloud: the VPN address and the private interface
# (ADR-0038, "Addresses" and "Network") >>>
# What render.yml renders for each server of the sample, and the scripts
# the role copies; tests/node_base runs the reconcile on the stub API.
NB = ROOT / "ansible/roles/node_base"
for HC in HCLOUD_RENDERED:
    HCLOUD_OUT = OUT / HC
    _h_node1 = sorted(nodes_of(HC))[0]
    _h_servers = sorted(p.name.removesuffix("-keepalived.conf") for p in HCLOUD_OUT.glob("*-keepalived.conf"))
    _h_env = yaml.safe_load((DATA_ROOT / f"environments/{HC}/inventory/environment.yml").read_text())["all"]
    _h_ips = {n: h["mainbus_node_ip"] for n, h in _h_env["children"]["mainbus_nodes"]["hosts"].items()}
    check(_h_servers == sorted(_h_ips), f"{HC}: keepalived.conf rendered for every server ({_h_servers})")
    for _i, _n in enumerate(sorted(_h_ips)):
        _ka = (HCLOUD_OUT / f"{_n}-keepalived.conf").read_text()
        _peers = re.search(r"unicast_peer \{\n(.*?)\n\s*\}", _ka, re.S)
        _peers = _peers.group(1).split() if _peers else []
        _inst = re.search(r"vrrp_instance mainbus_vpn \{(.*)\n\}", _ka, re.S)
        _inst = _inst.group(1) if _inst else ""
        _lines = [ln.split("#")[0].strip() for ln in _inst.splitlines() if ln.split("#")[0].strip()]
        check(_peers == [_h_ips[m] for m in sorted(_h_ips) if m != _n]
              and f"unicast_src_ip {_h_ips[_n]}" in _lines and f"priority {200 - _i}" in _lines
              and {"state BACKUP", "nopreempt", "advert_int 1", "check_unicast_src", "no_virtual_ipaddress",
                   "interface enp7s0"} <= set(_lines)
              and "virtual_ipaddress {" not in _ka and "strict_mode" not in _ka
              and all(f'notify_{s.lower()} "/etc/mainbus/keepalived/notify {s}"' in _lines
                      for s in ("MASTER", "BACKUP", "FAULT", "STOP"))
              and f'script "/etc/mainbus/keepalived/etcd-health http://{_h_ips[_n]}:2381/health"' in _ka
              and "script_user root" in _ka and "enable_script_security" in _ka,
              f"{HC} {_n}: keepalived.conf: unicast VRRP to the other servers only (check_unicast_src), no"
              " virtual address, BACKUP with nopreempt, priority by inventory order, the etcd track script on the"
              " private address, notify scripts for every state")
        _nm = (HCLOUD_OUT / f"{_n}-mainbus-private.nmconnection").read_text()
        check(all(ln in _nm.splitlines() for ln in (
                  "interface-name=enp7s0", "mtu=1450", "method=manual", f"address1={_h_ips[_n]}/32",
                  "route1=10.0.0.1/32", "route2=10.0.0.0/16,10.0.0.1", "never-default=true", "[ipv6]")),
              f"{HC} {_n}: the private interface's keyfile: the address as /32, the gateway on-link, the"
              " Network through it, MTU 1450, never the default route")
        _conf = dict(ln.split("=", 1) for ln in (HCLOUD_OUT / f"{_n}-mainbus-vpn-address.conf").read_text().splitlines()
                     if ln and not ln.startswith("#"))
        check(_conf.get("MAINBUS_VPN_ADDRESS") == str(_h_pa["vpn"])
              and _conf.get("MAINBUS_VPN_FLOATING_IP") == f"mainbus-{HC}-vpn"
              and _conf.get("MAINBUS_HCLOUD_ENDPOINT") == "https://api.hetzner.cloud/v1"
              and _conf.get("MAINBUS_ETCD_HEALTH_URL") == f"http://{_h_ips[_n]}:2381/health"
              and _conf.get("MAINBUS_TOKEN_FILE") == "/etc/mainbus/hcloud-failover.token"
              and _conf.get("MAINBUS_TEXTFILE") == "/run/mainbus-vpn-address.prom"
              and not any(re.fullmatch(r"[A-Za-z0-9]{64}", v) for v in _conf.values()),
              f"{HC} {_n}: the reconcile's configuration names provider.yml's VPN address, the Floating IP by"
              " name, Hetzner over https, the token file and no token")
    # keepalived and the node firewall's VRRP rule agree: the rule
    # names the interface keepalived speaks on, VRRP version 3 is IP protocol
    # 112, the one the rule accepts, and every server's unicast source and
    # every peer it sends to is in the nodes set on that interface.
    _ka_all = {_n: (HCLOUD_OUT / f"{_n}-keepalived.conf").read_text() for _n in sorted(_h_ips)}
    _ka_ifaces = {m for _ka in _ka_all.values() for m in re.findall(r"^\s*interface (\S+)$", _ka, re.M)}
    _ka_srcs = {m for _ka in _ka_all.values() for m in re.findall(r"^\s*unicast_src_ip (\S+)$", _ka, re.M)}
    _ka_peers = {p for _ka in _ka_all.values()
                 for _b in re.findall(r"unicast_peer \{\n(.*?)\n\s*\}", _ka, re.S) for p in _b.split()}
    _fw_vrrp = [ln.strip() for ln in (HCLOUD_OUT / "firewall.nft").read_text().splitlines()
                if "ip protocol 112" in ln and "accept" in ln]
    check(len(_ka_ifaces) == 1 and len(_fw_vrrp) == 1 and _fw_vrrp[0].startswith(f'iifname "{min(_ka_ifaces)}" ')
          and "ip saddr @nodes_v4" in _fw_vrrp[0]
          and all(re.search(r"^\s*version 3$", _ka, re.M) for _ka in _ka_all.values())
          and _ka_srcs == _ka_peers == set(_h_ips.values()),
          f"{HC}: keepalived's interface {sorted(_ka_ifaces)}, VRRPv3 and its peers match the node firewall's"
          f" VRRP rule {_fw_vrrp}")
    if NFT.returncode == 0:
        _ka_verdicts = {a: _verdict(_h_objs, {"hook": "input", "iifname": min(_ka_ifaces, default=""), "saddr": a,
                                              "proto": "vrrp", "dport": None}) for a in sorted(_ka_srcs)}
        check(set(_ka_verdicts.values()) == {"accept"},
              f"{HC}: the node firewall accepts each server's VRRP on keepalived's interface ({_ka_verdicts})")
    _h_addr = (HCLOUD_OUT / f"{_h_node1}-mainbus-addresses.service").read_text()
    check(f"ExecStart=/usr/sbin/ip address replace {_h_pa['vpn']}/32 dev lo" in _h_addr
          and re.search(r"^Before=.*\brke2-server\.service\b", _h_addr, re.M) is not None
          and "Type=oneshot" in _h_addr and "RemainAfterExit=yes" in _h_addr
          and not re.search(r"^ExecStop", _h_addr, re.M),
          f"{HC}: mainbus-addresses.service puts the VPN Floating IP on lo before RKE2, and no stop removes it")
    _h_svc = (HCLOUD_OUT / f"{_h_node1}-mainbus-vpn-address.service").read_text()
    _h_timer = (HCLOUD_OUT / f"{_h_node1}-mainbus-vpn-address.timer").read_text()
    check("ExecStart=/usr/bin/bash /etc/mainbus/vpn-address /etc/mainbus/vpn-address.conf" in _h_svc
          and "Type=oneshot" in _h_svc and "OnUnitActiveSec=15s" in _h_timer and "OnActiveSec=15s" in _h_timer
          and "WantedBy=timers.target" in _h_timer,
          f"{HC}: the reconcile runs as a oneshot unit, every 15 s from its timer")
_local_nb = sorted(p.name for p in OUT.glob("*keepalived*")) + sorted(p.name for p in OUT.glob("*vpn-address*"))
check(not _local_nb, f"{RENDERED_ENV}: node_base renders nothing of hcloud's {_local_nb or ''}")
# The scripts: valid bash; the token only from its file and only to curl's
# stdin (--config -), never an argument or the environment.
_nb_scripts = {f: (NB / "files" / f).read_text() for f in
               ("mainbus-vpn-address.sh", "mainbus-etcd-health.sh", "mainbus-vrrp-notify.sh")}
for _f in _nb_scripts:
    check(subprocess.run(["bash", "-n", str(NB / "files" / _f)], capture_output=True).returncode == 0,
          f"node_base: {_f} is valid bash")
_va = _nb_scripts["mainbus-vpn-address.sh"]
_va_uses = [ln.strip() for ln in _va.splitlines() if re.search(r"\$\{?token(?![_A-Za-z])", ln)]
check(_va_uses == ["token=${token//[[:space:]]/}", "[[ $token =~ ^[A-Za-z0-9]{64}$ ]] || fail \"the failover token in"
                   " $token_file is not 64 letters and digits\"",
                   "status=$(printf 'header = \"Authorization: Bearer %s\"\\n' \"$token\" |"]
      and "curl --config - " in _va and "export" not in _va,
      "node_base: the reconcile hands the token to curl only as a config line on stdin, never as an argument")
_eh = "\n".join(ln for ln in _nb_scripts["mainbus-etcd-health.sh"].splitlines() if not ln.lstrip().startswith("#"))
check("--max-time 2" in _eh and "serializable" not in _eh and '"health":"true"' in _eh,
      "node_base: the etcd check is linearizable (no serializable=true) with curl --max-time 2, healthy only on"
      " \"health\":\"true\"")
# The tasks: the token written with no_log before keepalived and the timer
# start (tests/node_base/hcloud.yml checks the order too), only on hcloud.
check(any(t.get("ansible.builtin.include_tasks") == "hcloud.yml" and t.get("when") == "mainbus_provider == 'hcloud'"
          for t in nb_tasks),
      "node_base: the hcloud tasks run only on hcloud")
# Alloy reads the reconcile's textfile under the host's /run, a directory
# every node has (no textfile error on libvirt).
_alloy = (ROOT / "platform/monitoring-collector/config.alloy").read_text()
_unix = re.search(r'prometheus\.exporter\.unix "node" \{(.*?)\n\}', _alloy, re.S)
check(_unix is not None and re.search(r'textfile \{\s*directory = "/host/root/run"\s*\}', _unix.group(1)) is not None
      and _nb_defaults["node_base_vpn_address_textfile"] == "/run/mainbus-vpn-address.prom",
      "Alloy's unix exporter reads *.prom files from the host's /run, where the reconcile writes its metrics")
# <<< node_base on hcloud <<<
# <<< The hcloud sample <<<
# >>> The aws sample (ADR-0046) >>>
# mainbus test renders environments/aws-sample into out/aws-sample
# (tests/render/render.yml): what Flux gets there, that neither the libvirt
# nor the hcloud templates are rendered for it, the first-boot seed and the
# format script of each instance, two addresses per node, the API on the
# load balancer, the node firewall with the load balancer's subnet, and
# node_base's VPN address files. Only where the data root has the sample
# (mainbus test's), which render.yml then rendered; an aws environment of
# another data root gets the same where mainbus check rendered it.
check(not SAMPLES or ENV_ONLY or AWS_SAMPLE in AWS_RENDERED,
      f"mainbus test rendered the aws sample ({AWS_RENDERED})")
# Each node's address over VRRP and the load balancer's packets arrive on
# the instance's one network interface (ENA on Nitro: ens5).
_A_IF = "ens5"
FW_LISTENING_AWS = {**FW_LISTENING, ("tcp", 22): {"operators"}, ("tcp", 6443): {"lb", "nodes", "pods"}}
for AE in AWS_RENDERED:
    AWS_OUT = OUT / AE
    _a_e = env_file(AE)["all"]["vars"]["mainbus_env"]
    _a_net = _a_e["aws"]["network"]
    _a_pa = provider_file(AE)["all"]["vars"]["mainbus_provider_addresses"]
    _a_pv = provider_file(AE)["all"]["vars"]["mainbus_provider_aws"]
    _a_nodes = nodes_of(AE)
    _a_names = sorted(_a_nodes)
    _a_priv = {h: str(v["mainbus_node_ip"]) for h, v in _a_nodes.items()}
    _a_pub = {h: str(v["ansible_host"]) for h, v in _a_nodes.items()}
    _a_cm = yaml.safe_load((AWS_OUT / "mainbus-environment.yaml").read_text())
    check(_a_cm["data"] == FLUX_VARS.get(AE),
          f"{AE}: the rendered ConfigMap mainbus-environment holds exactly its Flux variables "
          "(the load balancer's Elastic IP from provider.yml, the VPN's floating private address)")
    _a_vars = _a_cm["data"]
    check((_a_vars.get("ingress_ip"), _a_vars.get("vpn_ip"), _a_vars.get("ingress_trusted_ips"))
          == (str(_a_pa["loadbalancer"]), str(_a_net["vpn_private_ip"]), str(_a_net["loadbalancer"]))
          and "forgejo_ssh_ip" not in _a_vars,
          f"{AE}: ingress_ip is the load balancer's Elastic IP, vpn_ip the floating private address, "
          "ingress_trusted_ips the load balancer's subnet, no forgejo_ssh_ip")
    _a_fi = yaml.safe_load((AWS_OUT / "flux-instance.yaml").read_text())
    check(_a_fi["spec"]["sync"]["path"] == f"clusters/{AE}"
          and (not LV or _a_fi["spec"].get("kustomize") == fi["spec"].get("kustomize")),
          f"{AE}: the FluxInstance syncs clusters/{AE} with the same patches as local's")
    for _name in ("flux-sync-secret.yaml", "sops-age-secret.yaml", "authentication-config.yaml",
                  "rke2-cluster-access.yaml"):
        check(bool(list(yaml.safe_load_all((AWS_OUT / _name).read_text()))), f"{AE}: {_name} renders")
    _a_other = sorted(n.name for n in AWS_OUT.iterdir()
                      if n.name in ("network.xml", "pool.xml", "domain.xml", "combustion.sh", "combustion-fwcfg.sh",
                                    "backup-store-domain.xml", "kube-vip.yaml")
                      or n.name.endswith(("-seed.sh", "-mainbus-private.nmconnection", "-mainbus-vpn-address.conf")))
    check(not _a_other, f"{AE}: no libvirt template (VMs, network, kube-vip) and nothing of hcloud's (seed, private "
                        f"interface, Hetzner's reconcile configuration) is rendered {_a_other or ''}")

    # The seed of each instance (aws_nodes, tasks/first_boot.yml): the role
    # first_boot's script, the one a local VM gets (rendered with the same
    # key and release), as combustion/script of an ext4 labelled combustion;
    # and the format script run over SSH after the first boot.
    check(sorted(p.name.removesuffix("-combustion.sh") for p in AWS_OUT.glob("*-combustion.sh")) == _a_names
          and sorted(p.name.removesuffix("-format.sh") for p in AWS_OUT.glob("*-format.sh")) == _a_names,
          f"{AE}: a first-boot script and a format script rendered for every node ({_a_names})")
    _fb_text = (ROOT / "ansible/roles/aws_nodes/tasks/first_boot.yml").read_text()
    check("name: first_boot" in _fb_text and "- combustion" in _fb_text and "combustion/script" in _fb_text
          and "/dev/sdh" in (ROOT / "ansible/roles/aws_nodes/vars/main.yml").read_text(),
          "aws_nodes builds the seed from the role first_boot's script, as combustion/script of an ext4 labelled "
          "combustion, attached at /dev/sdh")
    for _i, _n in enumerate(_a_names):
        _fb = (AWS_OUT / f"{_n}-combustion.sh").read_text()
        _r = subprocess.run(["bash", "-n", str(AWS_OUT / f"{_n}-combustion.sh")], capture_output=True, text=True)
        check(_r.returncode == 0, f"{AE} {_n}: the first-boot script is valid bash {_r.stderr.strip()}")
        if LV:
            check(_fb == (OUT / "combustion.sh").read_text().replace(RENDER_NODE, _n),
                  f"{AE} {_n}: the seed carries first_boot's script, the one a local VM gets, for {_n}")
        check("/root/.ssh/authorized_keys" in _fb and "TESTTOKEN" not in _fb,
              f"{AE} {_n}: the first-boot script gives root its public key and carries not the cluster's token")
        _fmt_path = AWS_OUT / f"{_n}-format.sh"
        _fmt = _fmt_path.read_text()
        _r = subprocess.run(["bash", "-n", str(_fmt_path)], capture_output=True, text=True)
        check(_r.returncode == 0, f"{AE} {_n}: the format script is valid bash {_r.stderr.strip()}")
        _fv = re.findall(r"^format_volume '([^']+)' (\S+) (\S+)$", _fmt, re.M)
        check([(f, lb) for _, f, lb in _fv] == [("ext4", "longhorn"), ("xfs", "rke2-images")]
              and all(re.fullmatch(r"/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_vol[0-9a-f]{17}", p)
                      for p, _, _ in _fv)
              and "blkid -p" in _fmt and "mkfs.xfs -q -n ftype=1" in _fmt
              and _fmt.index("blkid -p") < _fmt.index("mkfs.ext4 -q"),
              f"{AE} {_n}: the format script formats the data (ext4 longhorn) and images (XFS ftype=1 rke2-images) "
              f"volumes by their NVMe volume ids, only after blkid -p found nothing {_fv}")
        check(not re.search(r"/dev/(sd|xvd|nvme)[a-z0-9]", _fmt),
              f"{AE} {_n}: the format script names the volumes by id, never a device name")

    # Two addresses per node (as on hcloud): RKE2's node-ip, its join address
    # and kube-proxy's metrics are the fixed private mainbus_node_ip;
    # ansible_host (the node's Elastic IP) is node-external-ip and in
    # tls-san, nowhere else.
    _a_cfg = {n: (yaml.safe_load((AWS_OUT / f"rke2-config-{n}.yaml").read_text())
                  if (AWS_OUT / f"rke2-config-{n}.yaml").exists() else {}) for n in _a_names[:2]}
    _a_first, _a_join = (_a_cfg[n] for n in _a_names[:2])
    check(bool(_a_first) and "server" not in _a_first
          and _a_join.get("server") == f"https://{_a_priv[_a_names[0]]}:9345",
          f"{AE}: the first server initialises, the next joins it on its private address ({_a_join.get('server')})")
    for _n, _c in _a_cfg.items():
        check(_c.get("node-ip") == _a_priv[_n] and _c.get("node-external-ip") == _a_pub[_n]
              and _c.get("advertise-address") == _a_priv[_n]
              and f"metrics-bind-address={_a_priv[_n]}:10249" in (_c.get("kube-proxy-arg") or []),
              f"{AE}: {_n}'s node-ip, advertise-address and kube-proxy's metrics are its private address, "
              f"node-external-ip its Elastic IP ({_c.get('node-ip')}, {_c.get('node-external-ip')})")
        check(_c.get("tls-san") == [str(_a_pa["loadbalancer"]), f"api.{_a_e['domain']}"]
              + [a for h in _a_names for a in (_a_priv[h], _a_pub[h], h)],
              f"{AE}: {_n}'s tls-san is the load balancer's Elastic IP, the API name and both addresses and the "
              f"name of each server ({_c.get('tls-san')})")
        check(ip_address(_a_priv[_n]) in ip_network(str(_a_net["nodes"]))
              and ip_address(_a_priv[_n]) not in ip_network(str(_a_net["loadbalancer"])),
              f"{AE}: {_n}'s private address is in the nodes' subnet, never the load balancer's")
    # The API's health check: the NLB's HTTPS check of /readyz, answered
    # anonymously (cluster_access, mainbus_api_on_loadbalancer), as on hcloud.
    _a_anon = {"enabled": True, "conditions": [{"path": "/readyz"}]}
    _real = yaml.safe_load((AWS_OUT / "authentication-config.yaml").read_text())
    _empty = yaml.safe_load((AWS_OUT / "authentication-config-empty.yaml").read_text())
    check(_real.get("anonymous") == _empty.get("anonymous") == _a_anon and _empty.get("jwt") == [],
          f"{AE}: the authentication configuration and the first start's admit anonymous requests on /readyz alone, "
          f"for the load balancer's health check ({_real.get('anonymous')}, {_empty.get('anonymous')})")
    _a_targets = json.loads((AWS_OUT / "firewall-api-targets.json").read_text())
    check(_a_targets == [str(_a_pa["loadbalancer"])],
          f"{AE}: the node firewall checks the API on the load balancer's Elastic IP alone ({_a_targets})")

    # The node firewall on aws: the nodes set is the nodes' subnet, the lb
    # set the load balancer's subnet (an NLB's private address there is
    # AWS's choice), the operators rule narrowed to SSH, VRRP from the nodes
    # on the instance's interface. Pod traffic in clear on an in-transit
    # family: flannel's VXLAN, not WireGuard.
    if NFT.returncode != 0:
        print("SKIP the aws firewall rulesets were not loaded: nft or unshare is missing on this workstation")
    else:
        _a_loaded, _a_objs = _nft_load(AWS_OUT / "firewall.nft")
        _ar_loaded, _ar_objs = _nft_load(AWS_OUT / "firewall-restricted.nft")
        check(_a_loaded.returncode == 0 and _ar_loaded.returncode == 0,
              f"{AE}: the kernel accepts the firewall rulesets, open and restricted "
              f"{_a_loaded.stderr.strip()} {_ar_loaded.stderr.strip()}")
        _a_sets = {o["set"]["name"]: o["set"].get("elem", []) for o in _a_objs if "set" in o}

        def _a_in(name, a):
            return any(_in_net(a, e) for e in _a_sets.get(name, []))

        _a_lbnet = ip_network(str(_a_net["loadbalancer"]))
        check(all(_a_in("nodes_v4", a) for a in _a_priv.values())
              and not [a for a in list(_a_pub.values()) + [str(_a_lbnet[10])] if _a_in("nodes_v4", a)],
              f"{AE}: the nodes set holds the nodes' subnet, no Elastic IP and not the load balancer's subnet "
              f"({_a_sets.get('nodes_v4')})")
        check(_a_in("lb_v4", str(_a_lbnet[4])) and _a_in("lb_v4", str(_a_lbnet[-2]))
              and not _a_in("lb_v4", str(_a_lbnet.network_address - 1))
              and not [a for a in _a_priv.values() if _a_in("lb_v4", a)],
              f"{AE}: the lb set is the load balancer's subnet {_a_lbnet} alone ({_a_sets.get('lb_v4')})")
        _a_allowed = set()
        for _r in (o["rule"] for o in _a_objs if "rule" in o and o["rule"]["chain"] == "input"):
            _src, _proto, _ports = None, None, []
            for _x in _r["expr"]:
                _m = _x.get("match")
                if _m and _m["left"].get("payload", {}).get("field") == "saddr" and str(_m["right"]).startswith("@"):
                    _src = _m["right"][1:].rsplit("_", 1)[0]
                elif _m and _m["left"].get("payload", {}).get("field") == "dport":
                    _proto = _m["left"]["payload"]["protocol"]
                    _ports = _m["right"]["set"] if isinstance(_m["right"], dict) else [_m["right"]]
            if _src and any("accept" in _x for _x in _r["expr"]):
                _a_allowed |= {(_src, _proto, _p) for _p in _ports}
        _a_expected = {(s, pr, po) for (pr, po), who in FW_LISTENING_AWS.items() for s in who}
        check(_a_allowed == _a_expected,
              f"{AE}: every listening port is open to exactly its sources (missing "
              f"{sorted(_a_expected - _a_allowed)}, extra {sorted(_a_allowed - _a_expected)})")

        def _apkt(saddr, proto, dport=None, iif=_A_IF, hook="input"):
            return {"hook": hook, "iifname": iif, "saddr": saddr, "proto": proto, "dport": dport}

        _a_lb, _a_node2 = str(_a_lbnet[37]), _a_priv[_a_names[1]]
        _a_pod, _a_op = str(NETS[AE]["pod"][261]), "198.51.100.7"
        for _what, _objs, _p, _want in [
            ("the load balancer reaches the API", _a_objs, _apkt(_a_lb, "tcp", 6443), "accept"),
            *[(f"the load balancer does not reach {p}", _a_objs, _apkt(_a_lb, "tcp", p), "drop")
              for p in (2379, 2380, 9345, 10250, 2381, 10249, 12345)],
            ("the load balancer does not reach SSH once operator_sources is restricted", _ar_objs,
             _apkt(_a_lb, "tcp", 22), "drop"),
            ("a listed operator reaches SSH", _ar_objs, _apkt(_a_op, "tcp", 22), "accept"),
            ("a listed operator does not reach the API on a node", _ar_objs, _apkt(_a_op, "tcp", 6443), "drop"),
            ("another node reaches the supervisor", _a_objs, _apkt(_a_node2, "tcp", 9345), "accept"),
            ("another node's VXLAN", _a_objs, _apkt(_a_node2, "udp", 8472), "accept"),
            ("VRRP from a node on the instance's interface", _a_objs, _apkt(_a_node2, "vrrp"), "accept"),
            ("no VRRP from the load balancer", _a_objs, _apkt(_a_lb, "vrrp"), "drop"),
            ("no VRRP from a pod on this node", _a_objs, _apkt(_a_pod, "vrrp", iif="cali1234"), "drop"),
            ("a pod's VRRP to another node is dropped in forward", _a_objs,
             _apkt(_a_pod, "vrrp", iif="cali1234", hook="forward"), "drop"),
        ]:
            _got = _verdict(_objs, _p)
            check(_got == _want, f"{AE} firewall: {_what} ({_got})")

    # node_base on aws (tasks/aws.yml): keepalived as on hcloud but on the
    # instance's interface, the floating private address on lo, the
    # reconcile's configuration with no key, at hcloud's paths and units.
    _a_servers = sorted(p.name.removesuffix("-keepalived.conf") for p in AWS_OUT.glob("*-keepalived.conf"))
    check(_a_servers == _a_names, f"{AE}: keepalived.conf rendered for every server ({_a_servers})")
    for _i, _n in enumerate(_a_names):
        _ka = (AWS_OUT / f"{_n}-keepalived.conf").read_text()
        _peers = re.search(r"unicast_peer \{\n(.*?)\n\s*\}", _ka, re.S)
        _peers = _peers.group(1).split() if _peers else []
        _inst = re.search(r"vrrp_instance mainbus_vpn \{(.*)\n\}", _ka, re.S)
        _lines = [ln.split("#")[0].strip() for ln in (_inst.group(1) if _inst else "").splitlines()
                  if ln.split("#")[0].strip()]
        check(_peers == [_a_priv[m] for m in _a_names if m != _n]
              and f"unicast_src_ip {_a_priv[_n]}" in _lines and f"priority {200 - _i}" in _lines
              and {"state BACKUP", "nopreempt", "advert_int 1", "check_unicast_src", "no_virtual_ipaddress",
                   "version 3", f"interface {_A_IF}"} <= set(_lines)
              and "virtual_ipaddress {" not in _ka
              and f'script "/etc/mainbus/keepalived/etcd-health http://{_a_priv[_n]}:2381/health"' in _ka,
              f"{AE} {_n}: keepalived.conf: unicast VRRP to the other servers on the instance's interface, no virtual "
              "address, BACKUP with nopreempt, priority by inventory order, the etcd track script")
        _conf = dict(ln.split("=", 1) for ln in (AWS_OUT / f"{_n}-mainbus-vpn-address-aws.conf").read_text().splitlines()
                     if ln and not ln.startswith("#"))
        check(sorted(_conf) == sorted(["MAINBUS_AWS_REGION", "MAINBUS_EC2_ENDPOINT", "MAINBUS_IMDS_ENDPOINT",
                                       "MAINBUS_VPN_ALLOCATION_ID", "MAINBUS_VPN_ADDRESS", "MAINBUS_ETCD_HEALTH_URL",
                                       "MAINBUS_ETCD_HEALTH", "MAINBUS_TEXTFILE", "MAINBUS_RUN_DIR",
                                       "MAINBUS_KEEPALIVED_UNIT"])
              and _conf["MAINBUS_AWS_REGION"] == str(_a_e["aws"]["region"])
              and _conf["MAINBUS_EC2_ENDPOINT"] == f"https://ec2.{_a_e['aws']['region']}.amazonaws.com"
              and _conf["MAINBUS_IMDS_ENDPOINT"] == "http://169.254.169.254"
              and _conf["MAINBUS_VPN_ALLOCATION_ID"] == str(_a_pv["vpn_allocation_id"])
              and _conf["MAINBUS_VPN_ADDRESS"] == str(_a_net["vpn_private_ip"])
              and _conf["MAINBUS_ETCD_HEALTH_URL"] == f"http://{_a_priv[_n]}:2381/health"
              and _conf["MAINBUS_TEXTFILE"] == "/run/mainbus-vpn-address.prom"
              and not [v for v in _conf.values() if re.search(r"AKIA|ASIA|[A-Za-z0-9/+]{40}", v)],
              f"{AE} {_n}: the reconcile's configuration names the region, EC2 over https, the metadata service, the "
              "VPN's Elastic IP allocation from provider.yml, the floating private address, and no key")
    _a_node1 = _a_names[0]
    _a_addr = (AWS_OUT / f"{_a_node1}-mainbus-addresses.service").read_text()
    check(f"ExecStart=/usr/sbin/ip address replace {_a_net['vpn_private_ip']}/32 dev lo" in _a_addr
          and re.search(r"^Before=.*\brke2-server\.service\b", _a_addr, re.M) is not None
          and "Type=oneshot" in _a_addr and not re.search(r"^ExecStop", _a_addr, re.M),
          f"{AE}: mainbus-addresses.service puts the VPN's floating private address on lo before RKE2, and no stop "
          "removes it")
    _a_svc = (AWS_OUT / f"{_a_node1}-mainbus-vpn-address.service").read_text()
    _a_timer = (AWS_OUT / f"{_a_node1}-mainbus-vpn-address.timer").read_text()
    check("ExecStart=/usr/bin/bash /etc/mainbus/vpn-address /etc/mainbus/vpn-address.conf" in _a_svc
          and "OnUnitActiveSec=15s" in _a_timer and "WantedBy=timers.target" in _a_timer,
          f"{AE}: the reconcile runs at hcloud's path as a oneshot unit, every 15 s from its timer")
if AWS_RENDERED or SAMPLES:
    _aws_va = NB / "files/mainbus-vpn-address-aws.sh"
    check(subprocess.run(["bash", "-n", str(_aws_va)], capture_output=True).returncode == 0,
          "node_base: mainbus-vpn-address-aws.sh is valid bash")
    _aws_text = "\n".join(ln for ln in _aws_va.read_text().splitlines() if not ln.lstrip().startswith("#"))
    check("token_file" not in _aws_text and "MAINBUS_HCLOUD" not in _aws_text and "export " not in _aws_text
          and "curl --config -" in _aws_text and "X-aws-ec2-metadata-token" in _aws_text,
          "node_base: the aws reconcile reads no token file, exports nothing, takes its key from IMDSv2 and hands it "
          "to curl only on stdin (--config -)")
    check(any(t.get("ansible.builtin.include_tasks") == "aws.yml" and t.get("when") == "mainbus_provider == 'aws'"
              for t in nb_tasks),
          "node_base: the aws tasks run only on aws")
_lv_aws = sorted(p.name for p in OUT.glob("*-vpn-address-aws.conf")) + sorted(p.name for p in OUT.glob("*-format.sh"))
check(not _lv_aws, f"{RENDERED_ENV}: nothing of aws's is rendered for the libvirt sample {_lv_aws or ''}")
# <<< The aws sample <<<
# More checks of the checkout, in its globals, where the file is there.
_VALIDATE_DEV = ROOT / "tests/render/validate_dev.py"
if _VALIDATE_DEV.is_file():
    exec(compile(_VALIDATE_DEV.read_text(), str(_VALIDATE_DEV), "exec"))
if skipped:
    _code_skipped = [m for m in skipped if m != "the libvirt render"]
    print(f"\n{len(_code_skipped)} checks of the code alone skipped (--env-only); the code's mainbus test runs them"
          + ("" if LV else "; the checks of a libvirt render skipped: the data root has no libvirt environment"))
sys.exit(1 if failures else 0)

