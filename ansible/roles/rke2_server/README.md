# `rke2_server`

RKE2 server on Leap Micro: its configuration and drop-ins (kubelet
reservations and shutdown, registry, pod network, kube-vip), the install
with the pinned upstream installer into a new snapshot and the reboot into
it, then the start, the checks of what the running server uses, and one
restart when any of it changed. The first server initialises the cluster
and is refused beside a running one; the others join it one at a time.
Its install and its repository rule are shared with `mainbus maintain`.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/30-rke2.yml` (`mainbus up`, `serial: 1`, `any_errors_fatal`), `rebuild.yml` (the rebuilt node, joining through the peer `rke2_server_first`) | the whole server |
| `tasks_from: repository` | `node_maintenance` (`main.yml`), on the running system before any new snapshot | keeps the installer's zypper repository disabled |
| `tasks_from: install` | `node_maintenance` (`main.yml`), when the RKE2 version differs | installs or upgrades RKE2 into a new snapshot; the caller reboots |

## Inputs

[defaults/main.yml](defaults/main.yml): the pod eviction seconds, the
graceful shutdown table and the other kubelet and containerd settings,
each with its reason. The release file: `release.kubernetes.rke2.version`,
`installer_url`, `installer_sha256`. Group variables: `mainbus_rke2_token`,
`mainbus_node_ip`, the cluster networks and the kubelet section of
`environment.yml`. `rke2_server_first` ([vars/main.yml](vars/main.yml)) is
the first server unless the caller passes another.

## Facts it leaves

- `rke2_server_repo` (`repository.yml`), `rke2_server_rpm` and the
  readings of the running server (`main.yml`).
- Through `cluster_access`'s `first_start.yml`: `cluster_access_dropin_result`.

## Second run

`main.yml` is safe: "Install RKE2" runs only when `rpm -q rke2-server`
fails, and "Restart RKE2 to apply its configuration" only when a file it
reads changed or the running server does not have a setting. `repository.yml`
is safe (`ansible.builtin.replace`). `install.yml` is not idempotent: "Run
the installer (RPM method, into a new snapshot)" has `changed_when: true`
and builds a snapshot on every call, so only run it while no other
snapshot is pending, as its header says.

## Check mode

Not supported: the installer and the `transactional-update` calls are
`ansible.builtin.command` tasks without `check_mode: false`, and
`check_no_self_update` fails under `--check` (see `node_base`).
`bin/mainbus` passes no `--check`.

## Rollback

RKE2 upgrades are rolled back by hand: [Rolling back a node](https://docs.hardstaq.com/mainbus/maintenance.html#rolling-back-a-node). A first install has nothing to roll back to.

## Upstream

Uses the official RKE2 installer (pinned) and the kube-vip image. Considered:
`lablabs.rke2` (MIT; tested on Rocky Linux and Ubuntu) and Rancher
Government's `rancherfederal/rke2-ansible` (Rocky and Ubuntu). Neither
installs into a transactional-update snapshot, picks the RPM repository
whose SELinux policy Leap Micro can load, guards a first server against
starting a second cluster, or checks the kubelet's reservations against the
node's size, so the role is kept as it is.

## Tests and docs

- Suite `rke2_server` (`tests/rke2_server/judgements.yml`: the
  first-server guard; the kubelet section against a node's size); also
  `stage`.
- Maintenance page: [RKE2 stays where the release file puts it](https://docs.hardstaq.com/mainbus/maintenance.html#rke2-stays-where-the-release-file-puts-it)
  and [How an RKE2 upgrade flows](https://docs.hardstaq.com/mainbus/maintenance.html#how-an-rke2-upgrade-flows);
  local environment page: [Graceful node shutdown](https://docs.hardstaq.com/mainbus/local-environment.html#graceful-node-shutdown).
