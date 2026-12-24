# barman-cloud

The Barman Cloud plugin of CloudNativePG (ADR-0031): the platform database's WAL archiving and base backups to the backup store, through the backup gateway ([backup/README.md](../backup/README.md)); the ObjectStore and the ScheduledBackup are in [platform/db](../db/README.md). A HelmRelease and least permission RBAC (`rbac.yaml`).

Customer databases (ADR-0045) use the same plugin: a customer's ObjectStore points at the customer backup gateway (`http://customer-backup-gateway.mainbus-backup.svc:8080`, [backup/README.md](../backup/README.md), "The customer gateway") with the credentials Secret `db-backup` of its own namespace. The plugin creates a Role per Cluster that lets the instance sidecar read that Secret, and Kubernetes lets it create such a Role only if it holds the same itself; since customer namespaces come and go, `rbac.yaml` gives it the ClusterRole `plugin-barman-cloud-customer-credentials`: `get`, `list`, `watch` on Secrets named `db-backup`, in any namespace, and on no other name (the customer layer's policy refuses an ObjectStore that names any other Secret). No platform namespace has a Secret of that name.

## Monitoring

The plugin's own process is not scraped; what it does shows in the platform database instances' metrics (`cnpg_pg_stat_archiver_*`, and the plugin's `barman_cloud_cloudnative_pg_io_*` through the instances' exporter, platform/db/monitoring), alerted by MainBusDatabaseArchivingStalled, MainBusDatabaseArchiveFailing and MainBusDatabaseBackupTooOld (https://docs.hardstaq.com/mainbus/alerts.html).

## Dashboard

[backup.json](../monitoring-metrics/dashboards/backup.json) in Grafana's folder MainBus. The backups' dashboard: WAL archiving, base backups and recoverability, with the gateway and the etcd copy, and the logs of the plugin (`barman-cloud` in cnpg-system) and of its sidecar in the instances (`plugin-barman-cloud`).

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
