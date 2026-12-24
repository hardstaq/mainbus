# `env_secrets`

The environment's generated material in `environments/<env>/.secrets/`
(gitignored): the SSH key, the RKE2 token, the Flux deploy and code keys,
the age key with its recipient in `.sops.yaml`, and the root CA, kept
outside the cluster so that a rebuilt cluster keeps the root every device
already trusts. Each is created once and reused. With the
environment's nodes already there, a missing SSH key, RKE2 token or root
CA key stops the run before anything is generated.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/00-hypervisor.yml` (`mainbus up`), `ansible/playbooks/secrets-init.yml` (`mainbus secrets-init`) | creates what is missing, after `records.yml` when no preflight judged it |
| `tasks_from: records` | `preflight` (group secrets) | read only: do nodes exist, and which file they depend on is missing |
| `tasks_from: age_read` | `preflight` (group secrets) | read only: the age key against `.sops.yaml` |

## Inputs

[defaults/main.yml](defaults/main.yml): how `records.yml` finds nodes
(`env_secrets_virsh`, `env_secrets_vm_prefix`,
`env_secrets_node_addresses`, the SSH probe), and two switches that
allow a new file while nodes exist: `env_secrets_allow_new_ssh_key` (set
by `ansible/playbooks/rebuild.yml`) and `env_secrets_allow_new_ca` (an
extra var, on purpose only). Group variables:
`mainbus_secrets_dir`, `mainbus_ssh_key`, `mainbus_flux_deploy_key`,
`mainbus_flux_code_key`, `mainbus_age_key`, `mainbus_sops_config`,
`mainbus_bin_dir`, `mainbus_ca_root_crt`, `mainbus_ca_root_key`,
`mainbus_ca_script`, `mainbus_env`.

## Facts it leaves

- `env_secrets_records_problem`, `env_secrets_nodes_found` (`records.yml`):
  the refusal, and whether a node exists; `rke2_token.yml` makes the token
  only when none does.
- `env_secrets_recipients`, `env_secrets_age_new`,
  `env_secrets_age_problem` (`age_read.yml`).

## Second run

Safe. Every key is made with `creates:` ("Generate the environment SSH
key", "Generate the Flux deploy key", "Generate the Flux code key",
"Generate the age key"); "Generate the RKE2 token" has `force: false`;
"Write the public key into .sops.yaml (first run only)" runs only while
the placeholder is there; `scripts/mainbus-ca.sh root` creates the root
CA once and reports `created` only then ("Create or check the root CA").

## Check mode

The two read-only entry points work under `--check`: "Read the public key
of the age key on disk" and "Read the subject of the environment's CA
certificate" set `check_mode: false`. "Check whether a node answers on
its SSH port" does not: under `--check` it is skipped with `rc` 0, so
`env_secrets_existing_nodes` ([vars/main.yml](vars/main.yml)) counts every
inventory node as existing. `bin/mainbus` passes no `--check`.

## Rollback

None, and none is wanted: a new SSH key, RKE2 token, age key or root CA
breaks what already runs. Losing one is a restore from backup
([what the operator keeps](https://docs.hardstaq.com/mainbus/operator-records.html)).

## Upstream

Uses `ansible.builtin` modules with `ssh-keygen`, `age-keygen` and
`scripts/mainbus-ca.sh`. `community.crypto.openssh_keypair` (a collection
that is not pinned) would replace the three `ssh-keygen` tasks at the cost
of a new collection; no module makes age keys, and the root CA flow is
MainBus's own (see `mainbus_ca`'s README). Kept as it is.

## Tests and docs

- Suite `env_secrets` (`tests/env_secrets/`: the records check, the RKE2
  token), and `preflight`.
- Operator records page: [What mainbus up checks](https://docs.hardstaq.com/mainbus/operator-records.html#what-mainbus-up-checks);
  [the secrets page](https://docs.hardstaq.com/mainbus/secrets.html).
