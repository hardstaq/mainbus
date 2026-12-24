"""The nodes' VPN address reconcile on aws (ansible/roles/node_base/files/
mainbus-vpn-address-aws.sh, ADR-0046 "VPN address") against the tests'
local AWS (tests/aws_stub: moto behind the proxy that verifies every SigV4
signature, and its IMDSv2 stub). Part of mainbus test (suite node_base);
needs the aws-test group: uv run --group aws-test python
tests/node_base/test_vpn_address_aws.py. Nothing reaches AWS.

Runs the real script with bash and the real curl (its own --aws-sigv4),
its etcd check (mainbus-etcd-health.sh) against a local stand-in for etcd's
/health, a stub systemctl and a curl wrapper that records every command
line. moto holds the VPC, the node's interface and another node's, the
VPN's Elastic IP and a second one of the account; the IMDS stub hands out
the node role's temporary key. Checks: nothing is called when the node is
not MASTER, keepalived does not run, or /health fails or is late; as
MASTER it assigns the floating address and associates the Elastic IP once,
then only reads; a 503, throttling, a refusal or no answer fail the run
with reconcile_ok 0 and the next run completes; an association moved by
hand is taken back; another Elastic IP of the account is never touched;
plain http anywhere but the loopback is refused before any call; every
call is signed with the role's key and its session token, accepted by the
proxy and allowed by the node role's policy (policies.yml); and no key,
session token or metadata token is in a command line, the output or the
metrics file.
"""

import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "ansible/roles/node_base/files"
sys.path.insert(0, str(ROOT / "tests/aws_stub"))
import keys  # noqa: E402
from harness import Harness  # noqa: E402

import boto3  # noqa: E402  (aws-test group: the tests' seeding only)

ENV = "aws-sample"
REGION = "eu-central-1"
FLOATING = "10.0.1.10"
MAC = "0e:00:00:00:00:11"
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
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/health"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


h = Harness(env=ENV, account=keys.ACCOUNT).start()


# >>> What moto does not do (5.2.7): AssociateAddress ignores PrivateIpAddress
# and DescribeAddresses names the interface's primary address. AWS
# associates the address asked for [C, EC2 API reference, AssociateAddress],
# so the proxy's answers are amended here, test side only: the address of
# each association moto made is remembered and put back into
# DescribeAddresses while moto still names that interface. A moto
# difference to list with the harness's (tests/aws_stub/README.md). >>>
associated = {}
moto_forward = h._forward


def forward(method, path, query_string, headers, body):
    status, out, raw = moto_forward(method, path, query_string, headers, body)
    form = dict(parse_qsl(body.decode(errors="replace"), keep_blank_values=True)) if body else {}
    action = form.get("Action")
    if action == "AssociateAddress" and status == 200 and form.get("PrivateIpAddress"):
        associated[form["AllocationId"]] = (form["NetworkInterfaceId"], form["PrivateIpAddress"])
    if action == "DescribeAddresses" and status == 200:
        def amend(item):
            alloc = re.search(r"<allocationId>([^<]*)</allocationId>", item)
            eni_id = re.search(r"<networkInterfaceId>([^<]*)</networkInterfaceId>", item)
            if alloc and eni_id and associated.get(alloc.group(1), ("",))[0] == eni_id.group(1):
                item = re.sub(r"<privateIpAddress>[^<]*</privateIpAddress>",
                              f"<privateIpAddress>{associated[alloc.group(1)][1]}</privateIpAddress>", item)
            return item
        raw = re.sub(rb"<item>.*?</item>", lambda m: amend(m.group(0).decode()).encode(), raw, flags=re.S)
    return status, out, raw


h._forward = forward
# <<< moto <<<
etcd = Etcd()
tmp = Path(tempfile.mkdtemp(prefix="vpn-address-aws-"))
bin_dir, run_dir = tmp / "bin", tmp / "run"
bin_dir.mkdir()
argv_log = tmp / "curl-argv"
(bin_dir / "systemctl").write_text(f"""#!/bin/sh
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
textfile = tmp / "mainbus-vpn-address.prom"
health = tmp / "etcd-health"
shutil.copy(FILES / "mainbus-etcd-health.sh", health)
health.chmod(0o755)

# >>> Seeding, as mainbus reserve's stack would leave it >>>
ec2 = boto3.client("ec2", region_name=REGION, endpoint_url=h.url,
                   aws_access_key_id=keys.KEYS["cluster_write"][0],
                   aws_secret_access_key=keys.KEYS["cluster_write"][1])
env_tag = [{"Key": "mainbus/env", "Value": ENV}]
vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
subnet = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.1.0/24")["Subnet"]["SubnetId"]


def eni(ip, node):
    return ec2.create_network_interface(
        SubnetId=subnet, PrivateIpAddress=ip,
        TagSpecifications=[{"ResourceType": "network-interface",
                            "Tags": env_tag + [{"Key": "Name", "Value": f"mainbus-{ENV}-{node}"}]}],
    )["NetworkInterface"]["NetworkInterfaceId"]


mine, other = eni("10.0.1.11", "mainbus-node-1"), eni("10.0.1.12", "mainbus-node-2")
vpn = ec2.allocate_address(Domain="vpc", TagSpecifications=[
    {"ResourceType": "elastic-ip", "Tags": env_tag + [{"Key": "Name", "Value": f"mainbus-{ENV}-vpn"}]}])
ingress = ec2.allocate_address(Domain="vpc", TagSpecifications=[
    {"ResourceType": "elastic-ip", "Tags": env_tag + [{"Key": "Name", "Value": f"mainbus-{ENV}-ingress"}]}])
ec2.assign_private_ip_addresses(NetworkInterfaceId=other, PrivateIpAddresses=[FLOATING], AllowReassignment=True)
ec2.associate_address(AllocationId=vpn["AllocationId"], NetworkInterfaceId=other, PrivateIpAddress=FLOATING,
                      AllowReassociation=True)
# The other Elastic IP of the account: on the other node's primary address.
ec2.associate_address(AllocationId=ingress["AllocationId"], NetworkInterfaceId=other,
                      PrivateIpAddress="10.0.1.12", AllowReassociation=True)
h.imds_identity.update({"mac": MAC, "interface_id": mine, "region": REGION})
# <<< Seeding <<<


def association(alloc):
    a = ec2.describe_addresses(AllocationIds=[alloc])["Addresses"][0]
    return a.get("NetworkInterfaceId"), a.get("PrivateIpAddress")


def conf(endpoint=None, imds=None, allocation=None):
    path = tmp / "vpn-address.conf"
    path.write_text(f"""MAINBUS_AWS_REGION={REGION}
MAINBUS_EC2_ENDPOINT={endpoint or h.url}
MAINBUS_IMDS_ENDPOINT={imds or h.imds_url}
MAINBUS_VPN_ALLOCATION_ID={allocation or vpn["AllocationId"]}
MAINBUS_VPN_ADDRESS={FLOATING}
MAINBUS_ETCD_HEALTH_URL={etcd.url}
MAINBUS_ETCD_HEALTH={health}
MAINBUS_TEXTFILE={textfile}
MAINBUS_RUN_DIR={run_dir}
MAINBUS_KEEPALIVED_UNIT=keepalived.service
""")
    return path


outputs = []


def run(state="MASTER", active=True, conf_path=None):
    """One reconcile; returns (exit code, the new calls, metrics, seconds, output)."""
    run_dir.mkdir(exist_ok=True)
    (run_dir / "vrrp-state").write_text(state + "\n")
    marker = tmp / "keepalived-active"
    if active:
        marker.touch()
    elif marker.exists():
        marker.unlink()
    h.reset_log()
    start = time.monotonic()
    r = subprocess.run(["bash", str(FILES / "mainbus-vpn-address-aws.sh"), str(conf_path or conf())],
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
    with h.lock:
        log = list(h.log)
    every_log.extend(log)
    return r.returncode, log, metrics, took, (r.stdout + r.stderr).strip()


def calls(log):
    return [e["action"] for e in log]


every_log = []
ok = {"mainbus_vpn_address_held": 1, "mainbus_vpn_address_reconcile_ok": 1}
skipped = {"mainbus_vpn_address_held": 0, "mainbus_vpn_address_reconcile_ok": 1}
failed = {"mainbus_vpn_address_held": 0, "mainbus_vpn_address_reconcile_ok": 0}
take = ["DescribeAddresses", "DescribeNetworkInterfaces", "AssignPrivateIpAddresses", "AssociateAddress",
        "DescribeAddresses"]
ingress_before = association(ingress["AllocationId"])

try:
    # >>> Who reconciles >>>
    code, log, m, _, out = run(state="BACKUP")
    check(code == 0 and log == [] and m == skipped, f"BACKUP: no call, held 0, ok 1 ({code} {calls(log)} {m})")
    code, log, m, _, out = run(state="FAULT")
    check(code == 0 and log == [] and m == skipped, f"FAULT: no call ({code} {calls(log)} {m})")
    code, log, m, _, out = run(state="MASTER", active=False)
    check(code == 0 and log == [] and m == skipped,
          f"MASTER in the state file but keepalived not running: no call ({code} {calls(log)} {m})")
    etcd.mode = "noleader"
    code, log, m, _, out = run()
    check(code == 0 and log == [] and m == skipped and "not healthy" in out,
          f"MASTER with /health 503 (no leader): no call ({code} {calls(log)} {m} {out})")
    etcd.mode = "late"
    code, log, m, took, out = run()
    check(code == 0 and log == [] and m == skipped and took < 4.5,
          f"MASTER with /health late (cut off from quorum): no call, given up after 2 s ({took:.1f} s)")
    etcd.mode = "healthy"
    check(association(vpn["AllocationId"]) == (other, FLOATING), "nothing moved the address so far")

    # >>> Assign and associate, then only read >>>
    code, log, m, _, out = run()
    check(code == 0 and calls(log) == take and m == ok,
          f"MASTER, held by another node: describe, assign, associate, describe ({code} {calls(log)} {m} {out})")
    check(association(vpn["AllocationId"]) == (mine, FLOATING),
          f"AWS associates the VPN Elastic IP with the floating address on this node's interface "
          f"({association(vpn['AllocationId'])})")
    eni_ips = [p["PrivateIpAddress"] for p in
               ec2.describe_network_interfaces(NetworkInterfaceIds=[mine])["NetworkInterfaces"][0]["PrivateIpAddresses"]]
    check(FLOATING in eni_ips and "10.0.1.11" in eni_ips, f"the interface holds the floating address ({eni_ips})")
    code, log, m, _, out = run()
    check(code == 0 and calls(log) == ["DescribeAddresses"] and m == ok,
          f"already the holder: one DescribeAddresses, nothing else ({code} {calls(log)} {m})")

    # >>> Failures end the run, the next one completes >>>
    ec2.associate_address(AllocationId=vpn["AllocationId"], NetworkInterfaceId=other, PrivateIpAddress=FLOATING,
                          AllowReassociation=True)
    h.fail("ec2", "DescribeAddresses", 503, "Unavailable", 1)
    code, log, m, _, out = run()
    check(code == 1 and calls(log) == ["DescribeAddresses"] and m == failed and "503" in out,
          f"a 503 fails the run, reconcile_ok 0 ({code} {calls(log)} {m} {out})")
    h.fail("ec2", "DescribeAddresses", 503, "RequestLimitExceeded", 1)
    code, log, m, _, out = run()
    check(code == 1 and calls(log) == ["DescribeAddresses"] and m == failed and "throttles" in out,
          f"throttling fails the run, the next one retries ({code} {calls(log)} {m} {out})")
    h.fail("ec2", "AssociateAddress", 400, "RequestLimitExceeded", 1)
    code, log, m, _, out = run()
    check(code == 1 and calls(log) == ["DescribeAddresses", "DescribeNetworkInterfaces", "AssociateAddress"]
          and m == failed and "throttles" in out
          and association(vpn["AllocationId"]) == (other, FLOATING),
          f"throttling of the association fails the run ({code} {calls(log)} {m} {out})")
    h.fail("ec2", "AssociateAddress", 403, "UnauthorizedOperation", 1)
    code, log, m, _, out = run()
    check(code == 1 and m == failed and "refuses the role" in out,
          f"a refusal names the role and its policy ({code} {calls(log)} {out})")
    code, log, m, _, out = run()
    check(code == 0 and calls(log) == ["DescribeAddresses", "DescribeNetworkInterfaces", "AssociateAddress",
                                       "DescribeAddresses"]
          and association(vpn["AllocationId"]) == (mine, FLOATING) and m == ok,
          f"the next run after the failures associates, without assigning what the interface has "
          f"({code} {calls(log)} {m} {out})")

    # >>> An association moved by hand is taken back >>>
    ec2.assign_private_ip_addresses(NetworkInterfaceId=other, PrivateIpAddresses=[FLOATING], AllowReassignment=True)
    ec2.associate_address(AllocationId=vpn["AllocationId"], NetworkInterfaceId=other, PrivateIpAddress=FLOATING,
                          AllowReassociation=True)
    code, log, m, _, out = run()
    check(code == 0 and association(vpn["AllocationId"]) == (mine, FLOATING) and m == ok
          and calls(log)[-2:] == ["AssociateAddress", "DescribeAddresses"],
          f"an association moved by hand is taken back ({calls(log)} {out})")
    ec2.disassociate_address(AssociationId=ec2.describe_addresses(AllocationIds=[vpn["AllocationId"]])
                             ["Addresses"][0]["AssociationId"])
    code, log, m, _, out = run()
    check(code == 0 and association(vpn["AllocationId"]) == (mine, FLOATING) and m == ok,
          f"an Elastic IP associated with nothing is associated ({calls(log)} {out})")

    # >>> Never another allocation; refusals before any call >>>
    check(association(ingress["AllocationId"]) == ingress_before,
          f"the account's other Elastic IP is untouched ({association(ingress['AllocationId'])})")
    argv = argv_log.read_text()
    check(ingress["AllocationId"] not in argv and argv.count(vpn["AllocationId"]) >= 1,
          "every call names the VPN's allocation, never another")
    code, log, m, _, out = run(conf_path=conf(allocation="eipalloc-0123456789abcdef0"))
    check(code == 1 and calls(log) == ["DescribeAddresses"] and m == failed and "no Elastic IP" in out,
          f"an allocation AWS does not have is never created or moved ({code} {calls(log)} {out})")
    code, log, m, _, out = run(conf_path=conf(endpoint="http://ec2.eu-central-1.amazonaws.com"))
    check(code == 1 and log == [] and m == failed and "neither" in out,
          f"plain http to AWS is refused before the key is fetched ({code} {out})")
    code, log, m, _, out = run(conf_path=conf(endpoint="https://ec2.eu-central-1.example.com"))
    check(code == 1 and log == [] and m == failed, f"an endpoint outside amazonaws.com is refused ({code} {out})")
    code, log, m, _, out = run(conf_path=conf(endpoint="https://evil.example/.amazonaws.com"))
    check(code == 1 and log == [] and m == failed,
          f"a host outside amazonaws.com with amazonaws.com in its path is refused ({code} {out})")
    code, log, m, _, out = run(conf_path=conf(imds="http://169.254.169.253"))
    check(code == 1 and log == [] and m == failed, f"another metadata endpoint is refused ({code} {out})")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed = f"http://127.0.0.1:{s.getsockname()[1]}"
    s.close()
    code, log, m, _, out = run(conf_path=conf(endpoint=closed))
    check(code == 1 and m == failed and "no answer" in out, f"no answer from EC2 fails the run ({code} {m} {out})")
    code, log, m, _, out = run(conf_path=conf(imds=closed))
    check(code == 1 and log == [] and m == failed and "metadata service did not answer" in out,
          f"no metadata service fails the run with no call ({code} {out})")
    h.imds_identity["role"] = ""
    code, log, m, _, out = run()
    check(code == 1 and log == [] and m == failed and "no role" in out,
          f"an instance without its role fails the run with no call ({code} {out})")
    h.imds_identity["role"] = keys.user_name(ENV, "node")
    code, log, m, _, out = run()
    check(code == 0 and m == ok, f"with its role back the run holds the address ({code} {out})")

    # >>> Signed with the role's key, its policy, nothing leaked >>>
    signed = [e for e in every_log if e["action"]]
    check(signed and all(e["kind"] == "node" for e in signed),
          f"every call carries the node role's key ({sorted({e['kind'] for e in signed})})")
    check(all(e["status"] != 403 or e["action"] == "AssociateAddress" for e in signed),
          "the proxy accepts every SigV4 signature with the session token (no 403 but the injected one)")
    check(all(e["allowed"] for e in signed),
          f"every call is allowed by the node role's policy ({[e['action'] for e in signed if not e['allowed']]})")
    with h.lock:
        imds_tokens = set(h.imds_tokens)
    seen = argv_log.read_text() + "".join(outputs) + textfile.read_text()
    secrets = [keys.NODE_ROLE_KEY[0], keys.NODE_ROLE_KEY[1], keys.NODE_ROLE_TOKEN] + sorted(imds_tokens)
    check(imds_tokens and not any(x in seen for x in secrets),
          "no key, session token or metadata token in a curl command line, the output or the metrics file")
    check(argv_log.read_text().count("--config -") >= 1 and "--aws-sigv4 aws:amz:eu-central-1:ec2" in argv,
          "curl signs for the region's ec2 and reads the key from stdin (--config -)")
finally:
    h.stop()
    etcd.server.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{len(failures)} failed" if failures else "\nall ok")
sys.exit(1 if failures else 0)
