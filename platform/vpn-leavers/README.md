# vpn-leavers: VPN access ends when authentik access does

wg-portal does not sync users from authentik (ADR-0026), so a person removed from
authentik keeps a working WireGuard key until someone disables it. This job
closes that gap: every hour it reads authentik's VPN groups and disables, in
wg-portal, every peer whose user is no longer in any of them. MainBus's own
code, in Rust (ADR-0033). It is installed in dry run: until the flag is removed
("First run: dry run", below) it only logs what it would change, and leavers'
peers have to be disabled by hand.

| | |
|---|---|
| Code | `rust/src/bin/vpn-leavers.rs` (the program), `rust/src/leavers.rs` (authentik and wg-portal clients, the rules), sharing `rust/src/client.rs` with the UI; the crates of ADR-0033 only |
| Image | `git.<domain>/mainbus-operator/mainbus:<version>@<digest>`, shared with the MainBus UI, in the installation's own Forgejo registry, pushed by `mainbus up` ([platform/mainbus-ui](../mainbus-ui/README.md), "Image") |
| Deployed as | a CronJob (`17 * * * *`) and a NetworkPolicy, namespace `mainbus-vpn` |
| Flux Kustomizations | `namespaces`, `vpn-leavers-secrets`, `wg-portal`, `authentik`, `forgejo-customer-objects` (the registry account), then `vpn-leavers`; a run before `mainbus up` pushed the image fails to pull and the next hour's run tries again |

## The rules

A peer is the job's business only if its linked user (wg-portal's
`UserIdentifier`, the person's e-mail address: `user_identifier: email` in
`platform/wg-portal/config.yaml`) is set and is not wg-portal's local admin.
For each of those:

| The linked user in authentik | The peer | The job |
|---|---|---|
| an active direct member of `mainbus-vpn-users`, `mainbus-admins` or `customer-admins` | enabled, no expiry | sets the expiry 90 days ahead (`-expiry-days`) |
| same | enabled, with an expiry | nothing |
| not a member, or deactivated, or unknown to authentik | enabled | **disables it**, with the reason "Not an active member of ... in authentik; disabled by vpn-leavers on YYYY-MM-DD" |
| any | already disabled | nothing; its reason stays |

- **Never deletes** a peer or a user: a disabled peer stays for audit and an
  admin can enable it again. `mainbus test` checks the code has no delete.
- **The operator's peer** (`mainbus-operator`, owned by wg-portal's admin
  `mainbus-admin`) and peers with no linked user are never touched, and get
  no expiry: the operator's access must not lapse unnoticed
  (platform/wg-portal/README.md, "Peer expiry").
- **Re-joiners are not re-enabled:** someone added back to a group gets
  their peers back from an admin, who sees why they were disabled.
- **An empty answer changes nothing:** if authentik reports no active member in
  any of the groups, the run stops before touching wg-portal. When the
  groups exist but are empty (a new installation, before the operator's
  account has been made by hand, ADR-0024) it logs a warning and succeeds, so
  the Job does not fail every hour; when none of the groups is found (a
  token that cannot see groups, a wrong authentik) it exits 1. So does any
  error reading authentik. A group that does not exist counts as empty
  (`customer-admins` belongs to the customer layer, ADR-0024).
- **Matching** is on the e-mail address, case-insensitive. Membership is
  direct: authentik's API filter `groups_by_pk` does not follow group
  hierarchies, and none of the three groups has children.
- **One failed update** (wg-portal refusing a peer) does not stop the
  others; the run then exits 1 and the Job shows failed.

wg-portal's `PUT /peer/by-id/{id}` replaces the whole record, so the job
sends back every field exactly as it read it and changes only `Disabled`,
`DisabledReason` and `ExpiresAt`. wg-portal v2.4.0 declares the peer's
private key as required in that body (`binding:"required"`), and a peer
created with a public key only (a key the user generated) has none. The job
sends back whatever `GET` returned, so it sends an empty key for such a peer,
which v2.4.0 accepts. What v2.4.0 refuses is a peer whose stored private key
does not belong to its public key: the peer is reported as failed, the run
exits 1 and the tunnel stays up. Disabling that peer by hand is refused the
same way: repair or delete it (platform/wg-portal/README.md, "Peers whose keys
do not match").

## First run: dry run

The CronJob starts with `-dry-run`: it logs every peer it would disable or
give an expiry, and writes nothing. Once a run's log has been read on the
installation, remove the flag in `cronjob.yaml`.

```sh
kubectl -n mainbus-vpn create job --from=cronjob/vpn-leavers vpn-leavers-now
kubectl -n mainbus-vpn logs job/vpn-leavers-now     # JSON lines: "disable", "set expiry", "done"
kubectl -n mainbus-vpn delete job vpn-leavers-now
```

## Re-run after a drill

The CronJob is annotated `mainbus.hardstaq.com/rerun-safe: "true"`: a run
changes nothing a run in the same hour has not already changed, so a
drill, and `mainbus test-full` in its recovery check and before its last
smoke, run it once more when its latest run failed during their window (`scripts/rerun-cronjobs.sh`,
https://docs.hardstaq.com/mainbus/drills.html). That re-run is then the latest run `mainbus smoke` judges.
Should the job ever stop being idempotent, set the annotation to `"false"`.

## Failures

A run reads authentik, then wg-portal, and exits 1 on any error reading
authentik or on a refused update (above, "The rules"). The CronJob retries
a failed pod five times (`backoffLimit: 5`, Kubernetes' backoff 10, 20, 40,
80 and 160 s: about five minutes), all within `activeDeadlineSeconds` 600,
which is safe because a run is idempotent ("Re-run after a drill", above).
So an authentik that is not up yet (a 503 during a restart or after
`mainbus start`) does not leave a failed Job behind, which
`failedJobsHistoryLimit: 3` would keep and `KubeJobFailed` would report.

Finished Jobs are deleted an hour after they end
(`ttlSecondsAfterFinished: 3600`), just after the next scheduled run, so a
failure the next run cured clears the alert within the hour. A failure
that repeats keeps a failed Job, and the alert, up. The logs of a deleted
Job stay in Loki (`{namespace="mainbus-vpn"}`). `mainbus smoke` judges only
the latest run of each CronJob and passes when there is none
(`scripts/smoke.sh`). The Jobs are the CronJob's, not Flux's, so Flux does
not re-create a collected one (unlike the standalone Jobs of authentik and
Forgejo, which set no TTL for that reason).

## How it reaches the APIs

Both as `https://<host>` through traefik-vpn, with TLS verified against
mainbus-ca (wg-portal's own certificate's `ca.crt`): `https://auth.<domain>`
and `https://vpn.<domain>`. Never wg-portal's plain-HTTP Service across the
cluster network. Traefik's vpn entrypoint admits the namespace `mainbus-vpn`;
the job's NetworkPolicy admits no ingress and egress only to CoreDNS and
Traefik.

| API | Calls | As |
|---|---|---|
| authentik 2026.8.4 (`/api/v3`) | `GET /core/groups/?name=`, `GET /core/users/?groups_by_pk=&page=` | bearer token `mainbus-vpn-leavers` of the service account of the same name (read only, below) |
| wg-portal (v2.4.0, `/api/v1`) | `GET /interface/all`, `GET /peer/by-interface/{id}`, `PUT /peer/by-id/{id}` | HTTP basic, `mainbus-admin` and its API token (as `mainbus up`'s operator peer does) |

## Secrets

Read as files, once; never in the environment or the arguments.

| Secret (namespace) | Keys | Source |
|---|---|---|
| `vpn-leavers-authentik` (`mainbus-vpn`) | `token` | generated, the same value as `authentik-vpn-leavers` (`mainbus-authentik`), which authentik's worker gives the token |
| `wg-portal-admin` (`mainbus-vpn`) | `username`, `api-token` (not `password`) | wg-portal's existing local admin |

### authentik's token

`platform/authentik/blueprints/vpn-leavers.yaml` declares the job's own
identity in authentik, a service account (ADR-0024, "Service accounts for
MainBus's own jobs"):

| Object | What |
|---|---|
| Role `mainbus-vpn-leavers` | `authentik_core.view_user` and `authentik_core.view_group`, nothing else |
| User `mainbus-vpn-leavers` | type `service_account` (no usable password, no user interface), path `goauthentik.io/service-accounts`, the role above held directly, groups pinned empty |
| API token `mainbus-vpn-leavers` | owned by that user, the generated key (`MAINBUS_VPN_LEAVERS_TOKEN` on the worker), intent `api`, non-expiring |

Why that is enough, in authentik 2026.8.4: a global permission counts when
any role of the user holds it, directly or through its groups
(`packages/ak-guardian/guardian/core.py`, `ObjectPermissionChecker`), and
the list endpoints return every object to a user with the model's view
permission, without object permissions (`authentik/rbac/filters.py`,
`ObjectFilter.filter_queryset`). `groups_by_pk` and `name` are plain
filters on that list (`authentik/core/api/users.py`, `UsersFilter`;
`authentik/core/api/groups.py`, `GroupFilter`).

authentik re-applies the blueprint within the hour, which reverts a group
added to the account by hand (a customer admin can add any user it sees to
its own groups), the role taken away, or the type or path changed. A
permission added to the role by hand stays (a role entry only adds,
[platform/authentik](../authentik/README.md)); only authentik's admins can do
that. Deactivating the account is not reverted: it is the way to stop the
token at once.

On an installation where the token still belongs to akadmin, the blueprint
moves it: authentik refuses to change a token's owner, so the blueprint deletes
the old token, only while it is akadmin's, and creates it again with the same
identifier and key; the Secrets do not change.

## Footprint

A run lasts seconds: per group one authentik call plus one per 100 members, then
one wg-portal call plus one per interface and one per changed peer. Requests 10m CPU and
16 MiB, memory limit 64 MiB; the binary is about 2.4 MB. These are the code
defaults, overridable as
`sizing.vpn-leavers.vpn-leavers` ([platform/sizing.md](../sizing.md)).

## Tests

The tests in `rust/src/leavers.rs` (`mainbus test`, cargo test), against fake authentik and wg-portal servers
(TLS, the same routes and authentication): leavers and deactivated users
disabled with a reason; members, the operator's peer and peers without a
user left alone; every other field sent back; dry run writes nothing;
expiry only on members' peers without one, never on the operator's;
paginated members; empty groups (success), no group found, an authentik error
or a refused token change nothing; one failed update does not stop the others.

## Dashboard

[wg-portal.json](../monitoring-metrics/dashboards/wg-portal.json) in Grafana's folder MainBus. The VPN's dashboard shows this job: time since its last success (`kube_cronjob_status_last_successful_time`, orange after two hours, red after six) and failed runs in the range (`kube_job_status_failed`), with its logs among the namespace's.

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
