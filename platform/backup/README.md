# The backup gateway

Every backup of the platform leaves the cluster through here
(ADR-0031; what is
backed up, the keys, operating and restoring:
[Backups and restore](https://docs.hardstaq.com/mainbus/backups.html)). Longhorn,
Barman and RKE2's etcd snapshots reach the store through it. Rehearse a
restore on a non-production installation before you depend on it.

| | |
|---|---|
| What | rclone v1.76.1 `serve s3` over a `crypt` remote on the environment's object store (`environment.yml`, `backup_store`) |
| Where | `Deployment/backup-gateway` in `mainbus-backup`, two replicas spread one per node with a PDB (ADR-0032), stateless (VFS cache off: an acknowledged upload is in the store); the Service has `sessionAffinity: ClientIP`, since a multipart upload streams inside the replica that started it |
| Endpoint | `http://backup-gateway.mainbus-backup.svc:8080`, ClusterIP pinned at `${backup_gateway_ip}`, `.45` of the service CIDR (10.43.0.45 on local; RKE2 reaches it from the host network) |
| Clients | Longhorn's backup target (bucket `longhorn`), the Barman Cloud plugin (`db`), RKE2's etcd snapshots (`etcd/daily`) |
| Customer gateway | `Deployment/customer-backup-gateway` (`customer/`, ADR-0045): the same image, store and crypt keys, its own key, serving only `customer/`, for customer databases ("The customer gateway", below) |
| Also | `CronJob/etcd-weekly`: Sunday 03:00, copies the last day's etcd snapshots to `etcd/weekly`, keeps the environment's `backups.etcd.weekly` (four in the libvirt sample); `CronJob/backup-object-lock` (`object-lock/`): daily 06:30 UTC, the bucket's Object Lock, on hcloud stage `pre` and `prod` only ("Object Lock", below) |
| Keys | `backup-store` (the store), `backup-encryption` (crypt), `backup-gateway` (its clients), `customer-backup-gateway` (the customer gateway's clients), all generated |
| Image | `docker.io/rclone/rclone:1.76.1` by digest, the release file's `backup.rclone`; the Object Lock check `docker.io/curlimages/curl:8.24.0` by digest, `backup.object_lock_check` (`mainbus test` checks both) |

## What it does and does not do

- **Does:** encrypt contents and names before anything reaches the store;
  refuse requests not signed with the gateway's key; stream multipart
  uploads with bounded memory (64M per upload, 128M in all: a client
  uploading parts out of order is slowed down, not buffered without end).
- **Does not:** TLS to its clients (plain HTTP inside the cluster); a
  NetworkPolicy (its clients include RKE2 on the nodes' host network, whose
  source addresses a policy would have to list).
- rclone marks `serve s3` experimental. If it misbehaves, the clients'
  backups fail and retry; nothing already stored is touched (a failed
  upload never replaces an object).

## Object Lock

On Hetzner Cloud stage `pre` and `prod` the backup bucket must have
Compliance Object Lock ([Backups and restore](https://docs.hardstaq.com/mainbus/backups.html#the-store),
"The store"). `object-lock/` holds the daily check: `CronJob/backup-object-lock`
runs `object-lock/check.sh` (from the ConfigMap `backup-object-lock-script`,
not substituted by Flux) in curl's own image, with the store's key
`backup-store`, straight to the store, not through the gateway (the
gateway serves the objects, not the bucket's configuration):

1. S3 GET `?object-lock` of `backup_store.bucket`: fails unless
   `ObjectLockEnabled` is `Enabled`, the default retention's `Mode` is
   `COMPLIANCE` and it keeps at least `backup_object_lock_retention` (14d,
   `mainbus_backup_object_lock_days`).
2. One page of ListObjectsV2 (1000 keys, in key order: the bucket is too
   big to list whole every day) and a HEAD of its newest object, when
   that is less than two days old: fails unless it carries
   `x-amz-object-lock-mode: COMPLIANCE`. Older objects may predate the
   default retention and are not judged.

curl signs each request itself (`--aws-sigv4`); the key reaches it through
its config on a pipe, never as an argument. Read only: a re-run changes
nothing. Each run logs what it read and an `OK:`, `SKIP:` or `FAIL:` line.
A failed run, or no successful run for 26 hours, fires
`MainBusBackupObjectLockMissing` ([Alerts](https://docs.hardstaq.com/mainbus/alerts.html#mainbusbackupobjectlockmissing)).
Elsewhere (stage `lab`, libvirt's Garage, which has no Object Lock) the
CronJob is applied suspended (Flux variable
`backup_object_lock_check_suspend`) and the alert ignores it. `mainbus test
--suite object_store` checks the script against a stub store that verifies
the signatures. On a new installation, read the log of its first run.

## The customer gateway

Customer databases (CloudNativePG Clusters in customer namespaces,
ADR-0045) archive
their WAL and base backups through a second gateway (directory
`customer/`): `Deployment/customer-backup-gateway` in `mainbus-backup`,
endpoint `http://customer-backup-gateway.mainbus-backup.svc:8080` (a
Service without a pinned address, port `s3`, `sessionAffinity: ClientIP`),
two replicas spread one per node with a PDB, applied by its own Flux
Kustomization `customer-backup` (`layouts/base/customer-backup.yaml`, after
`namespaces` and `backup-secrets`; nothing depends on it).

- **What it serves.** `rclone serve s3 backup:customer`: the subtree
  `customer/` of the platform's crypt remote, so a customer bucket
  `s3://c-shop/` is `customer/c-shop/` there, names and contents encrypted
  with the platform's crypt keys before they reach the store. `db/`,
  `longhorn/` and `etcd/` are out of what it serves, not out of what it
  holds: the process has the store's key for the whole bucket
  (`backup-store`) and the crypt keys (`backup-encryption`), and its port
  is open to every customer pod. A flaw in rclone's S3 server reachable
  without a key (an authentication bypass, a path above the served root)
  would expose the etcd snapshots and the platform database's archive: the
  gateway has no bucket, store key or crypt keys of its own (ADR-0045).
  Customer data shares the bucket with the platform's backups, so it also
  shares its space: a full store stops the platform's backups too. Watch
  the store's free space.
- **Why a second process.** The platform gateway's key reaches every
  platform backup, etcd snapshots included (which hold every Secret of the
  cluster): it must never be in a customer namespace. rclone 1.76's
  `serve s3 --auth-key` takes several keys, but each sees the whole remote;
  `--auth-proxy` could map a key to its own root, at the price of a new
  authentication path for every platform backup and the platform gateway's
  port opened to customer pods. A second process over a narrower root,
  with its own key, leaves the platform gateway, its key and its Service
  untouched. The boundary opens only this one to customer pods (exception
  `customer-backup-gateway`, port `s3`).
- **The key.** `mainbus-backup/customer-backup-gateway` (`access-key-id`,
  `secret-access-key`), generated by `mainbus secrets-init` into
  `clusters/<env>/secrets/backup/customer-backup-gateway.sops.yaml` and
  applied by `backup-secrets`. Until that file exists the pods wait for the
  Secret and `customer-backup` is not Ready (so `MainBusFluxNotReady` fires
  and `mainbus smoke` and `mainbus start` report it); no other component
  waits for it. The
  gateway refuses to start with either value empty (rclone would serve
  unauthenticated). There is one key per installation:
  its holder reads, writes and deletes every customer namespace's archive
  through this gateway, never anything of the platform's (through rclone's
  checks; above).
- **Handing it over.** Once, to a customer administrator, through an item
  of the installation's password manager shared with the customer's
  administrators; never a ticket, a chat or a mail. From the code
  checkout, each value goes straight to the clipboard and is pasted into
  the item:

  ```sh
  ENV=<env>
  SECRETS=$(bin/mainbus locate $ENV --field secrets_dir)
  DATA=$(bin/mainbus locate $ENV --field data_root)
  dec() { SOPS_AGE_KEY_FILE=$SECRETS/age.key $(scripts/tools-bin.sh $ENV)/sops decrypt \
          --extract "[\"stringData\"][\"$1\"]" "$DATA/clusters/$ENV/secrets/backup/customer-backup-gateway.sops.yaml"; }
  dec access-key-id | wl-copy          # or xclip -selection clipboard, pbcopy
  dec secret-access-key | wl-copy
  ```

  The customer keeps both as the Secret `db-backup` (keys `ACCESS_KEY_ID`,
  `ACCESS_SECRET_KEY`), SOPS-encrypted in its own repository, in every
  namespace with a database. On request the operator applies it instead,
  the values never on a command line (it is then in etcd only: apply it
  again after a rebuild):

  ```sh
  eval "$(bin/mainbus env $ENV)"
  kubectl -n c-shop create secret generic db-backup \
    --from-file=ACCESS_KEY_ID=<(printf %s "$(dec access-key-id)") \
    --from-file=ACCESS_SECRET_KEY=<(printf %s "$(dec secret-access-key)")
  ```
- **Listing customer archives.** The platform gateway serves the whole
  remote, so its `gateway` command sees them, decrypted (the `gw` function
  of [Backups and restore](https://docs.hardstaq.com/mainbus/backups.html)): `gw lsd gateway:customer`
  lists the customer namespaces with an archive, `gw lsd
  gateway:customer/c-shop` the database servers of one.
- **The Barman Cloud plugin** may grant its sidecar read of a Secret named
  `db-backup` in any namespace, and of no other name
  ([barman-cloud/README.md](../barman-cloud/README.md)).

Before a customer depends on it, rehearse a customer database's archive, a
base backup and a point in time recovery on a non-production installation.
`tests/customer_data/test_gateway.py` checks the manifests offline.

## Footprint

37 MiB idle, 134 MiB at most for a 300 MB multipart upload (measured
outside a cluster). Requests 20m CPU and 64Mi, limit 384Mi,
`GOMEMLIMIT=200MiB`. No service account token, non-root, read-only root.
The requests and limit are the code defaults, overridable as
`sizing.backup.gateway-rclone` (the weekly etcd copy:
`sizing.backup.etcd-weekly-rclone`; the Object Lock check:
`sizing.backup.check`; [platform/sizing.md](../sizing.md)). `GOMEMLIMIT` stays 200 MiB: a gateway
limit overridden below about 256 MiB leaves the Go runtime no room to
collect before the kernel kills it.

| Workload | Pods | Requests | Limits | Sizing |
|---|---|---|---|---|
| `backup-gateway` | 2 | 20m CPU, 64Mi each | 384Mi each | `sizing.backup.gateway-rclone` |
| `customer-backup-gateway` | 2 | 20m CPU, 64Mi each (the platform gateway's figures: same binary and flags, no metrics listener; compare them with the customers' own traffic) | 384Mi each | `sizing.backup.customer-gateway-rclone` |

## rclone 1.76

`serve s3` changed between 1.75.2 and 1.76.0 (its changelog and
`cmd/serve/s3/serve_s3.md` at v1.76.0). The two versions with the gateway's
own command (a crypt remote over a local directory, the buckets made with
`rclone mkdir`, the same flags) and curl's SigV4:

| | 1.75.2 | 1.76.0 |
|---|---|---|
| Listing without delimiter, `etcd/daily` made by `rclone mkdir` and still empty | nothing | the key `daily/`, size 0 |
| The same with `delimiter=/` | the prefix `daily/` | the prefix `daily/` (unchanged) |
| ETag of a crypt object, in a listing and on HEAD | empty | its MD5, quoted (kept in memory, so empty again after a restart) |
| PUT of an object where a directory of that name holds keys | 500 | 400 |
| A directory after its last key is deleted | removed | removed (unchanged) |

1.76.1 fixes `serve s3` and changes none of these rows by its changelog. With
the same command, a store written by 1.76.0 reads back unchanged; single and
multipart uploads, a range, the weekly copy and a missing key (`NoSuchKey`)
answer as before. By the changelog, an error reading the store is now
answered as an error, no longer as `NoSuchKey` or `NoSuchBucket`.

What that means for the clients: RKE2 skips size 0 keys when it lists its
snapshots, and its retention lists under the snapshot name prefix, which
`daily/` does not match (k3s `pkg/etcd/s3/s3.go`);
Longhorn and the Barman Cloud plugin list with a delimiter or under their
own paths, which `rclone mkdir` does not create. The flags the Deployment
passes (`--vfs-cache-mode off`, both `--multipart-streaming-buffer-*`,
`--metrics-addr`) are the same in 1.76.1. `--no-cleanup`, now a deprecated
alias of `--directory-markers`, is not used here. On AWS's S3 (an
`amazonaws.com` endpoint) the gateway sets `no_check_bucket`: rclone asks
S3 to create the store bucket before its first write unless told the
bucket exists, and the `backup-store` key may not create one (mainbus up
made it, https://docs.hardstaq.com/mainbus/aws.html "The buckets"); every other store keeps rclone's own
check. The customer gateway has the same case (`customer/deployment.yaml`,
checked equal by `tests/customer_data/test_gateway.py`).

After a change of the rclone version, check on a non-production
installation: a Longhorn backup and restore, the plugin's WAL archiving,
base backup and the PITR drill, and an etcd snapshot to `etcd/daily` with
the weekly copy.

## Metrics

rclone serves its transfer counters on `--metrics-addr :9250` (container port `metrics`), a second listener of the same process: `rclone_bytes_transferred_total`, `rclone_files_transferred_total`, `rclone_errors_total` and the rest, no object names and no keys, no authentication. Alloy scrapes them through the PodMonitor `monitoring/podmonitor.yaml`, applied by the Flux Kustomization `backup-monitoring` after `monitoring-metrics` and `backup`, so the gateway never waits for monitoring; no NetworkPolicy selects the gateway, so Alloy reaches it from the nodes' host network. No alert reads them (platform/monitoring-coverage.yaml).

## Dashboard

[backup.json](../monitoring-metrics/dashboards/backup.json) in Grafana's folder MainBus. The gateway (bytes and objects through it, errors against the object store: the scrape above), the platform database's WAL archiving through the Barman Cloud plugin (`cnpg_pg_stat_archiver_*`, time since the last WAL archived, archived and failed per interval), its base backups and how far back it can restore (`barman_cloud_cloudnative_pg_io_*`), the weekly etcd copy (`kube_cronjob_status_last_successful_time`), and the logs of the gateway, the plugin and its sidecar in the instances. On this dashboard Longhorn's backups show only in Longhorn's logs: Longhorn is not scraped.

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
