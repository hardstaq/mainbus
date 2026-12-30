# Testing

`mainbus lint` and `mainbus test` run offline: no libvirt, no lab, no network but
the first `mainbus deps-lint` and the first Cargo build of the rust suite or of
`mainbus lint` (the crates, once, into `~/.cache/mainbus/cargo`; `mainbus tools`
installs the pinned Rust before it, ADR-0033). CI runs both on every push
and pull request (`.github/workflows/ci.yml`), each in a job of its own
(`lint`, `test`) and the two side by side. The live checks are
separate commands, run by hand on a running environment: `mainbus smoke`, `mainbus drill`,
`mainbus test-customer-network`, `mainbus test-customer-policy` (kind),
`mainbus test-public-ingress` ("The public ingress", below) and the
full cycle, `mainbus test-full` (by hand, on a workstation). One more
needs only a local docker daemon and no lab or cluster: `uv run python
tests/customer_layer/authentik_groups_live.py` (about five minutes, no `mainbus`
target) proves that a customer admin creates no group in authentik and cannot
re-parent one, on the pinned authentik image with the repository's blueprints,
on a fresh database and on one upgraded from an earlier commit, and what
authentik's worker decides about the user side (a probe notification rule bound
to the invariant policy) and about an operator's name taken by a customer
admin's user
([platform/authentik/README.md](../platform/authentik/README.md), "Customer
admins create no groups"); its expected output is
`tests/customer_layer/authentik_groups_live.expected`.

**Which tools.** The pinned tools are per release,
`~/.cache/mainbus/bin/<release>` (`scripts/tools-bin.sh`). `mainbus lint`,
`mainbus test` and Rust use the newest release file's, so a test's verdict
(the kustomize snapshots, promtool) does not depend on which environment
ran `mainbus up` last: mainbus test exports that directory as `MAINBUS_BIN` to
the suites. The Ansible suites run with the libvirt sample's inventory
("The samples", below) and so use its release. `mainbus tools -e <env>`
installs that environment's release; while the newest release is not the
one you installed, also run `mainbus tools --release newest`.

## The samples

`mainbus test` never reads a real environment. Every suite runs on the
samples of `examples/`, an environment repository of samples that nothing
deploys (ADR-0040, [examples/README.md](../examples/README.md)):

- `examples/environments/libvirt-sample`: a local environment with fake
  values (`libvirt-sample.mainbus.test`, nodes on `10.78.0.0/24`, libvirt
  names carrying `mbsample`, stage `lab`, the VM component);
- `examples/environments/hcloud-sample`: a Hetzner Cloud environment with
  a hand-written `provider.yml`, cluster ranges off RKE2's defaults, no VM
  component;
- `examples/environments/aws-sample`: an AWS environment (ADR-0046) with a
  hand-written `provider.yml` in the shape `mainbus reserve` writes from
  the stack's Outputs, account 123456789012, eu-central-1 in `euc1-az2`,
  one Longhorn replica, cluster ranges of its own, no VM component ("The
  aws sample", below);
- `examples/clusters/<sample>`, two sources each (ADR-0040): only
  `platform.yaml`, which applies the code's `layouts/<provider>`
  ([layouts/README.md](../layouts/README.md));
- `examples/.sops.yaml` (placeholders only), `examples/.gitignore` and
  `examples/.yamllint`.

The inventory is fixed in the CLI (`cli/src/targets/mod.rs`), whatever
`-e` says: `TEST_INVENTORY` (the shared inventory and the
libvirt sample) for every suite and `mainbus lint`, and
`TEST_HCLOUD_INVENTORY` (the hcloud sample) for the suites of Hetzner
Cloud, `TEST_AWS_INVENTORY` (the aws sample: `-i ansible/inventory -i
examples/environments/aws-sample/inventory`) for those of AWS. The render
suite empties `tests/render/out/` before it renders,
so nothing of an earlier run is checked. A suite that needs a real
environment's shape copies a sample into its own temporary directory,
under another name where a live verb must accept it (`hcloud_smoke` runs
the hcloud sample as `hsample`, the aws suites the aws sample as `asample`:
an example is refused by every live verb).
A suite that looks up a SOPS rule finds it by its `path_regex`, never by
its position.

**One data root at a time.** `tests/render/validate.py`,
`tests/render/snapshot.py` and `tests/render/flux_build.py` read the code
from this checkout and the environments from a data root, by default
`examples/`: every `environments/` and `clusters/` path goes through it,
and a Flux Kustomization's `spec.path` resolves by its `sourceRef`, the
`mainbus` source in the code and `flux-system` in the data root.
An environment lists no Flux Kustomization in its
`clusters/<env>/`: `validate.py` copies the files of the layout its
`platform.yaml` applies (`flux_build.py`, `layout_files`) to
`tests/render/out/flux/<env>/`, and runs every check of the Flux Kustomizations there; the
checks of what is on disk in the data root (the SOPS rules, the Secrets in
clear, `platform.yaml` itself) read its `clusters/`. `snapshot.py` hashes
each layout's build with `platform/`, and `tests/render/test_layouts.py`
checks which source each layout's Kustomizations read, and that the
layouts build.
Their options, for another data root:

```sh
uv run python tests/render/validate.py --data-root DIR --out DIR/render --env-only
uv run python tests/render/snapshot.py --data-root DIR --env-only
```

`--out` names render.yml's output for that data root: one libvirt
environment's at `--out` itself, each hcloud or aws environment's at
`--out/<env>` (the hcloud sample's at `out/hcloud-sample`, the aws
sample's at `out/aws-sample` in `mainbus test`). A data root without a
libvirt environment (a repository of Hetzner Cloud or AWS environments
only) has no libvirt render: the
checks that read it are skipped, said so once, and count for nothing; an
hcloud or aws environment without a render (before `mainbus reserve` wrote
its `provider.yml`) gets the checks of its files. `--env-only` skips the checks of the code alone (the
docs, pins, registers, the CLI and CI, the samples as a fixture),
prints them as `skip` and counts them for nothing: the code's own `mainbus
test` runs them. The data root may be anywhere: inside this checkout
(`examples/`) or an environment repository elsewhere
(`~/src/mainbus-env-<name>`, a temporary directory), whose paths
the messages name from the directory holding it
(`mainbus-env-<name>/clusters/<name>/...`). `snapshot.py` keeps the hashes of
the data roots in this checkout in one `tests/render/snapshots.sha256`, by
path; a run compares, and with `--update` rewrites, only what it builds. A
data root outside this checkout has no stored hashes: its
`clusters/<env>` are built and must render something, with `--env-only`
and never `--update`. `bin/mainbus check` runs both, with the render, on an
environment repository ([environments,
Checking an environment repository](https://docs.hardstaq.com/mainbus/environments.html#checking-an-environment-repository)); the suite `check` runs it on the samples, on a
copy of them outside this checkout (renamed `lvsample`, `hcsample` and
`awssample`: the samples' long names are exempt only where they are the
code's `examples/`), and on a second copy whose one environment shares the
first's domain, which `--all` must refuse alone, the same cluster ranges
included.

**No suite reads the workstation's registry.** `mainbus test` exports an
empty `MAINBUS_REPOS`, which replaces `~/.config/mainbus/repos`; a suite
that needs a registry names its own (`tests/bin`, `tests/check`), and the
preflight's cases name theirs in `mainbus_env_repos` (its run as
bin/mainbus runs it, `tests/preflight/data_root.yml`, in `MAINBUS_REPOS`).

**No real environment.** `mainbus test` reads no real environment: the code
repository holds none (ADR-0040). A real environment is checked by `mainbus check`,
with this code, in its own repository and in that repository's CI.

### The aws sample

The provider layer on AWS (ADR-0046, [AWS](https://docs.hardstaq.com/mainbus/aws.html)) is tested
**offline**: no suite, no test and no tool calls an AWS API, holds a
credential or reaches `*.amazonaws.com`. The aws suites run the playbooks
as `bin/mainbus` runs them against **a local emulator on 127.0.0.1**,
`tests/aws_stub` ([its README](aws_stub/README.md)): moto 5.2.7 in
server mode behind a proxy of our own that verifies every SigV4 signature
with the fixed fake keys of `tests/aws_stub/keys.py`, maps each key to its
kind, logs every call and judges it against the kind's policy, and answers
what moto lacks (STS identities per kind, EC2 DryRun, CloudTrail, Service
Quotas, the EBS direct APIs, IMDSv2). Each suite asserts that every call
its playbooks made is one the kind's policy allows, and that no key is in
any output. The render suite renders `examples/environments/aws-sample`
into `tests/render/out/aws-sample` with `TEST_AWS_INVENTORY`: the first-boot
and format scripts and node_base's VPN address files for each node, the
node firewall with the load balancer's subnet, and what Flux gets, checked
by `validate.py` with the other two samples.

**The `aws-test` dependency group.** moto (with its CloudFormation and S3
extras, which bring boto3 and botocore), flask, flask-cors and cfn-lint are
**test only**, in the uv dependency group `aws-test` of `pyproject.toml`:
never installed for operators, never imported by runtime code (the module
`mainbus_aws` is Python's standard library). The aws suites run `uv run
--group aws-test ...`. Footprint: about 148 MB added to the virtual
environment; the
emulator about 56 MB resident at its start and about 1 s to start, more as
moto loads each service. The aws suites together take about 6 and a half
minutes one at a time on a workstation (each suite's seconds in
`tests/suites.toml`).

## Suites

`mainbus test` is split into suites, one per directory of `tests/`, plus
`playbooks` (the syntax check of the playbooks) and `rust` (`cargo test`
of `rust/` and of the CLI in `cli/`, whose drift test fails when a
documented `mainbus` command does not exist, ADR-0043).
`docs_pages` checks the documentation site's pages against this checkout
when `MAINBUS_DOCS_DIR` names a checkout of the documentation repository
(`mdbook` on `PATH`): that repository's own checks with `CODE_DIR` set here,
and the drift test over its pages; without the variable it is skipped, and
says so. Set it before a change to an alert, a hostname, kubelogin, the
customer examples or a printed docs URL, so a page that drifts is found
before the release, not after. With `MAINBUS_DOCS_REQUIRED=1` a
missing checkout fails the suite instead of skipping it.
The full run takes about half an hour one at a time on a workstation, most of
it in a few suites: `preflight` alone about 2, `node_rebuild` about 2, and
`fresh_clone` about 4 (a new workstation from fresh clones,
[What the test proves](https://docs.hardstaq.com/mainbus/new-workstation.html#what-the-test-proves)). Offline, it fetches
nothing where uv's caches already hold `.python-version`'s Python and
`uv.lock`'s wheels, and downloads them first where they do not (a fresh CI
runner). Two runs of it are not in `mainbus test`: `FRESH_CLONE=online mainbus
test --suite fresh_clone`, everything downloaded into empty caches, before a
release; and `mainbus test-fresh-clone-envs`, the same for this workstation's
own environment repositories.

```sh
mainbus test-list                          # every suite: time, what it covers, its paths
mainbus test --suite list                    # the same; list takes no other suite
mainbus test --suite render,node_firewall    # only those, in mainbus test's order
mainbus test                               # every suite, one at a time, stops at the first failure
mainbus test --jobs 8                        # every suite, 8 at a time ("In parallel" below)
```

Pick the suites while iterating:

- `render` on nearly any change: it renders every template and
  `tests/render/validate.py` checks the whole repository (docs prose, pins,
  registers, Secrets, Flux variables, the roles' tasks, the CLI), on
  the samples ("The samples", above). About 90 seconds, more on a loaded workstation.
- Then every suite whose paths, as `mainbus test-list` prints them, name a
  path you changed: a path can be in several. A role under
  `ansible/roles/<role>/` usually has the suite `<role>`, and every role is
  parsed by `playbooks`: run `render,playbooks,<suite>`. A script under
  `scripts/` has the suite that names it.
- When unsure, run the full `mainbus test`.

**The full `mainbus test` is still required before the final commit**, as is
`mainbus lint`: a suite that passes alone says nothing about the others. A
selected run ends with a line saying which suites ran. CI and
`mainbus release-tag` always run every suite: CI as many at a time as its
runner has CPUs ("In parallel" below),
`release-tag` one at a time, whatever `--suite` or `--jobs` it was given.
Only `--suite` selects: a `SUITE` in the environment is ignored and every
suite runs, so a stray variable never shrinks the run.

No suite needs another's output: the render suite writes
`tests/render/out/` and reads it itself, every other test works in its own
temporary directory, so a suite gives the same verdict alone as in the full
run.

## In parallel

`mainbus test --jobs 8` runs every suite too, 8 at a time, the longest first
(by the seconds on its rule line), each suite's output printed whole when
it ends; after a failure no new suite starts, and mainbus test fails. It
works with `--suite` as well. The full run takes about a third of the time
with `--jobs 8`, with the same checks; the longest suite alone sets the
floor.

It is safe because the suites share nothing they write: the render
suite's `tests/render/out/` and Cargo's `rust/target/` are each used by
one suite, every other test works in a temporary directory, and the
servers the tests start listen on a port the kernel picks. The doubt that
remains is timing: a few tests poll stubs with short retries, so on a
loaded machine a parallel run could fail where a serial one passes. It
should not pass where a serial one fails: every suite passed alone, and none
reads another's output. A failure seen only with `--jobs`: run that suite
alone before believing it.

It is not the default: `mainbus test` and `mainbus release-tag` run the suites
one at a time, in the order they are written. CI and the release
workflow run as many as their runner has CPUs (`mainbus test --jobs $(nproc)`), 4 on a
GitHub-hosted `ubuntu-latest` runner. The whole run uses less than 1 GiB of
memory.

## Adding a suite

A new directory `tests/<name>/` is a new suite: a table in
`tests/suites.toml`, written where it should run among the others (the full
run follows the order they are written in), which says its time, what it
covers, its paths and its commands:

```toml
[<name>]
seconds = <seconds>
what = "<what it covers>"
paths = "<paths it covers>"
run = [
  "uv run python tests/<name>/test_<name>.py",
]
```

`tests/render/validate.py` fails a directory of `tests/` that is no suite,
a suite that runs another directory's tests, a table without its four
keys, and a test file (`test_*.py`, `judgements.yml`, `*_run.yml`) that no
suite runs. It also fails a suite whose paths miss a file of the repository
its tests read (`ROOT / "<path>"` in its Python, `../../<path>` and
`include_role` in its playbooks) or name a path that does not exist, so
`mainbus test-list` stays a true guide. The `cli_test` suite runs
`mainbus test` itself to prove how `--suite`, `--jobs` and `list` select.

## The public ingress

```sh
mainbus test-public-ingress -e <env>              # the application stays, its certificate is reused
mainbus test-public-ingress -e <env> --remove     # deleted at the end
```

`tests/public_ingress/public_ingress_live.py` puts a minimal application
on the installation's public ingress and checks it from the internet. Not
in `mainbus test`, and never run by `mainbus test-full`: it needs a public DNS
record, which **the operator sets by hand**. The test never calls
Cloudflare or any DNS API.

1. It reads the public ingress address from the environment (on hcloud the
   Load Balancer's IPv4 in `provider.yml`, on aws the Network Load
   Balancer's Elastic IP there, on libvirt
   `loadbalancer.addresses.ingress`), refuses one that is not a public
   IPv4 (a local environment has none) or that differs from the cluster's
   `ingress_ip` (ConfigMap `flux-system/mainbus-environment`), and prints
   the record: `canary.<domain>`, type `A`, that address; on Cloudflare
   DNS only, not proxied; no `AAAA`.
2. It asks 1.1.1.1 and 9.9.9.9 directly (never CoreDNS or the VPN's
   resolver). A missing or wrong record fails the run with what is
   missing, before anything is applied.
3. It refuses when the route to the address goes through a WireGuard
   tunnel (`mainbus vpn-down`).
4. Under the environment's host lock, it applies, as a customer would, the
   namespace `c-public-ingress` (customer-quota and customer-limits as
   `mainbus test-customer-network` makes them), one busybox httpd (5m CPU,
   8Mi, non-root, Pod Security restricted), a Service, a NetworkPolicy
   (in from Traefik's pods only, no egress), its own Let's Encrypt
   `Issuer` (HTTP-01; MainBus has no public ClusterIssuer, ADR-0019) and
   an Ingress naming exactly the `websecure` entrypoint. Everything is
   labelled `mainbus.hardstaq.com/test=public-ingress`; a namespace of
   that name without the label, or another Ingress for the name, stops it.
5. It waits for the Certificate, then GETs `https://canary.<domain>/`
   from the public address: 200 with the page's body, the peer is that
   address, the certificate verifies for the name against the
   workstation's store and is the one the CertificateRequest holds (so a
   `mainbus-ca` certificate, trusted after `mainbus trust-ca`, cannot pass).
   The Ingress is on `websecure` alone, so the `vpn` entrypoint has no
   route for the name.

`canary.<domain>` is a customer-layer name, not a platform hostname: the
platform's names are VPN-only and CoreDNS answers them with `traefik-vpn`,
while a customer's name falls through to the public record, which is the
path this test proves (ADR-0026, "Customers' own applications"). The name
is one constant, `HOST_LABEL`. Stage `lab` or `pre` only (ADR-0027). DNS
is left alone either way: remove the record by hand when done. Let's
Encrypt allows 5 duplicate certificates per name per 7 days, which is why
the application stays unless `--remove`. `mainbus test --suite public_ingress`
runs its offline parts on stubs.
