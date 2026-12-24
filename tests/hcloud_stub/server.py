"""A stub of the Hetzner Cloud API, in memory, on 127.0.0.1, for mainbus test
(never the real API). The one stub of every suite that talks to Hetzner:
tests/hcloud_smoke (the smoke role's urllib module) and tests/hcloud_stub
(the hetzner.hcloud collection), and the provider layer's suites. README.md
says what it answers and where it is simpler than Hetzner. Shapes and error
codes follow https://docs.hetzner.cloud/cloud.spec.json.

    stub = Stub(token, read_token=None); stub.start(); ... stub.url ...; stub.stop()

stub.url ends in /v1, as https://api.hetzner.cloud/v1 does: what a module's
api_endpoint (HCLOUD_ENDPOINT) or the smoke role's endpoint takes. token is
the project's Read & Write token; read_token, when given, a Read token: GET
answers, any other method 403 forbidden.

Faults for the tests: stub.rate_limit(n) answers the next n requests 429
rate_limit_exceeded with RateLimit-Remaining 0; stub.server_error(n, 503)
the next n with that 5xx and Hetzner's code for it; both before the token is
looked at and without doing anything. stub.fail["POST /firewalls"] = (422,
"invalid_input") answers that once per entry (a trailing * matches any
rest of the path; a third item is the error's message); stub.lose["POST /servers"] = 504 does the request, then
answers that status instead (a lost answer), once; stub.redirect["GET
/locations"] = url answers 302 to url, once; stub.page_size = 1 answers
lists one object per page; stub.ignore_selector = True answers every object
whatever the label selector; stub.target_health[server_id] = "unhealthy"
sets a Load Balancer target's health.

What it saw: stub.log, one entry per request (method, path, query, body,
auth_ok, token "write", "read" or None, the status answered), never the
Authorization header; stub.boots, one entry per boot of a server ({"server":
id, "into": "rescue" or "disk"}); stub.objects[kind][id], what exists;
stub.left(kind) what is left; stub.seed(kind, name, labels, **fields) adds
an object nobody created in the test.
"""

import base64
import copy
import hashlib
import ipaddress
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def location(id_, name, description, country, city, latitude, longitude, zone):
    return {"id": id_, "name": name, "description": description, "country": country, "city": city,
            "latitude": latitude, "longitude": longitude, "network_zone": zone}


LOCATIONS = [location(1, "fsn1", "Falkenstein DC Park 1", "DE", "Falkenstein", 50.47612, 12.370071, "eu-central"),
             location(2, "nbg1", "Nuremberg DC Park 1", "DE", "Nuremberg", 49.452102, 11.076665, "eu-central"),
             location(3, "hel1", "Helsinki DC Park 1", "FI", "Helsinki", 60.169855, 24.938379, "eu-central"),
             location(4, "ash", "Ashburn, VA", "US", "Ashburn, VA", 39.045821, -77.487073, "us-east")]
EU = [loc["name"] for loc in LOCATIONS if loc["network_zone"] == "eu-central"]


def price(where, hourly, monthly=0.0):
    return {"location": where, "price_hourly": {"net": f"{hourly:.10f}", "gross": "0"},
            "price_monthly": {"net": f"{monthly:.10f}", "gross": "0"}}


def server_type(id_, name, arch, hourly, available=True, deprecated=False, cores=2, memory=4.0, disk=40):
    return {"id": id_, "name": name, "description": name.upper(), "cores": cores, "memory": memory, "disk": disk,
            "storage_type": "local", "cpu_type": "shared", "category": "cost_optimized", "architecture": arch,
            "deprecation": ({"announced": "2026-01-01T00:00:00Z", "unavailable_after": "2027-01-01T00:00:00Z"}
                            if deprecated else None),
            "locations": [{"id": loc["id"], "name": loc["name"], "available": available, "deprecation": None,
                           "recommended": True} for loc in LOCATIONS if loc["name"] in EU],
            "prices": [price(where, hourly) for where in EU]}


SERVER_TYPES = [server_type(1, "cax11", "arm", 0.0040),            # cheaper, but arm64
                server_type(2, "cx23", "x86", 0.0056),
                server_type(3, "cx13", "x86", 0.0030, deprecated=True),
                server_type(4, "cpx22", "x86", 0.0088, disk=80),
                server_type(5, "cx33", "x86", 0.0050, available=False),
                server_type(6, "cpx42", "x86", 0.0400, cores=8, memory=16.0, disk=320)]


def lb_type(id_, name, services, targets, hourly):
    return {"id": id_, "name": name, "description": name.upper(), "max_connections": 10000 * id_,
            "max_services": services, "max_targets": targets, "max_assigned_certificates": 10, "deprecation": None,
            "prices": [{**price(where, hourly), "included_traffic": 1099511627776,
                        "price_per_tb_traffic": {"net": "1.0000000000", "gross": "0"}} for where in EU]}


LB_TYPES = [lb_type(1, "lb11", 5, 25, 0.0090), lb_type(2, "lb21", 15, 75, 0.0270), lb_type(3, "lb31", 30, 150, 0.0540)]


def system_image(id_, name, arch, flavor, version):
    return {"id": id_, "type": "system", "status": "available", "name": name, "description": name,
            "image_size": None, "disk_size": 5, "created": "2026-01-01T00:00:00Z", "created_from": None,
            "bound_to": None, "os_flavor": flavor, "os_version": version, "rapid_deploy": True,
            "protection": {"delete": False}, "deprecation": None, "deleted": None, "labels": {},
            "architecture": arch}


IMAGES = [system_image(161547269, "ubuntu-24.04", "x86", "ubuntu", "24.04"),
          system_image(161547270, "ubuntu-24.04", "arm", "ubuntu", "24.04")]
PRICING = {"currency": "EUR", "vat_rate": "19.00",
           "primary_ips": [{"type": "ipv4", "prices": [{"location": "hel1",
                                                        "price_hourly": {"net": "0.0008000000", "gross": "0"},
                                                        "price_monthly": {"net": "0.5", "gross": "0"}}]}]}
KINDS = ("ssh_keys", "networks", "firewalls", "placement_groups", "primary_ips", "floating_ips", "load_balancers",
         "servers", "volumes", "images")
SINGULAR = {k: k[:-1] for k in KINDS}
# Kinds whose actions are listed per resource type (GET /<kind>/actions).
ACTION_KINDS = ("servers", "floating_ips", "primary_ips", "volumes", "networks", "firewalls", "load_balancers",
                "images")
ERROR_CODES = {500: "server_error", 502: "bad_gateway", 503: "unavailable", 504: "timeout"}
RATE_LIMIT = 3600


def fingerprint(public_key):
    blob = base64.b64decode(public_key.split()[1])
    digest = hashlib.md5(blob).hexdigest()  # noqa: S324 (Hetzner's own fingerprint format)
    return ":".join(digest[i:i + 2] for i in range(0, 32, 2))


def split_selector(selector):
    """The terms of a label selector: commas inside (...) do not split."""
    terms, depth, cur = [], 0, ""
    for ch in selector:
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "," and depth == 0:
            terms.append(cur.strip())
            cur = ""
        else:
            cur += ch
    return [t for t in terms + [cur.strip()] if t]


def matches(labels, selector):
    """Hetzner's label selector (k=v, k==v, k!=v, k, !k, k in (..), k
    notin (..)); as in Kubernetes, != and notin also match an absent key."""
    for term in split_selector(selector):
        words = term.split(None, 1)
        if len(words) == 2 and words[1].split(None, 1)[0] in ("in", "notin"):
            op, rest = words[1].split(None, 1)
            values = {v.strip() for v in rest.strip().strip("()").split(",")}
            if (labels.get(words[0]) in values) != (op == "in") or (op == "in" and words[0] not in labels):
                return False
        elif term.startswith("!"):
            if term[1:].strip() in labels:
                return False
        elif "!=" in term:
            k, v = (x.strip() for x in term.split("!=", 1))
            if labels.get(k) == v:
                return False
        elif "=" in term:
            k, v = (x.strip() for x in term.replace("==", "=").split("=", 1))
            if labels.get(k) != v:
                return False
        elif term not in labels:
            return False
    return True


def firewall_rules(rules):
    """Rules as Hetzner keeps and shows them: every field of the spec's rule
    (destination_ips and source_ips [] and description and port null when not
    given, as the hetzner.hcloud collection reads them); a wrong direction or
    protocol, or tcp or udp without a port, answers 422 invalid_input."""
    out = []
    for r in rules or []:
        if r.get("direction") not in ("in", "out"):
            raise Refused(422, "invalid_input", "rule direction must be in or out")
        if r.get("protocol") not in ("tcp", "udp", "icmp", "esp", "gre"):
            raise Refused(422, "invalid_input", "rule protocol must be tcp, udp, icmp, esp or gre")
        if r["protocol"] in ("tcp", "udp") and not r.get("port"):
            raise Refused(422, "invalid_input", "a tcp or udp rule needs a port")
        out.append({"direction": r["direction"], "protocol": r["protocol"], "port": r.get("port"),
                     "source_ips": list(r.get("source_ips") or []),
                     "destination_ips": list(r.get("destination_ips") or []), "description": r.get("description")})
    return out


class Refused(Exception):
    """An error answer: raised anywhere in a route, answered by route()."""

    def __init__(self, status, code, message=""):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message or code.replace("_", " ")


class Stub:
    def __init__(self, token, read_token=None):
        self.token = token
        self.read_token = read_token
        self.objects = {k: {} for k in KINDS}
        self.actions = {}
        self.next_id = 1000
        self.next_action = 0
        self.next_public = 0
        self.fail = {}
        self.lose = {}
        self.redirect = {}
        self.page_size = None
        self.ignore_selector = False
        self.target_health = {}
        self.limited = 0
        self.broken = []
        self.requests = 0
        self.log = []
        self.boots = []
        self.initializing = set()
        self.lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, status, doc=None, location=None, remaining=None):
                raw = json.dumps(doc).encode() if doc is not None else b""
                left = remaining if remaining is not None else max(0, RATE_LIMIT - stub.requests)
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("RateLimit-Limit", str(RATE_LIMIT))
                self.send_header("RateLimit-Remaining", str(left))
                self.send_header("RateLimit-Reset", str(int(time.time()) + RATE_LIMIT - left))
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self, method):
                u = urlsplit(self.path)
                multi = parse_qs(u.query)
                query = {k: v[-1] for k, v in multi.items()}
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                auth = self.headers.get("Authorization")
                kind = ("write" if auth == f"Bearer {stub.token}" else
                        "read" if stub.read_token and auth == f"Bearer {stub.read_token}" else None)
                with stub.lock:
                    stub.requests += 1
                    try:
                        body = json.loads(raw) if raw else None
                    except ValueError:
                        body = raw.decode(errors="replace")
                    entry = {"method": method, "path": u.path, "query": query, "body": body,
                             "auth_ok": kind == "write", "token": kind, "status": None}
                    stub.log.append(entry)
                    status, doc, extra = stub.handle(method, u.path, query, multi, body, kind)
                    entry["status"] = status
                self._answer(status, doc, **extra)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PUT(self):
                self._handle("PUT")

            def do_DELETE(self):
                self._handle("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def start(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    # The switches.

    def rate_limit(self, n):
        """The next n requests answer 429, whatever they are."""
        self.limited = n

    def server_error(self, n, status=503):
        """The next n requests answer status (500, 502, 503 or 504)."""
        self.broken = [status] * n

    # The objects.

    def new_id(self):
        self.next_id += 1
        return self.next_id

    def public_ip(self, family="ipv4", pool="203.0.113"):
        self.next_public += 1
        n = self.next_public
        return f"{pool}.{n % 250 + 1}" if family == "ipv4" else f"2001:db8:{n:x}::/64"

    def blank(self, kind, oid, name, labels):
        """The fields a new object of kind has, in the API's shape."""
        base = {"id": oid, "name": name, "labels": dict(labels or {}), "created": now()}
        fsn1 = copy.deepcopy(LOCATIONS[0])
        protection = {"protection": {"delete": False}}
        fields = {
            "ssh_keys": lambda: {"fingerprint": "", "public_key": ""},
            "networks": lambda: {"ip_range": "10.0.0.0/16", "subnets": [], "routes": [],
                                 "expose_routes_to_vswitch": False, **protection},
            "firewalls": lambda: {"rules": [], "applied_to": []},
            "placement_groups": lambda: {"type": "spread"},
            "primary_ips": lambda: {"ip": self.public_ip(), "type": "ipv4", "location": fsn1, "dns_ptr": [],
                                    "blocked": False, "auto_delete": False, "assignee_type": "server",
                                    "assignee_id": None, **protection},
            "floating_ips": lambda: {"description": None, "ip": self.public_ip(pool="198.51.100"), "type": "ipv4",
                                     "server": None, "dns_ptr": [], "home_location": fsn1, "blocked": False,
                                     **protection},
            "load_balancers": lambda: {
                "public_net": {"enabled": True,
                               "ipv4": {"id": None, "ip": self.public_ip(), "blocked": False, "dns_ptr": None},
                               "ipv6": {"id": None, "ip": None, "blocked": False, "dns_ptr": None}},
                "private_net": [], "location": fsn1, "load_balancer_type": copy.deepcopy(LB_TYPES[0]),
                "services": [], "targets": [], "algorithm": {"type": "round_robin"}, "outgoing_traffic": None,
                "ingoing_traffic": None, "included_traffic": 1099511627776, **protection},
            "servers": lambda: {
                "status": "running", "public_net": {"ipv4": None, "ipv6": None, "floating_ips": []},
                "private_net": [], "server_type": copy.deepcopy(SERVER_TYPES[1]), "location": fsn1,
                "image": copy.deepcopy(IMAGES[0]), "iso": None, "rescue_enabled": False, "locked": False,
                "backup_window": None, "outgoing_traffic": 0, "ingoing_traffic": 0,
                "included_traffic": 21990232555520, "protection": {"delete": False, "rebuild": False},
                "primary_disk_size": 40, "placement_group": None},
            "volumes": lambda: {"server": None, "location": fsn1, "size": 10, "status": "available", "format": None,
                                "linux_device": f"/dev/disk/by-id/scsi-0HC_Volume_{oid}", **protection},
            "images": lambda: {"type": "snapshot", "status": "available", "description": "", "image_size": 1.0,
                               "disk_size": 40, "created_from": None, "bound_to": None, "os_flavor": "unknown",
                               "os_version": None, "rapid_deploy": False, "deprecation": None, "deleted": None,
                               "architecture": "x86", **protection},
        }[kind]
        return {**base, **fields()}

    def seed(self, kind, name, labels, **fields):
        oid = self.new_id()
        obj = {**self.blank(kind, oid, name, labels), **fields}
        self.objects[kind][oid] = obj
        return obj

    def left(self, kind=None):
        kinds = [kind] if kind else KINDS
        return [(k, o) for k in kinds for o in self.objects[k].values()]

    def find(self, kind, ref, status=422, code="invalid_input"):
        """An object by id or by name, else the error given."""
        objs = self.objects[kind]
        if isinstance(ref, dict):
            ref = ref.get("id")
        if kind == "images":
            found = [i for i in IMAGES + list(objs.values()) if str(i["id"]) == str(ref) or i.get("name") == ref]
            if found:
                return found[0]
        elif str(ref).isdigit() and int(ref) in objs:
            return objs[int(ref)]
        else:
            for o in objs.values():
                if o.get("name") == ref:
                    return o
        raise Refused(status, code, f"{SINGULAR[kind]} {ref} not found")

    def static(self, table, ref, what):
        for o in table:
            if str(o["id"]) == str(ref) or o["name"] == ref:
                return copy.deepcopy(o)
        raise Refused(422, "invalid_input", f"unknown {what} {ref}")

    def action(self, command, *resources):
        self.next_action += 1
        started = now()
        a = {"id": self.next_action, "command": command, "status": "success", "progress": 100, "started": started,
             "finished": started, "error": None,
             "resources": [{"id": o["id"], "type": t} for t, o in resources]}
        self.actions[a["id"]] = a
        return a

    # The views: what an object shows, with its relations worked out.

    def view(self, kind, obj):
        v = copy.deepcopy(obj)
        if kind == "servers":
            sid = obj["id"]
            pg = self.objects["placement_groups"].get(obj["placement_group"])
            v["placement_group"] = self.view("placement_groups", pg) if pg else None
            v["public_net"]["floating_ips"] = [f["id"] for f in self.objects["floating_ips"].values()
                                               if f["server"] == sid]
            v["public_net"]["firewalls"] = [{"id": f["id"], "status": "applied"}
                                            for f in self.objects["firewalls"].values() if self.applies(f, obj)]
            v["volumes"] = [x["id"] for x in self.objects["volumes"].values() if x["server"] == sid]
            v["load_balancers"] = [lb["id"] for lb in self.objects["load_balancers"].values()
                                   if sid in [t["server"]["id"] for t in self.view_targets(lb)]]
        elif kind == "placement_groups":
            v["servers"] = [s["id"] for s in self.objects["servers"].values() if s["placement_group"] == obj["id"]]
        elif kind == "networks":
            v["servers"] = [s["id"] for s in self.objects["servers"].values()
                            if obj["id"] in [n["network"] for n in s["private_net"]]]
            v["load_balancers"] = [lb["id"] for lb in self.objects["load_balancers"].values()
                                   if obj["id"] in [n["network"] for n in lb["private_net"]]]
            gateway = str(next(ipaddress.ip_network(obj["ip_range"]).hosts()))
            for sub in v["subnets"]:
                sub["gateway"] = gateway
        elif kind == "firewalls":
            for entry in v["applied_to"]:
                if entry["type"] == "label_selector":
                    entry["applied_to_resources"] = [
                        {"type": "server", "server": {"id": s["id"]}} for s in self.objects["servers"].values()
                        if matches(s["labels"], entry["label_selector"]["selector"])]
        elif kind == "load_balancers":
            v["targets"] = []
            for t in obj["targets"]:
                t = copy.deepcopy(t)
                if t["type"] == "server":
                    t["health_status"] = self.health(obj, t["server"]["id"])
                elif t["type"] == "label_selector":
                    t["targets"] = [{"type": "server", "server": {"id": s["id"]}, "use_private_ip":
                                     t.get("use_private_ip", False), "health_status": self.health(obj, s["id"])}
                                    for s in self.objects["servers"].values()
                                    if matches(s["labels"], t["label_selector"]["selector"])]
                elif t["type"] == "ip":
                    t["health_status"] = self.health(obj, None)
                v["targets"].append(t)
        elif kind == "volumes":
            v["assignee"] = {"id": obj["server"], "type": "server"} if obj["server"] else None
        return v

    def applies(self, firewall, server):
        return any((a["type"] == "server" and a["server"]["id"] == server["id"])
                   or (a["type"] == "label_selector" and matches(server["labels"], a["label_selector"]["selector"]))
                   for a in firewall["applied_to"])

    def health(self, lb, server_id):
        status = self.target_health.get(server_id, "healthy")
        return [{"listen_port": s["listen_port"], "status": status} for s in lb["services"]]

    def view_targets(self, lb):
        out = []
        for t in self.view("load_balancers", lb)["targets"]:
            out += [t] if t["type"] == "server" else t.get("targets", [])
        return out

    # The requests.

    def handle(self, method, path, query, multi, body, kind):
        """(status, doc, answer options) for one request, faults first."""
        key = f"{method} {path.removeprefix('/v1')}"
        if self.limited:
            self.limited -= 1
            return 429, {"error": {"code": "rate_limit_exceeded", "message": "limit of 3600 requests per hour reached",
                                   "details": {}}}, {"remaining": 0}
        if self.broken:
            status = self.broken.pop(0)
            return status, self.error(status, ERROR_CODES.get(status, "server_error"))[1], {}
        if kind is None:
            return 401, {"error": {"code": "unauthorized", "message": "unable to authenticate", "details": {}}}, {}
        if kind == "read" and method != "GET":
            return 403, self.error(403, "forbidden", "insufficient permissions for this request")[1], {}
        if key in self.redirect:
            return 302, {}, {"location": self.redirect.pop(key)}
        status, doc = self.route(method, path.removeprefix("/v1"), query, multi, body)
        if key in self.lose:
            status, doc = self.lose.pop(key), {}
        return status, doc, {}

    def error(self, status, code, message=""):
        return status, {"error": {"code": code, "message": message or code.replace("_", " "), "details": {}}}

    def route(self, method, path, query, multi, body):
        key = f"{method} {path}"
        for pattern in list(self.fail):
            if key == pattern or (pattern.endswith("*") and key.startswith(pattern[:-1])):
                status, code, *message = self.fail.pop(pattern)
                return self.error(status, code, *message)
        if isinstance(body, str):
            return self.error(400, "json_error", "invalid JSON")
        try:
            return self.dispatch(method, [p for p in path.split("/") if p], query, multi, body or {})
        except Refused as e:
            return self.error(e.status, e.code, e.message)

    def dispatch(self, method, parts, query, multi, body):
        statics = {"locations": LOCATIONS, "server_types": SERVER_TYPES, "load_balancer_types": LB_TYPES}
        if method == "GET" and parts and parts[0] in statics:
            table = [o for o in statics[parts[0]] if query.get("name") in (None, o["name"])]
            if len(parts) == 2:
                return 200, {SINGULAR.get(parts[0], parts[0][:-1]): self.static(table, parts[1], parts[0])}
            return 200, self.page(parts[0], copy.deepcopy(table), query)
        if method == "GET" and parts == ["pricing"]:
            return 200, {"pricing": PRICING}
        if parts and parts[0] == "actions" and method == "GET":
            return self.get_actions(parts[1:], None, multi, query)
        if not parts or parts[0] not in KINDS:
            raise Refused(404, "not_found")
        kind = parts[0]
        if len(parts) >= 2 and parts[1] == "actions" and kind in ACTION_KINDS and method == "GET":
            return self.get_actions(parts[2:], kind, multi, query)
        if len(parts) == 1 and method == "GET":
            return 200, self.page(kind, [self.view(kind, o) for o in self.listing(kind, query, multi)], query)
        if len(parts) == 1 and method == "POST":
            return getattr(self, f"create_{kind}")(body)
        obj = self.find(kind, parts[1], 404, "not_found") if parts[1].isdigit() else None
        if obj is None:
            raise Refused(404, "not_found")
        if len(parts) == 2:
            if method == "GET":
                return 200, {SINGULAR[kind]: self.get_one(kind, obj)}
            if method == "PUT":
                return 200, {SINGULAR[kind]: self.view(kind, self.update(kind, obj, body))}
            if method == "DELETE":
                return self.delete(kind, obj)
        if len(parts) >= 3 and parts[2] == "actions" and method == "GET":
            mine = [a for a in self.actions.values() if obj["id"] in [r["id"] for r in a["resources"]]]
            if len(parts) == 4:
                a = next((a for a in mine if str(a["id"]) == parts[3]), None)
                if a is None:
                    raise Refused(404, "not_found")
                return 200, {"action": a}
            return 200, self.page("actions", mine, query)
        if len(parts) == 4 and parts[2] == "actions" and method == "POST":
            handler = getattr(self, f"{kind}_{parts[3]}", None)
            if handler is None:
                raise Refused(404, "not_found", f"no action {parts[3]} on {kind}")
            return handler(obj, body)
        raise Refused(405, "method_not_allowed")

    def get_one(self, kind, obj):
        v = self.view(kind, obj)
        if kind == "servers" and obj["id"] in self.initializing:
            self.initializing.discard(obj["id"])  # running from the second look on
            v["status"] = "initializing"
        return v

    def get_actions(self, rest, kind, multi, query):
        singular = SINGULAR.get(kind)
        found = [a for a in self.actions.values()
                 if singular is None or (a["resources"] and a["resources"][0]["type"] == singular)]
        if rest:
            a = next((a for a in found if str(a["id"]) == rest[0]), None)
            if a is None:
                raise Refused(404, "not_found")
            return 200, {"action": a}
        if "id" in multi:
            found = [a for a in found if str(a["id"]) in multi["id"]]
        if "status" in multi:
            found = [a for a in found if a["status"] in multi["status"]]
        return 200, self.page("actions", found, query)

    def listing(self, kind, query, multi):
        found = list(self.objects[kind].values())
        if kind == "images":
            found = IMAGES + found
            for field in ("type", "status", "architecture"):
                if field in multi:
                    found = [o for o in found if o[field] in multi[field]]
            if "bound_to" in query:
                found = [o for o in found if str(o["bound_to"]) == query["bound_to"]]
        if "label_selector" in query and not self.ignore_selector:
            found = [o for o in found if matches(o.get("labels") or {}, query["label_selector"])]
        for field in ("name", "fingerprint", "ip"):
            if field in query:
                found = [o for o in found if o.get(field) == query[field]]
        if "status" in multi and kind != "images":
            found = [o for o in found if o.get("status") in multi["status"]]
        return found

    def page(self, kind, found, query):
        per_page = query.get("per_page", "25")
        size = self.page_size or (int(per_page) if per_page.isdigit() and 1 <= int(per_page) <= 50 else 25)
        number = int(query["page"]) if query.get("page", "").isdigit() and int(query["page"]) > 0 else 1
        last = max(1, -(-len(found) // size))
        return {kind: found[(number - 1) * size:number * size],
                "meta": {"pagination": {"page": number, "per_page": size, "previous_page": number - 1 or None,
                                        "next_page": number + 1 if number < last else None, "last_page": last,
                                        "total_entries": len(found)}}}

    def unique(self, kind, name, oid=None):
        if not name:
            raise Refused(422, "invalid_input", "name is required")
        if any(o.get("name") == name and o["id"] != oid for o in self.objects[kind].values()):
            raise Refused(409, "uniqueness_error", f"{SINGULAR[kind]} name is already used")

    def update(self, kind, obj, body):
        if kind == "images" and obj["type"] == "system":
            raise Refused(422, "invalid_input", "only snapshot and backup images can be updated")
        if "name" in body and kind != "images":
            self.unique(kind, body["name"], obj["id"])
            obj["name"] = body["name"]
        if "labels" in body:
            obj["labels"] = dict(body["labels"] or {})
        if "description" in body and kind in ("floating_ips", "images"):
            obj["description"] = body["description"]
        if "type" in body and kind == "images":
            obj["type"] = body["type"]
        if "auto_delete" in body and kind == "primary_ips":
            obj["auto_delete"] = bool(body["auto_delete"])
        return obj

    def protect(self, kind, obj, body):
        for field in ("delete", "rebuild"):
            if field in body and field in obj["protection"]:
                obj["protection"][field] = bool(body[field])
        return 201, {"action": self.action("change_protection", (SINGULAR[kind], obj))}

    def delete(self, kind, obj):
        if obj.get("protection", {}).get("delete"):
            raise Refused(423, "protected", f"{SINGULAR[kind]} is delete protected")
        oid = obj["id"]
        if kind == "images" and obj["type"] == "system":
            raise Refused(422, "invalid_input", "a system image cannot be deleted")
        if kind == "firewalls" and obj["applied_to"]:
            raise Refused(422, "resource_in_use", "firewall is still applied to a resource")
        if kind in ("floating_ips", "primary_ips") and obj.get("server", obj.get("assignee_id")) is not None:
            raise Refused(422, "must_be_unassigned", "IP is still assigned to a resource")
        if kind == "volumes" and obj["server"] is not None:
            raise Refused(422, "invalid_input", "volume is still attached to a server")
        del self.objects[kind][oid]
        if kind == "networks":
            for holder in list(self.objects["servers"].values()) + list(self.objects["load_balancers"].values()):
                holder["private_net"] = [n for n in holder["private_net"] if n["network"] != oid]
        if kind == "placement_groups":
            for s in self.objects["servers"].values():
                if s["placement_group"] == oid:
                    s["placement_group"] = None
        if kind == "servers":
            return self.delete_server(obj)
        # A Load Balancer's delete answers 201 with an Action
        # (Hetzner's changelog, "Deleting a Load Balancer now returns an
        # Action"); hetzner.hcloud 7.3.0 waits on it (DeleteLoadBalancerResponse).
        if kind == "load_balancers":
            return 201, {"action": self.action("delete_load_balancer", ("load_balancer", obj))}
        return 204, None

    def delete_server(self, obj):
        sid = obj["id"]
        for ip in list(self.objects["primary_ips"].values()):
            if ip["assignee_id"] == sid:
                if ip["auto_delete"]:
                    del self.objects["primary_ips"][ip["id"]]
                else:
                    ip["assignee_id"] = None
        for f in self.objects["floating_ips"].values():
            if f["server"] == sid:
                f["server"] = None
        for v in self.objects["volumes"].values():
            if v["server"] == sid:
                v["server"] = None
        for f in self.objects["firewalls"].values():
            f["applied_to"] = [a for a in f["applied_to"] if not (a["type"] == "server" and a["server"]["id"] == sid)]
        for lb in self.objects["load_balancers"].values():
            lb["targets"] = [t for t in lb["targets"] if not (t["type"] == "server" and t["server"]["id"] == sid)]
        self.initializing.discard(sid)
        return 200, {"action": self.action("delete_server", ("server", obj))}

    def where(self, ref):
        return self.static(LOCATIONS, ref, "location")

    # Creates.

    def create_ssh_keys(self, body):
        self.unique("ssh_keys", body.get("name"))
        try:
            fp = fingerprint(body["public_key"])
        except (KeyError, IndexError, ValueError):
            raise Refused(422, "invalid_input", "invalid public key") from None
        if any(o.get("fingerprint") == fp for o in self.objects["ssh_keys"].values()):
            raise Refused(409, "uniqueness_error", "SSH key with the same fingerprint already exists")
        obj = self.seed("ssh_keys", body["name"], body.get("labels"), public_key=body["public_key"], fingerprint=fp)
        return 201, {"ssh_key": self.view("ssh_keys", obj)}

    def create_networks(self, body):
        self.unique("networks", body.get("name"))
        try:
            ip_range = ipaddress.ip_network(body["ip_range"])
        except (KeyError, ValueError):
            raise Refused(422, "invalid_input", "invalid ip_range") from None
        obj = self.seed("networks", body["name"], body.get("labels"), ip_range=str(ip_range),
                        routes=list(body.get("routes") or []),
                        expose_routes_to_vswitch=bool(body.get("expose_routes_to_vswitch")))
        try:
            for sub in body.get("subnets") or []:
                self.add_subnet(obj, sub)
        except Refused:
            del self.objects["networks"][obj["id"]]
            raise
        return 201, {"network": self.view("networks", obj)}

    def create_firewalls(self, body):
        self.unique("firewalls", body.get("name"))
        rules = firewall_rules(body.get("rules"))
        obj = self.seed("firewalls", body["name"], body.get("labels"), rules=rules)
        actions = [self.action("set_firewall_rules", ("firewall", obj))]
        if body.get("apply_to"):
            actions += self.firewalls_apply_to_resources(obj, {"apply_to": body["apply_to"]})[1]["actions"]
        return 201, {"firewall": self.view("firewalls", obj), "actions": actions}

    def create_placement_groups(self, body):
        self.unique("placement_groups", body.get("name"))
        if body.get("type", "spread") != "spread":
            raise Refused(422, "invalid_input", "type must be spread")
        obj = self.seed("placement_groups", body["name"], body.get("labels"))
        return 201, {"placement_group": self.view("placement_groups", obj), "action": None}

    def create_primary_ips(self, body):
        self.unique("primary_ips", body.get("name"))
        family = body.get("type", "ipv4")
        server = self.find("servers", body["assignee_id"]) if body.get("assignee_id") else None
        if server is None and not body.get("location"):
            raise Refused(422, "invalid_input", "location or assignee_id is required")
        where = server["location"] if server else self.where(body["location"])
        obj = self.seed("primary_ips", body["name"], body.get("labels"), type=family, location=copy.deepcopy(where),
                        ip=self.public_ip(family), auto_delete=bool(body.get("auto_delete", False)))
        action = None
        if server:
            try:
                action = self.primary_ips_assign(obj, {"assignee_id": server["id"]})[1]["action"]
            except Refused:
                del self.objects["primary_ips"][obj["id"]]
                raise
        return 201, {"primary_ip": self.view("primary_ips", obj), "action": action}

    def create_floating_ips(self, body):
        if body.get("name"):
            self.unique("floating_ips", body["name"])
        family = body.get("type")
        if family not in ("ipv4", "ipv6"):
            raise Refused(422, "invalid_input", "type must be ipv4 or ipv6")
        server = self.find("servers", body["server"]) if body.get("server") else None
        if server is None and not body.get("home_location"):
            raise Refused(422, "invalid_input", "home_location or server is required")
        home = server["location"] if server else self.where(body["home_location"])
        obj = self.seed("floating_ips", body.get("name") or f"floating-ip-{self.next_id + 1}", body.get("labels"),
                        type=family, home_location=copy.deepcopy(home), description=body.get("description"),
                        ip=self.public_ip(family, pool="198.51.100"))
        action = None
        if server:
            obj["server"] = server["id"]
            action = self.action("assign_floating_ip", ("floating_ip", obj), ("server", server))
        return 201, {"floating_ip": self.view("floating_ips", obj), "action": action}

    def create_load_balancers(self, body):
        self.unique("load_balancers", body.get("name"))
        lb_kind = self.static(LB_TYPES, body.get("load_balancer_type"), "load balancer type")
        where = self.where(body.get("location") or "fsn1")
        obj = self.seed("load_balancers", body["name"], body.get("labels"), load_balancer_type=lb_kind,
                        location=where, algorithm=dict(body.get("algorithm") or {"type": "round_robin"}))
        obj["public_net"]["enabled"] = body.get("public_interface", True)
        try:
            for service in body.get("services") or []:
                self.load_balancers_add_service(obj, service)
            if body.get("network"):
                self.load_balancers_attach_to_network(obj, {"network": body["network"]})
            for t in body.get("targets") or []:
                self.load_balancers_add_target(obj, t)
        except Refused:
            del self.objects["load_balancers"][obj["id"]]
            raise
        return 201, {"load_balancer": self.view("load_balancers", obj),
                     "action": self.action("create_load_balancer", ("load_balancer", obj))}

    def create_volumes(self, body):
        self.unique("volumes", body.get("name"))
        size = body.get("size")
        if not isinstance(size, int) or size < 10:
            raise Refused(422, "invalid_input", "size must be at least 10 GB")
        server = self.find("servers", body["server"]) if body.get("server") else None
        if server is None and not body.get("location"):
            raise Refused(422, "invalid_input", "location or server is required")
        where = server["location"] if server else self.where(body["location"])
        obj = self.seed("volumes", body["name"], body.get("labels"), size=size, location=copy.deepcopy(where),
                        format=body.get("format"))
        obj["linux_device"] = f"/dev/disk/by-id/scsi-0HC_Volume_{obj['id']}"
        next_actions = []
        if server:
            obj["server"] = server["id"]
            next_actions.append(self.action("attach_volume", ("volume", obj), ("server", server)))
        return 201, {"volume": self.view("volumes", obj), "action": self.action("create_volume", ("volume", obj)),
                     "next_actions": next_actions}

    def create_images(self, body):
        raise Refused(405, "method_not_allowed", "images are made by a server's create_image action")

    def create_servers(self, body):
        self.unique("servers", body.get("name"))
        kind = self.static(SERVER_TYPES, body.get("server_type"), "server type")
        image = next((i for i in IMAGES + list(self.objects["images"].values())
                      if (str(i["id"]) == str(body.get("image")) or i.get("name") == body.get("image"))
                      and i["architecture"] == kind["architecture"]), None)
        if image is None:
            raise Refused(422, "invalid_input", f"image {body.get('image')} not found for {kind['architecture']}")
        where = self.where(body.get("location") or "fsn1")
        keys = [self.find("ssh_keys", k) for k in body.get("ssh_keys") or []]
        networks = [self.find("networks", n) for n in body.get("networks") or []]
        firewalls = [self.find("firewalls", f.get("firewall")) for f in body.get("firewalls") or []]
        volumes = [self.find("volumes", v) for v in body.get("volumes") or []]
        group = self.find("placement_groups", body["placement_group"]) if body.get("placement_group") else None
        public = body.get("public_net") or {}
        given = {}
        for family in ("ipv4", "ipv6"):
            if public.get(family):
                ip = self.find("primary_ips", public[family])
                if ip["assignee_id"] is not None:
                    raise Refused(422, "primary_ip_assigned", "primary IP is already assigned")
                if ip["location"]["name"] != where["name"]:
                    raise Refused(422, "primary_ip_datacenter_mismatch", "primary IP is in another location")
                given[family] = ip
        for v in volumes:
            if v["server"] is not None or v["location"]["name"] != where["name"]:
                raise Refused(422, "invalid_input", f"volume {v['id']} is attached or in another location")
        start = body.get("start_after_create", True)
        sid = self.new_id()
        obj = {**self.blank("servers", sid, body["name"], body.get("labels")), "server_type": kind,
               "location": copy.deepcopy(where), "image": copy.deepcopy(image), "primary_disk_size": kind["disk"],
               "status": "running" if start else "off", "placement_group": group["id"] if group else None}
        self.objects["servers"][sid] = obj
        for family in ("ipv4", "ipv6"):
            ip = given.get(family)
            if ip is None and public.get(f"enable_{family}", True):
                ip = self.seed("primary_ips", f"primary_ip-{self.next_id + 1}", {}, type=family,
                               location=copy.deepcopy(where), ip=self.public_ip(family), auto_delete=True)
            if ip is not None:
                ip["assignee_id"] = sid
                obj["public_net"][family] = self.public_view(ip)
        for f in firewalls:
            f["applied_to"].append({"type": "server", "server": {"id": sid}})
        for v in volumes:
            v["server"] = sid
        next_actions = []
        for n in networks:
            self.attach(obj, n, {})
            next_actions.append(self.action("attach_to_network", ("server", obj), ("network", n)))
        if start:
            self.initializing.add(sid)
            self.boot(obj)
            next_actions.insert(0, self.action("start_server", ("server", obj)))
        return 201, {"server": self.view("servers", obj), "action": self.action("create_server", ("server", obj)),
                     "next_actions": next_actions,
                     "root_password": None if keys else secrets.token_urlsafe(12)}

    def public_view(self, ip):
        if ip["type"] == "ipv4":
            return {"id": ip["id"], "ip": ip["ip"], "blocked": False, "dns_ptr": f"static.{ip['ip']}.example"}
        return {"id": ip["id"], "ip": ip["ip"], "blocked": False, "dns_ptr": []}

    # Networks and addresses inside them.

    def add_subnet(self, network, sub):
        outer = ipaddress.ip_network(network["ip_range"])
        taken = [ipaddress.ip_network(s["ip_range"]) for s in network["subnets"]]
        if sub.get("ip_range"):
            try:
                net = ipaddress.ip_network(sub["ip_range"])
            except ValueError:
                raise Refused(422, "invalid_input", "invalid subnet ip_range") from None
        else:
            net = next((n for n in outer.subnets(new_prefix=24) if not any(n.overlaps(t) for t in taken)), None)
        if net is None or not net.subnet_of(outer) or any(net.overlaps(t) for t in taken):
            raise Refused(422, "invalid_input", "subnet ip_range is outside the network or overlaps another subnet")
        network["subnets"].append({"type": sub.get("type", "cloud"), "ip_range": str(net),
                                   "network_zone": sub.get("network_zone", "eu-central"),
                                   "vswitch_id": sub.get("vswitch_id")})

    def used(self, network):
        out = set()
        for holder in list(self.objects["servers"].values()) + list(self.objects["load_balancers"].values()):
            for n in holder["private_net"]:
                if n["network"] == network["id"]:
                    out |= {n["ip"], *n.get("alias_ips", [])}
        return out

    def free_ip(self, network, zone, wanted=None, ip_range=None):
        """An address of network for a member in zone: wanted when it is in
        a subnet and free, else the first free one. Not free: what a member
        has, and what Hetzner reserves (the first address of the range, the
        gateway; each subnet's network and broadcast address; 172.31.1.1)."""
        gateway = next(ipaddress.ip_network(network["ip_range"]).hosts())
        used = self.used(network) | {"172.31.1.1"}
        subnets = [ipaddress.ip_network(s["ip_range"]) for s in network["subnets"] if s["network_zone"] == zone]
        if ip_range:
            subnets = [s for s in subnets if s.subnet_of(ipaddress.ip_network(ip_range))]
        if wanted:
            ip = ipaddress.ip_address(wanted)
            sub = next((s for s in subnets if ip in s), None)
            if sub is None or ip in (gateway, sub.network_address, sub.broadcast_address) or str(ip) in used:
                raise Refused(422, "ip_not_available", f"{wanted} is not available")
            return str(ip)
        for sub in subnets:
            for ip in sub.hosts():
                if ip != gateway and str(ip) not in used:
                    return str(ip)
        raise Refused(422, "no_subnet_available", "no subnet or IP available")

    def attach(self, holder, network, body):
        ip = self.free_ip(network, holder["location"]["network_zone"], body.get("ip"), body.get("ip_range"))
        entry = {"network": network["id"], "ip": ip}
        if "server_type" in holder:
            entry.update(alias_ips=list(body.get("alias_ips") or []),
                         mac_address=f"86:00:00:{holder['id'] % 256:02x}:{network['id'] % 256:02x}:01")
        holder["private_net"].append(entry)

    def networks_add_subnet(self, obj, body):
        self.add_subnet(obj, body)
        return 201, {"action": self.action("add_subnet", ("network", obj))}

    def networks_delete_subnet(self, obj, body):
        if body.get("ip_range") not in [s["ip_range"] for s in obj["subnets"]]:
            raise Refused(422, "invalid_input", "no such subnet")
        obj["subnets"] = [s for s in obj["subnets"] if s["ip_range"] != body["ip_range"]]
        return 201, {"action": self.action("delete_subnet", ("network", obj))}

    def networks_add_route(self, obj, body):
        obj["routes"].append({"destination": body.get("destination"), "gateway": body.get("gateway")})
        return 201, {"action": self.action("add_route", ("network", obj))}

    def networks_delete_route(self, obj, body):
        obj["routes"] = [r for r in obj["routes"] if r != {"destination": body.get("destination"),
                                                           "gateway": body.get("gateway")}]
        return 201, {"action": self.action("delete_route", ("network", obj))}

    def networks_change_ip_range(self, obj, body):
        new = ipaddress.ip_network(body.get("ip_range", ""))
        if not ipaddress.ip_network(obj["ip_range"]).subnet_of(new):
            raise Refused(422, "invalid_input", "the new ip_range must contain the old one")
        obj["ip_range"] = str(new)
        return 201, {"action": self.action("change_ip_range", ("network", obj))}

    def networks_change_protection(self, obj, body):
        return self.protect("networks", obj, body)

    # Firewalls.

    def firewalls_set_rules(self, obj, body):
        obj["rules"] = firewall_rules(body.get("rules"))
        return 201, {"actions": [self.action("set_firewall_rules", ("firewall", obj))]}

    def firewalls_apply_to_resources(self, obj, body):
        actions = []
        for entry in body.get("apply_to") or []:
            if entry.get("type") == "server":
                server = self.find("servers", (entry.get("server") or {}).get("id"), 404,
                                   "firewall_resource_not_found")
                if any(a["type"] == "server" and a["server"]["id"] == server["id"] for a in obj["applied_to"]):
                    raise Refused(422, "firewall_already_applied", "firewall is already applied")
                obj["applied_to"].append({"type": "server", "server": {"id": server["id"]}})
                actions.append(self.action("apply_firewall", ("firewall", obj), ("server", server)))
            elif entry.get("type") == "label_selector":
                selector = (entry.get("label_selector") or {}).get("selector")
                if any(a.get("label_selector", {}).get("selector") == selector for a in obj["applied_to"]):
                    raise Refused(422, "firewall_already_applied", "firewall is already applied")
                obj["applied_to"].append({"type": "label_selector", "label_selector": {"selector": selector}})
                actions.append(self.action("apply_firewall", ("firewall", obj)))
            else:
                raise Refused(422, "invalid_input", "apply_to type must be server or label_selector")
        return 201, {"actions": actions}

    def firewalls_remove_from_resources(self, obj, body):
        actions = []
        for entry in body.get("remove_from") or []:
            same = [a for a in obj["applied_to"] if a["type"] == entry.get("type")
                    and (a.get("server", {}).get("id") == (entry.get("server") or {}).get("id")
                         if a["type"] == "server" else a.get("label_selector") == entry.get("label_selector"))]
            if not same:
                raise Refused(404, "firewall_resource_not_found", "firewall is not applied there")
            obj["applied_to"] = [a for a in obj["applied_to"] if a not in same]
            actions.append(self.action("remove_firewall", ("firewall", obj)))
        return 201, {"actions": actions}

    # Floating IPs and Primary IPs.

    def floating_ips_assign(self, obj, body):
        if body.get("server") is None:
            return self.floating_ips_unassign(obj, body)
        server = self.find("servers", body["server"])
        if obj["server"] == server["id"]:
            raise Refused(422, "floating_ip_assigned", "floating IP is already assigned to this server")
        if server["location"]["network_zone"] != obj["home_location"]["network_zone"]:
            raise Refused(422, "invalid_input", "server is in another network zone")
        obj["server"] = server["id"]
        return 201, {"action": self.action("assign_floating_ip", ("floating_ip", obj), ("server", server))}

    def floating_ips_unassign(self, obj, body):
        obj["server"] = None
        return 201, {"action": self.action("unassign_floating_ip", ("floating_ip", obj))}

    def floating_ips_change_protection(self, obj, body):
        return self.protect("floating_ips", obj, body)

    def floating_ips_change_dns_ptr(self, obj, body):
        obj["dns_ptr"] = [{"ip": body.get("ip"), "dns_ptr": body.get("dns_ptr")}]
        return 201, {"action": self.action("change_dns_ptr", ("floating_ip", obj))}

    def primary_ips_assign(self, obj, body):
        server = self.find("servers", body.get("assignee_id"))
        if obj["assignee_id"] is not None:
            raise Refused(422, "primary_ip_already_assigned", "primary IP is already assigned")
        if server["status"] != "off":
            raise Refused(422, "server_not_stopped", "the server must be off")
        if server["public_net"][obj["type"]] is not None:
            raise Refused(422, f"server_has_{obj['type']}", f"the server already has an {obj['type']} address")
        obj["assignee_id"] = server["id"]
        server["public_net"][obj["type"]] = self.public_view(obj)
        return 201, {"action": self.action("assign_primary_ip", ("primary_ip", obj), ("server", server))}

    def primary_ips_unassign(self, obj, body):
        server = self.objects["servers"].get(obj["assignee_id"])
        if server is not None:
            if server["status"] != "off":
                raise Refused(422, "server_not_stopped", "the server must be off")
            if any(t["server"]["id"] == server["id"] and not t.get("use_private_ip")
                   for lb in self.objects["load_balancers"].values() for t in self.view_targets(lb)):
                raise Refused(422, "server_is_load_balancer_target", "the server's address is a target")
            server["public_net"][obj["type"]] = None
        obj["assignee_id"] = None
        return 201, {"action": self.action("unassign_primary_ip", ("primary_ip", obj))}

    def primary_ips_change_protection(self, obj, body):
        return self.protect("primary_ips", obj, body)

    def primary_ips_change_dns_ptr(self, obj, body):
        obj["dns_ptr"] = [{"ip": body.get("ip"), "dns_ptr": body.get("dns_ptr")}]
        return 201, {"action": self.action("change_dns_ptr", ("primary_ip", obj))}

    # Volumes.

    def volumes_attach(self, obj, body):
        server = self.find("servers", body.get("server"))
        if obj["server"] is not None:
            raise Refused(422, "invalid_input", "volume is already attached")
        if server["location"]["name"] != obj["location"]["name"]:
            raise Refused(422, "invalid_input", "server is in another location")
        obj["server"] = server["id"]
        return 201, {"action": self.action("attach_volume", ("volume", obj), ("server", server))}

    def volumes_detach(self, obj, body):
        obj["server"] = None
        return 201, {"action": self.action("detach_volume", ("volume", obj))}

    def volumes_resize(self, obj, body):
        if not isinstance(body.get("size"), int) or body["size"] <= obj["size"]:
            raise Refused(422, "invalid_input", "a volume only grows")
        obj["size"] = body["size"]
        return 201, {"action": self.action("resize_volume", ("volume", obj))}

    def volumes_change_protection(self, obj, body):
        return self.protect("volumes", obj, body)

    # Images.

    def images_change_protection(self, obj, body):
        if obj["type"] == "system":
            raise Refused(422, "invalid_input", "a system image has no protection")
        return self.protect("images", obj, body)

    # Load Balancers.

    def load_balancers_add_service(self, obj, body):
        protocol = body.get("protocol", "tcp")
        listen = body.get("listen_port") or {"http": 80, "https": 443}.get(protocol)
        if listen is None:
            raise Refused(422, "invalid_input", "listen_port is required for tcp")
        if listen in [s["listen_port"] for s in obj["services"]]:
            raise Refused(412, "source_port_already_used", f"listen port {listen} is already used")
        dest = body.get("destination_port") or listen
        check = self._health_check({"protocol": "tcp", "port": dest, "interval": 15, "timeout": 10, "retries": 3,
                                    "http": None}, body.get("health_check"))
        obj["services"].append({"protocol": protocol, "listen_port": listen, "destination_port": dest,
                                "proxyprotocol": bool(body.get("proxyprotocol", False)), "health_check": check,
                                "http": body.get("http") if protocol in ("http", "https") else None})
        return 201, {"action": self.action("add_service", ("load_balancer", obj))}

    def load_balancers_update_service(self, obj, body):
        service = next((s for s in obj["services"] if s["listen_port"] == body.get("listen_port")), None)
        if service is None:
            raise Refused(422, "invalid_input", f"no service on listen port {body.get('listen_port')}")
        for field in ("protocol", "destination_port", "proxyprotocol", "http"):
            if field in body:
                service[field] = body[field]
        if "health_check" in body:
            service["health_check"] = self._health_check(service["health_check"], body["health_check"])
        return 201, {"action": self.action("update_service", ("load_balancer", obj))}

    @staticmethod
    def _health_check(current, body):
        """A service's health check with body's fields over current's. An http
        check's http object has every field the API shows (cloud.spec.json,
        LoadBalancerServiceHealthCheck: domain and response null when unset,
        which hcloud-python reads by key), and a partial http in an update
        changes only the fields it names, as the API does."""
        body = body or {}
        check = {**current, **{k: v for k, v in body.items() if k != "http"}}
        if body.get("http") is not None or (check.get("protocol") == "http" and check.get("http") is None):
            check["http"] = {"domain": None, "path": "/", "response": None, "status_codes": ["2??", "3??"],
                             "tls": False, **(current.get("http") or {}), **(body.get("http") or {})}
        return check

    def load_balancers_delete_service(self, obj, body):
        if body.get("listen_port") not in [s["listen_port"] for s in obj["services"]]:
            raise Refused(422, "invalid_input", f"no service on listen port {body.get('listen_port')}")
        obj["services"] = [s for s in obj["services"] if s["listen_port"] != body["listen_port"]]
        return 201, {"action": self.action("delete_service", ("load_balancer", obj))}

    def target_of(self, body):
        kind = body.get("type")
        if kind == "server":
            server = self.find("servers", (body.get("server") or {}).get("id"))
            return {"type": "server", "server": {"id": server["id"]},
                    "use_private_ip": bool(body.get("use_private_ip"))}
        if kind == "label_selector":
            return {"type": "label_selector", "label_selector": {"selector": body["label_selector"]["selector"]},
                    "use_private_ip": bool(body.get("use_private_ip"))}
        if kind == "ip":
            return {"type": "ip", "ip": {"ip": body["ip"]["ip"]}}
        raise Refused(422, "invalid_input", "target type must be server, label_selector or ip")

    def load_balancers_add_target(self, obj, body):
        target = self.target_of(body)
        if target.get("use_private_ip") and not obj["private_net"]:
            raise Refused(422, "load_balancer_not_attached_to_network", "the load balancer has no network")
        if any({k: v for k, v in t.items() if k != "use_private_ip"} ==
               {k: v for k, v in target.items() if k != "use_private_ip"} for t in obj["targets"]):
            raise Refused(422, "target_already_defined", "the target is already defined")
        obj["targets"].append(target)
        return 201, {"action": self.action("add_target", ("load_balancer", obj))}

    def load_balancers_remove_target(self, obj, body):
        target = self.target_of(body)
        same = [t for t in obj["targets"] if {k: v for k, v in t.items() if k != "use_private_ip"} ==
                {k: v for k, v in target.items() if k != "use_private_ip"}]
        if not same:
            raise Refused(422, "invalid_input", "no such target")
        obj["targets"] = [t for t in obj["targets"] if t not in same]
        return 201, {"action": self.action("remove_target", ("load_balancer", obj))}

    def load_balancers_attach_to_network(self, obj, body):
        network = self.find("networks", body.get("network"), 404, "not_found")
        if obj["private_net"]:
            raise Refused(422, "load_balancer_already_attached", "the load balancer is already attached to a network")
        self.attach(obj, network, body)
        return 201, {"action": self.action("attach_load_balancer_to_network", ("load_balancer", obj),
                                           ("network", network))}

    def load_balancers_detach_from_network(self, obj, body):
        network = self.find("networks", body.get("network"), 404, "not_found")
        obj["private_net"] = [n for n in obj["private_net"] if n["network"] != network["id"]]
        return 201, {"action": self.action("detach_load_balancer_from_network", ("load_balancer", obj),
                                           ("network", network))}

    def load_balancers_change_algorithm(self, obj, body):
        if body.get("type") not in ("round_robin", "least_connections"):
            raise Refused(422, "invalid_input", "algorithm must be round_robin or least_connections")
        obj["algorithm"] = {"type": body["type"]}
        return 201, {"action": self.action("change_algorithm", ("load_balancer", obj))}

    def load_balancers_change_type(self, obj, body):
        obj["load_balancer_type"] = self.static(LB_TYPES, body.get("load_balancer_type"), "load balancer type")
        return 201, {"action": self.action("change_load_balancer_type", ("load_balancer", obj))}

    def load_balancers_enable_public_interface(self, obj, body):
        obj["public_net"]["enabled"] = True
        return 201, {"action": self.action("enable_public_interface", ("load_balancer", obj))}

    def load_balancers_disable_public_interface(self, obj, body):
        if not obj["private_net"]:
            raise Refused(422, "load_balancer_not_attached_to_network", "the load balancer has no network")
        obj["public_net"]["enabled"] = False
        return 201, {"action": self.action("disable_public_interface", ("load_balancer", obj))}

    def load_balancers_change_protection(self, obj, body):
        return self.protect("load_balancers", obj, body)

    def load_balancers_change_dns_ptr(self, obj, body):
        obj["public_net"]["ipv4"]["dns_ptr"] = body.get("dns_ptr")
        return 201, {"action": self.action("change_dns_ptr", ("load_balancer", obj))}

    # Servers.

    def boot(self, server, rebuilt=False):
        """A boot: into rescue when it is enabled, which ends it, else the
        disk. rebuilt: the disk was written again just before (a rebuild),
        said in the boot's entry."""
        into = "rescue" if server["rescue_enabled"] else "disk"
        server["rescue_enabled"] = False
        server["status"] = "running"
        self.boots.append({"server": server["id"], "into": into, **({"rebuilt": True} if rebuilt else {})})

    def servers_poweron(self, obj, body):
        if obj["status"] != "running":
            self.boot(obj)
        return 201, {"action": self.action("start_server", ("server", obj))}

    def servers_reboot(self, obj, body):
        self.boot(obj)
        return 201, {"action": self.action("reboot_server", ("server", obj))}

    def servers_reset(self, obj, body):
        self.boot(obj)
        return 201, {"action": self.action("reset_server", ("server", obj))}

    def servers_poweroff(self, obj, body):
        obj["status"] = "off"
        return 201, {"action": self.action("stop_server", ("server", obj))}

    def servers_shutdown(self, obj, body):
        obj["status"] = "off"
        return 201, {"action": self.action("shutdown_server", ("server", obj))}

    def servers_enable_rescue(self, obj, body):
        if body.get("type", "linux64") != "linux64":
            raise Refused(422, "invalid_input", "rescue type must be linux64")
        for k in body.get("ssh_keys") or []:
            self.find("ssh_keys", k)
        obj["rescue_enabled"] = True
        return 201, {"root_password": secrets.token_urlsafe(12),
                     "action": self.action("enable_rescue", ("server", obj))}

    def servers_disable_rescue(self, obj, body):
        obj["rescue_enabled"] = False
        return 201, {"action": self.action("disable_rescue", ("server", obj))}

    def servers_rebuild(self, obj, body):
        if obj["protection"]["rebuild"]:
            raise Refused(423, "protected", "server is rebuild protected")
        image = next((i for i in IMAGES + list(self.objects["images"].values())
                      if (str(i["id"]) == str(body.get("image")) or i.get("name") == body.get("image"))
                      and i["architecture"] == obj["server_type"]["architecture"]), None)
        if image is None:
            raise Refused(422, "invalid_input", f"image {body.get('image')} not found")
        obj["image"] = copy.deepcopy(image)
        self.boot(obj, rebuilt=True)  # off, the image written, then a boot: into rescue when it is enabled
        return 201, {"root_password": None, "action": self.action("rebuild_server", ("server", obj))}

    def servers_create_image(self, obj, body):
        kind = body.get("type", "snapshot")
        if kind not in ("snapshot", "backup"):
            raise Refused(422, "invalid_input", "type must be snapshot or backup")
        source = obj["image"] or {}
        image = self.seed("images", None, body.get("labels"), type=kind, description=body.get("description") or "",
                          disk_size=obj["server_type"]["disk"], created_from={"id": obj["id"], "name": obj["name"]},
                          bound_to=obj["id"] if kind == "backup" else None,
                          os_flavor=source.get("os_flavor", "unknown"), os_version=source.get("os_version"),
                          architecture=obj["server_type"]["architecture"])
        return 201, {"image": self.view("images", image),
                     "action": self.action("create_image", ("server", obj), ("image", image))}

    def servers_attach_to_network(self, obj, body):
        network = self.find("networks", body.get("network"), 404, "not_found")
        if network["id"] in [n["network"] for n in obj["private_net"]]:
            raise Refused(422, "server_already_attached", "the server is already attached to the network")
        self.attach(obj, network, body)
        return 201, {"action": self.action("attach_to_network", ("server", obj), ("network", network))}

    def servers_detach_from_network(self, obj, body):
        network = self.find("networks", body.get("network"), 404, "not_found")
        if network["id"] not in [n["network"] for n in obj["private_net"]]:
            raise Refused(422, "invalid_input", "the server is not attached to the network")
        obj["private_net"] = [n for n in obj["private_net"] if n["network"] != network["id"]]
        return 201, {"action": self.action("detach_from_network", ("server", obj), ("network", network))}

    def servers_change_protection(self, obj, body):
        return self.protect("servers", obj, body)

    def servers_change_type(self, obj, body):
        if obj["status"] != "off":
            raise Refused(422, "server_not_stopped", "the server must be off")
        obj["server_type"] = self.static(SERVER_TYPES, body.get("server_type"), "server type")
        if body.get("upgrade_disk", True):
            obj["primary_disk_size"] = obj["server_type"]["disk"]
        return 201, {"action": self.action("change_server_type", ("server", obj))}

    def servers_add_to_placement_group(self, obj, body):
        group = self.find("placement_groups", body.get("placement_group"))
        if obj["status"] != "off":
            raise Refused(422, "server_not_stopped", "the server must be off")
        if obj["placement_group"] is not None:
            raise Refused(422, "already_in_placement_group", "the server is in a placement group already")
        obj["placement_group"] = group["id"]
        return 201, {"action": self.action("add_to_placement_group", ("server", obj))}

    def servers_remove_from_placement_group(self, obj, body):
        obj["placement_group"] = None
        return 201, {"action": self.action("remove_from_placement_group", ("server", obj))}

    def servers_enable_backup(self, obj, body):
        obj["backup_window"] = "22-02"
        return 201, {"action": self.action("enable_backup", ("server", obj))}

    def servers_disable_backup(self, obj, body):
        obj["backup_window"] = None
        return 201, {"action": self.action("disable_backup", ("server", obj))}
