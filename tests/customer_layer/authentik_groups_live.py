"""Proves in local Docker that a customer admin creates no group and cannot shape
group ancestry, on the pinned authentik image with the repository's own blueprints. No
cluster, no installation, no lab is touched.

    uv run python tests/customer_layer/authentik_groups_live.py [--from-ref REF] [--keep]
        [--only master,upgrade,fresh]

Needs docker (or the daemon's socket) and the images the release file pins (it
pulls them when they are missing). Not part of mainbus test: it takes about five
minutes and a docker daemon, like tests/customer_layer/policy_live.py (kind) and
network_live.py (a lab); the expected output is kept in
tests/customer_layer/authentik_groups_live.expected, and the README of
platform/authentik says when to run it (before a release that changes the
customer-admin role, or authentik's version).

What it runs (every container is named authentik-nogroup-<scenario>-<part> and
removed at the end unless --keep; the users it makes exist only inside the
scratch database, never in an installation):

  master   A database that gets the blueprints of --from-ref (default: the
           commit before the change, f92db14e) and a customer admin holding only
           the role customer-admin: the hole, reproduced (a group created with
           mainbus-vpn-users, mainbus-admins or customer-admins as its parent,
           201; what a user put in it gains; no alert), plus the groups and the
           user an installation of that day would have left behind.
  upgrade  The same database, now given the blueprints of this checkout, which a
           running worker applies: the role keeps add_group (a blueprint only
           adds) and the old groups keep change_group; the initial permissions
           shrink by themselves; scripts/authentik_customer_rights.py (mode check,
           the code mainbus smoke runs) fails; mode revoke removes what is left;
           the matrix below; the old hidden group is repaired by the "operator"
           and the check passes.
  fresh    An empty database given the blueprints of this checkout: the matrix.

The matrix: what the customer admin's API calls answer (status codes), what must
be refused, what must still work, and what is left open on purpose (the user
side: a customer admin puts a user it made in a group; the groups claim, the
alert and the README say so). The alert policy of the checkout is evaluated on
the real events of those calls, through authentik's PolicyEngine as
event_trigger_handler does.

Two rows go further, and run in the fresh phase after the matrix:

  worker    A probe notification rule (local transport) bound to the same policy
            records what authentik's WORKER decides, with the worker's latency,
            which the synchronous PolicyEngine above cannot show: a user created
            or changed and then deleted within the latency is gone when the worker
            reads the event (the policy fires on that),
            and a membership added and removed again with the user kept looks
            clean (an accepted gap, measured: any window shorter than the
            worker's latency at that moment, which is not bounded).
  impostor  A user a customer admin made, appointed customer admin by the
            operator, renames itself to an operator's name that has no account:
            the check mode fails on it; with the operator's real account in place
            the rename is refused.

Every container, network and temporary directory it makes is removed at the end.

authentik 2026.11: a role entry gives exactly the
app_label.codename it names, where 2026.8 gave the codename in every app, so the
role no longer gets Django's twin rows auth.add_group and auth.view_group. The
checks below expect them only on an image before 2026.11 (TWINS). Since 2026.11
an automated install needs AUTHENTIK_WEB__BASE_URL, as the HelmRelease sets it.
tests/customer_layer/authentik_upgrade_live.py is the sibling that upgrades a
2026.8.7 database with every blueprint to the pinned image.
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]
sys.path.append(str(ROOT / "tests"))
import newest_release  # noqa: E402
BP_DIR = ROOT / "platform/authentik/blueprints"
BLUEPRINTS = ["groups.yaml", "customer-admins.yaml", "customer-groups.yaml", "authentik-alerts.yaml"]
BP_NAMES = ["MainBus - Groups", "MainBus - Customer admins", "MainBus - Customer groups",
            "MainBus - authentik invariant alerts"]
FLUX = {"${operator_usernames}": "op1", "${mainbus_environment}": "scratch", "${mainbus_stage}": "lab"}
DEFAULT_REF = "f92db14e"
TOKEN = "nogroupcatoken0123456789"
# Whether the image's role serializer adds Django's auth.* twin of a permission (authentik up to 2026.8); set in main.
TWINS = True
DECLARED_GLOBAL = []
failures = []
rows = []
procs = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg, flush=True)


def sh(*args, input=None, timeout=300, check_rc=True):
    p = subprocess.run(args, input=input, capture_output=True, text=True, timeout=timeout)
    if check_rc and p.returncode != 0:
        raise SystemExit(f"{' '.join(args[:4])}: exit {p.returncode}: {(p.stderr or p.stdout)[-600:]}")
    return p


def releases():
    doc = yaml.safe_load(newest_release.PATH.read_text())
    return doc["identity"]["authentik"]["image"], doc["db"]["postgresql"]["image"]


def image_version(image):
    """(2026, 11) from ghcr.io/goauthentik/server:2026.11.0@sha256:..."""
    tag = image.split("@")[0].rsplit(":", 1)[1]
    return tuple(int(x) for x in tag.split(".")[:2])


def blueprint_text(name, ref):
    """A blueprint as Flux would give it to authentik, its variables substituted (fictitious ones)."""
    path = f"platform/authentik/blueprints/{name}"
    text = (ROOT / path).read_text() if ref is None else sh("git", "-C", str(ROOT), "show", f"{ref}:{path}").stdout
    for var, value in FLUX.items():
        text = text.replace(var, value)
    return text


class Stack:
    """PostgreSQL, authentik's server and its worker, on a network of their own."""

    def __init__(self, tag, ak_image, pg_image, prefix="authentik-nogroup", blueprints=None, names=None,
                 text=None, extra_env=()):
        self.tag, self.ak, self.pg = tag, ak_image, pg_image
        self.name = f"{prefix}-{tag}"
        self.blueprints, self.names = blueprints or BLUEPRINTS, names or BP_NAMES
        self.text = text or blueprint_text
        self.dir = Path(tempfile.mkdtemp(prefix=f"{prefix}-{tag}-"))
        (self.dir / "blueprints").mkdir()
        self.port = None
        # AUTHENTIK_WEB__BASE_URL: required since authentik 2026.11 for an automated install (the HelmRelease sets
        # it, platform/authentik/README.md, "Base URL"); harmless before.
        self.env = ["-e", "AUTHENTIK_SECRET_KEY=scratchscratchscratchscratchscratch0123456789",
                    "-e", "AUTHENTIK_WEB__BASE_URL=https://auth.scratch.test", *extra_env,
                    "-e", f"AUTHENTIK_POSTGRESQL__HOST={self.name}-db", "-e", "AUTHENTIK_POSTGRESQL__USER=authentik",
                    "-e", "AUTHENTIK_POSTGRESQL__PASSWORD=scratch", "-e", "AUTHENTIK_POSTGRESQL__NAME=authentik",
                    "-e", "AUTHENTIK_ERROR_REPORTING__ENABLED=false", "-e", "AUTHENTIK_DISABLE_UPDATE_CHECK=true",
                    "-e", "AUTHENTIK_DISABLE_STARTUP_ANALYTICS=true",
                    "-e", "AUTHENTIK_BOOTSTRAP_PASSWORD=scratchpw", "-e", "AUTHENTIK_BOOTSTRAP_TOKEN=scratchtoken0123456789"]

    def put_blueprints(self, ref):
        for old in (self.dir / "blueprints").glob("*.yaml"):
            old.unlink()
        for name in self.blueprints:
            (self.dir / "blueprints" / name).write_text(self.text(name, ref))

    def start(self, ref):
        self.put_blueprints(ref)
        self.start_db()
        self.start_server()
        if not self.wait_ready():
            raise SystemExit("authentik's server did not become ready")
        self.start_worker()

    def start_db(self):
        # UTF8 with the C locale, as CloudNativePG's initdb makes the platform database. A bare initdb in this image
        # makes SQL_ASCII, on which psycopg returns bytes for text: authentik 2026.11.0's start-up migration that turns
        # JIT off (lifecycle/system_migrations/disable_jit.py) then fails with "SQL identifier parts must be strings",
        # and authentik deprecates any encoding but UTF8 (release notes of 2026.11).
        sh("docker", "network", "create", self.name)
        (self.dir / "db.sh").write_text(
            "echo scratch >/tmp/pw\ninitdb -D /tmp/pgdata -E UTF8 --locale=C --auth=scram-sha-256 --pwfile=/tmp/pw "
            "-U authentik >/dev/null\n"
            "echo \"listen_addresses = '*'\" >> /tmp/pgdata/postgresql.conf\n"
            "echo 'host all all all scram-sha-256' >> /tmp/pgdata/pg_hba.conf\nexec postgres -D /tmp/pgdata\n")
        sh("docker", "run", "-d", "--name", f"{self.name}-db", "--network", self.name, "-v", f"{self.dir}/db.sh:/db.sh:ro",
           "--entrypoint", "bash", self.pg, "/db.sh")
        for _ in range(60):
            p = sh("docker", "exec", "-e", "PGPASSWORD=scratch", f"{self.name}-db", "psql", "-h", "127.0.0.1", "-U",
                   "authentik", "-d", "postgres", "-c", "create database authentik", check_rc=False)
            if p.returncode == 0:
                break
            time.sleep(2)
        else:
            raise SystemExit("PostgreSQL did not start")

    def start_server(self):
        sh("docker", "rm", "-f", f"{self.name}-server", check_rc=False)
        sh("docker", "run", "-d", "--name", f"{self.name}-server", "--network", self.name, "-p", "127.0.0.1:0:9000",
           *self.env, self.ak, "server")
        self.port = sh("docker", "port", f"{self.name}-server", "9000/tcp").stdout.split(":")[-1].strip()

    def wait_ready(self, tries=120):
        """True once the server answers /-/health/ready/ (every 3 s, `tries` times), False if it never does."""
        for _ in range(tries):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/-/health/ready/", timeout=5) as r:
                    if r.status in (200, 204):
                        return True
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(3)
        return False

    def start_worker(self):
        # The server has migrated; the worker does not migrate again (on the SQL_ASCII scratch of before 2026.11 its
        # second migration check tripped on a bytes value: a quirk of the scratch, not of the repository).
        sh("docker", "rm", "-f", f"{self.name}-worker", check_rc=False)
        sh("docker", "run", "-d", "--name", f"{self.name}-worker", "--network", self.name, *self.env,
           "-e", "AUTHENTIK_SKIP_MIGRATIONS=true",
           "-v", f"{self.dir}/blueprints:/blueprints/mounted/cm-authentik-blueprints:ro", self.ak, "worker")

    def ak_shell(self, code, timeout=120):
        """Runs Django shell code in the server container; returns the JSON a line 'OUT {...}' carries."""
        p = sh("docker", "exec", "-i", f"{self.name}-server", "ak", "shell", input=code, timeout=timeout, check_rc=False)
        lines = [ln for ln in p.stdout.splitlines() if ln.startswith("OUT ")]
        if not lines:
            raise SystemExit(f"ak shell printed no result: {(p.stdout + p.stderr)[-800:]}")
        return json.loads(lines[-1][4:])

    def rights(self, mode):
        """scripts/authentik_customer_rights.py in the given mode, as the operator and smoke run it."""
        code = f"MODE = '{mode}'\n" + (ROOT / "scripts/authentik_customer_rights.py").read_text()
        p = sh("docker", "exec", "-i", f"{self.name}-server", "ak", "shell", input=code, timeout=120, check_rc=False)
        return [ln for ln in p.stdout.splitlines() if ln.startswith("RIGHTS ")]

    def wait_blueprints(self, after=0.0, changed=(), timeout=420):
        """Until every blueprint is applied and successful, those named in `changed` applied after `after`."""
        end = time.time() + timeout
        last = {}
        while time.time() < end:
            last = self.ak_shell(BP_STATUS)
            if all(last.get(n, {}).get("status") == "successful" and (n not in changed or last[n]["applied"] > after)
                   for n in self.names):
                return last
            time.sleep(6)
        raise SystemExit(f"blueprints did not apply: {last}")

    def wait_group(self, name, timeout=300):
        """authentik's own default blueprints (authentik Read-only, authentik Agent-Users) apply later than ours."""
        end = time.time() + timeout
        code = f'''
import json
from authentik.core.models import Group
print("OUT " + json.dumps({{"found": Group.objects.filter(name={name!r}).exists()}}))
'''
        while time.time() < end:
            if self.ak_shell(code)["found"]:
                return
            time.sleep(5)
        raise SystemExit(f"the group {name} did not appear")

    def call(self, method, path, body=None, token=TOKEN):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/v3{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, raw[:200].decode(errors="replace")

    def pk(self, name, kind="groups"):
        key = "name" if kind == "groups" else "username"
        st, d = self.call("GET", f"/core/{kind}/?{key}={urllib.parse.quote(name)}")
        return d["results"][0]["pk"] if st == 200 and d["results"] else None

    def stop(self):
        for part in ("worker", "server", "db"):
            sh("docker", "rm", "-f", f"{self.name}-{part}", check_rc=False)
        sh("docker", "network", "rm", self.name, check_rc=False)
        shutil.rmtree(self.dir, ignore_errors=True)


# --- Code that runs inside authentik (Django shell) -----------------------------------
BP_STATUS = '''
import json
from authentik.blueprints.models import BlueprintInstance
out = {b.name: {"status": b.status, "applied": b.last_applied.timestamp()}
       for b in BlueprintInstance.objects.filter(name__startswith="MainBus")}
print("OUT " + json.dumps(out))
'''

# A customer admin holding only the role (a member of customer-admins, nothing else, no superuser),
# with an API token, and one person it did not make.
SETUP = '''
import json
from authentik.core.models import User, Group, Token, TokenIntents
ca, _ = User.objects.get_or_create(username="nogroup-ca1", defaults={"name": "scratch customer admin"})
Group.objects.get(name="customer-admins").users.add(ca)
User.objects.get_or_create(username="nogroup-victim", defaults={"name": "scratch person made by the operator"})
Token.objects.update_or_create(identifier="nogroup-ca1-token", defaults={
    "user": ca, "intent": TokenIntents.INTENT_API, "key": "''' + TOKEN + '''", "expiring": False})
print("OUT " + json.dumps({"superuser": ca.is_superuser, "roles": sorted(r.name for r in ca.all_roles()),
                           "groups": sorted(g.name for g in ca.all_groups())}))
'''

MEMBERSHIP = '''
import json
from authentik.core.models import User
u = User.objects.get(username="nogroup-victim")
print("OUT " + json.dumps({"direct": sorted(g.name for g in u.groups.all()),
                           "counts_as_member_of": sorted(g.name for g in u.all_groups()),
                           "roles": sorted(r.name for r in u.all_roles())}))
'''

ROLE_STATE = '''
import json
from authentik.rbac.models import InitialPermissions, Role
from guardian.models import RoleModelPermission, RoleObjectPermission
r = Role.objects.get(name="customer-admin")
print("OUT " + json.dumps({
    "global": sorted(f"{p.content_type.app_label}.{p.permission.codename}" for p in RoleModelPermission.objects.filter(role=r)),
    "initial": sorted(p.codename for ip in InitialPermissions.objects.filter(role=r) for p in ip.permissions.all()),
    "group_rights": sorted({p.permission.codename for p in RoleObjectPermission.objects.filter(role=r, content_type__model="group")}),
}))
'''

OPERATOR_REPAIR = '''
import json
from authentik.core.models import Group, User
gone = Group.objects.filter(name__startswith="nogroup-via-") | Group.objects.filter(name="nogroup-late")
names = sorted(g.name for g in gone)
gone.delete()
# the users a customer admin put in a group of the operator layer (the operator deletes them, or takes them out)
people = User.objects.filter(username__startswith="nogroup-u") | User.objects.filter(username="nogroup-made-user")
users = sorted(u.username for u in people)
people.delete()
print("OUT " + json.dumps({"deleted": names, "deleted_users": users}))
'''

SETTINGS_EDIT = '''
import json
from authentik.core.models import User
from authentik.events.models import Event, EventAction
from authentik.events.utils import model_to_dict, sanitize_item
ca = User.objects.get(username="nogroup-ca1")
Event.new(EventAction.MODEL_UPDATED, model=sanitize_item(model_to_dict(ca))).set_user(ca).save()
print("OUT " + json.dumps({"pk": ca.pk, "roles": sorted(r.name for r in ca.all_roles())}))
'''

TOKEN_OWNER = '''
import json
from authentik.core.models import Token
print("OUT " + json.dumps({"owner": Token.objects.get(identifier="nogroup-tok").user.username}))
'''


# A notification rule of its own (local transport: a Notification row per recipient) bound to the very policy of the
# invariant alert, so the worker's decision, and when it took it, can be read from the database. The real rule posts
# to Alertmanager, which a scratch has not.
PROBE = '''
import json
from authentik.core.models import Group, User
from authentik.events.models import NotificationRule, NotificationSeverity, NotificationTransport, TransportMode
from authentik.policies.expression.models import ExpressionPolicy
from authentik.policies.models import PolicyBinding
group, _ = Group.objects.get_or_create(name="nogroup-probe-recipients")
user, _ = User.objects.get_or_create(username="nogroup-probe-user", defaults={"name": "scratch probe recipient"})
group.users.add(user)
transport, _ = NotificationTransport.objects.get_or_create(name="nogroup-probe-transport", defaults={"mode": TransportMode.LOCAL})
rule, _ = NotificationRule.objects.get_or_create(
    name="nogroup-probe-rule", defaults={"destination_group": group, "severity": NotificationSeverity.ALERT})
rule.transports.add(transport)
policy = ExpressionPolicy.objects.get(name="mainbus-authentik-invariant-changed")
PolicyBinding.objects.get_or_create(target=rule, policy=policy, order=0, defaults={"enabled": True})
print("OUT " + json.dumps({"bound": rule.bindings.count()}))
'''


def probe_code(since):
    """Every model event of a user since a time, with the seconds the worker took to notify the probe (None: it did not)."""
    return '''
import json
from datetime import UTC, datetime
from authentik.events.models import Event, Notification
out = []
for ev in Event.objects.filter(created__gt=datetime.fromtimestamp(%r, tz=UTC), action__startswith="model_").order_by("created"):
    model = ev.context.get("model") or {}
    if model.get("model_name") != "user":
        continue
    http = ev.context.get("http_request") or {}
    seen = [round((n.created - ev.created).total_seconds(), 2)
            for n in Notification.objects.filter(event=ev, user__username="nogroup-probe-user")]
    out.append({"action": ev.action, "pk": str(model.get("pk")), "method": http.get("method"), "path": http.get("path"),
                "seconds": seen[0] if seen else None})
print("OUT " + json.dumps(out))
''' % since


APPOINT = '''
import json
from authentik.core.models import Group, Token, TokenIntents, User
u = User.objects.get(username="nogroup-imp")
Group.objects.get(name="customer-admins").users.add(u)
Token.objects.update_or_create(identifier="nogroup-imp-token", defaults={
    "user": u, "intent": TokenIntents.INTENT_API, "key": "nogroupimptoken0123456789", "expiring": False})
print("OUT " + json.dumps({"roles": sorted(r.name for r in u.all_roles()), "groups": sorted(g.name for g in u.all_groups())}))
'''

OPERATOR_ACCOUNT = '''
import json
from authentik.core.models import User
u, created = User.objects.get_or_create(username="op1", defaults={"name": "scratch operator"})
print("OUT " + json.dumps({"created": created}))
'''

OPERATOR_REPAIR_IMPOSTOR = '''
import json
from authentik.core.models import User
gone = sorted(u.username for u in User.objects.filter(username__in=["op1", "nogroup-imp"]))
User.objects.filter(username__in=["op1", "nogroup-imp"]).delete()
print("OUT " + json.dumps({"deleted": gone}))
'''


def verdicts_code(since):
    """The checkout's invariant policy on every model event since a time, evaluated the way event_trigger_handler does."""
    return '''
import json
from datetime import UTC, datetime
from authentik.core.models import User
from authentik.events.models import Event, NotificationRule
from authentik.policies.engine import PolicyEngine, PolicyEngineMode
rule = NotificationRule.objects.get(name="mainbus-authentik-invariant-changed")
out = []
for ev in Event.objects.filter(created__gt=datetime.fromtimestamp(%r, tz=UTC), action__startswith="model_").order_by("created"):
    user = User.objects.filter(pk=ev.user.get("pk")).first()
    engine = PolicyEngine(rule, user)
    engine.mode = PolicyEngineMode.MODE_ANY
    engine.empty_result = False
    engine.use_cache = False
    engine.request.obj = ev
    engine.request.context["event"] = ev
    engine.build()
    http = ev.context.get("http_request") or {}
    subject = None
    if ev.context["model"]["model_name"] == "user":
        subject = getattr(User.objects.filter(pk=ev.context["model"]["pk"]).first(), "username", None)
    out.append({"action": ev.action, "actor": ev.user.get("username"), "model": ev.context["model"]["model_name"],
                "subject": subject,
                "name": ev.context["model"].get("name"), "method": http.get("method"), "path": http.get("path"),
                "fires": bool(engine.result.passing)})
print("OUT " + json.dumps(out))
''' % since


# --- The matrix --------------------------------------------------------------------------
def row(phase, label, got, want, note=""):
    want = {want} if isinstance(want, int) else set(want)
    ok = got in want
    rows.append((phase, label, got, sorted(want), ok))
    check(ok, f"[{phase}] {label}: {got}{' ' + note if note else ''}" + ("" if ok else f" (wanted {sorted(want)})"))
    return ok


def reproduce(st, phase):
    """Step 1: with the older blueprints, the three accepted creations and what the members gain."""
    victim = st.pk("nogroup-victim", "users")
    for parent in ("mainbus-vpn-users", "mainbus-admins", "customer-admins", "authentik Read-only"):
        s, _ = st.call("POST", "/core/groups/", {"name": "nogroup-via-" + parent, "parents": [st.pk(parent)], "users": [victim]})
        row(phase, f"create a group with parent {parent} and the person as its member", s, 201)
    s, _ = st.call("POST", "/core/groups/", {"name": "nogroup-via-superuser", "parents": [st.pk("authentik Admins")], "users": [victim]})
    row(phase, "create a group with the superuser group authentik Admins as parent (authentik's own guard)", s, 400)
    got = st.ak_shell(MEMBERSHIP)
    check(got["direct"] == ["nogroup-via-authentik Read-only", "nogroup-via-customer-admins", "nogroup-via-mainbus-admins",
                            "nogroup-via-mainbus-vpn-users"]
          and {"mainbus-vpn-users", "mainbus-admins", "customer-admins", "authentik Read-only"} <= set(got["counts_as_member_of"])
          and got["roles"] == ["authentik Read-only", "customer-admin"],
          f"[{phase}] the person's direct groups are only the invented ones, yet it counts as a member of "
          f"mainbus-vpn-users, mainbus-admins, customer-admins and authentik Read-only and holds the roles customer-admin "
          f"and authentik Read-only ({got})")
    # What an installation of that day would also hold: an old group of its own, a user it made.
    s, _ = st.call("POST", "/core/groups/", {"name": "nogroup-old-plain"})
    row(phase, "create an ordinary group (kept as the old group of the upgrade)", s, 201)
    old = st.pk("nogroup-old-plain")
    s, _ = st.call("POST", "/core/users/", {"username": "nogroup-made-user", "name": "made by the customer admin", "type": "internal"})
    row(phase, "create a user (kept as the user it made)", s, 201)
    return old


def refused_matrix(st, phase, old=None):
    """What must be refused, and what must still work, after the change."""
    cadm, adm, vpn = st.pk("customer-admins"), st.pk("mainbus-admins"), st.pk("mainbus-vpn-users")
    dev, view = st.pk("customer-developers"), st.pk("customer-viewers")
    victim = st.pk("nogroup-victim", "users")
    t0 = time.time()
    for parent, pk in (("mainbus-vpn-users", vpn), ("mainbus-admins", adm), ("customer-admins", cadm),
                       ("authentik Read-only", st.pk("authentik Read-only")), ("authentik Admins", st.pk("authentik Admins"))):
        s, _ = st.call("POST", "/core/groups/", {"name": "nogroup-new", "parents": [pk], "users": [victim]})
        row(phase, f"create a group with parent {parent} and the person as member", s, 403)
    for label, body in (("any group, no parent", {"name": "nogroup-plain"}),
                        ("a group with children", {"name": "nogroup-kids", "children": [vpn]}),
                        ("a superuser group", {"name": "nogroup-su", "is_superuser": True})):
        s, _ = st.call("POST", "/core/groups/", body)
        row(phase, f"create {label}", s, 403)
    s, _ = st.call("POST", "/core/users/service_account/", {"name": "nogroup-sa", "create_group": True})
    row(phase, "create a service account together with a group of its own", s, 403)
    # Declared groups: nothing but members.
    for name, pk in (("mainbus-vpn-users", vpn), ("customer-developers", dev), ("customer-viewers", view)):
        for label, body in (("set the parents", {"parents": [cadm]}), ("rename", {"name": "nogroup-renamed"}),
                            ("set children", {"children": [adm]}), ("give a role", {"roles": []}),
                            ("set the members by PATCH", {"users": [victim]})):
            s, _ = st.call("PATCH", f"/core/groups/{pk}/", body)
            row(phase, f"PATCH {name}: {label}", s, 403)
        s, _ = st.call("DELETE", f"/core/groups/{pk}/")
        row(phase, f"DELETE {name}", s, 403)
    # The old group of its own (only where the database has one).
    if old:
        for label, body in (("set the parents to customer-admins", {"parents": [cadm]}),
                            ("set the parents to mainbus-admins", {"parents": [adm]}),
                            ("rename", {"name": "nogroup-old-renamed"})):
            s, _ = st.call("PATCH", f"/core/groups/{old}/", body)
            row(phase, f"PATCH its old own group: {label}", s, 403)
        s, _ = st.call("DELETE", f"/core/groups/{old}/")
        row(phase, "DELETE its old own group", s, 403)
        s, _ = st.call("POST", f"/core/groups/{old}/add_user/", {"pk": st.pk("nogroup-made-user", "users")})
        row(phase, "add a member to its old own group (the member right stays, the group's ancestry cannot move)", s, 204)
        s, _ = st.call("POST", f"/core/groups/{old}/remove_user/", {"pk": st.pk("nogroup-made-user", "users")})
        row(phase, "remove it again", s, 204)
    # Roles: neither held, nor assigned, nor made.
    s, d = st.call("GET", f"/core/groups/{cadm}/")
    role = d["roles"][0]
    s, _ = st.call("POST", "/rbac/roles/", {"name": "nogroup-role"})
    row(phase, "create a role", s, 403)
    s, _ = st.call("POST", f"/rbac/roles/{role}/add_user/", {"pk": victim})
    row(phase, "put a user in its role through the role's endpoint", s, 403)
    s, _ = st.call("POST", f"/rbac/permissions/assigned_by_roles/{role}/assign/", {"permissions": ["authentik_core.add_group"]})
    row(phase, "assign a permission to a role", s, 403)
    s, _ = st.call("POST", "/rbac/initial_permissions/", {"name": "nogroup-ip", "role": role, "permissions": []})
    row(phase, "create initial permissions", s, 403)
    made = st.pk("nogroup-made-user", "users")
    s, _ = st.call("PATCH", f"/core/users/{made}/", {"roles": [role]})
    row(phase, "give the role to a user it made (user endpoint)", s, 400)
    s, _ = st.call("PATCH", f"/core/groups/{dev}/", {"roles": [role]})
    row(phase, "give the role to a group (group endpoint)", s, 403)
    # The user side.
    s, _ = st.call("PATCH", f"/core/users/{victim}/", {"groups": [vpn]})
    row(phase, "PATCH a user the operator made: its groups", s, 403)
    s, _ = st.call("PATCH", f"/core/users/{victim}/", {"is_active": False})
    row(phase, "PATCH a user the operator made: deactivate it", s, 403)
    s, _ = st.call("POST", "/core/users/", {"username": "nogroup-u-super", "name": "x", "groups": [st.pk("authentik Admins")]})
    row(phase, "create a user in the superuser group authentik Admins", s, 400)
    # What must still work.
    s, d = st.call("POST", "/core/users/", {"username": "nogroup-u1", "name": "A person", "type": "internal"})
    row(phase, "create a user", s, 201)
    u1 = d["pk"] if s == 201 else None
    s, _ = st.call("PATCH", f"/core/users/{u1}/", {"name": "A person, renamed", "groups": [dev]})
    row(phase, "PATCH a user it made: name and customer-developers", s, 200)
    for name, pk in (("customer-developers", dev), ("customer-viewers", view), ("mainbus-vpn-users", vpn)):
        s, _ = st.call("POST", f"/core/groups/{pk}/add_user/", {"pk": victim})
        row(phase, f"add a member to {name}", s, 204)
        s, _ = st.call("POST", f"/core/groups/{pk}/remove_user/", {"pk": victim})
        row(phase, f"remove a member from {name}", s, 204)
    for name, pk in (("mainbus-admins", adm), ("customer-admins", cadm)):
        s, _ = st.call("POST", f"/core/groups/{pk}/add_user/", {"pk": victim})
        row(phase, f"add a member to {name}", s, 403)
    s, d = st.call("GET", "/core/users/?page_size=5")
    row(phase, "view users", s, 200)
    s, d = st.call("GET", "/core/groups/?page_size=50")
    row(phase, "view groups", s, 200)
    s, d = st.call("GET", "/core/users/me/")
    row(phase, "open the admin interface: its own permissions list access_admin_interface", s, 200)
    check("access_admin_interface" in json.dumps(d), f"[{phase}] /core/users/me/ lists authentik_rbac.access_admin_interface")
    # The user side, which no permission can close without taking away the right to create users: a customer admin
    # puts a user it made in a group of its own choosing. The alert and the check (below) make the operator see it.
    ro, agents = st.pk("authentik Read-only"), st.pk("authentik Agent-Users")
    left = {}
    for uname, groups, why in (
            ("nogroup-u2", [adm], "mainbus-admins (direct, visible; the claim drops mainbus-*)"),
            ("nogroup-u3", [cadm], "customer-admins (appoints a further customer admin)"),
            ("nogroup-u4", [ro], "authentik Read-only (the role that reads every event, mail bodies included)"),
            ("nogroup-u5", [agents], "authentik Agent-Users")):
        s, _ = st.call("POST", "/core/users/", {"username": uname, "name": uname, "groups": groups})
        row(phase, f"STILL POSSIBLE, now detected: create a user in {why}", s, 201)
        left[uname] = why
    s, _ = st.call("PATCH", f"/core/users/{made}/", {"groups": [ro]})
    row(phase, "STILL POSSIBLE, now detected: PATCH a user it made into authentik Read-only", s, 200)
    s, _ = st.call("PATCH", f"/core/users/{u1}/", {"groups": [cadm]})
    row(phase, "STILL POSSIBLE, now detected: PATCH a user it made into customer-admins", s, 200)
    s, _ = st.call("POST", "/core/tokens/", {"identifier": "nogroup-tok", "user": victim, "intent": "api"})
    row(phase, "create a token naming another user in its user field (201, but the token is the caller's)", s, 201)
    got_tok = st.ak_shell(TOKEN_OWNER)
    check(got_tok["owner"] == "nogroup-ca1", f"[{phase}] the token belongs to the caller, the user field is ignored ({got_tok})")
    # The token gave the customer admin a managed role of its own (ak-managed-role--user-<pk>): its settings page (a
    # change of its own user) must stay quiet, which the policy did not do before it left that prefix out.
    # The settings page writes the user through a flow (the user write stage), not through the REST API the matrix
    # calls, so the event of that edit is made the way AuditMiddleware makes it, for the real user and its real roles.
    got_me = st.ak_shell(SETTINGS_EDIT)
    check("ak-managed-role--user-" + str(got_me["pk"]) in got_me["roles"],
          f"[{phase}] the customer admin holds the managed role of its token ({got_me['roles']})")
    s, _ = st.call("PATCH", f"/core/users/{u1}/", {"type": "service_account"})
    row(phase, "PATCH a user it made into type service_account (harmless: no right comes with the type)", s, 200)
    got = st.ak_shell(verdicts_code(t0))
    for e in got:
        print(f"     event {e['action']} {e['model']} {e['name']!r} {e['method']} {e['path']}: "
              f"{'FIRES' if e['fires'] else 'quiet'}")
    left_users = {"nogroup-u2", "nogroup-u3", "nogroup-u4", "nogroup-u5", "nogroup-made-user", "nogroup-u1"}
    # Fires by design: a user put in a group of the operator layer or customer-admins from the user's side, and a member
    # change of the old own group, whose name is not customer-* (the operator renames such a group after the repair).
    # Found by the token row: authentik gives a user a role of its own (ak-managed-role--user-<pk>) when it creates a
    # token, and the policy fires on every role event of a non-operator, so the token's creation fires once (a known
    # false positive, documented in https://docs.hardstaq.com/mainbus/alerts.html). The user's own events do not: the
    # policy leaves the managed role out when it looks for a role someone gave (verified below on the customer admin's
    # own PATCH).
    managed = [e for e in got if e["model"] == "role" and str(e["name"]).startswith("ak-managed-role--user-")]
    check(len(managed) == 1 and managed[0]["fires"],
          f"[{phase}] a token made by the customer admin makes a managed role event, and the alert fires on it "
          f"(known false positive, to decide: {[e['name'] for e in managed]})")
    check(not [e for e in got if e["fires"] and not (e["model"] == "user" and e["subject"] in left_users)
               and e["name"] != "nogroup-old-plain" and e not in managed],
          f"[{phase}] the alert is quiet on every call of this matrix but the ones that put a user in mainbus-admins, "
          f"customer-admins, authentik Read-only or authentik Agent-Users (and the member changes of an old group not named "
          f"customer-*): the member changes of the three groups, a user it made in the groups it fills, a refused call "
          f"({len(got)} real events judged)")
    own = [e for e in got if e["model"] == "user" and e["subject"] == "nogroup-ca1"]
    check(own and not any(e["fires"] for e in own),
          f"[{phase}] the customer admin's own settings page, with the managed role of its token, is quiet "
          f"({len(own)} events, none fires)")
    for uname in sorted(left_users):
        ev = [e for e in got if e["model"] == "user" and e["subject"] == uname]
        check(ev and any(e["fires"] for e in ev), f"[{phase}] the alert FIRES on the events of the user {uname} ({len(ev)} events)")
    check(not [e for e in got if e["model"] == "group" and e["action"] == "model_created"],
          f"[{phase}] no group was created by any of the calls above (no group event of creation)")
    out = st.rights("check")
    print("\n".join("     check: " + ln[:230] for ln in out if ln.startswith("RIGHTS FAIL the user")))
    for uname in sorted(left_users - {"nogroup-u3", "nogroup-u1"}):
        check(any(ln.startswith(f"RIGHTS FAIL the user {uname}, who is not the operator") for ln in out),
              f"[{phase}] the check mode (mainbus smoke) FAILS and names the user {uname}")
    # What the check cannot see: a user in customer-admins holds only the role customer-admin, as the operator's own
    # customer admin does, and authentik keeps no record of who put it there. The alert is the detection for that.
    check(not any(ln.startswith(f"RIGHTS FAIL the user {u}") for u in ("nogroup-u3", "nogroup-u1") for ln in out),
          f"[{phase}] the check mode does not name a user whose only difference is customer-admins (the alert watches that)")
    return got


def wait_for(cond, timeout=90):
    """Polls cond() every second; its last value."""
    end, value = time.time() + timeout, None
    while time.time() < end:
        value = cond()
        if value:
            return value
        time.sleep(1)
    return value


def events_of(st, since, pks):
    return [e for e in st.ak_shell(probe_code(since)) if e["pk"] in {str(p) for p in pks}]


def worker_rows(st, phase):
    """What authentik's worker decides, not the synchronous PolicyEngine: a probe rule bound to the invariant policy."""
    print("== The worker: a probe rule bound to the invariant policy", flush=True)
    check(st.ak_shell(PROBE)["bound"] == 1, f"[{phase}] a probe rule (local transport) is bound to the invariant policy")
    ro = st.pk("authentik Read-only")

    def make(name, groups=()):
        s, d = st.call("POST", "/core/users/", {"username": name, "name": name, "groups": list(groups)})
        row(phase, f"worker: create the user {name}", s, 201)
        return d["pk"]

    # Calibration: a user kept in authentik Read-only is seen, and how long the worker takes.
    t0 = time.time()
    cal = make("nogroup-uw-cal", [ro])
    seen = wait_for(lambda: [e for e in events_of(st, t0, [cal]) if e["seconds"] is not None])
    lat = sorted(e["seconds"] for e in seen)
    check(bool(seen), f"[{phase}] worker: a user kept in authentik Read-only is notified (seconds after the event: {lat})")
    warm = max(lat) if lat else 0
    # 1. A puppet created in authentik Read-only and deleted at once: the worker reads a user that is gone.
    t1 = time.time()
    s, d = st.call("POST", "/core/users/", {"username": "nogroup-uw-puppet1", "name": "p1", "groups": [ro]})
    row(phase, "worker: create a puppet user in authentik Read-only", s, 201)
    s2, _ = st.call("DELETE", f"/core/users/{d['pk']}/")
    window = time.time() - t1
    row(phase, f"worker: delete it at once (window {window:.2f} s, shorter than the worker's latency: {warm:.2f} s for the "
               "first events after it started, 1 to 3 s on a warm idle worker, up to 20 s under load)", s2, 204)
    wait_for(lambda: any(e["action"] == "model_created" and e["seconds"] is not None for e in events_of(st, t1, [d["pk"]])))
    time.sleep(6)
    ev = events_of(st, t1, [d["pk"]])
    print("     events of the puppet:", [(e["action"], e["method"], e["seconds"]) for e in ev])
    check(any(e["action"] == "model_created" and e["seconds"] is not None for e in ev),
          f"[{phase}] worker: the creation of a puppet deleted within {window:.2f} s is NOTIFIED (it was quiet before "
          "the policy fired on a user that no longer exists)")
    check(all(e["seconds"] is not None for e in ev if e["action"] == "model_updated"),
          f"[{phase}] worker: every update event of that puppet (the membership is one) is notified too")
    check(not [e for e in ev if e["action"] == "model_deleted" and e["seconds"] is not None],
          f"[{phase}] worker: the deletion of the puppet is not notified (it stays quiet)")
    # 2. A plain user, changed into authentik Read-only and deleted at once.
    plain = make("nogroup-uw-puppet2")
    time.sleep(max(5.0, warm * 3))
    t2 = time.time()
    s, _ = st.call("PATCH", f"/core/users/{plain}/", {"groups": [ro]})
    row(phase, "worker: PATCH the plain user into authentik Read-only", s, 200)
    s, _ = st.call("DELETE", f"/core/users/{plain}/")
    row(phase, f"worker: delete it at once (window {time.time() - t2:.2f} s)", s, 204)
    wait_for(lambda: any(e["action"] == "model_updated" and e["seconds"] is not None for e in events_of(st, t2, [plain])))
    time.sleep(6)
    ev = events_of(st, t2, [plain])
    print("     events of the changed puppet:", [(e["action"], e["method"], e["seconds"]) for e in ev])
    check(any(e["action"] == "model_updated" and e["method"] == "PATCH" and e["seconds"] is not None for e in ev),
          f"[{phase}] worker: the change of a user into authentik Read-only that was deleted within the window is NOTIFIED")
    check(not [e for e in ev if e["action"] == "model_deleted" and e["seconds"] is not None],
          f"[{phase}] worker: the deletion of that user is not notified")
    # 3. A harmless user made and deleted after the worker has read it: nothing fires, the deletion included (no
    # extra update event is made by the deletion that would turn every deletion into an alert).
    harmless = make("nogroup-uw-harmless")
    time.sleep(max(5.0, warm * 3))
    t3 = time.time()
    s, _ = st.call("DELETE", f"/core/users/{harmless}/")
    row(phase, "worker: delete a harmless user the worker has already read", s, 204)
    time.sleep(max(6.0, warm * 3))
    ev = events_of(st, t3, [harmless])
    print("     events of the deleted harmless user:", [(e["action"], e["method"], e["seconds"]) for e in ev])
    check(not [e for e in ev if e["seconds"] is not None],
          f"[{phase}] worker: deleting an ordinary user raises no notification ({len(ev)} events after the deletion)")
    # 4. The accepted gap: a membership added and removed again with the user KEPT. The event carries no request body, and
    # the user looks clean when the worker reads it.
    users = [make(f"nogroup-uw-gap{i}") for i in range(3)]
    time.sleep(max(5.0, warm * 3))
    t4 = time.time()
    windows = []
    for u in users:
        t = time.time()
        s, _ = st.call("PATCH", f"/core/users/{u}/", {"groups": [ro]})
        s2, _ = st.call("PATCH", f"/core/users/{u}/", {"groups": []})
        windows.append(time.time() - t)
        check((s, s2) == (200, 200), f"[{phase}] worker: PATCH a kept user into authentik Read-only and out again, "
                                     f"window {windows[-1]:.2f} s: {s}/{s2}")
    time.sleep(max(8.0, warm * 4))
    ev = events_of(st, t4, users)
    quiet = [e for e in ev if e["method"] == "PATCH" and e["seconds"] is None]
    print("     events of the kept users:", [(e["action"], e["method"], e["seconds"]) for e in ev])
    check(len(quiet) > 0,
          f"[{phase}] worker: ACCEPTED GAP, a membership added and removed again with the user kept goes unseen "
          f"({len(quiet)} of {len([e for e in ev if e['method'] == 'PATCH'])} update events quiet, windows "
          f"{', '.join(f'{w:.2f}' for w in windows)} s, the worker took {warm:.2f} s above)")
    # The calibration user stays in authentik Read-only: the customer admin deletes it (delete_user from the initial
    # permissions), so that the rows below start from a database the check passes on.
    s, _ = st.call("DELETE", f"/core/users/{cal}/")
    row(phase, "worker: delete the calibration user", s, 204)
    return warm


def impostor_rows(st, phase):
    """A user a customer admin made, appointed customer admin, takes an operator's name (op1 in this scratch)."""
    print("== The impostor: a customer admin's user takes an operator's name", flush=True)
    s, d = st.call("POST", "/core/users/", {"username": "nogroup-imp", "name": "made by the customer admin"})
    row(phase, "impostor: create the user that will be appointed", s, 201)
    imp = d["pk"]
    got = st.ak_shell(APPOINT)
    check(got["roles"] == ["customer-admin"], f"[{phase}] impostor: the operator appoints it customer admin ({got})")
    check(st.rights("check")[-1] == "RIGHTS done check ok",
          f"[{phase}] impostor: the check passes while it still has its own name")
    # The operator has made its real account first (the rule of
    # https://docs.hardstaq.com/mainbus/environments.html): the rename
    # is refused.
    check(st.ak_shell(OPERATOR_ACCOUNT)["created"] is True, f"[{phase}] impostor: the operator's own account op1 exists")
    s, _ = st.call("PATCH", f"/core/users/{imp}/", {"username": "op1"}, token="nogroupimptoken0123456789")
    row(phase, "impostor: rename itself to op1 while the operator's account op1 exists (unique name)", s, 400)
    out = st.rights("check")
    check(out[-1] == "RIGHTS done check ok", f"[{phase}] impostor: the real operator account op1 is not flagged ({out[-1]})")
    # The account is missing (the first installation did not create it): the rename succeeds and the claim trusts it.
    st.ak_shell("from authentik.core.models import User\nUser.objects.filter(username='op1').delete()\nprint('OUT {}')\n")
    t0 = time.time()
    s, _ = st.call("PATCH", f"/core/users/{imp}/", {"username": "op1"}, token="nogroupimptoken0123456789")
    row(phase, "impostor: rename itself to op1 when no account op1 exists", s, 200)
    wait_for(lambda: [e for e in events_of(st, t0, [imp]) if e["seconds"] is not None])
    ev = events_of(st, t0, [imp])
    check(any(e["method"] == "PATCH" and e["seconds"] is not None for e in ev),
          f"[{phase}] impostor: the alert fires once on the rename ({[(e['method'], e['seconds']) for e in ev]})")
    out = st.rights("check")
    print("\n".join("     check: " + ln[:230] for ln in out if ln.startswith("RIGHTS FAIL")))
    check(out[-1] == "RIGHTS done check FAIL"
          and any(ln.startswith("RIGHTS FAIL the user op1 carries the name of an operator") for ln in out),
          f"[{phase}] impostor: the check mode FAILS on the user op1 that a customer admin made")
    smoke_block(st, f"{phase}, impostor", want_fail=True)
    print("     operator repair:", st.ak_shell(OPERATOR_REPAIR_IMPOSTOR))
    out = st.rights("check")
    check(out[-1] == "RIGHTS done check ok", f"[{phase}] impostor: the check passes once the operator deleted the user ({out[-1]})")
    smoke_block(st, f"{phase}, impostor repaired", want_fail=False)


REGRANT = '''
import json
from authentik.rbac.models import Role
Role.objects.get(name="customer-admin").assign_perms(["authentik_core.add_group", "auth.add_group"])
print("OUT " + json.dumps({"ok": True}))
'''

# One blueprint, applied by hand through the importer on a database that holds add_group (the state of an
# installation from before the change): can a Git-declared entry take a permission away?
CANDIDATE_ABSENT = '''
import json
from authentik.blueprints.v1.importer import Importer
from authentik.rbac.models import Role
text = """
version: 1
metadata: {name: candidate absent permission assignment}
entries:
  - model: guardian.rolemodelpermission
    state: absent
    identifiers:
      role: !Find [authentik_rbac.role, [name, customer-admin]]
      permission: !Find [auth.permission, [codename, add_group], [content_type__app_label, authentik_core]]
"""
imp = Importer.from_string(text)
valid, _ = imp.validate()
applied = imp.apply() if valid else None
r = Role.objects.get(name="customer-admin")
print("OUT " + json.dumps({"validate": valid, "apply": applied,
                           "still_holds": r.rolemodelpermission_set.filter(permission__codename="add_group").exists()}))
'''

CANDIDATE_RECREATE_STATE = '''
import json
from authentik.core.models import Group
from authentik.rbac.models import InitialPermissions, Role
from guardian.models import RoleObjectPermission
r = Role.objects.get(name="customer-admin")
objs = RoleObjectPermission.objects.filter(role=r)
print("OUT " + json.dumps({
    "role_pk": str(r.pk),
    "global": sorted(f"{p.content_type.app_label}.{p.permission.codename}" for p in r.rolemodelpermission_set.all()),
    "on_users": objs.filter(content_type__model="user").count(),
    "on_groups": objs.filter(content_type__model="group").count(),
    "held_by": sorted(g.name for g in r.groups.all()),
    "initial": InitialPermissions.objects.filter(role=r).count(),
}))
'''


def candidate_recreate(path):
    """The role deleted and created again in the same file, as the blueprint of this checkout would say it."""
    text = (ROOT / "platform/authentik/blueprints/customer-admins.yaml").read_text().replace("${operator_usernames}", "op1")
    marker = "entries:\n"
    drop = marker + "  - model: authentik_rbac.role\n    state: absent\n    identifiers:\n      name: customer-admin\n"
    path.write_text(text.replace(marker, drop, 1))
    return '''
import json
from authentik.blueprints.v1.importer import Importer
imp = Importer.from_string(open("/blueprints/try/recreate.yaml").read())
valid, _ = imp.validate()
print("OUT " + json.dumps({"validate": valid, "apply": imp.apply() if valid else None}))
'''


def candidates(st):
    """Step 3: what a Git-declared entry can do about a permission an installation already holds."""
    print("== Candidates for taking add_group away by Git, on a database that holds it", flush=True)
    st.ak_shell(REGRANT)
    got = st.ak_shell(CANDIDATE_ABSENT)
    check(got["still_holds"] is True,
          f"[candidates] an entry with state absent for the role's permission assignment (guardian.rolemodelpermission) "
          f"removes nothing: the model is not one a blueprint may carry ({got})")
    before = st.ak_shell(CANDIDATE_RECREATE_STATE)
    path = st.dir / "recreate.yaml"
    code = candidate_recreate(path)
    sh("docker", "exec", "-u", "0", f"{st.name}-server", "mkdir", "-p", "/blueprints/try")
    sh("docker", "cp", str(path), f"{st.name}-server:/blueprints/try/recreate.yaml")
    done = st.ak_shell(code)
    after = st.ak_shell(CANDIDATE_RECREATE_STATE)
    print(f"     before: {before}\n     after the role is deleted and made again in the same blueprint: {done} {after}")
    check(done["apply"] is True and "authentik_core.add_group" not in after["global"] and after["role_pk"] != before["role_pk"],
          "[candidates] recreating the role under its name removes add_group (a new role, a new primary key)")
    check(after["held_by"] == ["customer-admins"] and after["initial"] == 1,
          "[candidates] the same file gives the group customer-admins the new role and makes the initial permissions again")
    check(before["on_users"] > 0 and after["on_users"] == 0,
          f"[candidates] but every object permission on the users the customer admins made is gone with the old role "
          f"({before['on_users']} before, {after['on_users']} after), and so are the member rights on the three groups "
          f"({before['on_groups']} before, {after['on_groups']} after) until customer-groups.yaml applies again: "
          "not a way to ship it")


def alert_on_real_events(st, phase, old):
    """The old group's change of parents (still possible before the revoke) is a real event the policy judges."""
    t0 = time.time()
    s, _ = st.call("PATCH", f"/core/groups/{old}/", {"parents": [st.pk("customer-admins")]})
    row(phase, "PATCH its old own group: set the parents to customer-admins (the leftover change_group)", s, 200)
    s, _ = st.call("POST", "/core/groups/", {"name": "nogroup-late", "parents": [st.pk("mainbus-vpn-users")]})
    row(phase, "create a group with parent mainbus-vpn-users (the leftover add_group)", s, 201)
    s, _ = st.call("POST", f"/core/groups/{st.pk('customer-developers')}/add_user/", {"pk": st.pk("nogroup-victim", "users")})
    row(phase, "add a member to customer-developers", s, 204)
    s, _ = st.call("POST", f"/core/groups/{st.pk('customer-developers')}/remove_user/", {"pk": st.pk("nogroup-victim", "users")})
    got = st.ak_shell(verdicts_code(t0))
    byk = {(e["action"], e["name"], e["method"]): e["fires"] for e in got if e["model"] == "group"}
    check(byk.get(("model_updated", "nogroup-old-plain", "PATCH")) is True,
          f"[{phase}] the checkout's policy FIRES on that change of parents of a group named nogroup-old-plain")
    check(byk.get(("model_created", "nogroup-late", "POST")) is True,
          f"[{phase}] the checkout's policy FIRES on the creation of a group named nogroup-late (the older one was silent)")
    check(byk.get(("model_updated", "customer-developers", "POST")) is False,
          f"[{phase}] the checkout's policy stays quiet on add_user and remove_user of customer-developers")


# --- smoke: the block of scripts/smoke.sh that reads the live role -----------------------------
def smoke_block(st, phase, want_fail):
    text = (ROOT / "scripts/smoke.sh").read_text()
    m = re.search(r"^# >>> authentik customer rights >>>\n(.*?)^# <<< authentik customer rights <<<\n", text, re.S | re.M)
    check(m is not None, "scripts/smoke.sh has the block '# >>> authentik customer rights >>>'")
    if m is None:
        return
    script = f'''set -uo pipefail
ROOT={ROOT}
fails=0 warns=0
ok()   {{ printf 'ok   %s\\n' "$*"; }}
warn() {{ printf 'WARN %s\\n' "$*"; warns=$((warns + 1)); }}
fail() {{ printf 'FAIL %s\\n' "$*"; fails=$((fails + 1)); }}
# smoke's k is kubectl; here the same exec lands in the scratch server container
k() {{ while [[ $1 != -- ]]; do shift; done; shift; docker exec -i {st.name}-server "$@"; }}
{m.group(1)}
echo "fails=$fails warns=$warns"
'''
    p = sh("bash", "-c", script, check_rc=False, timeout=180)
    last = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else ""
    n = int(re.search(r"fails=(\d+)", last).group(1)) if "fails=" in last else -1
    for ln in p.stdout.strip().splitlines()[:-1][:4]:
        print("     smoke: " + ln[:230])
    check((n > 0) if want_fail else (n == 0),
          f"[{phase}] mainbus smoke's block {'FAILS (' + str(n) + ' failures)' if want_fail else 'passes'} "
          f"on this installation, read from the live role")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--from-ref", default=DEFAULT_REF, help="git ref whose blueprints the old installation had")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--only", default="master,upgrade,fresh")
    args = ap.parse_args()
    only = set(args.only.split(","))
    ak_image, pg_image = releases()
    global TWINS, DECLARED_GLOBAL
    TWINS = image_version(ak_image) < (2026, 11)
    DECLARED_GLOBAL = sorted({"authentik_core.add_user", "authentik_core.view_group", "authentik_core.view_user",
                              "authentik_rbac.access_admin_interface"} | ({"auth.view_group"} if TWINS else set()))
    ref = args.from_ref
    stacks = []
    try:
        if only & {"master", "upgrade"}:
            print(f"== The hole, with the blueprints of {ref}", flush=True)
            st = Stack("upgrade", ak_image, pg_image)
            stacks.append(st)
            st.start(ref)
            st.wait_blueprints()
            st.wait_group("authentik Read-only")
            st.wait_group("authentik Agent-Users")
            check(st.ak_shell(SETUP) == {"superuser": False, "roles": ["customer-admin"], "groups": ["customer-admins"]},
                  "a customer admin holding only the role customer-admin: no superuser, no other role, no other group")
            state = st.ak_shell(ROLE_STATE)
            check("authentik_core.add_group" in state["global"] and ("auth.add_group" in state["global"]) == TWINS
                  and "change_group" in state["initial"],
                  f"[master] the role holds add_group{' in both forms' if TWINS else ''} and change_group ({state})")
            old = reproduce(st, "master")
            if "upgrade" in only:
                print("== Upgrade: this checkout's blueprints on that database", flush=True)
                swapped = time.time()
                st.put_blueprints(None)
                st.start_worker()
                st.wait_blueprints(after=swapped, changed=("MainBus - Customer admins", "MainBus - authentik invariant alerts"))
                state = st.ak_shell(ROLE_STATE)
                check("authentik_core.add_group" in state["global"] and ("auth.add_group" in state["global"]) == TWINS,
                      f"[upgrade] a blueprint only adds: the role still holds add_group after the new blueprint applied "
                      f"({state['global']})")
                check(state["initial"] == ["change_user", "delete_user", "reset_user_password"],
                      f"[upgrade] the initial permissions shrank by themselves to the three user ones ({state['initial']})")
                check("change_group" in state["group_rights"] and "delete_group" in state["group_rights"],
                      f"[upgrade] old groups keep change_group and delete_group ({state['group_rights']})")
                alert_on_real_events(st, "upgrade, before revoke", old)
                out = st.rights("check")
                print("\n".join("     " + ln[:200] for ln in out[:6]))
                check(any(ln.startswith("RIGHTS FAIL role customer-admin holds the global permission authentik_core.add_group") for ln in out)
                      and out[-1] == "RIGHTS done check FAIL",
                      "[upgrade] check mode FAILS on the live role while it holds add_group (and names it)")
                shown = st.rights("show")
                check(any("nogroup-via-mainbus-admins" in ln and "REPAIR" in ln for ln in shown),
                      "[upgrade] show mode lists the hidden group nogroup-via-mainbus-admins with its parents, ancestors and members")
                check(any("nogroup-via-authentik Read-only" in ln and "REPAIR" in ln and "privileged ancestors [authentik Read-only]" in ln
                          for ln in shown),
                      "[upgrade] show mode lists the group hidden in authentik Read-only too, marked REPAIR")
                out = st.rights("check")
                check(any(ln.startswith("RIGHTS FAIL the group nogroup-via-authentik Read-only") for ln in out),
                      "[upgrade] check mode FAILS on the group hidden in authentik Read-only (the older check's hole, the role "
                      "that reads every event)")
                check(any(ln.startswith("RIGHTS FAIL the user nogroup-victim, who is not the operator, holds the role authentik Read-only")
                          for ln in out),
                      "[upgrade] check mode FAILS on the person who holds authentik Read-only through the hidden group")
                smoke_block(st, "upgrade, before revoke", want_fail=True)
                s, _ = st.call("PATCH", f"/core/groups/{old}/", {"parents": []})
                row("upgrade, before revoke", "(put the old group back by the same leftover right)", s, 200)
                out = st.rights("revoke")
                print("\n".join("     " + ln[:170] for ln in out[:5]))
                check(any("removed global authentik_core.add_group" in ln for ln in out)
                      and any("removed global auth.add_group" in ln for ln in out) == TWINS
                      and any("removed change_group on group nogroup-old-plain" in ln for ln in out),
                      "[upgrade] revoke removes add_group and change_group on the old groups, and says so")
                check(st.rights("revoke")[0:1] == ["RIGHTS nothing to remove"], "[upgrade] revoke is idempotent")
                state = st.ak_shell(ROLE_STATE)
                check(sorted(state["global"]) == DECLARED_GLOBAL
                      and state["group_rights"] == ["add_user_to_group", "remove_user_from_group"],
                      f"[upgrade] after revoke the role holds the declared list and only member rights on groups ({state})")
                refused_matrix(st, "upgraded", old)
                out = st.rights("check")
                check(any("nogroup-via-mainbus-admins" in ln for ln in out if ln.startswith("RIGHTS FAIL"))
                      and not any(ln.startswith("RIGHTS FAIL role") for ln in out),
                      "[upgrade] check still FAILS, now only for the hidden groups and the people put in the operator's "
                      "groups: the operator repairs those, the role holds nothing more")
                smoke_block(st, "upgraded, hidden groups left", want_fail=True)
                print("     operator repair:", st.ak_shell(OPERATOR_REPAIR))
                out = st.rights("check")
                check(out[-1] == "RIGHTS done check ok" and any(ln.startswith("RIGHTS ok") for ln in out),
                      "[upgrade] check passes once the hidden groups are repaired")
                smoke_block(st, "upgraded, repaired", want_fail=False)
                candidates(st)
        if "fresh" in only:
            print("== Fresh database with this checkout's blueprints", flush=True)
            st = Stack("fresh", ak_image, pg_image)
            stacks.append(st)
            st.start(None)
            st.wait_blueprints()
            st.wait_group("authentik Read-only")
            st.wait_group("authentik Agent-Users")
            check(st.ak_shell(SETUP) == {"superuser": False, "roles": ["customer-admin"], "groups": ["customer-admins"]},
                  "a customer admin holding only the role customer-admin")
            state = st.ak_shell(ROLE_STATE)
            check(sorted(state["global"]) == DECLARED_GLOBAL
                  and state["initial"] == ["change_user", "delete_user", "reset_user_password"],
                  f"[fresh] the role holds the declared list and the three user initial permissions ({state})")
            st.call("POST", "/core/users/", {"username": "nogroup-made-user", "name": "made", "type": "internal"})
            out = st.rights("check")
            check(out[-1] == "RIGHTS done check ok", f"[fresh] check mode passes before the matrix ({out[-1] if out else 'no output'})")
            smoke_block(st, "fresh", want_fail=False)
            refused_matrix(st, "fresh")
            out = st.rights("check")
            check(out[-1] == "RIGHTS done check FAIL" and not any(ln.startswith("RIGHTS FAIL role") for ln in out),
                  "[fresh] check mode FAILS on the people the matrix put in the operator's groups, and on nothing about the role")
            smoke_block(st, "fresh, people left in the operator's groups", want_fail=True)
            print("     operator repair:", st.ak_shell(OPERATOR_REPAIR))
            out = st.rights("check")
            check(out[-1] == "RIGHTS done check ok", f"[fresh] check mode passes once the operator has repaired them ({out[-1]})")
            smoke_block(st, "fresh, repaired", want_fail=False)
            worker_rows(st, "fresh")
            impostor_rows(st, "fresh")
            print("     operator repair:", st.ak_shell(OPERATOR_REPAIR))
            out = st.rights("check")
            check(out[-1] == "RIGHTS done check ok", f"[fresh] check mode passes after the worker and impostor rows ({out[-1]})")
    finally:
        if not args.keep:
            for st in stacks:
                st.stop()
    print(f"\n{len([r for r in rows if r[4]])}/{len(rows)} matrix rows as wanted; {len(failures)} checks failed")
    print("\n| Phase | Call | Status | Wanted |\n|---|---|---|---|")
    for phase, label, got, want, ok in rows:
        print(f"| {phase} | {label} | {got} | {'/'.join(map(str, want))}{'' if ok else ' FAIL'} |")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
