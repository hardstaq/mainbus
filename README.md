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

## Install MainBus

MainBus is run from a Linux machine on x86_64. A first installation is one
environment: a private Git repository that describes it, a machine to run
`mainbus` from, and the place it runs in. `mainbus up` does the rest and
converges it afterwards.

| Where | Guide |
|---|---|
| Three VMs on your own machine, about 40 GiB of memory | [The local environment](https://docs.hardstaq.com/mainbus/local-environment.html#first-time) |
| Hetzner Cloud | [Hetzner Cloud](https://docs.hardstaq.com/mainbus/hcloud.html#the-first-mainbus-up) |
| AWS, in a non-production account first: its checks run against a local emulator | [AWS](https://docs.hardstaq.com/mainbus/aws.html#the-first-mainbus-up) |
| A customer's own cloud account, step by step | [Onboarding a customer environment](https://docs.hardstaq.com/mainbus/onboarding.html) |

What the machine needs, per distribution, is in
[A new workstation](https://docs.hardstaq.com/mainbus/new-workstation.html#what-to-install). The code
holds no environment: copy [examples/](examples/README.md) to
[create an environment repository](https://docs.hardstaq.com/mainbus/environments.html#creating-an-environment-repository).

## What you need

To work on the code and run its checks: git, ssh, openssl, curl, tar, xz,
unzip, flock, a C compiler and
[uv](https://docs.astral.sh/uv/getting-started/installation/). Everything
else is pinned in `releases/`, checked by sha256 and installed under
`~/.cache/mainbus`, never system wide.

## The code and the offline checks

```sh
git clone https://github.com/hardstaq/mainbus.git && cd mainbus
bin/mainbus deps --extras hcloud   # the pinned tools and Rust, the CLI (no libvirt headers needed)
bin/mainbus lint                   # yamllint, ansible-lint, cargo fmt, clippy, licences
bin/mainbus test                   # every offline suite (mainbus test-list lists them)
bin/mainbus cli-install            # optional: mainbus in ~/.local/bin
```

`mainbus` in `~/.local/bin` is not rebuilt when the checkout moves: run
`bin/mainbus cli-install` again after a pull or a new release.

The first run downloads the tools (the Rust toolchain alone is 210 MiB).
After that both checks need no network, no lab and no account. CI runs the
same two on every push and pull request. What they prove, and what only an
installation can, is in [tests/README.md](tests/README.md).

## The CLI

Every command that changes an environment names it with `-e <env>`: there is
no default. Before a destructive one the CLI asks for the environment's name
and a random code.

```sh
mainbus --help             # every command
mainbus up --help          # one command's flags
mainbus -n up -e local     # print what would run, run nothing
mainbus up -e local        # create or converge the environment
mainbus smoke -e local     # read-only check of a running environment
```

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
| `rust/` | MainBus's own programs: the MainBus UI, the VPN leavers job and the CI runners' spawner |
| `scripts/` | Workstation preparation, the environment resolver, secrets, smoke and release helpers |
| `tests/` | The offline suites of `mainbus test`, one per directory, listed in `tests/suites.toml` |

At the top level, `Dockerfile` builds MainBus's own image, `CHANGELOG.md`
lists the changes per release and `CONTRIBUTING.md` has the rules for a
commit.

An id such as ADR-0038 in a comment or a message names a design record of the
project. The records are not published; what an operator needs from them is in
the documentation.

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
