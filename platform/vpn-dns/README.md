# vpn-dns: the VPN clients' resolver

The DNS server wg-portal hands its peers (ADR-0026). A CoreDNS Deployment of
its own, so that VPN clients never load the cluster CoreDNS every pod depends
on, and so that its configuration is MainBus's file, not a value riding on
RKE2's chart.

| | |
|---|---|
| Image | RKE2's own CoreDNS, `rancher/hardened-coredns` (releases/v0.2.0.yaml, `networking.vpn_dns`, by digest; `mainbus test` holds its tag to `networking.coredns`): no new image |
| Deployed as | plain manifests here: Namespace, Deployment, PDB, Service, NetworkPolicy, ConfigMap from `Corefile`; the ServiceMonitor in `monitoring/` |
| Namespace | `mainbus-vpn-dns`, Pod Security `restricted` enforced. Not `mainbus-vpn`: Pod Security is per namespace, and wg-portal needs `NET_ADMIN`, root and an unsafe sysctl |
| Address | `${vpn_dns_ip}`: offset 53 of the service range (`mainbus_service_ip_offsets.vpn_dns` in group_vars; 10.43.0.53 on the default range), inside the AllowedIPs every peer routes |
| Pods | 2, one per node (topology spread), PDB `minAvailable: 1`; non-root (65532), read-only root, all capabilities dropped; listens on 1053, the Service maps 53 to it |
| Who may ask | wg-portal's pod only (NetworkPolicy): every VPN client's query arrives masqueraded to its address (platform/wg-portal, "Firewall") |
| Flux Kustomizations | `vpn-dns` (no dependency), `vpn-dns-monitoring` (after `vpn-dns` and `monitoring-metrics`) |

## What it answers

The Corefile (`Corefile`, substituted by Flux):

| Zone | Answer |
|---|---|
| `<domain>` | the platform hostnames (`mainbus_hostnames`, one `${<key>_host}` each) with traefik-vpn's address; any other name under the domain (`api.`, a customer's public application) from the upstream resolvers |
| `int.<domain>` | every name, at any depth: A traefik-vpn's address, every other type NOERROR and empty; nothing forwarded (ADR-0026, "VPN-only customer names") |
| everything else | the upstream resolvers |

The upstream resolvers are the node's (`dnsPolicy: Default`, the node's
`/etc/resolv.conf`), the same ones the cluster CoreDNS forwards to; the
cluster CoreDNS itself is never asked. `max_concurrent 1000` bounds what a
noisy client costs upstream: past it CoreDNS answers REFUSED.

**Why it forwards.** A WireGuard file cannot say "only `<domain>`" (ADR-0026,
Corrections). The official WireGuard apps for macOS and iOS send every query
to the tunnel's DNS server (`matchDomains = [""]` in wireguard-apple's
PacketTunnelSettingsGenerator.swift), and Android uses a VPN's DNS servers for
every query (its documented behaviour). A resolver that answered only
`<domain>` and refused the rest would leave those clients with no name
resolution at all while the tunnel is up. Only the operator's Linux
workstation sends just `<domain>` (`mainbus vpn-import`, routing domain
`~<domain>`).

The cluster CoreDNS (`platform/traefik/coredns-helmchartconfig.yaml`) keeps
its own `<domain>` and `int.<domain>` blocks: pods need them (authentik's
in-cluster clients, the MainBus UI and customer applications call
`auth.<domain>` through traefik-vpn; ADR-0026, "Customer pods on the `vpn`
entrypoint"). Both lists come from the same `${<key>_host}` variables, and
`mainbus test` fails when either differs from the platform Ingress hosts.

## Existing peers

wg-portal copies the interface's defaults into a peer when it creates it,
and a client's file is what it was given then. So the change of address
reaches:

- **New peers**: from the `mainbus up` at which the resolver serves. The
  role `vpn_operator_peer` puts the interface's `PeerDefDns` to
  `${vpn_dns_ip}` only once Flux has applied `vpn-dns` and `wg-portal` (its
  egress rule to the resolver) at the source's current revision, both
  Ready, and the Deployment is available; until then an existing interface
  keeps its DNS and a new one gets the cluster CoreDNS. Handing out an
  address nothing answers on would leave a phone with no name at all.
- **Existing peers**: not by themselves, and nothing breaks: a file that
  names the cluster CoreDNS (`.10`) gets the same names from it,
  and wg-portal's firewall and NetworkPolicy let the peer reach it. Such a
  peer loads the cluster DNS until it is moved.

To move them, when convenient: in wg-portal as an admin, the interface
`wg0`, button "Apply Peer Defaults" (wg-portal v2.3.1's own action,
`ApplyPeerDefaults`: it rewrites every overridable field of every peer of
the interface from its defaults, which `mainbus up` keeps to the role's
values; wg-portal creates peers with those fields overridable), then each
person downloads or is mailed their configuration again. For the operator's own peer, delete
`environments/<env>/.secrets/wg-<env>.conf` after that, run `mainbus up` (or
playbook `46-vpn-operator.yml`) and `mainbus vpn-import` again.

For those peers wg-portal's firewall (platform/wg-portal,
`deployment.yaml`) opens DNS to the whole service range, not to
`${vpn_dns_ip}` alone, and its NetworkPolicy lets VPN clients reach the
cluster CoreDNS. Narrow neither while a peer names `.10`: it would lose all
name resolution.

## Metrics

CoreDNS's `prometheus` plugin on port 9153 (`coredns_dns_requests_total`,
`coredns_dns_responses_total` by rcode, `coredns_forward_*` and the rest, by
server and zone), scraped by Alloy through the ServiceMonitor
`mainbus-vpn-dns/vpn-dns`. The NetworkPolicy opens 9153 to every source:
Alloy scrapes from the nodes' host network. `MainBusVPNDNSDown` (critical,
https://docs.hardstaq.com/mainbus/alerts.html) fires after 5 minutes without a ready pod;
`MainBusVPNDNSUpstreamFailing` (warning) when more than a fifth of its
answers are SERVFAIL for 10 minutes, the pods being ready while the nodes'
resolvers fail.

## Footprint

Requests 20m CPU and 32 MiB per pod, memory limit 96 MiB, no CPU limit; two
pods. As a reference, a cluster CoreDNS that serves every pod and every VPN
client peaked at about 30m CPU and 34 MiB per pod in our measurements, at 360
queries a second in all. No RBAC, no service account token, no volume but the
Corefile. The requests and limit are the code defaults, overridable as
`sizing.vpn-dns.coredns` ([platform/sizing.md](../sizing.md)).

## Dashboard

[vpn-dns.json](../monitoring-metrics/dashboards/vpn-dns.json) in Grafana's folder MainBus: queries by zone, response codes, latency, cache and upstreams from the ServiceMonitor `vpn-dns`, the same panels as the cluster CoreDNS's [coredns.json](../monitoring-metrics/dashboards/coredns.json).

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
