# vms: virtual machines (KubeVirt)

Virtual machines on the same cluster as the containers: one platform for both,
less flexible than a classic hypervisor. KubeVirt runs each VM as QEMU/KVM
inside a pod (`virt-launcher`), CDI (the Containerized Data Importer) imports
VM disks into PVCs, and Longhorn gives them migratable volumes.

The component is optional per environment ("Turning the VM component on and
off"). It needs `/dev/kvm` on the nodes, that is nested virtualisation where
the nodes are virtual machines. Hetzner Cloud servers have none, and MainBus
does not offer the component on AWS, so it runs on libvirt. Before you rely on
it, run a VM with your own image on a non-production installation: import,
start, console, node maintenance, and a restore of its disk ("A test VM", "Limits").

| | |
|---|---|
| KubeVirt | 1.10.0, operator manifest `kubevirt-operator.yaml` of the release, vendored unchanged; `virt-operator` pinned by digest |
| CDI | 1.66.1, operator manifest `cdi-operator.yaml` of the release, vendored unchanged; `cdi-operator` pinned by digest |
| Storage | StorageClass `longhorn-migratable` (ReadWriteMany, Block, `migratable: "true"`), ADR-0015; CDI's virt-default class, CSI clone ("CDI's storage") |
| Command line | `virtctl` 1.10.0 in the pinned workstation tools (`~/.cache/mainbus/bin/<release>`) |
| UI | Headlamp with the community plugin `stianfro-headlamp-kubevirt` 0.1.0 ([headlamp README](../headlamp/README.md), "KubeVirt plugin") |
| Namespaces | `kubevirt`, `cdi` (`operators/namespace-*.yaml`, applied by `vms-operators`, so only where the VM component is selected); VMs live in the users' own namespaces |
| Flux Kustomizations | `namespaces`, then `vms-operators` (`operators/`), then `vms` (`instance/`, also after `longhorn`) |
| Example | [examples/cirros-vm.yaml](examples/cirros-vm.yaml), never applied by Flux |

Versions come from [releases/v0.2.0.yaml](../../releases/v0.2.0.yaml)
(`vms`, `toolchain.workstation.virtctl`, `cluster_ui.headlamp.plugins.kubevirt`).
`mainbus test` fails if a vendored manifest differs from the release's
(`manifest_sha256`), if the operator images or the version the manifests
deploy drift from the release file, if `virtctl` is not KubeVirt's version,
or if the StorageClass or the example lose the parameters below.

## Layout and order

```
platform/vms/
  operators/            vms-operators: the namespaces kubevirt and cdi, the two operators, the KubeVirt and CDI CRDs, monitor-account
    kubevirt/           kubevirt-operator.yaml as released; kustomization.yaml pins
    cdi/                cdi-operator.yaml as released;      the image, drops the Namespace
  instance/             vms: the KubeVirt and CDI resources, StorageClass longhorn-migratable
  examples/             a test VM, applied by hand only
```

```
namespaces ──> vms-operators (wait: both operators Ready) ──┐
longhorn ──────────────────────────────────────────────────────┴─> vms (KubeVirt and CDI Available)
```

The operators install everything else themselves from the custom resources:
virt-api, virt-controller, virt-handler (a DaemonSet), virt-exportproxy, the
VM CRDs (`VirtualMachine`, `VirtualMachineInstance`, ...), and CDI's
apiserver, controller, uploadproxy and the `DataVolume` CRD. `vms`
becomes Ready only when both report `Available` (`healthCheckExprs`), so a
dependent Kustomization never sees a half-installed KubeVirt. Nothing waits
by time: each step waits for what it needs.

**Why vendored manifests.** Neither project has an official Helm chart; the
release manifests are what upstream supports. They stay byte for byte as
published, so an upgrade is: download the new release's files, replace them,
update the version, `manifest_sha256` and the image digest in the release
file and the `images:` entry, and run `mainbus test`. MainBus's changes are
Kustomize patches next to them: the image digest, and the Namespace removed
(it lives in `operators/namespace-<name>.yaml`, with the upstream labels).

## Configuration

**KubeVirt** ([instance/kubevirt.yaml](instance/kubevirt.yaml)):

- **No feature gates.** Every node needs `/dev/kvm` (on libvirt the host has
  nested virtualisation on, and the node VMs are `host-passthrough`); there is
  no software emulation. Live migration, DataVolumes and the serial console
  need no gate in 1.10; Beta gates are on by default.
- **`evictionStrategy: LiveMigrateIfPossible`:** a drain (`mainbus maintain`)
  live-migrates VMs on migratable volumes and shuts down the rest, which
  their run strategy starts on another node. KubeVirt's default, `None`,
  never tries to migrate; `LiveMigrate` would block the drain on any VM with
  a ReadWriteOnce disk until the 900 s drain timeout.
- **virt-template off** (`virtTemplateDeployment.enabled: false`): the Beta
  gate `Template` would add two pods for VirtualMachineTemplates, unused here.
- **`infra.replicas` per environment** (`virtualization.infra_replicas` in
  `environment.yml`, `${virtualization_infra_replicas}`): the replicas of
  virt-api, virt-controller and virt-exportproxy. KubeVirt's default is 2; the
  libvirt sample sets 1. virt-operator is a Deployment of the manifest (2
  replicas, leader-elected) and not governed by it.

**CDI** ([instance/cdi.yaml](instance/cdi.yaml)): the release's `cdi-cr.yaml`,
plus `scratchSpaceStorageClass: longhorn-nobackup`. Some imports (container registry
sources, uploads, HTTP servers without range requests) first write the image
to a temporary scratch PVC, which CDI always requests as Filesystem and
ReadWriteOnce. `longhorn-migratable` is Block and ReadWriteMany only, so
scratch space is pinned to `longhorn-nobackup` (Filesystem, never backed
up; platform/longhorn/README.md) rather than left to fall back to the
DataVolume's class. A plain HTTPS qcow2 import, like the
example's, streams straight into the volume through nbdkit and needs no
scratch space.

**StorageClass `longhorn-migratable`** ([instance/storageclass.yaml](instance/storageclass.yaml)):
`migratable: "true"`, `staleReplicaTimeout: "30"`, `fromBackup: ""`, the
parameters of Harvester's `harvester-longhorn` class, checked against
Longhorn 1.12.1's documentation. Longhorn makes a migratable volume only for
a PVC with `accessModes: [ReadWriteMany]` and `volumeMode: Block`; it serves
it without the NFS share-manager of filesystem RWX volumes, and attaches it
to the source and target node only for the duration of a migration. The
replica count is the environment's `storage.replicas`, taken from Longhorn's
`default-replica-count` setting (a class without `numberOfReplicas` gets it;
`platform/longhorn` sets it to `${storage_replicas}`). Not written into the
class itself, because Flux would substitute it as a number and a
StorageClass's parameters must be strings. CDI's built-in storage profile for
Longhorn recognises the class (`driver.longhorn.io/migratable`: RWX Block
first), so a DataVolume that names only the class also gets RWX Block; the
example writes both out.

### CDI's storage

CDI keeps one StorageProfile per StorageClass, which it creates and
reconciles itself, and rates each class for virtualization in the metric
`kubevirt_cdi_storageprofile_info`. A class is `degraded` unless it has
ReadWriteMany and a smart clone (snapshot or CSI clone); the alert
`CDIDefaultStorageClassDegraded` fires while neither the cluster default
class nor the virt-default class is free of that rating. In CDI
1.66.1's source: `pkg/controller/storageprofile-controller.go` (`computeMetrics`,
`hasSmartClone`, `reconcileCloneStrategy`) and
`pkg/monitoring/rules/alerts/operator.go`.

`longhorn-migratable` carries two annotations for it (metadata, so they can
change on a live class; the parameters cannot):

- **`storageclass.kubevirt.io/is-default-virt-class: "true"`:** CDI's class
  for VM disks. A DataVolume for a VM disk that names no class gets
  `longhorn-migratable`; everything else keeps the cluster default,
  `longhorn`. Exactly one class has it (`mainbus test`): with several, CDI
  takes the newest.
- **`cdi.kubevirt.io/clone-strategy: csi-clone`:** a DataVolume cloned into
  this class from a PVC is a CSI clone (`dataSource: PersistentVolumeClaim`),
  done by Longhorn, instead of CDI's host-assisted copy (a source and a target
  pod streaming the data). CDI counts it as a smart clone once the `CSIDriver`
  `driver.longhorn.io` exists, which Longhorn installs. On data engine v1
  Longhorn's clone is still a full copy of the data (`cloneStatus.state` goes
  to `copy-completed-awaiting-healthy`), just not through CDI's pods; the
  instant linked clone is v2 only. CDI falls back to the host-assisted copy on
  its own when the source has another CSI driver or volume mode.

So `longhorn-migratable` is RWX with a smart clone: not degraded, and the
alert does not fire.

**The VolumeSnapshotClass and the other two classes.** Longhorn has one
VolumeSnapshotClass, `longhorn-offsite`, the cluster's default, of type `bak`:
each snapshot is a Longhorn backup to the backup store (ADR-0045;
[../longhorn/README.md](../longhorn/README.md), "Snapshots
(VolumeSnapshots)"). CDI's own pick, when a class has no annotation and its
profile no `cloneStrategy`, is `snapshot` as soon as a VolumeSnapshotClass of
the class's driver exists, and `copy` (host-assisted) when none does (CDI
1.66.1, `pkg/controller/clone/planner.go`). With `bak`, a `snapshot` clone
would be a backup to the store and a restore, slow and through the gateway. So
`longhorn` and `longhorn-nobackup` carry `cdi.kubevirt.io/clone-strategy:
copy` (on `longhorn` through Longhorn's chart, `persistence.annotations`);
`longhorn-migratable` has `csi-clone`, which never uses a snapshot.

**Why an annotation and not a StorageProfile in Git.** CDI documents both
(`doc/storageprofile.md`); the profile's `spec.cloneStrategy` takes
precedence over the annotation, which takes precedence over CDI's own pick,
and either ends up in the profile's `status.cloneStrategy`, which is what
the cloner and the metric read. The annotation lives on an object Flux
already owns outright. A StorageProfile from Git would be an object CDI
creates and updates too, and its CRD is not in the vendored operator
manifest: cdi-operator creates it at run time from the CDI resource, so the
profile could not be applied together with the CDI resource in `vms`
(the dry run fails on an unknown kind) and would need a Kustomization of
its own after `vms`. The annotation needs neither.

**`longhorn`, the cluster default, is left degraded.** Its profile is
ReadWriteOnce Block only (`driver.longhorn.io`), and a smart clone would not
give it ReadWriteMany; the alert needs only one of the two classes healthy.
It is Longhorn's chart's class, used by the non-VM workloads whose volumes
are backed up; `longhorn-nobackup` (the rest, CDI's scratch space) has the
same profile. Their pinned `copy` is no smart clone either.

### Block volumes and non-root pods

Every RKE2 server runs with `nonroot-devices: true`
(`/etc/rancher/rke2/config.yaml.d/40-nonroot-devices.yaml`, written by the
`rke2_server` role), which RKE2 renders into its containerd config as
`device_ownership_from_security_context = true` under
`[plugins.'io.containerd.cri.v1.runtime']` (containerd 2.x). Without it, a
DataVolume on `longhorn-migratable` never imports.

Why: Kubernetes applies `fsGroup` to filesystem volumes only. A Block PVC
reaches the container as a device node with the host's ownership,
`root:disk` (0:6) mode 0660. CDI's importer runs as uid 107 with no
`fsGroup` and no supplementary groups, so it cannot open it:

```
blockdev: cannot open /dev/cdi-block-volume: Permission denied
```

With the option, containerd gives the device node inside the container the
container's `runAsUser` and `runAsGroup` (107 for the importer); the host's
node is unchanged. This is what CDI documents
(`doc/block_cri_ownership_config.md`, which quotes this very error), and what
Harvester sets. The cause is the file permissions, not SELinux: the nodes
log no AVC denial for it.

- **A flag, not a containerd template.** RKE2 also accepts a
  `config-v3.toml.tmpl` that starts with `{{ template "base" . }}`, but its
  base (k3s `ContainerdConfigTemplateV3`, in RKE2 v1.36.5) already declares
  `[plugins.'io.containerd.cri.v1.runtime']` and sets this key from the
  flag. Appending the table again is a table declared twice, which TOML
  rejects, so containerd would not start; overriding it would mean copying
  the whole base and losing RKE2's updates to it. `mainbus test` refuses a
  containerd template that drops the base or redeclares that table.
- **Applying it.** A new server gets the drop-in before RKE2 first starts.
  On a running server RKE2 reads it only when it restarts, so the role reads
  what the running containerd uses (`crictl info`) and, if the option is
  off, restarts `rke2-server` there: one server at a time, the cluster
  checked before and after (the API through the VIP, every node Ready,
  etcd healthy, as in `cluster_access`), the run stopped at the first
  failure. Containers keep running across it (`KillMode=process`).
- **Scratch space is not affected.** CDI's scratch PVC is always
  Filesystem and ReadWriteOnce (on `longhorn`, above), and CDI sets
  `fsGroup: 107` on the importer whenever it mounts one, so Kubernetes
  makes it writable.
- **Nor are the VMs.** `virt-launcher` runs as 107:107, and virt-handler sets
  the ownership of a VM's block devices itself, to the same 107:107.

### SELinux on Leap Micro

The nodes run SELinux enforcing (RKE2's `selinux: true`, `rke2-selinux`).
KubeVirt 1.10.0 (as 1.9.1) needs `container-selinux` 2.170.0 or newer on
SELinux nodes (KubeVirt's getting started guide, "SELinux support"). Its former custom policy
(`virt_launcher.process`) is gone from the code: `virt-launcher` runs with
the runtime's default container type unless `selinuxLauncherType` is set
(`pkg/virt-controller/services/template.go`), which is left empty here, as in
Harvester's KubeVirt chart. The nodes have `container-selinux` 2.239.0 and
`rke2-selinux` 0.23 (slemicro). If a `virt-launcher` pod fails, look for
denials on its node: `ausearch -m avc -ts recent`.

## Resources

What the components request, on three nodes with
`virtualization.infra_replicas: 1`. The operands' requests are set by MainBus
(`customizeComponents` patches in
[instance/kubevirt.yaml](instance/kubevirt.yaml) and
[instance/cdi.yaml](instance/cdi.yaml)), sized from measurements: the median
container working set and CPU over 6 h, rounded up (memory to 16 MiB, CPU to
5m). The two operators keep the vendored manifests' requests, set again with
the same values by a strategic merge patch each, inline in
[operators/kubevirt/kustomization.yaml](operators/kubevirt/kustomization.yaml)
and [operators/cdi/kustomization.yaml](operators/cdi/kustomization.yaml), so
that an environment can change them without touching the vendored files. None
sets a limit.

Every request in the table is the code's default. An environment overrides
one in its environment.yml as `sizing.vms.<container>`, for example
`sizing.vms.virt-handler.requests.memory` or
`sizing.vms.virt-operator.requests.cpu`
(ADR-0044;
[Environments](https://docs.hardstaq.com/mainbus/environments.html#the-sizing-section), "The sizing section";
platform/sizing.md lists every key and its default).

| Component | Replicas | CPU each | Memory each | Measured (median) | Operator's own | Total |
|---|---|---|---|---|---|---|
| virt-operator (manifest) | 2 | 10m | 450 MiB | 192 and 276 MiB, 1 to 10m | | 20m, 900 MiB |
| virt-api | 1 | 5m | 224 MiB | 215 MiB, 2m | 5m, 500 MiB | 5m, 224 MiB |
| virt-controller | 1 | 5m | 96 MiB | 92 MiB, 2m | 10m, 275 MiB | 5m, 96 MiB |
| virt-exportproxy | 1 | 5m | 16 MiB | 14 MiB, 0m | 5m, 150 MiB | 5m, 16 MiB |
| virt-handler (DaemonSet) | 3 | 5m | 96 MiB | 80 to 88 MiB, 1m | 10m, 325 MiB | 15m, 288 MiB |
| **KubeVirt** | | | | | | **50m, 1524 MiB** |
| cdi-operator (manifest) | 1 | 100m | 150 MiB | 102 MiB, 2m | | 100m, 150 MiB |
| cdi-apiserver | 1 | 5m | 32 MiB | 19 MiB, 1m | 100m, 150 MiB | 5m, 32 MiB |
| cdi-deployment | 1 | 10m | 112 MiB | 99 MiB, 6m | 100m, 150 MiB | 10m, 112 MiB |
| cdi-uploadproxy | 1 | 5m | 16 MiB | 12 MiB, 0m | 100m, 150 MiB | 5m, 16 MiB |
| **KubeVirt and CDI** | | | | | | **170m, 1834 MiB (1.8 GiB)** |

The operators' own values came to 470m and 3400 MiB. virt-handler grows
with the VMs on its node; it was measured with one or two small test VMs
running. With KubeVirt's defaults (2 infra replicas, virt-template on)
KubeVirt alone would request 85m and 1988 MiB: 15m and 336 MiB more for the second
virt-api, virt-controller and virt-exportproxy, 20m and 128 MiB for virt-template.
Requests are reservations, not use.

Per VM, while it runs: a `virt-launcher` pod requesting the guest's memory
plus KubeVirt's computed overhead (some 200 to 300 MiB for a small VM) and
1/10 of a CPU per vCPU (`cpuAllocationRatio` 10). The example (1 vCPU,
1 GiB) asks about 100m and 1.3 GiB. While a disk imports, an importer pod in
the VM's namespace requests 100m and 60 MB (limits 750m, 600 MB, CDI's
defaults).

## Access (RBAC)

KubeVirt and CDI ship ClusterRoles that aggregate into Kubernetes' `admin`,
`edit` and `view` (`kubevirt.io:view`, `cdi.kubevirt.io:view`;
`roleAggregationStrategy` left at `AggregateToDefault`). So, with
[platform/cluster-access](../cluster-access/README.md):

| authentik group | Can | Cannot |
|---|---|---|
| `mainbus-admins` (`cluster-admin`) | everything: create, start, stop, migrate, console, delete | |
| `mainbus-viewers` (`view`) | list and read VMs, VM instances, migrations, snapshots, exports, instance types and preferences, DataVolumes, data sources and storage profiles; a running guest's OS information (`guestosinfo`, if the guest agent runs), file system and user lists | start, stop, restart, migrate, pause (all `update` on `subresources.kubevirt.io`); the serial console and VNC; create, edit or delete anything; upload disk images |

From KubeVirt 1.9.1's `pkg/virt-operator/resource/generate/rbac/cluster.go`
(1.10.0 only adds `virtualmachines/removememorydump` to admin and edit)
and CDI 1.66.1's `pkg/operator/resources/cluster/rbac.go`. CDI also lets
every authenticated user read `cdiconfigs` and `storageprofiles`
(`cdi.kubevirt.io:config-reader`). In Headlamp, viewers see the plugin's
lists and details; its action buttons and the console fail with the API's
"forbidden". (The plugin decides whether KubeVirt is installed by reading
the `virtualmachines.kubevirt.io` CRD, which `view` does not allow; it treats
only "not found" as absent, so a viewer's "forbidden" still shows the views:
`main.js` of 0.1.0.)

## A test VM

The example, [examples/cirros-vm.yaml](examples/cirros-vm.yaml): CirrOS
0.6.3 imported by a DataVolume over HTTPS (checked against the published
sha256) onto a 1 GiB `longhorn-migratable` volume, and a VM with 1 vCPU and
1 GiB, created stopped. It needs outbound HTTPS to `download.cirros-cloud.net`
from the cluster. With the admin kubeconfig or a `mainbus-admins` login, from
the code checkout:

```sh
ENV=<env>                         # an environment with the VM component
eval "$(bin/mainbus env $ENV)"    # KUBECONFIG, and the release's pinned tools first on PATH

kubectl create namespace vms-test
kubectl apply -f platform/vms/examples/cirros-vm.yaml

# The import: ImportScheduled, ImportInProgress (with a percentage), Succeeded.
kubectl -n vms-test get datavolume cirros-root -w
kubectl -n vms-test get pvc cirros-root        # RWX, Block, longhorn-migratable

virtctl -n vms-test start cirros
kubectl -n vms-test get vm,vmi -o wide -w      # Running, with its node and IP

# Serial console: log in as cirros, password gocubsgo (CirrOS's default).
# Leave with Ctrl+].
virtctl -n vms-test console cirros

# Optional: live migration to another node, then check the new node.
virtctl -n vms-test migrate cirros
kubectl -n vms-test get virtualmachineinstancemigrations -w
kubectl -n vms-test get vmi cirros -o wide

virtctl -n vms-test stop cirros
kubectl delete namespace vms-test              # the VM, the DataVolume and its volume
```

`kubectl delete namespace` removes everything the example created: the
volume's class reclaims with `Delete`. To keep the disk and remove only the
VM, `kubectl -n vms-test delete vm cirros` (a standalone DataVolume is
not owned by the VM).

In the browser: sign in at `https://console.<domain>` (a `mainbus-admins` user),
open **Virtualization** in the sidebar: Virtual Machines, VM Instances,
Migrations and DataVolumes, with start, stop, restart, migrate and a serial
console on a VM's page.

## Monitoring

Both operators write their own ServiceMonitor and PrometheusRule; Alloy
reads every ServiceMonitor in the cluster (platform/monitoring-collector) and
Prometheus loads every PrometheusRule (`ruleNamespaceSelector: {}` in
platform/monitoring-metrics), so nothing in the monitoring stack names KubeVirt
or CDI.

**KubeVirt.** virt-operator writes, in `kubevirt`, the ServiceMonitor
`prometheus-kubevirt-rules` (port `metrics` of the Service
`kubevirt-prometheus-metrics`: virt-operator, virt-api, virt-controller,
virt-handler; HTTPS without a token, `insecureSkipVerify`), the
PrometheusRule `prometheus-kubevirt-rules` (KubeVirt's upstream alerts:
`VirtAPIDown`, `VirtControllerDown`, `VirtHandlerDown`, `VirtOperatorDown`,
`LowKVMNodesCount`, `VMCannotBeEvicted`, `GuestFilesystemAlmostOutOfSpace`
and the others, each with a `runbook_url` on kubevirt.io), and a Role and
RoleBinding `kubevirt-monitoring`. It does so only if the KubeVirt
resource's `monitorNamespace` exists and holds a ServiceAccount named
`monitorAccount` when it builds the install strategy
(`getMonitorNamespace`, `pkg/virt-operator/resource/generate/install/strategy.go`,
release-1.9); the defaults (`openshift-monitoring` or `monitoring`,
`prometheus-k8s`) do not exist here. So
[instance/kubevirt.yaml](instance/kubevirt.yaml) sets `monitorNamespace` and
`serviceMonitorNamespace` to `kubevirt` and `monitorAccount` to
`monitor-account`, a ServiceAccount declared with the operators
([operators/monitor-account.yaml](operators/monitor-account.yaml)), which
`vms-operators` applies before `vms` creates the resource. No pod
runs as it and it has no token; the RoleBinding gives it read access to
services, endpoints and pods in `kubevirt`, which nothing uses. Alloy
needs no grant: its ClusterRole reads those in every namespace, and the
ServiceMonitor references no Secret.

`vms` does not wait for the monitoring stack. virt-operator restarts
itself when the ServiceMonitor or PrometheusRule CRD appears
(`pkg/virt-operator/application.go`, `configModificationCallback`), so a
fresh install where the monitoring stack comes later still gets both.
The three fields are part of the install strategy's ID
(`AdditionalProperties`, `pkg/virt-operator/util/config.go`), so changing
them rebuilds the strategy. The PrometheusRule is written only while the
`VMStatsCollector` gate is off. `mainbus test` holds the three fields, the
ServiceAccount, the gate and that `vms` does not wait for the
monitoring stack; the rest is upstream's behaviour.

KubeVirt's rules, like CDI's, count `up` with `or vector(0)`: if the scrape
fails, `LowVirtOperatorCount`, `LowVirtAPICount` and the other `Low*Count`
and `NoReady*` alerts fire (KubeVirt 1.9's `Virt*Down` read the pods'
phase from kube-state-metrics instead). After the installation, check that
none of these alerts fires.

**CDI.** cdi-operator writes its ServiceMonitor (`cdi/service-monitor-cdi`)
and PrometheusRule (`cdi/prometheus-cdi-rules`, CDI's upstream alerts, among
them `CDIOperatorDown`, `CDINoDefaultStorageClass` and
`CDIDefaultStorageClassDegraded`, the last one answered in "CDI's
storage"). The ServiceMonitor authenticates with the Secret
`cdi-metrics-reader-token`; `instance/monitoring-scrape.yaml` lets Alloy
`get` that one Secret, without which nothing in `cdi` is scraped and those
alerts fire on missing data.

How the upstream alerts are routed, and what they are outside MainBus's
own alert tests: [Alerts](https://docs.hardstaq.com/mainbus/alerts.html#upstream-rules), "Upstream rules".

## Operating

```sh
kubectl -n flux-system get kustomization vms-operators vms
kubectl -n kubevirt get kubevirt kubevirt -o jsonpath='{.status.phase}{"\n"}'   # Deployed
kubectl get cdi cdi -o jsonpath='{.status.phase}{"\n"}'                          # Deployed
kubectl -n kubevirt get pods -o wide
kubectl -n cdi get pods
kubectl get nodes -L kubevirt.io/schedulable                                     # true on each node
kubectl -n kubevirt logs ds/virt-handler
kubectl -n kubevirt get servicemonitor,prometheusrule,role,rolebinding | grep -E 'kubevirt-(monitoring|rules)'
kubectl -n kubevirt get kubevirt kubevirt -o jsonpath='{.status.observedDeploymentConfig}' \
  | grep -oE '"(MonitorNamespace|MonitorAccount|ServiceMonitorNamespace)":"[^"]*"'   # the three fields
```

The install strategy is built by a short Job virt-operator starts
(`--dump-install-strategy`), not by virt-operator itself, so a missing
ServiceAccount is logged there ("failed to create ServiceMonitor
resources") and not in `deploy/virt-operator`'s logs. The fields
observed but no ServiceMonitor or rules: the strategy was built without
the ServiceAccount, or virt-operator has not yet seen the Prometheus
Operator CRDs.

## Turning the VM component on and off

The component is per environment and optional: it runs exactly where
`environment.yml` has a `virtualization` section, and then
`clusters/<env>/platform.yaml` lists `../components/vms` (`mainbus test` and
`mainbus check` refuse the two disagreeing).

**On.** Add the `virtualization` section and `../components/vms` in one
commit, push the environment repository, run `mainbus up -e <env>`: it
publishes `virtualization_infra_replicas` in the ConfigMap
`mainbus-environment`, and Flux installs `vms-operators`, then `vms`
("Layout and order"). Until the ConfigMap has the variable, `vms` fails on
it (strict substitution); nothing else waits for it.

**Off, on a running installation.** Flux alone cannot remove it cleanly.
Taking `../components/vms` out makes the Kustomization `platform` delete
`vms` and `vms-operators` in one pass, and kustomize-controller finalizes
each on its own: `dependsOn` orders applies, not deletions
(kustomize-controller v1.10.2, `finalize`). With the default deletion
policy (`MirrorPrune` with `prune: true`) each deletes its inventory at
once, so the operators, their RBAC and their CRDs go while virt-operator and
cdi-operator are still uninstalling: the KubeVirt and CDI resources stay
`Terminating` on their finalizers (`foregroundDeleteKubeVirt`,
`operator.cdi.kubevirt.io`), their CRDs with them, virt-api, virt-handler
and CDI's deployments keep running without an operator, and the
APIServices (`v1.subresources.kubevirt.io`, `v1beta1.upload.cdi.kubevirt.io`)
and admission webhooks (`virt-api-*`, `virt-operator-validator`, `cdi-api-*`)
are left behind; once their pods go, an unavailable APIService blocks every
namespace deletion in the cluster and the webhooks fail every request they
match. Upstream's order is the resource first, the operator after
(kubevirt.io user guide, "Updating and deletion"). The namespaces `kubevirt`
and `cdi` are never pruned (`kustomize.toolkit.fluxcd.io/prune: disabled`).

So:

- **`vms` and `vms-operators` have `deletionPolicy: Orphan`.** Deleted,
  they leave KubeVirt and CDI as they are, running.
- **`mainbus up` removes them in order** where the component is off (the
  `flux` role's `tasks/vms-off.yml`, after the Flux sync). It waits up to
  two minutes for Flux to have deleted `vms` and `vms-operators`, and stops
  if they are still there; it checks this once already before it publishes
  the ConfigMap `mainbus-environment` (`tasks/vms-off-wait.yml`), so the
  ConfigMap never loses `virtualization_infra_replicas` while `vms` still
  substitutes it. It stops, deleting nothing, if anything the uninstall
  would take with it exists, and names it: a VirtualMachine,
  VirtualMachineInstance, VirtualMachineInstanceReplicaSet,
  VirtualMachinePool, VirtualMachineSnapshot or its content (whose
  VolumeSnapshots, through `longhorn-offsite`, can be Longhorn backups in
  the store), VirtualMachineExport, DataVolume or DataImportCron. It deletes the KubeVirt and CDI resources and waits (15 minutes at
  most) while the operators uninstall everything they installed (the VM
  CRDs and with them every VM object, the APIServices, the webhooks, their
  ServiceMonitors and rules). Only then it deletes what `vms` and
  `vms-operators` applied, found by Flux's labels
  (`kustomize.toolkit.fluxcd.io/name`): the operators, their RBAC, the
  `KubeVirt` and `CDI` CRDs, the PriorityClass `kubevirt-cluster-critical`,
  the StorageClass `longhorn-migratable`, the namespaces `kubevirt` and
  `cdi`. Last it checks that no CRD of `kubevirt.io`, neither namespace and
  no APIService or webhook of KubeVirt or CDI is left. Where the component
  never ran it only reads (four `kubectl get`); a second run finds nothing
  to do.
- **Both resources have `uninstallStrategy: BlockUninstallIfWorkloadsExist`.**
  Neither operator defaults it, and without it a deletion goes through with
  VMs and DataVolumes present and the uninstall deletes them, with the
  volumes the DataVolumes own (KubeVirt release-1.10,
  `pkg/virt-operator/webhooks/webhook.go`: an empty strategy passes; CDI
  release-v1.66, `pkg/apiserver/webhooks/cdi-validate.go`: only this value
  checks for DataVolumes). With it, even a `kubectl delete` by hand is
  refused while VMs, VM instances, VM instance replica sets or DataVolumes
  exist.

The steps, for an environment that runs the component:

1. Flux has applied the two settings above: `kubectl -n flux-system get
   kustomization vms vms-operators -o
   custom-columns=NAME:.metadata.name,POLICY:.spec.deletionPolicy` shows
   `Orphan` for both. Pushing step 3 before that leaves KubeVirt half removed.
2. Keep a copy of every VM, VM snapshot and DataVolume worth keeping, then
   delete them and the rest the removal refuses on (`kubectl get
   vm,vmi,vmirs,vmpool,vmsnapshot,vmsnapshotcontent,vmexport,dv,dataimportcron -A`
   is empty). A PersistentVolumeClaim on
   `longhorn-migratable` that no DataVolume owns survives: deleting the
   StorageClass does not touch bound volumes.
3. In the environment repository, in one commit: remove the
   `virtualization` section from `environment.yml` and `../components/vms`
   from `clusters/<env>/platform.yaml`; `mainbus check <env>` passes; push.
   At its next sync Flux deletes `vms` and `vms-operators`; KubeVirt keeps
   running.
4. `mainbus up -e <env>` (not before step 3 has reached Flux: until `vms`
   and `vms-operators` are gone it stops before changing anything): the
   ConfigMap loses
   `virtualization_infra_replicas`, and the role removes KubeVirt and CDI as
   above. If it stops, its message says why; fix that and run it again.

What stays: the Headlamp plugin (it decides from the
`virtualmachines.kubevirt.io` CRD whether KubeVirt is installed; "Access
(RBAC)" above), the node label `kubevirt.io/schedulable` and the other
labels and annotations virt-handler put on the nodes (unused), RKE2's
`nonroot-devices` ("Block volumes and non-root pods"; harmless for other
pods), and the `cdi.kubevirt.io/clone-strategy` annotations on the Longhorn
classes (ignored without CDI). Nothing else of MainBus needs the component:
the operators' ServiceMonitors and rules go with them, and customer
namespaces have no quota or policy for VMs.

**If the resources are stuck** (their operators went first, as Flux's
default deletion does): `mainbus up` stops at "Stop if the operators did not
uninstall". Upstream's way out is to remove the finalizer by hand
(`kubectl -n kubevirt patch kubevirt kubevirt --type=json -p
'[{"op":"remove","path":"/metadata/finalizers"}]'`, the same for `cdi cdi`)
and to delete what the operator would have: the APIServices and webhooks
above and the CRDs of `kubevirt.io`. Then `mainbus up` again, which checks
that nothing is left.

## Limits

- **Live migration.** The class, the access mode and the eviction strategy
  ask for it; rehearse a migration with your own VM before you rely on it,
  and plan for VM downtime during node maintenance. With SELinux enforcing,
  the target pod gets its own MCS level; KubeVirt's
  `migrations.matchSELinuxLevelOnMigration` is at its default (off), and is
  the setting to look at if a migration fails with an AVC denial.
- **No nightly backups.** VM disks are on `longhorn-migratable`, which joins
  no backup group (ADR-0045). Back up the data inside the VM, or take a copy
  on demand through the same VolumeSnapshotClass as every claim,
  `longhorn-offsite` (type `bak`, a Longhorn backup in the store): a
  VolumeSnapshot of a VM disk's claim, or KubeVirt's VirtualMachineSnapshot
  (the Beta gate `Snapshot` is on; KubeVirt aggregates `snapshot.kubevirt.io`
  into `admin`), which takes the default VolumeSnapshotClass of the disk's
  driver. Restore one to a test VM before you rely on it.
- **The UI** is a community Headlamp plugin: no forms to create or edit a
  VM, no snapshots, and the serial console only, no VNC. `virtctl vnc` needs
  a local VNC viewer.
- **Networking:** the pod network only (masquerade). Multus is installed
  (ADR-0013), without a NetworkAttachmentDefinition or bridge for VMs on a
  node network.
- **No images library:** no DataImportCrons or golden images; every VM
  imports its own disk.
- **Alerts** of the upstream rules about VMs in customer namespaces go to
  the operator (https://docs.hardstaq.com/mainbus/alerts.html#upstream-rules).
- **KubeVirt upgrades do not touch running VMs:** `workloadUpdateStrategy`
  is empty, so after an upgrade they keep the old `virt-launcher` until
  restarted, and `OutdatedVirtualMachineInstanceWorkloads` (warning) fires
  24 h after the upgrade until they are. Restart them in a window that suits
  their users.
- **virt-operator** keeps its 2 replicas (900 MiB of requests): the KubeVirt
  resource cannot change them, and the vendored Deployment is not patched
  for it.
