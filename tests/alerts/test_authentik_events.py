"""Runs authentik's invariant alert (platform/authentik/blueprints/authentik-alerts.yaml)
against fake events, the way authentik 2026.8.4 runs them: each expression
wrapped in a function (authentik/lib/expression/evaluator.py,
wrap_expression), the policy with request.context["event"]
(authentik/events/tasks.py, event_trigger_handler) and ak_user_by, the
webhook mapping with notification (NotificationTransport.send_webhook).

What it proves: the policy fires for changes to operator objects by anyone
but the operator and for nothing else; that now includes ANY group created,
deleted or changed by a user who is not an operator, whatever its name (a
customer admin creates no group, so one that does, or
re-parents an old one, is an anomaly), with one exception (for the
groups customer-developers and customer-viewers too): the
member changes, add_user and remove_user, of mainbus-vpn-users and of the
customer-* groups but customer-admins by a holder of the customer-admin role
are quiet, and every other change of a group still fires; and, on the user side (a customer admin may create
users and cannot be stopped from putting them in a group of authentik's own), a user changed by anyone but the
operator fires when it holds a role other than customer-admin (authentik Read-only, authentik Agent-Users), counts
as a member of a mainbus-* group but mainbus-vpn-users, parents included, or is a customer admin other than the
actor; the mapping returns a body
Alertmanager's POST /api/v2/alerts accepts (a list of alerts with string
labels and annotations, startsAt and endsAt), labelled as every MainBus
alert (severity, audience, runbook_url in https://docs.hardstaq.com/mainbus/alerts.html); the operator
list is the groups claim's; the transport POSTs it to Alertmanager's v2 API,
once.
"""

import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from textwrap import indent

import yaml

ROOT = Path(__file__).parents[2]
BLUEPRINT = ROOT / "platform/authentik/blueprints/authentik-alerts.yaml"
CLAIMS = ROOT / "platform/authentik/blueprints/claims.yaml"
sys.path.insert(0, str((ROOT / "scripts/mainbus_docs.py").parent))
from mainbus_docs import runbook_url  # noqa: E402

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class TaggedLoader(yaml.SafeLoader):
    pass


TaggedLoader.add_multi_constructor(
    "!", lambda loader, suffix, node: ("!" + suffix, loader.construct_sequence(node)
                                       if isinstance(node, yaml.SequenceNode) else loader.construct_scalar(node)))


class Values:
    def __init__(self, names):
        self.names = names

    def values_list(self, field, flat=False):
        assert field == "name" and flat
        return list(self.names)


class Roles:
    """User.all_roles(): a queryset of roles, here only filter(name=...), exclude(name=...) and exists()."""

    def __init__(self, names):
        self.names = names

    def filter(self, **kwargs):
        assert set(kwargs) == {"name"}, kwargs
        return Roles([n for n in self.names if n == kwargs["name"]])

    def exclude(self, **kwargs):
        # One lookup per call, as the policy writes it: name=... or name__startswith=...
        assert len(kwargs) == 1 and set(kwargs) <= {"name", "name__startswith"}, kwargs
        (lookup, value), = kwargs.items()
        if lookup == "name":
            return Roles([n for n in self.names if n != value])
        return Roles([n for n in self.names if not n.startswith(value)])

    def exists(self):
        return bool(self.names)


class User:
    """inherited: the groups the user counts as a member of through the parents of its own (User.all_groups())."""

    def __init__(self, pk, username, groups=(), superuser=False, roles=(), inherited=()):
        self.pk, self.username, self.is_superuser = pk, username, superuser
        self.groups = Values(groups)
        self._all_groups = Values(list(groups) + list(inherited))
        self._roles = list(roles)

    def all_groups(self):
        return self._all_groups

    def all_roles(self):
        return Roles(self._roles)


USERS = {
    1: User(1, "akadmin", ["authentik Admins", "mainbus-admins"], superuser=True),
    2: User(2, "op1", ["mainbus-admins"]),
    3: User(3, "anna", ["customer-admins"], roles=["customer-admin"]),
    4: User(4, "bob", ["customer-devs", "mainbus-vpn-users"]),
    5: User(5, "mallory", ["customer-devs", "mainbus-admins"]),
    6: User(6, "eve", ["sneaky"], superuser=True),
    # A customer admin who is also an authentik superuser, and one holding a role
    # of another name: neither is the customer-admin exception.
    7: User(7, "root-anna", ["customer-admins"], superuser=True, roles=["customer-admin"]),
    8: User(8, "reader", ["customer-devs"], roles=["customer-viewer-role"]),
    # People a customer admin can make or change: the role
    # authentik Read-only (every view permission, the events with the mail
    # bodies among them) or authentik Agent-Users through a group of
    # authentik's own; a user appointed customer admin; a user whose group
    # only has a privileged parent; and an ordinary developer.
    9: User(9, "carol", ["authentik Read-only"], roles=["authentik Read-only"]),
    10: User(10, "agent", ["authentik Agent-Users"], roles=["authentik Agent-Users"]),
    11: User(11, "newadmin", ["customer-admins"], roles=["customer-admin"]),
    12: User(12, "dave", ["hidden"], inherited=["mainbus-admins"]),
    13: User(13, "dev", ["customer-developers", "mainbus-vpn-users"]),
    14: User(14, "both", ["customer-developers", "authentik Read-only"], roles=["customer-admin", "authentik Read-only"]),
    15: User(15, "viaparent", ["hidden-too"], inherited=["customer-admins"], roles=["customer-admin"]),
    # A customer admin that made its own API token holds authentik's per-user managed role
    # (ak-managed-role--user-<pk>, the object permissions on its own token): not a role given by anyone, so not an
    # anomaly (the check script, scripts/authentik_customer_rights.py, excludes the prefix too). Together with a role
    # that is one, it still is.
    16: User(16, "tokenadmin", ["customer-admins"], roles=["customer-admin", "ak-managed-role--user-16"]),
    17: User(17, "tokendev", ["customer-developers"], roles=["ak-managed-role--user-17"]),
    18: User(18, "tokenreader", ["authentik Read-only"], roles=["ak-managed-role--user-18", "authentik Read-only"]),
}


class Event:
    def __init__(self, action, actor, app, model_name, name, pk=10, actor_pk=99, http=None):
        self.action, self.pk = action, uuid.UUID("12345678123456781234567812345678")
        self.user = {"pk": actor_pk, "username": actor} if actor else {}
        self.context = {"model": {"app": app, "model_name": model_name, "pk": pk, "name": name}}
        # event.context["http_request"], as Event.from_http writes it (authentik/events/models.py)
        if http is not None:
            self.context["http_request"] = http
        self.created = datetime(2026, 11, 3, 10, 0, tzinfo=UTC)


# What authentik 2026.8.4 recorded for a member change made by a user holding
# only the role customer-admin (the pinned image, a scratch database; the group
# pk is a 32 character hex string in the model, dashed in the path), through
# POST /api/v3/core/groups/<pk>/add_user/ and /remove_user/: one
# model_updated event of the group, nothing else (AuditMiddleware's
# m2m_changed_handler), with the request's path and method in the context.
VPN_PK = "7ebbade1e19042a58f87c3b3801d7a88"
VPN_PATH = "/api/v3/core/groups/7ebbade1-e190-42a5-8f87-c3b3801d7a88/"


def member_change(verb, actor="anna", actor_pk=3, name="mainbus-vpn-users", pk=VPN_PK, path=None, method="POST",
                  action="model_updated"):
    """A member change as authentik records it (verb: add_user or remove_user)."""
    http = {"path": path if path is not None else VPN_PATH + verb + "/", "method": method, "args": {},
            "user_agent": "", "request_id": "c1a9d4958f154c5083db5b4a19ad8912"}
    return Event(action, actor, "authentik_core", "group", name, pk=pk, actor_pk=actor_pk, http=http)


def run(expression, scope, helpers=None):
    names = ",".join(scope)
    code = f"def handler({names}):\n" + indent(expression, "    ") + f"\nresult = handler({names})"
    local = dict(scope)
    exec(compile(code, "authentik-alerts.yaml", "exec"), dict(helpers or {}), local)  # noqa: S102 (ours)
    return local["result"]


def fires(event):
    request = type("Request", (), {"context": {"event": event}})()
    return run(policy, {"request": request}, {"ak_user_by": lambda pk: USERS.get(pk)})


doc = yaml.load(BLUEPRINT.read_text(), Loader=TaggedLoader)
entries = {e["model"]: e for e in doc["entries"]}
# The operator's user names come from the environment (operator.usernames),
# substituted by Flux as operator_usernames, comma separated. Fictitious ones
# here.
VAR = "${operator_usernames}"
raw_policy = entries["authentik_policies_expression.expressionpolicy"]["attrs"]["expression"]
check(raw_policy.count(VAR) == 1, "the policy reads the operator's user names from the Flux variable operator_usernames")
policy = raw_policy.replace(VAR, "op1,op2")
# The installation's name and stage, substituted by Flux like the
# operator's names
# (https://docs.hardstaq.com/mainbus/alerts.html#customer-environment).
# Fictitious ones.
INSTALLATION = {"${mainbus_environment}": "acme-prod", "${mainbus_stage}": "prod"}
raw_mapping = entries["authentik_events.notificationwebhookmapping"]["attrs"]["expression"]
check(all(raw_mapping.count(v) == 1 for v in INSTALLATION)
      and set(re.findall(r"(?<!\$)\$\{\w+\}", raw_mapping)) == set(INSTALLATION),
      "the mapping reads the installation's name and stage from the Flux variables mainbus_environment and "
      "mainbus_stage, once each, and no other")
mapping = raw_mapping
for _var, _value in INSTALLATION.items():
    mapping = mapping.replace(_var, _value)
transport = entries["authentik_events.notificationtransport"]
rule = entries["authentik_events.notificationrule"]
binding = entries["authentik_policies.policybinding"]

# Who and what fires.
CUSTOMER, OP = "anna", "op1"
cases = [
    (Event("model_updated", CUSTOMER, "authentik_core", "group", "mainbus-admins"), True,
     "a customer admin changes mainbus-admins (its members included)"),
    (Event("model_created", CUSTOMER, "authentik_core", "group", "mainbus-shadow"), True,
     "a customer admin creates a group named mainbus-*"),
    (Event("model_updated", CUSTOMER, "authentik_core", "group", "mainbus-vpn-users"), True,
     "a customer admin changes mainbus-vpn-users itself"),
    (Event("model_updated", CUSTOMER, "authentik_core", "group", "authentik Admins"), True,
     "a customer admin changes authentik Admins"),
    (Event("model_deleted", CUSTOMER, "authentik_core", "group", "mainbus-viewers"), True,
     "a customer admin deletes a mainbus-* group"),
    (Event("model_updated", CUSTOMER, "authentik_core", "user", "C T", pk=2), True,
     "a customer admin changes the operator's user"),
    (Event("model_updated", CUSTOMER, "authentik_core", "user", "M", pk=5), True,
     "a customer admin puts a user in mainbus-admins from the user's side"),
    (Event("model_updated", CUSTOMER, "authentik_core", "user", "E", pk=6), True,
     "a customer admin makes a user superuser through some group"),
    (Event("model_updated", CUSTOMER, "authentik_brands", "brand", "authentik-default"), True,
     "a customer admin changes a brand"),
    (Event("model_updated", "", "authentik_flows", "flow", "default-authentication-flow"), True,
     "an anonymous request changes a flow"),
    (Event("model_deleted", CUSTOMER, "authentik_blueprints", "blueprintinstance", "MainBus - Claims"), True,
     "a customer admin deletes a blueprint"),
    (Event("model_updated", CUSTOMER, "authentik_rbac", "role", "customer-admin"), True,
     "a customer admin changes a role"),
    (Event("model_updated", OP, "authentik_core", "group", "mainbus-admins"), False,
     "the operator changes mainbus-admins"),
    (Event("model_updated", "akadmin", "authentik_brands", "brand", "authentik-default"), False,
     "akadmin changes a brand"),
    # A customer admin creates no group and holds no
    # change_group: any change of a group that is no member change fires.
    (Event("model_updated", CUSTOMER, "authentik_core", "group", "customer-devs"), True,
     "a customer admin changes a group that is no member change (a rename, the parents)"),
    (Event("model_updated", CUSTOMER, "authentik_core", "user", "B", pk=4), False,
     "a customer admin changes its user who is in mainbus-vpn-users"),
    (Event("model_updated", CUSTOMER, "authentik_core", "user", "A", pk=3), True,
     "a customer admin changes a customer admin that is not itself (appointing one is the operator's)"),
    (Event("model_updated", "anna", "authentik_core", "user", "A", pk=3, actor_pk=3), False,
     "a customer admin changes its own user (the settings page)"),
    (Event("model_deleted", CUSTOMER, "authentik_core", "user", "gone", pk=404), False,
     "a deleted user cannot be looked up and the deletion is quiet (its create or change event fires)"),
    (Event("model_created", CUSTOMER, "authentik_core", "application", "shop"), False,
     "a customer admin creates an application"),
    (Event("login", CUSTOMER, "authentik_core", "group", "mainbus-admins"), False,
     "an event that is no model change"),
]
# The one exception: a customer admin adds or removes people
# in mainbus-vpn-users. The request is the group's own add_user or remove_user
# action, on that group, by a user who holds the role customer-admin; anything
# else on a mainbus-* group fires as before.
MEMBER = ["add_user", "remove_user"]
_no_http = member_change("add_user")
del _no_http.context["http_request"]
_odd_http = member_change("add_user")
_odd_http.context["http_request"] = "POST /api/v3/core/groups/x/add_user/"
cases += [
    *[(member_change(v), False, f"a customer admin does {v} on mainbus-vpn-users (the exception)") for v in MEMBER],
    *[(member_change(v, actor="op1", actor_pk=2), False, f"the operator does {v} on mainbus-vpn-users")
      for v in MEMBER],
    *[(member_change(v, actor="bob", actor_pk=4), True,
       f"a user without the customer-admin role does {v} on mainbus-vpn-users") for v in MEMBER],
    *[(member_change(v, actor="reader", actor_pk=8), True,
       f"a holder of another role does {v} on mainbus-vpn-users") for v in MEMBER],
    *[(member_change(v, actor="root-anna", actor_pk=7), True,
       f"a customer admin who is a superuser does {v} on mainbus-vpn-users") for v in MEMBER],
    *[(member_change(v, actor="ghost", actor_pk=404), True,
       f"an actor that cannot be looked up does {v} on mainbus-vpn-users") for v in MEMBER],
    *[(member_change(v, name=g, pk=pk, path=f"/api/v3/core/groups/{pk}/{v}/"), True, f"a customer admin does {v} on {g}")
      for v in MEMBER for g, pk in (("mainbus-admins", "11111111222233334444555566667777"),
                                    ("mainbus-viewers", "88888888999900001111222233334444"))],
    # The pk in the path must be the group of the event, and the path exactly the action.
    (member_change("add_user", path="/api/v3/core/groups/11111111-2222-3333-4444-555566667777/add_user/"), True,
     "add_user on another group's path, event naming mainbus-vpn-users"),
    (member_change("add_user", pk="11111111222233334444555566667777"), True,
     "add_user on mainbus-vpn-users' path, event naming another group's pk"),
    (member_change("add_user", pk=10), True, "an event whose group pk is not a uuid string"),
    (member_change("add_user", path=VPN_PATH), True, "the group's own detail path (rename, attributes, parents)"),
    (member_change("add_user", path=VPN_PATH, method="PATCH"), True, "PATCH of mainbus-vpn-users (members field too)"),
    (member_change("add_user", method="PATCH"), True, "add_user path with another method"),
    (member_change("add_user", method="GET"), True, "add_user path with GET"),
    (member_change("add_user", path=VPN_PATH + "add_user"), True, "add_user path without the trailing slash"),
    (member_change("add_user", path=VPN_PATH + "add_user/x/"), True, "add_user path with a suffix"),
    (member_change("add_user", path="/x" + VPN_PATH + "add_user/"), True, "add_user path with a prefix"),
    (member_change("add_user", path=VPN_PATH + "add_user/?x=1"), True, "add_user path carrying a query string"),
    (member_change("add_user", path=VPN_PATH + "used_by/"), True, "another action of the group"),
    (member_change("add_user", path="/api/v3/core/users/7ebbade1-e190-42a5-8f87-c3b3801d7a88/add_user/"), True,
     "an add_user path of the users endpoint"),
    (member_change("add_user", action="model_deleted", path=VPN_PATH, method="DELETE"), True,
     "mainbus-vpn-users deleted"),
    (member_change("add_user", action="model_created", path="/api/v3/core/groups/"), True,
     "a new group named mainbus-vpn-users"),
    (_no_http, True, "a member change whose event has no http_request"),
    (_odd_http, True, "a member change whose http_request is not a mapping"),
    # The user's side of the same change (a person added to the group from the
    # user's page) was never alerted: the user is neither the operator nor holds
    # a privileged group. Unchanged.
    (Event("model_updated", CUSTOMER, "authentik_core", "user", "B", pk=4,
           http={"path": "/api/v3/core/users/4/", "method": "PATCH"}), False,
     "a customer admin puts a user in mainbus-vpn-users from the user's side"),
]
# The user side ("option 1": an operator has to intervene).
# A customer admin cannot be stopped from putting a user it made in a group of
# authentik's own, or in customer-admins, so the policy judges the user as it
# stands when the event is read: a user who holds a role other than
# customer-admin (authentik Read-only reads every event, the mail bodies with
# the recovery links among them; authentik Agent-Users), a customer admin who
# is not the actor, or a member of a mainbus-* group other than
# mainbus-vpn-users, through a parent included.
USER_PATCH = {"path": "/api/v3/core/users/9/", "method": "PATCH", "args": {}}
USER_POST = {"path": "/api/v3/core/users/", "method": "POST", "args": {}}
for action, http in (("model_created", USER_POST), ("model_updated", USER_PATCH)):
    verb = {"model_created": "create", "model_updated": "patch"}[action]
    cases += [
        (Event(action, CUSTOMER, "authentik_core", "user", "carol", pk=9, http=http), True,
         f"a customer admin does a {verb} of a user in authentik Read-only"),
        (Event(action, CUSTOMER, "authentik_core", "user", "agent", pk=10, http=http), True,
         f"a customer admin does a {verb} of a user in authentik Agent-Users"),
        (Event(action, CUSTOMER, "authentik_core", "user", "newadmin", pk=11, http=http), True,
         f"a customer admin does a {verb} of a user in customer-admins (appoints a further customer admin)"),
        (Event(action, CUSTOMER, "authentik_core", "user", "both", pk=14, http=http), True,
         f"a customer admin does a {verb} of a user who holds customer-admin and another role"),
        (Event(action, CUSTOMER, "authentik_core", "user", "dave", pk=12, http=http), True,
         f"a customer admin does a {verb} of a user whose group has mainbus-admins as its parent"),
        (Event(action, CUSTOMER, "authentik_core", "user", "viaparent", pk=15, http=http), True,
         f"a customer admin does a {verb} of a user whose group has customer-admins as its parent"),
        (Event(action, CUSTOMER, "authentik_core", "user", "dev", pk=13, http=http), False,
         f"a customer admin does a {verb} of a developer in customer-developers and mainbus-vpn-users"),
        (Event(action, OP, "authentik_core", "user", "carol", pk=9, http=http), False,
         f"the operator does a {verb} of a user in authentik Read-only"),
        (Event(action, OP, "authentik_core", "user", "newadmin", pk=11, http=http), False,
         f"the operator does a {verb} of a customer admin"),
        (Event(action, "newadmin", "authentik_core", "user", "newadmin", pk=11, actor_pk=11, http=http), False,
         f"a customer admin does a {verb} of its own user"),
        (Event(action, "carol", "authentik_core", "user", "carol", pk=9, actor_pk=9, http=http), True,
         f"a user in authentik Read-only does a {verb} of its own user (the role stays an anomaly)"),
    ]
# A managed role (authentik's ak-managed-role--user-<pk>, made when a user creates an API token) is not a role
# another person gave: the settings page of a customer admin that made a token stays quiet, as the check script's
# listing is. A real role next to it still fires.
for action, http in (("model_created", USER_POST), ("model_updated", USER_PATCH)):
    verb = {"model_created": "create", "model_updated": "patch"}[action]
    cases += [
        (Event(action, "tokenadmin", "authentik_core", "user", "tokenadmin", pk=16, actor_pk=16, http=http), False,
         f"a customer admin holding a managed role does a {verb} of its own user (its settings page)"),
        (Event(action, CUSTOMER, "authentik_core", "user", "tokendev", pk=17, http=http), False,
         f"a customer admin does a {verb} of a developer that holds only a managed role"),
        (Event(action, CUSTOMER, "authentik_core", "user", "tokenreader", pk=18, http=http), True,
         f"a customer admin does a {verb} of a user holding a managed role and authentik Read-only"),
    ]
# A user that no longer exists when the worker reads the event (a puppet a
# customer admin created or changed and deleted within the worker's latency,
# which is 1 to 3 s on a warm idle worker in Docker, about 5 s for the first
# events after a worker starts and up to 20 s under load; measured: a window of 0.41 s and an answer after
# 2.35 s)
# cannot be judged by what it held. The event of its creation or
# change fires; the event of its deletion, which every deleted user has, stays
# quiet. Only for a non-operator: the operator's own events never fire here.
for action, http in (("model_created", USER_POST), ("model_updated", USER_PATCH)):
    verb = {"model_created": "create", "model_updated": "patch"}[action]
    cases += [
        (Event(action, CUSTOMER, "authentik_core", "user", "puppet", pk=404, http=http), True,
         f"a customer admin does a {verb} of a user that no longer exists (a puppet deleted within the worker's latency)"),
        (Event(action, "bob", "authentik_core", "user", "puppet", pk=404, actor_pk=4, http=http), True,
         f"a user without the role does a {verb} of a user that no longer exists"),
        (Event(action, "", "authentik_core", "user", "puppet", pk=404, http=http), True,
         f"an anonymous request does a {verb} of a user that no longer exists"),
        (Event(action, "ghost", "authentik_core", "user", "puppet", pk=404, actor_pk=405, http=http), True,
         f"an actor that cannot be looked up does a {verb} of a user that no longer exists"),
        (Event(action, "newadmin", "authentik_core", "user", "puppet", pk=404, actor_pk=11, http=http), True,
         f"a customer admin does a {verb} of a user that no longer exists, whoever the user was"),
        (Event(action, OP, "authentik_core", "user", "puppet", pk=404, http=http), False,
         f"the operator does a {verb} of a user that no longer exists"),
        (Event(action, "akadmin", "authentik_core", "user", "puppet", pk=404, http=http), False,
         f"akadmin does a {verb} of a user that no longer exists"),
        (Event(action, CUSTOMER, "authentik_core", "user", "puppet", pk=None, http=http), True,
         f"a customer admin does a {verb} of a user whose event names no pk"),
    ]
cases += [
    (Event("model_deleted", CUSTOMER, "authentik_core", "user", "puppet", pk=404, http={
        "path": "/api/v3/core/users/404/", "method": "DELETE", "args": {}}), False,
     "a customer admin deletes a user (the deletion itself stays quiet: its create or change event fired)"),
    (Event("model_deleted", CUSTOMER, "authentik_core", "user", "puppet", pk=None), False,
     "a customer admin deletes a user whose event names no pk"),
]
# Any group, whatever its name (a customer admin creates no
# group; the hole was a group named like nothing, with mainbus-vpn-users,
# mainbus-admins or customer-admins as its parent).
CREATE = {"path": "/api/v3/core/groups/", "method": "POST", "args": {}}
ONE = "/api/v3/core/groups/12345678-1234-5678-1234-567812345678/"
for name in ("shadow", "contractors", "customer-contractor", "customer-developers", "mainbus-shadow", "Customer-X", ""):
    cases += [
        (Event("model_created", CUSTOMER, "authentik_core", "group", name, http=CREATE), True,
         f"a customer admin creates a group named {name!r}"),
        (Event("model_created", "bob", "authentik_core", "group", name, http=CREATE, actor_pk=4), True,
         f"a user without the role creates a group named {name!r}"),
        (Event("model_created", "", "authentik_core", "group", name, http=CREATE), True,
         f"an anonymous request creates a group named {name!r}"),
        (Event("model_created", OP, "authentik_core", "group", name, http=CREATE), False,
         f"the operator creates a group named {name!r}"),
        (Event("model_created", "akadmin", "authentik_core", "group", name, http=CREATE), False,
         f"akadmin creates a group named {name!r}"),
        (Event("model_updated", CUSTOMER, "authentik_core", "group", name, http={"path": ONE, "method": "PATCH"}), True,
         f"a customer admin changes the parents (or anything else) of a group named {name!r}"),
        (Event("model_updated", OP, "authentik_core", "group", name, http={"path": ONE, "method": "PATCH"}), False,
         f"the operator changes the parents of a group named {name!r}"),
        (Event("model_deleted", CUSTOMER, "authentik_core", "group", name, http={"path": ONE, "method": "DELETE"}), True,
         f"a customer admin deletes a group named {name!r}"),
    ]
# The member changes of the customer's groups by a customer admin stay quiet,
# like mainbus-vpn-users' (the exception above, now also for the groups of
# customer-groups.yaml); a member change of any other group does not, and
# customer-admins, the group that carries the role, is not one of them (a
# customer admin holds no member right on it, so an event there is an anomaly).
GROUP_PK = "9d7ffe10aa5b4c0d8c3e5c7d1f2a3b4c"
GROUP_PATH = "/api/v3/core/groups/9d7ffe10-aa5b-4c0d-8c3e-5c7d1f2a3b4c/"
for g in ("customer-developers", "customer-viewers", "customer-contractor"):
    for v in MEMBER:
        by = {"name": g, "pk": GROUP_PK, "path": GROUP_PATH + v + "/"}
        cases += [
            (member_change(v, **by), False, f"a customer admin does {v} on {g}"),
            (member_change(v, actor="op1", actor_pk=2, **by), False, f"the operator does {v} on {g}"),
            (member_change(v, actor="bob", actor_pk=4, **by), True, f"a user without the role does {v} on {g}"),
            (member_change(v, actor="root-anna", actor_pk=7, **by), True,
             f"a customer admin who is a superuser does {v} on {g}"),
            (member_change(v, actor="ghost", actor_pk=404, **by), True,
             f"an actor that cannot be looked up does {v} on {g}"),
        ]
    cases += [
        (member_change("add_user", name=g, pk=GROUP_PK, path=GROUP_PATH), True, f"the detail path of {g} (rename, parents)"),
        (member_change("add_user", name=g, pk=GROUP_PK, path=GROUP_PATH, method="PATCH"), True,
         f"PATCH of {g} (members field too)"),
        (member_change("add_user", name=g, pk=GROUP_PK, path=VPN_PATH + "add_user/"), True,
         f"add_user on another group's path, event naming {g}"),
        (member_change("add_user", name=g, pk=GROUP_PK, path=GROUP_PATH + "add_user/", action="model_created"), True,
         f"a new group named {g} (even on the add_user path)"),
        (member_change("add_user", name=g, pk=GROUP_PK, path=GROUP_PATH + "add_user/", action="model_deleted"), True,
         f"{g} deleted"),
    ]
for g in ("customer-admins", "contractors", "Customer-developers", "mainbus-admins", "shadow", "authentik Admins"):
    for v in MEMBER:
        cases.append((member_change(v, name=g, pk=GROUP_PK, path=GROUP_PATH + v + "/"), True,
                      f"a customer admin does {v} on {g}, which is no group of the exception"))
# An old group made by a customer admin before the change, named customer-*,
# with the parents moved: no exception covers it.
cases.append((Event("model_updated", CUSTOMER, "authentik_core", "group", "customer-old", pk=GROUP_PK,
                    http={"path": GROUP_PATH, "method": "PATCH", "args": {}}), True,
              "a customer admin moves the parents of an old group named customer-*"))
for event, want, what in cases:
    got = fires(event)
    check(got is want, f"policy: {what}: {'fires' if want else 'quiet'} (got {got})")
check(fires(None) is False, "policy: no event in the context is quiet")

# The operator list is the groups claim's (ADR-0024: one list of whom
# downstream trusts, and whose changes are not alerted).
ops = re.findall(r"^ *operators = .*$", raw_policy, re.M)
claims_expr = yaml.load(CLAIMS.read_text(), Loader=TaggedLoader)["entries"][0]["attrs"]["expression"]
claim_ops = re.findall(r"^ *operators = .*$", claims_expr, re.M)
check(len(ops) == 1 and [o.strip() for o in ops] == [o.strip() for o in claim_ops],
      f"policy's operators are the groups claim's ({ops} vs {claim_ops})")

# Matching is exact, as in the groups claim: a name that differs in case or
# spacing is not the operator. With no operator listed, only akadmin is, and
# the empty user name is not ("".split(",") is [""]).
for actor in ("Op1", "op1 ", "op1,op2"):
    event = Event("model_updated", actor, "authentik_core", "group", "mainbus-admins")
    check(fires(event) is True, f"policy: {actor!r} changes mainbus-admins: fires (not the operator)")
empty_policy = raw_policy.replace(VAR, "")
for actor, want in (("akadmin", False), ("op1", True), ("", True)):
    event = Event("model_updated", actor, "authentik_core", "group", "mainbus-admins")
    event.user = {"pk": 99, "username": actor}
    request = type("Request", (), {"context": {"event": event}})()
    got = run(empty_policy, {"request": request}, {"ak_user_by": lambda pk: USERS.get(pk)})
    check(got is want, f"policy with no operator listed: {actor!r} changes mainbus-admins: "
          f"{'fires' if want else 'quiet'} (got {got})")

# The body Alertmanager's API takes.
event = Event("model_updated", CUSTOMER, "authentik_core", "group", "mainbus-admins")
notification = type("Notification", (), {"event": event})()
body = run(mapping, {"notification": notification})
check(isinstance(body, list) and len(body) == 1 and isinstance(body[0], dict),
      "mapping returns a list of one alert (POST /api/v2/alerts takes postableAlerts, a list)")
alert = body[0] if isinstance(body, list) and body else {}
labels, notes = alert.get("labels", {}), alert.get("annotations", {})
check(set(alert) == {"labels", "annotations", "startsAt", "endsAt"},
      f"mapping's alert has labels, annotations, startsAt and endsAt only ({sorted(alert)})")
check(all(isinstance(k, str) and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", k) and isinstance(v, str) and v
          for k, v in labels.items()), "every label is a valid name with a non-empty string value")
check(labels.get("alertname") == "MainBusAuthentikInvariantChanged" and labels.get("severity") == "critical"
      and labels.get("audience") == "operator",
      "the alert is MainBusAuthentikInvariantChanged, critical, for the operator")
check(labels.get("actor") == CUSTOMER and labels.get("object") == "mainbus-admins"
      and labels.get("object_kind") == "authentik_core.group" and labels.get("action") == "model_updated",
      "labels say who changed what")
check(labels.get("mainbus_environment") == "acme-prod" and labels.get("mainbus_stage") == "prod"
      and "acme-prod" in notes.get("summary", ""),
      "labels mainbus_environment and mainbus_stage name the installation, as Prometheus's externalLabels do, "
      "and so does the summary")
check(labels.get("event") == event.pk.hex, "each event is its own alert (label event)")
check(notes.get("runbook_url") == runbook_url("MainBusAuthentikInvariantChanged") and notes.get("summary"),
      "annotations carry a summary and the runbook, its section of the docs site's alerts page")
check(alert.get("startsAt") == event.created and alert.get("endsAt") == event.created + timedelta(hours=1),
      "startsAt is the event's time, endsAt an hour later (authentik serialises both as ISO 8601)")
anon = Event("model_updated", "", "authentik_flows", "flow", None, pk="x1")
anon_body = run(mapping, {"notification": type("N", (), {"event": anon})()})
check(anon_body[0]["labels"]["actor"] == "unknown" and anon_body[0]["labels"]["object"] == "x1",
      "an event without user or name still has every label")

# Where it goes, and how often.
check(transport["attrs"].get("mode") == "webhook"
      and transport["attrs"].get("webhook_url") == "http://monitoring-alertmanager.mainbus-monitoring.svc:9093/api/v2/alerts"
      and transport["attrs"].get("send_once") is True
      and transport["attrs"].get("webhook_mapping_body") == ("!KeyOf", "alertmanager-body"),
      "transport: generic webhook to Alertmanager's v2 alerts API with the mapping, once per event")
check(rule["attrs"].get("transports") == [("!KeyOf", "alertmanager")]
      and rule["attrs"].get("destination_group") == ("!Find", ["authentik_core.group", ["name", "authentik Admins"]]),
      "rule: sends through the transport, to authentik Admins (always holds akadmin)")
check(binding["identifiers"].get("policy") == ("!KeyOf", "invariant-policy")
      and binding["identifiers"].get("target") == ("!KeyOf", "invariant-rule")
      and binding["attrs"].get("enabled") is True and binding["attrs"].get("negate") is False,
      "the policy is bound to the rule, enabled, not negated")

print(f"\n{len(failures)} failed" if failures else "\nall ok")
sys.exit(1 if failures else 0)
