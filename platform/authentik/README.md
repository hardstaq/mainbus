# authentik: identity

The identity provider for every human login in MainBus: authentik alone,
server and worker, on the platform database (ADR-0008).

| | |
|---|---|
| authentik | 2026.11.1 (below, "2026.11"); image `ghcr.io/goauthentik/server:2026.11.1`, pinned by digest (server and worker run the same image) |
| Chart | `authentik` 2026.11.1 from `https://charts.goauthentik.io` (the official goauthentik/helm chart) |
| Web | `https://auth.<domain>`, Ingress class `traefik`, certificate from `mainbus-ca` |
| Database | `authentik` on the platform database, role `authentik`, TLS (`sslmode=require`), through its connection pool `platform-pooler-authentik.mainbus-db.svc:5432` (PgBouncer, transaction mode) and direct to `platform-rw.mainbus-db.svc:5432` for session state (below, "Database connections") |
| Start | waits until the database accepts connections: init container `wait-for-database` in server and worker ([platform/db/README.md](../db/README.md#start-order), "Start order") |
| Redis | none: authentik dropped it in 2025.10, the chart has no Redis dependency |
| Storage | none: everything is in the database; no PVC |
| Metrics | port 9300 on server and worker, ServiceMonitors `authentik-server` and `authentik-worker` (plain manifests in `monitoring/`); dashboards **authentik** (upstream) and **authentik under load** (below, "Under load: what to read") |
| Flux Kustomizations | `namespaces`, `authentik-secrets`, `db-secrets`, `db`, `mainbus-ca`, then `authentik` (this directory), then `authentik-support` (`support/`, the support links on the login page) and `authentik-monitoring` (`monitoring/`, after `monitoring-metrics` too) |

Versions come from [the release file](../../releases)
(`identity.authentik`); `mainbus test` fails if the chart version or the image
digest drift from it.

## 2026.11

Upstream's SECURITY.md supports 2026.8.x and 2026.11.x; MainBus runs
**2026.11.1**, which only fixes 2026.11.0: no database migration, no changed
blueprint. **The database migration from 2026.8 is one way**: 2026.11 drops
the tenant tables and moves passwords to password devices, and 2026.8 cannot
run on the result, so back up before the upgrade. What 2026.11's changes mean
for MainBus:

| 2026.11 | In MainBus |
|---|---|
| **No multi-tenancy and no module `authentik.tenants`**; the settings are in `authentik.admin.models.SystemSettings`, copied from the tenant by the migration `authentik/admin/migrations/0001_initial.py` | The Vaultwarden email scope reads `authentik.admin.utils.get_system_settings().default_user_change_email`, as authentik's own user settings flow does, and the tenant's only on an `ImportError` (2026.8 has no `authentik.admin.utils`), so the same mapping is right on both sides of the upgrade. Both imports sit inside its `try`: a failed import fails closed (address sent, `email_verified` false) instead of losing the whole claim, without which Vaultwarden refuses every single sign-on sign-in, returning accounts included (`src/sso.rs`, `exchange_code`) |
| | `support/tenant_settings.py` calls the API only, `/api/v3/admin/settings/`, which keeps its path, its fields and its two permissions (`authentik/admin/api/settings.py`). The names keep "tenant" |
| **The Base URL is required**: an automated install without `AUTHENTIK_WEB__BASE_URL` fails, an instance whose setting is empty does not start, and the API refuses an empty value | `authentik.web.base_url` in the HelmRelease (`AUTHENTIK_WEB__BASE_URL`) and the Job's `BASE_URL` set it: the variable seeds an empty setting at every start, before the check ("Base URL" below) |
| **The role `authentik Read-only` has `access_admin_interface`** | Whoever holds that role opens the admin interface and reads every event, the mails with their recovery links among them. A person who is not the operator and holds it is a FAIL of `scripts/authentik_customer_rights.py` and fires `MainBusAuthentikInvariantChanged` (any role but `customer-admin` does). The operator's own read-only account is `mainbus-viewers`, which holds no authentik role |
| **A role entry gives exactly the `app_label.codename` it names** (`rbac/api/rbac.py`, `PermissionField`); up to 2026.8 it gave the codename in every app | The rights check's `GLOBAL_OK` is the blueprint's list exactly, and `GLOBAL_TOLERATED` holds Django's twin `auth.view_group`, which a role made by 2026.8 keeps. `revoke` removes a leftover `auth.add_group` |
| **`user.set_password()` and `set_unusable_password()` raise**; passwords live on password devices, migrated | No blueprint, script or test of MainBus sets a password; the service accounts are created without one |
| **No `tenant` label** on `authentik_outposts_connected`, `authentik_outposts_last_update`, `authentik_policies_cached`, `authentik_flows_cached` | The vendored dashboard sums without it; no alert reads them |
| **`GET /core/applications/` evaluates no policies** (`@accessible/` does) | No MainBus client calls it: the MainBus UI uses OIDC only, the VPN leavers job `GET /core/groups/?name=` and `GET /core/users/?groups_by_pk=`, the support Job the settings endpoint |
| **Property mappings must return a dict or `None`** | `claims.yaml` and the Vaultwarden email scope return a dict on every path |
| **Refresh token families**: a rotated refresh token used again more than 30 s later revokes every token of that sign-in (on by default) | authentik's defaults. Every provider renews its refresh token on every use (`refresh_token_threshold: seconds=0`, set for Vaultwarden, the default elsewhere). Refresh tokens go to the clients that ask for `offline_access` on a provider that offers it: Vaultwarden, kubelogin (`kubernetes.yaml`) and Headlamp; `mainbus kubeconfig`'s `kubernetes-device` offers none. Grafana and Forgejo list the `refresh_token` grant but neither asks for nor is offered `offline_access`, so authentik issues them none (`views/token.py`). A client that replays an old refresh token after 30 s is signed out of that client once: a Vaultwarden client, a stale copy of kubelogin's token cache (one copied to another machine, or restored), Headlamp. authentik's Events show it as "Revoked refresh token was used", by provider |
| **The image bundles the DB-IP Lite City and ASN databases** at the chart's default paths | Events and GeoIP policies get a location and an ASN from a lookup in the pod, with no network call. The data is CC BY 4.0 (https://docs.hardstaq.com/mainbus/licences.html). Each event stores, for its client IP, the country, the city, latitude and longitude, and the ASN with its organisation and network (`events/context_processors/geoip.py`, `asn.py`), kept as long as the event: `event_retention`, authentik's default of 365 days, which MainBus does not set. This is personal data: cover it in the installation's privacy records. To turn it off, point `authentik.events.context_processors.geoip` and `asn` at no file |
| **authentik turns PostgreSQL's JIT off for its own role** (`lifecycle/system_migrations/disable_jit.py`: `ALTER ROLE ... IN DATABASE ... SET jit = off` when `jit` is PostgreSQL's default) | The platform database sets no `jit`; if the `ALTER ROLE` fails, authentik only logs a warning. **The migration needs a UTF8 database**: on SQL_ASCII psycopg returns bytes and 2026.11.0 stops at start ("SQL identifier parts must be strings"). CloudNativePG makes UTF8 |
| **Multi-tenant schemas stop the upgrade** (`t_*` schemas) | MainBus never enabled tenants |
| Each event's notification rules run in **one task**, not one per rule; brands and system settings are kept **in memory** for 15 s per process | A setting the support Job changes reaches every process within about 15 s. How soon the worker reads an event is below, "The user side is detected, not closed" |
| `django-tenants` is gone: the ORM sends no `SET search_path` | Only the Rust server still sets it, per connection ("search_path behind transaction pooling" below) |

`tests/customer_layer/authentik_upgrade_live.py` runs the upgrade from 2026.8.7
in local Docker, with every blueprint of the repository, and a fresh database,
and one without the Base URL (expected output in
`tests/customer_layer/authentik_upgrade_live.expected`); it does not cover the
Pooler, the platform database's own role or a sign-in to the tools. **When you
upgrade an installation:** back up first, let one Flux reconcile roll server,
worker and the Job together, then sign in to every tool (Vaultwarden, Forgejo,
Grafana, Headlamp, kubelogin, wg-portal, the MainBus UI) and run `mainbus
smoke`.

Many places in this directory name authentik 2026.8.4's source, where the
behaviour was read; where 2026.11 changed one of them, the place says so.

## Order

```
namespaces ──┬─> authentik-secrets (authentik-config, authentik-client-*) ──────┐
             ├─> db-secrets (db-authentik) -> role "authentik"       │
             └─> db (Cluster, Database "authentik": Ready once the         ├─> authentik
                 role exists)  <- cnpg, longhorn                                 │
mainbus-ca ──────────────────────────────────────────────────────────────────────┘

authentik, monitoring-metrics (ServiceMonitor CRD) ──> authentik-monitoring (monitoring/)
```

- The `mainbus-authentik` namespace is in [platform/namespaces](../namespaces), so
  the secrets and the component can both depend on it.
- `authentik-secrets` is Ready only once its Secrets exist (explicit
  `healthChecks`), so the HelmRelease never starts without them.
- `db` also waits for the `authentik` Database, which needs the
  role, which needs `db-authentik`. All of them are generated by the
  same `mainbus secrets-init`, so in practice they arrive together; until they
  are pushed, `db` (and therefore Forgejo) waits too.
- **authentik does not wait for the monitoring stack.** Its ServiceMonitors
  need the Prometheus Operator CRD, which `monitoring-metrics` installs, so they
  are not the chart's (`metrics.serviceMonitor.enabled: false`, metrics
  stay on) but plain manifests in [monitoring/](monitoring), applied by
  `authentik-monitoring` after `authentik` and `monitoring-metrics`. Nothing
  depends on `authentik-monitoring`. A broken monitoring stack therefore
  blocks only the scrape, never a fresh install or a restore of authentik,
  nor of Forgejo, Headlamp, the VPN, VPN leavers and the MainBus UI, which
  wait for authentik. `mainbus test` checks that no Kustomization outside the
  monitoring stack and the `*-monitoring` ones depends on it.

## Secrets

Generated per environment by `mainbus secrets-init` (https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets),
declared in
`environments/<env>/inventory/group_vars/hypervisor/generated_secrets.yml`:

| Secret (namespace) | Keys | Used for |
|---|---|---|
| `db-authentik` (`db`) | `username`, `password` | the PostgreSQL role, set by CloudNativePG |
| `authentik-config` (`authentik`) | `secret-key`, `postgresql-password` (the role's password, from a template), `bootstrap-password`, `bootstrap-token` | `AUTHENTIK_SECRET_KEY`, `AUTHENTIK_POSTGRESQL__PASSWORD`, `AUTHENTIK_BOOTSTRAP_PASSWORD`, `AUTHENTIK_BOOTSTRAP_TOKEN` |
| `authentik-client-grafana` (`authentik`) | `client-secret` | Grafana's OIDC client secret, read by the worker into the blueprint |
| `grafana-oauth` (`monitoring`) | `client-secret` (the same value, from a template) | Grafana's side of the client |
| `authentik-client-headlamp` (`authentik`) | `client-secret` | the cluster UI's OIDC client secret, read by the worker into the blueprint |
| `headlamp-oidc` (`headlamp`) | `OIDC_CLIENT_SECRET` (the same value, from a template) | Headlamp's side of the client |
| `authentik-client-forgejo` (`authentik`) | `client-secret` | Forgejo's OIDC client secret, read by the worker into the blueprint |
| `forgejo-oauth` (`forgejo`) | `key` (`forgejo`), `secret` (the same value, from a template) | Forgejo's side of the client (the chart's `gitea.oauth` `existingSecret`) |
| `authentik-client-vaultwarden` (`authentik`) | `client-secret` | the password manager's OIDC client secret, read by the worker into the blueprint |
| `vaultwarden-sso` (`vaultwarden`) | `client-secret` (the same value, from a template) | Vaultwarden's side of the client (`SSO_CLIENT_SECRET`); a file of its own, not a key of `vaultwarden-config` |
| `authentik-tenant-settings` (`authentik`) | `token` | the key of the tenant settings Job's API token: the worker reads it into the blueprint, the Job mounts it (below, "Tenant settings") |

authentik takes host, user and password separately, not a connection string
(its PostgreSQL settings), so the
"connection string" of ADR-0010 is the non-secret host, port, database and
user in the HelmRelease plus the password from `authentik-config`, which is
generated from the same value as the role's and cannot drift.

The variable names come from authentik's source:
`authentik/lib/default.yml` (configuration keys, `AUTHENTIK_<KEY>` with
`__` for nesting), `blueprints/system/bootstrap.yaml` and
`authentik/core/setup/signals.py` (bootstrap).

**The secret key must never change** after the first start: it signs
cookies and derives unique user IDs. Keeping it in Git, encrypted, means a
rebuild that restores the database (ADR-0011) still matches it.

**Changing a value** in `authentik-config` or a client secret: `mainbus
secret-edit`, push, then `kubectl -n mainbus-authentik rollout restart
deployment/authentik-server deployment/authentik-worker` (environment
variables are read at start; the chart's checksum covers only its own
config Secret). A client secret is shared with the client's Secret: edit
both files.

## Database connections

authentik is the one client of the platform database that cannot bound its
own connections (2026.8.4, `authentik/lib/config.py`,
`lifecycle/gunicorn.conf.py`, uvicorn and asgiref):

- The web server runs gunicorn with `lifecycle.worker.DjangoUvicornWorker`:
  `web.threads` does not apply, there is no `limit_concurrency`, and
  asgiref gives each request its own thread (Django's ASGIHandler wraps it
  in `ThreadSensitiveContext`, and Django's connections are per thread), so
  **each request in flight holds its own database connection, without an
  upper bound**, and opens a new one (TLS and SCRAM) per request whatever
  `conn_max_age` says: a "persistent" connection belongs to a thread that
  never serves another request.
- authentik's own pool (`postgresql.use_pool`) is forced off in the code
  ("FIXME: Temporarily force pool to be deactivated", upstream issue 14320):
  setting it changes nothing.

Connected directly, a few hundred people signing in at once take authentik to
the database's 100 connections: sign-ins answer HTTP 500 (`OperationalError`
"connection failed"), and Forgejo, the metrics exporter and replication are
refused too. It is no leak: the connections go within a minute of the load
stopping.

So authentik goes through PgBouncer, a CloudNativePG Pooler in transaction
mode ([platform/db/pooler-authentik.yaml](../db/pooler-authentik.yaml),
[platform/db/README.md](../db/README.md), "Connection budget"):

| Setting ([helmrelease.yaml](helmrelease.yaml), `authentik.postgresql`) | Value | Why |
|---|---|---|
| `host` | `platform-pooler-authentik.mainbus-db.svc` | every ORM query and the Rust server's own pool (4 per pod), through the pooler: at most 20 server connections, the rest queue in PgBouncer |
| `use_pgbouncer` | `true` | no server-side cursors (they do not survive transaction pooling) |
| `conn_max_age` | `0` | `use_pgbouncer` alone sets `CONN_MAX_AGE` None, which under ASGI keeps nothing alive: each request's connection would linger, unused, until its thread is collected. 0 closes it at the request's end. Client connections to PgBouncer still churn per request (TLS, SCRAM, an auth_query on the primary through the pooler's auth pool); the pooler bounds the server connections, which is what matters |
| `conn_health_checks` | `true` | the worker's threads live long and reuse their connection: after a pooler pod restarts, the first task on each thread would otherwise fail on a dead one |
| `direct.host`, `direct.port` | `platform-rw.mainbus-db.svc`, `5432` | the alias `direct`: the task broker's and the channel layer's LISTEN, session advisory locks (`advisory_lock_db_alias`) and the start-up migration lock need one backend across calls. Database, user, password and sslmode fall back to the main ones; `CONN_MAX_AGE` is always None for it (hard-coded upstream) |
| `web.workers`, `worker.processes`, `worker.threads` | `${authentik_web_workers}` (2 when absent), `1`, `2` | authentik's defaults, written down: the direct connections are counted per process and thread. `web.workers` is the environment's `authentik.web_workers` (https://docs.hardstaq.com/mainbus/environments.html#the-authentik-section); at most 2 fit the budget |

The role's `connectionLimit` is 80, by the arithmetic in
[platform/db/README.md](../db/README.md), "authentik's bound": the pooler's
20, 30 direct connections (10 per server pod: per web worker process a
channel layer pool of up to 4 and its LISTEN; 5 per worker pod), 17 for a
rolling update's extra server and worker pod, and 10 for request threads
that write to the channel layer, on a sign-out, which nothing upstream
bounds. Past it, authentik gets "too many connections for role", and the
other components keep their slots. The init containers wait for
`platform-rw` and for the pooler, so a new pod waits for PgBouncer to be
ready instead of crash-looping on it.

**search_path behind transaction pooling.** Up to 2026.8, django-tenants
sent `SET search_path = 'public'` on its own cursor before each query
(`TENANT_LIMIT_SET_CALLS` is False); 2026.11 dropped django-tenants
(`authentik/root/db/base.py` builds on django_prometheus's backend) and the
ORM sends none, so its queries resolve through the role's default
`"$user", public`. The Rust server still sets it once per connection
(`packages/ak-common/src/db.rs`); behind PgBouncer in transaction mode the
next query can run on another backend. Since
1.26.0 PgBouncer tracks `search_path` on PostgreSQL 18 (the server reports
it) and sets the client's value on whichever backend serves its next
transaction, so `public` holds on every one; up to 1.25 it holds only because
the default `"$user", public` resolves to `public` too. Not set:
`ignore_startup_parameters = search_path`, which PgBouncer offers since 1.26.1 to restore
1.25's behaviour. The open search_path bugs upstream concern an empty value
(pg_dump through the pooler) and PostgreSQL 17 or older; authentik sends
neither. It still breaks if a schema named `authentik` appears (the role's
`"$user"`): then authentik needs a session-mode pool or none.

"WARNING you don't own a lock of type ExclusiveLock" in the database's log is
an advisory unlock on another connection than its
lock, consistent with one connection per request; the direct alias is there to
avoid it, and 2026.11's task broker unlocks only the locks it took
(`django_dramatiq_postgres/broker.py`, "Unlocking a lock that isn't held logs
a 'you don't own a lock' warning").

## Break-glass

ADR-0008 and ADR-0010: logins must keep working when authentik is down.

- **authentik itself:** `akadmin`, created on the first start from
  `AUTHENTIK_BOOTSTRAP_PASSWORD` (and its API token from
  `AUTHENTIK_BOOTSTRAP_TOKEN`), in the group `authentik Admins`
  (superuser). authentik applies the bootstrap only while the instance is
  not set up yet; afterwards changing the Secret has no effect, and the
  password is changed in authentik. To read the initial one:

  ```sh
  ENV=<env>                                     # from the code checkout
  SECRETS=$(bin/mainbus locate $ENV --field secrets_dir)
  DATA=$(bin/mainbus locate $ENV --field data_root)
  SOPS_AGE_KEY_FILE=$SECRETS/age.key $(scripts/tools-bin.sh $ENV)/sops decrypt \
    --extract '["stringData"]["bootstrap-password"]' "$DATA/clusters/$ENV/secrets/authentik/authentik-config.sops.yaml"
  ```

  If it is lost, `kubectl -n mainbus-authentik exec deploy/authentik-worker -- ak
  create_recovery_key 10 akadmin` prints a recovery link valid for 10
  minutes (needs cluster admin).
- **Grafana:** the local `admin`, password in Secret `mainbus-monitoring/grafana` (key
  `admin-password`, generated by the chart). The login form stays enabled
  next to "Sign in with `MainBus`".
- **Forgejo:** the local `mainbus-admin` (Secret `forgejo/forgejo-admin`,
  reset on every start), next to "Sign in with `MainBus`". This
  sign-in works while authentik is down, also in a Forgejo pod that starts
  then ([platform/forgejo/README.md](../forgejo/README.md), "While authentik
  is down").
- **Vaultwarden:** single sign-on is its only sign-in, so with authentik
  down nobody signs in; the admin token page works (it knows only the
  token), and the operator re-enables the master password sign-in in the code
  or, for one installation, by suspending Flux's Kustomization `vaultwarden`
  and setting `SSO_ONLY=false` on the Deployment (the admin panel's switch
  does not reach the web vault). API keys still log in without authentik
  ([platform/vaultwarden/README.md](../vaultwarden/README.md), "Break-glass").
  Vaultwarden itself does not wait for authentik, at start or in Flux.
- **The cluster:** outside authentik by construction (kubeconfig from
  the `rke2_server` role).

## Configuration as code: blueprints

authentik's configuration lives in [blueprints/](blueprints), one file per
concern, packed into the ConfigMap `authentik-blueprints` by
[kustomization.yaml](kustomization.yaml) and mounted into the worker
(`blueprints.configMaps`). authentik discovers them at start and every
hour, and applies one when its file's hash differs from the hash it last
applied (an instance that failed has none, so it is applied again at the next
discovery); applying it sets the attributes it lists (`state: present`). It
does not revert a change made in the UI on a timer: that waits for the next
change of the file or a manual **Apply** (authentik 2026.8.4,
`blueprints/v1/tasks.py`, `check_blueprint_v1_file`), and the invariant alerts
report it meanwhile. `${mainbus_domain}` in a blueprint is substituted by Flux
like in the HelmRelease.

| File | What |
|---|---|
| [groups.yaml](blueprints/groups.yaml) | the groups `mainbus-admins`, `mainbus-viewers` and `mainbus-vpn-users` |
| [customer-admins.yaml](blueprints/customer-admins.yaml) | the customer layer (ADR-0024): the role `customer-admin`, the group `customer-admins` holding it, and its initial permissions; below, "The customer's administrators" |
| [customer-groups.yaml](blueprints/customer-groups.yaml) | the groups `customer-developers` and `customer-viewers` (empty), and the member rights of the role `customer-admin` on them and on `mainbus-vpn-users`; below, "The customer's groups" |
| [claims.yaml](blueprints/claims.yaml) | the profile scope every provider uses instead of authentik's: the groups claim carries `mainbus-*` groups only for the operator; below, "The groups claim" |
| [grafana.yaml](blueprints/grafana.yaml) | OIDC provider and application `grafana` |
| [kubernetes.yaml](blueprints/kubernetes.yaml) | The Kubernetes API's two public clients and their authorization flow: OIDC provider and application `kubernetes` for kubelogin (PKCE, refresh token, `offline_access`), and `kubernetes-device` for `mainbus kubeconfig` (the device code grant alone, no redirect URI, no `offline_access`, so no refresh token); both 24-hour tokens and 10-minute codes; both authorize through `mainbus-cluster-authorization`, whose consent stage `mainbus-cluster-consent` asks every time (`always_require`, never remembered), its title the warning not to approve a sign-in one did not start (ADR-0017); [platform/cluster-access](../cluster-access/README.md) |
| [device-code.yaml](blueprints/device-code.yaml) | The device code flow `mainbus-device-code` (for people signed in, no stage of its own) as the default brand's `flow_device_code`, without which authentik's verification page `https://auth.<domain>/device` answers 404; it applies `MainBus - Recovery` first, so the brand exists. The consent is not here: a link with the code skips this flow, so it is the provider's authorization flow's (`kubernetes.yaml`). For `mainbus kubeconfig` ([Cluster access](https://docs.hardstaq.com/mainbus/cluster-access.html#a-kubeconfig-from-any-browser-mainbus-kubeconfig), "A kubeconfig from any browser"); `tests/cluster_access/device_code_live.py` runs it on the pinned image |
| [headlamp.yaml](blueprints/headlamp.yaml) | OIDC provider and application `headlamp`: the cluster UI (confidential client); [platform/headlamp](../headlamp/README.md) |
| [forgejo.yaml](blueprints/forgejo.yaml) | OIDC provider and application `forgejo`: Forgejo (confidential client); [platform/forgejo](../forgejo/README.md) |
| [vaultwarden.yaml](blueprints/vaultwarden.yaml) | OIDC provider and application `vaultwarden`: the password manager's only sign-in (confidential client), its own email scope (`email_verified`, below, "Vaultwarden") and the access policy `mainbus-vaultwarden-access` (`mainbus-vpn-users`, `mainbus-admins`, `customer-admins`); [platform/vaultwarden](../vaultwarden/README.md) |
| [recovery.yaml](blueprints/recovery.yaml) | The recovery flow `default-recovery-flow` with an email stage on the global settings (the Mail Relay), as the default brand's recovery flow and on the login page (ADR-0018); and the MainBus branding of the default brand and the sign-in heading, because it is the blueprint that applies authentik's own default ones again (below, "Branding") |
| [authentik-alerts.yaml](blueprints/authentik-alerts.yaml) | the invariant alerts (ADR-0024): a notification rule, its expression policy and a webhook transport that sends changes to operator objects not made by the operator to Alertmanager; [Alerts](https://docs.hardstaq.com/mainbus/alerts.html#authentiks-invariant-alerts), "authentik's invariant alerts" |
| [user-email.yaml](blueprints/user-email.yaml) | Removes, with `state: absent`, email address checks that an earlier version made (a deny stage in the sign-in, recovery and authorization flows, two expression policies, a webhook mapping, two transports and two notification rules): one person may legitimately have two users with the same address. A no-op on a new installation |
| [vpn-leavers.yaml](blueprints/vpn-leavers.yaml) | the service account `mainbus-vpn-leavers` of the VPN leavers job, its role (read users and groups) and its API token; below, "Service accounts" |
| [tenant-settings.yaml](blueprints/tenant-settings.yaml) | the service account `mainbus-tenant-settings` of the tenant settings Job, its role (view and edit the system settings) and its API token; below, "Tenant settings" and "Service accounts" |

Every OAuth2 provider lists its `grant_types`: authentik 2026.8 allows a
provider only the grants it lists, and one created without them gets an
empty list and refuses every sign-in (`token/base.py` and
`views/authorize.py`; the model's default is `list`).
`mainbus test` checks every provider allows `authorization_code`.

An entry for an object that already exists is a partial update, but some
serializers check fields together from the submitted attributes only: an
identification stage entry must set `user_fields` or `sources` even when
the stage has them, or authentik refuses the whole blueprint ("When no user
fields are selected, at least one source must be selected"): the blueprint
gets the status `error`, and recovery.yaml in that state leaves the
brand without a recovery flow. `mainbus test` checks it, and that an entry
changing a stage of authentik's default blueprints keeps their values.

Secrets reach a blueprint as environment variables of the worker
(`!Env MAINBUS_<TOOL>_CLIENT_SECRET`), never in the file. `mainbus test` checks
that every `!Env` a blueprint reads is set on the worker. The entries follow
authentik's published `blueprints/schema.json`, and every flow,
scope mapping and blueprint they refer to exists in authentik's bundled
blueprints; the signing key `authentik Self-signed Certificate` is created by
authentik at start (`authentik/crypto/apps.py`).

Not covered by blueprints: people and group membership (identity data, kept
in authentik's database; the one kind of user a blueprint declares is a
service account of MainBus's own jobs, below), and the system setting **Avatars**
(the tenant's up to 2026.8), which no blueprint model exposes. It is set
once by `AUTHENTIK_AVATARS` (`avatars: initials`) when the first migration
creates the settings; changing it later is a UI or API action (an upgrade
from 2026.8 copies the tenant's value over). The footer links, impersonation
and the base URL are system settings as well; a Job sets them (below,
"Tenant settings").

## Branding

The sign-in page, the user interface and the admin interface carry the
MainBus name and the hardstaq mark with the word MainBus, by configuration and
files
only: no custom CSS, no changed image, nothing patched. authentik's brand
settings are an open source feature (`authentik/brands`, MIT).

| What | Where it is set |
|---|---|
| Tab title `MainBus`, the "About" text, the logo's alt text in the user interface | the default brand's `branding_title` |
| Logo, top left of the user and admin interfaces and in the card of every sign-in page; the dark interface gets `logo-dark.svg` (white text), the light one `logo-light.svg` (carbon text) | `branding_logo: /static/dist/assets/branding/logo-%(theme)s.svg` |
| Favicon | `branding_favicon`, the kit's 32 px PNG (the mark fills the icon) |
| Background of every flow page: a flat carbon rectangle instead of the photograph, in both themes | `branding_default_flow_background`, one file |
| Heading of the sign-in page: **Sign in to MainBus** (tab: `Sign in to MainBus - MainBus`) | the title of the flow `default-authentication-flow` |
| The library's tiles: names as the MainBus UI and [Naming](https://docs.hardstaq.com/mainbus/naming.html) say (Git hosting, Monitoring, Cluster UI, Password manager, VPN, MainBus; Kubernetes API is hidden), a solid Font Awesome icon each (`fa://fa-code-branch`, `fa-chart-line`, `fa-cubes`, `fa-key`, `fa-network-wired`, `fa-terminal`), the MainBus tile with the hardstaq icon, and two groups (Tools, MainBus) instead of one heading per tile | `meta_icon`, `name` and `group` of each application in its blueprint |

The brand and the heading are in [blueprints/recovery.yaml](blueprints/recovery.yaml),
the files in [branding/](branding) (its README names the kit path and the
sha256 of each). The tile names are one decision with the MainBus UI's list
(`rust/src/ui/mod.rs`): authentik shows the name on the tile and in "Redirecting
to <name>" at every sign-in. Only text and a blueprint attribute: changing a
name restarts nothing. Grafana, Forgejo and Vaultwarden show no authentik
mark; no logo of an upstream tool is used anywhere here.

**The files.** The ConfigMap `authentik-branding` (the nested kustomization
[branding/kustomization.yaml](branding/kustomization.yaml), a resource of this
directory's; not a second generator, since every file of a generator is read
as a blueprint) is mounted as a directory at `/web/dist/assets/branding` on the
server and the worker (`global.volumes` and `global.volumeMounts`), where
authentik serves `/static/dist/` without a sign-in, which a sign-in page
needs. As a directory, never by `subPath`: a `subPath` mount leaves an empty
file per target behind in the image path. **Optional**: a missing or misnamed
ConfigMap never keeps a pod from starting; the worst case is a broken logo
image on the sign-in page (the page and its form work, the logo shows its alt
text, the files answer 404). The files refresh
inside the pods by themselves, without a restart; a browser may keep the old
ones. To replace one, copy the new file from the kit into
[branding/](branding) byte for byte, update its sha256 in the README there
and push; `mainbus test` checks that every file a blueprint names is in the
ConfigMap and that every copy is listed. authentik does not check that a
`/static` path exists: a typo is a broken image. Do not upload files in the
admin interface: nothing here keeps them (no `/data` volume, below, "No uploads").

**The heading and authentik's default blueprints.** The title belongs to
authentik's own blueprint "Default - Authentication flow", which sets it to
"Welcome to authentik!" every time it is applied. "Default - Brand" applies it
again, and `recovery.yaml` applies both (its `metaapplyblueprint` entries run
the importer every time, whether or not the default file changed). So the
heading is set in `recovery.yaml`, after those entries, in the same apply, and
`mainbus test` refuses a blueprint that applies either default without setting
it after; do not add a second blueprint that does, and do not set the brand's
domain, default flag or attributes (replaced as a whole; the user email
permission reads them), custom CSS or anything that hides a sign-in form.
What to know about it:

- **A fresh installation can end with the stock heading.** At the first start
  every default blueprint is applied by its own task, in no fixed order and
  twice, while `recovery.yaml` applies them inside its own, so the default
  flow's own apply can run after `recovery.yaml`'s. The two applies can also
  deadlock, and `recovery.yaml` is refused (status
  `error`, so authentik applies it again at its next discovery, within the
  hour). The logo, title, favicon and tiles are not affected. Look at the
  heading on `https://auth.<domain>/` after the first installation. Remedy:
  **System**, **Blueprints**, "MainBus - Recovery", **Apply**, once, as an
  operator account (the invariant alerts treat a change to a brand or a flow by
  anyone else as an alert; a blueprint applied by the worker has no request, so
  it should raise none).
- **An authentik upgrade that changes the default blueprint** applies that file
  alone, and the heading goes back to the stock one until `recovery.yaml`
  changes or is applied by hand, the same remedy.
- **The stock heading on a running installation** is not reverted by the
  hourly discovery (above): drift is for the alerts and for you.

**What stays authentik's.** The button "Log in" ("Continue" in the recovery
flow), the field label "Email or Username", the alt text "authentik Logo" and
the footer "Powered by authentik" are fixed in the code (the footer text could
only be hidden with custom CSS, which MainBus does not do: it stays). The
background is one carbon file for both themes because the flow page puts the
background's URL into a CSS variable as it is, so a `%(theme)s` in it would
reach the browser unreplaced; in the light interface the card is white on carbon.
The primary button keeps authentik's blue. The mail of the recovery flow keeps
the authentik logo and "Powered by authentik" (MainBus has no mail template of its own). Error pages use the
brand. The flow's tab title reads "<heading> - <title>".

**The background in the API.** The executor API of a flow answers the
stock `flow_background.jpg` in its `background` field, while the page's CSS
variable carries `background.svg`, which is what the page shows.

**Restarts.** Adding the volume rolls the two servers and the two
workers once (a HelmRelease change; the old pods keep serving until the new
ones are ready, and a missing ConfigMap cannot hold a pod). Changes of
the files or the blueprint restart nothing.

**Taking the branding out.** Removing it from Git takes the files and the
settings away, but deleting an attribute from a blueprint does not reset it in the
database: the brand would keep `branding_logo` pointing at a file that is gone,
a broken image on the sign-in page, and every tile would keep its `meta_icon`.
So do it in two steps, each its own push:
first set authentik's stock values in `recovery.yaml` (title `authentik`, logo
`/static/dist/assets/icons/icon_left_brand.svg`, favicon
`/static/dist/assets/icons/icon.png`, background
`/static/dist/assets/images/flow_background.jpg`, the flow's title `Welcome to
authentik!`) and an empty `meta_icon` on every application;
when the blueprint is applied, remove the volume, the ConfigMap and the files.

## Tenant settings

Three system settings are the repository's, set by the Job
`authentik-tenant-settings` ([support/](support), Flux Kustomization
`authentik-support`): the support links below, **impersonation, off**
(ADR-0024), and the **base URL** (below). Up to authentik 2026.8 they were
fields of the tenant (`authentik/tenants/models.py`); 2026.11 removed
multi-tenancy and they are fields of `SystemSettings`
(`authentik/admin/models.py`), copied over by the upgrade's migration, under
the same API (`/api/v3/admin/settings/`, the same fields and permissions,
`authentik/admin/api/settings.py`). The Job and its Secret keep the word
"tenant" in their names. `impersonation` defaults to `true`; with it off, the
impersonate endpoint answers 401 to everyone, superusers included
(`authentik/core/api/users.py`, `UserViewSet.impersonate`). The Job PATCHes only the settings that differ, and only these
three; every other system setting is left as it is. Since 2026.11 each
authentik process keeps the settings in memory for about 15 s
(`cache.timeout_system_settings`), so a change takes that long to reach all
of them.

### Base URL

authentik's own address, `https://${authentik_host}` (`https://auth.<domain>`),
in Admin, System, System settings, "Base URL". It is the field `base_url` of
the system settings (authentik 2026.11.0, `authentik/admin/models.py`: an
http or https URL, stored without a trailing slash,
`authentik/admin/utils.py`; the tenant's up to 2026.8). **Required since
2026.11**: an instance that is set up and has no base URL refuses to start
(`authentik/core/setup/signals.py`, `post_startup_require_base_url`: "No
base URL is configured. Set AUTHENTIK_WEB__BASE_URL ..."), and the API
refuses an empty value. Up to 2026.8 an empty one only made the admin
interface warn.

authentik fills it from three sources only (`authentik/admin/apps.py`,
`_backfill_base_url`, at every start before that check, and
`authentik/core/setup/views.py`): the initial setup flow's prompt,
`AUTHENTIK_WEB__BASE_URL`, or the embedded outpost's host.
MainBus uses none of the first and last: akadmin comes from the bootstrap
variables (no setup flow) and the embedded outpost has no host. So the
repository sets it twice, with the same value:

- `authentik.web.base_url` in [helmrelease.yaml](helmrelease.yaml), which the
  chart renders as `AUTHENTIK_WEB__BASE_URL`: the server and the worker copy
  it into the setting at start while the setting is empty, and never
  overwrite it. That is enough for 2026.11's requirement, on a new
  installation (the bootstrap install needs it) and on an upgraded one.
- `BASE_URL` in the Job: sets it back when it differs, after a change in
  the admin interface.

`mainbus test` checks that both are authentik's Ingress host.

### Support links on the login page

Someone without an account, or whose sign-in fails, sees on authentik's login
page (and every other flow page) how to get support (ADR-0025), as two
footer links next to "Powered by authentik":

| Label | Link |
|---|---|
| Support: open a ticket in Forgejo | `https://git.<domain>/user/oauth2/MainBus?redirect_to=%2Fmainbus-support%2Fsupport` |
| No account, or Forgejo down: `<support.email>` | `mailto:<support.email>` |

The first link is not the repository's address: `mainbus-support/support` is
not public, and Forgejo answers 404 to a person who is not signed in to it
(`REQUIRE_SIGNIN_VIEW` is `false`, so it does not send them to
the sign-in either). `/user/oauth2/MainBus` is Forgejo's start of the single
sign-on: it answers 307 to authentik's authorize address and sets the cookie
`redirect_to` to the path after it (the repository, with its slashes
percent-encoded), so Forgejo returns the person to the repository once they
are signed in, and one who is already signed in to authentik types nothing.
`MainBus` is the name of Forgejo's login source (`SOURCE_NAME` in
`platform/forgejo/helmrelease.yaml`; it is in the redirect URI
`/user/oauth2/MainBus/callback` and is never renamed); `mainbus test` reads it
from the HelmRelease and fails if this link or the MainBus UI's
`MAINBUS_UI_SUPPORT_SIGNIN_URL` says another.

`<support.email>` is the environment's fallback mail (`environment.yml`
`support.email`, the Flux variable `support_email`; Hardstaq's own address on
the operator's environments).

In authentik's source: the links are
the system setting `footer_links` (the tenant's up to 2026.8), a list of
`{"name", "href"}` (`authentik/admin/models.py`), not a brand field; the brand's `ui_footer_links` is read from it
(`authentik/brands/api.py`). The flow interface embeds the current brand for
anonymous visitors (`authentik/core/views/interface.py`, `brand_json`), and
`ak-brand-links` renders its links in the flow page footer
(`authentik/flows/templates/if/flow.html`). The API stores any JSON; the
admin form accepts `http://`, `https://` and `mailto:`
(`web/src/admin/admin-settings/AdminSettingsFooterLinks.ts`), and the Job
checks the same rule. No blueprint can set them: `SystemSettings`, like
`Tenant` before it, is internally managed and refused by the blueprint
importer (`authentik/blueprints/v1/importer.py`, `is_model_allowed`).

So [support/](support) holds a Job, `authentik-tenant-settings`, applied by
the Flux Kustomization `authentik-support` after `authentik`, the same
pattern as Forgejo's support Job ([../forgejo/README.md](../forgejo/README.md)):

- [support/tenant_settings.py](support/tenant_settings.py) waits for
  `/-/health/ready/` (2 s to 30 s backoff, 10 minutes), reads
  `/api/v3/admin/settings/` and PATCHes `footer_links` (the Job's
  `FOOTER_LINKS`), `impersonation` (`false`) and `base_url` (the Job's
  `BASE_URL`), only those that differ;
  every other setting is left as it is. It sets the whole list of links: a
  link added by hand in the admin interface is replaced at the next run. It
  never creates users.
- It signs in with the API token of its own service account,
  `mainbus-tenant-settings` ([blueprints/tenant-settings.yaml](blueprints/tenant-settings.yaml)),
  the key `token` of the generated Secret `authentik-tenant-settings`,
  mounted alone as a file and never printed. On a new installation the worker applies the
  blueprint after the server answers, so the script waits while the token
  is refused (401, or 403 before the role is given), within its 10 minutes.
- authentik's own image (Python, no curl), restricted, no service account
  token, plain HTTP to the Service `authentik-server` in the namespace.
- It runs again when its template or script changes (hashed ConfigMap,
  `force`), and converges drift then. To revert a hand edit at once:

```sh
kubectl -n mainbus-authentik delete job authentik-tenant-settings   # Flux re-creates it within 30 minutes
flux reconcile kustomization authentik-support                       # or at once
kubectl -n mainbus-authentik logs job/authentik-tenant-settings      # footer_links, impersonation, base_url: unchanged or ->
curl -s https://auth.<domain>/api/v3/core/brands/current/ --cacert <mainbus-ca>   # ui_footer_links, anonymous
```

The account's role holds `authentik_rbac.view_system_settings` and
`authentik_rbac.edit_system_settings`, nothing else: authentik 2026.8.4
and 2026.11.0 guard `/api/v3/admin/settings/` with exactly these two, the
first for GET and the second for PATCH (`SettingsView.get_permissions`,
`authentik/admin/api/settings.py`; the codenames are
`SystemPermission`'s, `authentik/rbac/models.py`), as
global permissions (`HasPermission`, `authentik/rbac/permissions.py`). No
admin interface access and no object permission is involved.

What that permission allows is wider than the three settings the Job sets:
every field of the endpoint (`SettingsSerializer`): the footer links,
impersonation, the base URL, whether users may change their own name, email
or username, token defaults, event retention, reputation limits, pagination
and flags. It cannot create or change users, groups, roles, tokens, flows,
brands or certificates, or make anyone a superuser, so the account is far
from an administrator. Whoever reads the Secret could still turn impersonation back
on (only superusers and holders of `impersonate` could then use it) or
change the base URL of generated links. authentik has no narrower
permission for these settings.

If the token is deleted or changed in authentik, the blueprint re-creates
it within the hour; until then the Job fails on authentication and the
settings stay as they were.

## Single sign-on for the platform's own tools

Standard OIDC only (ADR-0008's rule): each tool is a plain OIDC client of
`https://auth.<domain>`, so another provider can replace authentik
by reconfiguring clients.

### Grafana

Client in [platform/monitoring-metrics/helmrelease.yaml](../monitoring-metrics/helmrelease.yaml),
`grafana.ini` `auth.generic_oauth`, with the keys of Grafana's generic OAuth
documentation and authentik's Grafana guide: client `grafana`, authorization
code with PKCE, scopes `openid profile email`, sign-out through authentik's
end-session endpoint. The login form stays (break-glass). Roles from the
groups claim: `mainbus-admins` Admin, `customer-admins`, `customer-developers` and
`customer-viewers` Viewer (ADR-0036), anyone else
refused, a person in `mainbus-vpn-users` alone included ("Groups and roles" below;
[platform/monitoring-metrics/README.md](../monitoring-metrics/README.md), "Grafana").

### Forgejo

Client in [platform/forgejo/helmrelease.yaml](../forgejo/helmrelease.yaml):
the chart's `gitea.oauth`, login source `MainBus` (`openidConnect`), client
`forgejo` with its ID and secret from `forgejo-oauth`, scopes
`openid,email,profile`, administrators from the `groups` claim
(`mainbus-admins`). authentik's side is [blueprints/forgejo.yaml](blueprints/forgejo.yaml),
redirect URI `https://${forgejo_host}/user/oauth2/MainBus/callback`
(Forgejo builds it from the source name). The local login form stays
(break-glass `mainbus-admin`); accounts are created on the first authentik
sign-in, never linked to an existing account by name or email. Trust as for
Grafana: the `ca.crt` of `forgejo-tls`, through `SSL_CERT_DIR`.

**Forgejo starts without authentik.** `forgejo admin auth add-oauth` and
`update-oauth` fetch authentik's discovery document (Forgejo 15.0.10,
`models/auth/source.go`, `CreateSource` and `UpdateSource`), so the chart's
`configure-gitea` init container does not run them here: it would keep the pod
from starting while authentik is down. The sidecar `login-source` registers
the login source instead, with retries. Until authentik answers, the local
`mainbus-admin` is the way in. Flux `dependsOn: authentik` orders the
installation only. The details are in
[platform/forgejo/README.md](../forgejo/README.md), "While authentik is down".

### Vaultwarden (the only sign-in)

The password manager signs its people in through authentik and nothing
else (ADR-0007):
[blueprints/vaultwarden.yaml](blueprints/vaultwarden.yaml), client
`vaultwarden` (confidential, PKCE, authorization code and refresh token),
redirect URI `https://pass.<domain>/identity/connect/oidc-signin`, scopes
`openid email profile offline_access`, access token one hour, refresh token
30 days renewed on every use. The client side, the settings Vaultwarden
1.37.4 takes, what it does for people, break-glass and the rollout are in
[platform/vaultwarden/README.md](../vaultwarden/README.md), "Sign-in through
authentik". What belongs here:

- **Who may sign in:** the policy `mainbus-vaultwarden-access` admits
  `mainbus-vpn-users`, `mainbus-admins` and `customer-admins`, bound to the
  application, the same three groups as the VPN portal (ADR-0026).
- **`email_verified`.** authentik's default email scope (2026.8.4 and 2026.11.0) returns
  `"email_verified": False` for everybody
  (`blueprints/system/providers-oauth2.yaml`), and Vaultwarden refuses a
  first sign-in unless it is true. The blueprint's own scope mapping `MainBus:
  OpenID 'email' (Vaultwarden)` says true only for an active internal user
  with an address who cannot change it themselves, decided as authentik's
  user settings flow decides it
  (`blueprints/default/flow-default-user-settings-flow.yaml`): the attribute
  `goauthentik.io/user/can-change-email` merged from the brand, the user's
  groups and the user by `user.group_attributes(http_request)`, and the system
  setting `default_user_change_email` (off by default; read through
  `authentik.admin.utils.get_system_settings()` since 2026.11 removed
  `authentik.tenants`, and through the tenant only on an `ImportError`, on
  2026.8; both imported inside the mapping's `try` so that a failed
  import fails closed) only where none of them sets it. So only an
  administrator of authentik ever set the address; where the permission is on
  for the person, at any of those places, or unreadable, it says false.
  `tests/customer_layer/test_vaultwarden_email.py` runs it against fake
  users, groups and brands, and `tests/customer_layer/authentik_upgrade_live.py`
  through authentik's own userinfo code on 2026.11.0. Neither the system setting (the Job
  `authentik-tenant-settings` does not pin it, "Tenant settings") nor the
  attribute on a group or a user (set by whoever can edit them, for example a
  customer administrator, ADR-0024) is watched: someone who switches it on is
  not noticed (the claim fails closed for Vaultwarden, and wg-portal's
  identifier does not).
- **Sessions.** Vaultwarden's session follows authentik's tokens
  (`SSO_AUTH_ONLY_NOT_SESSION=false`): the access token is a JWT, the refresh
  token is opaque. The refresh grant does not look at group membership;
  **deactivating a user deletes all their tokens**
  (`authentik/providers/oauth2/signals.py`, `user_deactivated`), so
  offboarding is: deactivate in authentik, and the same day disable the
  account at Vaultwarden's `/admin`. The second step is the one that ends
  access: API keys (`bw login --apikey`) are not gated by `SSO_ONLY`, bypass
  authentik's MFA and survive the deactivation; only a disabled Vaultwarden
  account refuses them.
- **Start-up:** none. Vaultwarden reads authentik at every sign-in, never at
  start, so its Flux Kustomization does not depend on `authentik`, unlike
  Forgejo's.

### Kubernetes and the cluster UI (ADR-0017)

The Kubernetes API server trusts authentik's `kubernetes`,
`kubernetes-device`, `headlamp` and `mainbus-ui` applications as token issuers ([platform/cluster-access](../cluster-access/README.md)),
and the cluster UI signs in through `headlamp` ([platform/headlamp](../headlamp/README.md)).
Neither the API server nor Headlamp needs authentik to start.

### Groups and roles

The operator's groups, `mainbus-admins` and `mainbus-viewers`, the base group
of every person, `mainbus-vpn-users`, and the customer's, `customer-admins`,
`customer-developers` and `customer-viewers` (blueprints, empty at first;
people are added in authentik, by hand). What each tool makes of them:

| authentik group | Grafana | Forgejo | Kubernetes |
|---|---|---|---|
| `mainbus-admins` (the operator) | `Admin` | site administrator (`adminGroup`); Owners of `mainbus-support` and `mainbus-operator` | `cluster-admin` (`oidc:mainbus-admins`) |
| `mainbus-viewers` (the operator's read-only account, **operator only**) | none | normal account | `view` everywhere (`oidc:mainbus-viewers`) |
| `mainbus-vpn-users` (everybody: the base group) | none | normal account | nothing |
| `customer-admins` (ADR-0024) | `Viewer` (ADR-0036) | normal account | `admin` in customer namespaces only, by a RoleBinding in each ([platform/customer-namespaces](../customer-namespaces/README.md)) |
| `customer-developers` | `Viewer` | normal account | `edit` in the customer namespaces (`view` where a namespace is "developers read only") |
| `customer-viewers` | `Viewer` | normal account | `view` in the customer namespaces |
| anyone else | refused (`role_attribute_strict`) | normal account | nothing beyond discovery |

`mainbus-admins` and `mainbus-viewers` reach a tool only through the groups
claim, which carries them only for the operator's usernames (below), so
`mainbus-viewers` is **operator only**: it is the read-only account of a
second operator, never a customer's person (the claim drops it for anyone
else, so a customer's developer put in it would get nothing, and the
customer's people belong in `customer-developers` or `customer-viewers`). None
of the groups is an authentik superuser. Forgejo has no team mapping for
customer groups.

### The customer's administrators

[blueprints/customer-admins.yaml](blueprints/customer-admins.yaml)
(ADR-0024). The role `customer-admin`, held by the group
`customer-admins`:

| | Permissions |
|---|---|
| Global | `authentik_rbac.access_admin_interface`, `authentik_core.add_user`, `authentik_core.view_user`, `authentik_core.view_group`: the admin interface, creating users, and seeing every user and group, the operator's included (visible, not editable). **No `add_group`, in either form: a customer admin creates no group** (below, "Customer admins create no groups") |
| On what a member creates (initial permissions) | `change_user`, `delete_user`, `reset_user_password` on the users, **users only**. authentik gives them to the role, so every customer admin manages the users any customer admin created (`authentik/rbac/permissions.py`, `assign_initial_permissions`). No group right is among them: `change_group` on a group of its own would let a customer admin set that group's parents |
| On three groups (object permissions, [customer-groups.yaml](blueprints/customer-groups.yaml)) | `add_user_to_group` and `remove_user_from_group` on `customer-developers`, `customer-viewers` and `mainbus-vpn-users`, never `change_group`; below, "The customer's groups" |
| Never (`mainbus test` refuses the role otherwise) | global `add_group` (authentik's `authentik_core.add_group` and Django's `auth.add_group`), `change_user`, `delete_user`, `reset_user_password`, `impersonate`, `change_group`, `delete_group`, the membership and superuser permissions, any group permission among the initial permissions, any `authentik_rbac` permission but the admin interface (roles, initial permissions, system settings), the through tables that set memberships and roles, blueprints, brands, flows, tenants and certificates |

The codenames are in `authentik/core/models.py` (User and Group
`Meta.permissions`), `authentik/rbac/models.py` (`SystemPermission`) and the
role's permission enum in `blueprints/schema.json`. Two behaviours of authentik
to know:

- **A role entry only adds permissions.** `RoleSerializer.update` calls
  `assign_perms` with the listed ones and removes nothing
  (`authentik/rbac/api/roles.py`). A permission removed from the blueprint,
  or added by hand in the UI, stays until it is removed in the UI
  ("Removing rights a blueprint no longer gives", below). The initial
  permissions are different: the importer sets that
  list exactly, so removing a line from it removes it from the installation.
- **Group parents are not guarded below superuser, so the role holds no right
  that reaches them.** `GroupSerializer.validate_parents` checks superuser
  ancestry only (`authentik/core/api/groups.py`): a user who may create a group, or
  change one, can give it `mainbus-vpn-users`, `mainbus-admins` or
  `customer-admins` as a parent, and any users as members, and they then
  count as members of that parent (the VPN portal and the password manager
  through `ak_is_group_member`, authentik's own policies) or hold the role
  `customer-admin`, while their only direct group is the invented one, so
  the groups claim does not show the membership. So the role
  creates no groups and holds `change_group` on none ("Customer admins create no
  groups", below).

Not covered by initial permissions: users who arrive another way (the first
customer admin, created by the operator; invitations). And a customer admin
created by another customer admin is, as a user, one of the objects the role
manages, so customer admins can manage each other; ADR-0024's "no object
rights on its own user" holds only for customer admins the operator creates.
Appointing a further customer admin is the operator's:
a customer admin that does it is not stopped, and the invariant alert
fires ("The user side is detected, not closed", below).

### Customer admins create no groups

**The rule (ADR-0024): a customer admin creates no group in
authentik. An operator creates a group when one is needed**: a contractor's or
a sensitive application's group is made by the operator on
the customer's ticket, and the customer admin still fills it and binds it in its
namespace ([platform/customer-namespaces](../customer-namespaces/README.md), "A
contractor or a sensitive application, the recipe"). The two flat groups are
declared in Git, with member rights for customer admins, who
hold member rights on `mainbus-vpn-users` too.

**What it prevents.** With `add_group`, a holder of the role alone could `POST
/api/v3/core/groups/` with a
new name, `parents` set to `mainbus-vpn-users`, `mainbus-admins`,
`customer-admins` or `authentik Read-only` and any users as `users` (authentik
guards only a superuser parent such as `authentik Admins`:
`validate_parents`). Membership and roles are inherited from the parent, so the
users would count as members of `mainbus-vpn-users` (the VPN portal and the password
manager) or of `mainbus-admins` for authentik's own policies,
**hold the role `customer-admin`**, or **hold the role `authentik Read-only`**
(every view permission: the events, and the mails authentik sent with their
recovery links; since authentik 2026.11 the role also opens the admin
interface), while their direct group is only the invented one: the groups claim
reads direct groups, so Kubernetes and Grafana see nothing, and nothing shows in the
members of `customer-admins`.

**Every way a role holder could shape a group's ancestry or its members, and
what answers it** (`authentik/core/api/groups.py`, `users.py`,
`rbac/api/*.py`; the status codes are those of the matrix below):

| Way | In MainBus |
|---|---|
| **(a) Create a group**, with `parents` and `users`: the global `add_group`. The API asks for `authentik_core.add_group`; `auth.add_group`, Django's twin that a role made by 2026.8 also holds, is not checked by anything | **403**, whatever the parents; both forms are absent from the blueprint and refused by `mainbus test` |
| **(b) Change a group it made**: `change_group` and `delete_group` from the initial permissions. `PATCH parents` could set `customer-admins` or `mainbus-admins` as the parent of its own group; a parent with a role passes the role down | The initial permissions hold the three user ones only. Rights a role already holds on older groups are taken away by `revoke` (below): **403** on parents, rename and delete of such a group; `add_user_to_group` and `remove_user_from_group` on it stay (204: its members only; the group's ancestry cannot move) |
| **(c) The user's side**: `POST /api/v3/core/users/` with `groups`, or `PATCH /api/v3/core/users/<pk>/` with `groups`, for a user it made (`add_user`, and `change_user` from the initial permissions). `validate_groups` checks superuser ancestry only | **Not closed by a permission, and it cannot be while the role may create users**: `add_user` is the permission to create them and the serializer accepts `groups` at creation, so a customer admin can put a user it made in any group that is not a superuser one (201 and 200, a direct, visible membership; the same `PATCH` on a person the operator made answers **403**; `authentik Admins` is refused, 400). **It is detected instead, and the operator intervenes.** The groups that matter are `mainbus-admins` and `mainbus-viewers`, **`authentik Read-only` and `authentik Agent-Users`** (the two groups authentik's own default blueprints make, each holding a role: Read-only is every view permission, and with it a user reads `GET /events/events/`, where authentik writes the body of every mail it sends, a recovery link included, while the link is valid; a customer admin itself gets 403 there), and `customer-admins` (a further customer admin: only an operator appoints one). The alert fires on the user's events (below, "The user side is detected, not closed") and `mainbus smoke` fails on the people it finds, except for `customer-admins`, which authentik keeps no record of (the alert is the only detection there). **Not seen:** a membership added and removed again with the user kept, in any window shorter than the worker's latency at that moment (below, "The user side is detected, not closed"). In `mainbus-vpn-users` a member change is a customer admin's to make, and quiet |
| **(d) Roles**: give its role to a user or a group, make a role, assign permissions, make initial permissions | **400** for `roles` on a user, **403** for `roles` on a group, `POST /rbac/roles/`, the role's `add_user`, `assign`, `POST /rbac/initial_permissions/`: `change_role`, `add_role`, `assign_role_permissions` and the other `authentik_rbac` permissions are never held (`mainbus test` pins it). **A role is still reachable by way (c)**: a user put in a group that holds one has it (`authentik Read-only`, `authentik Agent-Users`; `customer-admins` holds `customer-admin`): detected, not closed |
| **(e) Anything else in the serializers** | `GroupSerializer.children` is declared writable but ignored: a `PATCH` or `POST` with `children` does not move the `parents` of the named group. `UserViewSet.service_account` makes a group when the caller holds `add_group` and needs `add_user` and `add_token` anyway (403 here). `GroupSerializer.roles` needs `change_role`. Groups from sources (LDAP, Kerberos), flows (`user_write` can create a group), invitations and SCIM need permissions the role never holds. A superuser group is refused (403) |

**Removing rights a blueprint no longer gives.** A role entry only adds permissions
(`RoleSerializer.update` calls `assign_perms`), so on an installation whose role
`customer-admin` holds `add_group` from an older version, the blueprint
**does not take it away**. What the blueprint does change there: the
initial permissions shrink to the three user ones (a many to many field the
importer sets exactly) and the alert policy is replaced. What stays is the role's global
`authentik_core.add_group` and `auth.add_group`, and the
leftover `change_group` on old groups. `mainbus smoke` **fails while the live role holds** a global
permission outside the blueprint's list (`add_group` first), a right on a group that is not a
member right, initial permissions that are not the three user ones, a group not declared in Git
that has a privileged group, a superuser group or a group holding a role among its ancestors, or
**a person who is not the operator** who holds a role other than `customer-admin`, counts as a
member of `mainbus-admins`, `mainbus-viewers`, `authentik Read-only`, `authentik Agent-Users` or
any other `mainbus-*` group but `mainbus-vpn-users`, or is superuser. The operator then runs
`scripts/authentik_customer_rights.py revoke`, once (below).

It is a step by hand because authentik offers no sound way to do it from Git:

| Way | Why not |
|---|---|
| A blueprint entry with `state: absent` on the permission assignment (`guardian.rolemodelpermission`) | Not a model a blueprint may carry (`is_model_allowed`: it is not a serializer model; `RoleObjectPermission` is excluded by name). The importer accepts the file and applies it, and **removes nothing**. The entry-level `permissions` list has no `state` either |
| Recreating the role under the same name (the role entry `absent`, then present, in the same file) | Removes `add_group` and the old groups' `change_group`, but **deletes every object permission the old role held**: those on the users the customer admins made (`change_user`, `delete_user`, `reset_user_password`: they could no longer manage the people they created, and nothing in Git can give them back), and the member rights on the three groups until `customer-groups.yaml` applies again. Unless it is guarded it deletes the role at every apply of the file |
| An expression policy, or a one-shot blueprint, that calls the permission removal | A blueprint carries no code, and the only code authentik runs from a blueprint is an expression evaluated when something asks: a side effect inside a check that must stay pure, with nothing to make it run once |
| A Job that calls the API (like the tenant settings Job) | Needs a service account whose role holds `unassign_role_permissions`, a Secret for its token and a standing right to change roles: more privilege than the permission it removes |

```sh
# From the code checkout, with the environment's kubeconfig (eval "$(bin/mainbus use <env>)").
# 1. Read: every group that is not declared in Git, with its parents, the privileged groups among
#    its ancestors (marked REPAIR), its members, its roles and which role holds which right on it.
#    Changes nothing.
{ echo "MODE = 'show'"; cat scripts/authentik_customer_rights.py; } \
  | kubectl -n mainbus-authentik exec -i deploy/authentik-worker -- ak shell 2>&1 | grep '^RIGHTS '
# 2. The same check mainbus smoke runs, on the live role and groups: FAIL lines, or "RIGHTS done check ok".
{ echo "MODE = 'check'"; cat scripts/authentik_customer_rights.py; } \
  | kubectl -n mainbus-authentik exec -i deploy/authentik-worker -- ak shell 2>&1 | grep '^RIGHTS '
# 3. Take away what the role must not hold (idempotent; each removal is printed; it touches no
#    group, member, parent or user), then it runs the check again:
{ echo "MODE = 'revoke'"; cat scripts/authentik_customer_rights.py; } \
  | kubectl -n mainbus-authentik exec -i deploy/authentik-worker -- ak shell 2>&1 | grep '^RIGHTS '
```

**The user side is detected, not closed.** The right to create users cannot be taken
without taking away what customer admins are meant to keep, and no
permission limits which groups the user endpoint accepts. So two things make
the operator see it, and the operator acts:

- **The alert** ([blueprints/authentik-alerts.yaml](blueprints/authentik-alerts.yaml),
  `MainBusAuthentikInvariantChanged`, critical): an event on a user by someone
  who is not the operator fires when the user, as it stands when the event is
  read, is the operator or a superuser, counts as a member (through parents
  too) of a `mainbus-*` group other than `mainbus-vpn-users`, holds a role other
  than `customer-admin` (`authentik Read-only`, `authentik Agent-Users`), or is
  a customer admin other than the actor itself. That last one is how a further
  customer admin is noticed, and it costs an alert on every edit of a customer
  admin by someone else (a customer admin editing a colleague, say); the
  customer admin's own settings page stays quiet, also once it has made an API
  token of its own (authentik gives the user a role `ak-managed-role--user-<pk>`
  for it, which the policy and the check leave out; the token's creation itself
  fires once, a role event of a non-operator, a known false positive). It judges the user as it
  stands when the worker reads the event, not as it was when the request ran, so
  every later change of such a user fires too. The worker reads it **1 to 3
  seconds after the request** on a warm idle worker, about 5 s for
  the first events after it started, up to 20 s measured under load, longer with
  a task backlog. A user that **no longer exists** when the
  event is read (a puppet created or changed and deleted again inside that time)
  fires on its creation and on every change, since what it held
  cannot be read any more; its deletion stays quiet, so deleting an ordinary
  user raises nothing. The price: a user created and deleted again within
  those seconds is an alert too.
- **`mainbus smoke`** (the check mode, `RIGHTS FAIL the user <name>, who is not
  the operator, ...`): every person who is not the operator and holds a role
  other than `customer-admin`, or counts as a member of `mainbus-admins`,
  `mainbus-viewers`, `authentik Admins`, `authentik Read-only`,
  `authentik Agent-Users` or any other `mainbus-*` group but `mainbus-vpn-users`,
  is a FAIL, and so is a superuser who is not the operator. The operators are read
  from the live alert policy (the list of the groups claim), so the check fails
  too if that policy cannot be read. **What smoke cannot see:** a user in
  `customer-admins` holds only the role `customer-admin`, like the one the
  operator appointed, and authentik records no author of a membership; the
  alert is the only detection for a further customer admin, and it lasts the
  hour Alertmanager keeps it. The operator who sees it removes the user from the
  group or deletes the user (admin interface), asks the customer, and, if the
  appointment was meant, does it again as an operator so that the next review
  has a record of who did it.

**What neither sees.** A membership **added and removed
again with the user kept**, in any window shorter than the worker's latency at
that moment: the event of a change of a user carries no request body (only the
path and the method), so no rule can tell from the event what the request put
in, and when the worker reads it the user looks clean. The worker's latency is
not bounded: 1 to 3 s on a warm idle worker, about 5 s for the first
events after a worker starts, up to 20 s measured under load, longer with a task
backlog. A customer admin can lengthen that latency itself: a few hundred
ordinary edits of its own users in half a minute queue enough tasks to delay
the worker by several minutes (no event is lost, each is notified late). A
customer admin who scripts `PATCH groups=[authentik Read-only]` and
`PATCH groups=[]` back to back gives its puppet `authentik Read-only` for that
moment, in which it can read every event, the mail bodies with their
recovery links among them, and neither the alert nor `mainbus smoke` sees it
afterwards. Closing it would take away the right to
create or change users, which customer admins keep by design. The
events themselves stay in authentik's Events (every create, update and delete a
customer admin makes, with its path and method), so an operator who suspects it
looks there for two `PATCH` events of the same user a second apart; nothing
raises them. The alert and the check therefore detect **a privilege that is still
held, or a user that is gone, when the worker looks**, not every privilege that
was ever held.

**The impostor with an operator's name.** A user a customer admin made, once
appointed customer admin, can rename itself (`PATCH` of its own user: 200) to a
name listed in `operator.usernames` that has **no account yet**, and is then
judged as the operator by the groups claim and the alert (the rename itself fires
once; its later changes do not, the actor being an operator name now). It needs a
listed name with no account, so **every name in `operator.usernames` must exist in
authentik before the first customer admin is appointed** (the first installation
steps in [Environments](https://docs.hardstaq.com/mainbus/environments.html#using-an-environment-from-the-workstation), "First administrator,
by hand"); with the account there, the rename is refused (400, the name is
unique). `mainbus smoke` fails on any user whose name is an
operator's while the role `customer-admin` holds an object permission on it (the
initial permissions mark a user a customer admin made: the operator's own
accounts carry none), with the line `RIGHTS FAIL the user <name> carries the name
of an operator`; the operator deletes the user, makes the real account and runs
the check again.

Appointing a further customer admin is therefore the operator's: a customer
admin still can (201, 200, as the matrix below shows), and the operator is told.

**Groups a customer admin made** under an older version (with the global
`add_group`) are customers' data and MainBus **never deletes them**.
`show` lists them. For each one the operator decides, in the admin interface
(Directory, Groups): a group with a marked ancestor (`<-- REPAIR`) hides its
members inside a privileged group: clear its Parents (the members then lose
only what the parent gave them) or, if nobody uses it, delete it; look at its
members first, because a person put there by a customer admin may or may not
be meant to have the VPN, the password manager or the customer admin role. A
group that is only a contractor's or a team's group stays as it is (its members
are its own; `revoke` took away the rights to change its parents) and is
renamed to `customer-<name>` if the customer binds it in a namespace and the
alert should stay quiet for its member changes. A group with `authentik
Read-only` or `authentik Agent-Users` as an ancestor (the role `authentik Read-only` reads every event) is marked like the
others, and so is one whose ancestor is a superuser group or holds any role. Then
run `check` again: it passes when the role holds nothing it must not, no group hides
its members, and no one but the operator holds another role or a group of the
operator layer.

**The live test** (`tests/customer_layer/authentik_groups_live.py`, expected output in
`tests/customer_layer/authentik_groups_live.expected`) runs in local Docker, with the pinned
image by digest, a scratch PostgreSQL created UTF8 and the repository's blueprints. It is
run by hand, not part of `mainbus test`, like `policy_live.py`; run it before a change of
authentik's version, with its sibling `authentik_upgrade_live.py`, which
runs the same matrix on a database upgraded from 2026.8.7 with every
blueprint:

```sh
uv run python tests/customer_layer/authentik_groups_live.py   # about five minutes; --from-ref REF, --only fresh,upgrade
```

Three phases: **master** (the blueprints of an older commit, whose role creates
groups: what the members gain), **upgrade** (this checkout's
blueprints on that database: the leftovers, the check failing, `revoke`, the
matrix, the repair of the hidden groups, the check passing, and the ways
above) and **fresh** (an empty database with this checkout's blueprints: the
matrix, then the **worker** rows and the **impostor** rows: a
probe notification rule bound to the same policy records what the worker decides and
how long it takes, and a user a customer admin made, appointed
and renamed to an operator's name, which the check fails on, and which the real
operator account makes impossible (400)). The matrix, status codes of the calls of a user holding only the role
(a member of `customer-admins`, no other role, not a superuser), identical on the
upgraded and the fresh database:

| Call | Status |
|---|---|
| Create a group with parent `mainbus-vpn-users`, `mainbus-admins` or `customer-admins`, with a member | 403 |
| Create a group with parent `authentik Admins`; with no parent; with `children`; a superuser group; a service account with a group | 403 |
| `PATCH` a declared group: parents, name, children, roles, members; `DELETE` it | 403 |
| `PATCH` its old own group: parents, rename; `DELETE` it | 403 (200 before `revoke`) |
| Add or remove a member of an old own group | 204 (the alert fires on it unless the group is named `customer-*`) |
| Create a role; `add_user` on a role; assign permissions; create initial permissions; give the role to a group | 403 |
| Give the role to a user through the user endpoint | 400 |
| `PATCH` a user the operator made (groups, deactivate) | 403 |
| Create a user; `PATCH` a user it made (name, `customer-developers`) | 201, 200 |
| Add and remove a member of `customer-developers`, `customer-viewers`, `mainbus-vpn-users` | 204 each |
| Add a member of `mainbus-admins`, `customer-admins` | 403 |
| View users, view groups, the admin interface's permission in `/core/users/me/` | 200 |
| Possible, and detected: create a user in `mainbus-admins`, `customer-admins`, `authentik Read-only` or `authentik Agent-Users`; `PATCH` a user it made into `authentik Read-only` or `customer-admins` | 201, 200 (the alert fires on every one; `mainbus smoke` fails on all but `customer-admins`) |
| Create a token with another user in its `user` field | 201, but the token is the caller's (the field is ignored) |
| `PATCH` a user it made to type `service_account` | 200 (harmless: no right comes with the type) |

The live test also runs the checkout's alert policy through authentik's own policy
engine, as `event_trigger_handler` runs it, on the events of those calls: it fires on the
change of parents of an old group, and on the creation of a group with any name,
and stays quiet on `add_user` and
`remove_user` of `customer-developers`. On the events of the user side it fires
for the users put in `mainbus-admins`, `authentik Read-only`,
`authentik Agent-Users` and `customer-admins`, and stays quiet for a user made in
no group or in `customer-developers` and `mainbus-vpn-users`.

### The customer's groups

[blueprints/customer-groups.yaml](blueprints/customer-groups.yaml)
(ADR-0024, ADR-0036). Two groups for
the customer's people, empty and declared in Git like `customer-admins`:
`customer-developers` (people who build and deploy) and `customer-viewers`
(people who only look). Everybody keeps `mainbus-vpn-users` as the base group
(VPN, password manager, the leavers job); a developer is in both. The blueprint
declares `is_superuser: false` and nothing else: no members, no parents, no
attributes, no roles. No user is created and nobody is put in a group by
automation.

The role `customer-admin` gets **two object permissions on each of three
groups**, and nothing else on them:

| Group | `add_user_to_group` | `remove_user_from_group` | `change_group`, `delete_group`, superuser |
|---|---|---|---|
| `customer-developers` | yes | yes | no |
| `customer-viewers` | yes | yes | no |
| `mainbus-vpn-users` | yes | yes | no |
| `mainbus-admins`, `mainbus-viewers`, `customer-admins` | no | no | no |

So a customer admin fills the groups, with people the operator made as well as
its own, from the group's page (Directory, Groups, the group, Users, Add
existing user), and cannot rename them, give them attributes or parents,
delete them or make one a superuser group. The global permissions of the role
hold no member, change or delete right on a group: `mainbus test` pins that
list.

**How a blueprint gives a role an object permission**
(`authentik/blueprints/v1/common.py`, `BlueprintEntryPermission`, and
`importer.py`, `_apply_permissions`). An entry has a
`permissions` list beside `attrs`, each item a `permission` and a `role` (or a
`user`). After the entry is saved the importer calls
`Role.assign_perms(permission, obj=<the object>)`. Three details the schema
and the documentation do not say:

- **The permission is `app_label.codename`** (`authentik_core.add_user_to_group`),
  although blueprint `schema.json` lists bare codenames: the bare codename is
  refused by the guardian layer (`ValueError: For global permissions, first
  argument must be in format: 'app_label.codename'`, `ak-guardian`,
  `assign_perm`) and the whole blueprint then fails with an unhandled
  exception and is retried for ever.
- **The role is a primary key**, so `!Find [authentik_rbac.role, [name,
  customer-admin]]` (the role is declared in another file, `!KeyOf` does not
  cross files). A role that is not found is `None` and the importer **skips
  the permission without an error**, and the blueprint's hash is recorded as
  applied: the file would stay without the right until it changes. That is why
  `customer-groups.yaml` begins with a `metaapplyblueprint` of "MainBus -
  Customer admins" (`required: true`), like the providers apply their flows
  first; `mainbus test` checks it.
- **Entries add, and never remove.** A permission deleted from the file, or
  added by hand in the admin interface, stays on the object: a blueprint
  permission, once applied, is not removed by deleting it from the file.
  Taking one away is done in the admin interface (the group's or the role's Permissions tab), and the invariant alerts do not see a permission
  change (https://docs.hardstaq.com/mainbus/alerts.html). The same holds for the role's global permissions
  (above).

What authentik asks for: the group's `add_user` and
`remove_user` actions (`POST /api/v3/core/groups/<pk>/add_user/`) ask for
`add_user_to_group` and `remove_user_from_group`, globally or on the object
(`authentik/core/api/groups.py`); the user to add must be visible to the
caller (`view_user`, which the role holds globally); everything else on a
group, a rename, attributes, parents, the member list through PATCH, delete,
asks for `change_group` or `delete_group`. Neither of the three groups is a
superuser group, so authentik's superuser check on adding a member
(`enable_group_superuser`) never applies to them, and the role cannot create a
superuser group (`validate_is_superuser`).

**What the role can do on groups.** After the blueprint applied, the role's
object permissions are exactly the six above. A user holding only the role (a
member of `customer-admins`) adds and removes members of `customer-developers`,
`customer-viewers` and `mainbus-vpn-users` (204); the same on `mainbus-admins`,
`mainbus-viewers` and `customer-admins`, and a rename, attributes, parents, the
member list, `is_superuser` and DELETE of a declared group, answer 403. The
metaapplyblueprint entry makes the order in which the other blueprints run not
matter.

**Check by hand, in a browser,** when you change authentik's version or these
blueprints: a customer admin's add and remove from the group's page ("Add
existing user"), without an alert, and the groups in the token after a sign-in.

**The invariant alert** (blueprints/authentik-alerts.yaml, https://docs.hardstaq.com/mainbus/alerts.html)
watches every change of **any group, whatever its name,** by anyone but the
operator (a customer admin
creates no group and holds `change_group` on none, so a group created,
deleted or changed by a non-operator is an anomaly in itself). There is
one exception, for the groups the customer admin fills: a **member change of
`mainbus-vpn-users`, or of a `customer-*` group but `customer-admins`, by a holder
of the role `customer-admin`**. authentik records
such a change as a `model_updated` event of the group, the same event as a
rename or a change of parents, so the policy reads the request in the event: `POST
/api/v3/core/groups/<pk>/add_user/` or `/remove_user/`, on the group the event
names, by a user who holds the role and is no superuser. Every other change
still fires: a rename, attributes, parents (the event of a change of parents is
the same as a rename's: every non-member change fires), delete, the member list through
PATCH, any new group, every change of `mainbus-admins`, `mainbus-viewers` and
`customer-admins` whatever the actor and the request, a member change by anyone
else, an actor that cannot be looked up. (Putting a person in `mainbus-vpn-users` from the user's page
is not alerted: the user's own change is quiet unless it holds a privileged
group. At the **first real onboarding**, check that the user's page records the
tick as the group's own `add_user` request; if it saves the user with a PATCH,
the exception does not apply and every onboarding fires the critical alert: it
fails closed, but noisily, and the policy then needs that request too.) `tests/alerts/test_authentik_events.py` runs the policy against fake
events of both sides.

**What this does not change.** A customer admin can already put any user it
created into any non-superuser group from the user's side (`validate_groups`
checks superuser ancestry only; `change_user` on what it created), the
documented concession (ADR-0024): a `POST /api/v3/core/users/` with
`groups=[mainbus-admins]` or `[mainbus-viewers]` succeeds, and the alert fires
when that makes a user hold `mainbus-admins`. The member rights add no such path
for people it did not create. The role also **removes** any user it can see
from `mainbus-vpn-users` without an alert (the exception), which cuts that
person's password manager access and, once the leavers job is out of its dry run
([platform/vpn-leavers](../vpn-leavers/README.md), "First run"),
their VPN peer: the same trust as adding, in the other direction. **The other
silent way, a group with a privileged parent, is closed**
("Customer admins create no groups", above): the global `add_group` that would let a
customer admin create a group with `parents` set to `mainbus-vpn-users`,
`mainbus-admins` or `customer-admins` and any existing users as members
(`GroupSerializer.validate_users` returns early when it creates a group, and
`validate_parents` checks superuser ancestry only) is not held, and the
alert fires on any group a non-operator creates or changes. Such a membership
would open wg-portal and Vaultwarden. What remains
of the user's side is in the table of that section. The groups claim
drops `mainbus-*` for everyone but the operator, so
`customer-developers` and `customer-viewers` pass as they are
(`tests/customer_layer/test_claims.py` runs both).

**Before you apply it to an existing installation,** look in authentik (Directory,
Groups) for a hand-made group already called `customer-developers` or
`customer-viewers`: the blueprint identifies by name, so it would adopt it
with its members and whatever rights it already has. Rename or delete it first.

**Rollback:** empty the groups (members are not in Git), and remove the
permissions in the UI if the rights must go as well; deleting the blueprint
file or its entries does not remove them.

**Without these permissions** the
operator fills the two groups (and `mainbus-vpn-users`) from the group's page,
and a customer admin adds the people it created from the user's page, where it
already may (`change_user`): leave the entries out of
`customer-groups.yaml` (the groups stay) and take the permissions off in the
UI; the alert's exception then never matches.

### Service accounts

No human authentik user is created by automation; MainBus's own jobs may have a
service account declared by blueprint, with the least permission (ADR-0024,
"Service accounts for MainBus's own jobs"). There are two:
`mainbus-vpn-leavers` ([blueprints/vpn-leavers.yaml](blueprints/vpn-leavers.yaml),
[platform/vpn-leavers](../vpn-leavers/README.md), "authentik's token"), and
`mainbus-tenant-settings` ([blueprints/tenant-settings.yaml](blueprints/tenant-settings.yaml),
above, "Tenant settings").

| | |
|---|---|
| User | type `service_account`: authentik stores an unusable password when none is given (`UserSerializer._ensure_password_not_empty`, `authentik/core/api/users.py`) and refuses the user interface to it (`authentik/core/views/interface.py`); path `goauthentik.io/service-accounts`, as authentik's own "Create service account" (`USER_PATH_SERVICE_ACCOUNT`, `authentik/core/models.py`); `groups: []` |
| Permission | a role of its own, named after the account, held by the user directly (`User.roles`), never by a group; `mainbus test` holds each role to the exact list in `SERVICE_ACCOUNTS` (`tests/render/validate.py`): `view_user` and `view_group` for vpn-leavers, `view_system_settings` and `edit_system_settings` for tenant settings, and refuses on any service account what makes an administrator (writing users, groups, memberships, roles or tokens, impersonation, superuser, flows, brands, blueprints, certificates, the admin interface) |
| Token | intent `api`, owned by the account, key from the worker's environment |
| Drift | the blueprint sets type, path, groups and roles on every apply, so a group added by hand or a role removed is reverted within the hour. Not reverted: a permission added to the role by hand (a role entry only adds), a password set by hand, deactivation (the kill switch: authentik refuses an inactive user's token, `authentik/api/authentication.py`) |

A role entry names its permissions as `app.codename`, and 2026.11 assigns exactly
that and refuses an unknown one
(`authentik/rbac/api/rbac.py`, `PermissionField`). Up to 2026.8,
authentik's `RoleSerializer` kept only the codename and assigned every
permission of that codename, in any app, so `view_group`
also gave Django's own `auth.view_group`: roles made by 2026.8 keep those
rows, since a role entry only adds. They grant nothing: authentik's groups are
`authentik_core.Group`, Django's `Group` has no API, no blueprint model and
no admin site (`excluded_models`, `authentik/blueprints/v1/importer.py`),
and no check in authentik asks for an `auth.` permission. `auth.view_user`
does not exist, since `User` is swapped for `authentik_core.User`
(`AUTH_USER_MODEL`). The rights check therefore tolerates `auth.view_group`
(`GLOBAL_TOLERATED`) without requiring it, and still fails on
`auth.add_group`. The system settings codenames are unique to
`authentik_rbac`.

The rights check (`scripts/authentik_customer_rights.py`, which `mainbus
smoke` runs) reads every user who is not the operator for a role other than
`customer-admin`. Each service account holds the role named after it, so the
check leaves out exactly that role, for
exactly those two users of type `service_account` (`SERVICE_ACCOUNTS`, which
`mainbus test` pins to the blueprints' list); any other role or group of the
operator layer on them is a FAIL.

Against the customer layer: a customer admin sees the account and can add
it to a group it holds the member right on (`add_user` checks only `view_user` on
the user, `authentik/core/api/groups.py`: `customer-developers`,
`customer-viewers`, `mainbus-vpn-users`, and a group the operator gave it the
right on). The customer gains nothing: it
cannot read the token (a platform Secret), change, reset or impersonate the
account, or create a token for it (`TokenViewSet.perform_create` makes a
non-superuser's token its own, `authentik/core/api/tokens.py`), and the
groups claim does not trust the account's name.

### The groups claim

[blueprints/claims.yaml](blueprints/claims.yaml) (ADR-0024, "Downstream
tools do not trust group names blindly") is the profile scope of every
MainBus provider (grafana, forgejo, headlamp, kubernetes, kubernetes-device,
wg-portal, vaultwarden, mainbus-ui), in
place of authentik's `scope-profile`. It is authentik 2026.8.4's default
expression (`blueprints/system/providers-oauth2.yaml`) with one change: the
`groups` claim carries a `mainbus-*` group only when the user name is one of
the operator's (`akadmin` and the environment's `operator.usernames` in
`environment.yml`, which reach the expression as the Flux variable
`operator_usernames`, comma separated), except `mainbus-vpn-users`, which
is the customer's people's (VPN access, and the password manager) and passes for everyone. Every
other group passes, `customer-developers` and `customer-viewers` among them (no list of customer groups is
kept here, and none is needed). An escalation inside
authentik (a customer admin getting someone into `mainbus-admins`, ADR-0024's
concession) is therefore not Grafana Admin, Forgejo site admin or
cluster-admin.

The list only says whom the tools trust: nothing creates those users, and a
listed name that does not exist gives nothing. That makes one rule of the
installation procedure load-bearing: **the operator's account is created
before the first customer admin, and so is an account for every other name in
the list**, so that no listed user name is ever free for a customer admin to take
(`akadmin` exists from the first start): a user a customer admin made can, once
appointed customer admin, rename itself to a listed name that has no account
("The user side is detected, not closed"), and `mainbus smoke` fails on it.
Matching is
exact (case included); an empty list trusts `akadmin` only.
`tests/customer_layer/test_claims.py` runs the expression against fake users
in `mainbus test`, and `tests/render/validate.py` checks every environment lists
at least one name and that no operator's name is written in the shared code.

Changing the list is a change to the environment's `environment.yml`,
reviewed like any other, and reaches authentik once `mainbus up` has
refreshed the ConfigMap `mainbus-environment` (Flux then reconciles the
blueprints). A token issued before a group change keeps its claims until it
is refreshed (Grafana and Forgejo read the claim at sign-in; Kubernetes at
each token).

### Trust: reaching authentik from the pods

The clients call authentik's token and userinfo endpoints themselves, at
`https://auth.<domain>` through Traefik, whose certificate comes
from `mainbus-ca`. They trust that CA without copying it anywhere:
cert-manager's CA issuer puts the issuing CA into every certificate Secret
as `ca.crt`, so each client's own Ingress certificate Secret (Grafana's
`grafana-tls`) already holds `mainbus-ca` in its namespace, and the pod
mounts only that key. Grafana points `tls_client_ca` at it; Forgejo and
Vaultwarden add the mounted directory to the public roots with
`SSL_CERT_DIR` (Vaultwarden also
reads `/etc/ssl/certs`: `SSL_CERT_FILE` would replace the public roots). Each
declares that certificate in `certificate/` and applies it before the pod.

Considered and not used: **trust-manager** (one more service to run and
upgrade, ADR-0008's service budget, for something the existing Secrets
already provide); **the in-cluster Service** (`authentik-server.mainbus-authentik.svc`,
plain HTTP inside the cluster, so client secrets and tokens cross the pod
network unencrypted, and authentik would build issuer and endpoint URLs from
a host the browser cannot reach); copying the CA from `cert-manager` into
each namespace (a second copy to keep in step).

`auth.<domain>` resolves for pods
too: CoreDNS in the cluster answers the platform's names with `traefik-vpn`'s
address (platform/traefik/coredns-helmchartconfig.yaml).

## Liveness

The probes are written in [helmrelease.yaml](helmrelease.yaml), not left
to the chart, and all four the same way: every 10 s, with
`timeoutSeconds: 10` and `failureThreshold: 6` instead of the chart's 3
and 3 (authentik chart 2026.8.4, `values.yaml`). The startup probes stay
the chart's. Liveness checks only that the process is alive and serving,
readiness checks the database: in a database outage the server pods leave
the Service and come back at the first probe that passes after it, and
nothing restarts, since a restart does not bring the database back and a
CrashLoopBackOff only delays the return.

| Probe | Check | Database |
|---|---|---|
| server liveness | `GET /outpost.goauthentik.io/ping` on port `http`, answered by the Rust front | no |
| server readiness | `GET /-/health/ready/` on port `http` (the chart's) | yes |
| worker liveness | bash's `/dev/tcp` to `127.0.0.1:9000`, any HTTP answer from the Rust supervisor | no |
| worker readiness | `ak healthcheck` (the chart's) | indirectly, below |

**Why the patience.** With 2 web workers per pod busy on CPU (about 0.67 s of
server CPU per password sign-in, "What a sign-in costs" below) a saturated
server answers its probes after more than 3 s. At the chart's 3 s and 3
failures the kubelet kills pods that are saturated, not broken; the load then
lands on whichever comes back and kills it again, and restarting frees
nothing: the replacement starts cold under the same load. So a pod is
restarted only after a minute of missed probes, not 30 s of slow ones.

**Server readiness** needs the same patience. Both pods carry the same load
through the same Service, so when one is too slow to answer its probe in 3 s
the other is too: both leave the Service at once, and Traefik answers 503 to
everyone. `/-/health/ready/` is also the heavier check: it opens a new
database connection on every probe, through the Pooler.

- **Why 6 and not 3.** A busy server can fail 2 probes in a row at a 10 s
  timeout; 3 would leave one probe of margin, and the cost of a false
  alarm is a total outage, as both pods fail it together. 6 is also the
  liveness threshold: one number for both.
- **The cost:** a slow answer
  beats a 503 for everyone. A server that really hangs stays in the
  Service for about a minute instead of 30 s, so half the requests fail
  for that minute; a hung front is restarted at about the same time, a
  hung Django is not (below). A database that is really down fails both
  pods' readiness either way.

**The worker** gets the server's patience, liveness and readiness alike: under
sign-in load it uses 0.6 to 0.9 cores per pod (about 10 notification rule
tasks per sign-in, "What a sign-in costs"), and at 3 s and 3 failures its
probes fail too.

**Liveness without the database.** `/-/health/live/`, the chart's liveness
path, is not used. In authentik 2026.8.4 the Rust front's
`health_live` (`src/server/core.rs`) checks that gunicorn has not exited
and forwards the request to it, and Django's first middleware,
`DefaultTenantMiddleware`, looks the tenant up in the database on
every request. So the endpoint itself needs the database: with the Pooler
paused or the database down each probe waits in PgBouncer's queue past the 10 s
timeout, or fails after its `query_wait_timeout` of 30 s
(platform/db/pooler-authentik.yaml), and the kubelet restarts both server pods.
2026.11 answers `/-/health/live/` in its first middleware,
`LivenessMiddleware`, without the database, but it still goes through a web
worker, so the ping below stays.

The server's liveness is the embedded outpost's ping, a route of the
Rust front itself (`src/server/mod.rs`, `build_router`: 204, before any
forwarding to gunicorn), so it needs neither Django nor the database. It
exists while the embedded outpost is on (authentik's default,
`outposts.disable_embedded_outpost: false`); `mainbus test` checks that nothing
turns it off. What it restarts:

- **Restarted:** a front that does not answer HTTP for 6 probes, a
  minute (a wedged process); gunicorn exiting, which the front checks
  every 5 s and exits on (`watch_server`), so the container ends without a
  probe; an OOM kill.
- **Not restarted:** a pod whose Django cannot answer, whatever the
  reason: a database outage, a saturated pod, or
  every web worker hung. Readiness takes such a pod out of the Service,
  `MainBusAuthentikInterrupted`, `MainBusAuthentikDown` and
  `MainBusAuthentikDegraded` (a pod short for 5 minutes) see it, and
  gunicorn itself replaces a web worker that misses its heartbeat for 30
  s (`timeout` in `lifecycle/gunicorn.conf.py`), inside the pod. A gunicorn
  master hung but not exited stays out of the Service until someone
  deletes the pod.

**The worker's liveness.** `ak healthcheck` (`src/healthcheck.rs`) asks the worker's
Rust supervisor for `/-/health/live/` over its socket; the supervisor
(`src/worker/healthcheck.rs`) checks that the Python worker processes run
and asks each for `/-/health/live/`, which their health server
(`lifecycle/worker_process.py`) answers 200 without a query. But that
server is a plain `HTTPServer`, one request at a time, and it also answers
the supervisor's `/-/metrics/`, sent on every scrape (every 30 s,
monitoring/servicemonitors.yaml), which runs authentik's `monitoring_set`
receivers, database queries (`authentik/tasks/signals.py`); the
supervisor holds its lock on the workers meanwhile (`src/worker/mod.rs`).
With the Pooler paused each scrape blocks that server for up to the 30 s
of `query_wait_timeout`, and the next scrape comes 30 s later, so `ak
healthcheck` times out until the database is back. The worker's
liveness therefore asks the supervisor itself on its plain listener
(`127.0.0.1:9000`, authentik's `listen.http`, the chart's worker port
`http`) for a path it has no route for: any HTTP answer, a 404, comes from
the supervisor with no Python and no database. It sees a supervisor
that does not answer; a Python worker process that exits makes the
supervisor exit within 5 s (`watch_workers`). It does not see a Python
worker process that runs but whose health server hangs (a whole
interpreter stuck): no check in this version tells that apart from a
database outage. Readiness stays `ak healthcheck`: the worker serves no
traffic, so its readiness only gates the metrics Service and restarts
nothing.

In a database outage, then, the probes give no reason to restart a pod: the
server pods are unready while it lasts and ready again at the next probe that
passes. After one, `kubectl -n mainbus-authentik get events --field-selector
reason=Unhealthy` should show readiness failures only. A restart loop that this does
not prevent fires `MainBusAuthentikDegraded`
([Alerts](https://docs.hardstaq.com/mainbus/alerts.html)).

## What a sign-in costs

Approximate CPU time per password sign-in, from load tests of authentik 2026.8.4
on the local environment at about 2.5 sign-ins per second:

| Where | CPU s per sign-in | What |
|---|---|---|
| authentik-server | 0.67 | about 11 HTTP requests per sign-in; the password stage 0.139 s (the PBKDF2 hash, "Password hashing" below), the user login stage 0.187 s |
| authentik-worker | 0.52 | about 10 notification rule tasks per sign-in: authentik's 5 default rules and `mainbus-authentik-invariant-changed` fan out on every login event |
| platform database primary | 0.53 | about 1400 commits per sign-in (platform/db/README.md) |
| the Pooler (both PgBouncer pods) | 0.13 | PgBouncer, with a new TLS client connection per request ("Database connections" above) |
| **the stack** | **about 1.85** | |

2026.11 runs all the notification rules of an event in one task instead of one
task per rule, and makes fewer queries per sign-in (upstream's notes: 6 to 10%
more logins per second), so the worker's share should be lower there.

**The ceiling is per Python process.** Each web worker is one Python
process and runs Python on one core at a time (the GIL), however many
request threads it holds. With `web.workers` 2 a server pod uses about 2
cores at most, even while its node has CPU to spare. So a CPU
request above about 2 cores per server pod buys nothing; up to that, a
request near what a sign-in storm uses keeps the node from starving the
pod. In a load test of two such pods no sign-in failed at 2.5 per second
and about a quarter failed at 5 per second. More sign-ins per
second need more web workers (and the connection budget for them,
platform/db/README.md, "How many web workers fit"), more replicas (which
do not fit the role's 80 connections), or fewer notification rule
tasks per sign-in (about 0.5 CPU s of the 1.85).

**The worker's share.** The worker spends nearly as much CPU per sign-in
as the server, after the fact: its 2 pods use 0.6 to 0.9
cores each under a sustained sign-in load, which a request of about 600m per
pod would cover.

**The Pooler's 20 server connections fill when authentik is starved.** Under
twice that load the Pooler holds all 20 of its server connections, most of them
"idle in transaction" in PostgreSQL, with some 200 clients waiting for
more than 1 s.
It is a symptom of the server's CPU, not of a pool too small: a backend
idle in transaction waits for its authentik thread's next query, and with
the web workers at their CPU ceiling that thread waits for a core. In transaction
mode PgBouncer counts such a backend as `sv_active`. A bigger pool alone
adds no CPU. More web workers do need a bigger pool: raise
`default_pool_size` and `max_db_connections` together with
`web.workers` (platform/db/README.md, "How many web workers fit").

## Password hashing

authentik 2026.8.4
pins Django 5.2.17 (`pyproject.toml`) and sets no `PASSWORD_HASHERS`
(`authentik/root/settings.py`), so passwords are Django's default,
PBKDF2-HMAC-SHA256 with 1,000,000 iterations
(`django/contrib/auth/hashers.py`, `PBKDF2PasswordHasher`). Django rehashes
a stored password at the current count on the next successful login, and
spends the missing iterations on a failed one (`harden_runtime`), so an
upgrade that raises the count rewrites hashes as people sign in.

authentik's configuration has no key for it. Its settings do import a
module `data.user_settings` when one exists (`_update_settings` in the same
file), which could override `PASSWORD_HASHERS`; that is an undocumented
hook, and MainBus does not use it.

One hash costs about 0.11 s of CPU (`hashlib.pbkdf2_hmac`, 1,000,000
iterations, on a workstation); the whole password stage takes about 0.14 s of a
sign-in's 0.67 CPU s in the server and about 1.85 CPU s across the stack ("What a
sign-in costs" above). So
the hash is about a fifth of the server's share and under a tenth of the
whole: the flow executor, policies, sessions, the worker's notification
rule tasks and the database are the rest, and lowering the hash cost would
buy little capacity. It
would cost what the iterations are for: a stolen database (a backup, a
replica's volume) is cracked offline in proportion to them; OWASP's
advice for PBKDF2-HMAC-SHA256 is 600,000 or more.

## Configuration choices

- **No Redis, no bundled PostgreSQL.** authentik 2026.8 keeps cache, tasks,
  sessions and WebSockets in PostgreSQL (since 2025.10, about 50% more
  database connections than with Redis). The chart's only database
  dependency, the Bitnami PostgreSQL subchart, is disabled.
- **No phone-home** (architecture.md, "the customer can leave"): error
  reporting off (it is opt-in), update check off
  (`disable_update_check`), startup analytics off
  (`disable_startup_analytics`), Gravatar off (`avatars: initials`); the
  list of outbound connections is authentik's air-gapped guide. GeoIP: no
  MaxMind account and no update sidecar; since 2026.11 the image itself
  bundles the free DB-IP Lite City and ASN databases at the chart's default
  paths, so events and GeoIP policies get a location and an ASN by a lookup
  inside the pod, with no network call (CC BY 4.0 data, https://docs.hardstaq.com/mainbus/licences.html;
  "2026.11" above).
- **No Kubernetes API access.** No service account from the chart (its
  subchart grants read-write on Secrets, Deployments and Ingresses in the
  namespace for managed outposts), outpost discovery off, and the pods run
  as `default` without a token. The embedded outpost inside the server
  still works. An LDAP outpost would need this back.
- **Two servers, two workers** (ADR-0032, https://docs.hardstaq.com/mainbus/replication.html). Server
  and worker are stateless (everything is in PostgreSQL, which the platform database
  runs with three instances), so this needs no new service:
  `server.replicas: 2` and `worker.replicas: 2`, `server.pdb` and
  `worker.pdb` with `minAvailable: 1`, and a required topology spread one
  per node (maxSkew 1 by hostname, pods of the same revision only,
  cordoned and failed nodes left out). Limits 1 GiB each (room for the
  worker memory growth ADR-0008 asks to watch), no CPU limit (about 1.85
  CPU s per password sign-in across the stack, "What a sign-in costs");
  requests below ("Requests"). More direct connections to the platform
  database, counted in its connection budget (platform/db/README.md,
  "authentik's bound").
- **Requests** for the average load of 50 people, from load tests on Hetzner
  Cloud: the server 400m and 768 MiB per
  pod (under 300 people it uses up to 1.6 cores; its working
  set is about 760 MiB), the worker 150m and 384 MiB (the estimate is 200m to
  240m; 150m so a small local environment can still drain a node,
  https://docs.hardstaq.com/mainbus/environments.html#the-kubelet-section; its tasks run after the sign-in
  has answered). A request is what the scheduler places by and what the
  CPU is shared by under contention: with a low request the sign-in path loses
  the CPU on a busy node to the database and the customers' own workloads.
  Not for 300 people: a company of 300 sizes its installation with
  `mainbus sizing`.
- **Placement.** The server prefers a node without the platform
  database's primary: a soft pod anti-affinity (`preferredDuringScheduling`,
  weight 100, by hostname) against the pods of `mainbus-db` with
  `cnpg.io/cluster: platform` and `cnpg.io/instanceRole: primary`, next to
  the chart's own soft spread of the servers (a `server.affinity` replaces
  the chart's preset, so the preset is written out). A server, a worker, a
  pooler and the primary on one node with busy customer databases saturate it
  and slow every sign-in, while the other
  nodes have room. Requests alone cannot
  separate them: CloudNativePG gives every instance the same request, so
  the primary's node looks like the others to the scheduler. Soft, not
  required, for three reasons: with a node drained the required spread
  puts one server on each node left, one of them the primary's; the
  primary moves at a switchover or failover while the server stays (the
  rule is read at scheduling only); and on shared vCPU (CPX) a node's
  neighbours on the host take CPU that no rule sees, so a hard rule would
  buy a Pending pod, not a guarantee. With one database instance per
  node (three instances on three nodes) the servers sit on the replicas'
  nodes, so every switchover or failover puts the new primary next to a
  server, not just possibly; and any change to the Cluster's pods (a
  request, the image, a parameter that needs a restart) ends in a
  switchover (`primaryUpdateMethod: switchover`). After one, once
  `kubectl -n mainbus-db get cluster platform` shows "Cluster in healthy
  state" and the new primary, `kubectl -n mainbus-authentik rollout
  restart deploy/authentik-server` places both servers again, one at a
  time. Forgejo keeps off the primary the same way
  (platform/forgejo/README.md, "Placement").
- **Hardened pods:** non-root (UID 1000, the image's user), no privilege
  escalation, all capabilities dropped, RuntimeDefault seccomp. The root
  file system stays writable.
- **No uploads.** The chart mounts no volume for `/data`; icons and
  backgrounds uploaded in the UI would be lost on restart. The branding
  files come from a ConfigMap instead (above, "Branding").
- **Mail** through the Mail Relay ([platform/mail-relay](../mail-relay/README.md),
  ADR-0018): the global email settings (`authentik.email`, rendered as
  `AUTHENTIK_EMAIL__*`) point at `mail-relay.mainbus-mail-relay.svc:587`, no TLS, no
  credentials, the environment's sender. [blueprints/recovery.yaml](blueprints/recovery.yaml)
  adds authentik's example recovery flow with its email stage on those
  settings, sets it as the default brand's recovery flow and links it from
  the login page ("Forgot username or password?"). **Enrolment** is by the
  administrator: create the user, then **Directory**, **Users**, the user,
  **Send recovery link** (choose the stage `default-recovery-email`): the
  person sets their first password from that mail. There is no
  self-service sign-up flow. Test: send a recovery link to your own user,
  or `ak test_email <address>` in the worker. authentik's own address is set
  from the repository ("Base URL", above). An email stage that does not use
  the global settings cannot bypass the relay: authentik's pods reach TCP
  25, 465, 587 and 2525 only on the relay, so a provider's host there times out
  (see
  [../mail-relay/README.md#smtp-egress](../mail-relay/README.md#smtp-egress)).
- **Trusted proxies:** authentik 2026.8 honours `X-Forwarded-*` only from
  `listen.trusted_proxy_cidrs`, whose default includes `10.0.0.0/8` and so
  the pod network (`10.42.0.0/16`) Traefik connects from.
- **Metrics** need no authentication on port 9300, which is not on the
  Ingress. Alloy scrapes the two ServiceMonitors (`monitoring/`)
  cluster-wide; they reference no Secret, so the Secret RBAC caveat of
  the monitoring stack does not apply.
  The chart's alerting rules are off (`prometheus.rules.enabled: false`);
  MainBus's own are in platform/monitoring-alerts.

## Under load: what to read

Grafana, folder MainBus, **authentik under load** (`authentik-load.json`,
written by `scripts/dashboard-authentik-load.py`; why it is ours:
[platform/monitoring-metrics/README.md](../monitoring-metrics/README.md),
"Dashboards"). One screen, one series per pod, read top to bottom:

| Row | Panels | It is this when |
|---|---|---|
| Top | Server pods ready, restarts, liveness and readiness failures, Pooler clients waiting and max wait (peaks over the range) | Liveness failures then a restart: the kubelet killed a busy pod. Clients waiting above 0: the pool made requests wait |
| Requests | Requests by view, p95 by view, p50/p95/p99 of one view (variables Views and Latency view), responses by status | Which view slows first: the flow executor (identification, password), OAuth2 authorize, token, userinfo, `health-live` |
| Inside the server | Requests in Django against web workers (Little's law against `authentik_admin_workers`), the Rust front's time to Django's answer, flow stage p95, flow planning and policy p95 | Front time far above the view's own: requests queue for a worker. Password stage high with CPU at the worker line: hashing on CPU. Policies high: a policy, not the database |
| Database from Django | Query p95 and executes by alias (`default` through the Pooler, `direct` to the primary), new connections and errors, the platform database's CPU | Query p95 up on `default` only, Pooler waiting up: the pool. Up on both with the primary's CPU high: Postgres |
| Pooler | Clients waiting and active, max and mean wait (`maxwait` plus `maxwait_us`), server connections active, idle and open against `max_db_connections` (from `platform/db/pooler-authentik.yaml`), backends of `authentik` by state against `max_connections` | Server connections at the line, none idle and clients waiting: the 10 per pod are full. With the server's CPU at its ceiling and the backends "idle in transaction", that is the CPU, not the pool ("What a sign-in costs") |
| Pods | CPU against request and against one core per web worker, throttling and node CPU busy, memory against request and limit, restarts and failed probes | CPU flat at the worker line: the server is CPU-bound by its workers. Node busy near 100%: the node starves it. No throttling series while no CPU limit is set (the default) |
| Scrapes | Scrape duration of the server and worker targets against the ServiceMonitors' `scrapeTimeout` (from `monitoring/servicemonitors.yaml`) | At the line: the scrape timed out, and the authentik and Django panels have a gap there |

**Blind spots.** The server's own metrics go blank
when it is needed most: under heavy load a scrape of port 9300 takes 7 to 10 s,
and a container that restarts gives none, so every Django and flow panel has
gaps exactly then. Both ServiceMonitors therefore wait 20 s, two thirds of the 30 s interval
(`monitoring/`), and the Scrapes row shows when a scrape still fails and
leaves a gap. The panels from the kubelet, cAdvisor,
kube-state-metrics, the Pooler and the database come from other processes
and keep drawing; the Pooler's mean waiting comes from a counter, so it
also covers a missed scrape. The flow, policy and plan histograms end at
10 s (a p95 of 10 means 10 s or more); Django's at 75 s.

**The Pooler's counters** can be read without a scrape, through the API server
(`kubectl get --raw /api/v1/namespaces/mainbus-db/pods/<pod>:9127/proxy/metrics`):
`cnpg_pgbouncer_stats_total_wait_time` for the authentik database is the client
waiting since the pod started (at idle the average wait is 0), and `cl_waiting`
and `maxwait` are the queue at that moment. What a full Pooler means is in "What
a sign-in costs".

## Operating

```sh
kubectl -n mainbus-authentik get helmrelease,pod,svc,ingress,servicemonitor
kubectl -n mainbus-authentik logs deploy/authentik-server
kubectl -n mainbus-authentik logs deploy/authentik-worker | grep -i blueprint   # discovery, apply errors
kubectl -n mainbus-authentik exec deploy/authentik-worker -- ak apply_blueprint /blueprints/mounted/cm-authentik-blueprints/grafana.yaml
curl -s https://auth.<domain>/application/o/grafana/.well-known/openid-configuration --cacert <mainbus-ca>
```

## Limits

- **Groups per team:** the customer's groups are `customer-admins`,
  `customer-developers` and `customer-viewers`; the operator makes any other on
  request ("Customer admins create no groups").
- **Restoring the database needs the same `secret-key`.** The database is
  backed up with the platform database's (WAL archiving and daily base backups to the
  backup store, ADR-0031; https://docs.hardstaq.com/mainbus/backups.html).
  Rehearse a restore, a sign-in included, before you depend on it.
- **Users changing their e-mail address in authentik** (the system setting
  `default_user_change_email`, and the attribute
  `goauthentik.io/user/can-change-email` on a brand, a group or a user, which
  overrides it): the setting is off by authentik's default and is not
  pinned by the tenant settings Job; neither is watched, so leave both off. Vaultwarden's e-mail
  claim depends on both and fails closed; wg-portal's identifier is the address and does not
  ([platform/wg-portal/README.md](../wg-portal/README.md)).
- The connection to the platform database is encrypted, not verified against
  its CA (`sslmode=require`).
- The Avatars setting is the one setting not in Git after the first start.
- **authentik's bundled blueprint "Default - Out-of-box-experience flow" may
  show the status `error`.** MainBus does not
  use the flow it builds (`initial-setup`, the first admin's setup):
  akadmin comes from the bootstrap variables, so no setup flow runs
  (above, "Break-glass" and "Base URL"), and none of
  [blueprints/](blueprints) refers to that flow or its stages.
- **No alert watches a blueprint's status.** After an upgrade or a change of a
  blueprint, look at Admin, System, Blueprints: a MainBus blueprint in `error`
  is not applied. The worker's log has the reason ("Operating").

## Dashboards

[authentik.json](../monitoring-metrics/dashboards/authentik.json) (authentik's own, vendored) and [authentik-load.json](../monitoring-metrics/dashboards/authentik-load.json) (MainBus's own, "Under load: what to read" above), in Grafana's folder MainBus ([monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards").
