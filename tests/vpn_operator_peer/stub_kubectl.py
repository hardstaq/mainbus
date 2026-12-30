#!/usr/bin/env python3
"""A stand-in for kubectl in tests/vpn_operator_peer/stub_run.yml.

Answers `wait kustomization/wg-portal`, its `get` (the Ready message of a
Kustomization that depends on authentik) and the wg-portal REST API calls the
vpn_operator_peer role makes through `kubectl exec ... -- bash -c <script>
api <METHOD> <PATH>`, the way wg-portal v2.4.0 answers them (status code on
the last line, as files/api.sh prints it). State lives in files next to this
script: interface.json, peers.json, and ready (absent: Flux not Ready).
The VPN resolver's gate reads the source's revision (revision, default
rev-2), the revision each of vpn-dns and wg-portal applied (applied-<name>,
default the source's) and vpn-dns-available (absent: the Deployment is not
available). Every call is appended to calls.
"""

import json
import sys
from pathlib import Path

HERE = Path(sys.argv[0]).resolve().parent
args = sys.argv[1:]
with open(HERE / "calls", "a") as f:
    f.write(" ".join(args[-2:] if "exec" in args else args) + "\n")


def answer(body, code):
    print(body if isinstance(body, str) else json.dumps(body))
    print(code, end="")
    sys.exit(0)


def state(name, default):
    f = HERE / name
    return f.read_text().strip() if f.exists() else default


if "wait" in args and "deploy/vpn-dns" in args:
    sys.exit(0 if (HERE / "vpn-dns-available").exists() else 1)
if "wait" in args:
    sys.exit(0 if (HERE / "ready").exists() else 1)
if "get" in args and "gitrepository/mainbus" in args:
    print(state("revision", "rev-2"), end="")
    sys.exit(0)
if "get" in args and any("lastAppliedRevision" in a for a in args):
    ks = next(a for a in args if a.startswith("kustomization/")).split("/", 1)[1]
    print(f"{state('applied-' + ks, state('revision', 'rev-2'))} True", end="")
    sys.exit(0)
if "get" in args and "kustomization/wg-portal" in args:
    print("dependency 'flux-system/authentik' is not ready", end="")
    sys.exit(0)
if "exec" not in args:
    sys.exit(1)
# wg-portal's pod restarting: as many refused calls as the file says.
if int(state("restarting", "0")):
    (HERE / "restarting").write_text(str(int(state("restarting", "0")) - 1))
    sys.exit("error: unable to upgrade connection: container not found")

method, path = args[-2], args[-1]
iface_f, peers_f = HERE / "interface.json", HERE / "peers.json"
peers = json.loads(peers_f.read_text()) if peers_f.exists() else []
PREPARED = {"Identifier": "wg0", "DisplayName": "wg0", "Mode": "server", "PrivateKey": "SERVER-PRIVATE",
            "PublicKey": "SERVER-PUBLIC", "ListenPort": 51820, "Addresses": ["10.44.0.1/24"], "Mtu": 1420,
            "PeerDefNetwork": ["10.44.0.0/24"], "PeerDefDns": [], "PeerDefDnsSearch": [], "PeerDefEndpoint": "",
            "PeerDefAllowedIPs": ["10.44.0.0/24"], "PeerDefMtu": 1420, "PeerDefPersistentKeepalive": 16}

if (method, path) == ("GET", "/interface/by-id/wg0"):
    if iface_f.exists():
        answer(iface_f.read_text(), 200)
    answer({"Code": 404, "Message": "failed to load interface: record not found"}, 404)
if (method, path) == ("GET", "/interface/prepare"):
    answer(PREPARED, 200)
if (method, path) in (("POST", "/interface/new"), ("PUT", "/interface/by-id/wg0")):
    body = json.loads(sys.stdin.read())
    iface_f.write_text(json.dumps(body))
    answer(body, 200)
if (method, path) == ("GET", "/peer/by-interface/wg0"):
    answer(peers, 200)
if (method, path) == ("POST", "/provisioning/new-peer"):
    req = json.loads(sys.stdin.read())
    # A real public key has + / and =, which the query string must survive.
    peer = {"Identifier": "Pub+Key/Operator=", "DisplayName": req["DisplayName"], "PrivateKey": "PEER-PRIVATE",
            "InterfaceIdentifier": req["InterfaceIdentifier"]}
    peers_f.write_text(json.dumps(peers + [peer]))
    answer(peer, 200)
if method == "GET" and path.startswith("/provisioning/data/peer-config?PeerId="):
    pid = path.split("=", 1)[1]
    if pid != "Pub%2BKey/Operator%3D":
        answer({"Code": 404, "Message": f"unknown peer {pid}"}, 404)
    iface = json.loads(iface_f.read_text())
    answer("[Interface]\nPrivateKey = PEER-PRIVATE\nAddress = 10.44.0.2/32\n"
           f"DNS = {', '.join(iface['PeerDefDns'] + iface['PeerDefDnsSearch'])}\n\n[Peer]\n"
           f"Endpoint = {iface['PeerDefEndpoint']}\nAllowedIPs = {', '.join(iface['PeerDefAllowedIPs'])}\n", 200)
answer({"Code": 404, "Message": "no such route in the stub"}, 404)
