# `cluster_access`

Cluster access through authentik: on each RKE2 server, the API server's
authentication configuration (one JWT authenticator per authentik client)
and the RKE2 drop-in that makes the API server read it, so the cluster UI
and kubectl send the user's own token and Kubernetes RBAC decides. The API
server reloads a changed file without a restart; the run waits until it
has applied it. Two parts are shared with `rke2_server`.

## Callers and entry points

| Entry point | Caller | What it does |
|---|---|---|
| `tasks_from: ca` | `ansible/playbooks/45-cluster-access.yml` (`mainbus up`) on the first server, `rebuild.yml` on the rebuilt node | reads the platform CA `mainbus-ca` from the cluster |
| `tasks/main.yml` | the same playbooks (`45-cluster-access.yml` with `serial: 1`, `any_errors_fatal`) | writes the configuration and the drop-in, waits until applied |
| `tasks_from: first_start` | `rke2_server` (`main.yml`, before RKE2's first start) | an empty configuration if there is none, the SELinux label, the drop-in |
| `tasks_from: health` | `rke2_server` (`restart.yml`, before and after a restart) | API through the VIP, every node Ready, etcd healthy |

## Inputs

[defaults/main.yml](defaults/main.yml): `cluster_access_oidc_clients`
(the authentik clients the API server trusts) and the waits. Group
variables: `mainbus_rke2_kubectl`, `mainbus_rke2_kubectl_vip`,
`mainbus_registry_ca_file`. `rebuild.yml` passes `cluster_access_first`,
the server `ca.yml` ran on. `health.yml` reads through `node_maintenance`'s
`cluster_state.yml` (`public: true`), so it needs that role's peer server.

## Facts it leaves

- `cluster_access_ca` (`ca.yml`): the platform CA in PEM, unset when it
  did not appear in time. Every server reads it from the first one
  (`cluster_access_ca_pem` in [vars/main.yml](vars/main.yml)); without it
  `main.yml` ends the host with a message.
- `cluster_access_dropin_result` (`dropin.yml`): changed when the drop-in
  was written.
- `node_maintenance_*` readings and judgements, from `health.yml`.

## Second run

Safe. "Write the authentication configuration" and "Write the RKE2
drop-in for the API server" are templates; the first-start file has
`force: false`. `selinux.yml` relabels only when a type is wrong. The API
server pod is recreated only when it does not see the platform names
(`stale`), and RKE2 restarted only when the drop-in changed or the API
server runs without `--authentication-config`.

## Check mode

Not supported: `main.yml` first runs `node_maintenance`'s
`check_no_pending_snapshot`, whose script task is skipped under `--check`,
so its judgement has no reading. `bin/mainbus` passes no `--check`.

## Rollback

A server that trusted authentik before keeps its previous configuration
when the new one is not applied in time (`applied.yml`, a warning). There
is no other rollback; the next `mainbus up` writes the file again.

## Upstream

Uses only `ansible.builtin` modules. No upstream role or collection was found
that writes the API server's structured AuthenticationConfiguration for
RKE2, so the role is kept as it is.

## Tests and docs

- Suite `cluster_access` (`tests/cluster_access/`: the authentication
  configuration on stubs).
- [platform/cluster-access/README.md](../../../platform/cluster-access/README.md).
