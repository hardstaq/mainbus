# customer-namespaces: the customer's namespaces, self service through Git

The customer creates its own namespaces without waiting for the operator
(ADR-0024, "Customer namespaces: self service through Git"): the MainBus UI
commits the namespace to a repository in the installation's Forgejo, Flux
applies it with an identity that can do nothing else, and Kubernetes itself
refuses whatever breaks the rules below, whoever wrote it.

| Part | Where | Applied by |
|---|---|---|
| The rules: ValidatingAdmissionPolicies and bindings | [policy/](policy) (`namespace.yaml`, `quota.yaml`, `ingress.yaml`, `service.yaml`, `certificates.yaml`, `dashboards.yaml`, `customer-objects.yaml`, `bindings.yaml`, `flux.yaml`, `databases.yaml`, `snapshots.yaml`) | Flux Kustomization `customer-policy` |
| What customers may do with databases and volume snapshots: four ClusterRoles aggregated into `admin`, `edit` and `view` (ADR-0045) | [policy/databases.yaml](policy/databases.yaml), [policy/snapshots.yaml](policy/snapshots.yaml) | `customer-policy` |
| The identity Flux applies the repository with: ServiceAccount `flux-system/customer-objects`, ClusterRole and binding | [policy/customer-objects.yaml](policy/customer-objects.yaml) | `customer-policy` |
| The repository `mainbus-operator/customer-objects`, the read-only account `mainbus-flux`, the README files, and the example `c-example` where `stage` is `lab` | [../forgejo/customer-objects/](../forgejo/customer-objects) (a Job) | `forgejo-customer-objects` |
| The account's Secrets `forgejo-flux` and `customer-objects-auth` | `clusters/<env>/secrets/customer-objects/` (generated) | `customer-objects-secrets` |
| The GitRepository and the Kustomization `customer-objects` | [sync/](sync) | `customer-objects-sync` |

```
customer-policy ──────────────────────┬─────────────┐
namespaces -> customer-objects-secrets ─┤             ├─> customer-objects-sync
forgejo ────────────────────────────────┴─> forgejo-customer-objects
                                         (the GitRepository and the Kustomization customer-objects,
                                          which applies namespaces/ as flux-system/customer-objects)
```

`forgejo-customer-objects` also waits for `customer-policy`:
its Job commits `team-access.yaml` into every namespace that lacks it, and
the repository's identity may bind `edit` and `view`, judged by the policy,
only once `customer-policy` has applied. Without that order one release could
commit the file first and leave `customer-objects` not ready until a retry.

Built into Kubernetes (ValidatingAdmissionPolicy is GA since 1.30): no extra
controller, image or webhook. The footprint is
twenty-four ValidatingAdmissionPolicies and two MutatingAdmissionPolicies
with their bindings, one ServiceAccount, the identity's ClusterRole and
four aggregated ones (databases and VolumeSnapshots, below), a Job that
runs when its content changes (10m CPU, 32 MiB requested) and one more
GitRepository for source-controller.

## The namespace model

A customer namespace is `c-<name>`:

- `<name>`: lowercase letters, digits and hyphens, 1 to 40 characters,
  starting and ending with a letter or digit (a DNS label, kept short so it
  fits in hostnames and generated names).
- Never starting with `mainbus` (the platform's prefix, ADR-0024), and never
  a platform name: the platform's namespaces without their `mainbus-` prefix
  (`authentik`, `forgejo`, `vpn`...), the upstream and Kubernetes ones
  (`kube-system`, `flux-system`, `cdi`...), and the platform hostnames
  (`auth`, `git`, `ssh-git`, `console`, `grafana`, `pass`, `vpn`, `api`).
  `mainbus test` checks the list covers `platform/namespaces` and
  `mainbus_hostnames`.
- The `c-` prefix is what keeps customer and platform namespaces apart:
  every platform namespace is `mainbus-<component>` or an upstream name, so
  none starts with `c-`.

Each customer namespace carries:

| | Value | Why |
|---|---|---|
| label `mainbus.hardstaq.com/layer` | `customer` | what the other policies select customer namespaces by |
| label `pod-security.kubernetes.io/enforce` | `baseline` | no privileged pods, host namespaces or host paths |
| label `pod-security.kubernetes.io/warn` | `restricted` | the customer sees what a hardened pod would change |
| annotation `kustomize.toolkit.fluxcd.io/prune` | `disabled` | removing it from Git never deletes it: deleting a namespace destroys its data, and the operator does it by hand (ADR-0024) |

and exactly one ResourceQuota `customer-quota`, one LimitRange
`customer-limits`, and RoleBindings to authentik groups `customer-*`: the
built-in `admin` ClusterRole for `customer-admins` (`access.yaml`), and
`edit` or `view` for `customer-developers` and `view` for `customer-viewers`
(`team-access.yaml`, "What the UI writes").

Who gets what (the groups are the customer's people,
all of them also in `mainbus-vpn-users`):

| Group | In a customer namespace | Cluster-wide |
|---|---|---|
| `customer-admins` | `admin` | the namespace list |
| `customer-developers` | `edit`: deploy, read Secrets, exec; or `view` where the namespace was made "developers: read only" (no Secrets) | the namespace list |
| `customer-viewers` | `view`: no Secrets, no exec | the namespace list |
| a `customer-<x>` group the operator made on request | whatever a customer admin binds in one namespace (a contractor, a sensitive application): not in Git unless `access.yaml` says so | nothing |

The namespace list is one ClusterRole, `mainbus-namespace-list` (get, list,
watch on namespaces, [../cluster-access/rbac.yaml](../cluster-access/rbac.yaml)),
bound to the first three groups: `kubectl get ns` and Headlamp's selector
fill, with the platform's namespace names and labels too (RBAC cannot filter
a list), and no right inside any namespace. The developer level is order and
protection from mistakes, not containment of a hostile colleague: `edit`
reads Secrets and runs pods as any ServiceAccount of its namespace, a
deployer bound to `admin` in a namespace opens `admin` to whoever writes
there, an Ingress in one namespace may name another's host, and the
namespaces reach each other on the network.

The customer's administrators get Kubernetes' built-in `admin` in their
namespaces (KubeVirt's and CDI's roles aggregate into it, so KubeVirt works
there; the same for `edit` and `view`), and nothing in any other namespace. `admin` can read but not write the quota and
the LimitRange, and cannot change the namespace itself (its labels
included); it can create RoleBindings inside the namespace, for its own
applications' service accounts, up to its own permissions (RBAC escalation
prevention).

### The groups as built

Two flat groups, `customer-developers` and `customer-viewers`, declared empty in
Git ([../authentik/blueprints/customer-groups.yaml](../authentik/blueprints/customer-groups.yaml)),
and `mainbus-vpn-users` as the base group of every person. What each means in
each tool:

| Group | Kubernetes, in a customer namespace | Namespace list | Grafana | Password manager, VPN portal | Who adds members |
|---|---|---|---|---|---|
| `mainbus-vpn-users` | nothing | no | refused alone | admitted; own VPN peers | the operator; a customer admin (member rights on this one group) |
| `customer-admins` | `admin` | yes | Viewer, Explore | admitted; portal admin | the operator |
| `customer-developers` | `edit` (`view` in a namespace made "read only") | yes | Viewer, Explore, every namespace's logs | through `mainbus-vpn-users` | a customer admin (add and remove member; never rename, delete or attributes) |
| `customer-viewers` | `view` | yes | Viewer, Explore, every namespace's logs | through `mainbus-vpn-users` | a customer admin, the same |
| `mainbus-admins`, `mainbus-viewers` | the operator's (`mainbus-viewers` is operator only) | n/a | n/a | n/a | the operator; the claim drops both for anyone not on the operator's list |
| a `customer-<x>` group the operator made on request | whatever a customer admin binds in one namespace | no | refused | none | a customer admin, when the operator gave the role the member rights on it; otherwise the operator |

The Kubernetes side is `team-access.yaml` ("What the UI writes") and the policy
rows above; the namespace list is `mainbus-namespace-list`; Grafana's side is
two exact names in the role mapping
([../monitoring-metrics/README.md](../monitoring-metrics/README.md)).
**Everybody with Grafana reads every namespace's logs**:
one Loki tenant, one Grafana organisation. Whoever must not is left out of the
two flat groups (below). The developer level protects from mistakes, not from a
hostile colleague: `edit` impersonates every ServiceAccount of its namespace and
creates their tokens (`impersonate` on `serviceaccounts`, `create` on
`serviceaccounts/token`), and the bindings policy lets a
binding name `system:serviceaccounts:c-<other>`, so a "read only" namespace
stays closed to developers' Secrets only while no ServiceAccount group of
another ordinary namespace is bound in it with `edit` or more.

**The order of the parts.** The policies and the identity (`customer-policy`,
`cluster-access`) apply before the MainBus UI image that writes these bindings:
one RoleBinding the identity cannot bind makes the whole `customer-objects`
Kustomization not ready. Then come the blueprint, the Grafana role mapping and
filter, the network policies, the MainBus UI image (`mainbus up`) and the Job,
which adds `team-access.yaml` to the namespaces that lack it. To undo the
groups, take the parts away in reverse, or empty the groups, which is immediate.

**A contractor or a sensitive application, the recipe.** Leave the person out of
both flat groups. **The operator creates the group**, on the customer's ticket
(a customer
admin creates no group in authentik, because a group made with `mainbus-vpn-users`,
`mainbus-admins` or `customer-admins` as its parent hides its members inside
them; ADR-0024):

1. The operator, in authentik (Directory, Groups, Create), makes the group
   `customer-<x>` (the name starts with `customer-`: the invariant alert is
   quiet only for member changes of `mainbus-vpn-users` and of `customer-*`
   groups other than `customer-admins` by a customer admin, so any other name
   would fire at every member change), with no parent, no role and no members, and does
   not tick superuser.
2. If the customer's administrators are to fill it: the group's Permissions tab,
   Assign Permission, role `customer-admin`, `Add user to group` and `Remove user
   from group`, and nothing else (never `Change group`, which would let them set
   the group's parents). This is not in Git (blueprints declare the three flat
   groups only); `mainbus smoke` accepts exactly these two rights on any group and
   fails any other. Otherwise the operator fills the group on request.
3. A customer admin binds it in the one namespace, by hand:

```sh
kubectl -n c-lab create rolebinding lab-dev --clusterrole=edit --group=oidc:customer-lab-dev
```

It is not in Git and not restored, the person gets no Grafana, and the policy
refuses the subjects `system:*` and `oidc:mainbus-*` ("Who a binding may
name"). A namespace that no developer may enter gets the operator's own
`team-access.yaml` with the viewers' binding alone and the annotation
`mainbus.hardstaq.com/developers: excluded` (the recipe in "What the UI
writes"); a namespace that viewers may not see either is not offered
(`mainbus smoke` fails a namespace without the viewers' binding, and the
backfill cannot put one back: it only looks whether `team-access.yaml` exists
and never reads what is inside); keep such an application out of the platform,
or accept that the viewers see it. **Every person with Grafana
reads that namespace's logs whatever is done**. And **whoever reads the
Secret `db-backup` of any namespace with a database** (the contractor
with `edit` in `c-lab`, any developer in an ordinary namespace) holds the
installation's one customer gateway key, and with it reads, overwrites and
deletes every customer namespace's database archive, the contractor's
and the sensitive namespace's included ("Databases", "One key per
installation"): keep databases out of a contractor's namespace, or accept
it (ADR-0045).

**Offboarding a person.** The customer admin deactivates the user in authentik.
Kubernetes follows the person's token (at most one hour), Grafana the next
sign-in (the session lives on until then: also remove the person from the
groups), the VPN peer the leavers job's next run, once its dry run flag is
removed ([../vpn-leavers/README.md](../vpn-leavers/README.md), "First run").
By hand, because
nothing follows them: ServiceAccount tokens the person minted, Secrets they
knew (rotate them), access tokens in the Git service and the password manager's
organisation, and RoleBindings written by hand for them. The operator lists
the hand-made RoleBindings and token Secrets of each customer namespace with
`kubectl -n c-<name> get rolebinding,secret`.

## Flux in customer namespaces

Flux's distribution aggregates `flux-edit-flux-system` (every kind of
`source`, `kustomize`, `helm` and `notification.toolkit.fluxcd.io`) into
`admin`, and the Flux Operator aggregates `flux-operator-edit`
(ResourceSet, ResourceSetInputProvider), so a customer admin may create
them in its namespaces (`mainbus test-customer-policy` checks with the
pinned operator's own roles). The FluxInstance has no
`cluster.multitenant`: kustomize-controller and helm-controller are
cluster-admin (`cluster-reconciler-flux-system`), the operator too
(`flux-operator-cluster-admin`), and an object that names no
`serviceAccountName` is applied with that identity, following
references into any namespace. Without the policies below, a customer
Kustomization without one would apply anything, cluster wide.

[policy/flux.yaml](policy/flux.yaml), six policies on customer
namespaces (ADR-0024, "Flux in customer namespaces"):

- **An account of its own.** A Kustomization, HelmRelease or ResourceSet
  names `serviceAccountName`: Flux and the operator then impersonate that
  ServiceAccount of the object's namespace, which holds what the customer
  bound to it (a RoleBinding up to its own `admin`, never more: RBAC
  escalation prevention).
- **Nothing outside the namespace.** Sources (`sourceRef`,
  `chart.spec.sourceRef`, `chartRef`), `dependsOn`, a
  ResourceSetInputProvider's `selectors`, an Alert's `eventSources` and a
  Receiver's `resources` stay in the object's namespace. The controllers
  read those with their own identity: another namespace's GitRepository
  would hand the customer the platform's repositories (the environment
  repository, `customer-objects`), an Alert the platform's events, a
  Receiver a trigger for its reconciliations, and a ResourceSet's
  `dependsOn` with a `readyExpr` can test any field of any object (an
  empty namespace there means a cluster-scoped object, so it must be
  named).
- **No `kubeConfig`:** a customer deploys to this cluster, as its own
  account.

Sources themselves (GitRepository, OCIRepository, HelmRepository, Bucket,
HelmChart, ExternalArtifact) apply nothing and refer to their own
namespace only; a Provider sends to an address. Image automation and
source-watcher are not installed; `mainbus test` fails if the FluxInstance
gains a component, so their kinds get rules here first.

Why a policy and not `cluster.multitenant: true`: the platform's
HelmReleases live in their components' namespaces (`mainbus-authentik`,
`longhorn-system`...), where the lockdown would impersonate a `default`
account that can do nothing, so each needs a cluster-admin ServiceAccount
of its own and every Kustomization and HelmRelease an explicit account,
in this repository and in every environment repository, ordered before
the switch; and the lockdown does not cover the operator's ResourceSets
(those need `DEFAULT_SERVICE_ACCOUNT` on the operator's Deployment, a
patch of the upstream manifest). The policy judges where customers can
write, with the mechanism this directory already uses, and changes
nothing for the platform (`mainbus test` checks no platform Flux object sits
in a customer namespace).

Objects stored before the policy are not judged again: `mainbus smoke`
re-judges every Flux object of a customer namespace with a server dry
run. Customer-facing wording: [Customer manual](https://docs.hardstaq.com/mainbus/customer-manual.html#gitops-with-flux-in-your-namespaces),
"GitOps with Flux in your namespaces".

**What stays reachable through Flux.** Source-controller and
notification-controller fetch and post from `flux-system`, so a customer
GitRepository, HelmRepository, OCIRepository, Bucket or Provider can name
a platform Service the network boundary closes to customer pods
(unauthenticated requests; what comes back is an artifact for the
customer's own objects, or an error message). A contractor with `edit` in one
namespace may create Flux sources and a Flux Provider there too, so
`flux-system` fetches and posts to any URL for them. Loki, Prometheus
and Alertmanager, the three whose API changes things, are closed to it: their
ClusterNetworkPolicies deny every pod of flux-system
([../monitoring-metrics/README.md](../monitoring-metrics/README.md), "The
network of the monitoring stack"), and the data source filter admits Grafana's
pods only, so the logs stay out of reach. Other in-cluster Services remain
reachable that way, beyond those listed under "Exceptions".

## Storage and backups

The customer chooses per claim, with `storageClassName`
([platform/longhorn/README.md](../longhorn/README.md), "Backups by class";
ADR-0031):

| Class | Backed up to the backup store |
|---|---|
| `longhorn`, the default (a claim that names no class) | yes: daily, 7 kept, and weekly, 4 kept, encrypted |
| `longhorn-nobackup` | no: for scratch data, caches, anything the application can rebuild |
| `longhorn-migratable` (VM disks, KubeVirt) | no: take a volume snapshot (below), and restore one to a test VM before you rely on it ([vms/README.md](../vms/README.md), "Limits") |

Every class counts against `requests.storage` in the quota alike; backups
are not counted. There is no object storage (S3) for customer
applications (ADR-0015, "No S3 inside the cluster"): the platform's backup
gateway stays closed to customer pods (ADR-0031; below, "Network
boundary"), and the customer backup gateway is open to them for database
archives only (below, "Databases"; ADR-0045). A claim's class cannot
change: moving data between them is a new claim and a copy.
Customer-facing wording:

> Volumes are backed up every night by default. For data you can recreate
> (caches, scratch space, build artifacts), use the storage class
> `longhorn-nobackup`: it is the same storage, without backups.

### Volume snapshots (ADR-0045)

A customer takes a backup of a claim when it wants one (before an upgrade,
a migration) with a CSI VolumeSnapshot in its own namespace, and restores
it into a new claim (ADR-0045). Restore one into a scratch claim, and look at
the data, before you rely on it.

- **The class.** `longhorn-offsite` ([../longhorn/backup](../longhorn/backup)),
  the cluster's default VolumeSnapshotClass and the only one: a snapshot
  becomes a Longhorn backup in the backup store, encrypted, outside the
  cluster, and Longhorn removes its local snapshot once the backup is
  complete, so it costs store space and never node disk. It works on every
  class, `longhorn-nobackup` and VM disks on `longhorn-migratable`
  included. RKE2's snapshot-controller and Longhorn's csi-snapshotter
  already run; nothing new is installed.
- **Who.** `admin` and `edit` create, change and delete VolumeSnapshots,
  `view` reads them ([policy/snapshots.yaml](policy/snapshots.yaml), the
  ClusterRoles `mainbus-customer-volumesnapshots-view` and `-edit`). No
  customer role gets VolumeSnapshotContents (cluster-scoped: they name any
  volume's data), VolumeSnapshotClasses, a status subresource or a
  `groupsnapshot.storage.k8s.io` kind.
- **The count.** At most 10 VolumeSnapshots per namespace by default:
  the MutatingAdmissionPolicy `mainbus-customer-snapshot-quota`
  adds `count/volumesnapshots.snapshot.storage.k8s.io: "10"` to
  `customer-quota` when it names none, on every write of the quota; a value
  the operator writes in the namespace's `quota.yaml` stays. An existing
  quota gets the key at Flux's next apply of `customer-objects`. Deleting a
  VolumeSnapshot deletes its backup (`deletionPolicy: Delete`).
- **The restore.** A new claim whose `dataSource` names the snapshot,
  counted against `requests.storage` like any claim:

  ```yaml
  apiVersion: snapshot.storage.k8s.io/v1
  kind: VolumeSnapshot
  metadata: {name: data-before-upgrade, namespace: c-shop}
  spec:
    volumeSnapshotClassName: longhorn-offsite
    source: {persistentVolumeClaimName: data}
  ---
  apiVersion: v1
  kind: PersistentVolumeClaim
  metadata: {name: data-restored, namespace: c-shop}
  spec:
    storageClassName: longhorn
    accessModes: [ReadWriteOnce]
    resources: {requests: {storage: 10Gi}}
    dataSource: {apiGroup: snapshot.storage.k8s.io, kind: VolumeSnapshot, name: data-before-upgrade}
  ```

- **What keeps it inside the namespace.** A VolumeSnapshot's
  `source.persistentVolumeClaimName` and a claim's `dataSource` are
  namespace-local by API; VolumeSnapshotContents are not granted; the
  snapshot-controller binds a VolumeSnapshot to a content only when the
  content's `volumeSnapshotRef` names that snapshot. On top of those, two
  policies: `mainbus-customer-volume-snapshots` admits only the class
  `longhorn-offsite` (or none, which the controller fills in), and
  `mainbus-customer-volume-sources` refuses a claim whose
  `dataSourceRef.namespace` names another namespace (cross-namespace data
  sources are an alpha behind a feature gate; they stay closed if the gate
  opens).
- **A nightly backup, on request.** The operator exposes one of the
  nightly backups as a VolumeSnapshot in the customer's namespace, and the
  customer restores it as above (https://docs.hardstaq.com/mainbus/backups.html#customer-data).
- **After a rebuild** VolumeSnapshot objects are gone (they live in etcd
  only); their backups stay in the store, restored on request like the
  nightly ones.

## Databases

PostgreSQL for customers (ADR-0045). The customer declares the database in its
own namespace:
CloudNativePG's operator (platform/cnpg, `clusterWide`) and the Barman
Cloud plugin (platform/barman-cloud) already watch every namespace. The
customer's examples, from the key to point in time recovery, are in
[Customer manual](https://docs.hardstaq.com/mainbus/customer-manual.html); the operator's
restore requests in https://docs.hardstaq.com/mainbus/backups.html#customer-data.
Rehearse a point in time recovery of a new database before it holds data you
cannot lose.

**What a customer may write** ([policy/databases.yaml](policy/databases.yaml)):
the ClusterRole `mainbus-customer-databases-view` aggregates reading into
`view`, `edit` and `admin`, and `mainbus-customer-databases-edit` writing
into `edit` and `admin` (so `admin` and `edit` may create databases),
on `postgresql.cnpg.io` `clusters`, `backups`,
`scheduledbackups`, `poolers` and `databases`, and `barmancloud.cnpg.io`
`objectstores`. Not granted: a `status` or `scale` subresource (the chart's
own aggregated role, `rbac.aggregateClusterRoles`, off, would grant
`clusters/status`), the cluster-scoped `clusterimagecatalogs` and
`failoverquorums`, and CloudNativePG 1.30's `imagecatalogs`,
`databaseroles`, `publications` and `subscriptions`. Every pod and claim a
Cluster makes counts in the namespace's quota and runs under its Pod
Security and the customer priority, and its Services are judged by
`mainbus-customer-services` (CloudNativePG's operator writes them; a
LoadBalancer is refused). The operator's group `mainbus-viewers`, bound to
`view` cluster-wide, reads these kinds everywhere too (no Secret is in
them).

**The rules**, two policies on customer namespaces, whoever writes:

| Policy | Rule | Why |
|---|---|---|
| `mainbus-customer-databases` (Clusters) | `spec.plugins` holds `barman-cloud.cloudnative-pg.io` with `isWALArchiver: true` and a `barmanObjectName` parameter | every customer database archives its WAL: that and the base backups are its backup, with point in time recovery |
| | `instances` above 1, or `enablePDB: false` | one instance with CloudNativePG's default PodDisruptionBudget allows no disruption and holds every node drain until its timeout (https://docs.hardstaq.com/mainbus/maintenance.html) |
| | no `spec.backup.barmanObjectStore` | one way to back up, the plugin (the in-tree support is removed in CloudNativePG 1.32) |
| `mainbus-customer-object-stores` (ObjectStores) | every Secret it names (`s3Credentials`, `endpointCA`, Azure and Google credentials) is `db-backup` | the plugin may hand its instance sidecars that one Secret only |
| | an `endpointURL` naming `mainbus-backup` is exactly `http://customer-backup-gateway.mainbus-backup.svc:8080`, and then `destinationPath` is `s3://<namespace>/` or under it | each namespace writes under its own bucket name on the customer gateway |
| | `retentionPolicy` set, `<n>d`, `<n>w` or `<n>m`, at most 30 days (a month counts 30; 7d recommended) | it bounds the archive's store space in the installation's bucket |

A customer's own S3 provider outside the cluster stays allowed: its choice,
outside MainBus's encryption, with the same Secret name and retention rule.

**The Secret `db-backup`.** The plugin reads an ObjectStore's credentials
in the instance pods through a Role it writes, and RBAC lets it grant only
what it holds: in customer namespaces, `secrets` `get, list, watch` with
`resourceNames: [db-backup]` (ClusterRole
`plugin-barman-cloud-customer-credentials`, platform/barman-cloud/rbac.yaml).
So the key Secret is named `db-backup` in every namespace with a database
(recommended keys `ACCESS_KEY_ID` and `ACCESS_SECRET_KEY`), kept
SOPS-encrypted in the customer's own repository and applied by its Flux.

**One key per installation, and what it reaches.** The customer backup
gateway (platform/backup/customer, Deployment
`mainbus-backup/customer-backup-gateway`) is a second rclone, with its own
key (Secret `mainbus-backup/customer-backup-gateway`), serving only the
`customer/` subtree of the store, encrypted with the platform's keys. The
operator hands the key to a customer administrator once. It reads, writes
and deletes every customer namespace's archive through the gateway, and
never the platform's `db/`, `longhorn/` or `etcd/`, whose key stays on the
platform's gateway, closed to customer pods. It crosses the per-namespace
lines this README draws: anyone who reads `db-backup` in one namespace
with a database (a contractor's `edit`, a developer's in an ordinary
namespace) reaches the archives of a namespace no developer may enter.
The gateway process itself holds the
store's whole-bucket key and the crypt keys (it serves `customer/` of
them), so a flaw in rclone's S3 server reachable without a key would reach
the platform's backups too (ADR-0045). An installation that cannot accept that
gives its customer databases an S3 provider outside the cluster. Customer pods
reach the gateway through the boundary's exception `customer-backup-gateway`
(below, "Exceptions").

## What the policies enforce

[policy/](policy), each with `failurePolicy: Fail` and a binding that
denies:

| Policy | Judges | Refuses |
|---|---|---|
| `mainbus-customer-namespace` | Namespaces named `c-*`, carrying the customer label, or written by the identity `customer-objects`; create and update | a name outside the format, the `mainbus` prefix, a platform name, a missing label or annotation, Pod Security other than `baseline` enforced and `restricted` warned |
| `mainbus-customer-quota` | ResourceQuotas in customer namespaces | a name other than `customer-quota`; scopes; a missing `requests.cpu`, `requests.memory`, `limits.memory`, `requests.storage`, `services.loadbalancers` or `services.nodeports`; CPU, memory or storage above the plan's ceiling (`customer_namespaces.max_quota`); any LoadBalancer or NodePort Service |
| `mainbus-customer-limits` | LimitRanges in customer namespaces | a name other than `customer-limits`; no Container entry with default CPU and memory requests and a default memory limit |
| `mainbus-customer-requires-quota` | Pods and PersistentVolumeClaims created in customer namespaces | any, while the namespace has no `customer-quota` (the binding's parameter; a missing one denies) |
| `mainbus-customer-requires-limits` | Pods created in customer namespaces | any, while the namespace has no `customer-limits` |
| `mainbus-customer-ingress` | Ingresses in customer namespaces | an entrypoint other than `websecure`, `vpn` or both (none named means both, ADR-0026); a rule without a host; a default backend; a platform hostname or `api.<domain>`, or a wildcard covering one, in a rule or in `tls`; a rule for a name under `int.<domain>` on any entrypoint but exactly `vpn` (below, "VPN-only applications") |
| `mainbus-customer-services` | Services in customer namespaces; create and update | a non-empty `spec.externalIPs`; a type other than ClusterIP or ExternalName (below) |
| `mainbus-customer-certificates` | cert-manager Certificates in customer namespaces, whoever writes them (ingress-shim included); create and update | a platform hostname or `api.<domain>` or a wildcard covering one, whatever the issuer; an issuer outside the group `cert-manager.io`; a ClusterIssuer other than `mainbus-ca`; for `mainbus-ca`: a DNS name or common name outside `<domain>`, a wildcard that is not a whole first label, IP, URI, email or other names, a literal subject, a CA, name constraints, usages beyond a TLS server's or client's (below, "Certificates") |
| `mainbus-customer-certificate-requests` | cert-manager CertificateRequests created in customer namespaces by anyone but cert-manager's controller | any for a ClusterIssuer (or an issuer outside `cert-manager.io`): only cert-manager asks one, from a Certificate the policy above judged |
| `mainbus-customer-dashboards` | ConfigMaps labelled `mainbus.hardstaq.com/dashboard` in customer namespaces (Grafana dashboards, ADR-0036); create and update | a uid anywhere in the data that does not start with `<namespace>-` (a provisioned datasource's uid, a `$variable` or an empty uid excepted); an escaped `uid` key; a key not ending in `.json` (a `.url` key would be fetched by Grafana's pod); `binaryData`; a `grafana_folder` that is not one plain folder name (below, "Dashboards") |
| `mainbus-customer-objects` | ResourceQuotas, LimitRanges and RoleBindings written or deleted by the identity `customer-objects` | anything outside a customer namespace |
| `mainbus-customer-objects-bindings` | RoleBindings written by the identity `customer-objects` | a subject other than an authentik group `oidc:customer-*`; a role other than `admin`, `edit` or `view`; `edit` for any group but `oidc:customer-developers`; `view` for any but `oidc:customer-developers` and `oidc:customer-viewers`; `admin` for those two (`admin` for every other `customer-*` group stays, so bindings made before the two groups stay valid) |
| `mainbus-customer-binding-subjects` | RoleBindings in customer namespaces, whoever writes them (the identity, a customer admin by hand, the operator); create and update | a subject of kind Group or User named `system:*` (`system:authenticated`, `system:unauthenticated`, `system:serviceaccounts`, `system:serviceaccounts:<platform namespace>`, `system:masters`, `system:nodes`, `system:anonymous`...) except `system:serviceaccounts:c-<name>`; a subject named `oidc:mainbus-*` (the operator's groups and the base group `mainbus-vpn-users`). ServiceAccounts, the customer's own groups and users stay allowed (below, "Who a binding may name") |
| `mainbus-customer-priority` | Pods created in customer namespaces, after the MutatingAdmissionPolicy of the same name gave one naming no class `mainbus-customer` | a pod naming any other PriorityClass (below, "Priority") |
| `mainbus-customer-flux-kustomizations`, `mainbus-customer-flux-helmreleases` | Flux Kustomizations and HelmReleases in customer namespaces, whoever writes them; create and update | no `serviceAccountName`; a `sourceRef`, `chartRef` or `dependsOn` naming another namespace; a `kubeConfig` (above, "Flux in customer namespaces") |
| `mainbus-customer-flux-resourcesets` | the Flux Operator's ResourceSets in customer namespaces | no `serviceAccountName`; a `dependsOn` that does not name the ResourceSet's own namespace |
| `mainbus-customer-flux-input-providers`, `mainbus-customer-flux-alerts`, `mainbus-customer-flux-receivers` | ResourceSetInputProviders, Alerts and Receivers in customer namespaces | a selector, event source or resource in another namespace (`*` included) |
| `mainbus-customer-databases` | CloudNativePG Clusters in customer namespaces, whoever writes them; create and update | no plugin `barman-cloud.cloudnative-pg.io` archiving the WAL (`isWALArchiver: true`, a `barmanObjectName`); one instance with the PodDisruptionBudget on; `spec.backup.barmanObjectStore` (above, "Databases") |
| `mainbus-customer-object-stores` | Barman Cloud ObjectStores in customer namespaces; create and update | a Secret other than `db-backup`; on the backup gateway, another endpoint than `http://customer-backup-gateway.mainbus-backup.svc:8080` or a `destinationPath` outside `s3://<namespace>/`; no `retentionPolicy`, or one above 30 days |
| `mainbus-customer-volume-snapshots` | VolumeSnapshots in customer namespaces; create and update | a class other than `longhorn-offsite` (none is allowed: the default is filled in) (above, "Volume snapshots") |
| `mainbus-customer-volume-sources` | PersistentVolumeClaims created in customer namespaces | a `dataSourceRef.namespace` other than the claim's own |

Two MutatingAdmissionPolicies change what is written instead of refusing
it: `mainbus-customer-priority` gives a pod naming no class
`mainbus-customer` (below, "Priority"), and `mainbus-customer-snapshot-quota`
adds the VolumeSnapshot count to `customer-quota` when it names none
(`failurePolicy: Ignore`, above, "Volume snapshots").

### Who a binding may name

`mainbus-customer-binding-subjects` ([policy/bindings.yaml](policy/bindings.yaml))
judges every RoleBinding in a customer namespace, not only the repository's:
`admin` includes RoleBindings, so a customer admin can write one by hand, to
any subject. Without it one `kubectl create rolebinding` would give a namespace
to every signed-in person (`system:authenticated`: in this installation, every
authentik user) or to whoever reaches the API server
(`system:unauthenticated`, `system:anonymous`), or to the operator's groups.
What it decides, and why:

- **Refused: every Group or User whose name starts with `system:`**, except
  `system:serviceaccounts:c-<name>`: the groups above and the
  rest of the family (`system:masters`, `system:nodes`, a user such as
  `system:anonymous`), for the same reason: none is a customer's.
  **`system:serviceaccounts:<namespace>` of a platform namespace is refused
  too** (`mainbus-*`, `kube-system`, `flux-system`...): a customer decides
  nothing about the platform's workloads, and a binding that hands a customer
  namespace to every ServiceAccount of a platform namespace is a confused
  deputy waiting for a compromised pod there. **`system:serviceaccounts:c-<name>`
  stays allowed**: it is how a deployer in one customer namespace works in
  another, and all customer namespaces are one customer's.
- **Refused: `oidc:mainbus-*`**, as Group or User: `mainbus-admins` and
  `mainbus-viewers` (the groups claim hands them to the operator's own user
  names only, but a binding must not name them), and `mainbus-vpn-users`,
  everybody's base group: a binding to it is a namespace for every person.
- **Allowed**: ServiceAccount subjects (any namespace: they are named one by
  one), authentik groups `customer-*` (the contractor's group,
  **created by the operator on request**, named `customer-<name>`: a
  customer admin creates no group in authentik; see "A contractor or a
  sensitive application, the
  recipe" above), users by their authentik subject, any group without the
  prefixes above.
- **Update is judged like create; delete never is.** A binding stored before
  the policy and naming one of these is not touched, only a change to it is
  refused, so it can be deleted by anyone who may. `mainbus smoke` lists them.

Role by group is the other policy's (`mainbus-customer-objects-bindings`), for
the repository's identity only: a customer admin's hand-made binding of `edit`
to its own group is not judged by it (the recipe above),
and gives no Grafana.

What they never judge: MainBus's own namespaces and the platform's Flux
(neither has a `c-` name, the customer label or the identity), and deletions,
except the identity's.

A rule without a host is refused because Traefik ranks routers by the
length of their rule: a host-less rule with a long path would win over a
platform router for that path on every host. LoadBalancer Services are
refused because their addresses are the platform's (kube-vip announces only
the addresses in `environment.yml`), and NodePorts because the node firewall
closes them (ADR-0028); customer applications are reached through Ingresses.

**`externalIPs`**: kube-proxy DNATs a
Service's `spec.externalIPs` on every node, whatever namespace the Service
is in, so a customer Service listing a platform address (traefik-vpn's
ClusterIP, the API's address, a node's) would capture that traffic cluster
wide, the platform's own included (CVE-2020-8554,
https://github.com/kubernetes/kubernetes/issues/97076). The quota stops
LoadBalancer and NodePort Services only, so `mainbus-customer-services`
refuses the field itself. It is a policy on customer namespaces, not the
upstream `DenyServiceExternalIPs` admission plugin: that one is cluster
wide, and on Hetzner Cloud wg-portal's own Service lists the VPN Floating
IP in `externalIPs` (`platform/wg-portal/hcloud`, ADR-0038); no other
manifest under `platform/`, `clusters/` or `ansible/` sets them, as the
field or as a JSON patch's path (`mainbus test` checks, and builds each
environment's Flux Kustomizations to check the Services themselves). The CVE's
other half, `status.loadBalancer.ingress`, is written through
`services/status`, which `admin` cannot write (`mainbus test-customer-policy`
checks kind's built-in roles, `mainbus smoke` the installation's, with the
roles its charts aggregate into `admin`), and no customer Service is a
LoadBalancer. The same policy refuses LoadBalancer and NodePort Services,
so that refusal does not depend on `customer-quota` existing
(`mainbus-customer-requires-quota` judges Pods and PVCs only). A Service
stored with `externalIPs` before the policy is not judged again: `mainbus
smoke` fails on one.

## Network boundary

What a pod in a customer namespace may reach (ADR-0024, condition 1).
[policy/network.yaml](policy/network.yaml), a
ClusterNetworkPolicy; `mainbus test-customer-network` checks it from real pods
(below, "The live check").

| From a customer pod to | |
|---|---|
| a pod or Service in any customer namespace (`c-*`, its own included) | open |
| the internet, the nodes' addresses (the Kubernetes API through `kubernetes.default`, which has its own RBAC; every port of a node and of a host-network pod, below, "Limits") | open |
| CoreDNS (`kube-system`, `k8s-app=kube-dns`), port 53 UDP and TCP | open |
| Traefik's public entrypoints `web` and `websecure` (an application calling another by its public name: the ingress address leads to a Traefik pod) | open |
| Traefik's `vpn` entrypoint (`traefik-vpn`, so every platform name and every name under `int.<domain>`) | open, the exception `vpn-entrypoint` (below, "Exceptions") |
| the customer backup gateway (`mainbus-backup/customer-backup-gateway`, port `s3`, 8080), for database archives | open, the exception `customer-backup-gateway` (ADR-0045) |
| any other pod or Service of the platform: every namespace without the customer label (Longhorn's API, Alertmanager, Prometheus, Loki, authentik's own Service and pods, Forgejo, the platform's backup gateway, the Mail Relay...) | **closed**, unless listed under "Exceptions" |

From the platform to customer pods nothing changes: Alloy and Prometheus
scrape them, Traefik forwards to them, KubeVirt's and CDI's components reach
theirs. Logs need nothing: Alloy reads the pods' log files on the node.

**The customer's own NetworkPolicies keep working.** The boundary only
denies or passes: a packet to the platform is denied before any
NetworkPolicy is read, and every other packet goes on to the Kubernetes
NetworkPolicies of the namespaces involved. So a customer may close its own
namespaces further (an ingress policy that admits only its own namespace, an
egress default deny, DNS included), and nothing it writes opens the
platform. Customer to customer is open by default; a customer that wants its
namespaces apart writes, in each, for example:

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: same-namespace-only, namespace: c-shop}
spec:
  podSelector: {}
  policyTypes: [Ingress]
  ingress:
    - from:
        - podSelector: {}
```

Such a policy also closes the namespace to the platform's scrapes and to
Traefik: an Ingress then needs a rule admitting `kube-system`'s Traefik
pods, and metrics one for `mainbus-monitoring`. That is the customer's choice.
A customer's egress deny-all closes DNS, the internet and its own namespace
too, and an egress policy that allows `kube-system` or a platform namespace
does not open the platform.

**How Calico runs it.** Canal's policy engine is Calico's Felix (v3.33.1 in
rke2-canal 3.33.108-build20261130, RKE2 v1.36.7). Calico Open Source has
policy tiers since 3.28: `kube-admin` (order 1000, default action Pass),
`default` (order 1,000,000, Deny: Kubernetes NetworkPolicies) and
`kube-baseline` (order 10,000,000, Pass). A ClusterNetworkPolicy of tier
`Admin` (network-policy-api v0.2.0; the chart installs its CRD, and
calico-node's ClusterRole watches it) becomes a policy of `kube-admin`
(`libcalico-go/lib/backend/k8s/conversion/clusternetworkpolicy.go`): a
standard API, read by calico-node directly, with no calico-apiserver
(which Canal does not run) and no hand-written `crd.projectcalico.org`
policy, which Tigera documents as unsupported. `Pass` moves to the next
tier, so the customer's NetworkPolicies run after it. The tier holds four
other ClusterNetworkPolicies: the SMTP egress block of the platform's own
namespaces (`mainbus-smtp-egress`, priority 200,
[../mail-relay/README.md](../mail-relay/README.md), "SMTP egress") and the
ingress policies of Loki, Prometheus and Alertmanager (priorities 300, 310 and
320, [../monitoring-metrics/README.md](../monitoring-metrics/README.md), "The
network of the monitoring stack"); the subject of none is a customer
namespace.

**The tiers must exist** ([tiers/](tiers), Flux Kustomization
`calico-tiers`, before `customer-policy`). calico-node creates the three at
its start, but the ClusterRole of rke2-canal up to chart
v3.32.2-build2026090900 lets it read tiers, not create them
("Unauthorized to create tier default" in its log), and kube-controllers,
which may, is off in Canal.
From chart 3.33.108-build20261130 (RKE2 v1.36.7) calico-node may create
them; the objects stay, identical, for an installation on the older chart.
Without the Tier objects Felix ranks the tiers by name, `default` before `kube-admin`, and the end of a tier without its
object denies: the boundary alone would then cut customer pods off from
each other and from the internet.
They are exactly what calico-node would write; Flux never prunes them.

### The live check

`mainbus test-customer-network -e <env>`
(`tests/customer_layer/network_live.py`) runs the boundary from real pods. It
runs only on an installation whose
stage is `lab` or `pre`, under the environment's host lock. It makes two
namespaces `c-netcheck-a` and `c-netcheck-b` (with the quota and limits
the policies require, from `environment.yml`) and a control pod in
`mainbus-monitoring`, all labelled `mainbus.hardstaq.com/test=network-live`,
and probes every target the boundary should close again from the control pod: a
platform namespace has NetworkPolicies of its own, so a target the control
pod cannot reach either says nothing about the boundary.

| Case | From a customer pod | From the control pod |
|---|---|---|
| a pod in another customer namespace (another node), its Service, the own namespace's Service (another node) | open | |
| DNS through CoreDNS, Traefik `web` and `websecure`, `traefik-vpn` and `auth.<domain>:443`, authentik's discovery document, the Kubernetes API Service, the internet (1.1.1.1:443) | open | |
| a node's kubelet, 10250 ("Limits") | open | |
| Services of authentik, Prometheus, Alertmanager, Loki, Grafana, the platform database (`platform-rw`), Forgejo HTTP and SSH, Vaultwarden, the Mail Relay, the backup gateway, cert-manager's webhook, `virt-api` | closed | open where the target's own policies admit it |
| `longhorn-backend`, `mainbus-ui`, `source-controller`, `wg-portal` | closed | closed by their own policies |
| authentik's server pod (9000) and the CNPG primary (5432), by pod IP | closed | probed too |
| from the platform (the control pod) to a customer pod | | open |
| from another customer namespace, with the customer's own `same-namespace-only` policy (above) in the target | closed | |

It prints "boundary proven" or "not proven (closed by its own
policy)" for each closed case, checks the priority below, deletes what it made
(`--keep` keeps it)
and exits non-zero on a failed case. At its start it first deletes what
an earlier run left and waits for it to go; if any of it is still there,
or cannot be read, after the wait and about 180 s of reads, it exits
before testing, also when run alone. `mainbus test-full` runs it after its
first smoke (the phase `customer-network`), under the cycle's lock; there
it also waits at the end until what it deleted is gone, as a drill
follows, and fails when it is not (saying which object is still there and
which could not be read); its failure fails the cycle without stopping
it.

### Exceptions

Platform services customer pods may reach, each a `Pass` rule in
`policy/network.yaml` before the last `Deny`, with its reason and the
decision record behind it. `mainbus test` keeps this table and the policy equal.

| Rule | To | Reason | Decision |
|---|---|---|---|
| `vpn-entrypoint` | Traefik's pods (`kube-system`, the `public-ingress` selector), the named port `vpn` (8444; Service `traefik-vpn`, 443) | A customer application in the cluster signing in with authentik over OIDC calls `https://auth.<domain>` (discovery, token, keys, userinfo), which CoreDNS answers with traefik-vpn's address | ADR-0024 |
| `customer-backup-gateway` | The customer backup gateway's pods (`mainbus-backup`, label `app.kubernetes.io/name: customer-backup-gateway`), the named port `s3` (8080; Service `customer-backup-gateway`, 8080) | A customer database archives its WAL and base backups through it (above, "Databases") | ADR-0045 |

**What `vpn-entrypoint` opens.** The rule cannot open
one host: Calico sees a TCP connection to Traefik's port, not the name
asked for. So every host served on the `vpn` entrypoint is reachable at
L4 from customer pods, each still behind its own sign-in: the platform
tools (authentik, Forgejo, Grafana, Headlamp, Vaultwarden, wg-portal, the
MainBus UI) and the customers' VPN-only applications under `int.<domain>`.
So a customer application may call a VPN-only application, its own or
another customer's, by its name from inside the cluster, as customer to
customer is open anyway. Two layers decide: the boundary passes the port,
and Traefik's NetworkPolicy (platform/traefik/networkpolicy.yaml) admits
it from every namespace labelled `mainbus.hardstaq.com/layer=customer`. A
customer's own egress policy still applies after the boundary's Pass, and
Traefik's NetworkPolicy decides on the Traefik pod's ingress. authentik's
own Service and pods stay closed: only the path through Traefik opens.
Among them are the local break-glass logins, which customer pods reach with
their password alone, without authentik's
second factor: Grafana's login form, Forgejo's `mainbus-admin` (also over
Git HTTPS), wg-portal's admin and Vaultwarden's `/admin`; and Forgejo
content a user made public, readable with no sign-in. Keep those passwords as
generated, long and random.

**What `customer-backup-gateway` opens.** One port of one Deployment's
pods, `s3` (8080), from every customer namespace. Behind it, rclone asks
for the customer gateway's key (it refuses to start without one) and serves
the store's `customer/` subtree alone: with the key, a customer pod reads,
writes and deletes every customer namespace's archive (one key per
installation; above, "Databases"), never the
platform's backups, as long as rclone's authentication and path handling
hold. The process behind the port holds the store's key for the whole
bucket and the crypt keys: a flaw in rclone's S3 server reachable without
a key would expose the etcd snapshots and the platform database's archive
(ADR-0045). The platform's gateway (label `app.kubernetes.io/name:
backup-gateway`), Longhorn's backup target and the platform database's
archive stay behind the last `Deny`. No NetworkPolicy selects the pods of
`mainbus-backup`, so the boundary's Pass is the decision.

**Trusting `https://auth.<domain>` from a customer pod.** Traefik serves
the platform names with certificates from `mainbus-ca`, whose root no
container image trusts. Nothing distributes the root into customer
namespaces. A customer gets it the way the platform's own clients do
(../mainbus-ca/README.md, "Who trusts the root"): any Certificate from
`mainbus-ca` in its namespace (its application's Ingress certificate, for
one) fills `ca.crt` of its Secret with the root, which the application
mounts as a CA file. Or the operator hands over
`environments/<env>/.secrets/mainbus-ca.crt`, which is public.

The Mail Relay is not among the exceptions: a customer application cannot send
through it.

### Limits

- **Multus secondary interfaces are outside it.** NetworkPolicy, Calico's
  included, applies to a pod's primary interface only. A VM (KubeVirt) or a
  pod given a second interface through a NetworkAttachmentDefinition
  reaches whatever that network reaches, the boundary notwithstanding.
  MainBus creates none (platform/vms/README.md); before you add one for
  customers, decide what its network may reach.
- **KubeVirt live migration and CDI:**
  virt-handler talks to the VM's launcher over its node's sockets, and CDI
  importers in a customer namespace fetch from the internet or the
  upload proxy (platform to customer). Try both on a non-production
  installation before you rely on them in a customer namespace.
- **The nodes' own ports are open to customer pods.** The boundary
  judges pods, and a host-network pod (Alloy, `monitoring-collector`, on
  12345 and its metrics; kube-vip) or a node's own listener (etcd 2379,
  the RKE2 supervisor 9345, the kubelet 10250) is not one: its address is
  the node's, which the table above leaves open. The node firewall
  (ADR-0028) does not close them either: a pod reaching another node
  arrives masqueraded as its own node, which the firewall admits as
  "nodes" (https://docs.hardstaq.com/mainbus/node-firewall.html). Each of those listeners has its own
  authentication (client certificates, the RKE2 token, the API's RBAC)
  except Alloy's HTTP server. The same path reaches another node's VXLAN
  port 8472, where a forged inner packet could skip this boundary (blind
  and one-way); flannel's WireGuard backend
  (https://docs.hardstaq.com/mainbus/node-firewall.html#pod-traffic-encryption) only accepts its
  peers' keys. Closing the nodes would need their addresses in the policy (a
  Deny on the node networks after a Pass for the API on 6443).
- **The Tier objects are a workaround** for rke2-canal's RBAC; on an RKE2
  bump, check whether calico-node may create tiers itself (its log).

## Priority

Under pressure a platform pod wins over a customer pod (ADR-0024,
condition 1). [policy/priority.yaml](policy/priority.yaml):

- the PriorityClass **`mainbus-customer`**, value -1000, below the
  platform's pods, which keep Kubernetes' default 0 (RKE2's system pods are
  `system-cluster-critical` or `system-node-critical`, KubeVirt's
  components `kubevirt-cluster-critical`). `preemptionPolicy: Never`: a
  customer pod waits rather than evict anything;
- a **MutatingAdmissionPolicy** `mainbus-customer-priority` gives every
  pod created in a customer namespace that names no class
  `mainbus-customer`, with its value and preemption policy read from the
  PriorityClass itself (its parameter). Kubernetes' Priority plugin has
  already resolved the class name by then, so the policy sets all three;
- a **ValidatingAdmissionPolicy** of the same name refuses a customer pod
  that names any other class (`system-cluster-critical`, a platform one).
  Customers cannot create PriorityClasses (cluster-scoped).

Nothing for the customer to write: Deployments, Jobs, KubeVirt's
virt-launcher and CDI's importers in a customer namespace get it the same
way (they name no class unless the VM or DataVolume does; one that names
another is refused like a pod). What it changes: a pending platform pod
preempts customer pods on a full node, and the kubelet evicts customer pods
before platform pods of the same standing (usage over requests first, then
priority) when a node runs short of memory. The kernel's OOM killer does not
read priority (QoS does), so quotas and limits still matter.

MutatingAdmissionPolicy is GA in Kubernetes v1.36 and on by default; RKE2
v1.36 sets no `runtime-config` or feature gate that turns it off.
`mainbus test-customer-policy` checks the policies, and
`mainbus test-customer-network` that a customer pod naming no class gets
`priorityClassName: mainbus-customer` and priority -1000.
## Dashboards

A customer's Grafana dashboards are ConfigMaps in its namespaces, labelled
`mainbus.hardstaq.com/dashboard: "true"`, one dashboard JSON per `.json`
key, loaded into a Grafana folder named after the namespace
(ADR-0036;
the sidecar: [monitoring-metrics](../monitoring-metrics/README.md), "Customer
dashboards"; for customers: [Customer manual](https://docs.hardstaq.com/mainbus/customer-manual.html),
"Dashboards"). Grafana keeps one uid per dashboard across every provider,
and a customer dashboard with a platform uid would replace the platform's and
stop Grafana saving both, so `mainbus-customer-dashboards` requires every uid
in the JSON to
start with the namespace's name and a hyphen (`c-shop-orders` in
`c-shop`). CEL cannot parse JSON: the rule reads every `"uid": "..."` in
the text, nested ones included, which is stricter than needed and never
looser. Grafana's built-in datasources, the provisioned ones
(`prometheus`, `alertmanager`, `loki`; `mainbus test` checks the list against
the HelmRelease), `$variables` and an empty uid are allowed. The
policy's cases, an 807 KiB dashboard included, run with `mainbus
test-customer-policy`.

## Certificates

Customers' `admin` includes cert-manager's `cert-manager-edit` (its chart
aggregates it into `admin` and `edit`): Certificates, CertificateRequests
and Issuers in their namespaces, not ClusterIssuers, not Orders. The
ClusterIssuer `mainbus-ca` signs with the platform's intermediate, whose
root every MainBus client trusts (ADR-0030; workstations after `mainbus
trust-ca`, for any name), and cert-manager's default approver approves
every request. Without a rule, a customer Certificate for `auth.<domain>`
would impersonate authentik.

**How a customer Ingress gets TLS:** the annotation
`cert-manager.io/cluster-issuer: mainbus-ca` and a `tls` section with its
host under `<domain>` (ingress-shim creates the Certificate), or a
Certificate of its own naming `mainbus-ca`. Traefik serves the Secret.
MainBus has no public ACME ClusterIssuer (ADR-0019); a customer may run
its own namespaced Issuer (ACME with its own account, or a CA of its own;
below, "Your own certificates").

**What `certificates.yaml` allows:**

- **Whatever the issuer:** no platform hostname, no `api.<domain>`, no
  wildcard covering one (the rule below for `mainbus-ca`). Nobody trusts a
  certificate of the customer's own Issuer for `auth.<domain>`, but Traefik
  would still serve it for authentik's name and break authentik for everyone (below,
  "Certificates Traefik serves").
- **An Issuer of the namespace itself:** anything else. Its key, CA or ACME
  account is the customer's own, Secrets are namespaced so it cannot use
  someone else's, and only whoever the customer tells trusts what it signs.
  Issuers themselves are not judged.
- **The ClusterIssuer `mainbus-ca`:** TLS certificates for the customer's
  names under `<domain>`. Every DNS name and the common name is `<domain>`
  or under it (lower case, trailing dot removed before comparing), never a
  platform hostname or `api.<domain>` (the list of `ingress.yaml`, which
  `mainbus test` keeps equal to `mainbus_hostnames`), never a wildcard covering
  one (`*.<domain>`, `*.git.<domain>`), and a wildcard only as a whole first
  label. No IP, URI, email or other names and no literal subject: customers
  are reached by DNS name, and the platform CA vouches for nothing else. Not
  a CA, no name constraints, and usages among `signing`, `digital
  signature`, `key encipherment`, `key agreement`, `server auth` and
  `client auth` (no platform component accepts client certificates from
  this CA).
- **Any other ClusterIssuer:** refused. A new one (a public ACME issuer,
  ADR-0019) is not available to customers until this policy has its rules.
- **Issuers of another group** (external issuers): refused; none is
  installed.

The Certificate ingress-shim creates is written by cert-manager's
controller, but in the customer's namespace, and the binding selects by
namespace: it is judged like any other, so an Ingress annotation cannot
reach what a Certificate cannot. Its annotations for SANs, usages and
subject end up in the Certificate too.

**CertificateRequests** carry the CSR (base64 PEM), which CEL cannot read.
In customer namespaces, a request for a ClusterIssuer is created only by
cert-manager's controller (`system:serviceaccount:cert-manager:cert-manager`,
the HelmRelease `cert-manager/cert-manager` with the chart's default
ServiceAccount; `mainbus test` holds that), which builds it from a Certificate
already judged. Anyone may still ask the namespace's own Issuer directly.
Only creation is judged: cert-manager's webhook makes a request's spec
immutable.

**Not reachable by customers:** Kubernetes CertificateSigningRequests
(cluster-scoped, not in `admin`; cert-manager's signer for them is behind a
feature gate that is off) and ACME Orders (customers may delete them, not
create them).

**Objects stored before the policies**, or before a
stricter version of them, are not judged again: a ValidatingAdmissionPolicy sees
writes only. `mainbus smoke` re-judges them read-only after every upgrade:
each Certificate of a `c-*` namespace by a server dry run of its own
unchanged object (an UPDATE, so the policy runs and nothing is stored;
`mainbus test-customer-policy` checks that the same command refuses one stored
while the binding was away), and every CertificateRequest of a `c-*`
namespace for a ClusterIssuer or an outside group that cert-manager's
controller did not make (`spec.username`, which cert-manager's webhook
fills from the requester). A FAIL names the object: delete it, and the
Secret it filled, then ask the customer.

### Your own certificates

For a name the platform CA does not cover (a public name such as
`shop.example.com`), or a certificate browsers trust without `mainbus
trust-ca`, a customer brings its own issuer, **in its own namespace**.
The policies allow it (`mainbus test-customer-policy`: a Certificate
from the namespace's own Issuer, for any name). Order the first one from the
CA's staging or test service.

**What is refused**, whatever the customer writes: a ClusterIssuer other
than `mainbus-ca`; an issuer of another API group than `cert-manager.io`
(external issuers such as step-issuer, AWS Private CA or Google CAS: none
is installed, and `certificates.yaml` refuses them); a platform hostname,
`api.<domain>` or a wildcard covering one, from any issuer.

**ACME, for example Let's Encrypt, with the customer's own account.** For
HTTP-01 the name's DNS points at the installation's public ingress address
(`loadbalancer.addresses.ingress`, or the provider's address in front of
it); the account key is a Secret in the namespace:

```yaml
apiVersion: cert-manager.io/v1
kind: Issuer
metadata: {name: letsencrypt, namespace: c-shop}
spec:
  acme:
    server: https://acme-v02.api.letsencrypt.org/directory
    email: ops@example.com
    privateKeySecretRef: {name: letsencrypt-account}
    solvers:
      - http01:                       # public names
          ingress: {ingressClassName: traefik}
      # - dns01: ...                  # VPN-only names and wildcards (below)
```

- **HTTP-01** for public names. cert-manager creates a solver Ingress in
  the namespace, without an entrypoint annotation, so on `websecure` and
  `vpn` (the Ingress policy refuses `web` for customers).
- **DNS-01** for a VPN-only name (Let's Encrypt cannot reach it, so
  HTTP-01 cannot work) and for wildcards: the customer's DNS provider's
  token in a Secret of the namespace, under `solvers[].dns01`.
- **Another CA that speaks ACME** (ZeroSSL, Sectigo or HARICA with
  external account binding, an internal step-ca with `caBundle`) works the
  same way. A CA that does not speak ACME works only through cert-manager's
  built-in Vault or Venafi issuers, or as a TLS Secret written by hand,
  which nothing renews.

**A CA of the customer's own:** an Issuer of kind CA, with its certificate
and key in a TLS Secret of the namespace (`spec.ca.secretName`). The key
then lives in the cluster, readable by whoever reads the namespace's
Secrets.

**On the Ingress:** `cert-manager.io/issuer: <name>` (not
`cert-manager.io/cluster-issuer`) and a `tls` section with the host and a
Secret name; ingress-shim creates the Certificate. Or a Certificate of the
customer's own with `issuerRef: {kind: Issuer, name: <name>}`.

```yaml
metadata:
  annotations:
    cert-manager.io/issuer: letsencrypt
spec:
  tls:
    - hosts: [shop.example.com]
      secretName: shop-tls
```

**HTTP-01 and the redirect.** Traefik's `web`
entrypoint (port 80) redirects every request permanently to HTTPS on
`websecure` (`platform/traefik/helmchartconfig.yaml`), so the challenge
`http://<name>/.well-known/acme-challenge/...` is answered on 443 by the
solver Ingress. Let's Encrypt follows redirects to HTTPS on 443 without
validating the certificate, and cert-manager's own self-check follows them
too, with `InsecureSkipVerify` (`pkg/issuer/acme/http/http.go`). Users of
Traefik report a global redirect breaking HTTP-01, so try the name with Let's
Encrypt's staging server first; if the challenge fails, use DNS-01. The
installation has to be reachable from the internet. `mainbus
test-public-ingress` (tests/README.md,
"The public ingress") runs exactly this path with Let's Encrypt's
production server on a cloud environment, once the operator has set its
DNS record.

A shared public ACME ClusterIssuer for customers (ADR-0019) would need its own
rules in `certificates.yaml` first.

### Certificates Traefik serves

Traefik does not tie a certificate to the Ingress that names its Secret.
Every Ingress's `tls` Secret, from any namespace, goes into its one
default store (`pkg/provider/kubernetes/ingress/kubernetes.go`,
`getCertificates`), and for a TLS connection it serves the stored
certificate whose names match the SNI, trying them in reverse order of
their sorted, comma-joined names (`pkg/tls/certificate_store.go`,
`GetBestCertificate` and `appendCertificate`; Traefik v3.7). The Ingress's
`tls.hosts` play no part. So a customer
Secret holding a certificate for `auth.<domain>,zz.<domain>` sorts before
the platform's `auth.<domain>` and is served for authentik's name, on both
entrypoints. Nobody trusts it (no MainBus client trusts a customer's own
CA, and `mainbus-ca` no longer signs a platform name for a customer), so it
does not impersonate authentik, but it breaks authentik, and with it every sign-in,
for everyone.

| How a customer could put one there | Closed by |
|---|---|
| A Certificate from `mainbus-ca` | `certificates.yaml` |
| A Certificate from its own Issuer (CA, self-signed, ACME), or ingress-shim with its own Issuer | `certificates.yaml` (platform names refused whatever the issuer) and `ingress.yaml` (no platform name in `tls.hosts`) |
| A TLS Secret written by hand, or by a CertificateRequest to its own Issuer copied into a Secret | **nothing**: no admission policy can read a certificate inside a Secret (CEL has no X.509), and Traefik reads `tls.crt` from any Secret type |
| An IngressRoute, a TLSStore or TLSOption named `default` (which would replace the default certificate or the TLS options of every router: the CRD provider accepts them from any namespace while `defaultTLSResourcesNamespace` is unset) | RBAC: customers' `admin` gets no `traefik.io` resource (the chart aggregates its ClusterRole only into `rbac.aggregateTo`, empty), and `mainbus test` keeps it so |

The third row is detected, not prevented: `mainbus smoke` fetches every
platform host through Traefik with only the MainBus root trusted, so a
hijacked host fails there. See "Limits of the customer layer".

## VPN-only applications

A customer application reachable only through the VPN (ADR-0026), and from
customer pods in the
cluster (below, "From inside the cluster"), takes a name under the reserved
subzone **`int.<domain>`**, at any depth (`wiki.int.<domain>`,
`a.b.int.<domain>`), and an Ingress on exactly the `vpn` entrypoint:

```yaml
metadata:
  annotations:
    traefik.ingress.kubernetes.io/router.entrypoints: vpn
spec:
  rules:
    - host: wiki.int.<domain>
```

- **DNS needs nothing.** Cluster DNS answers every name under
  `int.<domain>` with traefik-vpn's address
  (platform/traefik/coredns-helmchartconfig.yaml), for pods and for VPN
  clients, which resolve `<domain>` through it. AAAA and every other type
  are answered empty, so no name under it reaches a public resolver or a
  wildcard record.
- **The policy:** a rule for a name under `int.<domain>` on any other
  entrypoint, or on none (both), is refused (`mainbus-customer-ingress`).
  The other way round is free: a VPN-only application may use the
  customer's own domain with its own DNS.
- **TLS:** a wildcard `*.int.<domain>` (one level) or single names from
  `mainbus-ca` are allowed by `certificates.yaml` as any name under
  `<domain>`; no platform hostname is under `int.`, which mainbus test keeps
  (https://docs.hardstaq.com/mainbus/naming.html#reserved-names).
- **From inside the cluster, by name or by Service.** A pod resolving
  `wiki.int.<domain>` gets traefik-vpn's address. Customer pods reach that
  entrypoint (the exception `vpn-entrypoint`,
  above), so an application in any customer namespace may call a VPN-only
  application by its name, through Traefik, as well as by
  `<service>.<namespace>.svc`. A customer's own NetworkPolicy closes the
  Service path to other customers, not the path by name: that one arrives
  from Traefik's pods, which the application must admit for its Ingress to
  work at all. So a VPN-only application is protected from other
  customers' pods only by its own sign-in, as it is from VPN clients.

## The customer repository

`mainbus-operator/customer-objects` in the installation's own Forgejo,
created by the Job `forgejo-customer-objects`
([../forgejo/README.md](../forgejo/README.md), "Customer objects"):

- **Organisation `mainbus-operator`**, visibility `private`: only its members
  see it. Its members are the team Owners, which authentik's `mainbus-admins`
  join at sign-in (`groupTeamMap`); site administrators see it anyway. No
  customer group is mapped to it.
- **Repository `customer-objects`**, private, code only, branch `master`
  (the Job renames a branch `main`:
  [platform/forgejo/README.md](../forgejo/README.md), "Branch master").
- **Account `mainbus-flux`**: a local Forgejo account, restricted (it sees
  only what it is given), private, never an administrator, read access to
  this repository alone. Flux reads with it over the in-cluster Service
  `forgejo-http.mainbus-forgejo.svc:3000`, plain HTTP: Forgejo is VPN-only
  behind Traefik, whose `vpn` entrypoint does not admit `flux-system`, and
  source-controller allows basic authentication over HTTP
  (`WithInsecureCredentialsOverHTTP` for HTTP transports,
  `gitrepository_controller.go`). Its password is generated
  (`generated_secrets.yml`, `forgejo-flux` and `customer-objects-auth`); the
  Job sets it in Forgejo and resets it when it differs. It is not an authentik
  user.
- **The example** `c-example`: on an installation whose `stage` is
  `lab` (ADR-0027), the Job adds `namespaces/c-example/` once, at the
  environment's defaults; a customer's installation starts with none.
- **The backfill of `team-access.yaml`**: for every directory
  `namespaces/c-*/` that has none, the Job adds the file (the example's, with
  the namespace's name) in one commit, and never touches a directory that has
  it, whatever it holds. The Job runs when its content changes (delete the Job
  to run it again), so a namespace written without the file lacks it until the
  next run: `mainbus smoke` fails on
  it. `access.yaml` is never touched.

The Flux Kustomization `customer-objects` (`flux-system`) applies
`namespaces/` of that repository with `serviceAccountName: customer-objects`:
no variable substitution, no decryption, `prune: true` (namespaces excepted,
by their annotation), every 10 minutes and whenever the GitRepository sees a
new commit (every minute).

## What the UI writes

The contract for the MainBus UI (or anyone writing to the repository). The
UI commits to `master` of `mainbus-operator/customer-objects` as the Forgejo
machine account `mainbus-ui` (write on this repository alone, made by the
Job), with the person who asked as the commit's author
([../mainbus-ui/README.md](../mainbus-ui/README.md), "Namespaces"). The UI
creates namespaces, at the defaults, with the `customer-admins`
RoleBinding and the team access.

**Layout:** one directory per namespace, five files, nothing else under
`namespaces/` except Markdown. No `kustomization.yaml` anywhere: Flux
generates one from every `.yaml` file under `namespaces/` (a subdirectory
with its own `kustomization.yaml` would be built on its own terms).

```
namespaces/c-<name>/namespace.yaml
namespaces/c-<name>/quota.yaml
namespaces/c-<name>/limits.yaml
namespaces/c-<name>/access.yaml
namespaces/c-<name>/team-access.yaml
```

**`namespace.yaml`:**

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: c-<name>
  labels:
    mainbus.hardstaq.com/layer: customer
    pod-security.kubernetes.io/enforce: baseline
    pod-security.kubernetes.io/warn: restricted
  annotations:
    kustomize.toolkit.fluxcd.io/prune: disabled
```

**`quota.yaml`:** the six keys, quantities as strings. Defaults for a new
namespace: `customer_quota_cpu`, `customer_quota_memory`,
`customer_quota_storage`; the most the UI may offer:
`customer_max_quota_cpu`, `customer_max_quota_memory`,
`customer_max_quota_storage`. All are keys of the ConfigMap
`flux-system/mainbus-environment` (from `environment.yml`
`customer_namespaces`); the UI reads them there. `limits.memory` is the
memory value as well.

```yaml
apiVersion: v1
kind: ResourceQuota
metadata:
  name: customer-quota
  namespace: c-<name>
spec:
  hard:
    requests.cpu: "<cpu>"
    requests.memory: "<memory>"
    limits.memory: "<memory>"
    requests.storage: "<storage>"
    services.loadbalancers: "0"
    services.nodeports: "0"
```

**`limits.yaml`:** each container's default requests and memory limit, from
`customer_container_cpu` and `customer_container_memory`.

```yaml
apiVersion: v1
kind: LimitRange
metadata:
  name: customer-limits
  namespace: c-<name>
spec:
  limits:
    - type: Container
      defaultRequest:
        cpu: "<container cpu>"
        memory: "<container memory>"
      default:
        memory: "<container memory>"
```

**`access.yaml`:** one RoleBinding per authentik group, always one for
`customer-admins`; the RoleBinding is named after the group, the subject is
the group with the API server's `oidc:` prefix, the role is always the
ClusterRole `admin`.

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: customer-admins
  namespace: c-<name>
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: Group
    name: oidc:customer-admins
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: admin
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: customer-<team>
  namespace: c-<name>
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: Group
    name: oidc:customer-<team>
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: admin
```

**`team-access.yaml`:** who works in the namespace besides its administrators:
two RoleBindings, written once with the namespace and
never rewritten by the UI or the Job. The creation form has one select,
"Developers": **can deploy** (the default) or **read only**. The first binds
`edit` to `oidc:customer-developers`, the second `view` (no Secrets). The
binding's name carries the role, because a RoleBinding's
`roleRef` cannot change: `customer-developers-edit` or
`customer-developers-view`. The viewers' binding is always the same. Changing
the choice afterwards is a change to this one file in Git, made by the operator
(rename and re-role the first binding).

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: customer-developers-edit    # customer-developers-view with "read only"
  namespace: c-<name>
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: Group
    name: oidc:customer-developers
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: edit                        # view with "read only"
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: customer-viewers-view
  namespace: c-<name>
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: Group
    name: oidc:customer-viewers
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: view
```

**A namespace no developer may enter** (a sensitive application): the
operator commits a `team-access.yaml` of its own, with the
viewers' binding alone and an annotation that says it is meant. The Job's
backfill sees a file and leaves it, on every run; `mainbus smoke` reads the
annotation and says "keeps developers out on purpose" instead of failing.
Viewers-only with the annotation is the one supported variant. **Never delete
the file** (to "remove" it, or to start over): the next run of the Job, which
runs whenever its content changes, which normally means every release, finds a
directory without it and commits the standard one, developers on `edit` and
Secrets included. To let developers back in, replace the file's content, do not
delete it. The
viewers stay: every Grafana viewer reads this namespace's logs whatever is
done, and `view` shows no Secrets. Its database
archives do not stay closed: the customer gateway's one key, readable as
`db-backup` in every ordinary namespace with a database, reaches them
("One key per installation, and what it reaches"). A namespace that
viewers may not see either is not offered: bind a group the operator made in it,
as for a contractor (the recipe above). Do not commit a `team-access.yaml` with
no object at all: Flux's generator may refuse it, and smoke
cannot tell it from a missing file.

```yaml
# namespaces/c-<name>/team-access.yaml, developers kept out (the operator)
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: customer-viewers-view
  namespace: c-<name>
  annotations:
    mainbus.hardstaq.com/developers: excluded
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: Group
    name: oidc:customer-viewers
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: view
```

**Changes a writer of the repository may make:** create a directory; raise or lower the quota
within `max_quota`; add or remove RoleBindings. **Never:** delete a
directory to delete a namespace (it does not: the namespace stays, and
the operator deletes it), change a namespace's name, or write any other
kind; Flux's identity cannot apply it and the Kustomization fails until the
commit is reverted. Above the ceiling, the request goes to the operator,
who raises `max_quota` in `environment.yml` (and `mainbus up`).

**Seeing the result:** the Kustomization `flux-system/customer-objects`
(its Ready condition and message) and the namespace itself. A refused
object names the policy and its message, for example `ValidatingAdmissionPolicy
'mainbus-customer-quota' ... denied request: requests.cpu is above the
plan's ceiling (4); ask the operator.`

## Tests

- **Offline, `mainbus test`** (`tests/render/validate.py`, section "Customer
  layer"): the policies, their bindings and selectors, the reserved names
  against `platform/namespaces` and `mainbus_hostnames`, the hostnames
  against the Flux variables (in the Ingress and the certificate policies),
  `mainbus-ca` as the only ClusterIssuer for customers and the cert-manager
  user name the request policy trusts, the `int.<domain>` rule, the
  priority policies, the network boundary and its exceptions against this
  README, the identity's RBAC, the sync and the Job, the
  generated secrets, `environment.yml`'s `customer_namespaces`, and the
  example `c-example` against the same rules in Python.
- **The CEL itself, `mainbus test-customer-policy`**
  (`tests/customer_layer/policy_live.py`): a throwaway kind cluster
  (`mainbus-policy`, deleted at the end), cert-manager's CRDs and the
  ClusterRoles its chart aggregates into `admin` (from the pinned chart,
  checked against `chart_digest`; no controller runs), the
  ClusterNetworkPolicy CRD of the pinned rke2-canal chart (the boundary is
  only checked to be a valid object there: kind's CNI enforces no policy),
  the policies
  rendered with `mainbus test`'s values, the example applied as the identity,
  and about 390 checks, allowed or refused: names, labels, quota and its ceiling,
  limits, RoleBindings, pods and claims before the quota, Pod Security, a
  customer admin's own rights, the priority (a pod naming no class, a
  Deployment's pod, a pod naming a platform class, a platform pod),
  Ingresses (names under `int.<domain>` included), Certificates (from `mainbus-ca`
  and from the customer's own Issuer) and CertificateRequests (as a
  customer admin, as cert-manager's controller, and outside customer
  namespaces), `mainbus smoke`'s dry run re-judging a Certificate stored
  before the policy, dashboard ConfigMaps (uids, escapes, keys,
  binaryData, folder names, an 807 KiB dashboard), and Services (`externalIPs`
  refused on create and update, as a
  customer admin and as the operator, admitted outside customer
  namespaces; LoadBalancer and NodePort refused;
  `services/status` not writable by a customer admin). The policies'
  type checker warns that it does not know the ResourceList fields
  (`spec.hard`, a LimitRange's `default` and `defaultRequest`); those
  warnings are expected and the test fails on any other.
  Databases and volume snapshots (ADR-0045): CloudNativePG's and the Barman
  Cloud plugin's CRDs (from the
  pinned charts, checked against `chart_digest`; no operator or plugin
  runs) and the VolumeSnapshot CRDs of external-snapshotter v8.7.0, which
  RKE2 v1.36.7 installs (vendored in
  `tests/customer_layer/fixtures/volumesnapshot-crds.yaml`, each part
  checked against its sha256; no snapshot-controller runs); the
  customer's examples admitted as a customer admin; what the
  roles aggregate (`admin` and `edit` write Clusters, ObjectStores and
  VolumeSnapshots, `view` only reads, nobody gets VolumeSnapshotContents,
  classes or `clusters/status`); each rule of the four policies refused,
  on create and on update, and admitted outside customer namespaces; the
  snapshot count added to a new quota, an explicit one kept, and a second
  server-side apply as `customer-objects` with Flux's field manager
  leaving the quota's `resourceVersion` unchanged; a customer
  Kustomization decrypting with SOPS. A claim's `dataSourceRef.namespace`
  is checked as refused or dropped: kind, like RKE2, runs without the
  `CrossNamespaceVolumeDataSource` gate, so the API server drops it
  before the policy sees it. Offline, `tests/customer_data/test_policies.py`
  checks the objects, their CEL text, the boundary's rule and this
  README's rows.
- **The network boundary from real pods, `mainbus test-customer-network
  -e <env>`** (`tests/customer_layer/network_live.py`): on an
  installation of stage `lab` or `pre` only, the cases of "The live
  check", each closed case paired with a control pod in a platform
  namespace, the priority of a customer pod, a customer Service with
  `externalIPs` (traefik-vpn's ClusterIP, a node's address) refused by
  `mainbus-customer-services` in a server dry run, and the customer backup
  gateway's Service open on 8080 (the exception `customer-backup-gateway`,
  ADR-0045; skipped while it has no ready pod)
  while the platform's gateway stays a closed case; its offline parts (the
  stage it refuses, the pairing, the objects it creates) run in `mainbus
  test` (`tests/customer_layer/test_network_live.py`).

## Verify

On an installation, after `mainbus up` and `mainbus secrets-init` (its new
Secrets committed and pushed):

```sh
kubectl get validatingadmissionpolicy,validatingadmissionpolicybinding | grep mainbus-customer
kubectl -n mainbus-forgejo logs job/forgejo-customer-objects        # done: N change(s)
flux get source git customer-objects
flux get kustomization customer-objects
kubectl get ns c-example --show-labels                              # stage lab only
kubectl -n c-example get resourcequota,limitrange,rolebinding
# The groups, by impersonation (changes nothing; no account is made):
for g in customer-admins customer-developers customer-viewers; do
  kubectl auth can-i list namespaces --as oidc:probe --as-group oidc:$g        # yes
done
kubectl auth can-i create deployments -n c-example --as oidc:probe --as-group oidc:customer-developers   # yes
kubectl auth can-i get secrets -n c-example --as oidc:probe --as-group oidc:customer-viewers              # no
kubectl auth can-i get pods -n mainbus-forgejo --as oidc:probe --as-group oidc:customer-developers        # no
# Databases and snapshots (ADR-0045): the aggregated roles.
kubectl auth can-i create clusters.postgresql.cnpg.io -n c-example --as oidc:probe --as-group oidc:customer-developers   # yes
kubectl auth can-i create volumesnapshots.snapshot.storage.k8s.io -n c-example --as oidc:probe --as-group oidc:customer-viewers   # no
kubectl -n c-example get resourcequota customer-quota -o jsonpath='{.spec.hard}'   # count/volumesnapshots...: "10"
# A refusal, without changing anything:
kubectl --as system:serviceaccount:flux-system:customer-objects create namespace c-mainbus-x --dry-run=server
# A customer admin asking mainbus-ca for authentik's name: refused by mainbus-customer-certificates.
kubectl --as oidc:probe --as-group oidc:customer-admins -n c-example create --dry-run=server -f - <<EOF
apiVersion: cert-manager.io/v1
kind: Certificate
metadata: {name: probe}
spec: {secretName: probe, issuerRef: {kind: ClusterIssuer, name: mainbus-ca}, dnsNames: [auth.<domain>]}
EOF
# A customer Service claiming traefik-vpn's address: refused by mainbus-customer-services.
kubectl --as oidc:probe --as-group oidc:customer-admins -n c-example create --dry-run=server -f - <<EOF
apiVersion: v1
kind: Service
metadata: {name: probe}
spec: {ports: [{port: 443}], externalIPs: [$(kubectl -n kube-system get svc traefik-vpn -o jsonpath='{.spec.clusterIP}')]}
EOF
# Certificates and CertificateRequests of customer namespaces made before the policies: mainbus smoke
# re-judges them ("Objects stored before the policies"), read-only.
mainbus smoke -e <env>     # == Customer layer: every Certificate ... passes today's policy; no CertificateRequest ...
# The network boundary and the priority from real pods (stage lab or pre only; makes and deletes
# c-netcheck-a, c-netcheck-b and a pod in mainbus-monitoring):
mainbus test-customer-network -e <env>   # == summary: N ok (M boundary proven, ...), 0 failed
```

`--as` with the group checks both RBAC (the customer's `admin`, with
cert-manager's aggregated role) and the policy, as a customer would meet
them; no user is created.

## Limits of the customer layer

- **The plan's ceiling is per namespace**, not per customer: the policy cannot
  sum quotas across namespaces. Keep the total in view when you raise
  `max_quota` or add namespaces.
- **Traefik CRDs and Gateway API:** customers' `admin` role gets no
  `traefik.io` resource (rke2-traefik aggregates
  its ClusterRole only into `rbac.aggregateTo`, empty; `mainbus test` keeps it empty and the
  Gateway API provider off). If either changes, the Ingress policy needs a sibling for
  IngressRoutes, and TLSStores and TLSOptions need a rule too.
- **TLS Secrets the customer writes itself** can break a platform
  host (above, "Certificates Traefik serves"): Traefik would serve them for
  it. `mainbus smoke` detects it, nothing prevents it: run it regularly, and
  delete the Secret it leads to. Prevention would take a controller that reads
  the certificates in the Secrets customer Ingresses name, or a second Traefik
  for customers; Traefik's
  `defaultTLSResourcesNamespace` plus platform certificates in a TLSStore
  does not help, since the store is shared.
  Traefik's `traefik_tls_certs_not_after` is no alarm for it either: it has
  a `sans` label, but Traefik keeps a renewed certificate's old serial
  exported until the pod restarts, so "more than one certificate naming a
  platform host" fires on every renewal.
- **The repository's restore.** It lives in Forgejo, so it is backed up
  with Forgejo's volume and database (ADR-0031). After a restore
  (https://docs.hardstaq.com/mainbus/backups.html#restore) the customer
  namespaces come back from it, with their quota, LimitRange and RoleBindings,
  and their volumes from Longhorn's backups. What a customer applied through
  the API instead of Git (its Secrets, its own Flux objects) does not: it lives
  only in etcd, which that restore does not bring back.
- **Headlamp and the customer groups.** Their rights are the namespace list and
  what each namespace binds, so Headlamp's cluster-wide views stay empty for
  them.
- **Check by hand, in a browser,** after an upgrade of authentik, Grafana or
  Headlamp: a customer admin adds and removes a member in authentik without an
  alert, a developer's sign-in gives Grafana's Viewer role and Explore but no
  save, Headlamp shows the workloads of a chosen namespace, and the MainBus
  UI's form creates a namespace.

## Dashboard

[customers.json](../monitoring-metrics/dashboards/customers.json) in Grafana's folder MainBus. Per c-* namespace: quota used against hard (`kube_resourcequota`), pods not ready, restarts, the fullest volumes, and the customers' Traefik services' requests and 5xx; its logs panel holds the kustomize-controller lines that name a c- namespace (the customer repository's sync), not the customers' own applications. Grouped by namespace, never by pod.

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
