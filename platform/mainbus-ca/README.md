# mainbus-ca: the platform's private CA

Every web service of an installation (`https://<service>.<domain>`) has a
certificate from the ClusterIssuer `mainbus-ca`. This directory holds only
that ClusterIssuer; what it signs with comes from the workstation.

<!-- >>> Root and intermediate (ADR-0030) >>> -->
## Root and intermediate (ADR-0030)

| | Root | Intermediate |
|---|---|---|
| Key | ECDSA P-256 | ECDSA P-256 |
| Valid | 10 years | 1 year, renewed by `mainbus up` with less than 90 days left |
| Constraints | `CA:true`; name constraints (critical): DNS `<domain>` only, no IP address (a root made by an older version may have none, below) | `CA:true, pathlen:0`; the same name constraints, whatever the root |
| Subject | `O=MainBus, OU=Root CA outside the cluster, CN=MainBus <env> root CA` | `O=MainBus, CN=MainBus <env> intermediate CA` |
| Where | `environments/<env>/.secrets/mainbus-ca.crt` (public) and `mainbus-ca.key.age` (the key, encrypted to the environment's `age.key`), on the workstation only | Secret `cert-manager/mainbus-ca` |
| Made by | env_secrets (`mainbus up`, `mainbus secrets-init`), once per environment | role `mainbus_ca` (`mainbus up`, playbook `42-mainbus-ca.yml`) |
| Lost | Irreplaceable: a new root means re-trusting it everywhere (https://docs.hardstaq.com/mainbus/operator-records.html) | Replaced by the next `mainbus up` under the same root |

Both are made by `scripts/mainbus-ca.sh` (`root`, `check`, `intermediate`),
with openssl and the pinned `age`. Neither private key is ever written to
disk in clear:

- the root key is created in the script's memory and written only by
  `age -e`, encrypted to the environment's age key; to sign, `age -d`
  decrypts it into a pipe that openssl reads (`-CAkey <(...)`);
- the intermediate key is created in memory too, and leaves the script only
  inside the Secret manifest on stdout, which Ansible keeps in memory
  (`no_log`) and pipes to the node's kubectl over SSH (`kubectl replace -f
  -`, or `create` the first time): no file on the workstation or the node,
  no `last-applied-configuration` copy of the key;
- no here-doc or here-string carries a key (bash may back those with a
  temporary file), and openssl writes no serial file.
  `tests/mainbus_ca/test_mainbus_ca.py` checks that the secrets directory
  and a private TMPDIR hold no key in clear afterwards.

The Secret keeps the shape the ClusterIssuer expects: `tls.crt` the
intermediate followed by the root, `tls.key` the intermediate's key,
`ca.crt` the root. With the root at the end of the chain, cert-manager puts
the root into every issued certificate's `ca.crt` and the intermediate after
the leaf in its `tls.crt`, so Traefik serves the full chain and every pod
that trusts authentik through its own `ca.crt` (Forgejo, Grafana, Headlamp,
wg-portal, mainbus-ui, vpn-leavers) trusts the root.

### Who trusts the root

| Client | How |
|---|---|
| The workstation (browsers, curl) | `mainbus trust-ca`, from `environments/<env>/.secrets/mainbus-ca.crt` |
| The API server (OIDC to authentik) | cluster_access writes `ca.crt` of `cert-manager/mainbus-ca` into its authentication configuration |
| Pods that call authentik | `ca.crt` of their own certificate Secret (platform/authentik/README.md, "Trust") |
| Customer applications that call authentik | the same, from a Certificate of `mainbus-ca` in their namespace, by their own doing; nothing distributes the root to them (platform/customer-namespaces/README.md, "Exceptions") |
| Tools outside the cluster (load tests), kubelogin, the containerd registry configuration | `environments/<env>/.secrets/mainbus-ca.crt` (or a copy of it) |

### What it signs

Only DNS names under the environment's `<domain>`, which is what the name
constraints allow (ADR-0030, "Name constraints"; `mainbus test` checks the
platform's side, `tests/render/validate.py` and `tests/mainbus_ca`):

| Name | Certificate |
|---|---|
| `auth.<domain>` | `authentik-tls`, from the Ingress annotation (ingress-shim) |
| `pass.<domain>` | `vaultwarden-tls`, from the Ingress annotation |
| `git.<domain>`, `console.<domain>`, `grafana.<domain>`, `vpn.<domain>`, `ui.<domain>` | `platform/<component>/certificate/` |
| Customer names: `<domain>` or under it, `int.<domain>` included, a wildcard only as the whole first label | Customer Certificates, as `policy/certificates.yaml` in platform/customer-namespaces allows them: DNS names only |

Not this CA: the API server (`api.<domain>`, RKE2's own CA), the
webhooks (cert-manager's, CloudNativePG's, Longhorn's own), the Barman
Cloud plugin's certificates (its chart's own Issuer in `cnpg-system`),
`ssh.git.<domain>` (SSH, no certificate). No `*.svc` name, no IP address.
A future need outside `<domain>` gets its own in-cluster issuer, which no
workstation trusts, rather than a wider constraint.

A root made by an older version may have no constraints and is kept: `mainbus
up` and `mainbus trust-ca` say so until it is replaced
(https://docs.hardstaq.com/mainbus/operator-records.html#replacing-the-root-ca). The intermediate is
constrained even then: `mainbus up` renews one that is not.

### What `mainbus up` does

1. env_secrets: creates the root if there is none and the environment has
   no nodes (or `mainbus-ca.crt` is the old in-cluster CA's copy, below);
   otherwise checks that the certificate belongs to the key.
2. `42-mainbus-ca.yml`, after Flux: waits for the namespace `cert-manager`,
   reads the Secret's `tls.crt` and `ca.crt` (never `tls.key`) and checks
   them on the workstation (`mainbus-ca.sh check`). A new intermediate when
   there is none, when it does not chain to the root, when it is not
   followed by the root, when `ca.crt` is another root, or when it has less
   than 90 days left.
3. Every Certificate of `mainbus-ca` whose Secret does not carry the
   intermediate and root now in place is re-issued the way `cmctl renew`
   does it (status condition `Issuing=True`, reason `ManuallyTriggered`):
   cert-manager does not re-issue because its CA changed. The run waits
   until each one carries the new intermediate. The old Secret serves
   until then.
4. Only when the root changed (the migration): the pods that mount a
   re-issued Secret are deleted, so their controllers start them with the
   new root (Go programs read their CA files once).

On a fresh install the ClusterIssuer is not Ready until step 2 has written
the Secret, a few minutes after Flux starts; Flux's Kustomization
`mainbus-ca` retries meanwhile.

### Checking the intermediate's expiry

The intermediate is not a cert-manager Certificate, so
`certmanager_certificate_expiration_timestamp_seconds` does not cover it.
It is watched through what Traefik serves: every platform host's chain is
the leaf and this intermediate, and Alloy reads the earliest date of each
chain (`probe_ssl_earliest_cert_expiry`, job `certificates/ingress`;
platform/monitoring-collector/README.md, "Certificates").
`MainBusIngressCertificateExpiringSoon` fires when it is under 21 days and
`MainBusIngressCertificateExpiryImminent` (critical) under 7
(https://docs.hardstaq.com/mainbus/alerts.html#catalog), long after `mainbus up` would have renewed
it (90 days): the chain shows it only once it is closer than the host's
leaf. No alert fires at 90 days: `mainbus smoke` checks
it, and the same check by hand, read-only:

```sh
kubectl -n cert-manager get secret mainbus-ca -o jsonpath='{.data.tls\.crt}' | base64 -d \
  | openssl x509 -noout -subject -issuer -enddate -checkend $((90*86400))
```

"Certificate will expire" means the next `mainbus up` renews it; run one
before the end date. `mainbus up` does this check itself on every run.

### Migration from the in-cluster root

For an environment whose root cert-manager generated in the cluster
(Certificate `cert-manager/mainbus-ca`, issuer `mainbus-selfsigned`), once per
environment:

1. Move the environment to this version. Flux prunes that Certificate and the
   self-signed issuer; the Secret stays and keeps signing with the old CA.
   `42-mainbus-ca.yml` refuses to run, changing nothing, while the
   Certificate exists.
2. `mainbus up`. The root is created (over `mainbus-ca.crt`, which was only the
   copy of the old CA that `mainbus trust-ca` wrote), the intermediate written,
   every certificate re-issued, the pods that read `ca.crt` restarted, and
   the API server given the new root.
3. `mainbus trust-ca` on every workstation, and the new root wherever the old
   CA was copied by hand (`~/.kube/mainbus-ca-<env>.crt`, phones, other
   browsers).

An environment whose old CA was never copied to `mainbus-ca.crt` is
refused at step 2 (a missing root key next to existing nodes looks like a
lost one): run that first `mainbus up` with `-e env_secrets_allow_new_ca=true`.

<!-- <<< Root and intermediate (ADR-0030) <<< -->

## Who can read the key

Anyone who reads that Secret can issue certificates every MainBus client
trusts, for any name, until the intermediate expires or is replaced (the root's key is never in the cluster, ADR-0030). So the list of who can is
kept short and written down: `key-readers.yaml` here, with the reason for
each subject.

**The check.** `mainbus ca-key-readers -e <env>` (scripts/ca-key-readers.py)
reads a running cluster's RBAC, read-only, and lists every subject that can
read the Secret (get, list or watch on Secrets in cert-manager, through any
ClusterRoleBinding or a RoleBinding in cert-manager, aggregated ClusterRoles
included) or reach it another way (create pods or workloads in cert-manager,
exec into its pods, mint a token for one of its service accounts,
nodes/proxy, impersonate, bind or escalate roles). A subject missing from
`key-readers.yaml` fails it. `mainbus test` runs the same judgement on fixtures
and on every RBAC manifest under `platform/`, and holds the values that keep
kube-prometheus-stack off the key (tests/ca_key_readers). Charts' own RBAC is
rendered only in the cluster, so the live check is the one that sees it all;
it is small enough to run with every review.

**Trimmed.** Three subjects that could list every Secret in the cluster with
their charts' defaults:

| Subject | Chart's default | In MainBus |
|---|---|---|
| `mainbus-monitoring/grafana` (dashboard and datasource sidecars) | ClusterRole: get, list, watch on ConfigMaps and Secrets, everywhere | Role `grafana-sidecar` in mainbus-monitoring: ConfigMaps only; the sidecars load ConfigMaps from mainbus-monitoring only |
| `mainbus-monitoring/kube-state-metrics` | ClusterRole: list, watch on Secrets | No Secrets: the `secrets` collector is off (no `kube_secret_*` metrics; nothing in the chart used them) |
| `mainbus-monitoring/monitoring-operator` (Prometheus Operator) | ClusterRole: Secrets and StatefulSets, read and write, everywhere | Role `monitoring-operator` in mainbus-monitoring; the operator watches Prometheus and Alertmanager there only (`*InstanceNamespaces`) |

The details are in platform/monitoring-metrics (README, `rbac.yaml`, the
HelmRelease's comments).

**Not readers.** RKE2's Multus (`rke2-multus`) has `*` on
resources of `k8s.cni.cncf.io` only, not Secrets. authentik's viewers
(`oidc:mainbus-viewers`, `view`) cannot read Secrets anywhere; `mainbus test`
holds that.

**Kept, and why.** RBAC only adds permissions; none of these can be
narrowed to "every namespace but cert-manager".

- **Cluster administrators**: `system:masters` (RKE2's admin kubeconfig),
  authentik's `oidc:mainbus-admins` (ADR-0017), Flux's kustomize-controller,
  helm-controller and flux-operator, Longhorn's support bundle, and RKE2's
  chart install Jobs (`helm-rke2-*`), all bound to `cluster-admin` by design.
  Flux's other controllers (source, notification, image-*, source-watcher)
  read the Secret a source or provider names, in any namespace, through
  Flux's `crd-controller` ClusterRole.
- **Kubernetes' control plane**: the controller manager, the garbage
  collector, the namespace and resource quota controllers.
- **Traefik** (`kube-system/rke2-traefik`) serves each Ingress's own TLS
  Secret, in any namespace. Traefik 3.7 can watch a fixed list of namespaces
  (`providers.*.namespaces` with `rbac.namespaced`), not a pattern, and
  customer namespaces `c-*` come and go (ADR-0024): a list would need Traefik
  reconfigured and restarted for each one. It is also the component closest
  to the internet, which is why the root's key is kept out of the cluster
  (below).
- **cert-manager**: its controller signs with the key and writes every
  Certificate's Secret, in any namespace. Its cainjector reads Secrets to
  inject CA bundles; the one it needs, the webhook's CA, is in cert-manager
  itself, so even scoped to that namespace it would still reach the key.
- **Upstream operators**: CloudNativePG (`clusterWide`, it manages the
  Secrets of a Cluster in any namespace) and Longhorn (backup target and
  volume encryption Secrets in any namespace; its role also has `*` on
  ClusterRoles and ClusterRoleBindings). Patching their charts' RBAC would
  break their upgrades, so they keep their own.
- **Indirect, no read**: KubeVirt and CDI (platform/vms) create pods in
  any namespace; Kubernetes' workload controllers create pods; the API
  server's kubelet client has nodes/proxy; RKE2's supervisor mints tokens.
  `flux-system/customer-objects` may bind `admin`, which reads Secrets; its
  ValidatingAdmissionPolicy allows that only in `c-*` namespaces
  (platform/customer-namespaces).

## Who can sign with it

A different question from reading the key, and a wider one: anyone who may
create a cert-manager Certificate or CertificateRequest naming the
ClusterIssuer `mainbus-ca` gets it signed, for any name, because
cert-manager's default approver approves every request. Kubernetes' `admin`
and `edit` roles include that (cert-manager's chart aggregates
`cert-manager-edit` into them), and customers get `admin` in their
namespaces (ADR-0024).

In customer namespaces two ValidatingAdmissionPolicies narrow it
(platform/customer-namespaces/policy/certificates.yaml; README there,
"Certificates"): a Certificate naming `mainbus-ca` gets only DNS names
under `<domain>`, never a platform hostname, `api.<domain>` or a wildcard
covering one, never IP, URI or email names, never a CA; no other
ClusterIssuer is available; and a CertificateRequest for a ClusterIssuer is
created only by cert-manager's controller, from a Certificate already
judged. Outside customer namespaces the policies do not apply: whoever
holds `admin` or `edit` there can still sign any name. cert-manager's approver-policy
would do the same with one more controller, which these rules, expressible in
CEL, do not need.

## Encryption at rest

RKE2 encrypts Secrets in etcd with `aescbc`, its default: the key is in
`/var/lib/rancher/rke2/server/cred/encryption-config.json` on every server
and the API server's
`apiserver_storage_transformation_operations_total` shows every Secret read
from and written to storage through the `k8s:enc:aescbc:v1:` transformer.

What that protects against: an etcd data directory, an etcd snapshot or a
disk image read on its own, without that file. RKE2 also keeps the file in
etcd's bootstrap data, encrypted with the cluster token, so a snapshot
together with the token is enough.

What it does not: anyone who reads Secrets through the API (everyone above
gets them decrypted), and root on a server node (the key file, etcd, the API
server's memory and the kubelet's mounted copies are all there). Root on any
node also reads the Secrets mounted into pods on that node; cert-manager's
pods are where the CA's key is used.

## The key the list guards

This Secret holds the intermediate, not the root (ADR-0030): still a key
to guard with the same list, but one that expires within a year and can be
replaced without touching every client's trust store. The root's key stays
on the workstation. `key-readers.yaml` names the Secret by its place
(`cert-manager/mainbus-ca`), which the script takes from its `NAMESPACE` and
`SECRET`.

## Dashboard

[cert-manager.json](../monitoring-metrics/dashboards/cert-manager.json) in Grafana's folder MainBus. cert-manager's dashboard covers cert-manager and this ClusterIssuer: certificates not ready, the one expiring first and the ten expiring first, whether `mainbus-ca` is Ready (`certmanager_clusterissuer_ready_status`), the controllers' sync calls (the ServiceMonitor in `platform/cert-manager/monitoring`, `certmanager_*`), cert-manager's pods and logs. The intermediate's expiry is read in the chain of every platform host, not on this dashboard (https://docs.hardstaq.com/mainbus/alerts.html#catalog).

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
