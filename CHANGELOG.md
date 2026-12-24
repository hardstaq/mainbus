# Changelog

What each MainBus release adds, changes and fixes, newest first. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions
are [SemVer](https://semver.org/), and every tag, pre-releases included,
has its own entry here. Component versions are in each release's bill of
materials, `releases/vX.Y.Z.yaml`.

## [v0.2.0] - 2026-12-24

The first public release: a complete platform for one company, installed and
operated from code. The documentation is at
[docs.hardstaq.com/mainbus](https://docs.hardstaq.com/mainbus/).

### Added

**Installing and operating**

- The `mainbus` command line, in Rust. `mainbus up` takes an environment
  from nothing to a running platform and converges it afterwards. Other
  commands check an installation (`smoke`), update its nodes one at a time
  (`maintain`), replace a node (`rebuild`), rehearse restores (`drill`) and
  remove an installation (`down`, `purge`). `mainbus --help` lists them all.
- Three providers: libvirt on a Linux workstation, Hetzner Cloud and AWS.
  The platform is the same on each; provisioning, load balancing, the VPN
  address and object storage differ. The release checks of this version ran
  on libvirt, and those for AWS against an emulator, so on Hetzner Cloud and
  AWS create a non-production installation in your account first. `mainbus
  rebuild`, `backup` and `restore` are not available on AWS.
- Environment repositories: a private Git repository describes each
  installation in one configuration file (`environment.yml`) and holds its
  secrets, encrypted with SOPS and age. `examples/` has a template per
  provider, and `mainbus check` validates a repository offline.
- A bill of materials per release (`releases/`), which pins the version of
  every component, images by digest and downloads by checksum.
- `mainbus locate` and the run lock, a stable interface for tools that work
  with an installation from outside (`README.md`, "Tools outside MainBus").

**The cluster**

- Kubernetes: RKE2 on openSUSE Leap Micro, an immutable operating system,
  with SELinux on and an nftables firewall on every node.
- Networking: Canal and Multus, kube-vip for the API address on libvirt,
  and Traefik with a public and a VPN entrypoint.
- GitOps: Flux, installed by the Flux Operator, applies every component
  from Git.
- Storage: Longhorn, with a class that is backed up every night and one
  that is not.
- Certificates: cert-manager and a private platform CA, whose root key
  stays outside the cluster.

**Platform services**

- Identity: authentik signs people in to every tool with one account, and
  its groups decide what each person may do.
- VPN: wg-portal (WireGuard), with a DNS resolver of its own (`vpn-dns`).
  Every platform tool is behind the VPN unless the environment makes it
  public; authentik never is. An hourly job (`vpn-leavers`) disables the
  VPN peers of people who left the VPN groups.
- Git hosting: Forgejo, with a container and package registry and a support
  repository for tickets.
- CI: Forgejo Actions runs jobs with `runs-on: mainbus` in organisations
  that add the account `mainbus-ci` to their Owners team. Each job has a
  pod of its own, deleted afterwards, with rootless BuildKit to build
  images and no Docker. Two jobs run at a time by default
  (`ci_runners.jobs`). Try your first workflow on a test repository before
  you move a release pipeline to it (`platform/ci-runners/README.md`).
- Platform database: CloudNativePG, a PostgreSQL cluster of three instances
  with automatic failover. Replication is asynchronous, so a failover can
  lose the last committed transactions.
- Backups: the platform database, the volumes and etcd go to an external
  S3 store through a gateway in the cluster that encrypts them first. The
  database can be restored to a point in time. The disks of virtual
  machines are not in the nightly backup.
- Monitoring: Prometheus, Alertmanager, Loki and Grafana, with Grafana
  Alloy as the only collector, MainBus's own alert rules and a set of
  dashboards. Alerts go to a webhook or a Discord channel.
- Password manager: Vaultwarden, with sign-in through authentik.
- Cluster access: `mainbus kubeconfig` signs a person in from any browser
  and writes a kubeconfig with a 24-hour token. Headlamp is the web UI of
  the cluster.
- Mail Relay: Postfix sends the platform's mail through the mail provider
  you configure. It has no mailboxes and receives no mail.
- MainBus UI: the first page a person opens, in Rust and without
  JavaScript. It links every tool, creates customer namespaces and shows
  and restores the backups a person has access to.
- Virtual machines, optional: KubeVirt and CDI on the same cluster. They
  need hardware virtualisation on the nodes and are available on libvirt
  only, not on Hetzner Cloud or AWS. Run a VM with your own image on a non-production
  environment before you rely on the component. `mainbus up` removes
  KubeVirt and CDI again when the environment no longer selects them, and
  refuses while a virtual machine or its data exists
  (`platform/vms/README.md`, "Turning the VM component on and off").

**For the teams that use it**

- Customer namespaces, self service through Git: a namespace is created in
  the MainBus UI with a quota and access per group. Kubernetes' own
  admission policies enforce the rules, and a network boundary keeps its
  pods away from the platform.
- Data in those namespaces: nightly volume backups, volume snapshots to the
  backup store, and PostgreSQL databases with continuous archiving.
- Dashboards as ConfigMaps in the team's own namespaces.

**Licence and contributions**

- MainBus is free software under the GNU Affero General Public License
  version 3 (`LICENSE`, `NOTICE`). Contributions need the Hardstaq
  Contributor License Agreement, signed once (`CONTRIBUTING.md`).
- `mainbus lint` checks that the licence of every Rust and Python
  dependency is compatible with AGPL-3.0, and `mainbus test` runs the test
  suites offline. Both need no installation and no cloud account.
