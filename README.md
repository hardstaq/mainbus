# MainBus

[![Latest release](https://img.shields.io/github/v/release/hardstaq/mainbus?label=release&color=F58819)](https://github.com/hardstaq/mainbus/releases/latest)
[![CI status](https://img.shields.io/github/actions/workflow/status/hardstaq/mainbus/ci.yml?branch=master&label=CI)](https://github.com/hardstaq/mainbus/actions/workflows/ci.yml)
[![License: AGPL-3.0-only](https://img.shields.io/badge/license-AGPL--3.0--only-F58819)](LICENSE)
[![Documentation](https://img.shields.io/badge/docs-docs.hardstaq.com-F58819)](https://docs.hardstaq.com/mainbus/)

MainBus is a complete, dedicated platform for running your company's
infrastructure and apps. Each customer gets one installation of its own,
never a shared one. It
is built from open source components (Kubernetes, Flux, Forgejo, authentik,
Longhorn, monitoring and backups among them) and installed and run with its
own command line, `mainbus`. This repository is the code. It is free
software under the GNU Affero General Public License version 3: see
[LICENSE](LICENSE) and [NOTICE](NOTICE). Contributions are welcome under
the terms in [CONTRIBUTING.md](CONTRIBUTING.md).

The documentation, for operators and for a customer's people, is at
[docs.hardstaq.com/mainbus](https://docs.hardstaq.com/mainbus/).

## What you need

MainBus is run from a Linux machine on x86_64 (amd64): the tools a release
pins are Linux amd64 binaries, so macOS and ARM machines are not supported.
No minimum version is listed where the code checks none: the versions that
matter are pinned and fetched for you.

MainBus is developed on Arch Linux, and its CI runs the offline checks on
Ubuntu. The Debian, Ubuntu and Fedora instructions below use those
distributions' usual package names; issues specific to a distribution may
come up there. `scripts/prepare-workstation.sh` is for Arch only.

| What | Why | When |
|---|---|---|
| git, ssh, openssl, curl, tar, xz, unzip, flock, a C compiler (gcc or clang) | the code calls them; the pinned Rust links the CLI with `cc` | always |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | runs every Python step, and brings the Python the code pins (3.13, `.python-version`) | always |
| libvirt with QEMU and KVM, its development headers and pkg-config | the local lab's VMs run on it; `libvirt-python` builds against the headers | the local lab only |
| [docker](https://docs.docker.com/engine/install/) with [buildx](https://docs.docker.com/build/install-buildx/) | `mainbus up` and `mainbus image-check` build MainBus's own image | `mainbus up`, `mainbus image-check` |
| NetworkManager, or wireguard-tools with systemd-resolved | the operator's VPN to an installation | after the first `mainbus up` |
| A git host for environment repositories | Flux reads each environment's private repository over SSH with a read-only deploy key | an installation |

Everything else is pinned per release in `releases/` and installed under
`~/.cache/mainbus` by `bin/mainbus deps` (or `bin/mainbus tools`), each
download checked by sha256: Rust, sops, age, kubectl, helm and the rest.
None of it is installed system wide. The basics, per distribution:

```sh
sudo apt install git openssh-client openssl curl xz-utils unzip util-linux gcc    # Debian, Ubuntu
sudo dnf install git openssh-clients openssl curl xz unzip util-linux gcc uv      # Fedora
sudo pacman -S --needed git openssh openssl curl xz unzip util-linux gcc uv      # Arch Linux
```

Where the distribution has no uv package, use uv's own installer, which
puts it in `~/.local/bin`. The full list, and the local lab's packages per
distribution: [A new workstation](https://docs.hardstaq.com/mainbus/new-workstation.html#what-to-install).

## The code and the offline checks

```sh
git clone <this repository's URL> mainbus && cd mainbus
bin/mainbus deps --extras hcloud   # .venv, the Ansible collections, the pinned tools and Rust, the CLI
bin/mainbus lint                   # yamllint, ansible-lint, cargo fmt, clippy, licences
bin/mainbus test                   # every offline suite (mainbus test-list lists them)
bin/mainbus cli-install            # optional: mainbus in ~/.local/bin
```

`--extras hcloud` leaves out the `libvirt` extra, which needs the libvirt
headers; a machine with them runs plain `bin/mainbus deps`. The first run
downloads the pinned tools (the Rust toolchain alone is 210 MiB) and builds
the CLI, and the first `mainbus test` downloads the Python packages of the
AWS suites' local emulator (the `aws-test` group, about 148 MB). After
that, `mainbus lint` and `mainbus test` need no network, no lab and no
account anywhere. CI runs the same two on every push and pull
request ([What CI proves](#what-ci-proves-and-what-it-does-not)).

## From zero to a running MainBus

The local lab first: three VMs and a backup VM on a Linux machine with
libvirt and KVM. The libvirt sample gives each node 4 vCPUs and 12 GiB and
the backup VM 4 GiB: about 40 GiB of memory for the guests alone. Each step links the page with
the detail.

1. **libvirt.** Install QEMU, libvirt and its headers, dnsmasq and
   nftables, start the libvirt daemon, add yourself to the `libvirt`
   group, then log out and back in. On Arch Linux,
   `sudo scripts/prepare-workstation.sh` does all of it; for other
   distributions the packages and steps are in
   [A new workstation](https://docs.hardstaq.com/mainbus/new-workstation.html#what-to-install).
   [The local environment](https://docs.hardstaq.com/mainbus/local-environment.html#first-time)
2. **The CLI.** From the checkout, plain `bin/mainbus deps` (now with the
   `libvirt` extra) and `bin/mainbus cli-install`: `mainbus` is now in
   `~/.local/bin`.
   [A new workstation](https://docs.hardstaq.com/mainbus/new-workstation.html#the-first-run-in-order)
3. **An environment repository.** Copy one from `examples/` (see
   [Environment repositories](#environment-repositories)), create it as a
   private repository on your git host and push it. Register it with
   `mainbus repo add <path>` and list it with `mainbus envs`. If ufw is
   active, allow the environment's bridge now
   (`sudo scripts/prepare-workstation.sh` on Arch Linux writes the rules
   for the bridges of registered environments).
   [Environments](https://docs.hardstaq.com/mainbus/environments.html#creating-an-environment-repository)
4. **Tools and the offline check.** `mainbus tools -e <env>` installs the
   release's pinned tools. `mainbus check --repo <path> --all` checks the
   repository without touching anything.
5. **Secrets.** `mainbus secrets-init -e <env>` makes the keys and every
   generated secret. Back up the age key at once
   ([Bootstrap secrets](https://docs.hardstaq.com/mainbus/secrets.html#back-up-the-key)). Type the mail
   relay's login with `mainbus secret-set`, then commit and push.
   [The local environment](https://docs.hardstaq.com/mainbus/local-environment.html#first-time)
6. **Deploy keys.** Flux reads two repositories, each with its own
   read-only key that `mainbus secrets-init` made: add
   `flux-deploy-key.pub` to the environment repository and
   `flux-code-key.pub` to the code repository, as deploy keys without write
   access (on GitHub: the repository's Settings, Deploy keys). Adding one
   needs admin rights on that repository: the samples' `code.url` is
   `hardstaq/mainbus`, where its owner adds the code key, unless you point
   `code.url` at a copy of the code you administer. The GitHub CLI's
   `gh repo deploy-key add` is an optional shortcut.
   [Environments](https://docs.hardstaq.com/mainbus/environments.html#creating-an-environment-repository)
7. **The first `mainbus up`.** `mainbus up -e <env>`. It starts with a
   preflight that changes nothing and lists every problem with its fix. A
   fresh lab takes about 27 minutes.
   [The local environment](https://docs.hardstaq.com/mainbus/local-environment.html#how-up-works)
8. **Check it.** `mainbus smoke -e <env>` is read-only and checks the
   cluster from inside. The checks from outside are in
   [Verifying an installation](https://docs.hardstaq.com/mainbus/verify-installation.html).
9. **The VPN.** Every web tool is reached only through the VPN.
   `mainbus trust-ca -e <env>`, `mainbus vpn-import -e <env>`, then
   `mainbus vpn-up -e <env>`.
   [The local environment](https://docs.hardstaq.com/mainbus/local-environment.html#reaching-the-web-tools-the-vpn)
10. **The first administrator.** `mainbus credentials -e <env>` writes the
    default logins to the environment's `.secrets/`. Sign in to authentik as
    akadmin in a private window, create your own user under a name listed in
    `operator.usernames`, add it to `mainbus-admins` and give it a passkey or
    TOTP; every other listed name needs its own account too before the first
    customer admin is appointed. Automation creates no person.
    [Environments](https://docs.hardstaq.com/mainbus/environments.html#using-an-environment-from-the-workstation)

**On Hetzner Cloud.** The same steps, with these differences. A customer's
installation runs in its own cloud account (BYOC, see
[Naming](https://docs.hardstaq.com/mainbus/naming.html#byoc-bring-your-own-cloud)).

- No libvirt is needed: run `bin/mainbus deps --extras hcloud`. It needs
  the operator's hardware security keys, with their age plugin and pcscd
  (the token ceremony, linked below, says which). The Hetzner API tokens are
  encrypted to those keys only: `mainbus hcloud-operator-recipients`, then
  `mainbus hcloud-token-set` per token.
  [Hetzner Cloud](https://docs.hardstaq.com/mainbus/hcloud.html#the-token-ceremony)
- Two more typed secrets, the backup store's key and Loki's, and a backup
  bucket made by hand. Declare the backup store's key in
  `typed_secrets.yml` before `mainbus secrets-init`, which refuses an
  hcloud environment without it.
  [Onboarding a customer environment](https://docs.hardstaq.com/mainbus/onboarding.html#4-the-backup-bucket)
- Before the first up: `mainbus reserve`, set `vpn.endpoint`,
  `mainbus node-image`, push. A first up takes about 38 minutes.
  [Hetzner Cloud](https://docs.hardstaq.com/mainbus/hcloud.html#the-first-mainbus-up)

**On AWS** (ADR-0046): `mainbus test` checks it against a local emulator, so
make your first AWS installation in a **non-production account**. The same
steps as on Hetzner Cloud, with AWS's own services where they do better: one CloudFormation stack per environment, an AMI written
with the EBS direct APIs, a Network Load Balancer whose security group can
filter the API, the VPN's Elastic IP moved by the nodes' own role (no key
on any node), both buckets made by `mainbus up` in another country.

- No extra to install: the AWS calls are Python's standard library. The
  account's administrator deploys the IAM template `mainbus aws-bootstrap`
  renders, by hand, then the access keys are encrypted to the same hardware keys as the Hetzner tokens:
  `mainbus aws-operator-recipients`, then `mainbus aws-key-set` per kind,
  and `mainbus aws-smoke` proves them, creating nothing.
  [AWS](https://docs.hardstaq.com/mainbus/aws.html#the-key-ceremony)
- Before the first up: `mainbus reserve`, set `vpn.endpoint`,
  `mainbus node-image`, push.
  [AWS](https://docs.hardstaq.com/mainbus/aws.html#the-first-mainbus-up)

A customer's environment, step by step: [Onboarding a customer environment](https://docs.hardstaq.com/mainbus/onboarding.html).

## The CLI

`mainbus` is MainBus's command line, written in Rust in `cli/`
(ADR-0043). It runs the Ansible
playbooks, the checks and the day to day work. `bin/mainbus` runs this
checkout's CLI and rebuilds it when `cli/` changed. The link that
`bin/mainbus cli-install` puts in `~/.local/bin` does not rebuild: after a
pull, run `bin/mainbus` once or `mainbus cli-install` again.

Every command that changes an environment names it with `-e <env>`. There is
no default, and an exported variable never chooses where a change runs. Read
commands also take the environment that `eval "$(mainbus use <env>)"` set
for the shell
([Environments](https://docs.hardstaq.com/mainbus/environments.html#choosing-the-environment)).
Before a destructive command such as `mainbus down`, the CLI asks for the
environment's name and then a random code.

The commands a reader meets first:

```sh
mainbus --help                        # every command
mainbus up --help                     # one command's flags
mainbus -n up -e local                # print what would run, run nothing
mainbus -ne local up                  # the same: -n and -e before the command too, bundled
mainbus envs                          # every registered environment
mainbus up -e local                   # create or converge the environment
mainbus smoke -e local                # read-only check of a running environment
mainbus vpn-up -e local               # the VPN to that environment
eval "$(mainbus use local)"           # kubectl and KUBECONFIG for this shell
mainbus lint                          # offline, no environment
mainbus test                          # every offline suite
```

## Environment repositories

The code holds no environment. Each customer, and each lab, has its own
private environment repository, named `mainbus-env-<name>`
(ADR-0040). It
holds, for each of its environments:

- `environments/<env>/inventory/environment.yml`, the one configuration
  file, which also says which code and release the environment runs;
- the secrets, encrypted with SOPS and age, under `clusters/<env>/secrets/`;
- the Flux wiring, `clusters/<env>/`, which applies the code's `layouts/`.

To create one, copy `examples/`: it is the template, and also the fixture
of `mainbus test`. It has a libvirt sample, a Hetzner Cloud sample and an
AWS sample, its own CI workflow and a README. Every value in it is fake.
Copy the shared
files and the sample for your provider under your environment's name, edit
`environment.yml` and the rules in `.sops.yaml` (the template's comments say
what each is; `mainbus secrets-init` fills in the key), run `git init` with
`origin` set to the repository's `flux_sync.url`, create it as a private
repository on your git host and push it (Flux reads only what is pushed),
then register it with `mainbus repo add <path>`. Its `check.yml` is a
GitHub Actions workflow: give it the Actions secret `MAINBUS_CODE_KEY` once
([Onboarding a customer environment](https://docs.hardstaq.com/mainbus/onboarding.html#10-the-checks-ci-secret)) and it
runs `mainbus check` on every push. The steps:
[Environments](https://docs.hardstaq.com/mainbus/environments.html#creating-an-environment-repository)
and [examples/README.md](examples/README.md).

## The directories

| Directory | What it holds |
|---|---|
| `.github/` | The CI workflows of this repository |
| `ansible/` | The playbooks and roles that install and operate an environment |
| `bin/` | `bin/mainbus`, the launcher that builds and runs the CLI |
| `cli/` | The `mainbus` CLI in Rust: every command, its flags, the lock and the typed questions |
| `examples/` | An environment repository of samples: the template and the test fixture |
| `layouts/` | The Flux wiring per provider, applied from an environment's `clusters/<env>/` |
| `platform/` | One directory per component, shared by every environment |
| `releases/` | The bill of materials: every pinned version, one file per release |
| `rust/` | MainBus's own programs: the MainBus UI and the VPN leavers job |
| `scripts/` | Workstation preparation, the environment resolver, secrets, smoke and release helpers |
| `tests/` | The offline suites of `mainbus test`, one per directory, listed in `tests/suites.toml` |

At the top level, `Dockerfile` builds MainBus's own image, `CHANGELOG.md`
lists the changes per release and `CONTRIBUTING.md` has the rules for a
commit. `Makefile` has no targets: it names the `mainbus`
command to run instead.

An id such as ADR-0038 in a comment or a message names a design record of the
project. The records are not published; what an operator needs from them is in
the documentation.

## What CI proves, and what it does not

**On every push and pull request** (`.github/workflows/ci.yml`), two jobs
side by side on GitHub's hosted runners: `mainbus lint` (with the
dependency licence check) and `mainbus test` (every offline suite). All of
it is offline: renders, checks on stubs, a stubbed Hetzner API, a local AWS
emulator (no AWS API is ever called). Nothing is installed.

**The full cycle** (`mainbus test-full`) is a real install of the local
lab, started by hand on a workstation and never by CI: down, up, a second
up, smoke, the customer network boundary check, the restore drills,
maintain, rebuild, stop and start, smoke again, and a final down unless
`--keep`. It takes two to four hours. A pushed tag runs `.github/workflows/release.yml`.

**What neither proves.** No push is proven on a live cluster. Nothing runs
on Hetzner Cloud or AWS. No real environment repository is checked here: each
checks itself with its own `check.yml`. There is no upgrade from the
previous release and no restore of real data after a loss. The suites, the tiers and what is still
missing: [tests/README.md](tests/README.md).

## Tools outside MainBus

MainBus needs no other tool to install, run or test it. A tool that works
against MainBus environments from outside (load tests, simulated users)
is a client of two things, a stable interface:

- `mainbus locate <env> --json` (or `--field <f>`, `--sh`): where an
  environment is and what it is, one field per fact (its `stage`, its
  `domain`, its `kubeconfig`, its `lock`). Fields may be added; none is
  renamed or removed without a release note. `mainbus locate --help`
  lists the forms.
- The run lock, `${MAINBUS_LOCK_DIR:-/tmp}/mainbus-<env>.lock` (the field
  `lock`), held with flock(2) while a verb changes the environment. A tool
  that acts on an environment checks it first and waits while it is held.

Such a tool acts on stage lab and pre only, never on prod.

## Contributing

Run `mainbus lint` and `mainbus test` before you propose a change, and
follow the commit rules in [CONTRIBUTING.md](CONTRIBUTING.md).

## 🤖 AI attribution

[AIA Primarily AI, New content, Human-initiated, Reviewed, Claude Opus 5.5/5.6, Claude Sonnet 5.5, Claude Fable 5.2, Gemini 4 Neon v1.0](https://aiattribution.github.io/)

MainBus is written with AI: the code, the tests, the CI pipelines, the
documentation and the issues. Human authors decide what is built, and
review and approve every change.

## Where to read next

The documentation: [docs.hardstaq.com/mainbus](https://docs.hardstaq.com/mainbus/).

- [Architecture](https://docs.hardstaq.com/mainbus/architecture.html): the layers and how the pieces fit.
- [Components](https://docs.hardstaq.com/mainbus/components.html): every component and its open source base.
- [Node maintenance](https://docs.hardstaq.com/mainbus/maintenance.html): OS and RKE2 updates, one node at a time.
- [Backups and restore](https://docs.hardstaq.com/mainbus/backups.html): what is backed up and how to restore it.
- [Alerts](https://docs.hardstaq.com/mainbus/alerts.html): the alerts and what to do about each.
- [Customer manual](https://docs.hardstaq.com/mainbus/customer-manual.html): for the customer's developers and administrators.
- [Releasing](https://docs.hardstaq.com/mainbus/releasing.html): cutting a release.
- [Naming](https://docs.hardstaq.com/mainbus/naming.html): the names in use.
