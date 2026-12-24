"""Certificate expiry probes of the collector (platform/monitoring-collector/README.md, "Certificates"). Part of mainbus
test.

Runs the blocks of platform/monitoring-collector/config.alloy that read certificate expiry dates, cut out of the file as
they are, on the pinned Alloy (alloy_harness.py), against TLS servers of this test on 127.0.0.1, and reads the samples
the scrapes write through a remote write receiver of this test. Only these are changed in the blocks: each RKE2 port
becomes a port of a test server, the Ingress discovery becomes a fixed list of what discovery.kubernetes gives for
Ingresses, traefik-vpn becomes the test's "Traefik", the scrape interval 2m becomes 1s, and forward_to points at the
test's remote write (the forward_to of prometheus.relabel "certificates"; the scrapes still forward to it). It
proves:

- every RKE2 component of the node gets its own series, job certificates/rke2, instance the node (HOSTNAME), its
  component, and the date is the earliest notAfter of the chain that port served;
- a port that wants a client certificate (etcd) still gives its date: over TLS 1.3 the probe's handshake ends before
  the server can refuse it;
- a closed port gives probe_success 0 and no date (what MainBusCertificateChecksBlind reads);
- every Ingress host with TLS is probed once, whatever the number of paths and Ingresses that name it, with the host as
  the TLS name (SNI), through the one address of traefik-vpn; job certificates/ingress, instance and host the host,
  namespace the Ingress's; a host without TLS and a wildcard host are not probed;
- the date of a chain whose intermediate expires before its leaf is the intermediate's (how the platform CA's
  intermediate is watched);
- only up, probe_success and probe_ssl_earliest_cert_expiry reach the remote write (prometheus.relabel
  "certificates");
- the RKE2 scrape is per node and the Ingress scrape is clustered; both exporters have the same module; the rules read
  the jobs and labels these blocks write.

Without the pinned alloy, or openssl, this test fails, it never skips (tests/README.md).
"""

import http.server
import json
import math
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import alloy_harness as h  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "platform/monitoring-alerts/rules.yaml"
NODE = "node-test"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


# ------------------------------------------------------------- remote write

def _varint(b, i):
    n = s = 0
    while True:
        c = b[i]
        i += 1
        n |= (c & 0x7F) << s
        s += 7
        if c < 0x80:
            return n, i


def snappy_decode(b):
    """The snappy block format Prometheus's remote write uses (no framing)."""
    n, i = _varint(b, 0)
    out = bytearray()
    while i < len(b):
        tag = b[i]
        i += 1
        kind = tag & 3
        if kind == 0:  # a literal
            length = tag >> 2
            if length >= 60:
                width = length - 59
                length = int.from_bytes(b[i:i + width], "little")
                i += width
            length += 1
            out += b[i:i + length]
            i += length
            continue
        if kind == 1:
            length, offset = 4 + ((tag >> 2) & 7), ((tag >> 5) << 8) | b[i]
            i += 1
        elif kind == 2:
            length, offset = 1 + (tag >> 2), int.from_bytes(b[i:i + 2], "little")
            i += 2
        else:
            length, offset = 1 + (tag >> 2), int.from_bytes(b[i:i + 4], "little")
            i += 4
        for _ in range(length):  # a copy may overlap its own output
            out.append(out[-offset])
    if len(out) != n:
        raise ValueError("snappy: wrong length")
    return bytes(out)


def pb_fields(b):
    """(field number, value) of a protobuf message: varints as int, 64-bit as bytes, length-delimited as bytes."""
    i = 0
    while i < len(b):
        key, i = _varint(b, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            v, i = _varint(b, i)
        elif wire == 1:
            v, i = b[i:i + 8], i + 8
        elif wire == 2:
            length, i = _varint(b, i)
            v, i = b[i:i + length], i + length
        elif wire == 5:
            v, i = b[i:i + 4], i + 4
        else:
            raise ValueError(f"protobuf: wire type {wire}")
        yield num, v


def write_request(body):
    """prometheus.WriteRequest -> [(labels, [values])]. A Sample's value 0 is the default proto3 leaves out."""
    series = []
    for num, ts in pb_fields(snappy_decode(body)):
        if num != 1:
            continue
        labels, values = {}, []
        for n, v in pb_fields(ts):
            if n == 1:
                kv = dict(pb_fields(v))
                labels[kv[1].decode()] = kv.get(2, b"").decode()
            elif n == 2:
                f = dict(pb_fields(v))
                values.append(struct.unpack("<d", f[1])[0] if 1 in f else 0.0)
        series.append((labels, values))
    return series


class Receiver:
    """A remote write endpoint that keeps the last value of every series."""

    def __init__(self):
        self.last, self.lock = {}, threading.Lock()
        rcv = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                with rcv.lock:
                    for labels, values in write_request(body):
                        # A staleness marker (a NaN) is not a value: Alloy writes one for every series of a
                        # scrape that ends, as when the test stops it, and it would hide the date before.
                        values = [v for v in values if not math.isnan(v)]
                        if values:
                            rcv.last[tuple(sorted(labels.items()))] = values[-1]
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def all(self):
        with self.lock:
            return dict(self.last)

    def series(self, name, **match):
        with self.lock:
            return {k: v for k, v in self.last.items()
                    if dict(k).get("__name__") == name and all(dict(k).get(a) == b for a, b in match.items())}


# ------------------------------------------------------------- certificates

class CA:
    """Certificates made with openssl in a temporary directory: a root, intermediates and leaves, each with the
    number of days it is valid for."""

    def __init__(self, d):
        self.d = Path(d)
        self._run("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "root.key",
                  "-out", "root.crt", "-days", "3650", "-subj", "/CN=test root")

    def _run(self, *args):
        subprocess.run(["openssl", *args], cwd=self.d, check=True, capture_output=True)

    def cert(self, name, days, issuer="root", ca=False, dns=None):
        ext = self.d / f"{name}.ext"
        ext.write_text("basicConstraints=critical,CA:true,pathlen:0\nkeyUsage=critical,keyCertSign\n" if ca
                       else f"subjectAltName=DNS:{dns or name}\n")
        self._run("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", f"{name}.key",
                  "-out", f"{name}.csr", "-subj", f"/CN={name}")
        self._run("x509", "-req", "-in", f"{name}.csr", "-CA", f"{issuer}.crt", "-CAkey", f"{issuer}.key",
                  "-set_serial", str(abs(hash(name)) % 10**12), "-out", f"{name}.crt", "-days", str(days),
                  "-extfile", ext.name)
        return name

    def chain(self, *names):
        """A cert file with these certificates in order (leaf first), and the leaf's key."""
        path = self.d / ("chain-" + "-".join(names) + ".pem")
        path.write_text("".join((self.d / f"{n}.crt").read_text() for n in names))
        return str(path), str(self.d / f"{names[0]}.key")

    def not_after(self, name):
        out = subprocess.run(["openssl", "x509", "-in", f"{name}.crt", "-noout", "-enddate"], cwd=self.d, check=True,
                             capture_output=True, text=True).stdout
        return float(ssl.cert_time_to_seconds(out.strip().split("=", 1)[1]))


class TLSServer:
    """TLS 1.3 on 127.0.0.1, the chain chosen by the SNI (default: the one named ''). With client_ca, a client
    certificate is required. Records the names the clients asked for."""

    def __init__(self, chains, client_ca=None):
        self.names, contexts = [], {}
        for sni, (crt, key) in chains.items():
            c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            c.minimum_version = ssl.TLSVersion.TLSv1_3
            c.load_cert_chain(crt, key)
            if client_ca:
                c.verify_mode = ssl.CERT_REQUIRED
                c.load_verify_locations(client_ca)
            contexts[sni] = c
        self.ctx = contexts[""]

        def pick(sock, name, _):
            self.names.append(name)
            sock.context = contexts.get(name, self.ctx)

        self.ctx.sni_callback = pick
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            conn, _ = self.sock.accept()
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        try:
            with self.ctx.wrap_socket(conn, server_side=True) as s:
                s.settimeout(5)
                s.recv(1)
        except (OSError, ssl.SSLError):
            pass  # the probe closes after the handshake; a server that wants a client certificate refuses it here


# ------------------------------------------------------------------ the config

BLOCKS = [("prometheus.exporter.blackbox", "rke2"), ("discovery.relabel", "rke2_certificates"),
          ("prometheus.scrape", "rke2_certificates"), ("discovery.relabel", "ingress_hosts"),
          ("prometheus.exporter.blackbox", "ingress"), ("discovery.relabel", "ingress_certificates"),
          ("prometheus.scrape", "ingress_certificates"), ("prometheus.relabel", "certificates")]
RKE2_PORTS = {"kube-apiserver": 6443, "supervisor": 9345, "kubelet": 10250, "kube-controller-manager": 10257,
              "kube-scheduler": 10259, "etcd": 2379}
KEPT = {"up", "probe_success", "probe_ssl_earliest_cert_expiry"}
TRAEFIK_VPN = "traefik-vpn.kube-system.svc:443"


def ingress_target(namespace, ingress, host, path="/", tls=True):
    """What discovery.kubernetes (role ingress) gives for one rule path of an Ingress."""
    return {"__address__": host, "__meta_kubernetes_namespace": namespace, "__meta_kubernetes_ingress_name": ingress,
            "__meta_kubernetes_ingress_host": host, "__meta_kubernetes_ingress_path": path,
            "__meta_kubernetes_ingress_scheme": "https" if tls else "http",
            "__meta_kubernetes_ingress_class_name": "traefik"}


def alloy_list(targets):
    return "[\n" + "".join("\t\t{" + ", ".join(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in sorted(t.items()))
                           + "},\n" for t in targets) + "\t]"


def one(pattern, repl, text, what):
    new, n = re.subn(pattern, repl, text)
    if n != 1:
        raise ValueError(f"{what}: {n} matches")
    return new


def harness_config(blocks, rke2_ports, traefik_port, ingresses, receiver_port):
    out = []
    for (kind, label), text in zip(BLOCKS, blocks):
        if (kind, label) == ("prometheus.exporter.blackbox", "rke2"):
            for comp, port in RKE2_PORTS.items():
                text = one(r'address = "127\.0\.0\.1:%d"' % port, f'address = "127.0.0.1:{rke2_ports[comp]}"', text, comp)
        if (kind, label) == ("discovery.relabel", "ingress_hosts"):
            text = one(r"targets = discovery\.kubernetes\.ingresses\.targets", "targets = " + alloy_list(ingresses),
                       text, "the Ingress discovery")
            text = one(re.escape(f'"{TRAEFIK_VPN}"'), f'"127.0.0.1:{traefik_port}"', text, "traefik-vpn")
        if kind == "prometheus.scrape":
            text = one(r'scrape_interval = "2m"', 'scrape_interval = "1s"\n\tscrape_timeout  = "1s"', text, label)
        if kind == "prometheus.relabel":
            text = h.retarget(text, "prometheus.remote_write.test.receiver")
        out.append(text)
    return f"""
logging {{
	level  = "warn"
	format = "logfmt"
}}

prometheus.remote_write "test" {{
	endpoint {{
		url = "http://127.0.0.1:{receiver_port}/api/v1/write"

		queue_config {{
			batch_send_deadline = "500ms"
		}}
	}}
}}

""" + "\n\n".join(out) + "\n"


def run_alloy(config, workdir):
    kind, exe = h.choose_backend()
    cfg = Path(workdir) / "config.alloy"
    cfg.write_text(config)
    cfg.chmod(0o644)
    http_port = h._free_port()
    env = {**os.environ, "HOSTNAME": NODE}
    if kind == "native":
        cmd = [exe, "run", str(cfg), f"--storage.path={workdir}/data", f"--server.http.listen-addr=127.0.0.1:{http_port}",
               "--disable-reporting", "--stability.level=generally-available"]
    else:  # the test's servers are on the host's loopback
        cmd = ["docker", "run", "--rm", "--network", "host", "-e", f"HOSTNAME={NODE}", "--tmpfs", "/tmp",
               "-v", f"{cfg}:/etc/alloy/config.alloy:ro", exe, "run", "/etc/alloy/config.alloy",
               "--storage.path=/tmp/data", f"--server.http.listen-addr=127.0.0.1:{http_port}", "--disable-reporting",
               "--stability.level=generally-available"]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)


def main():
    t0 = time.monotonic()
    text = h.PRODUCTION_CONFIG.read_text()
    try:
        blocks = [h.extract_block(text, k, label) for k, label in BLOCKS]
        backend = h.choose_backend()
    except ValueError as e:
        check(False, f"config.alloy has the certificate blocks ({e})")
        return 1
    except h.Unavailable as e:
        check(False, f"the pinned alloy is there ({e}; mainbus tools)")
        return 1

    # >>> static: what the blocks are, as written >>>
    exp = dict(zip(BLOCKS, blocks))
    modules = [re.search(r'(?m)^\s*config\s*=\s*(".*")\s*$', exp[("prometheus.exporter.blackbox", x)]).group(1)
               for x in ("rke2", "ingress")]
    check(modules[0] == modules[1] and "insecure_skip_verify: true" in modules[0] and "prober: tcp" in modules[0]
          and "tls: true" in modules[0], "both exporters have the one module: a TCP probe with TLS, the chain unverified")
    check(all(re.search(r"forward_to\s*=\s*\[prometheus\.relabel\.certificates\.receiver\]", exp[("prometheus.scrape", x)])
              for x in ("rke2_certificates", "ingress_certificates"))
          and re.search(r"forward_to\s*=\s*\[prometheus\.remote_write\.monitoring\.receiver\]",
                        exp[("prometheus.relabel", "certificates")]),
          "both scrapes reach the remote write only through prometheus.relabel \"certificates\"")
    check("clustering" not in exp[("prometheus.scrape", "rke2_certificates")]
          and re.search(r"clustering \{\s*enabled = true\s*\}", exp[("prometheus.scrape", "ingress_certificates")]),
          "the RKE2 scrape stays on its node, the Ingress scrape is split between the instances (clustering)")
    check(sorted(re.findall(r'address = "127\.0\.0\.1:(\d+)"', exp[("prometheus.exporter.blackbox", "rke2")]))
          == sorted(str(p) for p in RKE2_PORTS.values()),
          f"the RKE2 exporter probes exactly the node's loopback ports {sorted(RKE2_PORTS.values())}")
    rules = RULES.read_text()
    check(all(s in rules for s in ('probe_ssl_earliest_cert_expiry{job="certificates/rke2"}',
                                   'probe_ssl_earliest_cert_expiry{job="certificates/ingress",',
                                   "by (instance, component)", "by (namespace, host)"))
          and 'replacement  = "certificates/rke2"' in text and 'replacement  = "certificates/ingress"' in text,
          "the rules read the jobs and labels these blocks write")

    # >>> live: the pinned Alloy against the test's servers >>>
    with tempfile.TemporaryDirectory(prefix="alloy-certs-") as d:
        ca = CA(d)
        ca.cert("intermediate", 20, ca=True)
        ca.cert("grafana.example.test", 50, issuer="intermediate")    # the intermediate expires first
        ca.cert("shop.example.com", 10)
        ca.cert("traefik-default", 365, dns="traefik.default")
        ca.cert("apiserver", 25)
        ca.cert("node-cert", 300)
        traefik = TLSServer({"": ca.chain("traefik-default"),
                             "grafana.example.test": ca.chain("grafana.example.test", "intermediate"),
                             "shop.example.com": ca.chain("shop.example.com")})
        servers = {"kube-apiserver": TLSServer({"": ca.chain("apiserver", "root")})}
        for comp in ("supervisor", "kubelet", "kube-controller-manager"):
            servers[comp] = TLSServer({"": ca.chain("node-cert", "root")})
        # It wants a client certificate, as RKE2's etcd does.
        servers["etcd"] = TLSServer({"": ca.chain("node-cert", "root")}, client_ca=str(ca.d / "root.crt"))
        ports = {c: s.port for c, s in servers.items()}
        ports["kube-scheduler"] = h._free_port()  # closed
        ingresses = [
            ingress_target("mainbus-monitoring", "grafana", "grafana.example.test"),
            ingress_target("mainbus-monitoring", "grafana", "grafana.example.test", path="/api"),
            ingress_target("mainbus-monitoring", "grafana-health", "grafana.example.test", path="/healthz"),
            ingress_target("c-shop", "shop", "shop.example.com"),
            ingress_target("c-shop", "plain", "plain.example.com", tls=False),
            ingress_target("c-acme", "wild", "*.int.example.test"),
        ]
        rcv = Receiver()
        proc = run_alloy(harness_config(blocks, ports, traefik.port, ingresses, rcv.port), d)
        want_rke2 = set(RKE2_PORTS) - {"kube-scheduler"}
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and proc.poll() is None:
                got_rke2 = {dict(k).get("component") for k in rcv.series("probe_ssl_earliest_cert_expiry",
                                                                           job="certificates/rke2")}
                got_ing = rcv.series("probe_ssl_earliest_cert_expiry", job="certificates/ingress")
                closed = rcv.series("probe_success", job="certificates/rke2", component="kube-scheduler")
                if got_rke2 >= want_rke2 and len(got_ing) >= 2 and closed:
                    time.sleep(2.5)  # two more rounds: a target that should not exist would show by now
                    break
                time.sleep(0.2)
        finally:
            proc.terminate()
            try:
                log = proc.communicate(timeout=20)[0]
            except subprocess.TimeoutExpired:
                proc.kill()
                log = proc.communicate()[0]
        print(f"     alloy ({backend[0]}), {time.monotonic() - t0:.1f}s")
        check(proc.returncode is not None and "level=error" not in log,
              "Alloy runs the blocks without an error" + ("" if "level=error" not in log else "\n" + log[-1500:]))

        # RKE2
        rk = rcv.series("probe_ssl_earliest_cert_expiry", job="certificates/rke2")
        by_comp = {dict(k)["component"]: (dict(k), v) for k, v in rk.items()}
        check(set(by_comp) == want_rke2 and len(rk) == len(want_rke2),
              f"one date per RKE2 component that answers ({sorted(by_comp)})")
        check(all(lbl["instance"] == NODE and set(lbl) == {"__name__", "job", "instance", "component"}
                  for lbl, _ in by_comp.values()),
              "labelled job certificates/rke2, instance the node, component; nothing else")
        check(by_comp.get("kube-apiserver", ({}, 0))[1] == ca.not_after("apiserver"),
              "the API server's date is its leaf's notAfter (the CA in its chain expires later)")
        check(by_comp.get("etcd", ({}, 0))[1] == ca.not_after("node-cert"),
              "etcd wants a client certificate and still gives its date (TLS 1.3)")
        succ = rcv.series("probe_success", job="certificates/rke2", component="kube-scheduler")
        check(list(succ.values()) == [0.0] and "kube-scheduler" not in by_comp,
              "a closed port gives probe_success 0 and no date (MainBusCertificateChecksBlind)")

        names = {dict(k).get("__name__") for k in rcv.all()}
        check(names == KEPT, f"only {sorted(KEPT)} reach the remote write ({sorted(names - KEPT) or 'nothing else'})")

        # Ingresses
        ing = rcv.series("probe_ssl_earliest_cert_expiry", job="certificates/ingress")
        hosts = {dict(k)["host"]: (dict(k), v) for k, v in ing.items()}
        check(set(hosts) == {"grafana.example.test", "shop.example.com"} and len(ing) == 2,
              f"each Ingress host with TLS once; no plain host, no wildcard ({sorted(hosts)})")
        check(len(rcv.series("up", job="certificates/ingress")) == 2,
              "two targets in all: the paths and Ingresses of one host collapse into one")
        check(all(lbl["instance"] == host and set(lbl) == {"__name__", "job", "instance", "host", "namespace"}
                  for host, (lbl, _) in hosts.items())
              and hosts.get("grafana.example.test", ({},))[0].get("namespace") == "mainbus-monitoring"
              and hosts.get("shop.example.com", ({},))[0].get("namespace") == "c-shop",
              "labelled job certificates/ingress, instance and host the host, namespace the Ingress's; nothing else")
        check(set(traefik.names) == {"grafana.example.test", "shop.example.com"},
              f"every probe goes to the one Traefik address with the host as its TLS name ({sorted(set(traefik.names), key=str)})")
        check(hosts.get("grafana.example.test", ({}, 0))[1] == ca.not_after("intermediate"),
              "a chain whose intermediate expires first gives the intermediate's date")
        check(hosts.get("shop.example.com", ({}, 0))[1] == ca.not_after("shop.example.com"),
              "a customer host gives its own leaf's date, whoever issued it")
    print(f"     {time.monotonic() - t0:.1f}s in all")
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
