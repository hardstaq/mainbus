# `mainbus_ca`

The platform CA's intermediate, so that the root's key stays out of the
cluster and a rebuilt cluster asks no device to trust a new root: the Secret
`cert-manager/mainbus-ca` that the ClusterIssuer `mainbus-ca` signs with.
Signed on the workstation with the root kept there
(`scripts/mainbus-ca.sh`), its key crossing to the node only on kubectl's
stdin. A new intermediate when the cluster has none, when it does not
chain to the root, or when it has less than 90 days left; then every
certificate still carrying the previous one is re-issued. The check for
the old in-cluster root is shared with the preflight.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/42-mainbus-ca.yml` (`mainbus up`, first server), after Flux | the intermediate and the re-issue |
| `tasks_from: old_certificate` | `preflight` (group cluster, when the cluster answers, with the workstation's kubectl as `mainbus_ca_kubectl`); also `main.yml` | read only: does the old in-cluster root Certificate still exist |

## Inputs

[defaults/main.yml](defaults/main.yml): `mainbus_ca_workstation` (where
the root key is), `mainbus_ca_kubectl`, the waits. Group variables:
`mainbus_rke2_kubectl`, `mainbus_ca_script`, `mainbus_ca_script_env`,
`mainbus_environment`. The root itself is `env_secrets`'s (`ca.yml`).

## Facts it leaves

- `mainbus_ca_old_certificate_problem` (`old_certificate.yml`): empty, or
  what to do (push the change that removes the old Certificate first).

## Second run

Safe and quiet: "Sign a new intermediate and put it in the cluster" runs
only when the verdict starts with `renew`, and `reissue.yml` re-issues
only the certificates whose Secret does not carry the current
intermediate ("Keep what is stale"); without anything stale it reads and
changes nothing.

## Check mode

Its reads set `check_mode: false` ("Look for the old in-cluster root
Certificate", "Read the intermediate in the cluster", "Check it against
the root", the lists of `reissue.yml`), so the preflight's read is real.
The writes ("Sign the intermediate with the root", "Write the Secret from
stdin", "Trigger the re-issue (as cmctl renew)") are commands skipped
under `--check`. `bin/mainbus` passes no `--check`.

## Rollback

None: the previous intermediate is replaced (`kubectl replace`), and the
certificates it signed are re-issued. The root is untouched.

## Upstream

Uses `openssl` and `age` in `scripts/mainbus-ca.sh`, and `kubectl`. The
`community.crypto` modules (`x509_certificate`, `openssl_csr`,
`openssl_privatekey` and their `_pipe` forms; the collection is not pinned)
read the root's key from a file or a module argument, while the script
decrypts it with `age` only into a pipe that `openssl` reads, so the root's
key is never on disk in clear. Kept as it is.

## Tests and docs

- Suite `mainbus_ca` (`tests/mainbus_ca/`: the root and its name
  constraints, the intermediate on a stub kubectl, `mainbus trust-ca`);
  `old_certificate.yml` also in `preflight`.
- [platform/mainbus-ca/README.md](../../../platform/mainbus-ca/README.md),
  "What `mainbus up` does".
