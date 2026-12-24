# traefik

The ingress of the platform. Traefik is not installed here: RKE2 installs
it from the `rke2-traefik` chart it ships (`ingress-controller: [traefik]` in
the RKE2 config). This directory only overrides that chart's values with a
`HelmChartConfig`, which RKE2's helm-controller merges in:

- Service type `LoadBalancer`, address from the annotation
  `kube-vip.io/loadbalancerIPs`, substituted per environment (`ingress_ip`)
- IngressClass `traefik` (RKE2 also marks it the cluster default)
- HTTP on port 80 redirects permanently to HTTPS on 443
- a second HTTPS entrypoint, `vpn`, for the VPN (ADR-0026, below)
- `allowCrossNamespace` and ExternalName Services off, written down
  explicitly; `mainbus test` holds them

It also carries the rest of the VPN ingress: the Service `traefik-vpn`, a
NetworkPolicy on Traefik's pods, and a `HelmChartConfig` for RKE2's CoreDNS.
`monitoring/` holds the PodMonitor Alloy scrapes Traefik through, applied
by its own Flux Kustomization (below, "Metrics").

The chart versions are RKE2's, recorded in `releases/<version>.yaml` under
`networking.traefik` and `networking.coredns`. When RKE2 is bumped, check
these values against the charts it then ships; the CoreDNS one copies the
chart's default server block (Helm replaces lists), so compare that block.

## Two entrypoints (ADR-0026)

| Entrypoint | Container port | Reached through | Who |
|---|---|---|---|
| `web` | 8000, host port 80 | The LoadBalancer (`ingress_ip`) and `traefik-vpn` port 80 | Anyone; only redirects to HTTPS |
| `websecure` | 8443, host port 443 | The LoadBalancer (`ingress_ip`) | Anyone on the internet |
| `vpn` | 8444, no host port | Only the ClusterIP Service `kube-system/traefik-vpn`, port 443 | wg-portal (VPN clients), authentik's in-cluster clients, customer pods, the nodes |
| `metrics`, `traefik` | 9100, 8080 | Pod IP | Alloy scrapes `metrics` (below), the probes call `traefik` |

Both HTTPS entrypoints serve the same certificates: each Ingress's own `tls`
Secret.

**`traefik-vpn`** (`service-vpn.yaml`) is ours, not one of the chart's
`additionalServices` (which would be named `rke2-traefik-<name>`). Its
ClusterIP is pinned to `mainbus_traefik_vpn_ip`
(`ansible/inventory/group_vars/all.yml`, Flux variable `traefik_vpn_ip`, `.44`
of the environment's service CIDR, 10.43.0.44 on the default range): the
address is written outside the cluster, in CoreDNS, in the nodes' `/etc/hosts`
and a libvirt environment's network DNS, and it is what VPN clients reach, so
a re-created Service must come back on it. It sits in the first 256 addresses
of the service CIDR (`network.service_cidr`,
https://docs.hardstaq.com/mainbus/environments.html#cluster-networks), which
kube-apiserver keeps for static assignment. `internalTrafficPolicy: Local`
sends each caller to the Traefik pod on its own node (Traefik is a DaemonSet):
a node's traffic to its own pods is always admitted by NetworkPolicy, which is
how the API servers reach authentik. While a node's Traefik restarts, callers
on that node wait for it.

**The NetworkPolicy** (`networkpolicy.yaml`) keeps `web`, `websecure`,
`metrics` and `traefik` open to every source, as without a policy (a
scrape by Alloy would come from the host network), and admits `vpn` only
from:

| Source | Why |
|---|---|
| namespace `mainbus-vpn` | wg-portal, which masquerades VPN clients, so the source is its pod |
| `mainbus-forgejo`, pods `forgejo` | Forgejo's sign-in through authentik: discovery (also in its init containers), token, userinfo |
| `mainbus-headlamp`, pods `headlamp` | Headlamp's sign-in through authentik: discovery and token |
| `mainbus-monitoring`, pods `grafana` | Grafana's sign-in through authentik: token and userinfo |
| `mainbus-vaultwarden`, pods `vaultwarden` | The password manager's sign-in, its only one (`SSO_ONLY`): discovery, token and userinfo, at every sign-in and refresh |
| `mainbus-ui`, pods `mainbus-ui` | The MainBus UI's sign-in through authentik |
| every namespace labelled `mainbus.hardstaq.com/layer=customer` (a rule of its own) | Customer applications signing in with authentik over OIDC as `auth.<domain>`; the customer boundary passes the port with its exception `vpn-entrypoint` ([customer-namespaces/README.md](../customer-namespaces/README.md), "Exceptions"). Every host on this entrypoint is then reachable from customer pods, each behind its own sign-in |
| the pod's own node (implicit) | the API servers, which fetch authentik's discovery and keys (ADR-0017) |

**Metrics.** Alloy scrapes every Traefik pod on its `metrics` entrypoint
(port 9100, `/metrics`) through the PodMonitor `kube-system/traefik` in
`monitoring/`. A PodMonitor, because the chart's Service does not expose
9100; the selector is the NetworkPolicy's, and `mainbus test` holds both. Its
own Flux Kustomization, `traefik-monitoring`, applies it after
`monitoring-metrics` has installed the CRD, so `traefik` never waits for the
monitoring stack (the `db-monitoring` pattern); it does not wait for
`traefik` either.
The chart's Prometheus defaults stay: `traefik_entrypoint_*` and
`traefik_service_*` (requests by `code`, `method` and `protocol`, durations,
open connections), no router labels, and `traefik_tls_certs_not_after` for
every certificate in the store. A Kubernetes Ingress backend is the
service `<namespace>-<service>-<port>@kubernetes`.

Alerts ([Alerts](https://docs.hardstaq.com/mainbus/alerts.html)):
`MainBusIngressDown` (no ready pod on any node, from kube-state-metrics, so it
fires without these metrics too) and `MainBusIngressErrorsHigh` (5xx ratio per
platform service, `mainbus-*` namespaces only, so customer traffic never pages
the operator). Not an alert: a customer certificate that names a platform
host, because Traefik keeps a renewed certificate's old serial exported until
the pod restarts (https://docs.hardstaq.com/mainbus/alerts.html#catalog). The
dashboard is in "Dashboards" below.

The support Jobs call authentik and Forgejo by their in-cluster Services
(`http://authentik-server`, `http://forgejo-http:3000`), not through Traefik.
A new component that calls a platform tool by its public name from inside
the cluster needs a line here.

**DNS.** Every platform hostname resolves to `traefik-vpn`'s address
everywhere a client can ask:

- **CoreDNS** (`coredns-helmchartconfig.yaml`): a server block for
  `<domain>` answers the platform hostnames from a `hosts` list and forwards
  every other name (`api.`, customers' applications) to the
  upstream resolver. Pods use it. A second block for
  `int.<domain>`, the customers' reserved subzone for VPN-only applications
  (ADR-0026; platform/customer-namespaces/README.md), answers
  every name under it with traefik-vpn's address and every other type empty,
  and forwards nothing. The nodes' `/etc/hosts` does not carry those names;
  on libvirt, see the network DNS bullet below.
- **The VPN resolver** (`platform/vpn-dns`, its own CoreDNS at `.53` of the
  service range): the same two zones for VPN clients, so their queries never
  load the cluster CoreDNS. Its Corefile repeats the hosts list; `mainbus test`
  holds both to the Ingress hosts.
- **The nodes** (`cluster_access`, `/etc/hosts`, a managed block): the API
  server runs on the host network and resolves through the node, whatever
  resolver the node has. Why `/etc/hosts` and not an internal issuer or
  CoreDNS on the nodes: [Cluster access](https://docs.hardstaq.com/mainbus/cluster-access.html#how-the-api-server-reaches-authentik),
  "How the API server reaches authentik".
- **A libvirt environment's network DNS** (`mainbus_dns_hosts`): the same answers
  for the workstation, plus every name under `int.<domain>` with
  traefik-vpn's address by its own `address=` rule (`network.xml.j2`), so
  the workstation's libvirt resolver and its VPN resolver agree.

The platform hostnames are written once, in `mainbus_hostnames` (group_vars;
[Naming](https://docs.hardstaq.com/mainbus/naming.html#hostnames),
"Hostnames"), and reach Flux as `${<key>_host}`. The Ingresses and the CoreDNS
block read those variables; the nodes and the libvirt network's DNS read
`mainbus_platform_hostnames`, derived from the same map. `mainbus test` fails
if any of them differs from the hosts of the platform Ingresses.

## Exposure (ADR-0026)

Every platform Ingress carries
`traefik.ingress.kubernetes.io/router.entrypoints: ${<component>_entrypoints}`,
where `<component>` is its directory under `platform/` (`-` becomes `_`).
The value comes from `exposure.<component>` in the environment's
`environment.yml`:

| `exposure.<component>` | Flux variable `<component>_entrypoints` | Reachable |
|---|---|---|
| `vpn` (the default) | `vpn` | Only through the VPN |
| `public` | `websecure,vpn` | From the internet, and through the VPN |

> **WARNING:** `public` puts the tool on the internet and its exposure under
> the operator's support. authentik (`exposure.authentik`) must stay `vpn`,
> always; `mainbus test` and the `flux` role refuse anything else.

An Ingress without the annotation (a customer's application) gets the
default entrypoints, `websecure` and `vpn`: public, and reachable through
the VPN as well. `mainbus test` fails a platform Ingress (a plain manifest or an
enabled `ingress` section of a HelmRelease) without the annotation from its
own variable, an `environment.yml` without a key for every such component,
and any IngressRoute under `platform/`.

Changing an exposure value, or adding a component, changes the ConfigMap
`mainbus-environment`: run `mainbus up` (or `40-flux.yml`) so the new variable
exists before Flux applies manifests that use it; until then those
Kustomizations fail on the missing variable.

## LoadBalancer addresses

kube-vip, the same static pod that holds the control-plane VIP, announces
Services of type LoadBalancer by ARP. It does not allocate: a Service gets an
address only by naming it in `kube-vip.io/loadbalancerIPs`. No cloud provider
or IPAM controller is deployed, to keep the service count down. The pool and
each address are the environment's, in its `environment.yml` under
`loadbalancer` (https://docs.hardstaq.com/mainbus/environments.html); each address reaches Flux as
`<name>_ip`. The local addresses are in
[The local environment](https://docs.hardstaq.com/mainbus/local-environment.html).

| `loadbalancer.addresses` | Flux variable | Service |
|---|---|---|
| `ingress` | `ingress_ip` | Traefik's public entrypoints (`*.<domain>` in public DNS) |
| `vpn` | `vpn_ip` | WireGuard, UDP 51820 (`wg-portal-wireguard` in `mainbus-vpn`, [wg-portal](../wg-portal/README.md)) |

A name under the wildcard resolves to Traefik's public address; the platform
hostnames are answered ahead of it with `traefik-vpn`'s (above). A Service with its own
address that clients reach by name (rather than through an Ingress) also
needs an entry in `mainbus_dns_hosts`, which the network's DNS answers ahead
of the wildcard.

A component that needs its own LoadBalancer Service adds a name to
`loadbalancer.addresses` in every environment's file, uses `${<name>_ip}` in
its annotation, and adds a row to this table. `mainbus test` checks that each
address is in the pool and used once.

## On Hetzner Cloud

No kube-vip and no LoadBalancer Service on hcloud (ADR-0038, "Addresses"):
the Hetzner Load Balancer sends tcp 80 and 443 with PROXY protocol to
Traefik's host ports over the private network. `layouts/hcloud/traefik.yaml`
selects the Kustomize Component [hcloud/](hcloud/) (`components:
[hcloud]`), which kustomize-controller appends to this directory's
`kustomization.yaml`; the files here hold the libvirt values. On AWS
`layouts/aws/traefik.yaml` selects [aws/](aws/), which includes the hcloud
Component unchanged ([layouts/README.md](../../layouts/README.md)). The
Component:

- replaces the HelmChartConfig's `valuesContent` whole (it is one string)
  with the hcloud values: the chart's Service a ClusterIP, no kube-vip
  annotation and no `allocateLoadBalancerNodePorts` (refused on a Service
  that is not a LoadBalancer);
- has `web` and `websecure` trust PROXY protocol and `X-Forwarded-*` only
  from `${ingress_trusted_ips}`, the Load Balancer's private /32
  (`hcloud.network.loadbalancer_ip`; a Flux variable on hcloud only), never
  the node subnet, which customer pods can masquerade as. Any other source
  (VPN clients through `traefik-vpn`, pods) is served with its own address:
  Traefik ignores a PROXY header from an untrusted address.

No TCP entrypoint for Git over SSH: Git goes over HTTPS only (ADR-0038).

`mainbus test` checks that the hcloud values equal the libvirt ones but for
the `service` block and the trusted IPs, that they add no host port, and
that nothing an hcloud environment applies is a
LoadBalancer Service or carries the kube-vip annotation. The hcloud cluster's
`traefik.yaml` waits for the DaemonSet, not for a Service's address.

| Address on hcloud | Flux variable | Reaches |
|---|---|---|
| The Load Balancer's IPv4 (`provider.yml`) | `ingress_ip` | 80 and 443 to `web` and `websecure`, by host port on each node |
| The Load Balancer's private address | `ingress_trusted_ips` (as a /32) | The only proxy Traefik trusts |
| The VPN Floating IP (`provider.yml`) | `vpn_ip` | UDP 51821 to wg-portal ([wg-portal/README.md](../wg-portal/README.md), "Endpoint on other providers") |

## Dashboards

[traefik.json](../monitoring-metrics/dashboards/traefik.json), [coredns.json](../monitoring-metrics/dashboards/coredns.json) in Grafana's folder MainBus. **Traefik**: both entry points, websecure (the public address) and vpn (traefik-vpn), and web (the redirects): requests, 4xx and 5xx, p95 latency and open connections per entry point, the ten services with the most 5xx, the last configuration reload and the certificate that expires first (the PodMonitor `kube-system/traefik`, `traefik_entrypoint_*`, `traefik_service_*`, `traefik_open_connections`, `traefik_config_last_reload_success`, `traefik_tls_certs_not_after`). Per service, not per route: router metrics are off. **CoreDNS** (RKE2's, configured here by `coredns-helmchartconfig.yaml`): the zone it answers for VPN clients and pods (the environment's domain) against everything forwarded, response codes, p95 latency per zone, cache and upstream failures, panics and reload failures (the chart's coreDns ServiceMonitor, `coredns_*`). Traefik writes no access log, so its logs panel holds only its own messages.

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
