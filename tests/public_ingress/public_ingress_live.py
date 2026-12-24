"""Exposes a minimal application on an installation's PUBLIC ingress and
checks it from the internet: canary.<domain> on Traefik's websecure
entrypoint (ADR-0026), with a public certificate from Let's Encrypt
(HTTP-01), reached from this workstation through the public address, not
through the VPN.

    uv run python tests/public_ingress/public_ingress_live.py --env <env> [--remove]
    mainbus test-public-ingress -e <env> [REMOVE=yes]

Not part of mainbus test: it needs a public DNS record, which the operator
sets BY HAND. This test never calls Cloudflare or any DNS API. It prints
the record (name, type A, the public ingress address read from the
environment and checked against the cluster), then asks public resolvers
(1.1.1.1 and 9.9.9.9, never CoreDNS or the VPN's resolver) for it, and
stops before applying anything when the record is missing or wrong.

Where it fits (platform/customer-namespaces/README.md, "Your own
certificates"): canary.<domain> is a customer-layer name, not a platform
hostname. It runs as a customer application would: a customer namespace
c-public-ingress, its own namespaced ACME Issuer (MainBus has no public
ClusterIssuer yet, ADR-0019 is Proposed), an Ingress naming exactly the
websecure entrypoint, under the customer namespace, Ingress, certificate
and network policies. Applied by this test, not by Flux: it is a probe,
not a component of the installation.

What it creates, all labelled mainbus.hardstaq.com/test=public-ingress:
the namespace c-public-ingress with customer-quota and customer-limits
(as tests/customer_layer/network_live.py makes them), a Deployment of one
busybox httpd (the image mainbus test-customer-network already pulls; 5m CPU
and 8Mi requested, non-root, read-only root, Pod Security restricted), a
Service, the NetworkPolicy mainbus-canary (in from Traefik's pods on 8080 only, no egress),
the Issuer letsencrypt and the Ingress canary (cert-manager's ingress-shim
makes the Certificate canary-tls). They stay after the run, so that a rerun
reuses the certificate (Let's Encrypt allows 5 duplicate certificates per
7 days); --remove deletes the namespace at the end. DNS is never touched:
the record stays until the operator removes it.

What it checks, from this workstation:

- the public resolvers answer the name's A record with exactly the
  public ingress address, and no AAAA record (Let's Encrypt would prefer
  it);
- the route to that address does not go through a WireGuard interface;
- HTTPS to that address with SNI canary.<domain> answers 200 with the
  page's body, the connection's peer is that address (not traefik-vpn's),
  and the certificate verifies against this workstation's trust store
  for the name AND is the one cert-manager issued for c-public-ingress
  (the CertificateRequest's certificate, so a mainbus-ca certificate the
  workstation trusts after mainbus trust-ca cannot pass for it);
- the Ingress names exactly the websecure entrypoint, so the vpn
  entrypoint has no route for the name: a 200 came through websecure.

Only on stage lab or pre (ADR-0027), as mainbus test-customer-network: it
creates a namespace and a public endpoint. It holds the environment's host
lock (bin/mainbus; network_live.hold_lock) while it changes the cluster.
Exit 0 when every check passed, 1 when one failed (or the DNS record is
missing), 2 when refused.
"""

import argparse
import base64
import hashlib
import ipaddress
import json
import os
import random
import re
import socket
import ssl
import struct
import subprocess
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests/customer_layer"))
import mainbus_locate  # noqa: E402
import network_live as nl  # noqa: E402

# The one name of the probe: the host is <HOST_LABEL>.<domain>, and the
# Deployment, Service, Ingress and the TLS Secret are named
# after it. A customer-layer name, not a platform hostname.
HOST_LABEL = "canary"
NAMESPACE = "c-public-ingress"
APP = HOST_LABEL
# The NetworkPolicy alone is named as MainBus's (every policy MainBus
# creates is mainbus-*); before 0.1.1 it was named canary, which the run
# deletes once this one is applied.
POLICY = f"mainbus-{HOST_LABEL}"
OLD_POLICY = HOST_LABEL
TEST_LABEL = {"mainbus.hardstaq.com/test": "public-ingress"}
FIELD_MANAGER = "public-ingress"
RESOLVERS = ("1.1.1.1", "9.9.9.9")
ACME_SERVER = "https://acme-v02.api.letsencrypt.org/directory"
ISSUER = "letsencrypt"
TLS_SECRET = f"{HOST_LABEL}-tls"
BODY = f"{HOST_LABEL}\n"
ENTRYPOINTS_KEY = "traefik.ingress.kubernetes.io/router.entrypoints"
DNS_TYPES = {"A": 1, "CNAME": 5, "AAAA": 28}
RCODES = {0: "NOERROR", 1: "FORMERR", 2: "SERVFAIL", 3: "NXDOMAIN", 4: "NOTIMP", 5: "REFUSED"}


# --- Pure parts (tests/public_ingress/test_public_ingress.py) ---------------

def host_name(domain):
    return f"{HOST_LABEL}.{domain.rstrip('.').lower()}"


def stage_refusal(env, stage):
    if stage in nl.STAGES_ALLOWED:
        return None
    return (f"public_ingress: refused, environment {env} is stage '{stage}' (ADR-0027); "
            "it creates a namespace and a public endpoint, so it runs only on lab or pre.")


def public_address(provider, env_doc, provider_doc):
    """The public ingress address as the inventory has it (group_vars
    mainbus_addresses.ingress): on hcloud the Load Balancer's IPv4 that mainbus
    reserve wrote to provider.yml, on aws the Network Load Balancer's Elastic
    IP there (ADR-0046), on libvirt loadbalancer.addresses.ingress."""
    if provider in ("hcloud", "aws"):
        v = (((provider_doc or {}).get("all") or {}).get("vars") or {}).get("mainbus_provider_addresses") or {}
        return str(v.get("loadbalancer") or ""), "provider.yml mainbus_provider_addresses.loadbalancer"
    e = (((env_doc or {}).get("all") or {}).get("vars") or {}).get("mainbus_env") or {}
    return str(((e.get("loadbalancer") or {}).get("addresses") or {}).get("ingress") or ""), \
        "environment.yml loadbalancer.addresses.ingress"


def address_problem(addr, where):
    """None when addr is a public IPv4, else why the test cannot run."""
    try:
        ip = ipaddress.IPv4Address(addr)
    except ValueError:
        return f"no IPv4 ingress address in {where} (got {addr!r})"
    if not ip.is_global:
        return (f"the ingress address {addr} ({where}) is not public: this environment has no public "
                "ingress (the local lab's is on the libvirt network)")
    return None


def record_text(name, addr):
    return "\n".join([
        "The public DNS record the operator sets BY HAND (this test never changes DNS):",
        f"  name   {name}",
        "  type   A",
        f"  value  {addr}",
        "  TTL    any (300 is fine); on Cloudflare: DNS only (grey cloud), not proxied",
        "  and no AAAA record for the name.",
    ])


def encode_name(name):
    out = b""
    for part in name.rstrip(".").split("."):
        raw = part.encode("idna") if part else b""
        if not raw or len(raw) > 63:
            raise ValueError(f"not a DNS name: {name!r}")
        out += bytes([len(raw)]) + raw
    return out + b"\x00"


def dns_query(name, qtype, qid):
    """A recursive query (RD) for name, one question."""
    return struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0) + encode_name(name) + struct.pack("!HH", qtype, 1)


def read_name(data, off):
    """The name at off (compression followed) and the offset after it."""
    labels, end, jumps = [], None, 0
    while True:
        if off >= len(data):
            raise ValueError("truncated name")
        n = data[off]
        if n & 0xC0 == 0xC0:
            if off + 1 >= len(data) or jumps > 20:
                raise ValueError("bad compression pointer")
            if end is None:
                end = off + 2
            off = ((n & 0x3F) << 8) | data[off + 1]
            jumps += 1
            continue
        if n == 0:
            return ".".join(labels), (end if end is not None else off + 1)
        labels.append(data[off + 1:off + 1 + n].decode("ascii", "replace"))
        off += 1 + n


def parse_dns_response(data, qid):
    """(rcode name, [(type name, value)]) of the answer section. Raises
    ValueError on a reply that is not the answer to qid."""
    if len(data) < 12:
        raise ValueError("short reply")
    rid, flags, qd, an, _, _ = struct.unpack("!HHHHHH", data[:12])
    if rid != qid or not flags & 0x8000:
        raise ValueError("not the reply to this query")
    if flags & 0x0200:
        raise ValueError("truncated reply (TC)")
    off = 12
    for _ in range(qd):
        _, off = read_name(data, off)
        off += 4
    answers = []
    names = {v: k for k, v in DNS_TYPES.items()}
    for _ in range(an):
        _, off = read_name(data, off)
        rtype, _, _, rdlen = struct.unpack("!HHIH", data[off:off + 10])
        off += 10
        rdata = data[off:off + rdlen]
        if rtype == 1 and rdlen == 4:
            answers.append(("A", str(ipaddress.IPv4Address(rdata))))
        elif rtype == 28 and rdlen == 16:
            answers.append(("AAAA", str(ipaddress.IPv6Address(rdata))))
        elif rtype == 5:
            answers.append(("CNAME", read_name(data, off)[0]))
        else:
            answers.append((names.get(rtype, str(rtype)), rdata.hex()))
        off += rdlen
    return RCODES.get(flags & 0x000F, str(flags & 0x000F)), answers


def resolve(resolver, name, qtype, port=53, timeout=3.0, tries=2):
    """Asks resolver directly over UDP: (rcode or 'no answer (...)', answers)."""
    last = "no answer"
    for _ in range(tries):
        qid = random.randrange(1, 0xFFFF)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(timeout)
                s.sendto(dns_query(name, DNS_TYPES[qtype], qid), (resolver, port))
                while True:
                    data, _ = s.recvfrom(4096)
                    try:
                        return parse_dns_response(data, qid)
                    except ValueError as e:
                        last = f"no answer ({e})"
                        if "not the reply" not in str(e):
                            break
        except OSError as e:
            last = f"no answer ({e})"
    return last, []


def dns_problems(name, addr, resolver, a_result, aaaa_result):
    """What is wrong with one resolver's answers for name, [] when right."""
    problems = []
    rcode, answers = a_result
    found = sorted(v for t, v in answers if t == "A")
    if rcode != "NOERROR":
        problems.append(f"{resolver}: A {name} answered {rcode}: the record does not exist (yet)")
    elif not found:
        problems.append(f"{resolver}: A {name} has no A record")
    elif found != [addr]:
        problems.append(f"{resolver}: A {name} is {', '.join(found)}, not {addr} "
                        "(a Cloudflare proxied record answers Cloudflare's addresses: set it DNS only)")
    rcode6, answers6 = aaaa_result
    v6 = sorted(v for t, v in answers6 if t == "AAAA")
    if rcode6 == "NOERROR" and v6:
        problems.append(f"{resolver}: {name} has AAAA {', '.join(v6)}: remove it, Let's Encrypt would validate "
                        "over IPv6 and the test reaches only the IPv4 address")
    return problems


def route_problem(ip_route_out, wg_iface):
    """None when the route to the address leaves through an interface that
    is no WireGuard tunnel, else why the request would not be from outside
    the VPN."""
    m = re.search(r"\bdev (\S+)", ip_route_out or "")
    if not m:
        return f"could not read the route (ip route get said: {(ip_route_out or '').strip()[:160]})"
    dev = m.group(1)
    if dev == wg_iface or dev.startswith("wg"):
        return f"the route to the address goes through {dev}, a WireGuard tunnel: bring it down (mainbus vpn-down)"
    return None


def pem_blocks(text):
    return re.findall(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", text or "", re.S)


def leaf_sha256(pem_chain):
    """The sha256 of the chain's first certificate, its DER, or None."""
    blocks = pem_blocks(pem_chain)
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(blocks[0])).hexdigest() if blocks else None


def https_get(name, addr, port=443, cafile=None, timeout=10.0):
    """GET / from addr:port with SNI and Host name, verifying the chain
    (against cafile, or the workstation's store) and the name. A dict:
    error (None when TLS verified), status, body, peer, leaf_sha256,
    issuer."""
    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    out = {"error": None, "status": None, "body": "", "peer": None, "leaf_sha256": None, "issuer": ""}
    try:
        with socket.create_connection((addr, port), timeout=timeout) as raw:
            out["peer"] = raw.getpeername()[0]
            with ctx.wrap_socket(raw, server_hostname=name) as s:
                der = s.getpeercert(binary_form=True)
                out["leaf_sha256"] = hashlib.sha256(der).hexdigest()
                issuer = dict(x[0] for x in s.getpeercert().get("issuer", ()))
                out["issuer"] = ", ".join(f"{k}={v}" for k, v in issuer.items()
                                          if k in ("organizationName", "commonName"))
                s.sendall(f"GET / HTTP/1.1\r\nHost: {name}\r\nUser-Agent: mainbus-public-ingress\r\n"
                          "Connection: close\r\n\r\n".encode())
                data = b""
                while len(data) < 65536:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    data += chunk
    except ssl.SSLCertVerificationError as e:
        out["error"] = f"certificate not valid for {name}: {e.verify_message or e}"
        return out
    except (OSError, ssl.SSLError) as e:
        out["error"] = f"{type(e).__name__}: {e}"
        return out
    head, _, body = data.partition(b"\r\n\r\n")
    m = re.match(rb"HTTP/1\.[01] (\d{3})", head)
    out["status"] = int(m.group(1)) if m else None
    out["body"] = body.decode("utf-8", "replace")
    return out


def https_problems(res, name, addr, issued_sha256, traefik_vpn_ip=None):
    """What is wrong with https_get's result, [] when right."""
    if res["error"]:
        return [res["error"]]
    problems = []
    if res["peer"] != addr:
        problems.append(f"the connection's peer is {res['peer']}, not the public address {addr}")
    if traefik_vpn_ip and res["peer"] == traefik_vpn_ip:
        problems.append(f"the connection went to traefik-vpn ({traefik_vpn_ip}), the vpn entrypoint")
    if issued_sha256 is None:
        problems.append("no certificate issued for the Certificate to compare with")
    elif res["leaf_sha256"] != issued_sha256:
        problems.append(f"the certificate served for {name} ({res['issuer']}) is not the one cert-manager issued "
                        f"in {NAMESPACE} (Traefik serves another Secret's certificate, or has not loaded it yet)")
    if res["status"] != 200:
        problems.append(f"HTTP status {res['status']}, not 200")
    elif res["body"] != BODY:
        problems.append(f"answered 200 with another body ({res['body'][:60]!r}): not this test's application")
    return problems


def entrypoint_problem(ingress_doc):
    got = ((ingress_doc.get("metadata") or {}).get("annotations") or {}).get(ENTRYPOINTS_KEY)
    if got != "websecure":
        return (f"the Ingress's {ENTRYPOINTS_KEY} is {got!r}, not 'websecure': the vpn entrypoint could "
                "serve the name too")
    return None


def other_claims(ingresses_doc, name):
    """Ingresses outside NAMESPACE that serve name: namespace/name list."""
    found = []
    for i in ingresses_doc.get("items", []):
        ns = i["metadata"]["namespace"]
        if ns == NAMESPACE:
            continue
        hosts = [r.get("host") for r in (i.get("spec") or {}).get("rules") or []]
        if name in hosts:
            found.append(f"{ns}/{i['metadata']['name']}")
    return found


def issued_certificate(cert_doc, requests_doc):
    """The PEM chain of the CertificateRequest of the Certificate's current
    revision, or None. Read from the request, not the Secret."""
    rev = str(((cert_doc or {}).get("status") or {}).get("revision") or "")
    name = cert_doc["metadata"]["name"]
    for r in requests_doc.get("items", []):
        owners = [o.get("name") for o in r["metadata"].get("ownerReferences", []) if o.get("kind") == "Certificate"]
        if name in owners and r["metadata"].get("annotations", {}).get("cert-manager.io/certificate-revision") == rev:
            c = (r.get("status") or {}).get("certificate")
            return base64.b64decode(c).decode() if c else None
    return None


def labelled(doc):
    d = json.loads(json.dumps(doc))
    d["metadata"]["labels"] = {**{k: v for k, v in d["metadata"].get("labels", {}).items()
                                  if k != "mainbus.hardstaq.com/test"}, **TEST_LABEL}
    return d


def namespace_doc():
    return labelled(nl.namespace_doc(NAMESPACE))


def app_docs(name, image, cn):
    """Everything in the namespace but the namespace itself."""
    meta = lambda n: {"name": n, "namespace": NAMESPACE, "labels": {"app": APP, **TEST_LABEL}}  # noqa: E731
    pod_sc = {"runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534,
              "seccompProfile": {"type": "RuntimeDefault"}}
    container = {
        "name": "httpd", "image": image,
        "command": ["sh", "-c", f"mkdir -p /tmp/www && printf '{BODY.strip()}\\n' > /tmp/www/index.html "
                                "&& exec httpd -f -p 8080 -h /tmp/www"],
        "ports": [{"containerPort": 8080, "name": "http"}],
        "readinessProbe": {"httpGet": {"path": "/", "port": "http"}, "periodSeconds": 10},
        "resources": {"requests": {"cpu": "5m", "memory": "8Mi"}, "limits": {"cpu": "50m", "memory": "16Mi"}},
        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],
    }
    return [*[labelled(d) for d in nl.quota_docs(NAMESPACE, cn)],
            {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta(APP),
             "spec": {"replicas": 1, "selector": {"matchLabels": {"app": APP}},
                      "template": {"metadata": {"labels": {"app": APP, **TEST_LABEL}},
                                   "spec": {"automountServiceAccountToken": False, "enableServiceLinks": False,
                                            "terminationGracePeriodSeconds": 1, "securityContext": pod_sc,
                                            "containers": [container],
                                            "volumes": [{"name": "tmp", "emptyDir": {"medium": "Memory",
                                                                                     "sizeLimit": "1Mi"}}]}}}},
            {"apiVersion": "v1", "kind": "Service", "metadata": meta(APP),
             "spec": {"selector": {"app": APP}, "ports": [{"name": "http", "port": 80, "targetPort": "http"}]}},
            {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": meta(POLICY),
             "spec": {"podSelector": {"matchLabels": {"app": APP}}, "policyTypes": ["Ingress", "Egress"],
                      "ingress": [{"from": [{"namespaceSelector": {"matchLabels": {
                          "kubernetes.io/metadata.name": "kube-system"}},
                          "podSelector": {"matchLabels": {"app.kubernetes.io/name": "rke2-traefik"}}}],
                          "ports": [{"protocol": "TCP", "port": 8080}]}],
                      "egress": []}},
            {"apiVersion": "cert-manager.io/v1", "kind": "Issuer", "metadata": meta(ISSUER),
             "spec": {"acme": {"server": ACME_SERVER, "privateKeySecretRef": {"name": f"{ISSUER}-account"},
                               "solvers": [{"http01": {"ingress": {"ingressClassName": "traefik"}}}]}}},
            {"apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
             "metadata": {**meta(APP), "annotations": {ENTRYPOINTS_KEY: "websecure",
                                                       "cert-manager.io/issuer": ISSUER}},
             "spec": {"ingressClassName": "traefik", "tls": [{"hosts": [name], "secretName": TLS_SECRET}],
                      "rules": [{"host": name, "http": {"paths": [{"path": "/", "pathType": "Prefix", "backend": {
                          "service": {"name": APP, "port": {"name": "http"}}}}]}}]}},
            ]


# --- Against the installation ---------------------------------------------

class Cluster(nl.Cluster):
    def apply(self, docs, dry=False):
        body = "\n---\n".join(yaml.safe_dump(d) for d in docs)
        return self.run("apply", "--server-side", f"--field-manager={FIELD_MANAGER}",
                        *(["--dry-run=server"] if dry else []), "-f", "-", stdin=body)


failures = []


def report(ok, msg, problems=()):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    for p in problems:
        print(f"       {p}", flush=True)
    if not ok:
        failures.append(msg)


def check_dns(name, addr, resolvers):
    problems = []
    for r in resolvers:
        host, _, port = r.partition(":")
        port = int(port or 53)
        a = resolve(host, name, "A", port=port)
        aaaa = resolve(host, name, "AAAA", port=port)
        p = dns_problems(name, addr, r, a, aaaa)
        report(not p, f"public DNS at {r}: {name} A {addr}", p)
        problems += p
    return problems


def namespace_owner_problem(k):
    code, out = k.run("get", "namespace", NAMESPACE, "-o", "json")
    if code != 0:
        return None
    if json.loads(out)["metadata"].get("labels", {}).get("mainbus.hardstaq.com/test") != TEST_LABEL[
            "mainbus.hardstaq.com/test"]:
        return f"namespace {NAMESPACE} exists and was not made by this test: not touching it"
    return None


def wait_certificate(k, timeout):
    """The Certificate's document once Ready, or None (diagnostics printed)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code, out = k.run("-n", NAMESPACE, "get", "certificate", TLS_SECRET, "-o", "json")
        if code == 0:
            doc = json.loads(out)
            conds = (doc.get("status") or {}).get("conditions") or []
            if any(c.get("type") == "Ready" and c.get("status") == "True" for c in conds):
                return doc
        time.sleep(5)
    _, out = k.run("-n", NAMESPACE, "get", "certificate,certificaterequest,order,challenge", "-o", "wide")
    print(out, flush=True)
    return None


def remove(k):
    problem = namespace_owner_problem(k)
    if problem:
        sys.exit(problem)
    k.run("delete", "namespace", NAMESPACE, "--ignore-not-found", "--wait=false")
    code, out = k.run("wait", "--for=delete", f"namespace/{NAMESPACE}", "--timeout=180s", timeout=200)
    left = k.run("get", "namespace", NAMESPACE, "--ignore-not-found", "-o", "name")[1].strip()
    report(not left, f"removed namespace {NAMESPACE}", [out[:200]] if left else [])


def main():
    ap = argparse.ArgumentParser(description="canary.<domain> on the public ingress, checked from the internet.")
    ap.add_argument("--env", required=True, help="the environment, by name (bin/mainbus locate)")
    ap.add_argument("--remove", action="store_true", help="delete the application at the end (DNS stays)")
    ap.add_argument("--image", default=nl.DEFAULT_IMAGE, help=f"busybox image (default {nl.DEFAULT_IMAGE})")
    ap.add_argument("--resolver", action="append", help="public resolver, ip[:port] (default 1.1.1.1 and 9.9.9.9)")
    ap.add_argument("--cert-timeout", type=int, default=600, help="seconds to wait for the certificate")
    args = ap.parse_args()
    resolvers = args.resolver or list(RESOLVERS)

    try:
        loc = mainbus_locate.locate(args.env, live=True)
    except mainbus_locate.Refused as e:
        print(e, file=sys.stderr)
        sys.exit(2)
    inv = Path(loc["inventory"])
    env_doc = yaml.safe_load((inv / "environment.yml").read_text())
    stage = nl.stage_of(env_doc)
    refusal = stage_refusal(args.env, stage)
    if refusal:
        print(refusal, file=sys.stderr)
        sys.exit(2)
    provider_file = inv / "provider.yml"
    provider_doc = yaml.safe_load(provider_file.read_text()) if provider_file.is_file() else None
    addr, where = public_address(loc["provider"], env_doc, provider_doc)
    problem = address_problem(addr, where)
    if problem:
        print(f"public_ingress: refused, {problem}.", file=sys.stderr)
        sys.exit(2)
    domain = env_doc["all"]["vars"]["mainbus_env"]["domain"]
    name = host_name(domain)
    kubeconfig = Path(loc["kubeconfig"])
    if not kubeconfig.is_file():
        print(f"{kubeconfig}: no kubeconfig for {args.env}", file=sys.stderr)
        sys.exit(2)
    k = Cluster(kubeconfig, args.env)
    print(f"public_ingress: environment {args.env}, stage {stage}, provider {loc['provider']}", flush=True)

    # The address Flux gave Traefik's side (ConfigMap mainbus-environment,
    # ingress_ip) must be the inventory's: a stale one would print a record
    # that points elsewhere.
    cm = k.json("-n", "flux-system", "get", "configmap", "mainbus-environment")
    live = (cm.get("data") or {}).get("ingress_ip", "")
    if live != addr:
        print(f"public_ingress: refused, the cluster's ingress_ip ({live!r}, flux-system/mainbus-environment) "
              f"is not {where} ({addr}); mainbus up refreshes it.", file=sys.stderr)
        sys.exit(2)
    vpn_ip = k.json("-n", "kube-system", "get", "svc", "traefik-vpn")["spec"]["clusterIP"]

    print(record_text(name, addr), flush=True)
    print("== public DNS (the record above)", flush=True)
    if check_dns(name, addr, resolvers):
        print(f"FAIL public DNS: the record for {name} is missing or wrong (above). Create it by hand as printed, "
              f"then run mainbus test-public-ingress -e {args.env} again. Nothing was applied. A resolver that "
              "answered NXDOMAIN keeps it for the zone's negative TTL (on Cloudflare up to 30 minutes).",
              flush=True)
        sys.exit(1)

    print("== from outside the VPN", flush=True)
    vpn = mainbus_locate.vpn_state(loc["wg_iface"])
    route = subprocess.run(["ip", "-o", "route", "get", addr], capture_output=True, text=True, check=False)
    p = route_problem(route.stdout + route.stderr, loc["wg_iface"])
    report(p is None, f"the route to {addr} leaves through no WireGuard tunnel ({loc['wg_iface']} is {vpn})",
           [p] if p else [])
    if p:
        sys.exit(1)

    lock = nl.hold_lock(args.env, "test-public-ingress")
    try:
        problem = namespace_owner_problem(k)
        if problem:
            sys.exit(problem)
        claims = other_claims(k.json("get", "ingress", "-A"), name)
        if claims:
            sys.exit(f"{name} is already served by {', '.join(claims)}: not adding another Ingress for it")
        print(f"== the application in {NAMESPACE}", flush=True)
        code, out = k.apply([namespace_doc()])
        if code != 0:
            sys.exit(f"namespace {NAMESPACE}: {out[:300]}")
        docs = app_docs(name, args.image, env_doc["all"]["vars"]["mainbus_env"]["customer_namespaces"])
        code, out = k.apply(docs[:2])
        if code != 0:
            sys.exit(f"quota and limits of {NAMESPACE}: {out[:300]}")
        # The requires-quota and requires-limits policies read the quota and
        # limits through an informer, which may not have seen them yet.
        for _ in range(10):
            code, out = k.apply(docs[2:])
            if code == 0 or "customer-quota" not in out and "customer-limits" not in out:
                break
            time.sleep(3)
        if code != 0:
            sys.exit(f"the application's objects: {out[:400]}")
        # The policy's name before 0.1.1: the new one is in place, so its
        # pods are never without one.
        k.run("-n", NAMESPACE, "delete", "networkpolicy", OLD_POLICY, "--ignore-not-found")
        code, out = k.run("-n", NAMESPACE, "rollout", "status", f"deployment/{APP}", "--timeout=180s", timeout=200)
        report(code == 0, f"deployment {NAMESPACE}/{APP} available", [] if code == 0 else [out[:300]])
        p = entrypoint_problem(k.json("-n", NAMESPACE, "get", "ingress", APP))
        report(p is None, "the Ingress names exactly the websecure entrypoint (no route on vpn)", [p] if p else [])

        print(f"== the certificate (Let's Encrypt, HTTP-01, up to {args.cert_timeout}s)", flush=True)
        cert = wait_certificate(k, args.cert_timeout)
        report(cert is not None, f"Certificate {NAMESPACE}/{TLS_SECRET} Ready")
        issued = issued_certificate(cert, k.json("-n", NAMESPACE, "get", "certificaterequest")) if cert else None
        issued_sha = leaf_sha256(issued) if issued else None

        print(f"== https://{name}/ through {addr}", flush=True)
        if cert is not None:
            # Traefik loads a new Secret within seconds; until then it
            # serves another certificate.
            deadline = time.monotonic() + 90
            while True:
                res = https_get(name, addr)
                problems = https_problems(res, name, addr, issued_sha, vpn_ip)
                if not problems or time.monotonic() >= deadline:
                    break
                time.sleep(5)
            report(not problems, f"HTTPS 200 from {addr}, certificate valid for {name} and the one issued "
                                 f"({res['issuer'] or 'issuer unknown'})", problems)
    finally:
        if args.remove:
            remove(k)
        if lock is not None:
            os.close(lock)
    print(f"DNS is left alone: the record {name} A {addr} stays until the operator removes it.", flush=True)
    if not args.remove:
        print(f"The application stays in {NAMESPACE}; mainbus test-public-ingress -e {args.env} --remove "
              "removes it.", flush=True)
    print(f"== summary: {len(failures)} failed", flush=True)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
