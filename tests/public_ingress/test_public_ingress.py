"""The offline parts of tests/public_ingress/public_ingress_live.py (mainbus
test-public-ingress): the stage and address it refuses, the record it
prints, its DNS client against a stub resolver on 127.0.0.1, the route
judgement, its HTTPS check against a stub server with a throwaway CA, the
objects it applies against the customer policies' requirements, and a run
of the script on the hcloud sample (as psample) with a stub kubectl and a
stub resolver, which must stop before applying anything when the record is
missing. No cluster, no network beyond 127.0.0.1."""

import http.server
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
import public_ingress_live as pi  # noqa: E402

ROOT = Path(__file__).parents[2]
SAMPLE = ROOT / "examples/environments/hcloud-sample/inventory"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


# --- Names, stage, address ---------------------------------------------------
check(pi.host_name("Lab.Example.com.") == f"{pi.HOST_LABEL}.lab.example.com"
      and pi.host_name("x.test") == "canary.x.test", "the host is <HOST_LABEL>.<domain>, canary today")
check(pi.APP == pi.HOST_LABEL and pi.TLS_SECRET == f"{pi.HOST_LABEL}-tls" and pi.BODY == f"{pi.HOST_LABEL}\n",
      "the objects are named after the one constant HOST_LABEL")
check(pi.stage_refusal("x", "lab") is None and pi.stage_refusal("x", "pre") is None, "lab and pre run")
r = pi.stage_refusal("cust", "prod")
check(r is not None and "stage 'prod'" in r and "cust" in r, "prod is refused, naming the environment and stage")

hc_env = yaml.safe_load((SAMPLE / "environment.yml").read_text())
hc_prov = yaml.safe_load((SAMPLE / "provider.yml").read_text())
addr, where = pi.public_address("hcloud", hc_env, hc_prov)
check(addr == "203.0.113.10" and "provider.yml" in where, "on hcloud the address is the Load Balancer's, provider.yml")
aws_inv = ROOT / "examples/environments/aws-sample/inventory"
aws_env, aws_prov = (yaml.safe_load((aws_inv / f).read_text()) for f in ("environment.yml", "provider.yml"))
aws_addr, aws_where = pi.public_address("aws", aws_env, aws_prov)
check(aws_addr == aws_prov["all"]["vars"]["mainbus_provider_addresses"]["loadbalancer"] == "198.51.100.10"
      and "provider.yml mainbus_provider_addresses.loadbalancer" in aws_where,
      "on aws the address is the Network Load Balancer's Elastic IP, provider.yml")
check(pi.public_address("aws", aws_env, None)[0] == "", "on aws before mainbus reserve there is no address yet")
lv_env = yaml.safe_load((ROOT / "examples/environments/libvirt-sample/inventory/environment.yml").read_text())
lv_addr, lv_where = pi.public_address("libvirt", lv_env, None)
check(lv_addr == lv_env["all"]["vars"]["mainbus_env"]["loadbalancer"]["addresses"]["ingress"]
      and "loadbalancer.addresses.ingress" in lv_where, "on libvirt it is loadbalancer.addresses.ingress")
check(pi.address_problem(lv_addr, lv_where) is not None, "the libvirt sample's private address is refused")
check("not public" in (pi.address_problem("203.0.113.10", "x") or ""), "a documentation address is not public")
check(pi.address_problem("1.2.3.4", "x") is None, "a global IPv4 is accepted")
check("no IPv4" in (pi.address_problem("", "x") or "") and pi.address_problem("2001:db8::1", "x"),
      "no address, or an IPv6 one, is refused")
rec = pi.record_text("canary.lab.example.com", "1.2.3.4")
check(all(s in rec for s in ("canary.lab.example.com", "type   A", "value  1.2.3.4", "not proxied", "AAAA",
                             "BY HAND")), "the record names the host, type A, the address, DNS only, no AAAA")

# --- DNS -----------------------------------------------------------------------
check(pi.encode_name("a.bc") == b"\x01a\x02bc\x00", "names are encoded as labels")


def dns_reply(query, rcode, answers):
    """A reply to query: answers as (type, value), names compressed to the question."""
    qid, = struct.unpack("!H", query[:2])
    q = query[12:]
    out = struct.pack("!HHHHHH", qid, 0x8180 | rcode, 1, len(answers), 0, 0) + q
    for t, v in answers:
        if t == "A":
            rdata = socket.inet_aton(v)
        elif t == "AAAA":
            rdata = socket.inet_pton(socket.AF_INET6, v)
        else:
            rdata = pi.encode_name(v)
        out += b"\xc0\x0c" + struct.pack("!HHIH", pi.DNS_TYPES[t], 1, 300, len(rdata)) + rdata
    return out


class StubDNS:
    """UDP on 127.0.0.1: answers from table[(name, qtype)] = (rcode, answers)."""

    def __init__(self, table):
        self.table, self.queries = table, []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            data, peer = self.sock.recvfrom(4096)
            name, off = pi.read_name(data, 12)
            qtype, = struct.unpack("!H", data[off:off + 2])
            t = {v: k for k, v in pi.DNS_TYPES.items()}[qtype]
            self.queries.append((name, t))
            rcode, answers = self.table.get((name, t), (3, []))
            self.sock.sendto(dns_reply(data, rcode, answers), peer)


N = "canary.psample.example"
dns = StubDNS({(N, "A"): (0, [("CNAME", "lb.example"), ("A", "1.2.3.4")]), (N, "AAAA"): (0, []),
               ("v6.example", "AAAA"): (0, [("AAAA", "2001:db8::1")])})
a = pi.resolve("127.0.0.1", N, "A", port=dns.port)
check(a == ("NOERROR", [("CNAME", "lb.example"), ("A", "1.2.3.4")]),
      f"the stub resolver's A answer is parsed, a CNAME followed by compression ({a})")
check(pi.resolve("127.0.0.1", "nope.example", "A", port=dns.port) == ("NXDOMAIN", []), "NXDOMAIN is read")
check(pi.resolve("127.0.0.1", "v6.example", "AAAA", port=dns.port) == ("NOERROR", [("AAAA", "2001:db8::1")]),
      "an AAAA answer is read")
silent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
silent.bind(("127.0.0.1", 0))
got = pi.resolve("127.0.0.1", N, "A", port=silent.getsockname()[1], timeout=0.3, tries=1)
check(got[0].startswith("no answer") and got[1] == [], "a resolver that does not answer is 'no answer'")

ok_a, empty6 = ("NOERROR", [("A", "1.2.3.4")]), ("NOERROR", [])
check(pi.dns_problems(N, "1.2.3.4", "r", ok_a, empty6) == [], "exactly the address, no AAAA: no problem")
p = pi.dns_problems(N, "1.2.3.4", "1.1.1.1", ("NXDOMAIN", []), ("NXDOMAIN", []))
check(len(p) == 1 and "NXDOMAIN" in p[0] and "1.1.1.1" in p[0], "a missing record says NXDOMAIN and the resolver")
p = pi.dns_problems(N, "1.2.3.4", "r", ("NOERROR", [("A", "104.16.0.1")]), empty6)
check(len(p) == 1 and "104.16.0.1" in p[0] and "DNS only" in p[0], "another address (proxied) is named")
p = pi.dns_problems(N, "1.2.3.4", "r", ("NOERROR", [("A", "1.2.3.4"), ("A", "5.6.7.8")]), empty6)
check(len(p) == 1, "a second A record is a problem")
p = pi.dns_problems(N, "1.2.3.4", "r", ok_a, ("NOERROR", [("AAAA", "2001:db8::1")]))
check(len(p) == 1 and "AAAA" in p[0], "an AAAA record is a problem")
check(pi.dns_problems(N, "1.2.3.4", "r", ("no answer (timed out)", []), empty6) != [], "no answer is a problem")

# --- Route ---------------------------------------------------------------------
check(pi.route_problem("1.2.3.4 via 192.168.1.1 dev wlan0 src 192.168.1.5 uid 1000 \\    cache", "wg-x") is None,
      "a route through the LAN is outside the VPN")
check("wg-hlab" in (pi.route_problem("1.2.3.4 dev wg-hlab src 10.44.0.2", "wg-hlab") or ""),
      "a route through the environment's tunnel is refused")
check(pi.route_problem("1.2.3.4 dev wg0 src 10.0.0.2", "wg-hlab") is not None, "any WireGuard tunnel is refused")
check(pi.route_problem("RTNETLINK answers: Network is unreachable", "wg-x") is not None, "no route is refused")

# --- HTTPS against a stub server with a throwaway CA ---------------------------
tmp = Path(tempfile.mkdtemp(prefix="mainbus-public-ingress-test-"))


def openssl(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True, cwd=tmp)


openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "ca.key",
        "-out", "ca.crt", "-days", "2", "-subj", "/O=Stub Public CA/CN=Stub Root",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign")
for leaf, host in (("leaf", N), ("other", "other.example")):
    openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", f"{leaf}.key",
            "-out", f"{leaf}.csr", "-subj", f"/CN={host}")
    # The key identifiers are explicit: OpenSSL 4 no longer adds them to a
    # certificate signed with -extfile, and Python's strict verification
    # (VERIFY_X509_STRICT) refuses a leaf without an Authority Key Identifier.
    (tmp / f"{leaf}.ext").write_text(f"subjectAltName=DNS:{host}\nextendedKeyUsage=serverAuth\n"
                                     "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n")
    openssl("x509", "-req", "-in", f"{leaf}.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
            "-out", f"{leaf}.crt", "-days", "1", "-extfile", f"{leaf}.ext")


class Handler(http.server.BaseHTTPRequestHandler):
    status, body = 200, pi.BODY

    def do_GET(self):
        b = Handler.body.encode()
        self.send_response(Handler.status)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


def serve(leaf):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tmp / f"{leaf}.crt", tmp / f"{leaf}.key")
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


srv, port = serve("leaf")
cafile = str(tmp / "ca.crt")
issued = (tmp / "leaf.crt").read_text() + (tmp / "ca.crt").read_text()
issued_sha = pi.leaf_sha256(issued)
res = pi.https_get(N, "127.0.0.1", port=port, cafile=cafile)
check(res["error"] is None and res["status"] == 200 and res["body"] == pi.BODY and res["peer"] == "127.0.0.1"
      and "Stub Public CA" in res["issuer"], f"HTTPS to the stub: verified, 200, the body, its issuer ({res})")
check(pi.https_problems(res, N, "127.0.0.1", issued_sha, "10.43.0.44") == [],
      "the issued certificate, the address, 200: no problem")
check(pi.https_problems(res, N, "127.0.0.1", pi.leaf_sha256((tmp / "other.crt").read_text()))
      and "not the one cert-manager issued" in pi.https_problems(res, N, "127.0.0.1", "0" * 64)[0],
      "a valid certificate that is not the issued one fails (a mainbus-ca one trusted by mainbus trust-ca)")
check(any("peer" in x for x in pi.https_problems(res, N, "1.2.3.4", issued_sha)), "another peer fails")
check(any("traefik-vpn" in x for x in pi.https_problems(res, N, "127.0.0.1", issued_sha, "127.0.0.1")),
      "a connection to traefik-vpn's address fails")
check(any("no certificate issued" in x for x in pi.https_problems(res, N, "127.0.0.1", None)),
      "no issued certificate to compare with fails")
res_sys = pi.https_get(N, "127.0.0.1", port=port)
check(res_sys["error"] and "not valid" in res_sys["error"], "the stub CA is not in the system store: refused")
res_name = pi.https_get("wrong.example", "127.0.0.1", port=port, cafile=cafile)
check(res_name["error"] and "not valid for wrong.example" in res_name["error"], "a certificate for another name fails")
Handler.status = 404
r404 = pi.https_get(N, "127.0.0.1", port=port, cafile=cafile)
check(any("404" in x for x in pi.https_problems(r404, N, "127.0.0.1", issued_sha)), "a 404 fails")
Handler.status, Handler.body = 200, "something else"
rbody = pi.https_get(N, "127.0.0.1", port=port, cafile=cafile)
check(any("another body" in x for x in pi.https_problems(rbody, N, "127.0.0.1", issued_sha)),
      "a 200 of another application fails")
Handler.body = pi.BODY
srv.shutdown()
closed = pi.https_get(N, "127.0.0.1", port=port, cafile=cafile, timeout=1)
check(closed["error"] is not None and pi.https_problems(closed, N, "127.0.0.1", issued_sha) == [closed["error"]],
      "nothing listening is an error, reported alone")

# --- Cluster documents ------------------------------------------------------------
cert = {"metadata": {"name": pi.TLS_SECRET}, "status": {"revision": 2}}
import base64  # noqa: E402
reqs = {"items": [
    {"metadata": {"ownerReferences": [{"kind": "Certificate", "name": pi.TLS_SECRET}],
                  "annotations": {"cert-manager.io/certificate-revision": "1"}},
     "status": {"certificate": base64.b64encode(b"old").decode()}},
    {"metadata": {"ownerReferences": [{"kind": "Certificate", "name": pi.TLS_SECRET}],
                  "annotations": {"cert-manager.io/certificate-revision": "2"}},
     "status": {"certificate": base64.b64encode(issued.encode()).decode()}}]}
check(pi.issued_certificate(cert, reqs) == issued, "the issued certificate is the current revision's request's")
check(pi.issued_certificate(cert, {"items": []}) is None, "no request: None")
check(pi.leaf_sha256("no pem") is None, "no PEM: no fingerprint")
ing = {"items": [{"metadata": {"namespace": "c-shop", "name": "x"}, "spec": {"rules": [{"host": N}]}},
                 {"metadata": {"namespace": pi.NAMESPACE, "name": pi.APP}, "spec": {"rules": [{"host": N}]}},
                 {"metadata": {"namespace": "c-shop", "name": "y"}, "spec": {"rules": [{"host": "a.example"}]}}]}
check(pi.other_claims(ing, N) == ["c-shop/x"], "another namespace's Ingress for the name is found, its own is not")

ns = pi.namespace_doc()
labels = ns["metadata"]["labels"]
check(ns["metadata"]["name"] == pi.NAMESPACE and re.fullmatch(r"c-[a-z0-9]([-a-z0-9]{0,38}[a-z0-9])?", pi.NAMESPACE)
      and labels.get("mainbus.hardstaq.com/layer") == "customer"
      and labels.get("pod-security.kubernetes.io/enforce") == "baseline"
      and labels.get("pod-security.kubernetes.io/warn") == "restricted"
      and labels.get("mainbus.hardstaq.com/test") == "public-ingress",
      "the namespace is a customer namespace as the namespace policy requires, labelled as this test's")
cn = hc_env["all"]["vars"]["mainbus_env"]["customer_namespaces"]
docs = pi.app_docs(N, "docker.io/library/busybox:1.37.0", cn)
kinds = [d["kind"] for d in docs]
check(kinds == ["ResourceQuota", "LimitRange", "Deployment", "Service", "NetworkPolicy", "Issuer", "Ingress"],
      f"quota and limits first, then the application ({kinds})")
check(all(d["metadata"]["namespace"] == pi.NAMESPACE and d["metadata"]["labels"]["mainbus.hardstaq.com/test"]
          == "public-ingress" for d in docs), "every object is in the namespace and labelled")
by = {d["kind"]: d for d in docs}
pod = by["Deployment"]["spec"]["template"]["spec"]
c = pod["containers"][0]
check(pod["securityContext"]["runAsNonRoot"] and pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
      and c["securityContext"] == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                   "capabilities": {"drop": ["ALL"]}}
      and not pod["automountServiceAccountToken"], "the pod is non-root and Pod Security restricted")
check(c["resources"]["requests"] == {"cpu": "5m", "memory": "8Mi"} and c["resources"]["limits"]["memory"] == "16Mi",
      "minimal requests and a memory limit (the quota counts limits.memory)")
check(pi.BODY.strip() in c["command"][2] and "httpd -f -p 8080" in c["command"][2], "busybox httpd serves the body")
check(by["NetworkPolicy"]["metadata"]["name"] == pi.POLICY == "mainbus-canary" and pi.OLD_POLICY == "canary",
      "the NetworkPolicy is mainbus-canary, as every policy MainBus creates is mainbus-* (canary before 0.1.1)")
npol = by["NetworkPolicy"]["spec"]
check(npol["policyTypes"] == ["Ingress", "Egress"] and npol["egress"] == []
      and npol["ingress"][0]["from"][0]["podSelector"]["matchLabels"] == {"app.kubernetes.io/name": "rke2-traefik"}
      and npol["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 8080}],
      "the NetworkPolicy admits only Traefik's pods on 8080, and no egress")
iss = by["Issuer"]["spec"]["acme"]
check(iss["server"] == "https://acme-v02.api.letsencrypt.org/directory" and "email" not in iss
      and iss["solvers"] == [{"http01": {"ingress": {"ingressClassName": "traefik"}}}],
      "a namespaced Let's Encrypt Issuer, HTTP-01, no e-mail address")
ingress = by["Ingress"]
check(pi.entrypoint_problem(ingress) is None and ingress["metadata"]["annotations"]["cert-manager.io/issuer"] == "letsencrypt"
      and ingress["spec"]["tls"] == [{"hosts": [N], "secretName": pi.TLS_SECRET}]
      and ingress["spec"]["rules"][0]["host"] == N and "defaultBackend" not in ingress["spec"],
      "the Ingress: websecure only, the namespace's Issuer, TLS and a rule for the host, no default backend")
check(pi.entrypoint_problem({"metadata": {}}) is not None
      and pi.entrypoint_problem({"metadata": {"annotations": {pi.ENTRYPOINTS_KEY: "websecure,vpn"}}}) is not None,
      "an Ingress on the vpn entrypoint too, or on both by default, is a problem")
# The customer Ingress policy's own lists (platform/customer-namespaces/policy/ingress.yaml).
pol = (ROOT / "platform/customer-namespaces/policy/ingress.yaml").read_text()
check("'websecure', 'vpn', 'websecure,vpn', 'vpn,websecure'" in pol and f"'${{{pi.HOST_LABEL}_host}}'" not in pol,
      "the customer Ingress policy allows websecure, and the host is no platform hostname")
names = yaml.safe_load((ROOT / "ansible/inventory/group_vars/all.yml").read_text()).get("mainbus_hostnames") or {}
check(pi.HOST_LABEL not in [str(v).split(".")[0] for v in (names.values() if isinstance(names, dict) else names)],
      "HOST_LABEL is not a platform hostname (mainbus_hostnames)")

# --- The script on the hcloud sample, a stub kubectl and a stub resolver -------
ENV = "psample"
repo = tmp / "repo"
inv = repo / f"environments/{ENV}/inventory"
shutil.copytree(SAMPLE, inv)
(repo / f"environments/{ENV}/.secrets").mkdir()
(repo / f"environments/{ENV}/.secrets/kubeconfig").write_text("stub\n")
KLOG = tmp / "kubectl.log"
STUB = tmp / "kubectl"
STUB.write_text(f"""#!/bin/sh
echo "$*" >> {KLOG}
case "$*" in
  *"get configmap mainbus-environment"*) echo '{{"data": {{"ingress_ip": "'"$STUB_INGRESS_IP"'"}}}}';;
  *"get svc traefik-vpn"*) echo '{{"spec": {{"clusterIP": "10.63.0.44"}}}}';;
  *) echo "stub kubectl: not expected" >&2; exit 1;;
esac
""")
STUB.chmod(0o755)


def set_address(a):
    p = inv / "provider.yml"
    p.write_text(re.sub(r"loadbalancer: \S+", f"loadbalancer: {a}", p.read_text(), count=1))


def run(*extra, ingress_ip="1.2.3.4"):
    KLOG.write_text("")
    env = {k: v for k, v in os.environ.items() if not k.startswith("MAINBUS_")}
    env.update(MAINBUS_REPOS=str(repo), MAINBUS_KUBECTL=str(STUB), STUB_INGRESS_IP=ingress_ip,
               MAINBUS_LOCK_DIR=str(tmp))
    p = subprocess.run([sys.executable, str(Path(__file__).parent / "public_ingress_live.py"), "--env", ENV,
                        "--resolver", f"127.0.0.1:{dns.port}", *extra],
                       capture_output=True, text=True, env=env, check=False, timeout=120)
    return p.returncode, p.stdout + p.stderr, KLOG.read_text()


code, out, klog = run()
check(code == 2 and "203.0.113.10" in out and "not public" in out and klog == "",
      "the sample's documentation address is refused before any kubectl call")
set_address("1.2.3.4")
code, out, klog = run(ingress_ip="1.2.3.5")
check(code == 2 and "1.2.3.5" in out and "mainbus up refreshes it" in out and "apply" not in klog,
      "a cluster whose ingress_ip is not the inventory's is refused")
PN = f"{pi.HOST_LABEL}.hcloud-sample.mainbus.test"
code, out, klog = run()
check(code == 1 and f"name   {PN}" in out and "value  1.2.3.4" in out and "NXDOMAIN" in out
      and "Nothing was applied" in out and "apply" not in klog and "get configmap" in klog,
      "no record: the record is printed, the run fails saying so, nothing is applied")
check((PN, "A") in dns.queries and (PN, "AAAA") in dns.queries, "it asked the given resolver for A and AAAA")
dns.table[(PN, "A")] = (0, [("A", "1.2.3.4")])
dns.table[(PN, "AAAA")] = (0, [("AAAA", "2001:db8::1")])
code, out, klog = run()
check(code == 1 and "remove it" in out and "apply" not in klog, "an AAAA record: fails, nothing applied")
text = (inv / "environment.yml").read_text()
(inv / "environment.yml").write_text(text.replace("stage: lab", "stage: prod", 1))
code, out, klog = run()
check(code == 2 and "stage 'prod'" in out and klog == "", "stage prod is refused before any kubectl call")

for f in (Path(__file__), Path(__file__).parent / "public_ingress_live.py"):
    check(not re.search("[\u2013\u2014]", f.read_text()), f"{f.name}: no en or em dashes")

shutil.rmtree(tmp, ignore_errors=True)
print(f"{len(failures)} failed")
sys.exit(1 if failures else 0)
