"""The stub Hetzner Cloud API (tests/hcloud_stub/server.py), offline, against
the real hetzner.hcloud collection. Part of mainbus test.

The pinned collection (requirements.yml, installed into .collections by mainbus
deps and mainbus test) runs its firewall, server, floating_ip and volume modules through
ansible-playbook on this host against the stub on 127.0.0.1: create, a second
run that changes nothing, absent (a Volume also grown, and asked smaller,
which the module only warns about), and a 403 for every write with the
project's Read token (and a check mode run with it that writes nothing). So
what the stub answers is what the collection reads, and the provider layer's
suites can rely on it. Then the stub's own rules and switches over plain
HTTP: label selectors, delete protection, 422 must_be_unassigned, Primary IPs
only on a server that is off, fixed private addresses, subnets, Firewall rules
and a Firewall in use, a Network's delete, the Load Balancer's network,
targets and their health, rescue boots (a rebuild's too), snapshots, system
images that cannot be updated, actions, pagination, 429 with
RateLimit-* headers and 5xx for the next N requests, and the request log.

Needs the hcloud extra (requests, python-dateutil): the suite runs with
uv run --extra hcloud. Never calls the real Hetzner API; both tokens are
random throwaways, and every run checks they show in no output and no log
entry.
"""

import base64
import json
import os
import random
import re
import string
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from server import IMAGES, Stub  # noqa: E402

VENV_BIN = Path(sys.executable).parent
# The release in the comment after the commit.
PINNED = re.search(r"- name: hetzner\.hcloud\n(?:    .*\n)*?    version: [0-9a-f]{40}  # (\S+)\n",
                   (ROOT / "requirements.yml").read_text())[1]
# Installed from requirements.yml by mainbus deps and mainbus test, not committed.
COLLECTION = ROOT.joinpath(".collections", "ansible_collections", "hetzner", "hcloud", "MANIFEST.json")
failures = []
outputs = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def new_token():
    return "".join(random.SystemRandom().choice(string.ascii_letters + string.digits) for _ in range(64))


TOKEN, READ_TOKEN = new_token(), new_token()


def api(stub, method, path, body=None, token=TOKEN):
    """One request to the stub: (status, json or None, headers)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(stub.url + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw, status, headers = r.read(), r.status, r.headers
    except urllib.error.HTTPError as e:
        raw, status, headers = e.read(), e.code, e.headers
    return status, (json.loads(raw) if raw else None), headers


def code(doc):
    return ((doc or {}).get("error") or {}).get("code")


def play(stub, tasks, token=TOKEN, endpoint="env", check_mode=False):
    """Runs tasks on localhost with ansible-playbook, the token in
    HCLOUD_TOKEN only. endpoint "env": the stub in HCLOUD_ENDPOINT; "param":
    api_endpoint through module_defaults (group/hetzner.hcloud.all), with no
    HCLOUD_ENDPOINT. Returns (returncode, {task name: result})."""
    playbook = {"name": "hetzner.hcloud against the stub", "hosts": "localhost", "connection": "local",
                "gather_facts": False, "vars": {"ansible_python_interpreter": "{{ ansible_playbook_python }}"},
                "tasks": tasks}
    if endpoint == "param":
        playbook["module_defaults"] = {"group/hetzner.hcloud.all": {"api_endpoint": stub.url}}
    with tempfile.TemporaryDirectory(prefix="mainbus-hcloud-stub-") as tmp:
        path = Path(tmp) / "play.yml"
        path.write_text(yaml.safe_dump([playbook], sort_keys=False))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HCLOUD_", "ANSIBLE_"))}
        env.update(HCLOUD_TOKEN=token, ANSIBLE_STDOUT_CALLBACK="ansible.posix.json", ANSIBLE_NO_TARGET_SYSLOG="True",
                   ANSIBLE_LOCALHOST_WARNING="False", ANSIBLE_INVENTORY_UNPARSED_WARNING="False")
        if endpoint == "env":
            env["HCLOUD_ENDPOINT"] = stub.url
        p = subprocess.run([str(VENV_BIN / "ansible-playbook"), "-i", "localhost,", str(path),
                            *(["--check"] if check_mode else [])], cwd=ROOT, env=env, capture_output=True,
                           text=True, check=False, timeout=600)
    outputs.append(p.stdout + p.stderr)
    try:
        doc = json.loads(p.stdout)
        results = {t["task"]["name"]: t["hosts"]["localhost"] for t in doc["plays"][0]["tasks"]}
    except (ValueError, KeyError, IndexError):
        print(p.stdout[-3000:], p.stderr[-3000:])
        results = {}
    return p.returncode, results


def task(name, module, args, **extra):
    return {"name": name, f"hetzner.hcloud.{module}": args, **extra}


def changed(results, name):
    r = results.get(name) or {}
    return not r.get("failed") and r.get("changed") is True


def unchanged(results, name):
    r = results.get(name) or {}
    return bool(r) and not r.get("failed") and r.get("changed") is False


def failed_with(results, name, word):
    r = results.get(name) or {}
    return r.get("failed") is True and word in json.dumps(r)


def calls(stub, since=0):
    return [f"{r['method']} {r['path'].removeprefix('/v1')}" for r in stub.log[since:]]


def named(stub, kind, name):
    return next((o for o in stub.objects[kind].values() if o.get("name") == name), None)


def collection_runs(stub):
    s = stub
    _, net, _ = api(s, "POST", "/networks", {"name": "mb-test", "ip_range": "10.0.0.0/16", "labels": {},
                                             "subnets": [{"type": "cloud", "network_zone": "eu-central",
                                                          "ip_range": "10.0.1.0/24"}]})
    api(s, "POST", "/placement_groups", {"name": "mb-test-spread", "type": "spread"})
    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
    pub = "ssh-ed25519 " + base64.b64encode(blob).decode() + " test"
    api(s, "POST", "/ssh_keys", {"name": "mb-test-key", "public_key": pub})
    first = {"name": "mb-test-1", "server_type": "cx23", "image": "ubuntu-24.04", "location": "fsn1",
             "ssh_keys": ["mb-test-key"], "private_networks": ["mb-test"], "firewalls": ["mb-test-nodes"],
             "placement_group": "mb-test-spread", "enable_ipv6": False, "labels": {"mainbus/env": "test"},
             "delete_protection": True, "rebuild_protection": True}
    rescue = {"name": "mb-test-2", "server_type": "cx23", "image": "ubuntu-24.04", "location": "fsn1",
              "ssh_keys": ["mb-test-key"], "rescue_mode": "linux64", "enable_ipv6": False}

    nodes = {"name": "mb-test-nodes", "labels": {"mainbus/env": "test"},
             "rules": [{"direction": "in", "protocol": "tcp", "port": "22", "source_ips": ["0.0.0.0/0", "::/0"],
                        "description": "ssh"},
                       {"direction": "in", "protocol": "icmp", "source_ips": ["0.0.0.0/0"]}]}

    # hetzner.hcloud.firewall and server, the endpoint as a module default.
    rc, res = play(s, [
        task("firewall created", "firewall", nodes),
        task("firewall again", "firewall", nodes),
        task("server created", "server", {**first, "state": "present"}),
        task("server again", "server", {**first, "state": "present"}),
        task("server created off, rescue on", "server", {**rescue, "state": "created"}),
        task("server started into rescue", "server", {**rescue, "state": "started"}),
        task("server absent while protected", "server", {"name": "mb-test-1", "state": "absent"},
             ignore_errors=True),
        task("server protection lifted", "server", {**first, "delete_protection": False,
                                                    "rebuild_protection": False}),
        task("server absent", "server", {"name": "mb-test-1", "state": "absent"}),
        task("server absent again", "server", {"name": "mb-test-1", "state": "absent"}),
    ], endpoint="param")
    rules = ((res.get("firewall again") or {}).get("hcloud_firewall") or {}).get("rules") or []
    check(changed(res, "firewall created") and unchanged(res, "firewall again")
          and [(r.get("protocol"), r.get("port"), r.get("destination_ips")) for r in rules]
          == [("tcp", "22", []), ("icmp", None, [])],
          f"firewall: created with its rules, every field shown; a second run changes nothing ({rules})")
    fw = {"firewall": named(s, "firewalls", "mb-test-nodes") or {"id": 0}}
    r1 = (res.get("server created") or {}).get("hcloud_server") or {}
    check(rc == 0 and changed(res, "server created") and r1.get("status") == "running"
          and r1.get("server_type") == "cx23" and r1.get("location") == "fsn1" and r1.get("delete_protection") is True
          and r1.get("placement_group") == "mb-test-spread" and r1.get("labels") == {"mainbus/env": "test"}
          and r1.get("ipv4_address", "").startswith("203.0.113.") and r1.get("ipv6") is None
          and [n.get("name") for n in r1.get("private_networks_info") or []] == ["mb-test"]
          and str((r1.get("private_networks_info") or [{}])[0].get("ip", "")).startswith("10.0.1."),
          f"server: created running, with its network, Primary IPv4, placement group and protection ({r1})")
    check(unchanged(res, "server again"), "server: a second run changes nothing")
    r2 = (res.get("server started into rescue") or {}).get("hcloud_server") or {}
    mine = [c for c in calls(s) if "/actions/" in c and c.startswith("POST /servers/")]
    check(changed(res, "server created off, rescue on") and changed(res, "server started into rescue")
          and r2.get("status") == "running" and r2.get("rescue_enabled") is False
          and [b["into"] for b in s.boots if b["server"] == r2.get("id")] == ["rescue"]
          and [c.rsplit("/", 1)[1] for c in mine] == ["change_protection", "enable_rescue", "poweron",
                                                      "change_protection"],
          f"server: state created then started with rescue_mode boots once, into rescue ({mine}, {s.boots})")
    check(failed_with(res, "server absent while protected", "protected") and named(s, "servers", "mb-test-1") is None
          and changed(res, "server protection lifted") and changed(res, "server absent")
          and unchanged(res, "server absent again"),
          "server: absent refused while protected (423), then deleted, then nothing to do")
    gone = r1.get("id")
    check(not [o for o in s.objects["primary_ips"].values() if o["assignee_id"] == gone]
          and not [a for a in s.objects["firewalls"][fw["firewall"]["id"]]["applied_to"]
                   if a.get("server", {}).get("id") == gone]
          and not [m for m in s.view("networks", s.objects["networks"][net["network"]["id"]])["servers"]
                   if m == gone],
          "server: its delete removed its Primary IP (auto_delete) and its Firewall and Network memberships")

    # hetzner.hcloud.floating_ip and volume, the endpoint in HCLOUD_ENDPOINT.
    _, other, _ = api(s, "POST", "/servers", {"name": "mb-test-3", "server_type": "cx23", "image": "ubuntu-24.04",
                                              "location": "fsn1", "public_net": {"enable_ipv6": False}})
    vpn = {"name": "mb-test-vpn", "type": "ipv4", "labels": {"mainbus/env": "test"}}
    data = {"name": "mb-test-data", "size": 10, "labels": {"mainbus/env": "test"}}
    start = len(s.log)
    rc, res = play(s, [
        task("floating ip created", "floating_ip", {**vpn, "home_location": "fsn1", "delete_protection": True}),
        task("floating ip again", "floating_ip", {**vpn, "home_location": "fsn1", "delete_protection": True}),
        task("floating ip assigned", "floating_ip", {**vpn, "server": "mb-test-2"}),
        task("floating ip assigned again", "floating_ip", {**vpn, "server": "mb-test-2"}),
        task("floating ip moved", "floating_ip", {**vpn, "server": "mb-test-3", "force": True}),
        task("floating ip absent without force", "floating_ip", {"name": "mb-test-vpn", "state": "absent"}),
        task("floating ip absent while protected", "floating_ip",
             {"name": "mb-test-vpn", "state": "absent", "force": True}, ignore_errors=True),
        task("floating ip unprotected", "floating_ip", {**vpn, "server": "mb-test-2", "delete_protection": False}),
        task("floating ip absent", "floating_ip", {"name": "mb-test-vpn", "state": "absent", "force": True}),
        task("floating ip absent again", "floating_ip", {"name": "mb-test-vpn", "state": "absent"}),
        task("volume created", "volume", {**data, "location": "fsn1", "format": "ext4"}),
        task("volume again", "volume", {**data, "location": "fsn1", "format": "ext4"}),
        task("volume attached", "volume", {**data, "server": "mb-test-2"}),
        task("volume attached again", "volume", {**data, "server": "mb-test-2"}),
        # What hcloud_nodes relies on (ADR-0038; hcloud.volumes): a larger
        # size grows a Volume by one resize, a smaller one only warns.
        task("volume grown", "volume", {**data, "size": 20, "server": "mb-test-2"}),
        task("volume asked smaller", "volume", {**data, "size": 10, "server": "mb-test-2"}),
        task("volume absent", "volume", {"name": "mb-test-data", "state": "absent"}),
        task("volume absent again", "volume", {"name": "mb-test-data", "state": "absent"}),
    ])
    fip = (res.get("floating ip created") or {}).get("hcloud_floating_ip") or {}
    moved = calls(s, start)
    check(rc == 0 and changed(res, "floating ip created") and fip.get("home_location") == "fsn1"
          and fip.get("ip", "").startswith("198.51.100.") and str(fip.get("delete_protection")).lower() == "true"
          and unchanged(res, "floating ip again"),
          f"floating ip: created with its home location and protection; a second run changes nothing ({fip})")
    assigns = [i for i, c in enumerate(moved) if c.endswith("/actions/assign")]
    check(changed(res, "floating ip assigned") and unchanged(res, "floating ip assigned again")
          and changed(res, "floating ip moved") and len(assigns) == 3
          and not [c for c in moved[:assigns[1]] if c.endswith("/actions/unassign")],
          f"floating ip: assigned, kept, then moved to another server by one assign, no unassign ({moved})")
    check(unchanged(res, "floating ip absent without force") and "assigned" in json.dumps(
        res.get("floating ip absent without force")) and failed_with(res, "floating ip absent while protected",
                                                                    "protected"),
          "floating ip: absent on an assigned address only warns; with force but protected it fails (423)")
    writes = [c for c in moved if c.startswith(("POST /floating_ips", "DELETE /floating_ips"))]
    check(changed(res, "floating ip unprotected") and changed(res, "floating ip absent")
          and unchanged(res, "floating ip absent again") and named(s, "floating_ips", "mb-test-vpn") is None
          and writes[-2].endswith("/actions/unassign") and writes[-1].startswith("DELETE ")
          and not [r for r in s.log[start:] if r["status"] == 422],
          "floating ip: absent with force unassigns, then deletes; no 422 must_be_unassigned on the way")
    vol = (res.get("volume attached") or {}).get("hcloud_volume") or {}
    check(changed(res, "volume created") and unchanged(res, "volume again") and changed(res, "volume attached")
          and vol.get("server") == "mb-test-2" and vol.get("linux_device", "").startswith("/dev/disk/by-id/scsi-0HC_")
          and unchanged(res, "volume attached again") and changed(res, "volume absent")
          and unchanged(res, "volume absent again") and not s.objects["volumes"],
          f"volume: created, unchanged, attached, unchanged, detached and deleted, then nothing to do ({vol})")
    resizes = [c for c in moved if c.endswith("/actions/resize")]
    smaller = res.get("volume asked smaller") or {}
    check(changed(res, "volume grown") and (res["volume grown"].get("hcloud_volume") or {}).get("size") == 20
          and unchanged(res, "volume asked smaller") and (smaller.get("hcloud_volume") or {}).get("size") == 20
          and "Shrinking of volumes is not supported" in json.dumps(smaller.get("warnings") or [])
          and len(resizes) == 1,
          f"volume: a larger size grows it with one resize, a smaller one only warns and keeps it ({resizes})")

    # The project's Read token: every write answers 403 and nothing changes.
    _, keep_fip, _ = api(s, "POST", "/floating_ips", {"name": "mb-test-keep", "type": "ipv4", "home_location": "fsn1"})
    _, keep_vol, _ = api(s, "POST", "/volumes", {"name": "mb-test-keep", "size": 10, "location": "fsn1"})
    before = json.dumps(s.objects, sort_keys=True)
    start = len(s.log)
    rc, res = play(s, [
        task("server with the read token", "server", {**rescue, "labels": {"changed": "yes"}}, ignore_errors=True),
        task("floating ip with the read token", "floating_ip",
             {"name": "mb-test-keep", "home_location": "fsn1", "type": "ipv4", "labels": {"changed": "yes"}},
             ignore_errors=True),
        task("volume with the read token", "volume", {"name": "mb-test-keep", "state": "absent"},
             ignore_errors=True),
    ], token=READ_TOKEN)
    writes = [r for r in s.log[start:] if r["method"] != "GET"]
    check(all(failed_with(res, n, "forbidden") for n in ("server with the read token",
                                                         "floating ip with the read token",
                                                         "volume with the read token"))
          and len(writes) == 3 and all(r["status"] == 403 and r["token"] == "read" for r in writes)
          and json.dumps(s.objects, sort_keys=True) == before,
          f"read token: server, floating ip and volume writes each answered 403, nothing changed ({writes})")
    start = len(s.log)
    rc, res = play(s, [task("server in check mode", "server", {**rescue, "name": "mb-test-9"})],
                   token=READ_TOKEN, check_mode=True)
    check(rc == 0 and changed(res, "server in check mode") and all(r["method"] == "GET" for r in s.log[start:])
          and named(s, "servers", "mb-test-9") is None,
          "read token: check mode reports the server it would create, with GETs only")
    del keep_fip, keep_vol, other


def http_rules(stub):
    s = stub
    status, doc, _ = api(s, "GET", "/servers", token=None)
    check(status == 401 and code(doc) == "unauthorized" and api(s, "GET", "/servers", token="x" * 64)[0] == 401,
          "auth: no token or an unknown one answers 401")
    status, doc, headers = api(s, "GET", "/locations")
    check(status == 200 and headers.get("RateLimit-Limit") == "3600"
          and headers.get("RateLimit-Remaining", "").isdigit() and headers.get("RateLimit-Reset", "").isdigit(),
          "rate limit: every answer carries RateLimit-Limit, -Remaining and -Reset")

    s.rate_limit(2)
    first = api(s, "POST", "/ssh_keys", {"name": "during-429", "public_key": "ssh-ed25519 AAAAC3Nz x"})
    second = api(s, "GET", "/servers")
    third = api(s, "GET", "/servers")
    reset = int(first[2].get("RateLimit-Reset", 0))
    check(first[0] == 429 and code(first[1]) == "rate_limit_exceeded" and first[2].get("RateLimit-Remaining") == "0"
          and reset > time.time() and second[0] == 429 and third[0] == 200
          and named(s, "ssh_keys", "during-429") is None,
          "rate limit: the next 2 requests answer 429 with Remaining 0 and a Reset ahead, change nothing, then 200")

    s.server_error(2, 503)
    first = api(s, "POST", "/placement_groups", {"name": "during-5xx", "type": "spread"})
    second = api(s, "GET", "/servers")
    check(first[0] == 503 and code(first[1]) == "unavailable" and second[0] == 503
          and api(s, "GET", "/servers")[0] == 200 and named(s, "placement_groups", "during-5xx") is None,
          "5xx: the next 2 requests answer 503 unavailable and change nothing, then 200")
    codes = []
    for st in (500, 502, 504):
        s.server_error(1, st)
        codes.append(code(api(s, "GET", "/servers")[1]))
    check(codes == ["server_error", "bad_gateway", "timeout"], f"5xx: each status with Hetzner's error code ({codes})")

    before = json.dumps(s.objects, sort_keys=True)
    answers = [api(s, m, p, b, token=READ_TOKEN)[0:2] for m, p, b in
               (("POST", "/ssh_keys", {"name": "ro", "public_key": "ssh-ed25519 AAAAC3Nz y"}),
                ("PUT", "/networks/1", {"labels": {}}), ("DELETE", "/networks/1", None))]
    check(api(s, "GET", "/servers", token=READ_TOKEN)[0] == 200
          and all(st == 403 and code(d) == "forbidden" for st, d in answers)
          and json.dumps(s.objects, sort_keys=True) == before,
          f"read token: GET answers, POST, PUT and DELETE answer 403 forbidden and change nothing ({answers})")

    for name, labels in (("sel-a", {"env": "a", "role": "node"}), ("sel-b", {"env": "b", "role": "lb"}),
                         ("sel-c", {"env": "a"}), ("sel-d", {})):
        s.seed("placement_groups", name, {"t": "sel", **labels})

    def names(selector):
        q = urllib.request.quote("t=sel," + selector)
        return sorted(o["name"] for o in api(s, "GET", f"/placement_groups?label_selector={q}")[1]["placement_groups"])
    want = {"env=a": ["sel-a", "sel-c"], "env==a": ["sel-a", "sel-c"], "env!=a": ["sel-b", "sel-d"],
            "role": ["sel-a", "sel-b"], "!role": ["sel-c", "sel-d"], "role in (node,lb)": ["sel-a", "sel-b"],
            "env notin (a)": ["sel-b", "sel-d"], "env=a,role": ["sel-a"], "env in (a,b),!role": ["sel-c"]}
    got = {sel: names(sel) for sel in want}
    check(got == want, f"label selectors: =, ==, !=, k, !k, in, notin and lists of them ({got})")
    page = api(s, "GET", "/placement_groups?per_page=1&page=2")[1]
    check(len(page["placement_groups"]) == 1 and page["meta"]["pagination"]["page"] == 2
          and page["meta"]["pagination"]["total_entries"] >= 3, "pagination: per_page and page, with meta")

    # Servers: created off or started, rescue, boots, a snapshot, actions.
    _, off, _ = api(s, "POST", "/servers", {"name": "off-1", "server_type": "cx23", "image": "ubuntu-24.04",
                                            "location": "fsn1", "start_after_create": False,
                                            "labels": {"mainbus/node": "yes"}})
    sid = off["server"]["id"]
    check(off["server"]["status"] == "off" and not [a for a in off["next_actions"] if a["command"] == "start_server"]
          and not [b for b in s.boots if b["server"] == sid],
          "server: start_after_create false creates it off, with no start action and no boot")
    api(s, "POST", f"/servers/{sid}/actions/enable_rescue", {"type": "linux64"})
    api(s, "POST", f"/servers/{sid}/actions/poweron")
    after = api(s, "GET", f"/servers/{sid}")[1]["server"]
    api(s, "POST", f"/servers/{sid}/actions/reboot")
    check(after["status"] == "running" and after["rescue_enabled"] is False
          and [b["into"] for b in s.boots if b["server"] == sid] == ["rescue", "disk"],
          f"server: the boot after enable_rescue goes into rescue and ends it; the next boots the disk ({s.boots})")
    status, snap, _ = api(s, "POST", f"/servers/{sid}/actions/create_image",
                          {"type": "snapshot", "description": "node image", "labels": {"mainbus/os": "x"}})
    listed = api(s, "GET", "/images?type=snapshot&label_selector=mainbus%2Fos%3Dx")[1]["images"]
    check(status == 201 and snap["image"]["type"] == "snapshot" and [i["id"] for i in listed] == [snap["image"]["id"]]
          and listed[0]["created_from"]["id"] == sid and api(s, "GET", "/images?name=ubuntu-24.04")[1]["images"],
          "server: create_image makes a labelled snapshot, listed by type and label; system images stay listed")
    api(s, "POST", f"/images/{snap['image']['id']}/actions/change_protection", {"delete": True})
    check(code(api(s, "DELETE", f"/images/{snap['image']['id']}")[1]) == "protected", "image: protected, not deleted")
    action_id = snap["action"]["id"]
    one = api(s, "GET", f"/actions/{action_id}")[1]
    server_actions = api(s, "GET", "/servers/actions?per_page=50")[1]["actions"]
    check(one["action"]["status"] == "success" and one["action"]["finished"]
          and action_id in [a["id"] for a in server_actions]
          and all(r["type"] == "server" for a in server_actions for r in a["resources"][:1])
          and api(s, "GET", f"/servers/{sid}/actions/{action_id}")[0] == 200,
          "actions: returned finished, listed per resource type and per resource")
    api(s, "POST", f"/servers/{sid}/actions/change_protection", {"rebuild": True})
    refused = api(s, "POST", f"/servers/{sid}/actions/rebuild", {"image": "ubuntu-24.04"})
    api(s, "POST", f"/servers/{sid}/actions/change_protection", {"rebuild": False})
    rebuilt = api(s, "POST", f"/servers/{sid}/actions/rebuild", {"image": str(snap["image"]["id"])})
    check(code(refused[1]) == "protected" and rebuilt[0] == 201 and rebuilt[1]["action"]["command"] == "rebuild_server"
          and api(s, "GET", f"/servers/{sid}")[1]["server"]["image"]["id"] == snap["image"]["id"]
          and s.boots[-1] == {"server": sid, "into": "disk", "rebuilt": True},
          "server: rebuild refused while rebuild protection is on (423); lifted, it boots the snapshot")
    api(s, "POST", f"/servers/{sid}/actions/enable_rescue", {"type": "linux64"})
    api(s, "POST", f"/servers/{sid}/actions/rebuild", {"image": "ubuntu-24.04"})
    check(s.boots[-1] == {"server": sid, "into": "rescue", "rebuilt": True}
          and api(s, "GET", f"/servers/{sid}")[1]["server"]["rescue_enabled"] is False,
          "server: a rebuild with rescue enabled boots into rescue, as any boot does, and ends it")
    system = f"/images/{IMAGES[0]['id']}"
    put = api(s, "PUT", system, {"labels": {"mine": "yes"}, "description": "mine"})
    shown = api(s, "GET", system)[1]["image"]
    check(put[0] == 422 and shown["labels"] == {} and shown["description"] == IMAGES[0]["name"]
          and IMAGES[0]["labels"] == {},
          "image: a system image cannot be updated (422), and stays as it was")

    # Fixed private addresses.
    _, net, _ = api(s, "POST", "/networks", {"name": "fixed", "ip_range": "10.0.0.0/16",
                                             "subnets": [{"type": "cloud", "network_zone": "eu-central",
                                                          "ip_range": "10.0.1.0/24"},
                                                         {"type": "cloud", "network_zone": "eu-central",
                                                          "ip_range": "10.0.2.0/24"}]})
    nid = net["network"]["id"]
    attached = api(s, "POST", f"/servers/{sid}/actions/attach_to_network", {"network": nid, "ip": "10.0.1.11"})
    _, two, _ = api(s, "POST", "/servers", {"name": "off-2", "server_type": "cx23", "image": "ubuntu-24.04",
                                            "location": "fsn1", "start_after_create": False,
                                            "labels": {"mainbus/node": "yes"}})
    taken = api(s, "POST", f"/servers/{two['server']['id']}/actions/attach_to_network", {"network": nid,
                                                                                        "ip": "10.0.1.11"})
    gateway = api(s, "POST", f"/servers/{two['server']['id']}/actions/attach_to_network", {"network": nid,
                                                                                          "ip": "10.0.0.1"})
    again = api(s, "POST", f"/servers/{sid}/actions/attach_to_network", {"network": nid})
    check(attached[0] == 201 and api(s, "GET", f"/servers/{sid}")[1]["server"]["private_net"][0]["ip"] == "10.0.1.11"
          and code(taken[1]) == "ip_not_available" and code(gateway[1]) == "ip_not_available"
          and code(again[1]) == "server_already_attached",
          "network: a fixed address is given; a taken or reserved one, or a second attach, answers 422")
    api(s, "POST", f"/servers/{two['server']['id']}/actions/attach_to_network", {"network": nid, "ip": "10.0.1.12"})

    # Load Balancer: network, targets by label with private IPs, services.
    _, lb, _ = api(s, "POST", "/load_balancers", {
        "name": "lb", "load_balancer_type": "lb11", "location": "fsn1", "labels": {},
        "services": [{"protocol": "tcp", "listen_port": 6443, "destination_port": 6443, "proxyprotocol": False}]})
    lid = lb["load_balancer"]["id"]
    target = {"type": "label_selector", "label_selector": {"selector": "mainbus/node=yes"}, "use_private_ip": True}
    early = api(s, "POST", f"/load_balancers/{lid}/actions/add_target", target)
    net_lb = api(s, "POST", f"/load_balancers/{lid}/actions/attach_to_network", {"network": nid, "ip": "10.0.2.10"})
    added = api(s, "POST", f"/load_balancers/{lid}/actions/add_target", target)
    twice = api(s, "POST", f"/load_balancers/{lid}/actions/add_target", target)
    dup = api(s, "POST", f"/load_balancers/{lid}/actions/add_service",
              {"protocol": "tcp", "listen_port": 6443, "destination_port": 6443})
    view = api(s, "GET", f"/load_balancers/{lid}")[1]["load_balancer"]
    resolved = view["targets"][0]["targets"] if view["targets"] else []
    check(code(early[1]) == "load_balancer_not_attached_to_network" and net_lb[0] == 201 and added[0] == 201
          and code(twice[1]) == "target_already_defined" and code(dup[1]) == "source_port_already_used"
          and view["private_net"] == [{"network": nid, "ip": "10.0.2.10"}]
          and view["public_net"]["ipv4"]["ip"].startswith("203.0.113.")
          and sorted(t["server"]["id"] for t in resolved) == sorted([sid, two["server"]["id"]])
          and all(h["status"] == "healthy" and h["listen_port"] == 6443 for t in resolved for h in t["health_status"]),
          "load balancer: private targets need its network; attached at 10.0.2.10 its label target resolves "
          "to both servers, healthy; a duplicate target or listen port is refused")
    # An http health check (mainbus reserve's on 6443): every field of its http
    # object shown, as hcloud-python reads them by key; a partial update
    # changes only what it names.
    readyz = {"protocol": "http", "port": 6443, "interval": 3, "timeout": 2, "retries": 2,
              "http": {"path": "/readyz", "tls": True, "status_codes": ["200"]}}
    api(s, "POST", f"/load_balancers/{lid}/actions/update_service", {"listen_port": 6443, "health_check": readyz})
    api(s, "POST", f"/load_balancers/{lid}/actions/update_service",
        {"listen_port": 6443, "health_check": {"interval": 10, "http": {"path": "/livez"}}})
    hc = api(s, "GET", f"/load_balancers/{lid}")[1]["load_balancer"]["services"][0]["health_check"]
    check(hc == {**readyz, "interval": 10,
                 "http": {"domain": None, "path": "/livez", "response": None, "status_codes": ["200"], "tls": True}},
          f"load balancer: an http health check shows every http field, and an update changes only those it names "
          f"({hc})")
    api(s, "POST", f"/load_balancers/{lid}/actions/update_service", {"listen_port": 6443, "health_check": readyz})
    s.target_health[sid] = "unhealthy"
    health = api(s, "GET", f"/load_balancers/{lid}")[1]["load_balancer"]["targets"][0]["targets"]
    del s.target_health[sid]
    check({t["server"]["id"]: [h["status"] for h in t["health_status"]] for t in health}
          == {sid: ["unhealthy"], two["server"]["id"]: ["healthy"]},
          "load balancer: stub.target_health sets one target's health, per service")

    # Subnets, Firewall rules and a Firewall in use.
    _, sn, _ = api(s, "POST", "/networks", {"name": "subnets", "ip_range": "10.1.0.0/16"})
    snid = sn["network"]["id"]
    zone = {"type": "cloud", "network_zone": "eu-central"}
    free = api(s, "POST", f"/networks/{snid}/actions/add_subnet", zone)
    overlap = api(s, "POST", f"/networks/{snid}/actions/add_subnet", {**zone, "ip_range": "10.1.0.0/25"})
    outside = api(s, "POST", f"/networks/{snid}/actions/add_subnet", {**zone, "ip_range": "10.2.0.0/24"})
    api(s, "POST", f"/networks/{snid}/actions/add_subnet", {**zone, "ip_range": "10.1.5.0/24"})
    dropped = api(s, "POST", f"/networks/{snid}/actions/delete_subnet", {"ip_range": "10.1.0.0/24"})
    subnets = api(s, "GET", f"/networks/{snid}")[1]["network"]["subnets"]
    check(free[0] == 201 and code(overlap[1]) == "invalid_input" and code(outside[1]) == "invalid_input"
          and dropped[0] == 201 and [(x["ip_range"], x["gateway"]) for x in subnets] == [("10.1.5.0/24", "10.1.0.1")],
          f"network: add_subnet takes a free /24 or the range asked, refuses an overlap or a range outside; "
          f"delete_subnet removes one ({subnets})")
    bad = [code(api(s, "POST", "/firewalls", {"name": "bad", "rules": [r]})[1]) for r in
           ({"direction": "sideways", "protocol": "tcp", "port": "1", "source_ips": ["0.0.0.0/0"]},
            {"direction": "in", "protocol": "tcp", "source_ips": ["0.0.0.0/0"]},
            {"direction": "in", "protocol": "smtp", "port": "25", "source_ips": ["0.0.0.0/0"]})]
    selector = {"type": "label_selector", "label_selector": {"selector": "mainbus/node=yes"}}
    _, fwd, _ = api(s, "POST", "/firewalls", {"name": "in-use", "apply_to": [selector], "rules": [
        {"direction": "in", "protocol": "tcp", "port": "443", "source_ips": ["0.0.0.0/0"]}]})
    fwid = fwd["firewall"]["id"]
    on_server = api(s, "GET", f"/servers/{sid}")[1]["server"]["public_net"]["firewalls"]
    in_use = api(s, "DELETE", f"/firewalls/{fwid}")
    api(s, "POST", f"/firewalls/{fwid}/actions/remove_from_resources", {"remove_from": [selector]})
    check(bad == ["invalid_input"] * 3 and fwd["firewall"]["rules"] == [
              {"direction": "in", "protocol": "tcp", "port": "443", "source_ips": ["0.0.0.0/0"], "destination_ips": [],
               "description": None}]
          and {"id": fwid, "status": "applied"} in on_server and code(in_use[1]) == "resource_in_use"
          and api(s, "DELETE", f"/firewalls/{fwid}")[0] == 204,
          f"firewall: a rule with a wrong direction or protocol, or tcp without a port, answers 422; a rule shows "
          f"every field; applied by label it shows on the server; deleted only once removed ({bad})")

    # Delete protection and must_be_unassigned.
    _, fip, _ = api(s, "POST", "/floating_ips", {"name": "vpn", "type": "ipv4", "server": sid})
    fid = fip["floating_ip"]["id"]
    refused = api(s, "DELETE", f"/floating_ips/{fid}")
    api(s, "POST", f"/floating_ips/{fid}/actions/unassign")
    check(fip["floating_ip"]["server"] == sid and refused[0] == 422 and code(refused[1]) == "must_be_unassigned"
          and api(s, "DELETE", f"/floating_ips/{fid}")[0] == 204,
          "floating ip: an assigned one answers 422 must_be_unassigned to its delete; unassigned, it goes")
    _, run, _ = api(s, "POST", "/servers", {"name": "running-1", "server_type": "cx23", "image": "ubuntu-24.04",
                                            "location": "fsn1", "public_net": {"enable_ipv6": False}})
    pid = run["server"]["public_net"]["ipv4"]["id"]
    api(s, "PUT", f"/primary_ips/{pid}", {"auto_delete": False})
    refused = api(s, "DELETE", f"/primary_ips/{pid}")
    running = api(s, "POST", f"/primary_ips/{pid}/actions/unassign")
    api(s, "POST", f"/servers/{run['server']['id']}/actions/poweroff")
    unassigned = api(s, "POST", f"/primary_ips/{pid}/actions/unassign")
    check(code(refused[1]) == "must_be_unassigned" and code(running[1]) == "server_not_stopped"
          and unassigned[0] == 201 and api(s, "GET", f"/servers/{run['server']['id']}")[1]["server"]["public_net"][
              "ipv4"] is None and api(s, "DELETE", f"/primary_ips/{pid}")[0] == 204,
          "primary ip: assigned, its delete answers 422 must_be_unassigned; unassign only once the server is off")
    _, vol, _ = api(s, "POST", "/volumes", {"name": "v", "size": 10, "location": "fsn1"})
    vid = vol["volume"]["id"]
    api(s, "POST", f"/volumes/{vid}/actions/change_protection", {"delete": True})
    protected = api(s, "DELETE", f"/volumes/{vid}")
    api(s, "POST", f"/volumes/{vid}/actions/change_protection", {"delete": False})
    check(protected[0] == 423 and code(protected[1]) == "protected" and api(s, "DELETE", f"/volumes/{vid}")[0] == 204,
          "delete protection: a protected volume answers 423 protected; lifted, it is deleted")
    deleted = api(s, "DELETE", f"/networks/{nid}")
    check(deleted[0] == 204 and api(s, "GET", f"/servers/{sid}")[1]["server"]["private_net"] == []
          and api(s, "GET", f"/load_balancers/{lid}")[1]["load_balancer"]["private_net"] == [],
          "network: its delete detaches its servers and its Load Balancer, as Hetzner's does")
    lb_gone = api(s, "DELETE", f"/load_balancers/{lid}")
    check(lb_gone[0] == 201 and lb_gone[1]["action"]["command"] == "delete_load_balancer"
          and api(s, "GET", f"/load_balancers/{lid}")[0] == 404,
          "load balancer: its delete answers 201 with an Action (Hetzner's changelog)")
    sizes = api(s, "GET", "/load_balancer_types?name=lb11")[1]["load_balancer_types"]
    check([t["name"] for t in sizes] == ["lb11"] and api(s, "GET", "/locations?name=hel1")[1]["locations"][0][
        "country"] == "FI", "static: load balancer types and locations, filtered by name")


def main():
    if not COLLECTION.exists() or json.loads(COLLECTION.read_text())["collection_info"]["version"] != PINNED:
        print(f"FAIL hetzner.hcloud {PINNED} (requirements.yml) is not in .collections; mainbus deps or mainbus test "
              f"installs it ({COLLECTION})")
        sys.exit(1)
    stub = Stub(TOKEN, read_token=READ_TOKEN).start()
    try:
        collection_runs(stub)
        http_rules(stub)
    finally:
        stub.stop()
    text = "\n".join(outputs) + json.dumps(stub.log)
    check(TOKEN not in text and READ_TOKEN not in text and "Authorization" not in json.dumps(stub.log),
          "the tokens are in no output and no log entry, nor the Authorization header")
    print("\nall passed" if not failures else f"\n{len(failures)} failed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
