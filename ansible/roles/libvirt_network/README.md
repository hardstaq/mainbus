# `libvirt_network`

The environment's own NAT network on libvirt: one bridge, named after the
environment, never autostarted, carrying MainBus metadata that says whose it
is. Defined from its template on every `mainbus up`; a changed definition
reaches the running network only at its next start, and the role restarts
it only while none of the environment's domains runs.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/00-hypervisor.yml` (`mainbus up`, libvirt) | selects the domains (`env_teardown`, `tasks_from: targets`), then `network.yml`: owner check, define, restart if pending, start |
| `tasks_from: pending` | `env_power` (`main.yml`, `mainbus start`, with the backup store in `libvirt_network_pending_also`) | owner check, then stops the network when it runs an older definition and nothing is attached |
| `tasks_from: owner` | `env_teardown` (`main.yml`, purge only) | reads the persistent definition and refuses another's network |

## Inputs

[defaults/main.yml](defaults/main.yml): `libvirt_network_virsh` (how
virsh runs; the tests point it at a stub) and
`libvirt_network_pending_also` (domains besides `env_teardown_targets` a
restart must not cut). `pending.yml` needs `env_teardown_targets` from the
caller. Group variables: `mainbus_libvirt_uri`, `mainbus_network`,
`mainbus_vm_namespace`, `mainbus_environment`, `mainbus_env_file`.

## Facts it leaves

- `libvirt_network_existing` (registered by `owner.yml`): the persistent
  definition, empty when there is none.
- `libvirt_network_stopped` (registered by `pending.yml`): changed when the
  network was stopped for its new definition; `env_power` starts it then.
- `libvirt_network_pending_warning` (registered by `pending.yml`).

## Second run

Safe, and reports no change when nothing differs: "Define the network"
has `changed_when` comparing the definition libvirt prints before and
after. "Start the network" runs only when it is not active or was just
stopped; "Keep the network off autostart" only when autostart is on.

## Check mode

`bin/mainbus` passes no `--check`. No task sets `check_mode`; under
`--check` every `ansible.builtin.command` here is skipped, so the owner
check passes on an empty read and nothing is defined, stopped or started.

## Rollback

None of its own. A replaced definition stays until the network starts
again; a purge removes the network (`env_teardown`).

## Upstream

Uses `virsh`. `community.libvirt.virt_net` (pinned) is not enough here: its
`define` is a no-op on an existing network and its `modify` edits only host
entries, so a changed definition needs `virsh net-define`. Kept as it is.

## Tests and docs

- Suite `libvirt_network` (`tests/libvirt_network/`: define, keep and
  replace on a stub virsh, the metadata, the refusal of another
  environment's network).
- Local environment page: [How up works](https://docs.hardstaq.com/mainbus/local-environment.html#how-up-works)
  (step 1) and [Safety: what it touches on the workstation](https://docs.hardstaq.com/mainbus/local-environment.html#safety-what-it-touches-on-the-workstation).
