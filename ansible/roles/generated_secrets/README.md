# `generated_secrets`

Writes every SOPS-encrypted Secret the environment declares in
`mainbus_generated_secrets` whose file does not exist yet: values made in
memory, encrypted by the pinned sops from stdin, only the ciphertext
written. An existing file is never touched, so it never rotates anything.
The work is the role's own module,
[library/mainbus_generated_secrets.py](library/mainbus_generated_secrets.py).

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/00-hypervisor.yml` (`mainbus up`), `ansible/playbooks/secrets-init.yml` (`mainbus secrets-init`), both after `env_secrets` | creates the missing files |
| `tasks_from: plan` | `preflight` (group secrets) | the module in check mode: what it would create, or why it cannot |

## Inputs

[defaults/main.yml](defaults/main.yml): `generated_secrets_required_typed`
(files that must be typed in on hcloud and aws, never generated). Group
variables: `mainbus_generated_secrets` (the shared declaration in
`ansible/inventory/group_vars/hypervisor/generated_secrets.yml`),
`mainbus_typed_secrets` (the environment's `typed_secrets.yml`),
`mainbus_data_dir`, `mainbus_bin_dir`, `mainbus_sops_config`,
`mainbus_age_key`, `mainbus_provider`. Needs the age key and its
recipient in `.sops.yaml` first (`env_secrets`).

## Facts it leaves

- `generated_secrets_problem` (`plan.yml`): empty, or what is missing and
  the command that fixes it. The preflight reports it.
- `generated_secrets_result` (registered by `main.yml`): `created` and
  `waiting`, which the two messages print.

## Second run

Safe and silent: the module plans with `os.path.lexists` on each declared
file and writes only the missing ones, so a second run creates nothing.

## Check mode

`plan.yml` is check mode by design: "Plan the missing generated secrets,
writing nothing" sets `check_mode: true`, and the module
(`supports_check_mode=True`) returns before it writes when
`module.check_mode` is set. `main.yml` under `--check` writes nothing for
the same reason; `bin/mainbus` passes no `--check`.

## Rollback

None: a written file is ciphertext to commit. Changing a value is
`mainbus secret-edit`; deleting a file and running again gives fresh
values for its whole group: only when the old values are not in use, or
when the component reads the new ones.

## Upstream

Its own module runs the pinned `sops` binary. `community.sops.sops_encrypt`
(GPL-3.0, a collection that is not pinned) covers only the encrypt step;
the groups, the copies and never rotating are this role's real work, so it
is kept as it is.

## Tests and docs

- Suite `preflight` (its `paths` hold the role; `tests/preflight/`).
- Secrets page: [Generated secrets](https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets).
