# Changelog

What each MainBus release adds, changes and fixes, newest first. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions
are [SemVer](https://semver.org/), and every tag, pre-releases included,
has its own entry here. Component versions are in each release's bill of
materials, `releases/vX.Y.Z.yaml`.

## [v0.2.1] - 2026-12-30

### Added

- `mainbus --version` says which release a checkout is. Off a release tag it
  adds the commit and whether files were changed.
- `SECURITY.md`: which versions receive security fixes, how to report a
  vulnerability in private and when to expect an answer.
- `mainbus pins` copies the versions and digests of the release file to every
  manifest and build file that repeats them, so moving a component is an edit
  of one file and one command. `--check` only names the places that differ.

### Changed

- A shorter README: what MainBus is, how to check the code and where each
  guide is. The installation steps are in the documentation.
- `mainbus <command> --help` shows each flag alone, without the make variable
  it replaced.
- Forgejo 15.0.15 (chart 17.3.5), from 15.0.12.
- Vaultwarden 1.38.0 with web vault 2026.11.5, from 1.37.5. While authentik
  cannot be reached, people stay signed in to their vault apps instead of
  being signed out.
- wg-portal v2.4.0, from v2.3.1. An administrator whose admin flag is taken
  away in wg-portal loses it at once, also in an open session, and a deleted
  peer's metrics disappear.
- authentik 2026.11.1 (chart 2026.11.1), from 2026.11.0.
- CloudNativePG 1.30.3, from 1.30.2. A failover no longer starts when every
  database pod is deleted at once, and database certificates are renewed when
  their CA is replaced.
- Prometheus 3.17.0 (was 3.16.0), Prometheus Operator 0.96.0 (was 0.95.2) and
  kube-state-metrics 2.21.0 (was 2.20.0), with kube-prometheus-stack 96.9.5
  (was 94.4.2); Alertmanager stays 0.35.1, now in the distroless image.
- Alloy 1.22.1 (was 1.22.0), which releases its file reader's buffer after a
  long log line; Loki stays 3.7.11 (chart 21.6.7).
- RKE2 v1.36.8+rke2r1 (was v1.36.7+rke2r1), with Kubernetes 1.36.8, containerd
  v2.3.8, runc v1.6.0, Traefik v3.8.1 and new builds of CoreDNS and Canal at
  the same versions.
- Longhorn 1.13.1 (was 1.12.2), with a new Deployment,
  `longhorn-global-manager`, of two replicas (requests 10m CPU and 96 MiB each,
  `sizing.longhorn.longhorn-global-manager`).
- Headlamp 0.47.0 (was 0.46.0), whose node drain evicts pods, so it respects
  PodDisruptionBudgets, and which shows a welcome dialog on a person's first
  visit.
- CDI 1.67.0 (was 1.66.1), whose containers all run on a read-only root file
  system.
- Flux v2.10.2 (was v2.10.1) with Flux Operator v0.65.0 (was v0.64.0), and
  kube-vip v1.3.3 (was v1.3.2).
- curl 8.24.0 (was 8.23.0) in the daily Object Lock check.

### Removed

- **The `Makefile`.** MainBus began with make targets (`make up`, `make
  test`). They became the `mainbus` command line, which checks its flags,
  requires the environment's name and asks for confirmation before a
  destructive command. The `Makefile` stayed as a signpost: it ran nothing and
  named the `mainbus` command to use instead, for people used to `make` and
  for older environment repositories that forwarded to it. Those repositories
  no longer do, so it is gone. `mainbus --help` lists every command.
- **Settings read from the shell.** `DEPS_EXTRAS` and `AGE_KEY` were make
  variables, and the command line went on reading them from the environment.
  An `AGE_KEY` left in a shell could change which key opened the secrets
  without a word. Use `mainbus deps --extras`; the key is always the
  environment's own.
- **The check for a platform CA kept in the cluster.** Only installations
  older than v0.2.0, the first public release, had one. With it went an
  exception for a lost root CA key: `mainbus up` now stops whenever that key is
  missing and the environment has nodes, unless you run it once with
  `-e env_secrets_allow_new_ca=true` to make a new root
  ([Operator records](https://docs.hardstaq.com/mainbus/operator-records.html)).

### Fixed

- Installing MainBus on a workstation no longer needs galaxy.ansible.com,
  which is offline after a security incident, with no date for its return.
  `mainbus deps` and `mainbus tools` take the Ansible collections from their
  Git repositories, each at a fixed commit. The versions are the same as
  before, and the files match those the tests of this release ran with.
  v0.2.0 still needs Galaxy: a workstation without the collections cannot
  install it while Galaxy is offline.
- On Hetzner Cloud and AWS the VPN's failover survives an OS update. When an
  update brought a new SELinux policy, `mainbus maintain` left each updated
  node unable to take the VPN address, and stopped before the last one with
  "no other server reported holding the VPN". If that happened on v0.2.0,
  `mainbus up` of this release repairs the nodes; then run `mainbus maintain`
  again.
- For the same reason the Kubernetes API server no longer stops noticing
  changes of its sign-in configuration after an OS update.
- `mainbus smoke` reads the firing alerts with `amtool`, which Alertmanager's
  image has, and warns when it cannot read them, where it said that no alert
  was firing.
- `mainbus restore` restarts the CI spawner. Its Forgejo token was made in the
  database the restore replaces, so it kept failing with 401 and no CI job ran.
- `mainbus up` waits up to three minutes for Forgejo's registry and wg-portal's
  API when they restart during the same run, instead of failing at the first
  call without an answer.
- The VPN leavers job retries for about five minutes, instead of 30 seconds. A
  run that started before authentik, right after `mainbus start`, failed and
  kept `mainbus smoke` red until the next hour.

### Security

- Forgejo 15.0.15 closes a remote code execution open to any user who may
  create a repository, a leak of the secrets of `pull_request_target`
  workflows, and a way around file patterns in branch protection.
- Vaultwarden 1.38.0 fixes two security advisories of medium severity.
- BuildKit v0.35.2, from v0.35.1, for the CI jobs' image builds and MainBus's
  own, fixes nine advisories. With some of them a crafted build could crash the
  build daemon or write outside its state directory.
- Helm v4.3.3, from v4.3.2, among the workstation's tools, fixes seven
  advisories.
- cert-manager v1.21.4, from v1.21.3, is built with Go 1.27.5 and fixes
  CVE-2026-97054 and reported vulnerabilities of its dependencies.
- CloudNativePG 1.30.3 no longer writes password verifiers to the logs of a
  `monolith` database import that lists roles (GHSA-725c-v6f3-3fwv).
- PgBouncer 1.26.2, in front of authentik's database, from 1.26.1, fixes ten
  vulnerabilities, among them CVE-2026-145683, which let one client's SQL run
  as another user in transaction mode.
- rclone 1.76.1, the backup gateway, from 1.76.0, fixes vulnerabilities in
  `serve s3`, among them a copy that could read outside the buckets
  (GHSA-4676-56q3-3xcf).
- Grafana 13.3.4, from 13.3.2, fixes CVE-2026-142621, with which a signed-in
  Viewer could crash Grafana and possibly run code through SQL expressions,
  and CVE-2026-130389, with which a crafted Explore link ran script in the
  session of the person who opened it.
- The sidecars that load Grafana's dashboards and data sources no longer send
  Grafana's admin password with the download of a ConfigMap's `*.url` key. They
  read ConfigMaps of the monitoring namespace only, which customers cannot
  write, so the password need not be changed.
- nginx 1.31.11, from 1.31.10, the filter between Grafana and its data sources,
  with nginx's own security fixes, among them a use after free when it discards
  a request body (CVE-2026-137663).
- Longhorn's iSCSI port, 3260, no longer admits every pod of the platform's own
  namespaces: who reached it could read and write the blocks of the volumes
  attached on that node.
- Traefik v3.8.1 fixes four published advisories of high severity that affect
  v3.7.20 (GHSA-h422-c34x-hh7w, GHSA-m3gr-xf9r-m4pm, GHSA-mr26-95m4-7g93 and
  GHSA-wggr-xpvg-397w), all in features that MainBus does not switch on. It
  arrives with `mainbus maintain`, not with `mainbus up` ("After", below).

### Upgrade notes

From v0.2.0, in this order:

1. Do everything under "Before", from top to bottom.
2. Set `release: v0.2.1` and `code.ref: refs/tags/v0.2.1` in the environment's
   `environment.yml`, commit and push it, then run `mainbus up -e <env>`.
3. Follow "While it is applied", then "After".

"The Longhorn guide" is `platform/longhorn/README.md`, "Upgrading Longhorn".

#### Before

- On the workstation, move the code checkout to v0.2.1 and run
  `bin/mainbus deps` with the extras you installed (`--extras libvirt`, for
  example): it installs this release's Helm, kubectl and Python packages. Then
  run `bin/mainbus cli-install`, or the `mainbus` command in `~/.local/bin`
  stays v0.2.0's. Update the `kubectl cnpg` plugin to 1.30.3 if you use it.
- Longhorn 1.13.1 has no way back to 1.12. Do the checks of the Longhorn
  guide, "Before" and step 0 of "The upgrade, step by step", and stop there:
  its step 1 is the upgrade itself. `mainbus smoke -e <env>` must pass, every
  volume must be healthy, and every volume of the class `longhorn` needs a
  completed backup of the last day.
- Each node needs 12% of its allocatable CPU free, about 700m on a node of 6
  vCPU, for a second Longhorn instance-manager until the volumes attached
  before the upgrade detach. The Longhorn guide has a command that shows it.
  Free the CPU first: otherwise the volumes with a replica on that node stay
  on the old engine, which `mainbus smoke` reports but no alert does.
- If you added a StorageClass that names a Secret in
  `csi.storage.k8s.io/provisioner-secret-*`, recreate it without those two
  parameters, or new claims of it can fail.
- wg-portal no longer accepts a change to a VPN peer whose stored private key
  does not belong to its public key, which v2.3.1 allowed: such a peer cannot
  be disabled and does not expire, and its tunnel stays up. Run the check in
  `platform/wg-portal/README.md` ("Peers whose keys do not match") and repair
  the peers it names.
- Update people's Bitwarden apps to 2026.10.1 (desktop: 2026.10.2) or later:
  older ones cannot use a Vaultwarden account created after the upgrade. Apps
  from 2026.12.0 on need this release.
- Last, right before you move `release` and `code.ref`, run
  `mainbus backup -e <env>`, keep its output and write down the time it ended.
  They are the way back to v0.2.0, which is a new installation restored to
  that time
  ([Go back to the previous release](https://docs.hardstaq.com/mainbus/releasing.html#go-back-to-the-previous-release)).
  What is written after that time is lost. Never run v0.2.0's `mainbus up` on
  the upgraded cluster.

#### While it is applied

- Follow steps 2 and 3 of the Longhorn guide until every volume is on the new
  engine. Until then migrate no VM and drain no node: a migration during the
  engine upgrade can leave the VM's disk stuck between the two engines.
- wg-portal, Forgejo and Vaultwarden run one pod each and restart once: the
  VPN, Git and the password server are away for about a minute. Peers and
  their configuration files stay as they are.
- Every PostgreSQL cluster restarts instance by instance, the primary last,
  the customer's own clusters included. The platform's database switches over
  to a replica. A customer's cluster does so only with `primaryUpdateMethod:
  switchover`; by default its primary restarts in place and the database is
  away meanwhile, as is one with a single instance.
- The monitoring pods restart once: Prometheus, Alertmanager, Grafana,
  kube-state-metrics, the operator, Alloy on every node and the data source
  filter; Loki does not.

#### After

- Once every volume is on the new engine, follow step 4 of the Longhorn guide.
  It runs `mainbus smoke -e <env>`, which must end without a failed check, and
  a restore drill, and checks that a volume attaches on every node.
- Then announce a window and run `mainbus maintain -e <env>`: `mainbus up` does
  not upgrade an installed RKE2. Until this step the nodes keep Kubernetes
  1.36.7 and the Traefik, containerd and runc of the old RKE2, without the
  Traefik fixes listed under Security.
- `mainbus maintain` drains and reboots one node at a time, 30 to 50 minutes
  for three nodes, and the VPN, Git and the password server are away again for
  up to a minute each
  ([What users see during maintain](https://docs.hardstaq.com/mainbus/maintenance.html#what-users-see-during-maintain)).
  Run `mainbus smoke -e <env>` again when it ends.
- If a `monolith` import with a `roles` list ever ran on this installation,
  change the passwords of the roles of its source and of the imported ones:
  the log collector may have kept their verifiers.

#### What behaves differently

- Forgejo refuses an access token on `POST /api/v1/user/keys`: a script that
  adds SSH keys must sign in with user name and password.
- Vaultwarden refuses every sign-in without the header
  `Bitwarden-Client-Version` (`version_header_missing`). Bitwarden's apps send
  it; a script of your own, or another client, may not.
- Headlamp keeps what it needs to renew a session in its pod's memory. After
  the upgrade, and whenever its pods restart, people may have to sign in again
  within the hour.
- In Vaultwarden, an organisation can switch on the policy "Account recovery
  administration" only while its "Single organization" policy is on, and
  cannot switch the latter off before the former. Policies already saved stay.
- Vaultwarden's database is migrated at the first start and 1.37.5 is not
  supported on it afterwards: going back means restoring a backup from before
  the upgrade.
- A new customer `Cluster` that sets no image gets PostgreSQL 19, no longer
  18: set `imageName` to stay on 18. Existing clusters keep their version, but
  one that is deleted and applied again is a new one, so write the image it
  runs into its manifest. To restore the archive of a deleted database that
  ran 18 from the MainBus UI, take the preview's YAML, add an `imageName` of
  18 and apply it with kubectl.
- The Alertmanager container has no shell and no `wget` any more: scripts of
  your own that `kubectl exec` into it must use `amtool`.
- Dashboards and alerts of your own that read
  `kube_pod_init_container_resource_requests` or
  `kube_pod_init_container_resource_limits` by the label `node` need a join
  with `kube_pod_info`: kube-state-metrics 2.21 removed that label. It also
  removed `namespace` from the webhook and admission policy metrics, and `uid`
  from the ServiceAccount metrics other than `kube_serviceaccount_info`.
- A new warning, `PrometheusOperatorResourceError`, fires when the operator
  reports a Prometheus or an Alertmanager that is not healthy for over five
  minutes. Three alerts have a new condition: `KubeHpaMaxedOut` fires only when
  the autoscaler wants more than its maximum, `KubeHpaReplicasMismatch`
  compares the wanted replicas with the bounds, and
  `PrometheusRemoteStorageFailures` corrects its total.
- In Grafana, a log query without a line limit in an SQL expression, an alert
  rule or an API call returns up to 1000 lines, no longer 100.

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
