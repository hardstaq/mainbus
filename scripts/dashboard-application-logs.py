#!/usr/bin/env python3
"""Writes the dashboard "Application logs", platform/monitoring-metrics/dashboards/application-logs.json.

    uv run python scripts/dashboard-application-logs.py

The plain entry point to the logs for people who do not write LogQL
(https://docs.hardstaq.com/mainbus/customer-manual.html#looking-at-logs): pick a
namespace, a container and a pod from lists, type a word to find, and read the
lines; above them, how many lines per level. The customers' namespaces (c-*)
are what the lists hold by default; the scope variable adds the platform's own.
Every Viewer reads every namespace's logs (one Loki tenant, one Grafana
organisation): the scope is a convenience that keeps a developer's lists short,
not a boundary.

Our own, not vendored. Written from this file so a panel is reviewed as a
query, not as JSON; mainbus test (tests/render/validate.py) fails when the
committed JSON differs from what render() returns, so run this after
changing it and commit both.

Where each variable's values come from:

- scope: two fixed choices (customer applications, c-.+; everything, .+).
- namespace: Loki's label values of the scope (a stream label).
- container: Loki's label values within the namespaces (a stream label).
- pod: Prometheus' kube_pod_info, because Loki holds the pod name as
  structured metadata (platform/monitoring-collector/config.alloy), which
  its label API does not list. The query filters on it (| pod=~...).
- search: a text box; the lines that contain the text, as typed and case
  sensitive (|=), not a regular expression, so a "(" does not break the query.

"All" in pod and container means no filter (".+"), so a pod that is gone
from Prometheus but still in Loki is not hidden; "All" in namespace means
every namespace of the scope.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "platform/monitoring-metrics/dashboards/application-logs.json"
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}

CUSTOMERS = ("Customer applications", "c-.+")
EVERYTHING = ("Everything, the platform's namespaces too", ".+")

# One query, every panel: the selector from the lists, the text to find, the
# pod (structured metadata, a filter after the line filter).
SELECTOR = '{namespace=~"$namespace", container=~"$container"} |= "$search" | pod=~"$pod"'

LEVEL_COLORS = {"error": "red", "warn": "orange", "info": "blue", "debug": "purple", "unknown": "gray"}

HOWTO = (
    "Choose a **Scope**, then the **Namespace**, **Container** and **Pod** (leave a list on All for no filter), "
    "and type a word in **Search** to see only the lines that contain it (as typed, upper and lower case "
    "count). The top graph counts the lines per level; the list below shows the newest lines first, each "
    "starting with its pod and container. Click a line for its details. Widen the time range at the top right "
    "to look further back (the logs are kept for the time the installation is set to; at most 7 days in the lab).\n\n"
    "Everybody who can open Grafana can read every namespace's logs, production included: do not print passwords "
    "or personal data in your application's logs. Write a LogQL query yourself in Explore (the compass in the menu) "
    "when this is not enough."
)


def custom_var(name, label, choices):
    """A custom variable of (text, value) choices, the first selected."""
    return {"name": name, "label": label, "type": "custom", "multi": False, "includeAll": False,
            "query": ",".join(f"{t} : {v}" for t, v in choices),
            "current": {"text": choices[0][0], "value": choices[0][1], "selected": True},
            "options": [{"text": t, "value": v, "selected": i == 0} for i, (t, v) in enumerate(choices)]}


def loki_label_var(name, label, stream, what):
    return {"name": name, "label": label, "description": what, "type": "query", "datasource": dict(LOKI),
            "definition": f"label_values({stream},{name})",
            "query": {"label": name, "refId": "LokiVariableQueryEditor-VariableQuery", "stream": stream, "type": 1},
            "refresh": 2, "sort": 1, "multi": True, "includeAll": True, "current": {"text": "All", "value": "$__all"},
            **({"allValue": ".+"} if name != "namespace" else {})}


def pod_var():
    query = 'label_values(kube_pod_info{namespace=~"$namespace"},pod)'
    return {"name": "pod", "label": "Pod", "description": "The pods Prometheus knows in those namespaces (kube-state-metrics).",
            "type": "query", "datasource": dict(PROM), "definition": query,
            "query": {"query": query, "refId": "PrometheusVariableQueryEditor-VariableQuery", "qryType": 1},
            "refresh": 2, "sort": 1, "multi": True, "includeAll": True, "allValue": ".+",
            "current": {"text": "All", "value": "$__all"}}


def search_var():
    return {"name": "search", "label": "Search", "description": "Lines containing this text, as typed (case sensitive).",
            "type": "textbox", "query": "", "current": {"text": "", "value": ""},
            "options": [{"selected": True, "text": "", "value": ""}]}


def variables():
    return [
        custom_var("scope", "Scope", [CUSTOMERS, EVERYTHING]),
        loki_label_var("namespace", "Namespace", '{namespace=~"$scope"}', "The namespaces of the scope that have logs in the time range."),
        loki_label_var("container", "Container", '{namespace=~"$namespace"}', "The containers of those namespaces."),
        pod_var(),
        search_var(),
    ]


def howto():
    return {"id": 1, "type": "text", "title": "How to use this", "gridPos": {"h": 5, "w": 24, "x": 0, "y": 0},
            "options": {"mode": "markdown", "content": HOWTO}}


def per_level():
    expr = f"sum by (detected_level) (count_over_time({SELECTOR} [$__auto]))"
    return {
        "id": 2, "type": "timeseries", "title": "Lines per level",
        "description": "How many lines each level has in the selection, per interval. The level is the one Loki "
                       "detects in the line (error, warn, info, debug, unknown when the line names none).",
        "datasource": dict(LOKI), "gridPos": {"h": 7, "w": 24, "x": 0, "y": 5},
        "targets": [{"refId": "A", "datasource": dict(LOKI), "expr": expr, "legendFormat": "{{detected_level}}",
                     "queryType": "range"}],
        "fieldConfig": {
            "defaults": {"unit": "short", "min": 0, "noValue": "No lines",
                         "custom": {"drawStyle": "bars", "lineWidth": 1, "fillOpacity": 60, "showPoints": "never",
                                    "stacking": {"mode": "normal", "group": "A"}}},
            "overrides": [{"matcher": {"id": "byName", "options": lvl},
                           "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]}
                          for lvl, color in LEVEL_COLORS.items()]},
        "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                    "tooltip": {"mode": "multi", "sort": "desc"}},
    }


def log_lines():
    # The pod and the container in front of every line: the pod is not a
    # label, so the log panel would not show it otherwise.
    expr = f'{SELECTOR} | line_format "{{{{.pod}}}} {{{{.container}}}} {{{{__line__}}}}"'
    return {
        "id": 3, "type": "logs", "title": "Lines",
        "description": "The newest lines of the selection (at most 500), each starting with its pod and container.",
        "datasource": dict(LOKI), "gridPos": {"h": 18, "w": 24, "x": 0, "y": 12},
        "targets": [{"refId": "A", "datasource": dict(LOKI), "expr": expr, "queryType": "range", "maxLines": 500}],
        "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending", "enableLogDetails": True,
                    "dedupStrategy": "none", "prettifyLogMessage": False, "showCommonLabels": False,
                    "showLabels": False},
    }


def build():
    return {
        "title": "Application logs",
        "uid": "mainbus-application-logs",
        "description": "The logs of the applications, for people who do not write LogQL: pick a namespace, a "
                       "container and a pod, search for a word, read the lines and how many there are per level. "
                       "Customer namespaces by default, the platform's on request. Written for MainBus "
                       "(scripts/dashboard-application-logs.py).",
        "tags": ["mainbus", "logs", "customers"],
        "editable": False,
        "schemaVersion": 41,
        "graphTooltip": 1,
        "time": {"from": "now-1h", "to": "now"},
        "refresh": "1m",
        "timezone": "utc",
        "templating": {"list": variables()},
        "annotations": {"list": [{"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                                  "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
                                  "name": "Annotations & Alerts", "type": "dashboard"}]},
        "links": [{"type": "dashboards", "tags": ["mainbus"], "asDropdown": True, "title": "MainBus",
                   "includeVars": False, "keepTime": True, "icon": "external link", "targetBlank": False}],
        "panels": [howto(), per_level(), log_lines()],
    }


def render():
    return json.dumps(build(), indent=1, ensure_ascii=False) + "\n"


def main():
    OUT.write_text(render())
    print(f"{OUT.relative_to(ROOT)}: {OUT.stat().st_size} bytes")


if __name__ == "__main__":
    main()
