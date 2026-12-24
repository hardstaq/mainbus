# `libvirt_pool`

The environment's libvirt storage pool, a directory pool that is never
autostarted. A pool carries no metadata, so whose it is goes by its
directory: one of the same name in another directory is refused before
anything changes (`tasks/owner.yml`).

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/00-hypervisor.yml` (`mainbus up`, libvirt) | checks the owner, defines, builds and starts the pool |
| `tasks_from: owner` | `env_teardown` (`main.yml`), `backup_store_vm` (`main.yml`, with the store's own pool) | reads the definition and refuses another's pool, changes nothing |

## Inputs

[defaults/main.yml](defaults/main.yml): `libvirt_pool_check` (the pool
`owner.yml` checks, `mainbus_pool` by default) and `libvirt_pool_check_key`
(the key of `environment.yml` named in the refusal). `backup_store_vm`
passes both for the backup store's pool. Group variables:
`mainbus_libvirt_uri`, `mainbus_pool`, `mainbus_env_file`,
`mainbus_environment`.

## Facts it leaves

- `libvirt_pool_existing` (registered by `owner.yml`): `rc` is not 0 when
  the pool is not defined. `env_teardown` reads it in "Start the pool, so
  its volumes can be deleted".

## Second run

Safe. "Define the storage pool" uses `community.libvirt.virt_pool`
`command: define`, which defines only a pool that does not exist, so an
existing definition is never rewritten. "Build the pool directory" runs
only while the pool is not active and reports no change. "Start the pool"
and "Keep the pool off autostart" are states of the module.

## Check mode

`bin/mainbus` passes no `--check`. Under `--check` "Read the definition
of the pool" (`ansible.builtin.command`, no `check_mode: false`) is
skipped with `rc` 0 and an empty definition, so `libvirt_pool_foreign`
([vars/main.yml](vars/main.yml)) judges it a pool of no path and refuses
it.

## Rollback

Nothing to roll back: it only defines and starts. A purge removes the
pool when it is empty (`env_teardown`).

## Upstream

Already the upstream module: `community.libvirt.virt_pool`, pinned in
[requirements.yml](../../../requirements.yml). Nothing further to reuse.

## Tests and docs

- Suite `libvirt_pool` (`tests/libvirt_pool/judgements.yml`: the owner
  judgement on fixtures).
- Local environment page: [Safety: what it touches on the workstation](https://docs.hardstaq.com/mainbus/local-environment.html#safety-what-it-touches-on-the-workstation).
