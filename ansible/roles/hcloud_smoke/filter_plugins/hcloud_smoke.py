"""Judgements of mainbus hcloud-smoke and hcloud-sweep, as filters (pure
functions of the API's answers, no Ansible state)."""

from __future__ import annotations

import math


def hcloud_orderable_types(server_types, location):
    """x86 server types orderable in location now, cheapest first:
    [{name, hourly}] with the net hourly price in EUR. Orderable means not
    deprecated, listed for the location with available true, and priced
    there (GET /server_types: locations[].available, prices[])."""
    out = []
    for t in server_types or []:
        if t.get("architecture") != "x86" or t.get("deprecation"):
            continue
        where = [loc for loc in t.get("locations") or [] if loc.get("name") == location]
        if not where or not where[0].get("available", False) or where[0].get("deprecation"):
            continue
        prices = [p for p in t.get("prices") or [] if p.get("location") == location]
        if not prices:
            continue
        out.append({"name": t["name"], "hourly": float(prices[0]["price_hourly"]["net"])})
    return sorted(out, key=lambda x: (x["hourly"], x["name"]))


def hcloud_smoke_owned(labels, env, run=None):
    """True when labels mark a resource as a smoke resource of env (and of
    that run, when run is given). Nothing else is ever deleted."""
    labels = labels or {}
    if labels.get("mainbus/env") != env or "mainbus/smoke" not in labels:
        return False
    return run is None or labels.get("mainbus/smoke") == run


def hcloud_smoke_split(results, env, run=None):
    """From the listings of a delete pass (one loop result per kind, the
    kind in hcloud_smoke_kind, the answer in json[<kind>]): what may be
    deleted, and what is refused because its labels do not say it is a
    smoke resource of env (and run). The listing asked for those labels
    already; this is the second guard, against an API (or a stub) that
    answers more than it was asked."""
    delete, refused = [], []
    for r in results or []:
        kind = r["hcloud_smoke_kind"]
        for obj in (r.get("json") or {}).get(kind) or []:
            entry = {"kind": kind, "id": obj["id"], "name": obj.get("name") or obj.get("ip") or "",
                     "labels": obj.get("labels") or {}}
            (delete if hcloud_smoke_owned(entry["labels"], env, run) else refused).append(entry)
    return {"delete": delete, "refused": refused}


def hcloud_ipv4_hourly(pricing, location):
    """Net hourly EUR of a Primary IPv4 in location (GET /pricing), 0.0 if
    the answer has none."""
    for entry in (pricing or {}).get("primary_ips") or []:
        if entry.get("type") != "ipv4":
            continue
        for p in entry.get("prices") or []:
            if p.get("location") == location:
                return float(p["price_hourly"]["net"])
    return 0.0


def hcloud_started_hours(seconds):
    """Hetzner bills every started hour of a server (docs.hetzner.com,
    cloud/billing/faq: "We always round up the hourly usage")."""
    return max(1, math.ceil(float(seconds) / 3600))


class FilterModule:
    def filters(self):
        return {
            "hcloud_orderable_types": hcloud_orderable_types,
            "hcloud_smoke_owned": hcloud_smoke_owned,
            "hcloud_smoke_split": hcloud_smoke_split,
            "hcloud_ipv4_hourly": hcloud_ipv4_hourly,
            "hcloud_started_hours": hcloud_started_hours,
        }
