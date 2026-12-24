#!/usr/bin/env python3
"""Writes the dashboard "authentik under load", platform/monitoring-metrics/dashboards/authentik-load.json.

    uv run python scripts/dashboard-authentik-load.py

Our own, not vendored: no upstream dashboard combines authentik's Django
metrics with its Pooler, its pods and the platform database
(platform/monitoring-metrics/README.md, "Dashboards"; what each panel answers:
platform/authentik/README.md, "Under load: what to read"). Written from
this file, so a panel is reviewed as a query, not as JSON; mainbus test
(tests/render/validate.py) fails when the committed JSON differs from what
build() returns, so run this after changing it or the Pooler, and commit both.

The two numbers no metric carries are read from the repository: the
Pooler's max_db_connections from platform/db/pooler-authentik.yaml, and the
scrape timeout of authentik's ServiceMonitors from
platform/authentik/monitoring/servicemonitors.yaml. Everything else comes from
Prometheus: authentik's server (django-prometheus and authentik's own
metrics, ServiceMonitor authentik-server), the Pooler's exporter (PodMonitor
platform-pooler-authentik), the platform database's exporter, the kubelet
(cAdvisor and probes), kube-state-metrics and the scrape itself
(scrape_duration_seconds).
"""

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "platform/monitoring-metrics/dashboards/authentik-load.json"
POOLER = ROOT / "platform/db/pooler-authentik.yaml"
MONITORS = ROOT / "platform/authentik/monitoring/servicemonitors.yaml"
DS = {"type": "prometheus", "uid": "prometheus"}
RI = "$__rate_interval"

# authentik's server container; the worker answers no HTTP.
S = 'namespace="mainbus-authentik", container="server"'
# The Pooler's pods, the authentik database (not the pgbouncer admin
# database nor CloudNativePG's auth_query pool).
POOL = 'namespace="mainbus-db", pod=~"platform-pooler-authentik-.+", database="authentik"'
PG = 'namespace="mainbus-db", container="postgres", pod=~"platform-[0-9]+"'

# The views a sign-in walks through, and the liveness probe's: the flow
# executor (identification and password stages), OAuth2 authorize, token and
# userinfo (every tool's sign-in), health.
VIEWS = [
    "authentik_api:flow-executor",
    "authentik_providers_oauth2:authorize",
    "authentik_providers_oauth2:token",
    "authentik_providers_oauth2:userinfo",
    "health-live",
    "health-ready",
]


def max_db_connections():
    pooler = next(d for d in yaml.safe_load_all(POOLER.read_text()) if d and d.get("kind") == "Pooler")
    return int(pooler["spec"]["pgbouncer"]["parameters"]["max_db_connections"])


def scrape_timeout():
    """The scrapeTimeout of authentik's ServiceMonitors in seconds, one for both (mainbus test holds them equal)."""
    timeouts = {e["scrapeTimeout"] for d in yaml.safe_load_all(MONITORS.read_text())
                if d and d.get("kind") == "ServiceMonitor" for e in d["spec"]["endpoints"]}
    (timeout,) = timeouts
    return int(timeout.removesuffix("s"))


def target(ref, expr, legend, instant=False):
    t = {"refId": ref, "datasource": dict(DS), "expr": expr, "legendFormat": legend}
    if instant:
        t.update(instant=True, range=False)
    return t


def timeseries(pid, title, desc, pos, targets, unit, min0=True, overrides=None, no_value=None):
    defaults = {"unit": unit, "custom": {"lineWidth": 1, "fillOpacity": 0, "showPoints": "never",
                                         "spanNulls": False}}
    if min0:
        defaults["min"] = 0
    if no_value:
        defaults["noValue"] = no_value
    return {
        "id": pid, "type": "timeseries", "title": title, "description": desc,
        "datasource": dict(DS), "gridPos": pos,
        "targets": [target(chr(65 + i), e, lg) for i, (e, lg) in enumerate(targets)],
        "fieldConfig": {"defaults": defaults, "overrides": overrides or []},
        "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                    "tooltip": {"mode": "multi", "sort": "desc"}},
    }


def stat(pid, title, desc, x, expr, steps, unit="none", decimals=0, no_value="No data"):
    return {
        "id": pid, "type": "stat", "title": title, "description": desc,
        "datasource": dict(DS), "gridPos": {"h": 4, "w": 4, "x": x, "y": 0},
        "targets": [target("A", expr, "", instant=True)],
        "fieldConfig": {"defaults": {
            "color": {"mode": "thresholds"},
            "thresholds": {"mode": "absolute", "steps": [{"color": c, "value": v} for c, v in steps]},
            "unit": unit, "decimals": decimals, "noValue": no_value,
        }, "overrides": []},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "textMode": "value", "colorMode": "background", "graphMode": "none",
                    "justifyMode": "center", "orientation": "auto"},
    }


def dashed(name_regex):
    """Draws the series whose name matches as a dashed reference line."""
    return {"matcher": {"id": "byRegexp", "options": name_regex},
            "properties": [{"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 10]}},
                           {"id": "color", "value": {"mode": "fixed", "fixedColor": "red"}}]}


def quantile(q, metric, by, sel):
    return f"histogram_quantile({q}, sum by (le, {by}) (rate({metric}{{{sel}}}[{RI}])))"


def pos(col, row):
    return {"h": 7, "w": 6, "x": 6 * col, "y": 4 + 7 * row}


def panels(maxdb, timeout):
    green, orange, red = "green", "orange", "red"
    top = [
        stat(1, "Server pods ready",
             "authentik-server containers ready now (kube-state-metrics). Red at none, orange below 2.",
             0, f"sum(kube_pod_container_status_ready{{{S}}}) or vector(0)",
             [(red, None), (orange, 1), (green, 2)]),
        stat(2, "Server restarts in range",
             "Container restarts of authentik-server over the time range (kube-state-metrics).",
             4, f"sum(increase(kube_pod_container_status_restarts_total{{{S}}}[$__range])) or vector(0)",
             [(green, None), (red, 1)]),
        stat(3, "Liveness failures in range",
             "Failed liveness probes of authentik-server over the time range (kubelet, prober_probe_total). "
             "Six in a row (10 s each) restart the container (README.md, \"Liveness\").",
             8, f'sum(increase(prober_probe_total{{{S}, probe_type="Liveness", result="failed"}}[$__range])) '
                "or vector(0)",
             [(green, None), (orange, 1), (red, 3)]),
        stat(4, "Readiness failures in range",
             "Failed readiness probes of authentik-server over the time range. Six in a row (10 s each) take "
             "the pod out of the Service.",
             12, f'sum(increase(prober_probe_total{{{S}, probe_type="Readiness", result="failed"}}[$__range])) '
                 "or vector(0)",
             [(green, None), (orange, 1)]),
        stat(5, "Pooler clients waiting (peak)",
             "The highest cl_waiting of the authentik pool on either PgBouncer pod over the time range: "
             "requests that had a query ready and no server connection.",
             16, f"max(max_over_time(cnpg_pgbouncer_pools_cl_waiting{{{POOL}}}[$__range]))",
             [(green, None), (orange, 1), (red, 20)], no_value="No data: Pooler not scraped"),
        stat(6, "Pooler max wait (peak)",
             "The longest any client waited for a server connection, at its peak over the time range "
             "(maxwait). query_wait_timeout fails a query at 30 s.",
             20, f"max(max_over_time(cnpg_pgbouncer_pools_maxwait{{{POOL}}}[$__range]))",
             [(green, None), (orange, 1), (red, 10)], unit="s", decimals=1,
             no_value="No data: Pooler not scraped"),
    ]
    view = 'view=~"$view"'
    grid = [
        # Row 0: what the clients see.
        timeseries(11, "Requests by view",
                   "Requests per second per server pod and Django view (django-prometheus). "
                   "The Views variable picks the views.",
                   pos(0, 0), [(f"sum by (pod, view) (rate(django_http_requests_latency_seconds_by_view_method_count"
                                f"{{{S}, {view}}}[{RI}]))", "{{view}} {{pod}}")], "reqps"),
        timeseries(12, "Latency p95 by view",
                   "95th percentile time in the Django view, per pod (django-prometheus; buckets up to 75 s). "
                   "Excludes the wait before Django picks the request up: compare with the Rust front.",
                   pos(1, 0), [(quantile(0.95, "django_http_requests_latency_seconds_by_view_method_bucket",
                                         "pod, view", f"{S}, {view}"), "{{view}} {{pod}}")], "s"),
        timeseries(13, "Latency p50 / p95 / p99: $latency_view",
                   "Percentiles of one view, per pod. The Latency view variable picks it; the flow executor "
                   "carries the identification and password stages.",
                   pos(2, 0), [(quantile(q, "django_http_requests_latency_seconds_by_view_method_bucket", "pod",
                                         f'{S}, view="$latency_view"'), f"p{int(q * 100)} {{{{pod}}}}")
                               for q in (0.5, 0.95, 0.99)], "s"),
        timeseries(14, "Responses by status",
                   "Django responses per second per pod and HTTP status. 5xx from Traefik (502, 503 while no "
                   "pod is ready) never reach Django and are not here: see the Traefik metrics.",
                   pos(3, 0), [(f"sum by (pod, status) (rate(django_http_responses_total_by_status_view_method_total"
                                f"{{{S}}}[{RI}]))", "{{status}} {{pod}}")], "reqps"),
        # Row 1: inside the server.
        timeseries(21, "Requests in Django vs web workers",
                   "Mean requests inside Django per pod (Little's law: the rate of the total request time, "
                   "django_http_requests_latency_including_middlewares_seconds_sum), against the pod's web "
                   "worker processes (authentik_admin_workers). Each process takes many requests on threads but "
                   "runs Python on one core at a time: requests far above the workers queue for CPU.",
                   pos(0, 1), [(f"sum by (pod) (rate(django_http_requests_latency_including_middlewares_seconds_sum"
                                f"{{{S}}}[{RI}]))", "in Django {{pod}}"),
                               (f"max by (pod) (authentik_admin_workers{{{S}}})", "web workers {{pod}}")],
                   "short", overrides=[dashed("web workers.*")]),
        timeseries(22, "Rust front: time to Django's answer",
                   "authentik's Rust front (authentik_main_request_duration_seconds, a summary, dest core): "
                   "from the front to the Django answer, the queue in front of the workers included. Far above "
                   "the Django view's own time: requests wait for a worker.",
                   pos(1, 1), [(f'max by (pod) (authentik_main_request_duration_seconds{{{S}, dest="core", '
                                f'quantile="{q}"}})', f"p{int(float(q) * 100)} {{{{pod}}}}")
                               for q in ("0.5", "0.99")], "s"),
        timeseries(23, "Flow stage time p95",
                   "95th percentile time per flow stage and pod (authentik_flows_execution_stage_time, GET and "
                   "POST). Password hashing is in the Password stage. Its buckets end at 10 s: a p95 of 10 "
                   "means 10 s or more.",
                   pos(2, 1), [("histogram_quantile(0.95, sum by (le, pod, stage) (label_replace(rate("
                                f"authentik_flows_execution_stage_time_bucket{{{S}}}[{RI}]), \"stage\", \"$1\", "
                                "\"stage_type\", \".*[.]([A-Za-z]+)StageView\")))", "{{stage}} {{pod}}")], "s"),
        timeseries(24, "Flow planning and policy time p95",
                   "95th percentile time to plan a flow (authentik_flows_plan_time) and of the policy engine "
                   "per evaluation (authentik_policies_engine_time_total_seconds), per pod. Buckets end at 10 s.",
                   pos(3, 1), [(quantile(0.95, "authentik_flows_plan_time_bucket", "pod", S), "plan {{pod}}"),
                               (quantile(0.95, "authentik_policies_engine_time_total_seconds_bucket", "pod", S),
                                "policies {{pod}}")], "s"),
        # Row 2: Django's database side and the database's CPU.
        timeseries(31, "DB query p95 (Django)",
                   "95th percentile query time as Django sees it, per pod and alias (django_db_query_duration_"
                   "seconds): default is through the Pooler, so it includes the wait for a server connection; "
                   "direct goes to platform-rw.",
                   pos(0, 2), [(quantile(0.95, "django_db_query_duration_seconds_bucket", "pod, alias", S),
                                "{{alias}} {{pod}}")], "s"),
        timeseries(32, "DB executes",
                   "Queries per second per pod and alias (django_db_execute_total; executemany, counted "
                   "apart, is rare in authentik).",
                   pos(1, 2), [(f"sum by (pod, alias) (rate(django_db_execute_total{{{S}}}[{RI}]))",
                                "{{alias}} {{pod}}")], "ops"),
        timeseries(33, "New DB connections and DB errors",
                   "Connections Django opens per second, per server pod and alias (conn_max_age 0: one per "
                   "request on default), and database errors per second by type, server and worker "
                   "(django_db_errors_total, a series only once an error happened).",
                   pos(2, 2), [(f"sum by (pod, alias) (rate(django_db_new_connections_total{{{S}}}[{RI}]))",
                                "new {{alias}} {{pod}}"),
                               (f'sum by (pod, type) (rate(django_db_errors_total{{namespace="mainbus-authentik"}}'
                                f"[{RI}]))", "error {{type}} {{pod}}")], "ops"),
        timeseries(34, "Platform database CPU",
                   "CPU of each platform database instance (cAdvisor), against its request. The primary is "
                   "the one authentik writes to (the Database (CloudNativePG) dashboard, or "
                   "cnpg_pg_replication_in_recovery 0).",
                   pos(3, 2), [(f"sum by (pod) (rate(container_cpu_usage_seconds_total{{{PG}}}[{RI}]))", "{{pod}}"),
                               (f'max(kube_pod_container_resource_requests{{{PG}, resource="cpu"}})', "request")],
                   "cores", overrides=[dashed("request")]),
        # Row 3: the Pooler and the database's backends.
        timeseries(41, "Pooler clients waiting",
                   "authentik pool per PgBouncer pod: clients with a query and no server connection "
                   "(cl_waiting), clients linked to one (cl_active), and the mean waiting over the interval "
                   "from the wait time counter (total_wait_time rate, survives a scrape that missed a peak).",
                   pos(0, 3), [(f'max by (pod) (cnpg_pgbouncer_pools_cl_waiting{{{POOL}, user="authentik"}})',
                                "waiting {{pod}}"),
                               (f'max by (pod) (cnpg_pgbouncer_pools_cl_active{{{POOL}, user="authentik"}})',
                                "active {{pod}}"),
                               (f"sum by (pod) (rate(cnpg_pgbouncer_stats_total_wait_time{{{POOL}}}[{RI}])) / 1e6",
                                "mean waiting {{pod}}")],
                   "short", no_value="No data: Pooler not scraped"),
        timeseries(42, "Pooler wait time",
                   "maxwait: how long the oldest waiting client has waited, per pod (query_wait_timeout fails "
                   "it at 30 s). Mean wait per transaction: total_wait_time over total_xact_count.",
                   pos(1, 3), [(f'max by (pod) (cnpg_pgbouncer_pools_maxwait{{{POOL}, user="authentik"}} + '
                                f'cnpg_pgbouncer_pools_maxwait_us{{{POOL}, user="authentik"}} / 1e6)',
                                "max wait {{pod}}"),
                               (f"sum by (pod) (rate(cnpg_pgbouncer_stats_total_wait_time{{{POOL}}}[{RI}])) / "
                                f"sum by (pod) (rate(cnpg_pgbouncer_stats_total_xact_count{{{POOL}}}[{RI}])) / 1e6",
                                "mean per transaction {{pod}}")],
                   "s", no_value="No data: Pooler not scraped"),
        timeseries(43, "Pooler server connections",
                   f"Server connections of the authentik pool per PgBouncer pod: linked to a client "
                   f"(sv_active), free for the next transaction (sv_idle) and open in all (active, idle, used, "
                   f"tested, login), against max_db_connections {maxdb} per pod (platform/db/pooler-authentik."
                   f"yaml; no metric carries it). Active at the line, idle at 0 and clients waiting: the pool "
                   f"is full. In transaction mode a backend idle in transaction is active here: with the "
                   f"server's CPU at its ceiling, that is a symptom of the CPU, not of the pool.",
                   pos(2, 3), [(f'max by (pod) (cnpg_pgbouncer_pools_sv_active{{{POOL}, user="authentik"}})',
                                "active {{pod}}"),
                               (f'max by (pod) (cnpg_pgbouncer_pools_sv_idle{{{POOL}, user="authentik"}})',
                                "idle {{pod}}"),
                               (f'sum by (pod) ({{__name__=~"cnpg_pgbouncer_pools_sv_(active|idle|used|tested|login)",'
                                f' {POOL}, user="authentik"}})', "open {{pod}}"),
                               (f"vector({maxdb})", "max_db_connections")],
                   "short", overrides=[dashed("max_db_connections")], no_value="No data: Pooler not scraped"),
        timeseries(44, "Database backends: authentik",
                   "Backends of the role authentik per instance and state (cnpg_backends_total; the Pooler's "
                   "and the direct ones), and every role's backends on the instance against max_connections.",
                   pos(3, 3), [('sum by (pod, state) (cnpg_backends_total{namespace="mainbus-db", '
                                'usename="authentik"})', "{{state}} {{pod}}"),
                               ('sum by (pod) (cnpg_backends_total{namespace="mainbus-db"})', "all roles {{pod}}"),
                               ('max(cnpg_pg_settings_setting{namespace="mainbus-db", name="max_connections"})',
                                "max_connections")],
                   "short", overrides=[dashed("max_connections")]),
        # Row 4: the server pods themselves.
        timeseries(51, "Server CPU vs request",
                   "CPU per authentik-server pod (cAdvisor), its request (kube-state-metrics), and one core "
                   "per web worker process, the most the Python side can use (no CPU limit is set).",
                   pos(0, 4), [(f"sum by (pod) (rate(container_cpu_usage_seconds_total{{{S}}}[{RI}]))", "{{pod}}"),
                               (f'max(kube_pod_container_resource_requests{{{S}, resource="cpu"}})', "request"),
                               (f"max(authentik_admin_workers{{{S}}})", "web workers (cores)")],
                   "cores", overrides=[dashed("request|web workers.*")]),
        timeseries(52, "Throttling and node CPU busy",
                   "CFS throttling of authentik-server (share of periods throttled): no series while no CPU "
                   "limit is set, as now. Node CPU busy for the node each server pod runs on: a saturated node "
                   "starves the pod without any throttling.",
                   pos(1, 4), [(f"sum by (pod) (rate(container_cpu_cfs_throttled_periods_total{{{S}}}[{RI}])) / "
                                f"sum by (pod) (rate(container_cpu_cfs_periods_total{{{S}}}[{RI}]))",
                                "throttled {{pod}}"),
                               (f'(1 - avg by (instance) (rate(node_cpu_seconds_total{{job="node-exporter", '
                                f'mode="idle"}}[{RI}]))) * on (instance) group_left (pod) label_replace(max by '
                                f'(node, pod) (kube_pod_info{{namespace="mainbus-authentik", '
                                f'pod=~"authentik-server-.+"}}), "instance", "$1", "node", "(.+)")',
                                "node busy {{instance}} ({{pod}})")],
                   "percentunit"),
        timeseries(53, "Server memory",
                   "Working set per authentik-server pod (cAdvisor), against its request and limit. The "
                   "limit is what an OOM kill would hit.",
                   pos(2, 4), [(f"max by (pod) (container_memory_working_set_bytes{{{S}}})", "{{pod}}"),
                               (f'max(kube_pod_container_resource_requests{{{S}, resource="memory"}})', "request"),
                               (f'max(kube_pod_container_resource_limits{{{S}, resource="memory"}})', "limit")],
                   "bytes", overrides=[dashed("request|limit")]),
        timeseries(54, "Restarts and probe failures",
                   "Per authentik-server pod: container restarts and failed probes by type, per interval "
                   "(kube-state-metrics, kubelet prober_probe_total). Liveness failures before a restart: "
                   "the kubelet killed a pod that was busy, not crashed.",
                   pos(3, 4), [(f"sum by (pod) (increase(kube_pod_container_status_restarts_total{{{S}}}[{RI}]))",
                                "restarts {{pod}}"),
                               (f'sum by (pod, probe_type) (increase(prober_probe_total{{{S}, result="failed"}}'
                                f"[{RI}]))", "{{probe_type}} failed {{pod}}")],
                   "short"),
        # Row 5: whether the panels above can be trusted.
        timeseries(61, "Scrape duration: authentik",
                   f"How long each scrape of authentik's metrics took, per pod (scrape_duration_seconds, server "
                   f"and worker), against the ServiceMonitors' scrapeTimeout {timeout} s "
                   f"(platform/authentik/monitoring/servicemonitors.yaml; no metric carries it). At the line: "
                   f"the scrape timed out and every authentik and Django panel above has a gap there. The "
                   f"kubelet, kube-state-metrics, Pooler and database panels come from other targets.",
                   pos(0, 5), [('max by (container, pod) (scrape_duration_seconds{namespace="mainbus-authentik"})',
                                "{{container}} {{pod}}"),
                               (f"vector({timeout})", "scrapeTimeout")],
                   "s", overrides=[dashed("scrapeTimeout")]),
    ]
    return top + grid


def custom_var(name, label, values, multi):
    current = values if multi else values[0]
    return {"name": name, "label": label, "type": "custom", "multi": multi, "includeAll": False,
            "query": ",".join(values),
            "current": {"text": current, "value": current},
            "options": [{"text": v, "value": v, "selected": v in (values if multi else values[:1])}
                        for v in values]}


def build():
    return {
        "title": "authentik under load",
        "uid": "mainbus-authentik-load",
        "description": "What breaks inside authentik under sign-in load, per pod: Django requests and latency, "
                       "flow stages and policies, Django's database calls, the Pooler (PgBouncer), the platform "
                       "database, CPU, memory, probes, restarts and the scrapes (platform/authentik/README.md, \"Under load: "
                       "what to read\"). Written for MainBus (scripts/dashboard-authentik-load.py), no "
                       "community source.",
        "tags": ["mainbus", "authentik"],
        "editable": False,
        "schemaVersion": 41,
        "graphTooltip": 1,
        "time": {"from": "now-1h", "to": "now"},
        "refresh": "30s",
        "timezone": "utc",
        "templating": {"list": [
            custom_var("view", "Views", VIEWS, True),
            custom_var("latency_view", "Latency view", VIEWS, False),
        ]},
        "annotations": {"list": [{"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                                  "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
                                  "name": "Annotations & Alerts", "type": "dashboard"}]},
        "links": [{"type": "dashboards", "tags": ["mainbus"], "asDropdown": True, "title": "MainBus",
                   "includeVars": False, "keepTime": True, "icon": "external link", "targetBlank": False}],
        "panels": panels(max_db_connections(), scrape_timeout()),
    }


def render():
    return json.dumps(build(), indent=1, ensure_ascii=False) + "\n"


def main():
    OUT.write_text(render())
    print(f"{OUT.relative_to(ROOT)}: {OUT.stat().st_size} bytes")


if __name__ == "__main__":
    main()
