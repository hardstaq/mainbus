# platform

One directory per platform component, applied by Flux. Each is a plain
Kustomize directory: most hold a Helm source and a HelmRelease; `vaultwarden`, `wg-portal`,
`mainbus-ui`, `vpn-leavers`, `ci-runners`, `vpn-dns`, `backup`, `monitoring-alerts`,
`vms`, `db`, `cluster-access`, `customer-namespaces`, `mainbus-ca` and `namespaces` are
plain manifests, and `traefik` configures RKE2's bundled chart through a
HelmChartConfig. The layouts in `layouts/` wire them, one Flux
Kustomization per component, which is where ordering (`dependsOn`) and
health checks live; an environment's `clusters/<environment>/` picks its
layout.

Versions here must match the release file in `releases/`; `mainbus test` fails
if they drift.

| Directory | Component | Flux Kustomization(s) in `layouts/` |
|---|---|---|
| `namespaces` | Namespaces shared by a component and its secrets | `namespaces` |
| `longhorn` | Storage: Longhorn (ADR-0015); `backup/` holds the backup RecurringJobs and the VolumeSnapshotClass `longhorn-offsite` (ADR-0045, [README](longhorn/README.md)) | `longhorn`, `longhorn-backup` |
| `backup` | The backup gateway, which encrypts every backup before it leaves the cluster; `monitoring/` holds its PodMonitor; `customer/` the customer backup gateway for customer databases (ADR-0031, ADR-0045, [README](backup/README.md), [Backups and restore](https://docs.hardstaq.com/mainbus/backups.html)) | `backup-secrets`, `backup`, `backup-monitoring`, `customer-backup` |
| `barman-cloud` | The Barman Cloud plugin of CloudNativePG: the platform database's WAL archiving and base backups to the backup store, with least permission RBAC (ADR-0031, [README](barman-cloud/README.md)) | `barman-cloud` |
| `cert-manager`, `mainbus-ca` | Secrets and certificates: certificates and the local CA; who can read its key ([README](mainbus-ca/README.md)); `cert-manager/monitoring` is the monitoring scrape of cert-manager | `cert-manager`, `mainbus-ca`, `cert-manager-monitoring` |
| `traefik` | Networking: RKE2's Traefik on a kube-vip LoadBalancer; `monitoring/` holds its PodMonitor ([README](traefik/README.md)) | `traefik`, `traefik-monitoring` |
| `cnpg`, `db` | The platform database: CloudNativePG and the shared PostgreSQL ([README](db/README.md)); `cnpg/monitoring` is the monitoring scrape of the operator | `cnpg`, `db`, `db-secrets`, `cnpg-monitoring`, `db-monitoring`, `db-backup` |
| `monitoring-metrics`, `monitoring-logs`, `monitoring-collector`, `monitoring-alerts` | Monitoring; `monitoring-alerts` holds MainBus's own alert rules ([README](monitoring-metrics/README.md), [Alerts](https://docs.hardstaq.com/mainbus/alerts.html)); `monitoring-metrics/datasource-filter` is Grafana's only way to Loki and Prometheus, and `monitoring-metrics/network` keeps every other pod off Loki, Prometheus and Alertmanager ([README](monitoring-metrics/README.md#the-data-source-filter)) | `monitoring-metrics-certificate`, `monitoring-metrics`, `monitoring-logs`, `monitoring-collector`, `monitoring-alerts`, `monitoring-network`, `monitoring-secrets` |
| `forgejo` | Git hosting, CI and the registry (Forgejo); `support/` creates the support organisation, `monitoring/` its ServiceMonitor ([README](forgejo/README.md)) | `forgejo-certificate`, `forgejo`, `forgejo-secrets`, `forgejo-support`, `forgejo-monitoring` |
| `authentik` | authentik; `support/` is the tenant settings Job, `monitoring/` its ServiceMonitors ([README](authentik/README.md)) | `authentik`, `authentik-secrets`, `authentik-support`, `authentik-monitoring` |
| `vaultwarden` | Vaultwarden ([README](vaultwarden/README.md)) | `vaultwarden`, `vaultwarden-secrets` |
| `cluster-access` | Kubernetes sign-in through authentik: RBAC for authentik groups; the API server side is `ansible/roles/cluster_access` ([README](cluster-access/README.md)) | `cluster-access` |
| `headlamp` | The cluster UI, a client of `cluster-access` ([README](headlamp/README.md)) | `headlamp-certificate`, `headlamp`, `headlamp-secrets` |
| `mail-relay` | Mail Relay: outbound mail for every component, Postfix relaying to the environment's upstream (ADR-0018, [README](mail-relay/README.md)); `egress/` keeps every other platform pod off the SMTP ports ([README](mail-relay/README.md#smtp-egress)) | `mail-relay-secrets`, `mail-relay`, `mail-egress` |
| `wg-portal` | The VPN: wg-portal, kernel WireGuard, sign-in through authentik, every tool behind it (ADR-0026, [README](wg-portal/README.md)); `monitoring/` its PodMonitor | `wg-portal-secrets`, `wg-portal-certificate`, `wg-portal`, `wg-portal-monitoring` |
| `vpn-dns` | The VPN clients' resolver: CoreDNS of its own (RKE2's image) at a pinned address, so VPN clients never load the cluster DNS (ADR-0026, [README](vpn-dns/README.md)); `monitoring/` its ServiceMonitor | `vpn-dns`, `vpn-dns-monitoring` |
| `vpn-leavers` | Disables the VPN peers of people who left authentik's VPN groups, MainBus's own Rust (ADR-0026, ADR-0033, [README](vpn-leavers/README.md)) | `vpn-leavers-secrets`, `vpn-leavers` |
| `mainbus-ui` | The MainBus UI: links to every tool and support, signed in through authentik, MainBus's own Rust (ADR-0024, ADR-0033, [README](mainbus-ui/README.md)) | `mainbus-ui-secrets`, `mainbus-ui-certificate`, `mainbus-ui`, `mainbus-ui-monitoring` |
| `customer-namespaces` | Customer namespaces `c-<name>`, self service through Git: ValidatingAdmissionPolicies, the restricted identity Flux applies the customer repository with, and its sync (ADR-0024, [README](customer-namespaces/README.md)); the repository itself comes from `forgejo/customer-objects` | `customer-policy`, `customer-objects-secrets`, `forgejo-customer-objects`, `customer-objects-sync` |
| `flux` | Only `monitoring/`: the monitoring scrape of the Flux Operator and the NetworkPolicy it needs; Flux itself is installed by `ansible/roles/flux` ([README](flux/README.md), [Alerts](https://docs.hardstaq.com/mainbus/alerts.html)) | `flux-monitoring` |
| `vms` | VMs: KubeVirt and CDI, on libvirt ([README](vms/README.md)); `examples/` is never applied | `vms-operators`, `vms` |
| `ci-runners` | Forgejo Actions runners in `mainbus-ci`: the spawner (MainBus's own Rust), one pod per job with rootless BuildKit, the `actions/cache` server, the namespace's quota, policies and boundary ([README](ci-runners/README.md)); `job-pod.yaml` is the reference job pod, `job-image/` the job image, `monitoring/` the spawner's PodMonitor | `ci-runners-secrets`, `ci-runners`, `ci-runners-monitoring` |

## A finished component

A component is finished when it has, besides its manifests: its README (here, or the one its row above links), its entry in [platform/monitoring-coverage.yaml](monitoring-coverage.yaml) (how it is observed, its alerts, its gaps), and **its Grafana dashboard** (ADR-0036): a JSON file in [monitoring-metrics/dashboards](monitoring-metrics/dashboards), named in that entry's `dashboards` and linked from the README. A new one is usually a `Comp` in `scripts/dashboard-components.py`, which gives it the shared skeleton (health, resources against requests and limits, OOM kills, Loki logs with errors first) and keeps it cheap to open ([monitoring-metrics/README.md](monitoring-metrics/README.md), "Dashboards"). `mainbus test` fails on a component directory without a dashboard, short of a short list in `tests/render/validate.py` (`NO_DASHBOARD`: `namespaces`, `cluster-access`, `vms`), each with its reason.

## Environment values

Nothing here is specific to an environment. Where a manifest needs an
environment's value, it uses a Flux variable, substituted from the ConfigMap
`flux-system/mainbus-environment` that the `flux` role builds from the
environment's `environment.yml` ([Environments](https://docs.hardstaq.com/mainbus/environments.html)):

| Variable | Value | Used for |
|---|---|---|
| `${mainbus_environment}` | The environment's name | The CA's common name; Flux paths `clusters/${mainbus_environment}` |
| `${mainbus_stage}` | `stage` (ADR-0027) | The example customer namespace `c-example`, seeded only on `lab` (`forgejo/customer-objects`); load test tools read it from the ConfigMap |
| `${mainbus_domain}` | `domain` | The domain itself; hostnames come from `<key>_host` |
| `${<key>_host}` | `mainbus_hostnames` in `ansible/inventory/group_vars/all.yml`, with the domain ([Naming](https://docs.hardstaq.com/mainbus/naming.html#hostnames), "Hostnames") | Every Ingress, certificate and URL: `${authentik_host}`, `${forgejo_host}`, `${headlamp_host}`, `${monitoring_metrics_host}`, `${vaultwarden_host}`, `${wg_portal_host}`, `${mainbus_ui_host}` |
| `${<key>_entrypoints}` | `exposure.<key>` (ADR-0026) | Each Ingress's Traefik entrypoints: `vpn`, or `websecure,vpn` |
| `${traefik_vpn_ip}`, `${backup_gateway_ip}`, `${vpn_dns_ip}` | Derived from `network.service_cidr` (`.44`, `.45`, `.53`; `mainbus_traefik_vpn_ip`, `mainbus_backup_gateway_ip`, `mainbus_vpn_dns_ip` in `ansible/inventory/group_vars/all.yml`) | The pinned ClusterIPs of Traefik's `vpn` Service, of the backup gateway and of the VPN peers' resolver |
| `${service_cidr}`, `${vpn_peer_cidr}` | `network.service_cidr`, `vpn.peer_cidr` (https://docs.hardstaq.com/mainbus/environments.html#cluster-networks) | wg-portal's firewall (what peers reach) and its peers' network |
| `${<name>_ip}` | `loadbalancer.addresses.<name>` | `kube-vip.io/loadbalancerIPs` of a LoadBalancer Service: `${ingress_ip}`, `${vpn_ip}` (WireGuard, UDP) |
| `${storage_replicas}` | `storage.replicas` | Longhorn's default replica count and default class |
| `${virtualization_infra_replicas}` | `virtualization.infra_replicas` | KubeVirt's `infra.replicas` (virt-api, virt-controller, virt-exportproxy) |
| `${customer_quota_<k>}`, `${customer_max_quota_<k>}`, `${customer_container_<k>}` | `customer_namespaces.quota`, `.max_quota`, `.container` | A customer namespace's default quota (the example namespace's), the plan's ceiling (the quota policy), each container's defaults ([customer-namespaces/README.md](customer-namespaces/README.md)) |
| `${mail_upstream_host}`, `${mail_upstream_port}`, `${mail_from}`, `${mail_from_name}`, `${mail_reply_to}`, `${mail_sender_domain}` | `mail.*` | The Mail Relay's upstream and allowed sender domain; every component's sender ([mail-relay/README.md](mail-relay/README.md)) |
| `${alerting_webhook_url}`, `${alerting_webhook_peers}`, `${alerting_webhook_port}` | `alerting.webhook.*` (`_peers`: the networks of `cidrs` or `cidr`, as a JSON list of NetworkPolicy peers) | Alertmanager's receiver and its egress NetworkPolicy ([Alerts](https://docs.hardstaq.com/mainbus/alerts.html)) |
| `${backup_store_endpoint}`, `${backup_store_bucket}`, `${backup_store_region}` | `backup.*` | The object store behind the encrypting gateway ([backup/README.md](backup/README.md)) |
| `${prometheus_retention}`, `${prometheus_volume}`, `${prometheus_retention_size}` | `metrics.retention`, `metrics.volume_gib`, and 80% of it derived in `ansible/inventory/group_vars/all.yml` | Prometheus's retention, volume and size limit ([monitoring-metrics/README.md](monitoring-metrics/README.md), "Retention") |
| `${loki_retention}`, `${loki_volume}`, `${logs_bucket}` | `logs.retention` (in hours), `logs.volume_gib`, `logs.bucket` | Loki's retention, volume and bucket, at `${backup_store_endpoint}` in `${backup_store_region}` ([monitoring-logs/README.md](monitoring-logs/README.md)) |
| `${db_volume}`, `${db_wal_volume}`, `${db_memory}`, `${db_shared_buffers}`, `${db_effective_cache_size}` | `db.volume_gib`, `db.wal_gib`, `db.memory_mib` (`shared_buffers` a quarter of it, `effective_cache_size` half, derived) | The platform database's volumes and memory per instance ([db/README.md](db/README.md), "Sizing") |
| `${vaultwarden_volume}` | `vaultwarden.volume_gib` | Vaultwarden's volume `vaultwarden-data` |
| `${authentik_web_workers}` | `authentik.web_workers`, `2` when absent | authentik's web worker processes per server pod, counted in the platform database's connection budget ([db/README.md](db/README.md), "How many web workers fit") |
| `${backup_db_retention}`, `${backup_volume_daily_retain}`, `${backup_volume_weekly_retain}`, `${backup_volume_concurrency}`, `${backup_etcd_weekly_min_age}` | `backups.*` (the weekly etcd age derived, `7n - 2` days) | How long the database's archive, the volume backups and the weekly etcd copies are kept ([Backups and restore](https://docs.hardstaq.com/mainbus/backups.html)) |
| `${backup_cluster_id}` | Read from the cluster by the `flux` role: the first eight characters of `kube-system`'s UID | The platform database archives under `platform-${backup_cluster_id}`, so a new cluster never writes into the old one's archive |
| `${mainbus_image}` | The release file's `mainbus` image in the installation's Forgejo registry (ADR-0029) | The MainBus UI and vpn-leavers; set only once `mainbus up` has pushed it ([mainbus-ui/README.md](mainbus-ui/README.md), "Image") |
| `${ci_job_image}` | The release file's `ci_runners.job_image` in the installation's Forgejo registry | Each CI job pod and the CI cache server ([ci-runners/README.md](ci-runners/README.md)) |
| `${ci_jobs}`, `${ci_quota_<k>}` | `ci_runners.jobs`, `2` when absent; the quota computed from it and the effective sizing (`ansible/filter_plugins/mainbus_ci.py`) | The spawner's cap and `mainbus-ci`'s ResourceQuota ([ci-runners/README.md](ci-runners/README.md), "Sizing") |
| `${sizing_<dir>_<workload>_<field>_<resource>:=<default>}` | `sizing.<dir>.<workload>.<requests or limits>.<cpu or memory>`, only the keys an environment overrides; the default otherwise (ADR-0044) | Every CPU request, memory request and memory limit of a workload here, for example `${sizing_monitoring_metrics_prometheus_limits_memory:=3Gi}`. platform/sizing.md lists every key and its default ([Environments](https://docs.hardstaq.com/mainbus/environments.html#the-sizing-section), "The sizing section") |

A variable substitutes as YAML: a number stays a number, so it can only go
into a field that takes one (`replicas`), never a string field such as a
StorageClass parameter.

Every component's Flux Kustomization substitutes from that ConfigMap. A
variable that is not one of its keys fails the Kustomization (Flux 2.9 is
strict), and `mainbus test` fails before that. The one exception is the
sizing variables: each carries its default (`:=`), so no environment needs
the key, and only they may carry one (ADR-0044). A literal `${...}` that Flux must
leave alone is written `$${...}`. The READMEs here write `<domain>` for the
environment's domain; `mainbus test` rejects any address, MAC or domain of an
environment anywhere in this directory, Markdown included. The local values
are in [The local environment](https://docs.hardstaq.com/mainbus/local-environment.html).

Components with secrets declare them once, in
`ansible/inventory/group_vars/hypervisor/generated_secrets.yml`; `mainbus
secrets-init` writes them, encrypted, to `clusters/<env>/secrets/` of the
environment's repository ([Bootstrap secrets](https://docs.hardstaq.com/mainbus/secrets.html)). Secrets an outside service issues (the Mail Relay's
upstream login) are typed in by the operator with `mainbus secret-set` and listed in
the environment's `environments/<env>/inventory/group_vars/hypervisor/typed_secrets.yml`,
so `mainbus test` knows their keys.
