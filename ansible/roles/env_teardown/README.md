# `env_teardown`

`mainbus down` and `mainbus purge` on libvirt: removes the domains MainBus
created for this environment and their volumes; a purge also removes the
base image volume, the pool (only if empty), the network and the generated
secrets. Its selection of domains and its removal of secrets are shared
with other roles. The why of each step is in the comments of `tasks/`.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/down.yml` (`mainbus down`, `mainbus purge`, libvirt) | the teardown above |
| `tasks_from: targets` | `env_power` (`main.yml`, `not_stopped.yml`, `stop_needed.yml`), `libvirt_network` (`main.yml`) | selects the domains, changes nothing |
| `tasks_from: secrets` | `hcloud_teardown`, `aws_teardown` (purge only) | removes `.secrets/` but the age key and the root CA |

## Inputs

[defaults/main.yml](defaults/main.yml): `env_teardown_purge` and
`env_teardown_purge_age_key`, from the extra vars `mainbus_purge` and
`mainbus_purge_age_key` that `bin/mainbus` passes for `--purge` and
`--delete-age-key`. Group variables: `mainbus_libvirt_uri`,
`mainbus_vm_prefix`, `mainbus_vm_namespace`, `mainbus_pool`,
`mainbus_network`, `mainbus_secrets_dir`, `mainbus_age_key`,
`mainbus_ca_root_key`, `mainbus_ca_root_crt`, `mainbus_ssh_key`.

## Facts it leaves

- `env_teardown_targets` (`targets.yml`): the domains with the prefix and
  this environment's MainBus metadata (the expression is in
  [vars/main.yml](vars/main.yml)). Read by `env_power` and
  `libvirt_network`.
- `libvirt_pool_existing`, registered by `libvirt_pool`'s `owner.yml`.

## Second run

Safe. The domains are selected again, so a second `down` finds none;
"Delete the node volumes" passes a volume that is "not found". A second
purge reports changes it did not make: "Stop and remove the pool (only if
empty)" and "Stop and remove the network" have `changed_when: true` and
`failed_when: false`.

## Check mode

`bin/mainbus` passes no `--check`. Under `--check` `tasks/main.yml` stops
at its first task, the pool check (see `libvirt_pool`'s README). "Read the
XML of domains with the environment prefix" (`ansible.builtin.command`, no
`check_mode: false`) is skipped there, so `targets.yml` leaves
`env_teardown_targets` empty, also for `env_power` and `libvirt_network`.

## Rollback

None: removed domains and volumes are gone. Kept on purpose: the age key
and the root CA (unless `--delete-age-key`), the SSH key while the backup
store VM exists, and the backup store itself (`env_teardown_store` in
[vars/main.yml](vars/main.yml)). What comes back is `mainbus up` and a
restore.

## Upstream

Uses `community.libvirt` (`virt`, `virt_pool`), pinned. Partial reuse is
possible as a follow up: the 4 `virsh` command tasks that delete can become
`virt_volume` (absent), `virt_pool` (deleted, undefined) and `virt_net`
(absent). About 15 lines go, the pool and network deletes report `changed`
truthfully (today `changed_when: true`, `failed_when: false`) and those
tasks gain check mode; the reading of the domains in `targets.yml` stays.

## Tests and docs

- Suite `env_teardown` (`tests/env_teardown/judgements.yml`); `targets.yml`
  also through `env_power`, `secrets.yml` through `hcloud_teardown` and
  `aws_teardown`.
- Local environment page: [Safety: what it touches on the workstation](https://docs.hardstaq.com/mainbus/local-environment.html#safety-what-it-touches-on-the-workstation);
  backups page: [The store](https://docs.hardstaq.com/mainbus/backups.html#the-store) and
  [Restore](https://docs.hardstaq.com/mainbus/backups.html#restore).
