# `node_maintenance`

`mainbus maintain`: rolling maintenance of one RKE2 server at a time,
since both RKE2 and Leap Micro are upgraded node by node. Checks the cluster first, moves the VPN address and the
single and Longhorn replicas off the node, drains it, upgrades RKE2 and
the OS into one new snapshot, reboots into it only when there is one, and
waits until the node, etcd and Longhorn are healthy again. Its readings of
the cluster and its snapshot check are shared.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks/main.yml` | `ansible/playbooks/50-maintain.yml` (`mainbus maintain`), `serial: 1`, `any_errors_fatal: true` | the maintenance of one server |
| `tasks_from: cluster_state` | `cluster_access` (`health.yml`, `public: true`), `release_drill` (`health.yml`) | reads nodes, etcd and Longhorn volumes from a peer server, changes nothing |
| `tasks_from: check_no_pending_snapshot` | `cluster_access` (`main.yml`, with its own `node_maintenance_snapshot_fail_msg`) | stops on a snapshot nobody has booted yet |

The judgements on those readings, [vars/main.yml](vars/main.yml), are also
loaded as `vars_files` by `ansible/playbooks/start.yml` and `drill.yml` for
`env_power`'s health wait.

## Inputs

[defaults/main.yml](defaults/main.yml): the update method, the timeouts,
`node_maintenance_storage_replicas` (from `environment.yml`). Group
variables: `mainbus_rke2_kubectl_vip`, `release.kubernetes.rke2.version`,
the groups `rke2_servers` (the peer is the first other server, vars/main.yml).
Callers of `check_no_pending_snapshot` pass `node_maintenance_snapshot_fail_msg`.

## Facts it leaves

- From `cluster_state.yml`: `node_maintenance_nodes_cmd`,
  `node_maintenance_etcd_cmd`, `node_maintenance_longhorn_crd`,
  `node_maintenance_volumes_cmd`, judged by `node_maintenance_node_problems`
  and `node_maintenance_etcd_problems` (vars/main.yml).
- `node_maintenance_snapshot_cmd` (`check_no_pending_snapshot.yml`).
- `node_maintenance_reboot`, `node_maintenance_expected_snapshot`
  (`main.yml`).

## Second run

Safe but not quiet: every run drains each server ("Drain", `changed_when:
true`) and runs the OS update; it reboots only when "Update the OS into a
new snapshot" or the RKE2 install left a new snapshot ("Decide whether to
reboot"), and installs RKE2 only when the version differs
(`node_maintenance_rke2_upgrade`). A node already up to date is drained,
checked and uncordoned without a reboot. A run that stopped leaves the
node cordoned; running again starts from the beginning
([When a run stopped](https://docs.hardstaq.com/mainbus/maintenance.html#when-a-run-stopped)).

## Check mode

Not supported: the readings are `ansible.builtin.script` and `command`
tasks without `check_mode: false`; a script is skipped under `--check`
with no output, so the judgements fail. `bin/mainbus` passes no `--check`.

## Rollback

By hand, not automated: the previous Leap Micro snapshot, and for an RKE2
minor version also the etcd snapshot `mainbus-pre-<version>` that
`main.yml` takes before the first server moves: [Rolling back a node](https://docs.hardstaq.com/mainbus/maintenance.html#rolling-back-a-node).

## Upstream

Uses `ansible.builtin`, `transactional-update` and `kubectl` on a peer.
Considered: `lablabs.rke2` (rolling restart), Rancher's
system-upgrade-controller, kured and `kubernetes.core.k8s_drain`. Kept: it puts
RKE2 and the OS into one snapshot, moves Longhorn and the VPN, never lets a
node reboot itself, and adds no component to the cluster.

## Tests and docs

- Suite `maintain` (`tests/maintain/judgements.yml`: the judgements, and
  on hcloud keepalived stopped before the drain); its vars also in
  `release_drill` and `env_power`.
- [The maintenance page](https://docs.hardstaq.com/mainbus/maintenance.html).
