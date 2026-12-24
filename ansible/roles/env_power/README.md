# `env_power`

`mainbus stop` and `mainbus start` on libvirt: the VMs' graceful ACPI
shutdown and their boot, and the cluster side of both (the platform
database hibernated and woken, the Longhorn volume users stopped, the
nodes cordoned and uncordoned, the wait until the cluster is healthy).
Nothing touches disks, the pool, the network definition or secrets, so a
`start` comes back as the same cluster. Two checks of it are also part of
the preflight, and its health wait is the release drills'.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/stop.yml`, `start.yml` (`env_power_state`) | boots or shuts down the domains `env_teardown` selects, and the backup store |
| `tasks_from: stop_needed`, `hibernate`, `quiesce` | `ansible/playbooks/stop.yml` | before the power off |
| `tasks_from: wake` | `ansible/playbooks/start.yml`; `release_drill` (`health.yml`, with its own timeout and poll) | wake, uncordon, then wait until healthy |
| `tasks_from: not_stopped` | `preflight` (group running, libvirt) | refuses a stopped environment |
| `tasks_from: not_hibernated` | `preflight` (group running, with the preflight's kubectl) | refuses a hibernated database or nodes `stop` cordoned |

## Inputs

[defaults/main.yml](defaults/main.yml): kubectl, virsh, the timeouts and
the marks; its last comment lists what is read but not defaulted:
`env_power_state` (required by `main.yml`, set by the playbook),
`preflight_command`, `mainbus_rebuild_node`. `wake.yml` also needs
the judgements of `ansible/roles/node_maintenance/vars/main.yml`, which
`start.yml` and `drill.yml` load as `vars_files`. Group variables:
`mainbus_libvirt_uri`, `mainbus_kubeconfig`, `mainbus_bin_dir`,
`mainbus_network`, `mainbus_pool`.

## Facts it leaves

- `env_power_up_problem` (`not_stopped.yml`),
  `env_power_up_hibernated_problem` (`not_hibernated.yml`): empty, or the
  refusal, for the preflight.
- `env_power_stop_needed` (`stop_needed.yml`): false only when every VM
  is shut off; `stop.yml` skips `hibernate` and `quiesce` then.
- `env_power_boot_epoch`, `env_power_booted_nodes` (`main.yml`), for the
  health wait.

## Second run

A second `stop` finds every VM off (`env_power_stop_needed` false) and
hibernates and drains nothing. A second `start` boots only what is not
running and waits for health again; it refuses at once a VM that never
finished the shutdown `stop` asked for (`unfinished.yml`). `wake.yml`
uncordons only the nodes carrying `env_power_cordon_annotation`.

## Check mode

Not supported. The reads of `not_hibernated.yml` set `check_mode: false`;
the rest (virsh, kubectl, the scripts) do not and are skipped under
`--check`. `bin/mainbus` passes no `--check`.

## Rollback

`start` undoes `stop` and the other way round. An interrupted `stop` is
refused by the preflight of `up`, `rebuild` and `maintain` until `mainbus
start` runs.

## Upstream

Uses `community.libvirt` (`virt`, `virt_net`, `virt_pool`), pinned in
[requirements.yml](../../../requirements.yml). The `kubectl` calls run on the
workstation and are not a drain: they cordon with a marker annotation,
delete only the pods that mount a claim and hibernate the database.
`kubernetes.core.k8s_drain` would evict every pod, and the `kubernetes.core`
modules would add the Python Kubernetes client to the virtualenv, which has
none. Kept as it is.

## Tests and docs

- Suite `env_power` (`tests/env_power/`: judgements, hibernate, quiesce,
  stop, wake and the Flux variables on stub kubectl and virsh); `wake.yml`
  also in `release_drill`.
- Local environment page: [Stop and start](https://docs.hardstaq.com/mainbus/local-environment.html#stop-and-start)
  and [A VM that does not power off](https://docs.hardstaq.com/mainbus/local-environment.html#a-vm-that-does-not-power-off);
  backups page: [The store](https://docs.hardstaq.com/mainbus/backups.html#the-store).
