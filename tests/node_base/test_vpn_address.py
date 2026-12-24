"""The servers' VPN address reconcile (ansible/roles/node_base/files/
mainbus-vpn-address.sh, ADR-0038 "Addresses") against the stub Hetzner API
(tests/hcloud_stub). Part of mainbus test (SUITE=node_base).

Runs the real script with bash, the real curl and jq, its etcd check
(mainbus-etcd-health.sh) against a local stand-in for etcd's /health, a
stub systemctl (keepalived active or not) and a curl wrapper that records
every command line. Checks: it assigns once and skips when this server
holds the address; it calls nothing when not MASTER, when keepalived is not
running, or when /health fails or times out; a 5xx, a 429 or no answer
fails the run with reconcile_ok 0 and the next run assigns; a missing token
file fails without a call; a holder changed by hand is taken back; a
Floating IP whose address is not provider.yml's is never moved; and the
token is in no command line, output or metrics file, and reaches the API
only as the Authorization header.
"""

import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "ansible/roles/node_base/files"
sys.path.insert(0, str(ROOT / "tests/hcloud_stub"))
from server import Stub  # noqa: E402

NAME = "mainbus-hcloud-sample-vpn"
ADDRESS = "203.0.113.20"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class Etcd:
    """etcd's /health as RKE2's member answers it: healthy, 503 without a
    leader, or late (a member cut off from its quorum)."""

    def __init__(self):
        self.mode = "healthy"
        etcd = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if etcd.mode == "late":
                    time.sleep(5)
                if etcd.mode == "noleader":
                    body, status = b'{"health":"false","reason":"RAFT NO LEADER"}', 503
                else:
                    body, status = b'{"health":"true","reason":""}', 200
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/health"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


token = secrets.token_hex(32)
stub = Stub(token).start()
etcd = Etcd()
tmp = Path(tempfile.mkdtemp(prefix="vpn-address-"))
bin_dir, run_dir = tmp / "bin", tmp / "run"
bin_dir.mkdir()
argv_log = tmp / "curl-argv"
(bin_dir / "systemctl").write_text(f"""#!/bin/sh
# is-active --quiet <unit>: as the test sets it.
[ "$1" = is-active ] && [ -e "{tmp}/keepalived-active" ] && exit 0
exit 3
""")
real_curl = shutil.which("curl")
(bin_dir / "curl").write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> "{argv_log}"
exec {real_curl} "$@"
""")
for f in bin_dir.iterdir():
    f.chmod(0o755)
token_file = tmp / "hcloud-failover.token"
textfile = tmp / "mainbus-vpn-address.prom"
metadata = tmp / "instance-id"
health = tmp / "etcd-health"
shutil.copy(FILES / "mainbus-etcd-health.sh", health)
health.chmod(0o755)


def conf(endpoint=None, address=ADDRESS):
    path = tmp / "vpn-address.conf"
    path.write_text(f"""MAINBUS_HCLOUD_ENDPOINT={endpoint or stub.url}
MAINBUS_VPN_FLOATING_IP={NAME}
MAINBUS_VPN_ADDRESS={address}
MAINBUS_ETCD_HEALTH_URL={etcd.url}
MAINBUS_ETCD_HEALTH={health}
MAINBUS_METADATA_URL=file://{metadata}
MAINBUS_TOKEN_FILE={token_file}
MAINBUS_TEXTFILE={textfile}
MAINBUS_RUN_DIR={run_dir}
MAINBUS_KEEPALIVED_UNIT=keepalived.service
""")
    return path


outputs = []


def run(state="MASTER", active=True, conf_path=None):
    """One reconcile; returns (exit code, new API requests, metrics, seconds)."""
    run_dir.mkdir(exist_ok=True)
    (run_dir / "vrrp-state").write_text(state + "\n")
    marker = tmp / "keepalived-active"
    if active:
        marker.touch()
    elif marker.exists():
        marker.unlink()
    before = len(stub.log)
    start = time.monotonic()
    r = subprocess.run(["bash", str(FILES / "mainbus-vpn-address.sh"), str(conf_path or conf())],
                       capture_output=True, text=True, timeout=60,
                       env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "LANG": "C"})
    took = time.monotonic() - start
    outputs.append(r.stdout + r.stderr)
    metrics = {}
    if textfile.exists():
        for line in textfile.read_text().splitlines():
            if line and not line.startswith("#"):
                k, v = line.split()
                metrics[k] = int(v)
    return r.returncode, stub.log[before:], metrics, took, (r.stdout + r.stderr).strip()


def calls(log):
    return [f"{e['method']} {e['path']}" for e in log]


ok = {"mainbus_vpn_address_held": 1, "mainbus_vpn_address_reconcile_ok": 1}
skipped = {"mainbus_vpn_address_held": 0, "mainbus_vpn_address_reconcile_ok": 1}
failed = {"mainbus_vpn_address_held": 0, "mainbus_vpn_address_reconcile_ok": 0}

me = stub.seed("servers", "mainbus-node-1", {"mainbus/env": "hcloud-sample"})
other = stub.seed("servers", "mainbus-node-2", {"mainbus/env": "hcloud-sample"})
fip = stub.seed("floating_ips", NAME, {"mainbus/env": "hcloud-sample"}, ip=ADDRESS, server=other["id"])
metadata.write_text(f"{me['id']}")
token_file.write_text(token + "\n")
token_file.chmod(0o400)
assign = f"POST /v1/floating_ips/{fip['id']}/actions/assign"
get = "GET /v1/floating_ips"

try:
    # >>> Who reconciles >>>
    code, log, m, _, out = run(state="BACKUP")
    check(code == 0 and log == [] and m == skipped, f"BACKUP: no API call, held 0, ok 1 ({code} {calls(log)} {m})")
    code, log, m, _, out = run(state="FAULT")
    check(code == 0 and log == [] and m == skipped, f"FAULT: no API call ({code} {calls(log)} {m})")
    code, log, m, _, out = run(state="MASTER", active=False)
    check(code == 0 and log == [] and m == skipped,
          f"MASTER in the state file but keepalived not running: no API call ({code} {calls(log)} {m})")
    etcd.mode = "noleader"
    code, log, m, _, out = run()
    check(code == 0 and log == [] and m == skipped and "not healthy" in out,
          f"MASTER with /health 503 (no leader): no API call ({code} {calls(log)} {m} {out})")
    etcd.mode = "late"
    code, log, m, took, out = run()
    check(code == 0 and log == [] and m == skipped and took < 4.5,
          f"MASTER with /health late (cut off from quorum): no API call, given up after 2 s ({took:.1f} s)")
    etcd.mode = "healthy"
    check(fip["server"] == other["id"], "nothing moved the address so far")

    # >>> Assign, then keep >>>
    code, log, m, _, out = run()
    check(code == 0 and calls(log) == [get, assign] and fip["server"] == me["id"] and m == ok,
          f"MASTER, held by another server: one GET, one assign to this server ({code} {calls(log)} {m} {out})")
    check(log[0]["query"].get("name") in (NAME, [NAME]), f"the GET asks for the Floating IP by name ({log[0]['query']})")
    check(log[1]["body"] == {"server": me["id"]}, f"the assign names this server ({log[1]['body']})")
    check(all(e["token"] == "write" for e in log), "every call carries the failover token as its Authorization")
    code, log, m, _, out = run()
    check(code == 0 and calls(log) == [get] and m == ok,
          f"already the holder: one GET, no assign ({code} {calls(log)} {m})")

    # >>> Failures end the run, the next one assigns >>>
    fip["server"] = other["id"]
    stub.server_error(1, 503)
    code, log, m, _, out = run()
    check(code == 1 and calls(log) == [get] and m == failed and "503" in out,
          f"a 503 fails the run, reconcile_ok 0 ({code} {calls(log)} {m} {out})")
    stub.rate_limit(1)
    code, log, m, _, out = run()
    check(code == 1 and calls(log) == [get] and m == failed and "429" in out,
          f"a 429 fails the run, with no wait for RateLimit-Reset ({code} {calls(log)} {m} {out})")
    stub.fail[f"POST /floating_ips/{fip['id']}/actions/assign"] = (503, "unavailable")
    code, log, m, _, out = run()
    check(code == 1 and calls(log) == [get, assign] and fip["server"] == other["id"] and m == failed,
          f"a 503 on the assign fails the run ({code} {calls(log)} {m} {out})")
    code, log, m, _, out = run()
    check(code == 0 and calls(log) == [get, assign] and fip["server"] == me["id"] and m == ok,
          f"the next run after the failures assigns ({code} {calls(log)} {m} {out})")

    # >>> A holder changed by hand, or no holder >>>
    fip["server"] = other["id"]
    code, log, m, _, out = run()
    check(code == 0 and calls(log) == [get, assign] and fip["server"] == me["id"],
          f"a holder changed by hand is taken back ({calls(log)})")
    fip["server"] = None
    code, log, m, _, out = run()
    check(code == 0 and calls(log) == [get, assign] and fip["server"] == me["id"],
          f"an unassigned address is assigned ({calls(log)})")

    # >>> Refusals >>>
    fip["server"] = other["id"]
    code, log, m, _, out = run(conf_path=conf(address="203.0.113.99"))
    check(code == 1 and calls(log) == [get] and fip["server"] == other["id"] and m == failed
          and "not moving it" in out,
          f"a Floating IP that is not provider.yml's address is never moved ({calls(log)} {out})")
    token_file.chmod(0o600)
    token_file.unlink()
    code, log, m, _, out = run()
    check(code == 1 and log == [] and m == failed and "no failover token" in out,
          f"a missing token file fails the run with no call ({code} {calls(log)} {out})")
    token_file.write_text(token)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed = f"http://127.0.0.1:{s.getsockname()[1]}/v1"
    s.close()
    code, log, m, _, out = run(conf_path=conf(endpoint=closed))
    check(code == 1 and m == failed and "no answer" in out and "curl: (7)" in out,
          f"no answer from the API fails the run ({code} {m} {out})")
    code, log, m, _, out = run(conf_path=conf(endpoint="http://api.example.com/v1"))
    check(code == 1 and log == [] and m == failed,
          f"plain http to anything but the loopback is refused before the token is sent ({code} {out})")
    code, log, m, _, out = run()
    check(code == 0 and fip["server"] == me["id"], f"with the token back, the run assigns again ({code} {out})")

    # >>> The token stays secret >>>
    seen = argv_log.read_text() + "".join(outputs) + textfile.read_text()
    check(token not in seen, "the token is in no curl command line, no output and not in the metrics file")
    check(argv_log.read_text().count("--config -") >= 1, "curl reads the token from stdin (--config -)")
finally:
    stub.stop()
    etcd.server.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{len(failures)} failed" if failures else "\nall ok")
sys.exit(1 if failures else 0)
