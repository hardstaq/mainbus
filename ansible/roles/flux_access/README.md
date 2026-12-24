# `flux_access`

Proves, before Flux is installed, that each Git source Flux reads can be
read with its own deploy key and that the ref Flux reads is pushed: the
environment's repository, and with two sources the code's, at the ref
the environment file names. A
missing key then fails with instructions instead of as a FluxInstance or
a GitRepository that never becomes ready.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/40-flux.yml` (`mainbus up`) | runs `read.yml` only when no preflight ran (`preflight_done`), then stops on `flux_access_problem` |
| `tasks_from: read` | `preflight` (group `flux`, with `flux_access_sources` limited to the sources whose key exists) | the check itself, reporting instead of stopping |

## Inputs

[defaults/main.yml](defaults/main.yml): `flux_access_sources`, every
source of the group variable `mainbus_flux_sources` (name, url, ref, key,
known_hosts, hint). Also `mainbus_secrets_dir` (where the pinned host keys
are written) and `preflight_done`.

## Facts it leaves

- `flux_access_problem`: empty, or what is wrong and how to fix it, for
  every source.
- `flux_access_remote_sha`: the commit of the environment's sync ref on
  the remote, or empty.
- `flux_access_code_sha`: the commit of the code's ref (the peeled commit
  of an annotated tag), or empty.

## Second run

Safe. It changes nothing but the pinned host keys files ("Write the
pinned host keys for the check", `ansible.builtin.copy`, unchanged on a
second run with the same keys).

## Check mode

Works under `--check`: "Check that each deploy key can read its
repository" sets `check_mode: false`, so `git ls-remote` runs and the
judgement is real. The host keys file is then not written, so a first run
under `--check` reads with whatever file is there. `bin/mainbus` passes no
`--check`.

## Rollback

Nothing to roll back.

## Upstream

Uses only `ansible.builtin` modules. It is a MainBus specific preflight of
the deploy keys; no upstream role or collection does it.

## Tests and docs

- Suite `flux_access` (`tests/flux_access/judgements.yml`: branches,
  tags, the peeled commit, what each reports); `read.yml` also runs in the
  suite `preflight`.
- Environments page: [Two sources](https://docs.hardstaq.com/mainbus/environments.html#two-sources)
  and [The configuration file](https://docs.hardstaq.com/mainbus/environments.html#the-configuration-file)
  (`flux_sync`, `code`).
