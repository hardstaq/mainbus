"""scripts/cloudflare_ips.py on saved replies, offline. Part of mainbus test.

- Discord's egress rule (platform/monitoring-alerts/discord/kustomization.yaml)
  holds Cloudflare's IPv4 and IPv6 ranges, each a network once, and an etag.
- A reply equal to the file matches (exit 0); one with a network more and
  one less says which to add and remove (exit 1).
- A reply that is not success: true, or has an empty or missing list, or a
  network of the wrong family, is refused (exit 2): an outage must never
  read as "Cloudflare has no addresses".

The script asks the API only when run by hand; this test never does.
"""

import contextlib
import io
import json
import sys
import tempfile
from ipaddress import ip_network
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str((ROOT / "scripts/cloudflare_ips.py").parent))
import cloudflare_ips  # noqa: E402

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def reply(v4, v6, success=True, etag="0" * 32):
    return {"result": {"ipv4_cidrs": v4, "ipv6_cidrs": v6, "etag": etag}, "success": success,
            "errors": [], "messages": []}


def run(body):
    """(exit code, stdout) of the script on a saved reply."""
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "reply.json"
        f.write_text(json.dumps(body))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cloudflare_ips.main(["--response", str(f)])
    return code, out.getvalue() + err.getvalue()


have = cloudflare_ips.ranges()
nets = have["ipv4"] + have["ipv6"]
check(len(have["ipv4"]) > 0 and len(have["ipv6"]) > 0 and len(set(nets)) == len(nets)
      and all(str(ip_network(n)) == n for n in nets),
      f"Discord's egress holds Cloudflare's IPv4 and IPv6 ranges, each a network once "
      f"({len(have['ipv4'])} and {len(have['ipv6'])})")
check(have["etag"] is not None, f"Discord's egress names the etag of the reply it was taken from ({have['etag']})")

code, out = run(reply(have["ipv4"], have["ipv6"], etag=have["etag"]))
check(code == 0 and "matches" in out, f"a reply equal to the file matches ({code}: {out.strip()})")

code, out = run(reply(have["ipv4"][1:] + ["192.0.2.0/24"], have["ipv6"]))
check(code == 1 and "add    192.0.2.0/24" in out and f"remove {have['ipv4'][0]}" in out,
      f"a changed reply says what to add and what to remove ({code}: {out.strip()})")

for label, body in (("success false", reply(have["ipv4"], have["ipv6"], success=False)),
                    ("no success", {"result": reply(have["ipv4"], have["ipv6"])["result"]}),
                    ("an empty IPv4 list", reply([], have["ipv6"])),
                    ("an empty IPv6 list", reply(have["ipv4"], [])),
                    ("no IPv4 list", {"result": {"ipv6_cidrs": have["ipv6"]}, "success": True}),
                    ("an IPv6 network in the IPv4 list", reply(have["ipv4"] + ["2400:cb00::/32"], have["ipv6"])),
                    ("not a network", reply(have["ipv4"] + ["cloudflare"], have["ipv6"])),
                    ("no result", {"success": True}),
                    ("not an object", [])):
    code, out = run(body)
    check(code == 2 and "refused" in out, f"a reply with {label} is refused ({code}: {out.strip()})")

print(f"\n{len(failures)} failed" if failures else "\nall ok")
sys.exit(1 if failures else 0)
