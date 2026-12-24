# examples

An environment repository of samples (ADR-0040): the shape every
customer's `mainbus-env-<name>` repository has, with fake values. Nothing
here is ever deployed: `bin/mainbus` refuses every live verb on an example
(`scripts/mainbus_locate.py`), and the rules in `.sops.yaml` keep their
placeholders, so no key or token is ever made for them.

It has two jobs:

- **The fixture of the code's `mainbus test`.** Every suite runs on these three
  environments, whatever `ENV` says ([tests/README.md](../tests/README.md),
  "The samples"): the render, `tests/render/validate.py`, the kustomize
  snapshots and the Ansible judgements read `examples/` and nothing of a
  real environment.
- **The template of a new environment repository.** Copy this directory,
  keep the sample closest to the new environment's provider, rename it and
  replace every value ([environments page](https://docs.hardstaq.com/mainbus/environments.html)).
  Its `.github/workflows/check.yml`, `.gitignore` and
  `.yamllint` are the repository's own, unchanged; this README is the one
  file to rewrite for the customer.

## What is here

| Path | What |
|---|---|
| `.sops.yaml` | The samples' SOPS rules: `^clusters/<env>/` to the environment's age key (values only), `^environments/<env>/secrets/hcloud\.sops\.yaml$` (the Hetzner tokens) and `^environments/<env>/secrets/aws\.sops\.yaml$` (the AWS access keys) to the operator's own keys only; placeholders here (`PLACEHOLDER_AGE_RECIPIENT_<env>`, `PLACEHOLDER_OPERATOR_RECIPIENT_<env>`) |
| `.gitignore` | Every environment's `.secrets/` and the key-material patterns of the code repository |
| `.yamllint` | The code repository's yamllint rules |
| (no `Makefile`) | Every command is the code's `mainbus` (ADR-0043): `mainbus check --repo . --all` checks this repository, `uv run --project <code> yamllint .` lints it |
| `.github/workflows/check.yml` | CI on every push and pull request: the code checked out at each environment's `code.ref` with the read-only deploy key in the secret `MAINBUS_CODE_KEY`, its pinned tools, yamllint, and `mainbus check --repo env --all` with `MAINBUS_REPOS` naming this checkout (one job per ref) |
| `environments/libvirt-sample/` | A local environment on libvirt: three nodes as VMs, `libvirt-sample.mainbus.test`, nodes on `10.78.0.0/24`, a fake operator, libvirt names carrying `mbsample` (network `mbsample`, bridge `virbr-mbsample`, pools `mbsample` and `mbsample-backup-store`, VM prefix `mbsample-`), stage `lab`, the VM component |
| `environments/hcloud-sample/` | A Hetzner Cloud environment (ADR-0038), with a hand-written `provider.yml` in the shape `mainbus reserve` writes, cluster ranges off RKE2's defaults, no VM component |
| `environments/aws-sample/` | An AWS environment (ADR-0046, [AWS page](https://docs.hardstaq.com/mainbus/aws.html)): account 123456789012 (AWS's documentation account), eu-central-1 in `euc1-az2`, backups in eu-west-1 (buckets `mainbusawssample` and `mainbusawssamplelogs`), three c6a.2xlarge at 10.0.1.11 to .13, one Longhorn replica, a hand-written `provider.yml` in the shape `mainbus reserve` writes from the stack's Outputs, its own cluster ranges, no VM component |
| `clusters/<env>/` | What the sync would apply to each, two sources (ADR-0040): `kustomization.yaml` listing `platform.yaml`, which declares the code as the GitRepository `mainbus` and the Kustomization `platform` on the code's `layouts/libvirt` (with the VM component), `layouts/hcloud` or `layouts/aws` ([layouts/README.md](../layouts/README.md)). A new environment copies these two files unchanged. No `secrets/`: nothing is ever generated for a sample |
| `sizing-interview.yaml` | The questions of `mainbus sizing` with nothing filled in, every field at its default: copy it, fill in what is known about an installation, and run `mainbus sizing --input <the copy>` (`scripts/customer-sizing.py`, which `tests/customer_sizing` holds to it). Not part of an environment repository; a new one may leave it out |

No environment here has a `generated_secrets.yml`: the code's
`ansible/inventory/group_vars/hypervisor/generated_secrets.yml` declares the
generated secrets of every environment
([Generated secrets](https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets)), so an
environment repository copies none.

## Values

Every value is fake: domains under `mainbus.test`, mail on `example.com`,
public addresses from the documentation ranges (`198.51.100.0/24`,
`203.0.113.0/24`), operator `sample-operator`, the environment repository
`example/mainbus-env-sample` (`flux_sync.url`); only `code.url` names a real
repository, the code's. Never put a real value here:
`mainbus test` would then check it as if it were a sample, and the code
repository holds no environment's data.

## Checking it

```sh
mainbus check --repo . --all              # from this directory: every environment checked offline
uv run --project <code> yamllint .        # the code's yamllint rules (<code>: the code's checkout)
```

The code's `mainbus test` runs `mainbus check --repo examples --all` (the
suite `check`). A real environment repository runs the same from its own
checkout (`mainbus check --repo . --all`) and in its CI; its owner adds the Actions secret
`MAINBUS_CODE_KEY`, a read-only deploy key of the code repository, once
([Checking an environment repository](https://docs.hardstaq.com/mainbus/environments.html#checking-an-environment-repository)).

## Keys

An environment repository keeps each environment's keys gitignored in
`environments/<env>/.secrets/`, inside its checkout (ADR-0040).
`git clean -xfd` in such a checkout deletes the age key and the root
CA's key: back them up first
([operator records](https://docs.hardstaq.com/mainbus/operator-records.html)).
The samples have none.
