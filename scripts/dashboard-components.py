#!/usr/bin/env python3
"""Writes the component dashboards, platform/monitoring-metrics/dashboards/<stem>.json.

    uv run python scripts/dashboard-components.py

One dashboard per platform component (platform/monitoring-metrics/README.md,
"Dashboards"; platform/monitoring-coverage.yaml names each component's). Our own,
not vendored, written from this file so a panel is reviewed as a query, not
as JSON; mainbus test (tests/render/validate.py) fails when a committed JSON
differs from what render() returns, so run this after changing it and commit
both.

Every dashboard has the same skeleton, then what is the component's own:

- **Health**: pods running and not ready, restarts and OOM kills in the
  time range (kube-state-metrics, cAdvisor), the scrape targets down when
  the component is scraped, then the component's own panels from its
  metrics.
- **Through Traefik** (components behind an Ingress): requests, 5xx and
  latency of its Traefik service (traefik_service_*), which is how a
  component without metrics of its own still shows errors and latency.
- **Resources**: per container, the busiest pod's CPU and memory against
  the container's request and limit, CPU throttling, restarts and OOM kills
  over time, and the component's volumes.
- **Logs** (Loki): error lines per minute and the error lines first; every
  line in a collapsed row, queried only when opened.

Cheap to open: one hour by default, rate windows of $__rate_interval (the
chart's 5 m recording rules for CPU and memory), series grouped by container
or by what the component names (an entry point, a zone), never by pod by
default, and lists (tables) only of what is wrong. Only metrics seen on a
running installation are used; where a component has none of its own, the
dashboard says so in its description.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "platform/monitoring-metrics/dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}
RI = "$__rate_interval"
# What counts as an error line, unless a component says otherwise: the level
# words the platform's components write, case-insensitive.
ERRORS = "(?i)(error|fatal|panic|fail)"
GREEN, ORANGE, RED = "green", "orange", "red"


@dataclass
class Comp:
    stem: str
    title: str
    description: str
    # Pod selection for kube-state-metrics and cAdvisor: namespace and pod
    # regexes, and the containers of those pods (container-level metrics).
    ns: str
    pod: str = ".+"
    container: str = ".+"
    # LogQL stream selectors, one query each.
    logs: list = field(default_factory=list)
    # Traefik service regex (traefik_service_*), for components behind an Ingress.
    service: str = ""
    # Scrape jobs whose up counts; empty: not scraped.
    jobs: list = field(default_factory=list)
    # PVC regex in ns, for the volumes panel; empty: none.
    pvc: str = ""
    errors: str = ERRORS
    # The component's own panels: functions taking the Comp and returning panels.
    stats: list = field(default_factory=list)
    health: list = field(default_factory=list)
    # Sections of their own (each starting with a row), after Through Traefik.
    extra: list = field(default_factory=list)
    tags: list = field(default_factory=list)

    @property
    def pods(self):
        return f'namespace=~"{self.ns}", pod=~"{self.pod}"'

    @property
    def sel(self):
        return f'{self.pods}, container=~"{self.container}"'


# >>> Panel builders >>>

def target(ref, expr, legend="", instant=False, fmt=None):
    t = {"refId": ref, "datasource": dict(PROM), "expr": expr, "legendFormat": legend}
    if instant:
        t.update(instant=True, range=False)
    if fmt:
        t["format"] = fmt
    return t


def ts(title, desc, targets, unit="short", w=8, h=7, overrides=None, min0=True, stack=False):
    defaults = {"unit": unit, "custom": {"lineWidth": 1, "fillOpacity": 10 if stack else 0, "showPoints": "never",
                                         "spanNulls": False,
                                         "stacking": {"mode": "normal" if stack else "none", "group": "A"}}}
    if min0:
        defaults["min"] = 0
    return {"type": "timeseries", "title": title, "description": desc, "datasource": dict(PROM),
            "w": w, "h": h,
            "targets": [target(chr(65 + i), e, lg) for i, (e, lg) in enumerate(targets)],
            "fieldConfig": {"defaults": defaults, "overrides": overrides or []},
            "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def stat(title, desc, expr, steps, unit="none", decimals=0, no_value="0", w=4, mappings=None):
    return {"type": "stat", "title": title, "description": desc, "datasource": dict(PROM), "w": w, "h": 4,
            "targets": [target("A", expr, instant=True)],
            "fieldConfig": {"defaults": {
                "color": {"mode": "thresholds"},
                "thresholds": {"mode": "absolute", "steps": [{"color": c, "value": v} for c, v in steps]},
                "unit": unit, "decimals": decimals, "noValue": no_value, "mappings": mappings or [],
            }, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "textMode": "value", "colorMode": "background", "graphMode": "none",
                        "justifyMode": "center", "orientation": "auto"}}


def table(title, desc, expr, columns, w=12, h=7, rename=None, unit=None):
    """An instant table of what the query returns, only the named columns (Value last)."""
    p = {"type": "table", "title": title, "description": desc, "datasource": dict(PROM), "w": w, "h": h,
         "targets": [target("A", expr, instant=True, fmt="table")],
         "transformations": [
             {"id": "filterFieldsByName", "options": {"include": {"names": columns + ["Value"]}}},
             {"id": "organize", "options": {"renameByName": rename or {}}}],
         "fieldConfig": {"defaults": {"noValue": "None"}, "overrides": []},
         "options": {"showHeader": True, "cellHeight": "sm"}}
    if unit:
        p["fieldConfig"]["defaults"]["unit"] = unit
    return p


def logs(title, desc, exprs, w=24, h=10):
    return {"type": "logs", "title": title, "description": desc, "datasource": dict(LOKI), "w": w, "h": h,
            "targets": [{"refId": chr(65 + i), "datasource": dict(LOKI), "expr": e, "queryType": "range",
                         "maxLines": 500} for i, e in enumerate(exprs)],
            "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending",
                        "enableLogDetails": True, "dedupStrategy": "none", "prettifyLogMessage": False,
                        "showCommonLabels": False, "showLabels": False}}


def log_rate(title, desc, exprs, w=24, h=6):
    p = ts(title, desc, [], "short", w=w, h=h, stack=True)
    p["datasource"] = dict(LOKI)
    p["targets"] = [{"refId": chr(65 + i), "datasource": dict(LOKI), "expr": e, "legendFormat": lg,
                     "queryType": "range"} for i, (e, lg) in enumerate(exprs)]
    return p


def row(title, collapsed=False, panels=None):
    return {"type": "row", "title": title, "collapsed": collapsed, "panels": panels or [], "w": 24, "h": 1}


def dashed(name_regex, color="red"):
    """Draws the series whose name matches as a dashed reference line."""
    return {"matcher": {"id": "byRegexp", "options": name_regex},
            "properties": [{"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 10]}},
                           {"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]}


def quantile(q, metric, by, sel):
    by = f"le, {by}" if by else "le"
    return f"histogram_quantile({q}, sum by ({by}) (rate({metric}{{{sel}}}[{RI}])))"


def ago(expr):
    """Seconds since a Unix timestamp series."""
    return f"time() - ({expr})"

# <<< Panel builders <<<


# >>> The skeleton every dashboard shares >>>

def skeleton_stats(c):
    out = [
        stat("Pods running", "Pods of the component in phase Running now (kube-state-metrics). Red at none.",
             f'sum(kube_pod_status_phase{{{c.pods}, phase="Running"}}) or vector(0)', [(RED, None), (GREEN, 1)]),
        stat("Pods not ready",
             "Pods Pending, Failed or Unknown, and Running pods whose Ready condition is false (kube-state-metrics). "
             "Completed job pods are not counted.",
             f'(sum(kube_pod_status_phase{{{c.pods}, phase=~"Pending|Failed|Unknown"}}) or vector(0)) + '
             f'(count((kube_pod_status_ready{{{c.pods}, condition="true"}} == 0) and on (namespace, pod) '
             f'(kube_pod_status_phase{{{c.pods}, phase="Running"}} == 1)) or vector(0))',
             [(GREEN, None), (RED, 1)]),
        stat("Restarts in range", "Container restarts over the dashboard's time range (kube-state-metrics).",
             f"round(sum(increase(kube_pod_container_status_restarts_total{{{c.sel}}}[$__range]))) or vector(0)",
             [(GREEN, None), (ORANGE, 1), (RED, 5)]),
        stat("OOM kills in range",
             "Out-of-memory kills in the component's pods over the time range (cAdvisor, per pod: a container "
             "that hit its memory limit). The memory panel below says which container.",
             f"round(sum(increase(container_oom_events_total{{{c.pods}}}[$__range]))) or vector(0)",
             [(GREEN, None), (RED, 1)]),
    ]
    if c.jobs:
        jobs = "|".join(c.jobs)
        out.append(stat("Scrape targets down",
                        f"Targets of the scrape job(s) {', '.join(c.jobs)} that did not answer the last scrape "
                        "(up is 0). No data: the job is not scraped at all.",
                        f'count(up{{job=~"{jobs}"}} == 0) or (0 * count(up{{job=~"{jobs}"}}))',
                        [(GREEN, None), (RED, 1)], no_value="Not scraped"))
    return out


def traefik_panels(c):
    s = f'service=~"{c.service}"'
    return [
        ts("Requests by status", "Requests per second through Traefik to the component's service, by HTTP status "
           "(traefik_service_requests_total). 502 and 503: Traefik found no ready pod or the pod did not answer.",
           [(f"sum by (code) (rate(traefik_service_requests_total{{{s}}}[{RI}]))", "{{code}}")], "reqps"),
        ts("5xx ratio", "Share of the component's requests answered 5xx, by Traefik or by the component.",
           [(f'sum(rate(traefik_service_requests_total{{{s}, code=~"5.."}}[{RI}])) / '
             f"sum(rate(traefik_service_requests_total{{{s}}}[{RI}]))", "5xx")], "percentunit"),
        ts("Latency p50 / p95 / p99", "Time from Traefik to the component's answer "
           "(traefik_service_request_duration_seconds), all requests of the service.",
           [(quantile(q, "traefik_service_request_duration_seconds_bucket", "", s), f"p{int(q * 100)}")
            for q in (0.5, 0.95, 0.99)], "s"),
    ]


def resource_panels(c):
    s = c.sel
    out = [
        ts("CPU: busiest pod against request and limit",
           "Per container, the CPU of its busiest pod (the chart's 5 m recording rule over cAdvisor) against the "
           "container's request and limit (kube-state-metrics). A container without a limit draws no limit line.",
           [(f"max by (container) (node_namespace_pod_container:container_cpu_usage_seconds_total:sum_rate5m{{{s}}})",
             "{{container}}"),
            (f'max by (container) (kube_pod_container_resource_requests{{{s}, resource="cpu"}})',
             "{{container}} request"),
            (f'max by (container) (kube_pod_container_resource_limits{{{s}, resource="cpu"}})',
             "{{container}} limit")],
           "cores", overrides=[dashed(".* request", ORANGE), dashed(".* limit")]),
        ts("Memory: busiest pod against request and limit",
           "Per container, the working set of its busiest pod (cAdvisor) against the container's request and "
           "limit. At the limit, the kernel kills the container (OOM).",
           [(f"max by (container) (node_namespace_pod_container:container_memory_working_set_bytes{{{s}}})",
             "{{container}}"),
            (f'max by (container) (kube_pod_container_resource_requests{{{s}, resource="memory"}})',
             "{{container}} request"),
            (f'max by (container) (kube_pod_container_resource_limits{{{s}, resource="memory"}})',
             "{{container}} limit")],
           "bytes", overrides=[dashed(".* request", ORANGE), dashed(".* limit")]),
        ts("CPU throttled", "Share of CFS periods in which the container was throttled at its CPU limit, all "
           "its pods (cAdvisor). None without a CPU limit.",
           [(f"sum by (container) (rate(container_cpu_cfs_throttled_periods_total{{{s}}}[{RI}])) / "
             f"sum by (container) (rate(container_cpu_cfs_periods_total{{{s}}}[{RI}]))", "{{container}}")],
           "percentunit"),
        ts("Restarts and OOM kills", "Container restarts per container (kube-state-metrics) and OOM kills in the "
           "component's pods (cAdvisor), per interval.",
           [(f"sum by (container) (increase(kube_pod_container_status_restarts_total{{{s}}}[{RI}])) > 0",
             "restarts {{container}}"),
            (f"sum(increase(container_oom_events_total{{{c.pods}}}[{RI}])) > 0", "OOM kills")], "short"),
    ]
    if c.pvc:
        v = f'namespace=~"{c.ns}", persistentvolumeclaim=~"{c.pvc}"'
        out.append(ts("Volumes used", "Each volume's used share of its capacity (kubelet volume stats).",
                      [(f"max by (persistentvolumeclaim) (kubelet_volume_stats_used_bytes{{{v}}} / "
                        f"kubelet_volume_stats_capacity_bytes{{{v}}})", "{{persistentvolumeclaim}}")],
                      "percentunit", overrides=[]))
    return out


def log_panels(c):
    err = [f"{sel} |~ `{c.errors}`" for sel in c.logs]
    return [
        log_rate("Error lines", f"Log lines matching `{c.errors}` per interval, per container (Loki).",
                 [(f"sum by (container) (count_over_time({e} [$__auto]))", "{{container}}") for e in err]),
        logs("Error lines", f"The component's log lines matching `{c.errors}`, newest first, at most 500 per "
             "query (Loki). Every line is in the collapsed row below.", err),
    ]


def build(c):
    sections = [row("Health")] + skeleton_stats(c) + [p for f in c.stats for p in f(c)]
    sections += [p for f in c.health for p in f(c)]
    if c.service:
        sections += [row("Through Traefik")] + traefik_panels(c)
    sections += [p for f in c.extra for p in f(c)]
    sections += [row("Resources")] + resource_panels(c)
    sections += [row("Logs")] + log_panels(c)
    sections += [row("All log lines", collapsed=True,
                     panels=[logs("All log lines", "Every log line of the component, newest first, at most 500 per "
                                  "query (Loki).", c.logs, h=14)])]
    return {
        "title": c.title, "uid": f"mainbus-{c.stem}", "description": c.description,
        "tags": ["mainbus"] + c.tags, "editable": False, "schemaVersion": 41, "graphTooltip": 1,
        "time": {"from": "now-1h", "to": "now"}, "refresh": "1m", "timezone": "utc",
        "templating": {"list": []},
        "annotations": {"list": [{"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                                  "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
                                  "name": "Annotations & Alerts", "type": "dashboard"}]},
        "links": [{"type": "dashboards", "tags": ["mainbus"], "asDropdown": True, "title": "MainBus",
                   "includeVars": False, "keepTime": True, "icon": "external link", "targetBlank": False}],
        "panels": layout(sections),
    }


def layout(items):
    """Flows panels left to right in rows of 24 columns; a row panel starts a new line. Ids in order."""
    out, x, y, line_h, pid = [], 0, 0, 0, 0

    def place(p, x, y):
        nonlocal pid
        pid += 1
        w, h = p.pop("w"), p.pop("h")
        return {"id": pid, **p, "gridPos": {"h": h, "w": w, "x": x, "y": y}}

    for p in items:
        if p["type"] == "row":
            y += line_h
            x, line_h = 0, 0
            inner = p.pop("panels")
            out.append(place(p, 0, y))
            out[-1]["panels"] = []
            for q in inner:
                out[-1]["panels"].append(place(q, 0, y + 1 + sum(o["gridPos"]["h"] for o in out[-1]["panels"])))
            y += 1
            continue
        if x + p["w"] > 24:
            y += line_h
            x, line_h = 0, 0
        line_h = max(line_h, p["h"])
        out.append(place(p, x, y))
        x += out[-1]["gridPos"]["w"]
    return out

# <<< The skeleton <<<


# >>> The components >>>

def forgejo_stats(c):
    return [stat("Repositories", "Repositories in Forgejo (gitea_repositories, counted on each scrape).",
                 'max(gitea_repositories{job="forgejo-http"})', [(GREEN, None)], no_value="No data")]


def forgejo_health(c):
    j = 'job="forgejo-http"'
    return [ts("Objects", "What Forgejo counts in its database on each scrape: users, organisations, "
               "repositories, open issues (gitea_*).",
               [(f"max(gitea_users{{{j}}})", "users"), (f"max(gitea_organizations{{{j}}})", "organisations"),
                (f"max(gitea_repositories{{{j}}})", "repositories"), (f"max(gitea_issues_open{{{j}}})", "open issues")]),
            ts("Scrape duration", "How long the scrape of /metrics took (scrape_duration_seconds) against the "
               "ServiceMonitor's 20 s timeout: Forgejo counts its objects in the database on each scrape, so a "
               "slow database shows here first.",
               [(f"max(scrape_duration_seconds{{{j}}})", "scrape"), ("vector(20)", "scrapeTimeout")], "s",
               overrides=[dashed("scrapeTimeout")])]


# Forgejo's request lines: "router: completed <METHOD> <path> for <ip>, <code> <text> in <ms>ms @ <handler>"
# (routing/logger.go; always milliseconds). Forgejo's /metrics has
# no request, registry, queue or Actions series, so those panels count its log lines.
FJ_LINES = '{namespace="mainbus-forgejo", container="forgejo"}'
FJ = FJ_LINES + ' |= "router: completed"'
FJ_RE = "completed (?P<method>[A-Z]+) (?P<path>[^ ]+) for [^ ]+ (?P<code>[0-9]{3}) "
FJ_MS = " in (?P<ms>[0-9.]+)ms"
# Forgejo's levels are one letter in brackets after the caller: "func1() [E] ...".
FJ_ERRORS = r"\) \[(E|F)\] |(?i)panic"
REG = "/v2/[^ ]+/"
RUNNER = "/api/actions/runner.v1.RunnerService/"


def fj(match, by="", extra=""):
    """count_over_time of Forgejo's request lines whose method and path match, parsed, grouped."""
    agg = f"sum by ({by})" if by else "sum"
    return f"{agg} (count_over_time({FJ} |~ `completed [A-Z]+ {match}` | regexp `{FJ_RE}`{extra} [$__auto]))"


def loki_stat(title, desc, expr, steps, no_value, mappings=None, w=4):
    p = stat(title, desc, "", steps, no_value=no_value, mappings=mappings, w=w)
    p["datasource"] = dict(LOKI)
    p["targets"] = [{"refId": "A", "datasource": dict(LOKI), "expr": expr, "queryType": "instant"}]
    return p


def forgejo_registry(c):
    vol = 'namespace="mainbus-forgejo", persistentvolumeclaim="forgejo-data"'
    svc = f'service=~"{c.service}"'
    return [
        row("Registry (from Forgejo's request logs)"),
        log_rate("Pulls and pushes", "Container registry calls per interval (Loki, Forgejo's request lines): "
                 "pulls are GET and HEAD of manifests, pushes PUT of manifests, blob downloads GET of blobs, "
                 "uploads POST, PATCH and PUT on blobs/uploads. 401 answers (the token challenge every client "
                 "gets first) are left out.",
                 [(fj(f"{REG}manifests/", extra=' | method=~"GET|HEAD" | code!="401"'), "manifest pulls"),
                  (fj(f"{REG}manifests/", extra=' | method="PUT" | code!="401"'), "manifest pushes"),
                  (fj(f"{REG}blobs/sha256", extra=' | method="GET" | code!="401"'), "blob downloads"),
                  (fj(f"{REG}blobs/uploads", extra=' | method=~"POST|PUT|PATCH" | code!="401"'), "blob uploads")],
                 w=12),
        log_rate("Registry errors by status", "Container registry (/v2/) and package API (/api/packages/) "
                 "answers 4xx and 5xx per interval, 401 left out (Loki). 404 on HEAD of a blob is a client "
                 "checking before it uploads.",
                 [(fj("(/v2/|/api/packages/)", by="method, code", extra=' | code=~"4..|5.." | code!="401"'),
                   "{{method}} {{code}}")], w=12),
        log_rate("Failed blob uploads", "Blob upload calls (POST, PATCH, PUT on blobs/uploads) answered 4xx or "
                 "5xx per interval, 401 left out (Loki): a push that did not land.",
                 [(fj(f"{REG}blobs/uploads", by="code", extra=' | code=~"4..|5.." | code!="401"'), "{{code}}")],
                 w=8),
        log_rate("Registry latency p95", "95th percentile of Forgejo's own time for manifest and blob reads, and "
                 "for blob uploads, per interval, in milliseconds (Loki, the request lines' duration).",
                 [(f"quantile_over_time(0.95, {FJ} |~ `completed (GET|HEAD) {REG}(manifests|blobs)/` "
                   f"| regexp `{FJ_MS}` | unwrap ms [$__auto]) by ()", "reads (ms)"),
                  (f"quantile_over_time(0.95, {FJ} |~ `completed [A-Z]+ {REG}blobs/uploads` "
                   f"| regexp `{FJ_MS}` | unwrap ms [$__auto]) by ()", "uploads (ms)")], w=8),
        log_rate("Package API", "Calls to the other package registries (/api/packages/: npm, Maven, PyPI and "
                 "the rest) per interval, by method and status (Loki).",
                 [(fj("/api/packages/", by="method, code"), "{{method}} {{code}}")], w=8),
        ts("Bytes through Traefik (all of Forgejo)", "Bytes per second Traefik received for and sent from Forgejo "
           "(traefik_service_requests_bytes_total, _responses_bytes_total). Router metrics are off, so the "
           "registry's share is not separate: under pull and push load it is most of it.",
           [(f"sum(rate(traefik_service_requests_bytes_total{{{svc}}}[{RI}]))", "received (pushes)"),
            (f"sum(rate(traefik_service_responses_bytes_total{{{svc}}}[{RI}]))", "sent (pulls)")], "Bps", w=12),
        ts("Data volume (repositories, packages, queue)", "forgejo-data used against its capacity (kubelet "
           "volume stats). Repositories, packages and LFS, Actions logs and the queue's LevelDB share it, so "
           "package storage is part of this line, not separate. MainBusForgejoVolumeFillingUp watches it.",
           [(f"max(kubelet_volume_stats_used_bytes{{{vol}}})", "used"),
            (f"max(kubelet_volume_stats_capacity_bytes{{{vol}}})", "capacity")], "bytes", w=12,
           overrides=[dashed("capacity")]),
    ]


def forgejo_workers(c):
    return [
        row("Queues and Actions runners"),
        log_rate("Queue warnings and errors", "Forgejo log lines at level W, E or F that name a queue, per "
                 "interval (Loki). Forgejo exports no queue length or worker metrics; Site administration, "
                 "Monitoring, Queues shows them live.",
                 [(f"sum by (level) (count_over_time({FJ_LINES} |~ `(?i)queue` "
                   rf"| regexp `\) \[(?P<level>[WEF])\] ` [$__auto]))", "{{level}}")], w=8),
        loki_stat("Runners polling", "Calls Actions runners made asking for work (RunnerService/FetchTask) over "
                  "the time range (Loki, Forgejo's request lines). It reads No runners while none "
                  "is registered.",
                  f"sum(count_over_time({FJ} |= `{RUNNER}FetchTask` [$__range]))",
                  [(ORANGE, None), (GREEN, 1)], no_value="No runners",
                  mappings=[{"type": "value", "options": {"0": {"text": "No runners"}}}]),
        log_rate("Runner calls", "Actions runner calls per interval, by call (FetchTask: asking for a job; "
                 "UpdateTask and UpdateLog: a job running) and status (Loki). Empty while no runner exists.",
                 [(f"sum by (call, code) (count_over_time({FJ} |= `{RUNNER}` | regexp "
                   f"`completed [A-Z]+ {RUNNER}(?P<call>[A-Za-z]+) for [^ ]+ (?P<code>[0-9]{{3}}) ` [$__auto]))",
                   "{{call}} {{code}}")], w=12),
    ]


def traefik_health(c):
    ep = 'entrypoint=~"websecure|vpn|web"'
    return [
        ts("Requests by entry point", "Requests per second per entry point (traefik_entrypoint_requests_total): "
           "websecure (the public address), vpn (traefik-vpn, VPN clients only, ADR-0026), web (redirects).",
           [(f"sum by (entrypoint) (rate(traefik_entrypoint_requests_total{{{ep}}}[{RI}]))", "{{entrypoint}}")],
           "reqps"),
        ts("5xx by entry point", "Requests per second answered 5xx, per entry point and status.",
           [(f'sum by (entrypoint, code) (rate(traefik_entrypoint_requests_total{{{ep}, code=~"5.."}}[{RI}])) > 0',
             "{{entrypoint}} {{code}}")], "reqps"),
        ts("Latency p95 by entry point", "95th percentile of the time Traefik took to answer, per entry point "
           "(traefik_entrypoint_request_duration_seconds).",
           [(quantile(0.95, "traefik_entrypoint_request_duration_seconds_bucket", "entrypoint", ep),
             "{{entrypoint}}")], "s"),
        ts("Open connections by entry point", "Connections open now, all Traefik pods (traefik_open_connections).",
           [(f"sum by (entrypoint) (traefik_open_connections{{{ep}}})", "{{entrypoint}}")]),
        ts("4xx by entry point", "Requests per second answered 4xx, per entry point. 404 on websecure: names "
           "Traefik routes nowhere; 401 and 403: refused sign-ins.",
           [(f'sum by (entrypoint) (rate(traefik_entrypoint_requests_total{{{ep}, code=~"4.."}}[{RI}]))',
             "{{entrypoint}}")], "reqps"),
        ts("5xx by service (top 10)", "The ten Traefik services with the most 5xx per second "
           "(traefik_service_requests_total): which component answers badly.",
           [(f'topk(10, sum by (service) (rate(traefik_service_requests_total{{code=~"5.."}}[{RI}])) > 0)',
             "{{service}}")], "reqps"),
        stat("Config reload", "Whether Traefik's last configuration reload succeeded, worst pod "
             "(traefik_config_last_reload_success).", "min(traefik_config_last_reload_success)",
             [(RED, None), (GREEN, 1)], no_value="No data",
             mappings=[{"type": "value", "options": {"0": {"text": "Failed"}, "1": {"text": "OK"}}}]),
        stat("Soonest certificate expiry", "Time left on the certificate Traefik serves that expires first "
             "(traefik_tls_certs_not_after). cert-manager renews at two thirds of the lifetime.",
             "min(traefik_tls_certs_not_after) - time()", [(RED, None), (ORANGE, 7 * 86400), (GREEN, 21 * 86400)],
             unit="s", no_value="No data"),
    ]


def coredns_health(c):
    # The cluster CoreDNS (job coredns) or the VPN clients' own (vpn-dns).
    j = f'job="{c.jobs[0]}"'
    zones = ("The environment's domain is the zone CoreDNS answers with traefik-vpn's address for VPN clients "
             "and pods (platform/traefik/coredns-helmchartconfig.yaml); \".\" is everything else, forwarded."
             if c.stem == "coredns" else
             "The environment's domain answers the platform names with traefik-vpn's address, int.<domain> by "
             "template (platform/vpn-dns/Corefile); \".\" is everything else, forwarded to the node's resolvers.")
    return [
        ts("Requests by zone", "Queries per second per zone (coredns_dns_requests_total). " + zones,
           [(f"sum by (zone) (rate(coredns_dns_requests_total{{{j}}}[{RI}]))", "{{zone}}")], "reqps"),
        ts("Responses by code", "Answers per second by DNS response code (coredns_dns_responses_total). SERVFAIL: "
           "the upstream did not answer; NXDOMAIN is normal for search-path lookups.",
           [(f"sum by (rcode) (rate(coredns_dns_responses_total{{{j}}}[{RI}]))", "{{rcode}}")], "reqps"),
        ts("Latency p95 by zone", "95th percentile of the time to answer, per zone "
           "(coredns_dns_request_duration_seconds).",
           [(quantile(0.95, "coredns_dns_request_duration_seconds_bucket", "zone", j), "{{zone}}")], "s"),
        ts("Cache hits and upstream failures", "Cache hits per second, and the forward plugin's failed "
           "upstream health checks and rejected queries (coredns_forward_*).",
           [(f"sum(rate(coredns_cache_hits_total{{{j}}}[{RI}]))", "cache hits"),
            (f"sum(rate(coredns_cache_misses_total{{{j}}}[{RI}]))", "cache misses"),
            (f"sum(rate(coredns_forward_healthcheck_broken_total{{{j}}}[{RI}]))", "upstreams all down"),
            (f"sum(rate(coredns_forward_max_concurrent_rejects_total{{{j}}}[{RI}]))", "rejected")], "ops"),
        stat("Panics in range", "CoreDNS panics over the time range (coredns_panics_total).",
             f"round(sum(increase(coredns_panics_total{{{j}}}[$__range]))) or vector(0)", [(GREEN, None), (RED, 1)]),
        stat("Reload failures in range", "Failed Corefile reloads over the time range (coredns_reload_failed_total): "
             "a Corefile change CoreDNS refused.",
             f"round(sum(increase(coredns_reload_failed_total{{{j}}}[$__range]))) or vector(0)",
             [(GREEN, None), (RED, 1)]),
    ]


def longhorn_health(c):
    return [
        ts("Volumes by robustness", "Longhorn Volumes by robustness (kube_longhorn_volume_robustness, "
           "kube-state-metrics custom resource state): healthy, degraded (fewer replicas than asked), faulted "
           "(no usable replica), unknown (detached).",
           [("sum by (robustness) (kube_longhorn_volume_robustness)", "{{robustness}}")], stack=True),
        table("Volumes not healthy", "Every Longhorn Volume whose robustness is not healthy now, with its claim.",
              'kube_longhorn_volume_robustness{robustness!="healthy"} == 1',
              ["pvc_namespace", "pvc", "volume", "robustness"], w=16),
        ts("Fullest volumes (top 10)", "The ten claims with the highest used share of their capacity, every "
           "namespace (kubelet volume stats).",
           [("topk(10, max by (namespace, persistentvolumeclaim) (kubelet_volume_stats_used_bytes / "
             "kubelet_volume_stats_capacity_bytes))", "{{namespace}}/{{persistentvolumeclaim}}")],
           "percentunit", w=24),
    ]


def backup_health(c):
    g = 'job="mainbus-backup/backup-gateway"'
    db = 'namespace="mainbus-db"'
    return [
        ts("Through the gateway", "Bytes per second rclone moved to and from the object store, all gateway pods "
           "(rclone_bytes_transferred_total, uploads and downloads together).",
           [(f"sum(rate(rclone_bytes_transferred_total{{{g}}}[{RI}]))", "bytes")], "Bps"),
        ts("Objects and errors", "Objects transferred per second, and errors rclone counted against the object "
           "store (rclone_errors_total): an error here is a backup a client has to retry.",
           [(f"sum(rate(rclone_files_transferred_total{{{g}}}[{RI}]))", "objects"),
            (f"sum(increase(rclone_errors_total{{{g}}}[{RI}]))", "errors")], "short",
           overrides=[dashed("errors")]),
        stat("Gateway errors in range", "Errors against the object store over the time range, all gateway pods "
             "(rclone_errors_total).", f"round(sum(increase(rclone_errors_total{{{g}}}[$__range]))) or vector(0)",
             [(GREEN, None), (RED, 1)], no_value="Not scraped"),
        stat("Last WAL archived", "Time since the platform database's primary last archived a WAL file through "
             "the Barman Cloud plugin (cnpg_pg_stat_archiver_seconds_since_last_archival). "
             "MainBusDatabaseArchivingStalled fires at 10 minutes.",
             f"min(cnpg_pg_stat_archiver_seconds_since_last_archival{{{db}}})",
             [(GREEN, None), (ORANGE, 300), (RED, 600)], unit="s", no_value="No data"),
        stat("Last base backup", "Time since the newest base backup of the platform database "
             "(barman_cloud_cloudnative_pg_io_last_available_backup_timestamp, from the plugin; daily at 01:00). "
             "MainBusDatabaseBackupTooOld fires at 26 hours. No data: no backup yet.",
             ago(f"max(barman_cloud_cloudnative_pg_io_last_available_backup_timestamp{{{db}}} > 0)"),
             [(GREEN, None), (ORANGE, 26 * 3600), (RED, 50 * 3600)], unit="s", no_value="No data"),
        stat("etcd weekly copy", "Time since the weekly etcd copy last succeeded "
             "(kube_cronjob_status_last_successful_time, CronJob etcd-weekly).",
             ago('max(kube_cronjob_status_last_successful_time{namespace="mainbus-backup"})'),
             [(GREEN, None), (ORANGE, 8 * 86400), (RED, 15 * 86400)], unit="s", no_value="Never"),
        ts("WAL archiving", "WAL files archived and failed per interval on the primary "
           "(cnpg_pg_stat_archiver_archived_count, failed_count).",
           [(f"sum(increase(cnpg_pg_stat_archiver_archived_count{{{db}}}[{RI}]))", "archived"),
            (f"sum(increase(cnpg_pg_stat_archiver_failed_count{{{db}}}[{RI}]))", "failed")], "short",
           overrides=[dashed("failed")]),
        ts("Recoverability", "How far back the platform database can be restored: the first recoverability "
           "point's age (barman_cloud_cloudnative_pg_io_first_recoverability_point).",
           [(ago(f"max(barman_cloud_cloudnative_pg_io_first_recoverability_point{{{db}}} > 0)"), "first point")], "s"),
    ]


def vaultwarden_health(c):
    sel = '{namespace="mainbus-vaultwarden"}'
    return [log_rate("Failed sign-ins", "Log lines \"Username or password is incorrect\" per interval "
                     "(Vaultwarden's own wording for a refused password, Loki). Vaultwarden has no metrics.",
                     [(f'sum(count_over_time({sel} |= "Username or password is incorrect" [$__auto]))', "failed")], w=12)]


def vpn_health(c):
    wg = 'namespace="mainbus-vpn", pod=~"wg-portal-.+", interface="wg0"'
    wgm = 'job="mainbus-vpn/wg-portal"'
    return [
        ts("WireGuard traffic", "Bytes per second on wg0, the VPN's kernel interface in wg-portal's pod "
           "(cAdvisor): all peers together, no per-person series.",
           [(f"sum(rate(container_network_receive_bytes_total{{{wg}}}[{RI}]))", "from peers"),
            (f"sum(rate(container_network_transmit_bytes_total{{{wg}}}[{RI}]))", "to peers")], "Bps"),
        stat("Peers with a recent handshake", "Peers wg-portal counts as connected, a handshake in the last 3 "
             "minutes (wireguard_peer_up, PodMonitor wg-portal); the name, user and addresses labels are dropped "
             "when scraping. A peer disabled or deleted keeps its last value until the pod restarts.",
             f'sum(wireguard_peer_up{{{wgm}}}) or vector(0)', [(GREEN, None)]),
        stat("Newest handshake", "Time since the newest handshake of any peer "
             "(wireguard_peer_last_handshake_seconds, a Unix timestamp). A quiet night is normal; "
             "MainBusVPNNoHandshakes fires after 3 days.",
             ago(f"max(wireguard_peer_last_handshake_seconds{{{wgm}}})"),
             [(GREEN, None), (ORANGE, 86400), (RED, 3 * 86400)], unit="s", no_value="None since start"),
        stat("Leavers job", "Time since vpn-leavers last succeeded (kube_cronjob_status_last_successful_time); "
             "it runs hourly and disables peers of people who left the VPN groups.",
             ago('max(kube_cronjob_status_last_successful_time{namespace="mainbus-vpn", cronjob="vpn-leavers"})'),
             [(GREEN, None), (ORANGE, 2 * 3600), (RED, 6 * 3600)], unit="s", no_value="Never"),
        stat("Leavers job failures in range", "Failed vpn-leavers jobs over the time range (kube_job_status_failed).",
             'sum(max_over_time(kube_job_status_failed{namespace="mainbus-vpn", job_name=~"vpn-leavers-.+"}'
             '[$__range]) > 0) or vector(0)', [(GREEN, None), (RED, 1)]),
    ]


def certmanager_health(c):
    return [
        stat("Certificates not ready", "Certificates whose Ready condition is not True "
             "(certmanager_certificate_ready_status). MainBusCertificateNotReady fires after 10 minutes.",
             'count(certmanager_certificate_ready_status{condition="True"} == 0) or vector(0)',
             [(GREEN, None), (RED, 1)]),
        stat("Soonest expiry", "Time left on the certificate that expires first "
             "(certmanager_certificate_expiration_timestamp_seconds).",
             "min(certmanager_certificate_expiration_timestamp_seconds) - time()",
             [(RED, None), (ORANGE, 7 * 86400), (GREEN, 21 * 86400)], unit="s", no_value="No data"),
        stat("mainbus-ca", "Whether the ClusterIssuer mainbus-ca is Ready (certmanager_clusterissuer_ready_status): "
             "it issues every platform certificate (platform/mainbus-ca).",
             'max(certmanager_clusterissuer_ready_status{name="mainbus-ca", condition="True"})',
             [(RED, None), (GREEN, 1)], no_value="No data",
             mappings=[{"type": "value", "options": {"0": {"text": "Not ready"}, "1": {"text": "Ready"}}}]),
        table("Certificates expiring first", "The ten certificates that expire first, time left "
              "(certmanager_certificate_expiration_timestamp_seconds).",
              "bottomk(10, certmanager_certificate_expiration_timestamp_seconds - time())",
              ["namespace", "name", "issuer_name"], unit="s"),
        ts("Controller sync calls", "Sync calls per second per cert-manager controller "
           "(certmanager_controller_sync_call_count): a controller looping on an error stands out.",
           [(f"topk(8, sum by (controller) (rate(certmanager_controller_sync_call_count[{RI}])))", "{{controller}}")],
           "ops", w=12),
    ]


def flux_health(c):
    return [
        stat("Not ready", "Flux objects (Kustomizations, HelmReleases, sources) whose Ready is not True "
             "(flux_resource_info, Flux Operator). MainBusFluxNotReady fires after 15 minutes.",
             'count(flux_resource_info{ready!="True"}) or vector(0)', [(GREEN, None), (RED, 1)]),
        stat("Suspended", "Flux objects suspended (flux_resource_info): Flux does not apply them.",
             'count(flux_resource_info{suspended="True"}) or vector(0)', [(GREEN, None), (ORANGE, 1)]),
        table("Not ready or suspended", "Every Flux object not Ready or suspended now, with its reason.",
              'flux_resource_info{ready!="True"} or flux_resource_info{suspended="True"}',
              ["kind", "exported_namespace", "name", "ready", "suspended", "reason"], w=24),
        ts("Objects by kind and state", "Flux objects per kind, Ready or not (flux_resource_info).",
           [("count by (kind, ready) (flux_resource_info)", "{{kind}} ready={{ready}}")], stack=True),
        ts("Flux Operator reconciles", "Reconciles and reconcile errors per second of the Flux Operator "
           "(controller_runtime_reconcile_*). The Flux controllers themselves are not scraped: their state "
           "comes through flux_resource_info.",
           [(f'sum by (controller) (rate(controller_runtime_reconcile_total{{job="flux-operator"}}[{RI}]))',
             "{{controller}}"),
            (f'sum(rate(controller_runtime_reconcile_errors_total{{job="flux-operator"}}[{RI}]))', "errors")],
           "ops", overrides=[dashed("errors")]),
    ]


def controller_runtime(job, what):
    j = f'job="{job}"'
    return [
        ts("Reconciles and errors", f"Reconciles per second per controller of {what}, and reconcile errors "
           "(controller_runtime_reconcile_total, controller_runtime_reconcile_errors_total).",
           [(f"sum by (controller) (rate(controller_runtime_reconcile_total{{{j}}}[{RI}]))", "{{controller}}"),
            (f"sum by (controller) (rate(controller_runtime_reconcile_errors_total{{{j}}}[{RI}])) > 0",
             "errors {{controller}}")], "ops", overrides=[dashed("errors.*")]),
        ts("Reconcile time p95", f"95th percentile of a reconcile's duration, per controller of {what}.",
           [(quantile(0.95, "controller_runtime_reconcile_time_seconds_bucket", "controller", j), "{{controller}}")],
           "s"),
        ts("Work queue depth", f"Items waiting in each controller's work queue (workqueue_depth) of {what}.",
           [(f"max by (name) (workqueue_depth{{{j}}})", "{{name}}")]),
    ]


def cnpg_health(c):
    j = 'job="cnpg-system/cloudnative-pg"'
    return controller_runtime("cnpg-system/cloudnative-pg", "the CloudNativePG operator") + [
        ts("Webhook latency p95", "95th percentile of the operator's admission webhook answers "
           "(controller_runtime_webhook_latency_seconds): every Cluster, Pooler and Backup write waits on it.",
           [(quantile(0.95, "controller_runtime_webhook_latency_seconds_bucket", "webhook", j), "{{webhook}}")],
           "s")]


def loki_health(c):
    j = 'job="mainbus-monitoring/loki"'
    return [
        ts("Lines and bytes received", "Log lines per second Loki's distributor accepted "
           "(loki_distributor_lines_received_total), all tenants.",
           [(f"sum(rate(loki_distributor_lines_received_total{{{j}}}[{RI}]))", "lines")], "short"),
        ts("Push and query latency p95", "95th percentile of Loki's push (Alloy's writes) and of range queries "
           "(Grafana's panels), loki_request_duration_seconds.",
           [(quantile(0.95, "loki_request_duration_seconds_bucket", "", f'{j}, route="loki_api_v1_push"'), "push"),
            (quantile(0.95, "loki_request_duration_seconds_bucket", "",
                      f'{j}, route=~"loki_api_v1_query_range|loki_api_v1_query"'), "query")], "s"),
        ts("Request errors", "Requests per second Loki answered 5xx, per route.",
           [(f'sum by (route) (rate(loki_request_duration_seconds_count{{{j}, status_code=~"5.."}}[{RI}])) > 0',
             "{{route}}")], "reqps"),
        ts("Streams in memory", "Streams held by the ingester (loki_ingester_memory_streams): grows with label "
           "values, which is what costs Loki memory.", [(f"sum(loki_ingester_memory_streams{{{j}}})", "streams")]),
        ts("Alloy: entries sent and dropped", "Log entries per second Alloy sent to Loki and dropped "
           "(loki_write_sent_entries_total, loki_write_dropped_entries_total): dropped lines never reach Loki.",
           [(f'sum(rate(loki_write_sent_entries_total{{job="alloy"}}[{RI}]))', "sent"),
            (f'sum(rate(loki_write_dropped_entries_total{{job="alloy"}}[{RI}]))', "dropped")], "short",
           overrides=[dashed("dropped")]),
        stat("Panics in range", "Loki panics over the time range (loki_panic_total).",
             f"round(sum(increase(loki_panic_total{{{j}}}[$__range]))) or vector(0)", [(GREEN, None), (RED, 1)]),
    ]


def alloy_health(c):
    j = 'job="alloy"'
    return [
        ts("Samples sent and failed", "Samples per second Alloy's remote write sent to one Prometheus replica, "
           "every Alloy (prometheus_remote_storage_samples_total, the busiest of its endpoints: each sample goes "
           "to both replicas, so the sum would count it twice), and failed to either (_failed_total).",
           [(f"max(sum by (url) (rate(prometheus_remote_storage_samples_total{{{j}}}[{RI}])))", "sent"),
            (f"sum(rate(prometheus_remote_storage_samples_failed_total{{{j}}}[{RI}]))", "failed")], "short",
           overrides=[dashed("failed")]),
        ts("Samples pending", "Samples waiting in Alloy's remote write queue (prometheus_remote_storage_samples_"
           "pending), per Alloy: grows while Prometheus does not take them.",
           [(f"max by (instance) (prometheus_remote_storage_samples_pending{{{j}}})", "{{instance}}")]),
        ts("Log entries sent and dropped", "Log entries per second Alloy sent to Loki and dropped "
           "(loki_write_sent_entries_total, loki_write_dropped_entries_total).",
           [(f"sum(rate(loki_write_sent_entries_total{{{j}}}[{RI}]))", "sent"),
            (f"sum(rate(loki_write_dropped_entries_total{{{j}}}[{RI}]))", "dropped")], "short",
           overrides=[dashed("dropped")]),
        ts("Log delivery latency p95", "95th percentile from a line being read to Loki accepting it "
           "(loki_write_entry_propagation_latency_seconds).",
           [(quantile(0.95, "loki_write_entry_propagation_latency_seconds_bucket", "", j), "p95")], "s"),
        ts("Running components", "Components Alloy runs, per Alloy (alloy_component_controller_running_"
           "components), by health: anything not healthy is a pipeline broken.",
           [(f"sum by (health_type) (alloy_component_controller_running_components{{{j}}})", "{{health_type}}")]),
    ]


def prometheus_health(c):
    p, a = 'job="monitoring-prometheus"', 'job="monitoring-alertmanager"'
    return [
        stat("Alerts firing", "Alerts firing now, every severity (ALERTS).",
             'count(ALERTS{alertstate="firing", alertname!="Watchdog"}) or vector(0)',
             [(GREEN, None), (ORANGE, 1), (RED, 5)]),
        stat("Notifications failed in range", "Notifications Alertmanager failed to send over the time range, "
             "every receiver (alertmanager_notifications_failed_total).",
             f"round(sum(increase(alertmanager_notifications_failed_total{{{a}}}[$__range]))) or vector(0)",
             [(GREEN, None), (RED, 1)]),
        stat("Rule evaluation failures in range", "Rule evaluations that failed over the time range "
             "(prometheus_rule_evaluation_failures_total): an alert that cannot fire.",
             f"round(sum(increase(prometheus_rule_evaluation_failures_total{{{p}}}[$__range]))) or vector(0)",
             [(GREEN, None), (RED, 1)]),
        ts("Firing alerts by severity", "Alerts firing per severity (ALERTS), Watchdog left out.",
           [('count by (severity) (ALERTS{alertstate="firing", alertname!="Watchdog"})', "{{severity}}")],
           stack=True),
        ts("Series and samples", "Series in Prometheus's head block, and samples appended per second, of one "
           "replica, the busiest (prometheus_tsdb_head_series, prometheus_tsdb_head_samples_appended_total): "
           "each replica holds every sample, so the sum would count it twice.",
           [(f"max(prometheus_tsdb_head_series{{{p}}})", "series"),
            (f"max(rate(prometheus_tsdb_head_samples_appended_total{{{p}}}[{RI}]))", "samples/s")], "short"),
        ts("Storage against the size limit", "Blocks and WAL on disk against the retention size limit "
           "(prometheus_tsdb_storage_blocks_bytes, _wal_storage_size_bytes, _retention_limit_bytes): at the line "
           "Prometheus deletes the oldest blocks (MainBusMetricsRetentionCutBySize).",
           [(f"max(prometheus_tsdb_storage_blocks_bytes{{{p}}}) + max(prometheus_tsdb_wal_storage_size_bytes{{{p}}})",
             "used"), (f"max(prometheus_tsdb_retention_limit_bytes{{{p}}})", "limit")], "bytes",
           overrides=[dashed("limit")]),
        ts("Remote write received", "Remote write requests per second Prometheus received from Alloy, by status "
           "(prometheus_http_requests_total, handler /api/v1/write): 4xx and 5xx are samples lost.",
           [(f'sum by (code) (rate(prometheus_http_requests_total{{{p}, handler="/api/v1/write"}}[{RI}]))',
             "{{code}}")], "reqps"),
        ts("Notifications by receiver", "Notifications per second Alertmanager sent and failed, per integration "
           "that sent any (alertmanager_notifications_total, _failed_total).",
           [(f"sum by (integration) (rate(alertmanager_notifications_total{{{a}}}[{RI}])) > 0", "{{integration}}"),
            (f"sum by (integration) (rate(alertmanager_notifications_failed_total{{{a}}}[{RI}])) > 0",
             "failed {{integration}}")], "ops", overrides=[dashed("failed.*")]),
        ts("Operator reconcile errors", "Reconcile errors per second of the Prometheus Operator "
           "(prometheus_operator_reconcile_errors_total), per controller.",
           [(f'sum by (controller) (rate(prometheus_operator_reconcile_errors_total{{job="monitoring-operator"}}'
             f"[{RI}])) > 0", "{{controller}}")], "ops"),
    ]


def grafana_health(c):
    j = 'job="grafana"'
    return [
        ts("Requests by status", "HTTP requests per second Grafana answered, by status "
           "(grafana_http_request_duration_seconds_count).",
           [(f"sum by (status_code) (rate(grafana_http_request_duration_seconds_count{{{j}}}[{RI}]))",
             "{{status_code}}")], "reqps"),
        ts("Latency p95: panels and pages", "95th percentile of the panel queries (/api/ds/query) and of every "
           "other request (grafana_http_request_duration_seconds).",
           [(quantile(0.95, "grafana_http_request_duration_seconds_bucket", "", f'{j}, handler="/api/ds/query"'),
             "panel queries"),
            (quantile(0.95, "grafana_http_request_duration_seconds_bucket", "", f'{j}, handler!="/api/ds/query"'),
             "other")], "s"),
        ts("Database connections", "Connections of Grafana's database pool, open and in use, against the pool's "
           "maximum (grafana_database_conn_*), per pod.",
           [(f"sum(grafana_database_conn_open{{{j}}})", "open"), (f"sum(grafana_database_conn_in_use{{{j}}})", "in use"),
            (f"sum(rate(grafana_database_conn_wait_count_total{{{j}}}[{RI}]))", "waits/s")]),
    ]


def mail_health(c):
    sel = '{namespace="mainbus-mail-relay"}'
    return [
        log_rate("Deliveries by status", "Postfix's delivery lines per interval by status (status=sent, deferred, "
                 "bounced), from the relay's logs (Loki). The relay has no metrics.",
                 [(f'sum by (status) (count_over_time({sel} |= "status=" | regexp "status=(?P<status>[a-z]+)" [$__auto]))',
                   "{{status}}")], w=12),
        log_rate("Rejected", "Messages the relay refused at RCPT or by SASL per interval (NOQUEUE: reject, "
                 "SASL authentication failed): a component sending from an address the relay does not allow.",
                 [(f'sum(count_over_time({sel} |= "NOQUEUE: reject" [$__auto]))', "rejected"),
                  (f'sum(count_over_time({sel} |= "authentication failed" [$__auto]))', "SASL failed")], w=12),
    ]


def customers_health(c):
    q = 'namespace=~"c-.+"'
    return [
        table("Quota use", "Per customer namespace and resource, used against hard (kube_resourcequota). "
              "MainBusCustomerQuotaNearlyFull fires at 90%.",
              f'max by (namespace, resource) (kube_resourcequota{{{q}, type="used"}}) / '
              f'max by (namespace, resource) (kube_resourcequota{{{q}, type="hard"}} > 0)',
              ["namespace", "resource"], w=12, unit="percentunit"),
        ts("Pods not ready by namespace", "Running pods whose Ready is false, and pods Pending or Failed, per "
           "customer namespace (kube-state-metrics).",
           [(f'sum by (namespace) (kube_pod_status_phase{{{q}, phase=~"Pending|Failed|Unknown"}}) > 0',
             "{{namespace}} pending or failed"),
            (f'count by (namespace) ((kube_pod_status_ready{{{q}, condition="true"}} == 0) and on (namespace, pod) '
             f'(kube_pod_status_phase{{{q}, phase="Running"}} == 1))', "{{namespace}} not ready")], w=12),
        ts("Requests and 5xx through Traefik", "Requests per second to the customers' Traefik services and those "
           "answered 5xx (traefik_service_requests_total, services in c-* namespaces).",
           [(f'sum(rate(traefik_service_requests_total{{service=~"c-.+"}}[{RI}]))', "requests"),
            (f'sum(rate(traefik_service_requests_total{{service=~"c-.+", code=~"5.."}}[{RI}]))', "5xx")],
           "reqps", overrides=[dashed("5xx")]),
        ts("Restarts by namespace", "Container restarts per customer namespace per interval.",
           [(f"sum by (namespace) (increase(kube_pod_container_status_restarts_total{{{q}}}[{RI}])) > 0",
             "{{namespace}}")]),
        ts("Fullest customer volumes (top 10)", "The ten customer claims with the highest used share "
           "(kubelet volume stats). MainBusCustomerVolumeFillingUp fires at 85%.",
           [(f"topk(10, max by (namespace, persistentvolumeclaim) (kubelet_volume_stats_used_bytes{{{q}}} / "
             f"kubelet_volume_stats_capacity_bytes{{{q}}}))", "{{namespace}}/{{persistentvolumeclaim}}")],
           "percentunit"),
    ]


COMPONENTS = [
    Comp("forgejo", "Forgejo",
         "Forgejo (platform/forgejo): its pods, its counters (gitea_*, ServiceMonitor forgejo; Forgejo serves no "
         "request metrics, so requests, errors and latency come from Traefik), resources, its volume and its logs. "
         "Written for MainBus (scripts/dashboard-components.py).",
         ns="mainbus-forgejo", pod="forgejo-[a-z0-9]+-[a-z0-9]+", logs=['{namespace="mainbus-forgejo"}'],
         service="mainbus-forgejo-forgejo-http-http@kubernetes", jobs=["forgejo-http"], pvc=".+",
         errors=FJ_ERRORS, stats=[forgejo_stats], health=[forgejo_health],
         extra=[forgejo_registry, forgejo_workers], tags=["forgejo"]),
    Comp("traefik", "Traefik",
         "RKE2's Traefik (platform/traefik): both entry points, websecure (the public address) and vpn "
         "(traefik-vpn, VPN clients only), requests, errors, latency, connections, reloads and the certificates "
         "it serves (PodMonitor kube-system/traefik), its pods and logs. Written for MainBus "
         "(scripts/dashboard-components.py).",
         ns="kube-system", pod="rke2-traefik-.+", container="rke2-traefik",
         logs=['{namespace="kube-system", app="rke2-traefik"}'], jobs=["kube-system/traefik"],
         health=[traefik_health], tags=["traefik"]),
    Comp("coredns", "CoreDNS",
         "RKE2's CoreDNS, which answers the platform's names for VPN clients and pods with traefik-vpn's address "
         "(platform/traefik/coredns-helmchartconfig.yaml, ADR-0026) and resolves the cluster's names: queries by "
         "zone, response codes, latency, cache and upstreams (the chart's coreDns ServiceMonitor), its pods and "
         "logs. Written for MainBus (scripts/dashboard-components.py).",
         ns="kube-system", pod="rke2-coredns-rke2-coredns-[a-z0-9]+-[a-z0-9]+", container="coredns",
         logs=['{namespace="kube-system", app="rke2-coredns"}'], jobs=["coredns"],
         health=[coredns_health], tags=["coredns", "traefik"]),
    Comp("vpn-dns", "VPN DNS",
         "The VPN clients' own resolver (platform/vpn-dns, ADR-0026), RKE2's CoreDNS image in mainbus-vpn-dns, "
         "never the cluster CoreDNS: queries by zone, response codes, latency, cache and upstreams (the "
         "ServiceMonitor vpn-dns), its pods and logs. Written for MainBus (scripts/dashboard-components.py).",
         ns="mainbus-vpn-dns", container="coredns", logs=['{namespace="mainbus-vpn-dns"}'], jobs=["vpn-dns"],
         health=[coredns_health], tags=["coredns", "vpn"]),
    Comp("longhorn", "Longhorn",
         "Longhorn (platform/longhorn). Longhorn's own metrics are not scraped (the managers' port is Longhorn's "
         "API, closed to Alloy: platform/longhorn/README.md, \"Monitoring\"), so this reads the Volumes' "
         "robustness (kube-state-metrics custom resource state), the kubelet's volume stats, its pods and logs. "
         "Written for MainBus (scripts/dashboard-components.py).",
         ns="longhorn-system", logs=['{namespace="longhorn-system"}'], health=[longhorn_health], tags=["longhorn"]),
    Comp("backup", "Backups",
         "The backups (ADR-0031): the backup gateway (rclone serve s3 in mainbus-backup, PodMonitor backup-gateway), "
         "the platform database's WAL archiving and base backups through the Barman Cloud plugin "
         "(cnpg_pg_stat_archiver_*, barman_cloud_*), the weekly etcd copy, their pods and logs. Longhorn's backups "
         "show only in Longhorn's logs (its metrics are not scraped). Written for MainBus "
         "(scripts/dashboard-components.py).",
         ns="mainbus-backup|cnpg-system|mainbus-db", pod="backup-gateway-.+|etcd-weekly-.+|plugin-barman-cloud-.+|platform-[0-9]+",
         container="rclone|barman-cloud|plugin-barman-cloud",
         logs=['{namespace="mainbus-backup"}', '{namespace="cnpg-system", container="barman-cloud"}',
               '{namespace="mainbus-db", container="plugin-barman-cloud"}'],
         jobs=["mainbus-backup/backup-gateway"], health=[backup_health], tags=["backup"]),
    Comp("vaultwarden", "Vaultwarden",
         "Vaultwarden (platform/vaultwarden). Vaultwarden has no metrics (none in 1.37.4), so requests, errors and "
         "latency come from Traefik, failed sign-ins from its logs, the rest from kube-state-metrics and cAdvisor. "
         "Written for MainBus (scripts/dashboard-components.py).",
         ns="mainbus-vaultwarden", logs=['{namespace="mainbus-vaultwarden"}'],
         service="mainbus-vaultwarden-vaultwarden-http@kubernetes", pvc=".+", health=[vaultwarden_health],
         tags=["vaultwarden"]),
    Comp("wg-portal", "VPN (wg-portal)",
         "The VPN (platform/wg-portal) and the hourly vpn-leavers job (platform/vpn-leavers). wg-portal's own "
         "metrics (PodMonitor wg-portal) name people and peers, so the scrape drops those labels and no panel "
         "shows one peer: how many are connected and when the newest handshake was. The WireGuard interface's "
         "traffic comes from cAdvisor (all peers together), the portal through Traefik, the rest from "
         "kube-state-metrics and the logs. Written for MainBus (scripts/dashboard-components.py).",
         ns="mainbus-vpn", logs=['{namespace="mainbus-vpn"}'], service="mainbus-vpn-wg-portal-http@kubernetes",
         jobs=["mainbus-vpn/wg-portal"], health=[vpn_health], tags=["vpn"]),
    Comp("cert-manager", "cert-manager",
         "cert-manager (platform/cert-manager) and the ClusterIssuer mainbus-ca (platform/mainbus-ca): "
         "certificates not ready and expiring, the issuer, the controllers (ServiceMonitor cert-manager), its pods "
         "and logs. Written for MainBus (scripts/dashboard-components.py).",
         ns="cert-manager", logs=['{namespace="cert-manager"}'], jobs=["cert-manager"],
         health=[certmanager_health], tags=["cert-manager"]),
    Comp("flux", "Flux",
         "Flux (platform/flux): every Kustomization's, HelmRelease's and source's state from the Flux Operator "
         "(flux_resource_info, ServiceMonitor flux-operator), the operator's reconciles, the controllers' pods "
         "and logs. Written for MainBus (scripts/dashboard-components.py).",
         ns="flux-system", logs=['{namespace="flux-system"}'], jobs=["flux-operator"], health=[flux_health],
         tags=["flux"]),
    Comp("cnpg", "Database operator (CloudNativePG)",
         "The CloudNativePG operator (platform/cnpg): reconciles, errors, queues and its webhook "
         "(PodMonitor cnpg-system/cloudnative-pg), its pod and logs. The platform database itself has its own "
         "dashboard (db.json). Written for MainBus (scripts/dashboard-components.py).",
         ns="cnpg-system", pod="cloudnative-pg-.+", container="manager",
         logs=['{namespace="cnpg-system", container="manager"}'], jobs=["cnpg-system/cloudnative-pg"],
         health=[cnpg_health], tags=["cnpg"]),
    Comp("loki", "Loki",
         "Loki (platform/monitoring-logs): what it receives, push and query latency, errors, streams, what Alloy "
         "drops on the way (ServiceMonitor of the chart, and Alloy's own), its pod, volume and logs. Written for "
         "MainBus (scripts/dashboard-components.py).",
         ns="mainbus-monitoring", pod="loki-[0-9]+", container="loki",
         logs=['{namespace="mainbus-monitoring", app="loki"}'], jobs=["mainbus-monitoring/loki"], pvc="storage-loki-.+",
         health=[loki_health], tags=["loki"]),
    Comp("alloy", "Alloy",
         "Grafana Alloy (platform/monitoring-collector), the only collector: samples to Prometheus, log entries "
         "to Loki, what it drops and its components' health (the chart's ServiceMonitor), its pods and logs. "
         "Written for MainBus (scripts/dashboard-components.py).",
         ns="mainbus-monitoring", pod="alloy-.+", logs=['{namespace="mainbus-monitoring", app="alloy"}'],
         jobs=["alloy"], health=[alloy_health], tags=["alloy"]),
    Comp("prometheus", "Prometheus and Alertmanager",
         "The metrics side of monitoring (platform/monitoring-metrics, platform/monitoring-alerts): alerts firing, "
         "notifications, rule failures, Prometheus's series, storage and remote write, the Prometheus Operator, "
         "kube-state-metrics (the chart's ServiceMonitors), their pods, volumes and logs. Written for MainBus "
         "(scripts/dashboard-components.py).",
         ns="mainbus-monitoring",
         pod="prometheus-monitoring-prometheus-.+|alertmanager-monitoring-alertmanager-.+|monitoring-operator-.+|"
             "kube-state-metrics-.+",
         logs=['{namespace="mainbus-monitoring", app=~"prometheus|alertmanager|kube-prometheus-stack-prometheus-'
               'operator|kube-state-metrics"}'],
         jobs=["monitoring-prometheus", "monitoring-alertmanager", "monitoring-operator", "kube-state-metrics"],
         pvc="prometheus-.+|alertmanager-.+", health=[prometheus_health], tags=["prometheus"]),
    Comp("grafana", "Grafana",
         "Grafana itself (platform/monitoring-metrics): requests, latency of panels and pages, its database pool "
         "(the chart's ServiceMonitor), its pods with the dashboard sidecars, and its logs. Written for MainBus "
         "(scripts/dashboard-components.py).",
         ns="mainbus-monitoring", pod="grafana-.+", logs=['{namespace="mainbus-monitoring", app="grafana"}'],
         service="mainbus-monitoring-grafana-80@kubernetes", jobs=["grafana"], health=[grafana_health],
         tags=["grafana"]),
    Comp("mail-relay", "Mail Relay",
         "The Mail Relay (platform/mail-relay, Postfix). It has no metrics (the chart's exporter is unpinned and "
         "off: platform/monitoring-coverage.yaml), so deliveries and rejections are counted from its logs, the rest "
         "comes from kube-state-metrics and cAdvisor. Written for MainBus (scripts/dashboard-components.py).",
         ns="mainbus-mail-relay", logs=['{namespace="mainbus-mail-relay"}'],
         errors="(?i)(error|fatal|panic|warning|reject|status=(deferred|bounced))", pvc=".+",
         health=[mail_health], tags=["mail-relay"]),
    Comp("headlamp", "Headlamp",
         "Headlamp, the cluster UI (platform/headlamp). Not scraped (its metrics share the port its Ingress "
         "publishes: platform/monitoring-coverage.yaml), so requests come from Traefik, the rest from "
         "kube-state-metrics, cAdvisor and its logs. Written for MainBus (scripts/dashboard-components.py).",
         ns="mainbus-headlamp", logs=['{namespace="mainbus-headlamp"}'],
         service="mainbus-headlamp-headlamp-80@kubernetes", tags=["headlamp"]),
    Comp("customers", "Customer namespaces",
         "The customer layer (platform/customer-namespaces): quota use, pods, restarts, volumes and Traefik "
         "traffic per c-* namespace, and the logs of the customer repository's sync (kustomize-controller lines "
         "naming a c- namespace). Written for MainBus (scripts/dashboard-components.py).",
         ns="c-.+", logs=['{namespace="flux-system", app="kustomize-controller"} |= "c-"'],
         health=[customers_health], tags=["customers"]),
]

# <<< The components <<<


def render(c):
    return json.dumps(build(c), indent=1, ensure_ascii=False) + "\n"


def rendered():
    """Every component dashboard: {file name: text}."""
    return {f"{c.stem}.json": render(c) for c in COMPONENTS}


def main():
    for name, text in rendered().items():
        (OUT / name).write_text(text)
        print(f"{(OUT / name).relative_to(ROOT)}: {len(text.encode())} bytes")


if __name__ == "__main__":
    main()
