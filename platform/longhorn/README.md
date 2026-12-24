# Longhorn

Longhorn 1.12.2 (ADR-0015), its
backups to the backup store
(ADR-0031,
[Backups and restore](https://docs.hardstaq.com/mainbus/backups.html)).

| Part | Where | Applied by |
|---|---|---|
| The chart, the default class `longhorn`, the backup target | [helmrelease.yaml](helmrelease.yaml) | Flux Kustomization `longhorn` |
| The class `longhorn-nobackup` | [storageclass-nobackup.yaml](storageclass-nobackup.yaml) | `longhorn` |
| The RecurringJobs `backup-daily` and `backup-weekly` | [backup/recurringjobs.yaml](backup/recurringjobs.yaml) | `longhorn-backup` (after `longhorn`, for the CRDs) |
| The VolumeSnapshotClass `longhorn-offsite` ("Snapshots (VolumeSnapshots)") | [backup/volumesnapshotclass.yaml](backup/volumesnapshotclass.yaml) | `longhorn-backup` |
| The class `longhorn-migratable` (VM disks) | [../vms/instance/storageclass.yaml](../vms/instance/storageclass.yaml) | `vms` |

## Backups by class

Whether a volume is backed up is the choice of its StorageClass.

| Class | Backed up | For |
|---|---|---|
| `longhorn` (the cluster default) | yes: daily at 02:00, 7 kept; Sunday at 03:00, 4 kept | what cannot be rebuilt: Forgejo's and Vaultwarden's data, customer volumes |
| `longhorn-nobackup` | no | what can be rebuilt or has its own backup: monitoring, Mail Relay's queue, the platform database (Barman), CDI's scratch space; customers who opt out |
| `longhorn-migratable` | no | KubeVirt's VM disks: back up what matters inside the VM |

Both Longhorn classes have the environment's replica count, ext4,
`reclaimPolicy: Delete` and immediate binding; the only difference is the
backup group.

**How.** A RecurringJob runs for the volumes of its groups. Both
backup jobs have the group `backup` only (never `default`). A
StorageClass's parameter `recurringJobSelector`, a JSON list of
`{"name": ..., "isGroup": ...}`, puts every volume Longhorn creates from it
in those groups: it labels the volume
`recurring-job-group.longhorn.io/backup: enabled` ("Any future volumes
created using this StorageClass will have those recurring jobs
automatically assigned", Longhorn 1.12.1 docs,
[Recurring snapshots and backups](https://longhorn.io/docs/1.12.1/snapshots-and-backups/scheduling-backups-and-snapshots/)).
The default class is the chart's, so the selector is the chart value
`persistence.recurringJobSelector` (`enable`, `jobList`). The chart's
`templates/storageclass.yaml` writes `jobList` verbatim between single
quotes, so it is the JSON text, not a YAML list (`mainbus test` checks it).
The chart does not write the StorageClass itself but the ConfigMap
`longhorn-system/longhorn-storageclass`; longhorn-manager deletes and
recreates the class `longhorn` whenever that ConfigMap changes (its
`kubernetes_configmap_controller.go`), since a class's parameters are
immutable.

**Only at creation.** The selector is read when Longhorn creates a volume.
A volume that exists keeps its groups when its class changes, and a claim's
`storageClassName` cannot change at all. What a running installation needs
is below.

`mainbus test` checks that the default class carries the group and
`longhorn-nobackup` does not, that the RecurringJobs run for that group
only, that every platform claim and claim template names its class by the
rule above, and that no claim carries Longhorn's recurring job labels.

## Platform volumes

| Volume | Class | Backed up how |
|---|---|---|
| `mainbus-forgejo/forgejo-data` | `longhorn` | Longhorn, to the backup store |
| `mainbus-vaultwarden/vaultwarden-data` | `longhorn` | Longhorn, to the backup store |
| The platform database's data and WAL (`platform-N`, `platform-N-wal`) | `longhorn-nobackup` | Barman Cloud plugin: WAL continuously, base backup daily. A Longhorn backup of a running PostgreSQL's volumes would not be consistent (data and WAL taken at different moments, nothing flushed) |
| Prometheus | `longhorn-nobackup` | not: metrics are rebuilt |
| Alertmanager | `longhorn-nobackup` | not: silences and the notification log are lost on a rebuild |
| Loki | `longhorn-nobackup` | not: logs are rebuilt |
| Mail Relay's queue | `longhorn-nobackup` | not: mail waits there minutes, and a day-old queue restored would only resend stale notifications; Longhorn's replicas cover a lost node |
| CDI scratch space | `longhorn-nobackup` | not: deleted after each import |

## A running installation

A volume's groups are set when it is created, and a claim's class never
changes, so an existing volume joins or leaves the backups by its label.

**Which volumes are backed up:**

```sh
kubectl -n longhorn-system get volumes.longhorn.io -l recurring-job-group.longhorn.io/backup=enabled \
  -o custom-columns=VOLUME:.metadata.name,NAMESPACE:.status.kubernetesStatus.namespace,CLAIM:.status.kubernetesStatus.pvcName
```

These must include `mainbus-forgejo/forgejo-data`,
`mainbus-vaultwarden/vaultwarden-data` and every customer claim of the class
`longhorn`:

```sh
kubectl get pvc -A -o jsonpath='{range .items[?(@.spec.storageClassName=="longhorn")]}{.metadata.namespace}{" "}{.metadata.name}{"\n"}{end}'
```

**Putting a volume in.** Label the Longhorn volume; it is harmless if the
label is already there:

```sh
vol() { kubectl -n "$1" get pvc "$2" -o jsonpath='{.spec.volumeName}'; }
kubectl -n longhorn-system label volumes.longhorn.io "$(vol <namespace> <claim>)" \
  recurring-job-group.longhorn.io/backup=enabled --overwrite
```

Do not label the claim instead: Longhorn syncs a claim's labels to its volume
only while the claim has `recurring-job.longhorn.io/source: enabled`, and
`mainbus test` refuses such labels on the platform's claims.

**Changing the class of a platform workload's claim template.** The existing
claims keep their class and their group; the new class applies to claims made
from then on.

- CloudNativePG accepts a new `storageClass` and uses it for new or replaced
  instances.
- The Prometheus Operator deletes and recreates the StatefulSets of Prometheus
  and Alertmanager (the pod goes, the claim stays): each restarts once, about a
  minute without metrics or alerts.
- Helm cannot change a StatefulSet's claim template, so Loki's and Mail Relay's
  upgrade fails. Before the push, delete the two StatefulSets while keeping
  their pods and claims; the upgrade then creates them again and they adopt
  both:

  ```sh
  kubectl -n mainbus-monitoring get statefulset            # loki
  kubectl -n mainbus-monitoring delete statefulset loki --cascade=orphan
  kubectl -n mainbus-mail-relay delete statefulset mail-relay --cascade=orphan
  ```

  If the upgrade already failed: the same two deletes, then
  `flux -n mainbus-monitoring reconcile helmrelease loki --force` and
  `flux -n mainbus-mail-relay reconcile helmrelease mail-relay --force`
  (with `--reset` too once the retries are exhausted).

**Taking a volume out** of the backups:
`kubectl -n longhorn-system label volumes.longhorn.io <volume> recurring-job-group.longhorn.io/backup-`
(its claim keeps the class `longhorn`, so a restore or a new claim would
put it back). The way that lasts is a claim on `longhorn-nobackup`.

## Snapshots (VolumeSnapshots)

Customers snapshot their own claims with a CSI VolumeSnapshot in their
namespace and restore one into a new claim with a `dataSource`
(ADR-0045; what the customer writes and the rights and limits
that keep a snapshot inside its namespace:
[../customer-namespaces/README.md](../customer-namespaces/README.md) and
[Customer manual](https://docs.hardstaq.com/mainbus/customer-manual.html)). This section is
the platform side. Rehearse a snapshot and its restore on a non-production
installation before you offer them to a customer.

**The class.** [backup/volumesnapshotclass.yaml](backup/volumesnapshotclass.yaml):
`longhorn-offsite`, `driver: driver.longhorn.io`, `deletionPolicy: Delete`,
`parameters: {type: bak}`, and the annotation
`snapshot.storage.kubernetes.io/is-default-class: "true"`, so a
VolumeSnapshot that names no class gets it. It is the only
VolumeSnapshotClass (`mainbus test` checks it). The VolumeSnapshot CRDs and
the snapshot-controller are RKE2's packaged charts
(`rke2-snapshot-controller-crd`, `rke2-snapshot-controller`), there before
Flux; Longhorn's `csi-snapshotter` sidecar already runs ("Resources"
below). Applied by the Flux Kustomization `longhorn-backup`, never by
`longhorn`, which most of the platform waits for: a kind that went missing
must not hold it. It adds no pod: one cluster-scoped object and two
settings.

**Why `bak` and not `snap`** (Longhorn 1.12.2's documentation, "CSI
VolumeSnapshot Associated with Longhorn Backup" and "... with Longhorn
Snapshot"):

| `type` | A VolumeSnapshot becomes | Costs |
|---|---|---|
| `bak` (this class) | a Longhorn snapshot, then a Longhorn backup of it to the backup target: through the gateway, encrypted, into the backup store, as the nightly ones | the upload's time (about 1.6 MB/s per volume through the gateway, a restore 58 MB/s: https://docs.hardstaq.com/mainbus/backups.html); store space, only blocks not yet in the store being sent, all of the volume the first time; it lives until its VolumeSnapshot is deleted, outside the RecurringJobs' `retain` |
| `snap` (not offered) | a Longhorn snapshot inside the volume's replicas | instant and without traffic, but on the node data disks the platform shares (each snapshot pins the blocks changed after it, times the replica count, up to 250 per volume) and lost with the volume or the cluster |
| `bi` (not offered) | a backing image, for VM images | |

The customer's data matters more than the platform: a snapshot that leaves
the cluster is the one that helps after a deleted claim or a lost cluster.

**The cleanup setting.** `defaultSettings.autoCleanupSnapshotAfterOnDemandBackupCompleted: true`
([helmrelease.yaml](helmrelease.yaml); Longhorn's default false): once an
on-demand backup completes, Longhorn deletes the snapshot it was made from
(longhorn-manager v1.12.2, `controller/backup_controller.go`,
`deleteSnapshotAfterBackupCompleted`, which skips a backup carrying a
RecurringJob's label). So a customer's VolumeSnapshot costs store space and
no node disk. It also removes the snapshots of the operator's on-demand
backups: the `before-*` snapshots of `mainbus backup`, once
their backups complete (that script reads only the Backups afterwards,
never the snapshots), and a backup made by hand in Longhorn's UI. The
nightly RecurringJobs keep their snapshots. One cost:
the next backup of a volume whose last backup's snapshot is gone compares
against nothing, so it reads the whole volume and sends only the blocks the
store lacks (longhorn/backupstore, `deltablock.go`, "Cannot find last
snapshot"): after each customer snapshot, the following nightly backup of that
volume reads all of it.

**CDI's clone strategy.** CDI picks the `snapshot` clone strategy for a
class whose driver has a VolumeSnapshotClass (CDI 1.66.1,
`pkg/controller/clone/planner.go`: snapshot unless the StorageProfile says
otherwise, host-assisted when no VolumeSnapshotClass is found). With `bak`
every DataVolume clone into `longhorn` or `longhorn-nobackup` would become a
backup to the store and a restore. Both carry
`cdi.kubevirt.io/clone-strategy: copy`, CDI's pick before the class
existed: `longhorn` through the chart value `persistence.annotations` (the
chart writes it beside `is-default-class`), `longhorn-nobackup` in
[storageclass-nobackup.yaml](storageclass-nobackup.yaml) (metadata, so it
changes on a live class). `longhorn-migratable` keeps `csi-clone`
([../vms/README.md](../vms/README.md), "CDI's storage").

**A change on a running installation.** When the chart's ConfigMap
`longhorn-storageclass` changes, longhorn-manager deletes and recreates
the class `longhorn` once ("Backups by class" above;
claims and volumes are untouched); when `longhorn-default-setting` changes,
the manager applies the setting ("Disk space" below,
nothing restarts); `longhorn-backup` creates the class. Check:

```sh
kubectl get volumesnapshotclass longhorn-offsite
kubectl get storageclass longhorn longhorn-nobackup \
  -o custom-columns=NAME:.metadata.name,CLONE:'.metadata.annotations.cdi\.kubevirt\.io/clone-strategy'
kubectl -n longhorn-system get settings.longhorn.io auto-cleanup-snapshot-after-on-demand-backup-completed \
  -o custom-columns=VALUE:.value,APPLIED:.status.applied
```

**What lives where.** A VolumeSnapshot and its VolumeSnapshotContent are
API objects only, in etcd; the data is a Longhorn backup in the store.
Deleting the VolumeSnapshot deletes the backup (`deletionPolicy: Delete`).
After a rebuild the objects are gone and their backups stay in the store,
listed with the nightly ones (`backups.longhorn.io` once the backup target
is read again); no RecurringJob's `retain` ever prunes them, so the operator
deletes them when no longer wanted. Exposing a nightly backup to a customer
as a VolumeSnapshot (a VolumeSnapshotContent with `deletionPolicy: Retain`
and the handle `bak://<longhorn volume>/<backup name>`, the documentation's
format) is the operator's restore request, in
[Backups and restore](https://docs.hardstaq.com/mainbus/backups.html).

**Check on a new installation:**

- RKE2's CRDs and controller are there:
  `kubectl get crd volumesnapshots.snapshot.storage.k8s.io volumesnapshotclasses.snapshot.storage.k8s.io volumesnapshotcontents.snapshot.storage.k8s.io`
  and `kubectl -n kube-system get deploy | grep snapshot-controller`.
- A VolumeSnapshot of a claim of `longhorn` becomes `readyToUse` with a
  Longhorn Backup in the store (`kubectl -n longhorn-system get
  backups.longhorn.io`), its `snapshot-<UUID>` is gone from the volume
  afterwards (`kubectl -n longhorn-system get snapshots.longhorn.io`), and a
  claim with the snapshot as `dataSource` restores the data. Deleting the
  VolumeSnapshot deletes the Backup.
- The listing of `mainbus backup` shows the claim of a backup made by a
  VolumeSnapshot (it reads the Backup's label `KubernetesStatus`).
- The nightly backup after a customer snapshot ends in time (the full read
  above).
- CDI's StorageProfiles: `kubectl get storageprofile longhorn
  longhorn-nobackup longhorn-migratable -o
  custom-columns=NAME:.metadata.name,CLONE:.status.cloneStrategy,SNAPCLASS:.status.snapshotClass`:
  `copy` for the first two, `csi-clone` for `longhorn-migratable`.

## Resources

Requests only, no limits, as the chart's. Use per pod, idle and under load,
measured on a three node installation:

| Pods | Measured | Requests | Set by |
|---|---|---|---|
| longhorn-manager (DaemonSet) | about 200 MiB; 40m at rest and 47m under load (p95) | 50m, 224Mi | `longhornManager.resources` |
| longhorn-csi-plugin (DaemonSet: `longhorn-csi-plugin`, `node-driver-registrar`, `longhorn-liveness-probe`) | about 48 MiB, under 2m, the whole pod | 10m and 48Mi, 5m and 16Mi, 5m and 16Mi | `defaultSettings.systemManagedCSIComponentsResourceLimits` |
| csi-attacher, csi-provisioner, csi-resizer, csi-snapshotter (Deployments, 3 replicas each) | an estimate | 5m, 32Mi each | the same setting |
| instance-manager (one per node: the engines and replicas, the iSCSI target of the v1 engine) | about 700 MiB; 36m idle, up to 510m under load | CPU only: 12% of the node's allocatable CPU, 720m on a 6 vCPU node, 684m once the kubelet section reserves 300m (Allocatable 5700m; https://docs.hardstaq.com/mainbus/environments.html#the-kubelet-section) | `defaultSettings.guaranteedInstanceManagerCPU`, left at its default |

The requests of longhorn-manager and of the seven CSI containers are the
code's defaults. An environment overrides one in its environment.yml as
`sizing.longhorn.<container>`, for example
`sizing.longhorn.longhorn-manager.requests.memory` or
`sizing.longhorn.csi-provisioner.requests.cpu`; the variable sits inside the
JSON string of the setting, so the setting stays valid JSON
(ADR-0044;
[Environments](https://docs.hardstaq.com/mainbus/environments.html#the-sizing-section), "The sizing section";
platform/sizing.md lists every key and its default). instance-manager has no
key: its CPU share is a setting of Longhorn's, not a request of the code.

**The CSI pods.** longhorn-manager creates them, so the chart has no
`resources` key for them; the setting
`system-managed-csi-components-resource-limits` takes a JSON object of
ResourceRequirements by container name (Longhorn 1.12.1, `types/setting.go`,
`ComponentResourceLimits`: exactly the seven names in the table). An unknown
name is ignored without an error, so `mainbus test` checks the seven are there,
each with CPU and memory requests and no limits. The split of the plugin
pod's 48 MiB between its containers is an estimate, and so are the sidecars'
values: compare them with your installation's
`max by (pod, container) (container_memory_working_set_bytes{namespace="longhorn-system", container=~"csi-.*|node-driver-registrar|longhorn-liveness-probe|longhorn-csi-plugin"})`.

**instance-manager.** Upstream reserves CPU for it and nothing else: the
setting "helps maintain engine and replica stability during periods of high
node workload", and "If it's hard to estimate the usage now, you can leave it
with the default value, which is 12%" (Longhorn 1.12.1 settings reference).
That matches the use (510m under load, below the 720m reserved on
a 6 vCPU node), so it stays at its default. A live engine upgrade needs the
same amount free once more on every node ("Upgrading Longhorn", Before). Longhorn has no setting for its memory, and a request added
from outside (a mutating policy) would be on a pod Longhorn creates and
compares, so there is none. What that leaves: with a CPU request and no memory
request the pod is Burstable with an OOM score adjustment of 999, so the
kernel's OOM killer picks it almost first, and under node memory pressure
the kubelet puts it among the pods that exceed their requests, where its
priority (`longhorn-critical`, 1000000000, the chart's default for every
system-managed component) puts it after every workload that does. Losing it
fails every volume attached on that node.

**Without requests:** longhorn-ui, longhorn-driver-deployer,
the manager's `pre-pull-share-manager-image` container, the post-upgrade and
uninstall Jobs, engine-image and share-manager. The chart has no key for
them and Longhorn no setting.

**A running installation.** longhorn-manager applies the changed setting
when the chart's ConfigMap `longhorn-default-setting` changes (its
`kubernetes_configmap_controller.go`) and restarts the CSI pods (the
setting's own description): for a minute or so new volumes,
expansions, snapshots and attach or detach wait; mounted volumes stay
usable. Check afterwards:
`kubectl -n longhorn-system get deploy,ds -o custom-columns=NAME:.metadata.name,REQ:.spec.template.spec.containers[*].resources.requests | grep csi`.

## Disk space

Each node's data disk (`/var/lib/longhorn`, a Volume of its own) is one
Longhorn disk. Longhorn places a replica on a disk only when two
conditions hold (longhorn-manager 1.12.2, `scheduler/replica_scheduler.go`,
`IsSchedulableToDisk`):

| Condition | Counts | Setting | Value |
|---|---|---|---|
| Real space | the disk's free blocks after the replica, against its size | `storageMinimalAvailablePercentage` | 15: at least 15% stays free |
| Promised space | the claims' sizes of every replica on the disk plus this one, against the disk less its reserve | `storageOverProvisioningPercentage`, `storageReserved` of the disk | 200, and 30% of the disk (`storage-reserved-percentage-for-default-disk`, Longhorn's default) |

A replica is thin: it takes the space of what was written (and of its
snapshots), not its claim's size. With Longhorn's default 100% a 100 GB
disk can promise only 70% of itself, while the real space barely
matters: three nodes with 100 GB disks and two replicas hold about 100 GiB of
claims, and then new replicas are refused (`Scheduled=False`,
`ReplicaSchedulingFailure`, "disks are unavailable; insufficient
storage") while each disk is almost empty.

**200%** promises 1.4 times each disk (137 GiB of a 97.9 GiB disk). That
keeps two guards on the real space: Longhorn's 15% (no new replica, and
no rebuild, on a disk below it), and `MainBusLonghornDiskFillingUp`
(https://docs.hardstaq.com/mainbus/alerts.html), which warns at 25% free, so that a disk whose volumes
do fill up is seen before either. What over-provisioning gives up: a disk
can fill while every volume on it still has room, and a full disk fails
every replica on it. Sizing does not rely on it (`mainbus sizing`:
the data Volume holds every claim at its full size, 80% of the disk).

**The reserve, 30%, stays.** On a dedicated data disk it guards nothing
the 15% does not, but the setting applies to the default disk of a new
node only ("on each new Longhorn node", `types/setting.go`): changing it
would leave the running nodes' disks at 30% and new ones at another value
(each node's `spec.disks.*.storageReserved`). At 200% it only lowers the
promise ceiling.

**A running installation.** Both settings come from the chart's ConfigMap
`longhorn-default-setting`; longhorn-manager applies a changed value to
the Setting when the ConfigMap changes (`kubernetes_configmap_controller.go`,
`UpdateCustomizedSettings`; the chart has no checksum on its pods, so
nothing restarts). The scheduler reads the setting at every placement, and
the volume controller retries a replica that could not be placed whenever
a Longhorn node's status changes, which the node controller and the disk
monitor refresh every 30 seconds: a degraded volume should get
its replica within a minute or so and rebuild. Check:

```sh
kubectl -n longhorn-system get settings.longhorn.io storage-over-provisioning-percentage \
  -o custom-columns=VALUE:.value,APPLIED:.status.applied
kubectl -n longhorn-system get volumes.longhorn.io \
  -o custom-columns=NAME:.metadata.name,ROBUSTNESS:.status.robustness,SCHEDULED:'.status.conditions[?(@.type=="Scheduled")].status'
```

**Prometheus counts twice.** It keeps two copies of its data (two replicas, a
volume each), and each volume has `storage.replicas` Longhorn replicas on top:
with two, a `metrics.volume_gib` of 20 promises 80 GiB. Count that when you
size the disks.

## Monitoring

Three alerts ([Alerts](https://docs.hardstaq.com/mainbus/alerts.html)):
`MainBusLonghornVolumeDegraded` (warning, 30 minutes),
`MainBusLonghornVolumeFaulted` (critical, 2 minutes) and
`MainBusLonghornDiskFillingUp` (warning, 15 minutes; "Disk space",
above). The first two read the
robustness longhorn-manager writes into every Volume's status (`healthy`,
`degraded`, `faulted`, `unknown` while detached), exported by
kube-state-metrics' custom resource state as
`kube_longhorn_volume_robustness{volume, pvc, pvc_namespace, robustness}`
(platform/monitoring-metrics/helmrelease.yaml, with `list` and `watch` on
`volumes.longhorn.io`, which hold no secret).

**Why not longhorn-manager's own metrics.** The manager serves them on
port 9500, the same port as Longhorn's API, which has no authentication: it
creates, deletes and detaches volumes. The chart renders a NetworkPolicy
`longhorn-manager` that admits that port from Longhorn's own pods only
(`networkPolicies.restrictInternalTraffic`, true by default and independent
of `networkPolicies.enabled: false`; chart 1.12.1 and 1.12.2,
`templates/network-policies/manager-network-policy.yaml`). Alloy scrapes
from the nodes' host network and splits targets between its instances, so
most managers would be scraped from another node, whose tunnel address is
no pod: dropped (only a pod's own node always reaches it). Admitting it would open the storage API to every
pod, the customers' included. Chart 1.12.2 adds a value for exactly that,
`networkPolicies.metricsScrapeSources` (peers admitted to 9500), which
does not change this: a peer that covers the scraping nodes covers the
API too. It stays empty. So the managers stay unscraped, and the
volumes' state comes through the API server instead. What that leaves out:
the manager's capacity and I/O metrics (`longhorn_node_storage_*`,
`longhorn_volume_read_*`), which a dashboard would want. The data disks'
real free space comes from the nodes instead (Alloy's unix exporter,
`/var/lib/longhorn`): `MainBusLonghornDiskFillingUp` at 25% free, and the
chart's `NodeFilesystem*` rules.

## Upgrading Longhorn

A new version is one commit: the chart version in
[helmrelease.yaml](helmrelease.yaml) and `storage.longhorn` in the
release file (version, chart version, the archive's sha256), which
`mainbus test` checks agree. Flux then upgrades the chart. What follows holds
for every upgrade (Longhorn 1.12.2's documentation, "Upgrade").

**The path.** One minor version at a time (1.12.x to 1.13.x), any patch
within a minor. **No downgrade**: once a new manager has upgraded the
resources, the setting `current-longhorn-version` holds the new version
and an older manager
refuses to start ("failed to upgrade since downgrading from v1.12.2 to
v1.12.1 is not supported", longhorn-manager v1.12.2,
`upgrade/util/util.go`). Reverting the commit does not roll Longhorn
back; a broken upgrade is fixed forward. The only way back is a new
cluster restored from the backups ([Backups and restore](https://docs.hardstaq.com/mainbus/backups.html#restore),
"Restore").

**No rollback by Flux.** Flux's remediation would attempt that
downgrade: with `upgrade.remediation.retries: 3`, as every other
HelmRelease here has, Flux remediates between each attempt with its
default strategy, rollback, and with retries `remediateLastFailure`
defaults to true (helm-controller, HelmRelease v2 spec, "Upgrade
remediation"). An upgrade that failed (the 10 minute timeout, a failed
post-upgrade Job) after a new manager had upgraded the resources would
be rolled back to the old chart at its first failure, and the old
managers would then refuse to start: no attach, detach or rebuild until
the next try or a fix by hand (the volumes keep their I/O, the engines
and replicas run in the instance-manager pods).
`remediateLastFailure: false` alone does not prevent that, it spares only
the last attempt. So the Longhorn HelmRelease has
`upgrade.remediation.retries: 0` and `remediateLastFailure: false`
(`mainbus test` checks it): a failed upgrade stays where it is. The
HelmRelease is then Ready False and Stalled (`RetriesExceeded`), Flux does
not try again on its interval, and `MainBusFluxNotReady` fires after 20
minutes. What that costs: a transient failure (a slow image pull past the
timeout) is not retried by itself either. Install is unchanged. If it
happens:

```sh
kubectl -n longhorn-system get helmrelease longhorn       # Stalled, the failed action
kubectl -n longhorn-system get pods -o wide               # which pod is not Ready, on which node
# every manager, each line prefixed with its pod (ds/longhorn-manager reads one pod only):
kubectl -n longhorn-system logs -l app=longhorn-manager -c longhorn-manager --prefix --tail=200
# or the one on the failing node:
kubectl -n longhorn-system logs <longhorn-manager-pod> -c longhorn-manager --tail=200
# fix the cause; a new commit (chart version or values) starts a new attempt
# by itself, otherwise, with the new version still in Git, one more attempt
# (what `flux reconcile helmrelease longhorn --reset` does; the workstation
# has no flux CLI):
t=$(date +%s); kubectl -n longhorn-system annotate --overwrite helmrelease longhorn \
  reconcile.fluxcd.io/requestedAt="$t" reconcile.fluxcd.io/resetAt="$t"
```

Never revert the version in Git to "go back": that is the downgrade the
managers refuse.

**The alternative: `upgrade.strategy`.** helm-controller v1.6.5 (Flux
v2.9.6) has `.spec.upgrade.strategy.name: RetryOnFailure` (the HelmRelease v2
spec): a failed upgrade retried every `retryInterval` (default 5m) "without
applying any remediation", which the spec recommends for workloads that cannot
tolerate rollbacks. It would also retry a transient failure by itself, at the
price of re-running the same failing upgrade every 5 minutes until it is fixed.
MainBus uses `retries: 0`: a storage upgrade that failed waits for a person.

**The order.** Helm applies the CRDs (the chart's
`templates/crds.yaml`), the manager DaemonSet, the driver deployer (which
recreates the CSI sidecars and plugin with their new images) and the UI,
then the post-upgrade Job. Each new manager checks the path and waits
until no old manager runs, and one of them upgrades the resources. Then
the engines: Longhorn moves each volume to the new engine image by
itself, one volume per node at a time
(`concurrentAutomaticEngineUpgradePerNodeLimit: 1`), live for an attached
healthy volume, offline for a detached one; a degraded volume waits until
it is healthy. A volume whose engine upgrade fails keeps its old engine
and is retried until it succeeds, and Longhorn stops upgrading on a node
once more volumes fail there than the limit allows at a time (Longhorn's
"Automatically Upgrading Longhorn Engine"): with 1, a volume that keeps
failing holds up the rest of its node. Until its upgrade a volume runs
the old engine's code. An old
`instance-manager` pod keeps running while it hosts the engine of a
volume attached since before the upgrade, and goes when that volume
detaches (Longhorn's "Instance Manager Pods During Upgrade": expected,
not a leak).

**Before.** The chart's pre-upgrade Job is off (the chart's advice for
GitOps); the manager still checks the path when it starts
(`preUpgradeChecker.upgradeVersionCheck`, the chart's default true).
Longhorn's manual checks, as they apply here:

```sh
# No faulted volume (an upgrade may delete unusable replicas), and none
# degraded, so that every engine can be live upgraded:
kubectl -n longhorn-system get volumes.longhorn.io \
  -o custom-columns=NAME:.metadata.name,STATE:.status.state,ROBUSTNESS:.status.robustness,ENGINE:.status.currentImage
# V1 only (MainBus does not use V2), and no failed backing image:
kubectl -n longhorn-system get volumes.longhorn.io -o jsonpath='{.items[*].spec.dataEngine}' | tr ' ' '\n' | sort | uniq -c
kubectl -n longhorn-system get backingimages.longhorn.io
# A fresh backup of every volume of the class longhorn (both RecurringJobs
# ran in the last day, every Backup completed):
kubectl -n longhorn-system get backups.longhorn.io \
  -o custom-columns=NAME:.metadata.name,VOLUME:.status.volumeName,STATE:.status.state,CREATED:.status.backupCreatedAt
```

**Free CPU on every node for a second instance-manager.** A live engine
upgrade starts a new `instance-manager` pod on each node, beside the old one
that keeps the running engines, and the new one requests the same
`guaranteedInstanceManagerCPU`: 12% of the node's allocatable CPU, 720m on a
6 vCPU node without reservations, 684m with the kubelet section's 300m
reserved (Allocatable 5700m). longhorn-manager creates that pod with its node already set, so
the scheduler is not asked: on a node without that much CPU free the kubelet
refuses it (`OutOfcpu`), the InstanceManager stays in `error`, and every
volume with a replica on that node keeps its old engine. The old instance-manager
leaves only once its engines have moved, so the upgrade does not free the
room by itself. The same room serves a rolling update's surge pod (the
authentik server's is the largest), so check both before the push:

```sh
# Free CPU per node (allocatable minus the requests of the pods on it), to
# compare with 12% of allocatable and with the largest surge pod:
kubectl get pods -A --field-selector=status.phase!=Succeeded,status.phase!=Failed -o json \
  | python3 -c '
import json, subprocess, sys
def cpu(v): v = str(v); return float(v[:-1]) if v.endswith("m") else float(v) * 1000
used = {}
for p in json.load(sys.stdin)["items"]:
    n = p["spec"].get("nodeName")
    if n: used[n] = used.get(n, 0) + sum(cpu(c.get("resources", {}).get("requests", {}).get("cpu", "0")) for c in p["spec"]["containers"])
for n in json.loads(subprocess.check_output(["kubectl", "get", "nodes", "-o", "json"]))["items"]:
    name, alloc = n["metadata"]["name"], cpu(n["status"]["allocatable"]["cpu"])
    print(f"{name}: allocatable {alloc:.0f}m, requested {used.get(name, 0):.0f}m, free {alloc - used.get(name, 0):.0f}m, instance-manager needs {alloc * 0.12:.0f}m")'
```

**Stop** if any node has less free than its instance-manager needs: free it
first (the environment's requests, https://docs.hardstaq.com/mainbus/environments.html), or the upgrade
stops half way on that node.

Longhorn also recommends a system backup (`systembackups.longhorn.io`);
MainBus restores from Git and the volume backups instead.

### 1.12.1 to 1.12.2

Upstream: [release notes](https://github.com/longhorn/longhorn/releases/tag/v1.12.2),
[important notes](https://longhorn.io/docs/1.12.2/important-notes/).
The reason for this version is its V1 data fixes, the engine's above all:
concurrent writes smaller than 4 KiB to the same 4 KiB sector lost
acknowledged data while a replica rebuilt
([#14447](https://github.com/longhorn/longhorn/issues/14447)), and a fast
rebuild could skip a snapshot changed by a purge, leaving the rebuilt
replica without that data
([#14335](https://github.com/longhorn/longhorn/issues/14335)). ADR-0015 takes
1.13 once Longhorn labels one of its patches stable.

**Known in 1.12.2:**

- [#14562](https://github.com/longhorn/longhorn/issues/14562):
  the validation webhook denies deleting a Snapshot whose name is longer
  than 63 characters, so longhorn-manager retries that delete forever
  (no data lost, a workaround on the issue). The
  snapshots MainBus makes are 45 characters, a RecurringJob's being 8
  characters of the job's name, a dash and a UUID (longhorn-manager
  v1.12.2, `app/recurringjob/volume.go`) and a CSI snapshot's
  `snapshot-<UUID>`; `mainbus backup`'s `before-<minute>-<volume>` are
  cut to 63 characters with a hash (scripts/mainbus-backup.py, a restored
  volume's name is up to 63 characters). Give a Snapshot you make by hand a
  short name: `before-<volume>` is too long for a volume name over 56
  characters.
- [#14042](https://github.com/longhorn/longhorn/issues/14042):
  NodeStageVolume can run mkfs on an existing volume during I/O errors. The
  release notes list its twin, [#14060](https://github.com/longhorn/longhorn/issues/14060),
  as fixed, but the fix (longhorn-manager pull request 5243) is not in
  v1.12.2, which changes only the logging of `csi/node_server.go`'s
  NodeStageVolume.

What changes with MainBus's values (the two charts rendered with
helmrelease.yaml):

- **Images**: the six Longhorn images v1.12.1 to v1.12.2;
  support-bundle-kit v0.0.92 to v1.0.5; the CSI sidecars csi-attacher
  v4.12.0 to v4.13.0-20261028, csi-provisioner v5.3.0 to
  v5.3.0-20261028, csi-node-driver-registrar v2.17.0 to v2.18.0-20261028,
  csi-resizer v2.2.1 to v2.3.0-20261028, csi-snapshotter v8.6.0 to
  v8.7.0-20261028, livenessprobe v2.19.0 to v2.20.0-20261028. All from
  `docker.io/longhornio`: the chart's new registry precedence
  (global, then `systemDefaultRegistry`, then each image's) renders the
  same names with no registry set.
- **CRDs**: none added or removed, the same storage version (`v1beta2`);
  one optional field, `nvmeTcpNrIoQueues`, on Volume and EngineFrontend
  (V2 only).
- **Settings**: one new, `default-nvme-tcp-nr-io-queues` (V2 only, not
  set). None renamed or removed.
- **NetworkPolicy `instance-manager`**: a new rule admits TCP 3260 (V1
  iSCSI) from any source, for CNIs that apply policies to traffic from
  the node itself ([#13804](https://github.com/longhorn/longhorn/issues/13804)).
  Canal already lets each node's initiator reach its own instance-manager
  without it. The rule also opens 3260 to every pod
  of a platform namespace; customer pods stay closed out by the customer
  network boundary, which denies them every namespace that is not a
  customer's ([../customer-namespaces/README.md](../customer-namespaces/README.md)).
  What it exposes: Longhorn's V1 iSCSI target accepts any initiator (it binds
  `ALL`, go-iscsi-helper's `iscsidev/iscsi.go`), so a platform pod, on
  any node, that reaches an instance-manager's 3260 can log in to the
  target of every volume attached on that node and read or write its
  blocks, past every application's own authentication. On 1.12.1 only
  Longhorn's own pods can. Treat every platform pod as able to reach the
  volumes.
  `networkPolicies.v1DataEngineInitiatorSourceCIDRs` can narrow the rule to
  the nodes' addresses. MainBus leaves it empty: if Canal shows an
  initiator's source as the node's tunnel address and not its own, a list of
  the nodes' addresses would cut the volumes off. This is Canal's
  NetworkPolicy on pod addresses, not the node
  firewall: the initiator connects out to the instance-manager's pod
  address, which ADR-0028 and https://docs.hardstaq.com/mainbus/node-firewall.html leave alone.
- **New chart values**, all left at their defaults:
  `networkPolicies.v1DataEngineInitiatorSourceCIDRs`,
  `networkPolicies.recoveryBackendAdditionalIngressPorts` (Istio
  Ambient only), `networkPolicies.metricsScrapeSources` ("Monitoring"
  above), `defaultSettings.defaultNvmeTcpNrIoQueues`.
- **Nothing deprecated** that MainBus uses (the deprecation of legacy V2
  linked clones is V2 only). Kubernetes 1.25 or later (RKE2 v1.36.5).
- **Fixes in what MainBus runs** (V1, RKE2 v1.36.5, recurring backups,
  node loss): V1 volumes left degraded after a whole-cluster shutdown
  ([#13571](https://github.com/longhorn/longhorn/issues/13571)); a
  transient status failure marking a healthy replica failed
  ([#13943](https://github.com/longhorn/longhorn/issues/13943)); a lost
  TCP keepalive failing rebuilds
  ([#13768](https://github.com/longhorn/longhorn/issues/13768)); a V1
  engine never starting from a stale process record
  ([#13850](https://github.com/longhorn/longhorn/issues/13850)); on
  Kubernetes v1.36.4 and later, a force-deleted pod's VolumeAttachment
  kept, so that after a node loss the replacement pod waited for
  Kubernetes' force detach after 6 minutes
  ([#14182](https://github.com/longhorn/longhorn/issues/14182)); recurring
  job pods reporting success after errors
  ([#13587](https://github.com/longhorn/longhorn/issues/13587)) and the
  snapshot cleanup run stopping when one volume rebuilds
  ([#13781](https://github.com/longhorn/longhorn/issues/13781)); live
  migration and a rebuild waiting on each other after an uncordon
  ([#14154](https://github.com/longhorn/longhorn/issues/14154)); CSI
  request logs that did not strip secrets
  ([#13727](https://github.com/longhorn/longhorn/issues/13727)). Two
  V1 instance-manager crashes, each taking down every V1 engine and
  replica on its node: a nil pointer in the snapshot hash poll right
  after a rebuild
  ([#14251](https://github.com/longhorn/longhorn/issues/14251), reached
  because `snapshot-data-integrity` defaults to `fast-check` for V1, which
  is also what makes the fast rebuild of #14335 run here), and "concurrent
  map iteration and map write" in the process list
  ([#14113](https://github.com/longhorn/longhorn/issues/14113)). A
  rebuilding replica dropping out of the engine's replica mode map, which
  during node by node upgrades stalled rebuilds and removed a healthy
  replica ([#13914](https://github.com/longhorn/longhorn/issues/13914)).
  Failed or Succeeded pods still recorded for a claim (a finished Job's,
  the virt-launcher a live migration leaves) making NodePublishVolume
  abort on every retry while no pod of the claim is Pending
  ([#13723](https://github.com/longhorn/longhorn/issues/13723)). For
  KubeVirt's `longhorn-migratable` class, which CDI fills with CSI
  clones: a clone stuck "not ready for workloads" after the copy
  ([#13335](https://github.com/longhorn/longhorn/issues/13335)), a resize
  idling after a clone or a restore
  ([#14108](https://github.com/longhorn/longhorn/issues/14108)), and an
  expansion not refused during a clone
  ([#14065](https://github.com/longhorn/longhorn/issues/14065)). Expansion
  snapshot names colliding across volumes
  ([#13824](https://github.com/longhorn/longhorn/issues/13824)). The
  admission webhook failing every `backups.longhorn.io` create with EOF,
  seen on Canal too
  ([#14287](https://github.com/longhorn/longhorn/issues/14287)).
- **Fixes that do not apply here**: the webhook CA regenerated on
  upgrade from a dynamiclistener ECDSA CA
  ([#14120](https://github.com/longhorn/longhorn/issues/14120); only
  installs that began at 1.11.2 or earlier have one); disk health not collected when the data path is not itself a
  mount point (#14311; node_base mounts the data disk at
  `/var/lib/longhorn`); I/O stalls on Rocky Linux 9.7 (#13927; the nodes
  run Leap Micro 6.2); the webhook refusing to disable scheduling on, and
  so to delete, a Longhorn node whose Kubernetes Node is gone (#14029;
  `mainbus rebuild` disables scheduling while the Node still exists); and
  the V2, sharding, backing image, system backup, DR volume, RWX share manager and Talos fixes.

### The upgrade, step by step

Upgrade a non-production installation first, with the same steps, and leave
it running before you upgrade the next. `<env>` is the environment. Every
`kubectl` here only reads.

**0. Baseline.**

```sh
mainbus smoke -e <env>                 # green, or stop: fix first, upgrade later
eval "$(bin/mainbus env <env>)"      # KUBECONFIG and the release's kubectl
```

Then the checks under "Before" above, and record, for comparison after:

```sh
kubectl -n longhorn-system get volumes.longhorn.io \
  -o custom-columns=NAME:.metadata.name,PVC:.status.kubernetesStatus.pvcName,STATE:.status.state,ROBUSTNESS:.status.robustness,NODE:.status.currentNodeID,REPLICAS:.spec.numberOfReplicas,ENGINE:.status.currentImage
kubectl -n longhorn-system get settings.longhorn.io current-longhorn-version \
  concurrent-automatic-engine-upgrade-per-node-limit
kubectl -n longhorn-system get helmrelease longhorn
```

**Stop** if any volume is `faulted` or `degraded`, a Backup of the last
day is missing or failed, a node has too little CPU free, or `mainbus smoke` is
not green. A backup of `forgejo-data` and `vaultwarden-data` (Longhorn UI, or a
Backup each) completed is the last thing before the push. A first, full backup
of 5 GB can take 40 minutes. If `code.ref` is a branch, Flux starts the upgrade
within 10 minutes of the push, not when `mainbus up` runs: push only when the
backups are complete.

**1. Push** the commit with the new version, or point `code.ref` at the
release that has it, and run `mainbus up -e <env>`. From here on never point
Flux at code with the older chart (a `mainbus up` with an older `code.ref` or
`MAINBUS_CODE_REF`): the older managers refuse to start ("The path" above).

**2. The manager** (minutes). Watch:

```sh
kubectl -n longhorn-system get helmrelease longhorn -w
kubectl -n longhorn-system get pods -o wide -w
kubectl -n longhorn-system get events --sort-by=.lastTimestamp | tail -30
```

Expected: the HelmRelease Ready at the new chart inside its 10 minute
timeout; every `longhorn-manager`, CSI and UI pod on the new images (a few CSI
pods may still be starting when the HelmRelease is Ready); the post-upgrade Job
complete; then:

```sh
kubectl -n longhorn-system get settings.longhorn.io current-longhorn-version -o jsonpath='{.value}'   # the new version
kubectl -n longhorn-system get settings.longhorn.io concurrent-automatic-engine-upgrade-per-node-limit -o jsonpath='{.value}'   # 1
```

The volumes keep their I/O through this step: the engines run in the
instance-manager pods, which the chart does not restart. **Stop** if the
HelmRelease is not Ready. With `retries: 0` Flux neither retries nor
rolls back: the release stays where it failed ("No rollback by Flux"
above, which has the commands). Do not revert the version in Git (the
downgrade the managers refuse, "The path" above). Read the managers'
logs, fix forward, then reset the retries with the new version still in
Git.

**3. The engines** (one volume per node at a time). The new
engine image is first deployed on every node, then each volume moves to it:

```sh
kubectl -n longhorn-system get engineimages.longhorn.io        # the new one deployed, nodes all
watch -n 10 "kubectl -n longhorn-system get volumes.longhorn.io \
  -o custom-columns=NAME:.metadata.name,STATE:.status.state,ROBUSTNESS:.status.robustness,ENGINE:.status.currentImage"
# done when only the new image is left:
kubectl -n longhorn-system get volumes.longhorn.io -o jsonpath='{range .items[*]}{.status.currentImage}{"\n"}{end}' | sort | uniq -c
```

What to watch, per volume:

- an attached volume is **live** upgraded: it stays attached, its pod is
  not restarted (`kubectl get pods -A` restart counts against step 0), and
  it may show extra Replica objects for a while (the live upgrade's), then
  back to the environment's `storage.replicas` (Flux variable
  `storage_replicas`);
- a detached volume is upgraded **offline**, with no attach;
- a `degraded` volume waits until it is healthy, and a volume whose
  upgrade keeps failing holds up the rest of its node ("The order"
  above): the volume's events (`kubectl -n longhorn-system describe
  volumes.longhorn.io <name>`) and `kubectl -n longhorn-system logs
  -l app=longhorn-manager -c longhorn-manager --prefix --tail=2000 | grep
  -i upgrade` (every manager, each line naming its pod; with `-l` kubectl
  reads only 10 lines a pod unless `--tail` says otherwise) say why;
  Longhorn's UI has the manual "Upgrade Engine" for that one volume;
- old `instance-manager` pods stay only on nodes where a volume attached
  before the upgrade still runs, and go when it detaches (expected);
- `MainBusLonghornVolumeDegraded` and `MainBusLonghornVolumeFaulted` stay
  quiet (Alertmanager; `mainbus smoke` lists what fires).

**Stop** on any `faulted` volume: nothing more moves until it is
understood (https://docs.hardstaq.com/mainbus/backups.html#restore, is the way back for its data).

**4. After.** In this order, each green before the next:

```sh
mainbus smoke -e <env>                         # the platform as a whole, read only
mainbus drill -e <env> --drill pitr              # a new Cluster on new Longhorn volumes, restored from the backup store
mainbus test-customer-network -e <env>         # the customer boundary with the new chart's NetworkPolicies
```

The PITR drill restores the database's backups onto volumes the
new Longhorn creates and attaches (a fresh claim of `longhorn-nobackup`,
and the drill's cleanup deletes them). Then by hand: one Backup of a
`longhorn` volume restored into a new claim with
`scripts/backup-restore.py volume` (https://docs.hardstaq.com/mainbus/backups.html#restore), its
files the same; and a V1 volume attached on every node in turn (a pod with a
volume rescheduled), which is the 3260 path of each node's initiator.

On a non-production installation, go further before the next one: `mainbus
stop` then `mainbus start` on a local environment, no volume left degraded;
`mainbus drill --drill etcd-restore`; `mainbus maintain` and `mainbus rebuild
--node <one>` (a node drained and back: its replicas rebuilt on the new
engine); and, with VMs, KubeVirt's CirrOS example
([../vms/README.md](../vms/README.md)) imported, live migrated there and back,
and a CSI clone of its disk attached.

**What to expect.** On a three node installation with 20 volumes the managers
were ready after about 90 seconds and the new engine image was on every node
less than a minute later. Once every node had room for its second
instance-manager, all volumes were on the new engine after about 1.5 minutes.

**When a node has too little CPU free,** the upgrade stops half way:

- That node's new instance-manager stays in `error` (`OutOfcpu`), retried with
  a backoff. No attached volume with a replica there moves to the new engine
  ("invalid instance manager ... state error"), and with one volume per node at
  a time the first one holds up the rest. The volumes stay healthy on the old
  engine and nothing alerts, because the data path does not change; `mainbus
  smoke` checks the instance-managers and the engine image.
- A volume that reattaches meanwhile gets its new replica on that node's new
  instance-manager, which cannot start, and runs `degraded` on one replica
  until it does.
- Rolling updates wait for the same CPU. A Deployment whose surge pod fits
  nowhere times out and is rolled back, and what depends on it waits.

The way out is room, not a rollback: lower the CPU requests in the
environment's `sizing` section and run `mainbus up -e <env>`. The instance-manager
starts, and the volumes move by themselves. Managers on the new version with
volumes on the old engine are a supported state meanwhile.

## Dashboard

[longhorn.json](../monitoring-metrics/dashboards/longhorn.json) in Grafana's folder MainBus. Longhorn's own metrics are not scraped ("Monitoring" above), so it reads the Volumes' robustness (`kube_longhorn_volume_robustness`, kube-state-metrics), a list of every Volume not healthy, the fullest claims (`kubelet_volume_stats_*`), Longhorn's pods and its logs. No capacity per node, no I/O and no backup state: those need the managers' metrics. The customer volumes' backups are on [customer-backups.json](../monitoring-metrics/dashboards/customer-backups.json).

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
