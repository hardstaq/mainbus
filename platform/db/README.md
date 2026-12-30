# Platform database

The one shared PostgreSQL cluster of the platform (ADR-0010), run by
CloudNativePG.

| | |
|---|---|
| Operator | CloudNativePG 1.30.3, chart `cloudnative-pg` 0.29.2 with the image pinned in its values (no chart carries 1.30.3), in `cnpg-system` ([platform/cnpg](../cnpg)) |
| Cluster | `Cluster/platform` in namespace `mainbus-db`, 3 instances |
| PostgreSQL | 18.7, image `ghcr.io/cloudnative-pg/postgresql:18.7-standard-trixie`, pinned by digest |
| Read-write service | `platform-rw.mainbus-db.svc:5432` (always the primary) |
| Read-only services | `platform-ro` (replicas only), `platform-r` (any instance) |
| Flux Kustomizations | `cnpg` (operator, CRDs), then `db` (this directory), which depends on `cnpg`, `longhorn`, `namespaces` (the `mainbus-db` namespace, in [platform/namespaces](../namespaces)), and `barman-cloud` (backups, below), not on `backup`; `db-backup` (the base backups) depends on `db`, `barman-cloud` and `backup`; `db-secrets` (role passwords) depends on `namespaces` only |
| Component databases | `forgejo` (Forgejo), `authentik` (authentik), `vaultwarden` (Vaultwarden), `wgportal` (wg-portal), `grafana` (Grafana) |
| Connection pool | `Pooler/platform-pooler-authentik` (PgBouncer, transaction mode), authentik's only; every client's bound is in [Connection budget](#connection-budget) |

Versions come from [the release file](../../releases)
(`db`), and `mainbus test` fails if the Cluster's image drifts from it.

## What it provides

- Three instances on three nodes (required pod anti-affinity), one
  primary and two streaming replicas, automatic failover, switchover instead
  of a primary restart on updates, data and WAL on separate Longhorn volumes.
- Continuous WAL archiving and a daily base backup, encrypted
  ([Backups](#backups)).
- Metrics of the instances, the Pooler and the operator
  ([Monitoring](#monitoring)).
- One database and one role per component
  ([Adding a component's database](#adding-a-components-database)).

## Sizing

The memory and the volumes are the environment's: `db.memory_mib`,
`db.volume_gib` and `db.wal_gib` in `environment.yml`, which reach
[cluster.yaml](cluster.yaml) as the Flux variables `db_memory`,
`db_shared_buffers` (a quarter of the memory, derived),
`db_effective_cache_size` (half of it, derived), `db_volume` and
`db_wal_volume` ([Environments](https://docs.hardstaq.com/mainbus/environments.html#the-db-section), "The
db section"). The CPU request is a code default in `cluster.yaml`, which an
environment overrides as `sizing.db.postgres` (requests.cpu only; the
memory is `db.memory_mib`), like the Pooler (`sizing.db.pooler-authentik`)
and the Barman Cloud sidecar (`sizing.db.plugin-barman-cloud`)
([platform/sizing.md](../sizing.md)). The values below are those of a
local environment of 36 GiB and 12 vCPU, not a recommendation for a
customer installation:

| Per instance | Value | Why |
|---|---|---|
| CPU | request 350m, no limit | An estimate for the average load of 50 people (330m to 360m); under a 300-person load test the primary used up to 1.7 cores. Every instance gets the primary's request, so the scheduler cannot tell the primary's node by it; authentik's server keeps off that node by a soft anti-affinity (platform/authentik/README.md, "Placement"). No limit avoids CFS throttling on bursts |
| Memory | request = limit = 1 GiB | Requests equal limits so an instance is never OOM-killed for using what it was promised. Enough for authentik, Forgejo and Vaultwarden with a few users, not for every connection busy at once: a customer installation takes 3072 ("Memory per connection" below) |
| `shared_buffers` | 256 MB | A quarter of the memory limit, the usual starting point |
| `effective_cache_size` | 512 MB | Half of the memory limit, a planner hint |
| `work_mem` | 4 MB | PostgreSQL's default, written down: the memory is sized on it |
| Data volume | 5 GiB | Platform metadata (identity, Git metadata, vault entries) is small; grows online |
| WAL volume | 2 GiB | Keeps a WAL build-up from filling the data volume |

Total: 1050m CPU and 3 GiB requested. Longhorn replicates every volume
`storage.replicas` times (ADR-0015: three by default, two in the local
environment), so there the 21 GiB of PVCs schedule 42 GiB of Longhorn
replicas, about 20% of what three 100 GiB data disks can schedule with
Longhorn's default 30% reservation (63 GiB, about 30%, with three replicas).
See the storage note below.

To grow a volume, raise `db.volume_gib` or `db.wal_gib` in the environment's
`environment.yml` and run `mainbus up -e <env>` (it refreshes the ConfigMap),
then push the environment repository:
Longhorn expands online and `resizeInUseVolumes: true` lets CloudNativePG
resize PVCs in use. Shrinking is not possible: never lower either value. A
new `db.memory_mib` restarts the instances one at a time, the primary last
by switchover.

## Connection budget

`max_connections` is 170 in [cluster.yaml](cluster.yaml) (PostgreSQL's
default, 100, does not hold the clients below), and every client has a
bound: its own pool, and a `connectionLimit` on its role that PostgreSQL
enforces. `mainbus test` (validate.py, "Connection budget") derives
authentik's bound from its HelmRelease and Pooler, sums the limits,
CloudNativePG's own connections and the superuser reserve, and fails unless
they fit in `max_connections` with 5 to spare (ADR-0010).

| Client | Limit | Its own bound |
|---|---|---|
| `authentik` | 80 | 77, below ("authentik's bound"): 20 through its Pooler, 30 direct, 17 for a rolling update, 10 for request threads |
| `forgejo` | 12 | `MAX_OPEN_CONNS` 10, `MAX_IDLE_CONNS` 2 ([platform/forgejo](../forgejo/helmrelease.yaml)) |
| `vaultwarden` | 11 | `DATABASE_MAX_CONNS` 10, its default written down ([platform/vaultwarden](../vaultwarden/deployment.yaml)) |
| `wgportal` | 5 | none: wg-portal 2.4.0 sets no pool for PostgreSQL (`internal/adapters/database.go`), so the role's limit is its bound; it uses 2 |
| `grafana` | 22 | 20, below ("Grafana's bound"): two pools of `max_open_conn` 5 per pod, 2 pods and no surge pod, plus 2 for a hand-run `grafana cli` |
| `streaming_replica` | 3 | CloudNativePG: two replicas, one more while a replica joins. An overcount kept as margin: since PostgreSQL 12 a walsender takes no `max_connections` slot |
| `cnpg_pooler_pgbouncer` | 20 | CloudNativePG's auth_query: each PgBouncer runs it through an ordinary pool for the auth database, up to `default_pool_size` and `max_db_connections` (10) per instance, 2 instances |
| `postgres` | 5 | CloudNativePG: instance manager, metrics exporter, base backups (superuser, so no role limit applies) |
| `superuser_reserved_connections` | 3 | PostgreSQL's default: only a superuser can take these |
| (free) | 9 | a hand-run psql, anything not counted above |
| `max_connections` | 170 | |

The first five are enforced: a client past its limit gets "too many
connections for role" and the others keep their slots. The three
CloudNativePG rows are budgeted from how the operator works, not enforced
by us.

**authentik's bound.** From authentik 2026.8.4's source (tag
`version/2026.8.4`), with its defaults (`web.workers` 2, the environment's
`authentik.web_workers` when set; `worker.processes` 1 and
`worker.threads` 2, written in the HelmRelease) and the chart's rolling
update (25%: on 2 replicas one extra pod, none unavailable):

| Term | | How |
|---|---|---|
| authentik pooled | 20 | the Pooler's server connections: 2 instances x `max_db_connections` 10. The web workers' request threads and the Rust server's own pool of 4 (`packages/ak-common/src/db.rs`, on `postgresql.host`) are PgBouncer clients, not backends |
| authentik server pod | 10 | direct, per server pod: per web worker process the channel layer's pool (psycopg `AsyncConnectionPool`, `max_size` 4, hard-coded in `django_channels_postgres/layer.py`) and its receiver's `LISTEN`: 2 x (4 + 1) |
| authentik worker pod | 5 | direct, per worker pod: per worker process the broker consumer's `LISTEN` and advisory-lock connections and its own thread's (the scheduler's lock), and one per worker thread (advisory locks, `group_send_blocking`): 1 x (3 + 2). The worker never opens the channel layer's async pool |
| authentik direct | 30 | 2 server pods x 10, 2 worker pods x 5 |
| authentik surge | 17 | a rolling update: one extra server pod (10) and one extra worker pod (5) at once, each also holding the start-up migration lock (1) |
| authentik requests | 10 | an allowance: a request thread that calls `group_send_blocking` (on every sign-out, `authentik/providers/rac/signals.py`) opens its own direct connection, held until the thread is collected (the direct alias is always `CONN_MAX_AGE` None). Nothing upstream bounds them; the role's limit does |
| authentik need | 77 | the sum; the role's limit is 80 |

The Pooler itself never surges (`deploymentStrategy` maxSurge 0,
maxUnavailable 1): a third PgBouncer would add 10 server connections and
its auth pool. Raising `web.workers`, `worker.processes`,
`worker.threads` or the replicas raises the need, and `mainbus test` fails
until the role's limit and `max_connections` follow.

**Grafana's bound.** From Grafana 13.2.4's source (tag `v13.2.4`):
`[database]` `max_open_conn` bounds a pool (unbounded by default: under a
300-person load an unbounded pool reached 211 connections in use), and with
`[database] type` set unified storage opens a second pool from the same
section (`pkg/storage/unified/sql/db/dbimpl/dbimpl.go`, `getEngine`). The
Deployment rolls with `maxSurge` 0, so a rollout never runs a third pod
([platform/monitoring-metrics/helmrelease.yaml](../monitoring-metrics/helmrelease.yaml)).

| Term | | How |
|---|---|---|
| Grafana pools per pod | 2 | the main store and unified storage |
| Grafana connections per pool | 5 | `max_open_conn`; `max_idle_conn` 2, so 4 idle backends per pod at rest |
| Grafana pods | 2 | `replicas` 2, `maxSurge` 0 |
| Grafana cli | 2 | a `grafana cli` run in a pod (an admin password reset) opens its own pool |
| Grafana need | 22 | the sum; the role's limit is 22 |

A request that finds its pool busy waits inside Grafana for a free
connection, it is not refused. `grafana_database_conn_wait_count_total` and
`go_sql_in_use_connections{db_name=~"grafana|unified_storage"}` (Grafana's
own metrics) show whether 5 is short.

**How many web workers fit.** `web.workers` is set per environment
(`authentik.web_workers` in environment.yml, 2 when absent;
[Environments](https://docs.hardstaq.com/mainbus/environments.html#the-authentik-section), "The authentik
section"). Each one adds 5 direct connections to every server pod, 15 with
2 replicas and a rolling update's extra pod: the need is 47 + 15 per web
worker (62 for 1, 77 for 2, 92 for 3, 107 for 4). So at most 2 web
workers under the role's limit of 80; and at most 2 within `max_connections`
170 even with that limit raised, since everything else claims 81 slots
(the other four roles 50, CloudNativePG 28, the superuser reserve 3) and
5 stay free, which leaves 84. A third web worker needs the role's limit at
92 and `max_connections` at 178 or more (one restart of every instance,
"Changing a number" below, and more memory per backend: "Memory per
connection"). `mainbus test` judges every environment's value
(validate.py, "Connection budget") and the preflight refuses one above
`mainbus_authentik_web_workers_max` (`ansible/inventory/group_vars/all.yml`,
held equal to the role's limit by `mainbus test`). A third server replica
does not fit either (10 more direct connections, 87).

Within this budget the ceiling is the web workers' CPU: each is one
Python process on one core at a time (the GIL), so 2 web workers give a
server pod about 2 cores at most, and a CPU request above that buys
nothing ([platform/authentik/README.md](../authentik/README.md), "What a
sign-in costs": about 1.85 CPU s per password sign-in across the stack,
0.53 s of it on the primary, measured on a three node installation).

**The pooled 20 under a sign-in storm.** Under a sign-in storm from a cold
start the Pooler held all 20 server connections, most of the backends "idle
in transaction", with up to about 210 clients waiting and more than 1 s of
wait (measured on a three node installation). That is a symptom of authentik
starved of CPU, not of a pool too small: the backends wait for their
authentik threads, which wait for a core. A bigger pool alone adds no CPU.
More web workers do need it: raise `default_pool_size` and
`max_db_connections` in [pooler-authentik.yaml](pooler-authentik.yaml)
together with `web.workers`, and the role's limit and `max_connections`
with them ("Changing a number" below).

The formula above (47 + 15 per web worker) holds with the Pooler in front:
the term per web worker counts direct connections only. The peak under that
load was 42 of the role's 80. To see how they split between direct and
pooled, run `select application_name, client_addr, count(*) from
pg_stat_activity where usename = 'authentik' group by 1, 2` under load.

**Memory per connection.** A slot costs a few hundred bytes of shared
memory until a backend uses it. An open backend costs about 2 to 3 MB of
private memory idle (PostgreSQL's usual figure; more as it caches
authentik's catalog), plus `work_mem` (4 MB) for each
sort or hash while a query runs (`work_mem`, written in
[cluster.yaml](cluster.yaml); a hash may take twice it). The memory is
sized so that every slot busy at once still fits, with a fifth of the
memory to spare for the page cache:

| Per instance, MB | `db.memory_mib` 1024 | 3072 |
|---|---|---|
| `shared_buffers` (a quarter) | 256 | 768 |
| autovacuum, 3 workers x `maintenance_work_mem` 64 MB | 192 | 192 |
| postmaster, auxiliary processes, instance manager, exporter | 100 | 100 |
| 170 backends busy at once, 3 MB + `work_mem` 4 MB each | 1190 | 1190 |
| Sum | 1738, 170% of the memory | 2250, 73% |
| Left for the page cache and second sorts | none | 822 |

So 1024 holds a small load, not the budget: under a sign-in load behind
the pooler (about 70 backends: 20 busy at 7 MB, 50 idle at 3 MB, about
290 MB) it fits. But under a 300-person load the primary reached 96% of its
1 GiB, before Grafana's 22 connections. A primary at its memory limit
thrashes instead of dying (about 1500 major page faults a second, 6.5
cores) until its liveness probe fails and it is replaced ("Node loss and
failover"). 3072 is the smallest whole GiB in which the sum stays under 80%
(0.25 m + 292 + 7 x 170 <= 0.8 m gives m >= 2695), and it leaves room for
more components. At 3072, `max_connections` could reach about 199 within the
same 80% ((0.8 x 3072 - 1060) / 7); `work_mem` 8 MB would not fit (2930 MB,
95%). `effective_cache_size` is half the memory (1536 MB at 3072):
`shared_buffers` plus the cache the backends leave, a planner hint that
allocates nothing (PostgreSQL's default 4 GB can be more than the
container).

A new `db.memory_mib` rolls the instances like `max_connections` does
(replicas first, then a switchover), so both can go in one restart, and
needs the ConfigMap refreshed (`mainbus up` or the `40-flux.yml` playbook).

**Why authentik needs a pooler.** authentik 2026.8.4's web server runs
uvicorn workers (`lifecycle.worker.DjangoUvicornWorker`), which give every
request in flight its own thread and its own database connection, with no
upper bound; authentik's own connection pool is forced off in its code
(`authentik/lib/config.py`, upstream issue 14320). Without a pooler, a
sign-in load of about 300 people that exhausts the primary's CPU slows the
requests (from 0.2 s to 3 s on average), their connections pile up to
`max_connections`, and PostgreSQL refuses new ones, Forgejo's, the metrics
exporter's and replication's included ("remaining connection slots are
reserved", "too many clients"). A role limit alone only turns those into
authentik's own errors. The Pooler
`platform-pooler-authentik` ([pooler-authentik.yaml](pooler-authentik.yaml))
puts PgBouncer in transaction mode in front of the primary: requests over
20 wait in PgBouncer's queue (up to 30 s, `query_wait_timeout`) instead of
opening a backend each.

| Pooler | |
|---|---|
| PgBouncer | 1.26.2, `ghcr.io/cloudnative-pg/pgbouncer`, newer than CloudNativePG 1.30.3's default (1.26.1), pinned by digest in the release file (`db.pgbouncer.image`) |
| Service | `platform-pooler-authentik.mainbus-db.svc:5432`, to `platform-rw` |
| Mode | `transaction`; per instance `default_pool_size` 10, `max_db_connections` 10, no reserve pool, `max_client_conn` 500 |
| Who may connect | `authentik` to the database `authentik`, over TLS (`hostssl`); the pooler's `pg_hba` rejects every other role and database |
| TLS | clients: PgBouncer serves the Cluster's server certificate (CloudNativePG's `client_tls_sslmode = prefer`; authentik asks `require`); to PostgreSQL: `verify-ca` with the Cluster's CA |
| Authentication | CloudNativePG's automatic `auth_query` (the role `cnpg_pooler_pgbouncer`, created by the operator, with a client certificate) |
| Footprint | 2 pods, one per node (required spread, PDB `minAvailable: 1`), 50m CPU and 96Mi requested each (working set about 80 MiB under a 300-person load), 128Mi limit; image 208 MB unpacked (Debian, amd64); RBAC: the operator's per-Pooler Role, `get` and `watch` on this Pooler and the Secrets it names, and its status |

authentik's side ([platform/authentik/helmrelease.yaml](../authentik/helmrelease.yaml)):
`postgresql.host` is the Pooler, `postgresql.use_pgbouncer: true` (no
server-side cursors) with `conn_max_age: 0` (under ASGI each request runs on
a new thread, so client connections to PgBouncer are opened and closed per
request either way: what the pooler bounds is the server connections, which
is what matters), and
`postgresql.direct.host` is `platform-rw`: the task broker's and channel
layer's LISTEN, the session advisory locks and the start-up migration lock
need one backend across calls and go straight to the primary
([platform/authentik/README.md](../authentik/README.md), "Database
connections").

**`idle_in_transaction_session_timeout` is 60 s.** Behind transaction
pooling, a client that opens a transaction and then waits holds one of the
20 server connections for as long as it waits; anywhere else it holds a slot
and its locks. The slowest authentik transaction under the load was 11.5 s
(`cnpg_backends_max_tx_duration_seconds`), so a minute ends only sessions
that are stuck. A break-glass psql left inside `BEGIN` for a minute is ended
too.

**Changing a number.** Raise a pool and its role's limit together, in one
commit; `mainbus test` refuses a pool above its limit or a sum above
`max_connections` minus 5. `max_connections` itself restarts every
instance (CloudNativePG rolls replicas, then switches the primary over) and
costs memory per backend ("Memory per connection" above): raise
`db.memory_mib` with it when the backends that can be open at once no
longer fit.

## Adding a component's database

ADR-0010: **each component gets its own database and its own role, never
shared**, and **every component takes a connection string**. The pattern, for a
component called `<name>` (the software's name, for example `authentik`):

| Object | Where | Name |
|---|---|---|
| Role | entry in `spec.managed.roles` of [cluster.yaml](cluster.yaml) | `<name>` |
| Role password | `Secret` in `mainbus-db`, SOPS-encrypted, per environment: `clusters/<env>/secrets/db/db-<name>.sops.yaml` | `db-<name>` |
| Database | `Database` in `mainbus-db`, in `platform/db/db-<name>.yaml` (no secrets, shared by every environment) | object `platform-<name>`, database `<name>` |
| Connection string | `Secret` in the component's own namespace, SOPS-encrypted, in `clusters/<env>/secrets/<component>/` | the component decides |

Secrets are per environment because each environment has its own age key
([Bootstrap secrets](https://docs.hardstaq.com/mainbus/secrets.html)); `platform/` is shared and never
holds a Secret with values (`mainbus test` enforces it).

[db-forgejo.yaml](db-forgejo.yaml) and [db-authentik.yaml](db-authentik.yaml)
are live, schema-validated instances of `db-<name>.yaml`; the Secrets that go
with them are declared in each environment's `generated_secrets.yml`.

Steps, all in one commit with the component:

1. **Role.** Add to `spec.managed.roles` in `cluster.yaml`:

   ```yaml
   managed:
     roles:
       - name: authentik
         ensure: present
         login: true
         inherit: true
         connectionLimit: 80
         passwordSecret:
           name: db-authentik
   ```

   No `superuser`, `createdb`, `createrole`, `replication` or `bypassrls`:
   the role owns its database and nothing else. `connectionLimit` is never
   -1: the component's pool plus a margin, added to the table in
   [Connection budget](#connection-budget); `mainbus test` checks the sum.

2. **Database.** Copy `db-authentik.yaml` to `platform/db/db-<name>.yaml` and
   list it in [kustomization.yaml](kustomization.yaml). It keeps
   `databaseReclaimPolicy: retain`: deleting the object leaves the data.

3. **Password.** Declare the role's Secret in the code's shared
   `mainbus_generated_secrets`,
   `ansible/inventory/group_vars/hypervisor/generated_secrets.yml`
   (https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets), with `file` relative to
   `clusters/<env>/secrets/`; `mainbus secrets-init -e <env>` creates it,
   encrypted, in each environment's repository:

   ```yaml
   - file: db/db-authentik.sops.yaml
     name: db-authentik
     namespace: mainbus-db
     type: kubernetes.io/basic-auth
     labels:
       cnpg.io/reload: "true"   # a rotated password reaches PostgreSQL without a restart
     data:
       username: {value: authentik}
       password: {generate: password, length: 40}
   ```

   These files are applied by the Flux Kustomization `db-secrets` (path
   `./clusters/<env>/secrets/db`, with decryption), which depends only
   on `namespaces`: the `mainbus-db` namespace lives in
   [platform/namespaces](../namespaces). It must **not** depend on `db`:
   `db` is Ready only once every Database is applied, a Database needs
   its owner role, and CloudNativePG creates the role only once its Secret
   exists. CloudNativePG creates the role as soon as the Secret appears.

4. **The component's side.** The component reads a connection string from a
   Secret in its own namespace (Secrets do not cross namespaces). It holds the
   same password, as a `template` entry of the same declaration, so both are
   generated together and cannot drift
   (`"postgresql://authentik:${mainbus-db/db-authentik/password}@platform-rw.mainbus-db.svc:5432/authentik?sslmode=require"`).
   For example:

   ```
   postgresql://authentik:<password>@platform-rw.mainbus-db.svc:5432/authentik?sslmode=require
   ```

   `sslmode=require` encrypts the connection. `verify-full` also needs the
   cluster's CA (`Secret/platform-ca` in `mainbus-db`) in the component's
   namespace.

5. **Ordering.** The component's Flux Kustomization `dependsOn` `db`.
   `db` reports Ready only once the Cluster is Ready and every Database
   is applied (`healthCheckExprs` in `clusters/<env>/db.yaml`).

Never use the `app` database or `Secret/platform-app`: CloudNativePG creates
them at bootstrap, and no component owns them.

6. **Start order.** The component waits for the database before it starts
   (below).

**Removing a component:** set its role to `ensure: absent` and its Database to
`ensure: absent` only once its data is no longer wanted; until then, remove the
component and leave its database.

**`DatabaseRole`.** CloudNativePG 1.30 added a `DatabaseRole` resource that
lets a role live in its own manifest instead of inside the Cluster spec.
MainBus uses the inline `managed.roles` pattern above.

## Start order

Flux's `dependsOn` orders the first install only. After a cold start (`mainbus
stop`, `mainbus start`) every pod starts at once, and PostgreSQL needs Longhorn
and CloudNativePG first. Without a wait, authentik's server and worker exit
after about 30 s of "PostgreSQL connection failed ... Connection refused" and
restart until the primary is ready, and so does Forgejo's `configure-gitea`
init container.

So **every component with a database here waits for it**: before it starts,
a loop in the component's own image tries a TCP connection to
`platform-rw.mainbus-db.svc:5432` every 2 seconds. The `-rw` Service has an
endpoint only while a primary is ready, so the loop ends when the database
can take connections. It uses bash's `/dev/tcp` (all three images have bash
and `timeout`): no extra image to pin, no RBAC.

| Component | Where the wait runs | Requests |
|---|---|---|
| authentik (server and worker) | init container `wait-for-database`, the chart's `server.initContainers` and `worker.initContainers`, image through `tpl` from `global.image` | 10m CPU, 16Mi; limit 32Mi |
| Forgejo | `initPreScript`: chart 17.3.5 has no extra init containers, so the loop runs at the start of its first init container, `init-directories` | the chart's init container resources, unchanged |
| Vaultwarden | init container `wait-for-database`, the same image as the container | 10m CPU, 16Mi; limit 32Mi |

An init container's requests do not add to the pod's: the scheduler takes the
larger of the init containers and the sum of the containers, so these change
nothing that is scheduled. `mainbus test` checks that every owner of a
`db-*.yaml` Database has the wait, pointing at the host and port it connects
to. A new component adds the same wait.

`mainbus stop` hibernates this Cluster before the VMs power off and `mainbus
start` wakes it ([The local environment](https://docs.hardstaq.com/mainbus/local-environment.html#stop-and-start),
"Stop and start"), so PostgreSQL shuts down cleanly instead of running crash
recovery after every boot.

### Shutdown timing

When an instance pod is deleted, CloudNativePG (1.30.1, `instance.go`,
`TryShuttingDownSmartFast`) issues a CHECKPOINT, then a smart shutdown that
waits up to `smartShutdownTimeout` for every client to disconnect, then a
fast shutdown that ends the remaining sessions. Hibernation deletes the
primary first, then the replicas. The components all connect to
`platform-rw` with pools that never close on their own, so with the upstream
default of 180 s the primary's smart step always runs to its end, and
`mainbus stop` waits about 3 minutes for it; the replicas have no client
sessions and stop at once.

So `cluster.yaml` sets `smartShutdownTimeout: 15`. A fast shutdown is still
clean and checkpointed (no crash recovery at the next start); it only rolls
back open transactions, which the components retry on reconnect. `stopDelay`
stays at its default 1800 s: it is the pod's grace period and must stay above
`smartShutdownTimeout`, or the operator skips the smart step. It is also the
bound of a known upstream defect (cloudnative-pg 11982; present in
CloudNativePG 1.30.1 to 1.30.3): a deleted former primary can hang after
PostgreSQL has stopped cleanly and stay Terminating until the kubelet kills
it at `stopDelay`, 30 minutes. `MainBusDatabasePodStuckTerminating` watches
it, and the runbook is in [Alerts](https://docs.hardstaq.com/mainbus/alerts.html).
A shorter `stopDelay` would bound it but also every legitimate shutdown (on a
starved node the smart step alone can take more than 6 minutes), so the
default stays. Drains in `mainbus maintain` are not affected: a drain of the
primary's node is preceded by a switchover, a fast shutdown bounded by
`switchoverDelay`, and an evicted replica has no clients to wait for.

The wait covers the database, not authentik. Forgejo starts without authentik
([platform/forgejo/README.md](../forgejo/README.md), "While authentik is
down").

## Replica creation

A replica is created from scratch only for a new instance volume: a fresh
`mainbus up`, a scale-up, or an instance whose PVC is gone. `mainbus maintain` and
`mainbus rebuild` do not do it: the instance keeps its Longhorn volumes and
comes back on them ([Node maintenance](https://docs.hardstaq.com/mainbus/maintenance.html#rebuild-a-node),
"Rebuild a node").

The operator then runs a join pod, `platform-<n>-join`, which clones the
primary with `pg_basebackup -D <pgdata> -v -w -d <primary> --waldir <wal>`
(CloudNativePG 1.30.1, `pkg/management/postgres/join.go`, `ClonePgData`).
The arguments are fixed: there is no `--checkpoint=fast` and no field to
add it. `immediateCheckpoint` exists, but only for volume snapshot backups;
the `additionalArgs` that upstream added after 1.30.1 are for bootstrapping
from another cluster, and a join still passes none. A replica can also be
created from a completed VolumeSnapshot Backup; MainBus's are Barman Cloud
plugin backups, so a join here is always `pg_basebackup`.

Without a fast checkpoint the backup starts with a spread checkpoint on the
primary (PostgreSQL 18, `do_pg_backup_start`): the checkpointer sleeps
100 ms after each dirty buffer it writes while it is ahead of schedule, so
the join waits about 0.1 s per dirty buffer, at most
`checkpoint_completion_target` x `checkpoint_timeout` (0.9 x 5 min, 270 s,
the defaults, which MainBus keeps). A `CHECKPOINT` from another session ends
that wait.

On a new installation the first join therefore logs "initiating base backup,
waiting for checkpoint to complete" and can stay there for up to about 4.5
minutes. The `db` health check needs the primary and one replica
(`clusters/<env>/db.yaml`), so only that first join holds authentik, Forgejo,
Vaultwarden, wg-portal and the `mainbus up` step that waits for authentik. The
third instance joins after, while those start; it holds 3 of 3 ready, not the
install. A manual `CHECKPOINT;` on the primary releases a waiting join at
once.

MainBus accepts this wait, once per new installation:

- A lower `checkpoint_timeout` or `checkpoint_completion_target` for the
  whole cluster would cap it, but every checkpoint from then on comes sooner
  or in a burst: more full-page writes, more WAL to archive, more I/O.
- A `mainbus up` step that issues `CHECKPOINT` would need an exec into the
  primary as the superuser (the break-glass path) in a polling loop.
- Upstream, [cloudnative-pg#11728](https://github.com/cloudnative-pg/cloudnative-pg/issues/11728)
  asks for a fast checkpoint on joins; where a release has it, it belongs in
  `cluster.yaml`.

## Node loss and failover

Failover is the operator's work: with the primary's node gone, nothing
promotes a replica until the operator reconciles, and its status keeps
saying healthy until then. The operator also loads the Barman Cloud plugin
at the start of every reconcile and stops there if the plugin does not
answer (CloudNativePG 1.30.1, `cluster_controller.go`, `WithPlugins`). Both
run one replica in `cnpg-system`, so a node that carries the primary and
either of them is the worst case.

Two settings keep that short:

- **Every pod** leaves a lost node after 60 s, not Kubernetes' default 300
  (`rke2_server_pod_eviction_seconds`, API server flags in
  `ansible/roles/rke2_server`).
- **The operator and the plugin** leave it 10 s after NotReady, by their
  own tolerations ([platform/cnpg](../cnpg/helmrelease.yaml),
  [platform/barman-cloud](../barman-cloud/helmrelease.yaml)).

Measured on a three node installation, under a write load, with the node that
ran the primary and the operator killed: the node is NotReady after about
45 s, a new primary accepts writes after about 1 min 45 s, and no
acknowledged write was lost. The tools behind it answer 503 for 1 min 15 s to
2 min 15 s. With Kubernetes' default tolerations the same takes about 7
minutes, and authentik about 10 (restart back-off).

A second operator replica (the chart has leader election) would cost another
50m CPU and 128Mi requested, and failover would still wait for the plugin,
which cannot run two (its gRPC server serves only on its leader, behind one
Service). Tolerations cost nothing and cover both.

### A primary that hangs instead of dying

A primary that thrashes at its memory limit ("Memory per connection") is not
killed: its liveness probe fails (the isolation check's 1 s timeouts), and the
operator starts the failover but waits: "Waiting for all WAL receivers to be
down to elect a new primary". Both replicas keep their WAL receivers up,
connected to walsenders of a primary that is still shutting down, and the only
bound on that shutdown is the pod's grace period, `stopDelay` 1800 s. The
instance manager's own steps slip under starvation: a smart step of 15 s took
more than 6 minutes on a starved node, and the platform was about 10 minutes
without a primary.

So the bound comes from the kubelet:
`probes.liveness.terminationGracePeriodSeconds: 30` in
[cluster.yaml](cluster.yaml). A liveness restart then gives the smart step
its 15 s and the fast one 15 s, then SIGKILL, which closes the walsenders
and lets the operator promote. By these settings, an estimate: about 30 s of
failed probes (3 x 10 s), 30 s of grace, a few seconds of promotion, about
75 s. A deleted pod (drain, hibernation) keeps `stopDelay`, and a drain
still switches over first. Left at their defaults: `failoverDelay` 0
(failover starts at once), `switchoverDelay` 3600 (a planned switchover of a
thrashing primary can still wait; drains are run by hand and can be
stopped), and the probes' period and threshold (CloudNativePG's 10 s and 3).

The cost is a node loss's: a primary killed before it archived its last
WAL leaves those segments out of the archive (the promoted replica
archives only its new timeline), so recovery to a point inside that window
may fail. After such a failover, take a base backup at once (a `Backup`
with `method: plugin`, as after a restore in
[Backups and restore](https://docs.hardstaq.com/mainbus/backups.html#restore), "Restore"), or accept the window
until the daily one. Then fix the memory ("Memory per connection").

## Backups

Continuous, to the backup store (ADR-0010,
ADR-0031,
[Backups and restore](https://docs.hardstaq.com/mainbus/backups.html)), through the **Barman
Cloud plugin** ([platform/barman-cloud](../barman-cloud), chart 0.9.0,
plugin v0.16.0, in `cnpg-system`): in-tree Barman Cloud
(`spec.backup.barmanObjectStore`) is deprecated and removed in
CloudNativePG 1.32, and the `standard` image does not carry the Barman
tools. The Kustomize component [backup/](backup), listed in
[kustomization.yaml](kustomization.yaml):

- **ObjectStore `backup`**: `s3://db/` on the encrypting gateway
  `http://backup-gateway.mainbus-backup.svc:8080`, which encrypts before
  anything leaves the cluster; the gateway's key from the Secret
  `backup-s3` (generated, applied by `backup-secrets`); WAL and
  base backups gzip-compressed; `retentionPolicy` the environment's
  `backups.db_days` (Flux `backup_db_retention`; seven days of point in
  time recovery in the libvirt sample). No `encryption` key: that is S3
  server side encryption.
- **The Cluster's WAL archiver** is the plugin (`cluster-archive.yaml`),
  under the server name `platform-${backup_cluster_id}`: the first
  eight characters of kube-system's UID, which the `flux` role publishes. A
  new cluster never archives into the history of the one before it.
- **ScheduledBackup `platform-daily`**: a base backup every day at 01:00,
  and one as soon as it is created (`immediate`). It is not in the
  component but in [scheduled-backup/](scheduled-backup), applied by its own
  Flux Kustomization `db-backup`.

**Flux ordering.** `db` depends on `barman-cloud`: the ObjectStore's
CRD, and the plugin, which injects its sidecar into every instance pod and
configures it from the ObjectStore (it reads the ObjectStore when it
mutates the pod, so a pod is not created without it). It does not depend on
`backup`: an outage of the backup target must
not hold GitOps for the platform database and for authentik, Forgejo, Vaultwarden,
wg-portal and the rest that wait for it. `db-backup` depends on
`db`, `barman-cloud` and `backup`, and nothing depends on it.

What that leaves to a fresh install, or to a backup store that is down
(CloudNativePG 1.30.1 and plugin v0.15.1):

- **WAL archiving retries by itself.** PostgreSQL's `archive_command` is
  the instance manager's `wal-archive`, which calls the plugin's `Archive`
  and exits non-zero on any error (gateway unreachable, Secret
  `backup-s3` not there yet, the first WAL's empty-archive check), so
  PostgreSQL keeps the segment and tries again until it succeeds. The
  Cluster's `ContinuousArchiving` condition is False meanwhile; the
  `db` health check does not read it. WAL piles up on the WAL volume
  for as long as the target is down.
- **A base backup is not retried.** The ScheduledBackup creates its
  `immediate` Backup only once (while `status.lastCheckTime` is unset). A
  Backup waits, Pending, for its Cluster and a ready target instance, but
  once the plugin's `barman-cloud-backup` fails the Backup is `Failed`, a
  terminal phase the operator never reconciles again; the next one is the
  01:00 schedule. That is why the ScheduledBackup waits for `backup`
  (its gateway Deployment available) in `db-backup`: on a fresh
  install the first base backup runs once the Cluster is Ready and the
  gateway is up. The gateway starts even with the object store down; a
  Backup that fails anyway is replaced by hand with the one-off Backup in
  [Backups and restore](https://docs.hardstaq.com/mainbus/backups.html#restore), "Restore".
- **A later outage** blocks only `db-backup` (not Ready while
  `backup` is not); the ScheduledBackup already in the cluster keeps
  its schedule, and a 01:00 backup during the outage fails and is not
  retried.

**Rebuild from the backup:** the documented restore in
[Backups and restore](https://docs.hardstaq.com/mainbus/backups.html#restore), "Restore". In short, the
fresh Cluster is replaced by one that bootstraps from the old cluster's
archive and archives under the new name;
`scripts/backup-restore.py db` prints it from this directory's
files:

```yaml
spec:
  bootstrap:
    recovery:
      source: origin
  externalClusters:
    - name: origin
      plugin:
        name: barman-cloud.cloudnative-pg.io
        parameters:
          barmanObjectName: backup
          serverName: platform-<old id>
  plugins:
    - name: barman-cloud.cloudnative-pg.io
      isWALArchiver: true
      parameters:
        barmanObjectName: backup
        serverName: platform-<new id>
```

Roles, databases and their owners come back with the data; the managed roles
and Database objects then reconcile against what is already there.

## Monitoring

Every instance exposes metrics on port 9187 (`metrics`). Monitoring scrapes them
through [monitoring/podmonitor.yaml](monitoring/podmonitor.yaml), applied by
its own Flux Kustomization `db-monitoring`, which depends on
`monitoring-metrics` (the PodMonitor CRD). `db` itself does not depend on
monitoring, so monitoring that is not Ready never holds the database or the
components that wait for it.

The platform database's dashboard in Grafana, "Database (CloudNativePG)" (folder MainBus,
[platform/monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards")
reads those metrics, and shows at the top how many instances are ready of
the ones the Cluster asks for, from kube-state-metrics, which works also when
an instance exports nothing (Pending, or on a node that is down).

The operator's own metrics are scraped the same way: a PodMonitor in
[platform/cnpg/monitoring](../cnpg/monitoring/podmonitor.yaml), applied by
`cnpg-monitoring` after `cnpg` and `monitoring-metrics`, so the operator never
waits for monitoring (the chart's `monitoring.podMonitorEnabled` stays off).
`MainBusCNPGOperatorDown` fires when it has no ready pod
([Alerts](https://docs.hardstaq.com/mainbus/alerts.html)).

The Cluster's own `spec.monitoring.enablePodMonitor` is deprecated upstream
and is not used; the PodMonitor is a plain manifest instead.

**authentik's Pooler.** Each PgBouncer pod runs CloudNativePG's exporter on
port 9127 (`metrics`): `cnpg_pgbouncer_pools_*` (SHOW POOLS: `cl_waiting`,
`maxwait`, `sv_active`, `sv_idle` per database and user),
`cnpg_pgbouncer_stats_*` (SHOW STATS: `total_wait_time`,
`total_xact_count` per database) and `cnpg_pgbouncer_lists_*`. Monitoring
scrapes it through
[monitoring/podmonitor-pooler-authentik.yaml](monitoring/podmonitor-pooler-authentik.yaml),
the PodMonitor CloudNativePG's docs recommend (selector
`cnpg.io/poolerName`); the Pooler's `spec.monitoring.enablePodMonitor` is
deprecated upstream too and stays off. No metric carries
`max_db_connections`; the dashboard "authentik under load" draws it from
[pooler-authentik.yaml](pooler-authentik.yaml), and `mainbus test` keeps the two
equal ([platform/authentik/README.md](../authentik/README.md), "Under load:
what to read"). Upstream has no Pooler dashboard: neither
[cloudnative-pg/grafana-dashboards](https://github.com/cloudnative-pg/grafana-dashboards)
nor grafana.com 20417 has a `cnpg_pgbouncer_*` panel.

## Break-glass

ADR-0010 and ADR-0008 require break-glass accounts outside authentik. For the
platform database this means:

- **While the cluster runs:** no PostgreSQL account depends on authentik, and there is no
  network login as the `postgres` superuser (`enableSuperuserAccess: false`).
  Superuser access is `kubectl cnpg psql platform -n mainbus-db` (or
  `kubectl exec -n mainbus-db <primary> -- psql`), local to the pod, which
  needs cluster-admin. With the cluster's break-glass kubeconfig, that is the
  database's break-glass path while the cluster runs.
- **If the cluster is down,** so is the platform database; the only way back is a rebuild
  and a restore from the backup store archive. The archive's location and
  credentials, and the SOPS age key, are therefore break-glass material
  themselves: keep them with the installation's operator records
  ([Operator records](https://docs.hardstaq.com/mainbus/operator-records.html)).
- **No network superuser password exists.** Superuser work, a restore drill's
  included, goes through `kubectl` as above.

## Storage note

PostgreSQL replicates at the database level (three instances), and Longhorn
replicates each volume underneath, `storage.replicas` times (ADR-0015): nine
copies of the data with the default of three replicas, six with two, every
write synchronously replicated by Longhorn on top of PostgreSQL's
own replication. CloudNativePG recommends storage without its own
replication for this case. This directory uses `longhorn-nobackup`, the default class's settings without
Longhorn's backups (the Barman Cloud plugin is the backup,
[Backups](#backups)).

## Operating

```sh
kubectl cnpg status platform -n mainbus-db          # primary, replicas, lag, archiving
kubectl get cluster,database -n mainbus-db
kubectl cnpg promote platform platform-2 -n mainbus-db   # planned switchover
kubectl cnpg psql platform -n mainbus-db            # superuser psql on the primary
kubectl cnpg psql platform -n mainbus-db -- -c "select usename, state, count(*) from pg_stat_activity group by 1, 2 order by 1"
kubectl get pooler -n mainbus-db                    # authentik's PgBouncer
kubectl logs -n mainbus-db deploy/platform-pooler-authentik  # PgBouncer's log (log_stats is off)
```

The `cnpg` kubectl plugin should match the operator's version (1.30.3).

### After the update from 18.6 to 18.7

PostgreSQL 18.7 fixes bugs that could corrupt three kinds of index, but does
not repair an index already built: GIN indexes (dead entries a VACUUM left
behind), GiST indexes with `gist_trgm_ops` (pg_trgm), and B-tree indexes on
a `bpchar` column without a length (not `char(n)`). A new installation
builds its indexes on 18.7 and needs nothing. On an installation that ran
18.6, list them in each component database (`forgejo`, `authentik`,
`vaultwarden`, `wgportal`, `grafana`) and rebuild each one listed, without
locking writes:

```sh
kubectl cnpg psql platform -n mainbus-db -- -d <database> -At -c "
  select c.oid::regclass from pg_index i
  join pg_class c on c.oid = i.indexrelid join pg_am am on am.oid = c.relam
  where c.relnamespace <> 'pg_catalog'::regnamespace
    and (am.amname = 'gin'
      or exists (select 1 from unnest(i.indclass) oc join pg_opclass o on o.oid = oc
                 where o.opcname = 'gist_trgm_ops')
      or (am.amname = 'btree' and exists (select 1 from unnest(i.indkey) k
            join pg_attribute a on a.attrelid = i.indrelid and a.attnum = k
            where a.atttypid = 'bpchar'::regtype and a.atttypmod = -1)))"
kubectl cnpg psql platform -n mainbus-db -- -d <database> -c 'reindex index concurrently <index>'
```

The base backups are full backups (the Barman Cloud plugin), so the 18.7
advice to take a new full backup applies only to PostgreSQL's own
incremental backups, which MainBus does not use.

## Dashboard of the operator

[cnpg.json](../monitoring-metrics/dashboards/cnpg.json) in Grafana's folder MainBus. The CloudNativePG operator (platform/cnpg): reconciles and errors per controller, reconcile time, work queue depth and its webhook's latency (the PodMonitor `cnpg-system/cloudnative-pg`, `controller_runtime_*`, `workqueue_depth`), its pod and logs. The platform database itself is [db.json](../monitoring-metrics/dashboards/db.json), vendored ("Monitoring" above), and its backups are in [backup.json](../monitoring-metrics/dashboards/backup.json).

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
