# The stub Hetzner Cloud API

`server.py`: the Hetzner Cloud API in memory, on 127.0.0.1, for `mainbus test`.
Never the real API. It is the one stub of every suite that talks to Hetzner:
`tests/hcloud_smoke` (the smoke role's own urllib module) and this suite
(the `hetzner.hcloud` collection), and the provider layer's suites of
ADR-0038 after them. Shapes and error codes follow Hetzner's spec,
<https://docs.hetzner.cloud/cloud.spec.json>.

```python
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hcloud_stub"))
from server import Stub

stub = Stub(token, read_token=read_token).start()
# a module: api_endpoint (HCLOUD_ENDPOINT) = stub.url, HCLOUD_TOKEN = token
stub.stop()
```

`stub.url` ends in `/v1`, as `https://api.hetzner.cloud/v1` does.

For a suite that is a playbook, `serve.py` runs the stub as a process of
its own, with a control API on another loopback port (its docstring has
the calls: the log, the objects, the boots, seed, fail, quit):

```sh
STUB_TOKEN=<write> STUB_READ_TOKEN=<read> python tests/hcloud_stub/serve.py <state.json>
# state.json: {"url": <the stub's /v1>, "control": <the control API>, "pid": ...}
```

`tests/hcloud_reserve/stub_run.yml`, `tests/hcloud_image/stub_run.yml` and
`tests/hcloud_nodes/stub_run.yml` start it with `async` and stop it with
`POST /quit`; it ends by itself after `STUB_LIFETIME` seconds (600). Its
control API also shows `stub.boots` (`GET /boots`), for the order of a
server's boots into rescue or its disk. `tests/hcloud_nodes/stub_ssh.py`
answers as a server would from `GET /objects` and `GET /boots`: the rescue
system after a boot into rescue, the node's own system after a boot from
its disk.

## What it answers

- **Tokens.** `token` is the project's Read & Write token. `read_token`,
  when given, is a Read token: GET answers, any other method `403
  forbidden` and changes nothing. No token or another one: `401
  unauthorized`.
- **Resources**, each with labels, list filters (`name`,
  `label_selector`, and `fingerprint`, `ip`, `status`, `type`,
  `architecture` where Hetzner has them), pagination (`page`, `per_page`
  up to 50, `meta.pagination`), GET, PUT (name, labels and the few other
  fields Hetzner lets change) and DELETE:
  - `networks`, with the actions `add_subnet` (a free /24 when no range is
    given), `delete_subnet`, `add_route`, `delete_route`,
    `change_ip_range` and `change_protection`;
  - `firewalls`: `set_rules`, `apply_to_resources`,
    `remove_from_resources` (servers and label selectors); a rule is kept
    with every field of the spec (`destination_ips`, `source_ips`,
    `port`, `description`), as the collection reads it, and a wrong
    direction or protocol, or tcp or udp without a port, answers `422
    invalid_input`;
  - `placement_groups`, `ssh_keys` (the MD5 fingerprint, unique);
  - `primary_ips`: `assign` and `unassign` (only while the server is
    off), `change_protection`, `change_dns_ptr`;
  - `floating_ips`: `assign` (one call moves it from another server, as on
    Hetzner), `unassign`, `change_protection`, `change_dns_ptr`;
  - `load_balancers`: `add_service`, `update_service`, `delete_service`,
    `add_target`, `remove_target` (server, label selector, ip;
    `use_private_ip` only once the Load Balancer has a network),
    `attach_to_network` (a fixed `ip` or the first free one),
    `detach_from_network`, `change_algorithm`, `change_type`,
    `enable_public_interface`, `disable_public_interface`,
    `change_protection`, `change_dns_ptr`; a label selector target lists
    the servers it matches, each with a health status per service;
  - `servers`: create with or without `start_after_create`, with ssh keys,
    networks, firewalls, volumes, a placement group and given Primary IPs
    (or new ones, `auto_delete`); `poweron`, `poweroff`, `shutdown`,
    `reboot`, `reset`, `enable_rescue`, `disable_rescue`, `rebuild`,
    `create_image` (a labelled snapshot), `attach_to_network` (a fixed
    `ip`), `detach_from_network`, `change_type` (only while off),
    `add_to_placement_group`, `remove_from_placement_group`,
    `enable_backup`, `disable_backup`, `change_protection`;
  - `volumes`: `attach` (same location), `detach`, `resize` (grow only),
    `change_protection`;
  - `images`: the system image `ubuntu-24.04` (x86 and arm) and the
    snapshots servers made; `change_protection`; PUT only on a snapshot
    or backup (`422 invalid_input` on a system image, as the spec says).
- **Static lists:** `locations` (fsn1, nbg1, hel1, ash), `server_types`
  (cax11, cx23, cx13 deprecated, cpx22, cx33 not orderable, cpx42),
  `load_balancer_types` (lb11, lb21, lb31), `pricing`.
- **Actions** are returned finished (`success`) and kept: `GET /actions/{id}`
  and `GET /actions?id=`, per resource type (`GET /servers/actions`, ...)
  and per resource (`GET /servers/{id}/actions`).
- **Deletes** answer `204`, but a server's answers `200` and a Load
  Balancer's `201` with their Action (Hetzner's changelog; hetzner.hcloud 7.3.0 waits on both).
- **Hetzner's rules:** a name unique per kind (`409 uniqueness_error`);
  delete protection (`423 protected`, and rebuild protection on
  `rebuild`); an assigned Floating IP or Primary IP is not deleted (`422
  must_be_unassigned`); a Firewall still
  applied is not deleted (`422 resource_in_use`); a Network's delete
  detaches its members; a fixed private address must be free and not
  reserved (the first of the range, a subnet's network and broadcast
  address, 172.31.1.1: `422 ip_not_available`); a second attach answers
  `server_already_attached` or `load_balancer_already_attached`.
- **Boots:** a server that boots (create with start, `poweron` from off,
  `reboot`, `reset`) boots into rescue when rescue is enabled, which ends
  it, else its disk; `rebuild` writes the new image and boots, so into
  rescue when it is enabled (the spec's rule for any boot; to be
  confirmed live), else the new image. `stub.boots` lists each
  boot, `{"server": id, "into": "rescue"}` or `"disk"`, with
  `"rebuilt": true` for a rebuild's boot (its disk written again).
- **RateLimit headers** on every answer (`RateLimit-Limit` 3600,
  `-Remaining`, `-Reset`).

## Switches for the tests

| Switch | What it does |
|---|---|
| `stub.rate_limit(n)` | The next n requests answer `429 rate_limit_exceeded`, `RateLimit-Remaining: 0`, `RateLimit-Reset` an hour ahead, before the token is looked at, doing nothing |
| `stub.server_error(n, status)` | The next n requests answer that 5xx with Hetzner's code (500 `server_error`, 502 `bad_gateway`, 503 `unavailable`, 504 `timeout`), doing nothing |
| `stub.fail["POST /firewalls"] = (422, "invalid_input")` | That error once, for that method and path (a trailing `*` matches any rest of the path) |
| `stub.lose["POST /servers"] = 504` | Does the request, then answers that status instead (a lost answer), once |
| `stub.redirect["GET /locations"] = url` | `302` to url, once |
| `stub.page_size = 1` | Lists one object per page |
| `stub.ignore_selector = True` | Lists every object whatever the label selector (an API that answers more than asked) |
| `stub.target_health[server_id] = "unhealthy"` | That server's health as a Load Balancer target |
| `stub.seed(kind, name, labels, **fields)` | Adds an object nobody created in the test |

What it saw: `stub.log`, one entry per request (`method`, `path`,
`query`, `body`, `auth_ok`, `token` as `"write"`, `"read"` or `None`, the
`status` answered), never the `Authorization` header; `stub.objects[kind]`
and `stub.left(kind)`, what exists; `stub.view(kind, obj)`, an object as
the API shows it.

## Simpler than Hetzner

- Everything happens at once: no action is ever `running`, no `423
  locked`, no `409 conflict` unless a test asks for it with `stub.fail`.
  The one exception: the first `GET /servers/{id}` of a server created
  with a start answers `initializing` (the smoke role's wait).
- Public addresses come from documentation ranges: Primary IPv4 and Load
  Balancers 203.0.113.0/24, Floating IPv4 198.51.100.0/24, IPv6
  2001:db8::/32.
- Where the spec names no error code, the stub answers `422
  invalid_input`: a Volume deleted or attached while attached, a Volume
  and server in different locations, a Floating IP assigned outside its
  network zone, an unknown subnet, service or target.
- Assigning a Floating IP to the server that has it answers `422
  floating_ip_assigned` (the spec's code for an assigned one); to another
  server it moves.
- No certificates, ISOs, metrics, Storage Boxes, DNS zones or datacenters.

## Its test

`test_stub.py` (`mainbus test --suite hcloud_stub`) runs the pinned collection's
`firewall`, `server`, `floating_ip` and `volume` modules through ansible-playbook
against the stub (create, a second run that changes nothing, absent, a 403
for each write with the Read token, check mode with the Read token), then
the rules and switches above over plain HTTP. It needs the `hcloud` extra
of `pyproject.toml` (`uv run --extra hcloud`) and the collection in
`.collections` (`mainbus deps` or `mainbus test` installs `requirements.yml`).
