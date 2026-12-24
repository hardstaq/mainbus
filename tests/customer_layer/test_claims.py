"""Runs authentik's profile scope mapping (platform/authentik/blueprints/claims.yaml)
against fake users, the way authentik 2026.8.4 runs a property mapping: the
expression wrapped in a function, with request.user and the evaluator's
helpers in scope (authentik/lib/expression/evaluator.py, wrap_expression).

What it proves (ADR-0024, "Downstream tools do not trust group names
blindly"): the groups claim carries a mainbus-* group only for the operator
usernames (akadmin and the environment's, substituted here with fictitious
ones), except the customer-facing ones; every other group passes; an empty
list trusts akadmin only; the other claims are authentik's default profile
claims.
"""

import sys
from pathlib import Path
from textwrap import indent

import yaml

ROOT = Path(__file__).parents[2]
BLUEPRINT = ROOT / "platform/authentik/blueprints/claims.yaml"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class TaggedLoader(yaml.SafeLoader):
    pass


TaggedLoader.add_multi_constructor("!", lambda loader, suffix, node: ("!" + suffix, None))


class Groups:
    def __init__(self, names):
        self._names = names

    def all(self):
        return [type("Group", (), {"name": n})() for n in self._names]


class User:
    def __init__(self, username, groups, name="A Person", attributes=None, avatar=None):
        self.username, self.name, self.avatar = username, name, avatar
        self.attributes = attributes or {}
        self.groups = Groups(groups)


# authentik's helpers, as authentik/lib/expression/evaluator.py and
# authentik/policies/utils.py define them.
def ak_obj_attr(obj, attr_key, fallback=None):
    value = obj.attributes.get(attr_key)
    if value is None and fallback is not None:
        return getattr(obj, fallback, fallback)
    return value


def delete_none_values(d):
    return {k: v for k, v in d.items() if v is not None}


def run(expression, user):
    code = "def handler(request):\n" + indent(expression, "    ") + "\nresult = handler(request)"
    scope = {"request": type("Request", (), {"user": user})()}
    exec(compile(code, "claims.yaml", "exec"),  # noqa: S102 (the blueprint is ours)
         {"ak_obj_attr": ak_obj_attr, "delete_none_values": delete_none_values}, scope)
    return scope["result"]


doc = yaml.load(BLUEPRINT.read_text(), Loader=TaggedLoader)
mappings = [e for e in doc["entries"] if e["model"] == "authentik_providers_oauth2.scopemapping"]
check(len(mappings) == 1 and mappings[0]["attrs"]["scope_name"] == "profile",
      "claims.yaml declares one scope mapping, for the profile scope")
raw = mappings[0]["attrs"]["expression"]
# The operator's user names come from the environment (operator.usernames
# in environment.yml), substituted by Flux as operator_usernames, comma
# separated. Fictitious ones here.
VAR = "${operator_usernames}"
check(raw.count(VAR) == 1, "the expression reads the operator's user names from the Flux variable operator_usernames")
expr = raw.replace(VAR, "op1,op2")

ALL = ["mainbus-admins", "mainbus-viewers", "mainbus-vpn-users", "customer-admins", "customer-developers",
       "customer-viewers", "customer-devs", "authentik Admins", "mainbus-made-up"]
OTHERS = ["mainbus-vpn-users", "customer-admins", "customer-developers", "customer-viewers", "customer-devs",
          "authentik Admins"]

for operator in ("op1", "op2", "akadmin"):
    c = run(expr, User(operator, ALL))
    check(c["groups"] == ALL, f"operator {operator} gets every group, mainbus-* included, in order")

for who in ("alice", "Op1", "op1 ", " op2", "op1,op2", "akadmin2", "mainbus-admin", ""):
    c = run(expr, User(who, ALL))
    check(c["groups"] == OTHERS,
          f"user {who!r} gets no privileged mainbus-* group, keeps mainbus-vpn-users and every other group")

# No operator listed: akadmin only, and the empty user name is no operator
# ("".split(",") is [""]).
empty = raw.replace(VAR, "")
check(run(empty, User("akadmin", ALL))["groups"] == ALL, "with no operator listed, akadmin still gets every group")
for who in ("", "op1"):
    check(run(empty, User(who, ALL))["groups"] == OTHERS,
          f"with no operator listed, user {who!r} gets no privileged mainbus-* group")

# The customer's groups: customer-developers and customer-viewers pass for
# everybody as they are, with no change to the expression and no list of customer groups in it
# (Grafana's role mapping, Kubernetes' oidc:customer-developers and oidc:customer-viewers read them
# from this claim), next to the base group mainbus-vpn-users; and the operator's read-only group
# mainbus-viewers stays out of a customer's token (operator only).
check("customer-developers" not in raw and "customer-viewers" not in raw and "customer_facing = {\"mainbus-vpn-users\"}" in raw,
      "the expression names no customer group: customer-developers and customer-viewers pass by the rule alone")
for who, groups in (("dev1", ["mainbus-vpn-users", "customer-developers"]), ("view1", ["mainbus-vpn-users", "customer-viewers"]),
                    ("both", ["customer-viewers", "customer-developers", "mainbus-vpn-users"]),
                    ("only", ["customer-developers"])):
    check(run(expr, User(who, groups))["groups"] == groups,
          f"user {who!r} keeps {groups} in the groups claim, in order")
c = run(expr, User("dev2", ["mainbus-viewers", "mainbus-vpn-users", "customer-developers"]))
check(c["groups"] == ["mainbus-vpn-users", "customer-developers"],
      "a customer's developer put in mainbus-viewers gets it dropped from the claim (operator only), the rest stays")
c = run(expr, User("op1", ["mainbus-viewers", "customer-developers", "customer-viewers"]))
check(c["groups"] == ["mainbus-viewers", "customer-developers", "customer-viewers"],
      "the operator's claim carries mainbus-viewers and the customer's groups alike")
for look in ("customer-developer", "Customer-developers", "customer-developers ", "mainbus-customer-developers"):
    check((look in run(expr, User("eve", [look]))["groups"]) == (not look.startswith("mainbus-")),
          f"a group named {look!r} follows the same rule (only a mainbus- prefix is dropped)")

c = run(expr, User("bob", []))
check(c["groups"] == [], "a user without groups gets an empty groups claim")

c = run(expr, User("carol", ["customer-admins"], name="Carol C", attributes={"family_name": "C"}))
check(set(c) == {"name", "given_name", "family_name", "preferred_username", "nickname", "groups"}
      and c["name"] == "Carol C" and c["given_name"] == "Carol C" and c["family_name"] == "C"
      and c["preferred_username"] == c["nickname"] == "carol",
      "the other claims are authentik's default profile claims (name, given and family name, user name)")
c = run(expr, User("dave", [], avatar="data:image/svg+xml;base64,AAAA"))
check("picture" not in c, "an inline avatar is not sent (authentik's default)")
c = run(expr, User("erin", [], avatar="https://example.org/a.png"))
check(c.get("picture") == "https://example.org/a.png", "a URL avatar is sent as picture (authentik's default)")

sys.exit(1 if failures else 0)
