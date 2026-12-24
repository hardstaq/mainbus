#!/usr/bin/env python3
"""Compare Alertmanager's egress to Discord with Cloudflare's published ranges.

Run by hand, never by mainbus test or a timer
(https://docs.hardstaq.com/mainbus/alerts.html#network-path). discord.com is
behind Cloudflare, so the Discord receiver's egress rule
(platform/monitoring-alerts/discord/kustomization.yaml, the one copy of the list
in MainBus) allows TCP 443 to Cloudflare's ranges. Cloudflare changes them
rarely (four times in nine years); this script says whether they still match:

    uv run python scripts/cloudflare_ips.py                  # asks the API
    uv run python scripts/cloudflare_ips.py --response f.json  # a saved reply

It fetches https://api.cloudflare.com/client/v4/ips, refuses a reply that
is not success: true or has an empty IPv4 or IPv6 list (an outage must
never read as "Cloudflare has no addresses"), and prints the networks to
add and to remove and the reply's etag next to the file's. It changes
nothing: a difference is edited into that file by hand, with the new etag
and date in its comment, and reaches the clusters like any other change.

Exit 0 when they match, 1 when they differ, 2 when the reply is refused.
"""

import argparse
import json
import re
import sys
import urllib.request
from ipaddress import ip_network
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
EGRESS = ROOT / "platform/monitoring-alerts/discord/kustomization.yaml"
API = "https://api.cloudflare.com/client/v4/ips"
ETAG = re.compile(r"\betag ([0-9a-f]{32})\b")


def ranges(path=EGRESS):
    """{"ipv4": [...], "ipv6": [...], "etag": str or None} of the egress
    rule in path (a Component whose JSON patch appends one rule), in the
    file's order."""
    text = Path(path).read_text()
    ops = [op for p in (yaml.safe_load(text) or {}).get("patches") or [] for op in yaml.safe_load(p["patch"])]
    rule = next(op["value"] for op in ops if op.get("op") == "add" and op.get("path") == "/spec/egress/-")
    nets = [str(p["ipBlock"]["cidr"]) for p in rule["to"]]
    m = ETAG.search(text)
    return {"ipv4": [n for n in nets if ip_network(n).version == 4],
            "ipv6": [n for n in nets if ip_network(n).version == 6],
            "etag": m.group(1) if m else None}


def judge(reply):
    """Cloudflare's reply as {"ipv4": [...], "ipv6": [...], "etag": str},
    or ValueError when it cannot be trusted: not success: true, a missing
    or empty list, or something in it that is not a network of its family."""
    if not isinstance(reply, dict) or reply.get("success") is not True:
        raise ValueError("the reply is not success: true")
    result = reply.get("result")
    if not isinstance(result, dict):
        raise ValueError("the reply has no result")
    out = {"etag": str(result.get("etag") or "")}
    for key, family, version in (("ipv4_cidrs", "ipv4", 4), ("ipv6_cidrs", "ipv6", 6)):
        nets = result.get(key)
        if not isinstance(nets, list) or not nets:
            raise ValueError(f"the reply's {key} is empty or missing")
        for n in nets:
            try:
                ok = ip_network(str(n)).version == version
            except ValueError:
                ok = False
            if not ok:
                raise ValueError(f"the reply's {key} holds {n!r}, not an IPv{version} network")
        out[family] = [str(n) for n in nets]
    return out


def differences(have, want):
    """Lines saying what to add to and remove from have to match want."""
    lines = []
    for family in ("ipv4", "ipv6"):
        lines += [f"add    {n}" for n in want[family] if n not in have[family]]
        lines += [f"remove {n}" for n in have[family] if n not in want[family]]
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--response", help="a saved reply of the API instead of asking it")
    ap.add_argument("--egress", default=str(EGRESS), help="the egress rule to compare (default: Discord's)")
    args = ap.parse_args(argv)
    try:
        if args.response:
            reply = json.loads(Path(args.response).read_text())
        else:
            req = urllib.request.Request(API, headers={"User-Agent": "cloudflare-ips-check"})
            with urllib.request.urlopen(req, timeout=30) as r:
                reply = json.load(r)
        want = judge(reply)
    except (OSError, ValueError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    have = ranges(args.egress)
    lines = differences(have, want)
    print(f"file etag {have['etag']}, Cloudflare's {want['etag']}")
    if not lines:
        print(f"{Path(args.egress).relative_to(ROOT) if Path(args.egress).is_relative_to(ROOT) else args.egress}"
              f" matches Cloudflare's {len(want['ipv4'])} IPv4 and {len(want['ipv6'])} IPv6 ranges")
        return 0
    print("\n".join(lines))
    return 1


if __name__ == "__main__":
    sys.exit(main())
