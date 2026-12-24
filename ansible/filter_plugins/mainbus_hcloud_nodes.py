"""The judgement of the nodes on Hetzner Cloud (roles/hcloud_nodes,
ADR-0038, "Servers, image and first boot"): from what the API holds,
what each node's run does, and what stops it before any change. A pure
function of the lookups (the hetzner.hcloud *_info modules' results), so
tests/hcloud_nodes/judgements.yml judges fixtures shaped like them. Found
through ansible.cfg's filter_plugins.

    mainbus_hcloud_nodes_plan(found, spec) -> {"actions", "snapshot", "refusals", "warnings"}

found: "servers" {node: server or None} (server_info), "volumes" {name:
volume or None} (volume_info), "reserve" {"network", "firewall",
"placement_group", "ssh_key": object or None}, "primary_ips" {node: Primary
IP or None} (primary_ip_info), "snapshots" [images] (image_info),
"server_type" (server_type_info, or None).

spec: "env", "state" (present or absent), "nodes", "node_ips" {node:
mainbus_node_ip}, "public_ips" {node: ansible_host, from provider.yml},
"location", "server_type", "os_id", "network" (its name), "volume_kinds",
"volume_gb" {kind: GB} (hcloud_nodes_volume_gb), and "rebuild" (the nodes
mainbus rebuild writes again in place; none or missing for
every other run).

actions, per node: create (no server: Volumes, the server into rescue, its
first boot), resume (a server still labelled mainbus/first-boot=pending: an
earlier run stopped during its first boot, which goes on where it stopped),
rebuild (a server of a node in spec "rebuild", not pending: its Volumes
formatted again in the rescue system, its disk written again from the
snapshot by Hetzner's rebuild action, then the first boot of a new node,
on the same server, Primary IP and private IP), keep (a node whose first
boot is done: converged and powered on, rescue never enabled),
delete or none (absent). snapshot: the image a create or a rebuild uses.
A data or images Volume of this environment larger than its volume_gb is
refused (Hetzner never shrinks one); a smaller one of a node that is kept
is a warning. A server labelled mainbus/first-boot=rebuild (mainbus rebuild
took it out of the cluster and stopped before its disk was written again)
is refused in every plan but mainbus rebuild's: mainbus up's preflight and
10-hcloud-nodes.yml, the runs that use this plan.

    mainbus_hcloud_up_problems(found, spec) -> [problem]

mainbus up's preflight on Hetzner Cloud (tasks/check.yml): the
plan's refusals, and mainbus reserve's objects with this environment's label
and the addresses Hetzner gives them against provider.yml's. found as for
the plan, plus "floating_ip" and "load_balancer" (object or None;
floating_ip_info, load_balancer_info); spec as for the plan, plus "names"
{"floating_ip", "load_balancer"} and "addresses" (provider.yml's
mainbus_provider_addresses: "loadbalancer", "vpn").
"""

from __future__ import annotations

PENDING = ("mainbus/first-boot", "pending")
# mainbus rebuild's mark (roles/node_rebuild, tasks/hcloud.yml): the node is out
# of the cluster and its disk is still the old one.
REBUILD = ("mainbus/first-boot", "rebuild")
# How a refusal for mainbus reserve's missing objects starts: the plan's, and
# mainbus up's preflight's, which names every object and replaces it.
RESERVE_MISSING = "mainbus reserve has not run for"
# The Volumes whose size environment.yml sets (hcloud.volumes.<kind>_gb);
# the seed's is fixed and it lives only through the first boot.
SIZED = ("data", "images")


def _labels(obj):
    return (obj or {}).get("labels") or {}


def _snapshot(found, spec, server_type, out):
    """The newest snapshot of the release's OS for the type's architecture,
    labelled for this environment as mainbus node-image labels it, or None with
    the refusal said; also refuses a type whose disk is smaller than the
    snapshot's (its label mainbus/disk-size, mainbus node-image's)."""
    os_id, env = spec["os_id"], spec["env"]
    of_os = [i for i in found.get("snapshots") or []
             if _labels(i).get("mainbus/os") == os_id and _labels(i).get("mainbus/env") == env
             and i.get("type", "snapshot") == "snapshot" and i.get("status", "available") == "available"]
    arch = server_type.get("architecture")
    fits = [i for i in of_os if i.get("architecture") == arch]
    if not fits:
        other = sorted({str(i.get("architecture")) for i in of_os})
        out.append(f"No snapshot labelled mainbus/os={os_id} and mainbus/env={env} for {arch}, the"
                   f" architecture of server type"
                   f" {server_type.get('name')}"
                   + (f" (only for {', '.join(other)}: a server cannot boot another architecture's image)"
                      if other else "")
                   + f". Run mainbus node-image -e {spec['env']} first (ADR-0038).")
        return None
    image = max(fits, key=lambda i: int(i.get("id") or 0))
    size = str(_labels(image).get("mainbus/disk-size", ""))
    if not size.isdigit():
        out.append(f"The snapshot {image.get('id')} (mainbus/os={os_id}) has no label mainbus/disk-size, so"
                   f" whether server type {server_type.get('name')} can hold it is unknown: build it again with"
                   f" mainbus node-image -e {spec['env']}.")
    elif int(server_type.get("disk") or 0) < int(size):
        out.append(f"Server type {server_type.get('name')} has a {server_type.get('disk')} GB disk, smaller than"
                   f" the snapshot's {size} GB (mainbus/disk-size): choose a larger hcloud.server_type.")
    return image


def mainbus_hcloud_nodes_plan(found, spec):
    found = found or {}
    env, state = spec["env"], spec.get("state", "present")
    servers = found.get("servers") or {}
    volumes = found.get("volumes") or {}
    pips = found.get("primary_ips") or {}
    reserve = found.get("reserve") or {}
    sizes = spec.get("volume_gb") or {}
    rebuild = spec.get("rebuild") or []
    refusals, warnings, actions = [], [], {}

    for node in spec["nodes"]:
        server = servers.get(node)
        if server is not None and _labels(server).get("mainbus/env") != env:
            refusals.append(f"A server named {node} exists without this environment's label mainbus/env={env}"
                            " (another environment's, or made by hand): it is neither taken over nor deleted."
                            " Rename or delete it in the Hetzner console.")
            continue
        for kind in spec["volume_kinds"]:
            name = f"{node}-{kind}"
            vol = volumes.get(name)
            if vol is None:
                continue
            if _labels(vol).get("mainbus/env") != env or _labels(vol).get("mainbus/node") != node:
                refusals.append(f"A Volume named {name} exists without the labels mainbus/env={env} and"
                                f" mainbus/node={node}: neither formatted nor deleted. Rename or delete it in the"
                                " Hetzner console.")
            elif vol.get("server") not in (None, node):
                refusals.append(f"The Volume {name} is attached to the server {vol.get('server')}, not {node}:"
                                " detach it in the Hetzner console.")
            if state != "absent" and kind in SIZED and kind in sizes and _labels(vol).get("mainbus/env") == env:
                have, want = int(vol.get("size") or 0), int(sizes.get(kind) or 0)
                if have > want:
                    refusals.append(f"The Volume {name} is {have} GB, more than hcloud.volumes.{kind}_gb {want}:"
                                    f" Hetzner never shrinks a Volume. Set hcloud.volumes.{kind}_gb to {have} or"
                                    " more in environment.yml.")
                elif have < want and server is not None and _labels(server).get(PENDING[0]) != PENDING[1]:
                    warnings.append(f"The Volume {name} stays at {have} GB, less than hcloud.volumes.{kind}_gb"
                                    f" {want}: a running node's Volumes are never grown (their filesystems"
                                    " would have to grow too); a new node gets the new size.")
        if state == "absent":
            actions[node] = "delete" if server is not None else "none"
            continue
        first_boot = _labels(server).get(PENDING[0])
        if server is None:
            actions[node] = "create"
        elif first_boot == PENDING[1]:
            actions[node] = "resume"
        elif node in rebuild:
            actions[node] = "rebuild"
        else:
            actions[node] = "keep"
            if first_boot == REBUILD[1]:
                refusals.append(f"{node} is labelled {REBUILD[0]}={REBUILD[1]}: mainbus rebuild took it out of the"
                                " cluster and stopped before its disk was written again. Finish it with mainbus"
                                f" rebuild -e {env} --node {node} (https://docs.hardstaq.com/mainbus/maintenance.html#rebuild-a-node).")
        pip = pips.get(node)
        public = (spec.get("public_ips") or {}).get(node)
        if pip is not None and str(pip.get("ip")) != str(public):
            refusals.append(f"provider.yml gives {node} the address {public}, but its Primary IP is {pip.get('ip')}:"
                            " SSH would go to the wrong address. Run mainbus reserve -e " + env
                            + ", which writes provider.yml again, and commit it.")
        if server is not None:
            held = [n.get("ip") for n in server.get("private_networks_info") or [] if n.get("name") == spec["network"]]
            if held and str(held[0]) != str(spec["node_ips"].get(node)):
                refusals.append(f"{node} is on the Network {spec['network']} at {held[0]}, not at its"
                                f" mainbus_node_ip {spec['node_ips'].get(node)}: the cluster's addresses would"
                                " differ from the inventory's. Detach it in the Hetzner console, then run again.")
            if pip is not None and pip.get("assignee_id") != server.get("id"):
                refusals.append(f"{node} does not hold its Primary IP {node} ({pip.get('ip')}), the address"
                                " provider.yml gives it as ansible_host: SSH would reach another machine or"
                                " none. Recreate the server (mainbus down, then mainbus up), never edit provider.yml.")
            if server.get("server_type") not in (None, spec["server_type"]):
                warnings.append(f"{node} is a {server.get('server_type')}, not hcloud.server_type"
                                f" {spec['server_type']}: an existing server keeps its type.")
        elif pip is not None and pip.get("assignee_id") is not None:
            refusals.append(f"The Primary IP {node} ({pip.get('ip')}) is assigned to another server: unassign"
                            " it in the Hetzner console, then run again.")

    snapshot = None
    if state != "absent" and set(actions.values()) & {"create", "resume", "rebuild"}:
        needed = [n for n, a in actions.items() if a in ("create", "resume", "rebuild")]
        # mainbus reserve's objects, each with this environment's label (its
        # guard refuses a same-named one without it).
        missing = [what for what in ("network", "firewall", "placement_group", "ssh_key")
                   if _labels(reserve.get(what)).get("mainbus/env") != env]
        missing += [f"the Primary IP {n}" for n in needed if _labels(pips.get(n)).get("mainbus/env") != env]
        if missing:
            refusals.append(f"{RESERVE_MISSING} {env}, or not since the inventory changed: no "
                            + ", ".join(m.replace("_", " ") for m in missing)
                            + f". Run mainbus reserve -e {env} first (https://docs.hardstaq.com/mainbus/hcloud.html).")
    # Both need the snapshot; only a create needs the type orderable: a
    # rebuild keeps its server, and so its slot.
    if state != "absent" and set(actions.values()) & {"create", "rebuild"}:
        server_type = found.get("server_type")
        if not server_type:
            refusals.append(f"Hetzner knows no server type {spec['server_type']} (hcloud.server_type).")
        else:
            where = [loc for loc in server_type.get("locations") or [] if loc.get("name") == spec["location"]]
            if "create" in actions.values() and (not where or not where[0].get("available", False)):
                refusals.append(f"Server type {spec['server_type']} is not orderable in {spec['location']} now"
                                " (Hetzner's server types: not listed there, or available false). Try again"
                                " later, or choose another hcloud.server_type.")
            snapshot = _snapshot(found, spec, server_type, refusals)
    return {"actions": actions, "snapshot": snapshot, "refusals": refusals, "warnings": warnings}


def mainbus_hcloud_up_problems(found, spec):
    found = found or {}
    env = spec["env"]
    reserve = found.get("reserve") or {}
    pips = found.get("primary_ips") or {}
    names = spec.get("names") or {}
    addresses = spec.get("addresses") or {}
    fip, lb = found.get("floating_ip"), found.get("load_balancer")

    # Every object of mainbus reserve, whatever the nodes' actions: the cluster
    # needs the Load Balancer and the VPN address even when every server runs.
    missing = [what.replace("_", " ") for what in ("network", "firewall", "placement_group", "ssh_key")
               if _labels(reserve.get(what)).get("mainbus/env") != env]
    missing += [f"the Primary IP {n}" for n in spec["nodes"] if _labels(pips.get(n)).get("mainbus/env") != env]
    if _labels(fip).get("mainbus/env") != env:
        missing.append(f"the Floating IP {names.get('floating_ip')}")
    if _labels(lb).get("mainbus/env") != env:
        missing.append(f"the Load Balancer {names.get('load_balancer')}")
    out = [r for r in mainbus_hcloud_nodes_plan(found, spec)["refusals"] if not r.startswith(RESERVE_MISSING)]
    if missing:
        out.insert(0, f"{RESERVE_MISSING} {env}, or not since the inventory changed: no " + ", ".join(missing)
                   + f". Run mainbus reserve -e {env} first (https://docs.hardstaq.com/mainbus/hcloud.html).")

    # provider.yml is mainbus reserve's record of Hetzner's addresses, read by
    # every run without a token: one that disagrees sends the Flux variables,
    # the VPN's endpoint and the servers' address reconcile elsewhere.
    vpn = addresses.get("vpn")
    if _labels(fip).get("mainbus/env") == env and str(fip.get("ip")) != str(vpn):
        out.append(f"provider.yml gives the VPN address {vpn}, but the Floating IP {names.get('floating_ip')} is"
                   f" {fip.get('ip')}. Run mainbus reserve -e {env}, which writes provider.yml again, set vpn.endpoint"
                   f" to {fip.get('ip')}:51821 in environment.yml, and commit both.")
    ingress = addresses.get("loadbalancer")
    if _labels(lb).get("mainbus/env") == env and str(lb.get("ipv4_address")) != str(ingress):
        out.append(f"provider.yml gives the Load Balancer's address {ingress}, but {names.get('load_balancer')}"
                   f" has {lb.get('ipv4_address')}. Run mainbus reserve -e {env}, which writes provider.yml again,"
                   " and commit it.")
    return out


class FilterModule:
    def filters(self):
        return {"mainbus_hcloud_nodes_plan": mainbus_hcloud_nodes_plan,
                "mainbus_hcloud_up_problems": mainbus_hcloud_up_problems}
