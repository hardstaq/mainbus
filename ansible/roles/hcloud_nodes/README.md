# `hcloud_nodes`

The nodes on Hetzner Cloud: each server from the snapshot of
`mainbus node-image`, with its Volumes, on the Network at its fixed
address, its first boot through the rescue system and a seed for
Combustion; a node whose first boot is done is only converged (labels,
Firewall, powered on), never patched. `mainbus rebuild` writes one node's
disk again in place. Every call goes through a `hetzner.hcloud` module,
which reads the token from `HCLOUD_TOKEN`. Its read-only lookup is the
preflight's hcloud group.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/10-hcloud-nodes.yml` (`mainbus up`); `rebuild.yml` (one node, with `hcloud_nodes_rebuild`) | look up, judge, then each node by its action: create, resume, rebuild or keep |
| `tasks_from: check` | `preflight` (group hcloud) | GETs only: the tokens, `mainbus reserve`'s objects, what `10-hcloud-nodes.yml` would refuse |

## Inputs

[defaults/main.yml](defaults/main.yml): `hcloud_nodes_state` (`present`;
no playbook sets `absent`, which the tests run, while `mainbus down`
goes through `hcloud_teardown`), `hcloud_nodes_nodes`,
`hcloud_nodes_rebuild`, the endpoint, the snapshot's labels, the Volume
sizes, the rescue system and the SSH waits. Group variables:
`mainbus_hcloud_os_labels`, `mainbus_env` (its `hcloud` section) and the
generated `provider.yml` of `mainbus reserve`. Environment:
`HCLOUD_TOKEN`, and `MAINBUS_HCLOUD_FAILOVER_TOKEN` for `check.yml`.

## Facts it leaves

- `hcloud_nodes_found` (`lookup.yml`): what exists, the judgement's input.
- `hcloud_nodes_check_problems`, `hcloud_nodes_check_error` (`check.yml`),
  for the preflight's message.

## Second run

Safe: "a second run" is a case of the suite. A node whose first boot is
done gets action keep (`keep.yml`: labels and Firewall converged, no
rescue, no Volume or image change). A server still labelled
`mainbus/first-boot=pending` is resumed where it stopped
(`first_boot.yml`); one that booted its image without the seed is refused.

## Check mode

`check.yml` reads only, and "Look up the placement group" sets
`check_mode: true` so the module only reads. The rest relies on the
`hetzner.hcloud` modules' own check mode and on SSH commands that are
skipped under `--check`. `bin/mainbus` passes no `--check`.

## Rollback

None: a node is rebuilt, never rolled back (`mainbus rebuild`,
[On Hetzner Cloud](https://docs.hardstaq.com/mainbus/maintenance.html#on-hetzner-cloud)).

## Upstream

Built on the upstream `hetzner.hcloud` collection, pinned in
[requirements.yml](../../../requirements.yml): `server`, `volume`,
`server_network`, `placement_group` and the `*_info` modules. Nothing further
to reuse.

## Tests and docs

- Suite `hcloud_nodes` (`tests/hcloud_nodes/`: the judgement, the first
  boot, a second run, absent, runs stopped and resumed, on the stub
  Hetzner API); also `hcloud_up` and `node_rebuild`.
- Hetzner Cloud page: [The nodes](https://docs.hardstaq.com/mainbus/hcloud.html#the-nodes) and
  [mainbus up](https://docs.hardstaq.com/mainbus/hcloud.html#mainbus-up).
