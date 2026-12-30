# Loki: the platform's logs

Every log line Alloy collects in the cluster (ADR-0012), kept for the
environment's `logs.retention`.

| | |
|---|---|
| What | Loki 3.7.11, chart `loki` 21.6.7 of grafana-community (the release file's `monitoring.loki`), one binary (`deploymentMode: Monolithic`), one replica |
| Where | `StatefulSet/loki` in `mainbus-monitoring`; Alloy pushes to `loki:3100`, Grafana queries it (data source uid `loki`) |
| Chunks and index | The environment's object store: bucket `logs.bucket` at `backup_store.endpoint` in `backup_store.region` (Flux variables `logs_bucket`, `backup_store_endpoint`, `backup_store_region`) |
| Volume | `logs.volume_gib` on `longhorn-nobackup`, never backed up: the WAL, the index being written, its cache, the compactor's working directory |
| Key | Secret `logs-store` in `mainbus-monitoring`, `clusters/<env>/secrets/monitoring/logs-store.sops.yaml`: on hcloud the cluster project's key, typed in; on AWS the key of its own IAM user, typed in; on libvirt a copy of the backup store's `backup-store` ("The key", below) |
| Retention | `logs.retention` (whole days, in hours as `loki_retention`): the compactor deletes in the bucket |
| Files | `helmrelease.yaml` (what does not depend on the store), `storage-object-store.yaml` (the store, through the ConfigMap `loki-storage-values`) |

## Storage

Loki writes each stream's chunks to the bucket once they are full or idle,
and its TSDB index once a few minutes old; queries read both from the
bucket, the newest minutes from memory. Everything Loki has not shipped
yet is on its volume (the WAL replays it after a restart), so the volume
holds hours, not the retention: 10 GiB is ample for the sample
environments' load.

Size of the bucket: under a 300-person load, about 160 MB of
compressed chunks a day, so seven days of `logs.retention` hold about
1.1 GB plus the index (measured on a three node installation).

Retention: `retention_enabled` in the compactor (`helmrelease.yaml`) and
`delete_request_store: s3` (`storage-object-store.yaml`): the compactor
marks what is older than `retention_period` and deletes those chunks and
index tables from the bucket. A bucket without versioning frees the space
at once; that is why the logs bucket on Hetzner is created without Object
Lock ([Hetzner Cloud](https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets), "The buckets").

The ruler reads a local directory (`rulerConfig.storage.type: local`):
MainBus has no Loki rules, and the ruler never lists the bucket.

Where each environment's store is:

| Provider | Store | Bucket |
|---|---|---|
| hcloud | Hetzner Object Storage in the **cluster** project, at the backup store's endpoint and region (which may differ from the servers' location: traffic between Hetzner's EU locations is free); the backup bucket is in the backup project | created by `mainbus up` with `logs-store` (`16-object-store.yml`, role `object_store`): [Hetzner Cloud](https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets), "The buckets" |
| aws | An S3 bucket of its own beside the backup bucket | created by `mainbus up`: [AWS](https://docs.hardstaq.com/mainbus/aws.html#the-buckets), "The buckets" |
| libvirt (a local environment) | Garage on the backup store VM, `http://<VM>:3900` (plain HTTP on the libvirt network) | created by `mainbus up` (`backup_store_garage`, next to the backup bucket) |

A local environment has no filesystem backend: it has an object store, the
same Garage its backups go to, so it runs what every installation runs.

## Not through the backup gateway

Loki talks S3 to the store itself, with TLS on hcloud and AWS, not through the
backup gateway (`platform/backup`), because:

- **The gateway's role.** It exists to encrypt backups before they leave
  the cluster (ADR-0031): rclone `serve s3` over a `crypt` remote bound to
  the one backup bucket. Loki through it would put its objects among the
  backups, in a bucket that on Hetzner keeps every version for 14 days
  under Object Lock Compliance (ADR-0038): Loki's retention could delete
  nothing for 14 days, and every rewritten index table would be kept as a
  version. A second bucket would need a second crypt remote, or a second
  gateway.
- **Failure modes.** The gateway is a second hop that can fail: rclone
  marks `serve s3` experimental, multipart uploads stay on one replica
  (`sessionAffinity: ClientIP`), and both replicas share 128 MiB of
  streaming buffers and a 384 MiB limit sized for backups. Loki's steady
  small writes and its queries' reads would compete with Barman's WAL
  archiving there, and a gateway outage would stop logs and backups at
  once. Direct, Loki depends on the store only, as the gateway does.
- **Latency.** A query reads its chunks from the store; through the
  gateway each read is proxied and decrypted on the way. Direct, it is one
  request to the store.
- **Credentials scope**, the cost of going direct: Loki holds a key of the
  store. A Hetzner key reaches every bucket of its project, which is why the
  logs bucket and the backup bucket are in two projects ("The key", below).
  On libvirt one key reaches both buckets: it can read the backups'
  ciphertext (useless without `backup-encryption`) and delete it, since
  Garage has no Object Lock.

Logs are not encrypted by MainBus before the store (they are no backup);
on hcloud and AWS they travel over TLS, on libvirt in plain HTTP over the
libvirt network.

## The key

Hetzner issues S3 keys per project, not per bucket, so the bucket's
project decides Loki's key. The one home of the
Secret is `clusters/<env>/secrets/monitoring/logs-store.sops.yaml`,
applied and health-checked by the Flux Kustomization `monitoring-secrets`,
which `monitoring-logs` waits for.

- **Hetzner Cloud: a key of the cluster project, typed in.** The logs
  bucket is in the cluster project, the backup bucket in the backup
  project ([Hetzner Cloud](https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets), "The buckets"), so
  Loki's key cannot reach the backups. The environment declares
  `monitoring/logs-store.sops.yaml` in its `typed_secrets.yml` (name
  `logs-store`, namespace `mainbus-monitoring`, keys `access-key-id` and
  `secret-access-key`) and writes it with `mainbus secret-set -e <env>
  --file clusters/<env>/secrets/monitoring/logs-store.sops.yaml`. On hcloud
  `mainbus secrets-init` and the preflight refuse while it is not declared
  (generated_secrets defaults, `required_typed`), so it is never a copy
  of `backup-store` there, and the preflight refuses a `logs-store` that
  sees the backup bucket. `mainbus up` creates the bucket with this key.
- **AWS: the key of the IAM user `mainbus-<env>-logs-store`, typed in** the
  same way; it reaches the logs bucket only
  ([AWS](https://docs.hardstaq.com/mainbus/aws.html#the-buckets), "The buckets").
- **libvirt: a copy of `backup-store`.** Both buckets are on the
  environment's Garage, which allows the one key on both (`backup_store_garage`).
  The entry `logs-store` of the generated secrets' declaration
  (`ansible/inventory/group_vars/hypervisor/generated_secrets.yml`) is a
  `copy:` of `mainbus-backup/backup-store`: `mainbus secrets-init` generates
  it together with `backup-store` for a new environment, or copies it from
  the existing file, decrypted in memory with the environment's age key;
  `mainbus secret-set` of `backup-store` rewrites it. A pod cannot read a
  Secret of another namespace; hence the copy.
- Neither writes a second file for `mainbus-monitoring/logs-store`: they
  refuse while another file of the environment holds it
  ([Bootstrap secrets](https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets), "One file per Secret"). A
  typed declaration always wins: `mainbus secret-set` of `backup-store`
  leaves a typed `logs-store` alone and says so.

**Rotating the key.** Loki reads the key from its environment
(`LOGS_STORE_ACCESS_KEY_ID`, `LOGS_STORE_SECRET_ACCESS_KEY`, through
`-config.expand-env`), which Kubernetes fills from the Secret only when
the container starts: a new `logs-store` reaches a running Loki only with
a restart. Nothing restarts it on its own (no Reloader, and the
HelmRelease's values do not change with the Secret). After the `mainbus
secret-set ... --force` (of `logs-store` on hcloud and AWS, of
`backup-store` for libvirt's copy), commit and push, then:

```sh
flux -n flux-system reconcile kustomization monitoring-secrets --with-source
kubectl -n mainbus-monitoring rollout restart statefulset loki
kubectl -n mainbus-monitoring rollout status statefulset loki --timeout=10m
```

Revoke the old key at the provider only after the restart: until then Loki
writes with it. The chunks it could not write meanwhile wait in its WAL
and go out after the restart.

## When the store fails

- **The store stops while Loki runs.** Loki keeps accepting pushes; each
  flush fails (`loki_ingester_chunks_flush_failures_total`, and
  `loki_s3_request_duration_seconds_count{operation="S3.PutObject"}` with
  status 500 for a store that does not answer) and is retried, the chunks
  kept in memory and the WAL. Once the store answers again, the waiting
  chunks are flushed and every line is queryable. `MainBusLogsStoreWriteFailing`
  (warning, [Alerts](https://docs.hardstaq.com/mainbus/alerts.html#mainbuslogsstorewritefailing))
  fires after 15 minutes of this.
- **Loki starts while the store does not answer.** It exits (its
  compactor cannot open the delete requests in the bucket) and restarts
  until the store answers: `MainBusPlatformWorkloadDegraded` and
  `MainBusPlatformContainerNotReady` fire. Meanwhile Alloy retries its
  pushes and then drops them: logs of that time are lost.
- **A wrong key.** Loki exits at its start with 403: the same as above.
  A key rotated at the provider without `mainbus secret-set` ends there.
- **A local environment.** Garage on the backup store VM: `mainbus start` boots it
  before the nodes and `mainbus stop` shuts it down after them, so Loki
  finds it at either end.

## Moving Loki to another bucket

The logs in the old bucket are not moved: with a new bucket Loki starts
empty, and so must its volume. An index left on the volume
(`tsdb-shipper-active/`) is uploaded to the new bucket within a minute of
Loki's start ("loaded leftover local indices", then "uploading table"), points
at chunks that bucket never got, and stays there when the volume is deleted
afterwards. So the volume goes first. Every log Loki holds is lost with these
steps; rehearse them on a non-production installation.

1. `environment.yml`: the new `logs.bucket`
   ([Naming](https://docs.hardstaq.com/mainbus/naming.html#the-logs-bucket),
   "The logs bucket"). `mainbus up` creates the bucket (step 4).
2. Loki's key ("The key", above) must reach the new bucket. Commit and push
   what changed.
3. Stop Loki and delete its volume, and keep its HelmRelease suspended so
   nothing starts it again on the old data:

   ```sh
   flux -n mainbus-monitoring suspend helmrelease loki
   kubectl -n mainbus-monitoring scale statefulset loki --replicas=0
   kubectl -n mainbus-monitoring wait --for=delete pod/loki-0 --timeout=5m
   kubectl -n mainbus-monitoring delete pvc storage-loki-0
   ```

   From here until step 5 no logs are kept (Alloy retries its pushes,
   then drops them).
4. `mainbus up -e <env>`: its preflight checks both keys against the
   buckets (on hcloud), it creates the bucket, and the ConfigMap
   `mainbus-environment` gets the new `logs_bucket`. The Flux Kustomization
   `monitoring-logs` applies the new storage values; the HelmRelease stays
   suspended (`flux -n mainbus-monitoring get helmrelease loki` says so), and
   `monitoring-logs` reports not ready while it waits for it.
5. Start Loki, on a new, empty volume:

   ```sh
   flux -n mainbus-monitoring resume helmrelease loki
   kubectl -n mainbus-monitoring scale statefulset loki --replicas=1
   kubectl -n mainbus-monitoring rollout status statefulset loki --timeout=10m
   ```

   `resume` waits for the upgrade to the new values; the `scale` gives
   the StatefulSet back its replica if the upgrade did not, and changes
   nothing if it did. The StatefulSet creates a new claim from its
   template.

## Deletes

Loki's delete API is switched off: `limits_config.deletion_mode: disabled`
(`helmrelease.yaml`). Loki has one tenant and no authentication, and the API
(`POST /loki/api/v1/delete`) takes a selector and a time range from whoever
reaches port 3100: with `filter-only` or `filter-and-delete` anyone inside
the cluster could erase the lines that say what happened. Retention is not
a delete request: the compactor's `retention_enabled` keeps removing what is
older than `logs.retention`.

- **What a caller sees.** `POST /loki/api/v1/delete` and `GET` of it answer
  403 `deletion is not available for this tenant`.
- **What the log gets.** A query asks the compactor for its cache
  generation numbers (what a delete request would bump), and with deletes
  off the compactor refuses and Loki logs it: `msg="error loading cache
  generation numbers"` at level error (`gennumber_loader.go`) and, for each
  call, `method=/grpc.Compactor/GetCacheGenNumbers ... deletion is not
  available for this tenant` at level warn. It is noise, nothing is wrong:
  the queries answer. There are none at rest, but a metric query is split in
  time and shards and asks once for each, so a handful of queries writes
  thousands of such lines in a minute, up to 30% of the Loki container's
  lines.
  The collector drops both, the error line and the warn twin
  (platform/monitoring-collector/README.md): the twin by its method and its
  text together, so that another refusal, a person calling the delete API,
  stays. `kubectl logs loki-0` still shows both.
- **Not covered.** A line that is in Loki is not removed by any means short
  of dropping the volume and the bucket's objects (below).
- **Tests.** `tests/render/validate.py` ("log gates: query limits") refuses
  any other `deletion_mode`, `allow_deletes`, and a retention that was
  switched off.

**A line already in Loki.** The collector's redaction
(platform/monitoring-collector) acts on lines as they arrive, never on lines
Loki holds. If a credential reached Loki (a shape the redaction does not
know):

1. Rotate it: revoke the session or token in its component, or change the
   password. A password recovery link's flow token is valid for up to 30
   minutes, so an older one is spent; a session cookie, an API or access
   token, a password typed in a user name box or a signed URL outlasts it. The
   collector's README lists what its rules know.
2. The line itself leaves Loki when retention passes it
   (`logs.retention`). To remove it sooner the only way is dropping the
   data: stop Loki, delete its volume, and empty the bucket's `loki_index_`
   tables and chunks (the steps of "Moving Loki to another bucket" without
   the new bucket). Every log of the installation is lost with it, so whoever
   answers for the installation decides; nothing automates it.
3. Do not switch `deletion_mode` to `filter-and-delete` for this: the API is
   open to everything that reaches port 3100 while it is on.

## Query limits

One person with Grafana's Explore can ask Loki for everything it holds.
These limits (`limits_config` and `querier` in `helmrelease.yaml`, each with
its reason and Loki's answer) keep one query, and a few
at once, from exhausting a single binary with a 1Gi limit. 0 is unlimited in
Loki, so `tests/render/validate.py` ("log gates: query limits") refuses a
limit that is missing, zero or above its ceiling written there (the ceilings
equal the values here, so that a raise has to change that file too).

| Limit | Value | What a reader sees when it stops a query |
|---|---|---|
| `max_query_length` | 168h | HTTP 400 `the query time range exceeds the limit (query length: 169h0m0s, limit: 1w)`, for a request that reaches Loki with a longer range. **Not what stops a person in Grafana:** Grafana's Loki data source splits a long range into requests of one day each before sending them, so a 30 day search in Explore arrives as thirty requests of 24 hours and none is refused (the same 30 days sent to Loki directly get this 400). From Grafana the bounds are the per request ones below (bytes read, timeout, entries); this limit bounds a client that talks to Loki without Grafana |
| `max_query_range` | 168h | Does not refuse an instant metric query such as `count_over_time({...}[30d])` (the query frontend splits it into 15 minute pieces first), and a `query_range` with `[169h]` is refused by `max_query_length` (the range counts in its "query length: 170h0m0s"). What bounds an instant query over a long range is `max_query_bytes_read`, `query_timeout` and the retention |
| `max_entries_limit_per_query` | 2000 | `max entries limit per query exceeded, limit > max_entries_limit_per_query (3000 > 2000)`; Grafana's data source asks for 1000 (`maxLines`) |
| `max_query_series` | 500 | `maximum number of series (500) reached for a single query; consider reducing query cardinality ...` |
| `max_streams_matchers_per_query` | 100 | `max streams matchers per query exceeded, matchers-count > limit (151 > 100)` |
| `max_chunks_per_query` | 50000 | a ceiling far above normal use: a query over a week of a small installation opens about 250 |
| `max_query_bytes_read` | 2GB | `the query would read too many bytes (query: 600 KiB, limit: 1.0 KiB); consider adding more specific stream selectors ...` (this text with the limit lowered to 1KB); judged for metric queries, a log query with a small `limit` is not |
| `max_querier_bytes_read` | 256MB | `shard query is too large to execute on a single querier ...` (lowered to 1KB), log and metric queries alike |
| `query_timeout` | 60s | HTTP 504 `request timed out, decrease the duration of the request or add more label matchers` (lowered to 1ms); Grafana's data proxy and data sources give up at 30 s, so 60 s binds API clients |
| `querier.max_concurrent` | 4 | no text: queries beyond four wait in the queue |

Grafana's own side of the same limits (the data proxy's timeout and
response size, the data sources' `maxLines` and timeout, the Prometheus
limits) is in [monitoring-metrics/README.md](../monitoring-metrics/README.md),
"Query limits". Grafana shows Loki's text in the panel's error box.

The texts are those of Loki 3.7.8 with this configuration, on 600 streams of
generated lines; where data of that size cannot reach a limit (bytes read,
timeout), the value was lowered, and the table says so. `mainbus test` checks
the values, not Loki's answer.

**Changing one.** A limit is a code change, reviewed: edit
`limits_config` in `helmrelease.yaml` with its comment, and the ceiling in
`tests/render/validate.py` only for a deliberate raise. There is no
per-environment override and no temporary one: the HelmRelease of an
installation's overlay is not available for this. The two query ranges are
168h to match seven days of retention; 48h is a stricter
alternative (change `max_query_length` and `max_query_range` together).
After Flux applies it, Loki restarts: its configuration is a ConfigMap read
at the start.

**Not covered.** The limits do not authenticate or authorise anyone (one
tenant, no login on port 3100): they bound what one query costs, not who
asks. Who reaches Loki is the ClusterNetworkPolicy `mainbus-loki-ingress`,
and Grafana asks through the data source filter, which refuses Loki's
management paths ([../monitoring-metrics/README.md](../monitoring-metrics/README.md),
"The data source filter" and "The network of the monitoring stack"). A reader can still run four slow queries at once and fill the
queue; and 60 s of four queriers is load, not an outage. Ingestion limits
(`ingestion_rate_mb` and the like) are Loki's defaults, untouched.

## Sizing

The single binary requests 100m and 256 MiB with a 1 GiB memory limit and
no CPU limit (`singleBinary.resources` in `helmrelease.yaml`). Those are the
code's defaults: an environment overrides them in its environment.yml as
`sizing.monitoring-logs.loki`
(ADR-0044;
[Environments](https://docs.hardstaq.com/mainbus/environments.html#the-sizing-section), "The sizing section").
The query limits above are chosen against the 1 GiB limit: an environment
that lowers it lowers what one query may hold, and the query limits stay a
code change.

## Dashboard

[loki.json](../monitoring-metrics/dashboards/loki.json) in Grafana's
folder MainBus: what Loki receives, push and query latency, errors,
streams, what Alloy drops on the way, its pod, volume and logs. Written by
`scripts/dashboard-components.py`.

## Upgrading the chart

**Chart 21.6.5 to 21.6.7.** Loki stays 3.7.11. The two charts differ in two
default image tags, the gateway's and memcached's, both off here. Rendered with
`helm template` and these values, only the label `helm.sh/chart` of the objects
changes, not the pod template: Loki does not restart.

**Loki 3.7.8 to 3.7.11, chart 18.15.1 to 21.6.5.**
Loki stays on the 3.7 line: 4.0 is a release
candidate (v4.0.0-rc.6), and its draft upgrade guide removes
`limits_config.max_chunks_per_query`, which "Query limits" sets, so 4.0
needs a change of the values. 3.7.9 to 3.7.11 are fixes (containerd, Go, the
WAL, the compactor). The chart's three majors (its README, "Upgrading"):

- **19.0.0:** labels and annotations of the primary Service are no longer
  copied to the headless one. MainBus sets neither.
- **19.3.0:** the pod templates lose `helm.sh/chart` and
  `app.kubernetes.io/version` (the objects keep them), so a chart bump no
  longer rolls Loki by itself. Nothing in MainBus selects or groups by them.
- **20.0.0:** the MinIO subchart is gone, and the values schema refuses an
  unknown top-level key. MainBus never used MinIO; its values (these and
  `storage-object-store.yaml`) pass the schema.
- **21.0.0:** the rollout operator's webhooks fail closed. MainBus runs no
  rollout operator (one binary).
- **21.1.0:** the gateway image moves to `nginx/nginx-unprivileged`. The
  gateway stays off (`gateway.enabled: false`); the data source filter runs
  the same image, pinned by digest in the release file
  (monitoring-metrics/README.md, "The data source filter").

Rendered with `helm template` and these values, 18.15.1 and 21.6.5 give
the same objects and the same Loki configuration; only the image and the
labels above change, and the configuration passes `-verify-config` of
`grafana/loki:3.7.11`. Repeat both checks for the next version: they are not
part of `mainbus test`.

## Limits

- Loki runs one replica. The object store would allow more (horizontal
  monolithic with memberlist), which MainBus does not configure
  ([Replication](https://docs.hardstaq.com/mainbus/replication.html)).
- The Loki dashboard (`loki.json`) does not show the store's requests;
  the alert reads them.
- After the first `logs.retention` has passed, check that the compactor
  deletes: `loki_compactor_apply_retention_operation_total` counts its runs,
  and the bucket stops growing.
