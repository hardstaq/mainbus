# Flux

Flux itself is installed by `ansible/roles/flux` (the Flux Operator and its FluxInstance); this directory holds only `monitoring/`: the ServiceMonitor of the Flux Operator and the NetworkPolicy that lets Alloy reach its port 8080 from the nodes' host network, applied by `flux-monitoring` (https://docs.hardstaq.com/mainbus/alerts.html, MainBusFluxNotReady and MainBusFluxSuspended).

## Dashboard

[flux.json](../monitoring-metrics/dashboards/flux.json) in Grafana's folder MainBus. Every Kustomization's, HelmRelease's and source's state from the Flux Operator (`flux_resource_info`): how many are not Ready or suspended, a list of them with their reason, objects per kind and state, and the operator's own reconciles and errors (`controller_runtime_*`). The Flux controllers themselves are not scraped; their state comes through `flux_resource_info`, their resources from cAdvisor and their lines from Loki.

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
