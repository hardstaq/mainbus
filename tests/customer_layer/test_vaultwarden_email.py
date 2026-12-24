"""Runs the email scope mapping of Vaultwarden's authentik provider
(platform/authentik/blueprints/vaultwarden.yaml) against fake users, the way
authentik runs a property mapping: the expression wrapped in a function, with
request.user in scope (authentik/lib/expression/evaluator.py, wrap_expression,
2026.8.4 and 2026.11.0), with the module the system setting lives in faked
as each version has it: authentik.admin.utils.get_system_settings on 2026.11,
which removed multi-tenancy and the module authentik.tenants, and
authentik.tenants.utils.get_current_tenant (with no authentik.admin.utils) on
2026.8. The mapping reads the first and falls back to the second only on an
ImportError, so it is right on both sides of the upgrade.

What it proves (platform/vaultwarden/README.md, "The e-mail address"):
Vaultwarden refuses the first sign-in of anyone whose provider does not say
email_verified is true (SSO_ALLOW_UNKNOWN_EMAIL_VERIFICATION=false), and
authentik's own email scope says false for everybody. This mapping says true
only for an active internal user with an address who cannot change it
themselves, judged the way authentik's user settings flow decides it
(blueprints/default/flow-default-user-settings-flow.yaml, 2026.11.0):
request.user.group_attributes(request.http_request) (the brand's attributes,
then every group's, then the user's own) read at
"goauthentik.io/user/can-change-email", and only when none of them sets it,
the system setting default_user_change_email. A permission that is on at the
brand, on any group or on the user says false, whatever the system setting
is; so does a setting that cannot be read, neither module importable (the
imports are inside the try: the expression of 2026.8 imported
authentik.tenants at its top, which on 2026.11 raises out of the mapping and
loses the whole email claim, and Vaultwarden then refuses every SSO sign-in),
or any other kind of user. The address is always sent as the user has it. It
cannot say true from a constant.
"""

import sys
import types
from pathlib import Path
from textwrap import indent

import yaml

ROOT = Path(__file__).parents[2]
BLUEPRINT = ROOT / "platform/authentik/blueprints/vaultwarden.yaml"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


class TaggedLoader(yaml.SafeLoader):
    pass


TaggedLoader.add_multi_constructor("!", lambda loader, suffix, node: ("!" + suffix, None))


ATTR = "goauthentik.io/user/can-change-email"


class User:
    """authentik's User as far as the expression reads it. attributes are the user's own;
    groups is a list of group attribute dicts; the brand's come with the request."""

    def __init__(self, email="a@example.org", is_active=True, type="internal",  # noqa: A002 (authentik's field name)
                 attributes=None, groups=(), broken=False):
        self.email, self.is_active, self.type = email, is_active, type
        self.attributes, self.groups, self.broken = attributes or {}, list(groups), broken
        self.asked_with = "never called"

    def group_attributes(self, request=None):
        """authentik/core/models.py, User.group_attributes: the brand (only when a request is
        passed, and it has one), then the groups in order, then the user's own, last wins."""
        self.asked_with = request
        if self.broken:
            raise RuntimeError("group lookup failed")
        final = {}
        if request is not None and hasattr(request, "brand"):
            final.update(request.brand.attributes)
        for attrs in self.groups:
            final.update(attrs)
        final.update(self.attributes)
        return final


MODULES = ("authentik", "authentik.admin", "authentik.admin.utils", "authentik.tenants", "authentik.tenants.utils")


def with_settings(users_change_email):
    """authentik.admin.utils.get_system_settings as a module the expression can import, and no
    authentik.tenants (authentik 2026.11). users_change_email is the system setting
    default_user_change_email, or an exception to raise."""
    def get_system_settings():
        if isinstance(users_change_email, Exception):
            raise users_change_email
        return types.SimpleNamespace(default_user_change_email=users_change_email)

    for name in MODULES:
        sys.modules.pop(name, None)
    pkg = types.ModuleType("authentik")
    admin = types.ModuleType("authentik.admin")
    utils = types.ModuleType("authentik.admin.utils")
    utils.get_system_settings = get_system_settings
    pkg.admin, admin.utils = admin, utils
    sys.modules.update({"authentik": pkg, "authentik.admin": admin, "authentik.admin.utils": utils})


def with_tenant(users_change_email, admin_utils=False):
    """authentik 2026.8: authentik.tenants.utils.get_current_tenant, the setting a field of the tenant, and no
    authentik.admin.utils (admin_utils=False), or one without get_system_settings (admin_utils=True)."""
    def get_current_tenant():
        if isinstance(users_change_email, Exception):
            raise users_change_email
        return types.SimpleNamespace(default_user_change_email=users_change_email)

    for name in MODULES:
        sys.modules.pop(name, None)
    pkg = types.ModuleType("authentik")
    admin = types.ModuleType("authentik.admin")
    tenants = types.ModuleType("authentik.tenants")
    utils = types.ModuleType("authentik.tenants.utils")
    utils.get_current_tenant = get_current_tenant
    pkg.admin, pkg.tenants, tenants.utils = admin, tenants, utils
    sys.modules.update({"authentik": pkg, "authentik.admin": admin, "authentik.tenants": tenants,
                        "authentik.tenants.utils": utils})
    if admin_utils:
        admin.utils = types.ModuleType("authentik.admin.utils")
        sys.modules["authentik.admin.utils"] = admin.utils


def with_both(admin_value, tenant_value):
    """Both modules importable: the 2026.11 one must win."""
    with_tenant(tenant_value)
    utils = types.ModuleType("authentik.admin.utils")
    utils.get_system_settings = lambda: types.SimpleNamespace(default_user_change_email=admin_value)
    sys.modules["authentik.admin"].utils = utils
    sys.modules["authentik.admin.utils"] = utils


def with_broken_admin_utils():
    """authentik.admin.utils exists but fails to import with something other than an ImportError: no fallback to the
    tenant (that is only for 2026.8, where the module is missing), the claim fails closed."""
    with_tenant(False)
    sys.modules.pop("authentik.admin.utils", None)

    class Broken(types.ModuleType):
        def __getattr__(self, name):
            raise RuntimeError("settings module broken")

    sys.modules["authentik.admin.utils"] = Broken("authentik.admin.utils")


def without_authentik():
    """No authentik module importable at all: an import inside the expression raises ImportError."""
    for name in MODULES:
        sys.modules.pop(name, None)
    sys.modules["authentik"] = None  # import authentik.<anything> then raises ImportError


def run(expression, user, brand=None):
    """brand: the brand attributes (a dict) of the HTTP request, or None for a request without one."""
    http = types.SimpleNamespace() if brand is None else types.SimpleNamespace(
        brand=types.SimpleNamespace(attributes=brand))
    code = "def handler(request):\n" + indent(expression, "    ") + "\nresult = handler(request)"
    scope = {"request": types.SimpleNamespace(user=user, http_request=http)}
    exec(compile(code, "vaultwarden.yaml", "exec"), {}, scope)  # noqa: S102 (the blueprint is ours)
    return scope["result"]


doc = yaml.load(BLUEPRINT.read_text(), Loader=TaggedLoader)
mappings = [e for e in doc["entries"] if e["model"] == "authentik_providers_oauth2.scopemapping"]
check(len(mappings) == 1 and mappings[0]["attrs"]["scope_name"] == "email",
      "vaultwarden.yaml declares one scope mapping, for the email scope")
expr = mappings[0]["attrs"]["expression"]

# Nobody sets the permission anywhere and the system setting is off (authentik's default):
# an administrator set every address.
with_settings(False)
c = run(expr, User("alice@example.org"))
check(c == {"email": "alice@example.org", "email_verified": True},
      "an active internal user with an address, nobody allowed to change it: the address, verified")
c = run(expr, User("Mixed.Case@Example.org"))
check(c["email"] == "Mixed.Case@Example.org" and c["email_verified"] is True,
      "the address is sent as authentik has it (Vaultwarden lowercases it)")
for label, user in (("no address", User("")), ("an inactive user", User(is_active=False)),
                    ("an external user", User(type="external")),
                    ("a service account", User(type="service_account")),
                    ("an internal service account", User(type="internal_service_account"))):
    c = run(expr, user)
    check(c["email_verified"] is False and c["email"] == user.email, f"{label}: not verified")

# The system setting is on: users set their own address, so authentik knows nothing about it.
with_settings(True)
c = run(expr, User("mallory@example.org"))
check(c == {"email": "mallory@example.org", "email_verified": False},
      "users can change their own address (the system setting is on): not verified, whoever signs in")

# The system setting is only the fallback. authentik's user settings flow reads
# request.user.group_attributes(request.http_request).get(USER_ATTRIBUTE_CHANGE_EMAIL, system default),
# so the permission on the user, on any of their groups or on the brand overrides it. System setting off
# in every case below: the claim must still be false where the permission is on.
with_settings(False)
others = [{"unrelated": True}]
for label, user, brand in (
        ("on the user", User(attributes={ATTR: True}), None),
        ("on one of several groups", User(groups=[{"x": 1}, {ATTR: True}, {"y": 2}]), None),
        ("on the only group", User(groups=[{ATTR: True}]), None),
        ("on the brand", User(), {ATTR: True}),
        ("on the brand, with other groups", User(groups=others), {ATTR: True})):
    c = run(expr, user, brand)
    check(c["email_verified"] is False,
          f"the permission to change the address is set {label}, the system setting is off: not verified")
    check(c["email"] == user.email, f"the permission is on {label}: the address is still sent as it is")

# The request is passed to group_attributes: that is what merges the brand's attributes. Without it
# a brand-level permission would be missed (the brand cases above fail then); this names the reason.
u = User()
run(expr, u, {})
check(hasattr(u.asked_with, "brand"),
      "group_attributes is called with the HTTP request (it merges the brand's attributes)")

# Where the permission is set off explicitly it wins over a system setting that is on, as in the flow.
with_settings(True)
for label, user, brand in (("on the user", User(attributes={ATTR: False}), None),
                           ("on a group", User(groups=[{ATTR: False}]), None),
                           ("on the brand", User(), {ATTR: False})):
    c = run(expr, user, brand)
    check(c["email_verified"] is True,
          f"the permission is explicitly off {label}, the system setting is on: verified, as authentik's flow decides")
# The user's own value beats a group's, a group's beats the brand's.
check(run(expr, User(attributes={ATTR: True}, groups=[{ATTR: False}]), {ATTR: False})["email_verified"] is False,
      "the user's own permission beats their groups' and the brand's")
check(run(expr, User(groups=[{ATTR: True}]), {ATTR: False})["email_verified"] is False,
      "a group's permission beats the brand's")

# Anything that cannot be read: fail closed.
for exc in (RuntimeError("no settings row"), LookupError("gone")):
    with_settings(exc)
    c = run(expr, User("alice@example.org"))
    check(c["email_verified"] is False, f"the system setting cannot be read ({type(exc).__name__}): not verified")
# authentik 2026.8 (no authentik.admin.utils): the same mapping reads the tenant's setting, so it can be applied
# while 2026.8.7 still runs and is right the moment 2026.11 starts (upgrade note 3).
for admin_utils, label in ((False, "no authentik.admin.utils"), (True, "an authentik.admin.utils without "
                                                                     "get_system_settings")):
    with_tenant(False, admin_utils)
    c = run(expr, User("alice@example.org"))
    check(c == {"email": "alice@example.org", "email_verified": True},
          f"authentik 2026.8 ({label}): the tenant's setting is read, off: verified")
    with_tenant(True, admin_utils)
    check(run(expr, User("alice@example.org"))["email_verified"] is False,
          f"authentik 2026.8 ({label}): the tenant's setting on: not verified")
    with_tenant(False, admin_utils)
    check(run(expr, User(groups=[{ATTR: True}]))["email_verified"] is False,
          f"authentik 2026.8 ({label}): the permission on a group still wins over the tenant's setting")
    with_tenant(RuntimeError("no tenant"), admin_utils)
    c = run(expr, User("alice@example.org"))
    check(c == {"email": "alice@example.org", "email_verified": False},
          f"authentik 2026.8 ({label}): the tenant cannot be read: not verified, the address still sent")
# Both importable (not a real authentik, but the order must not depend on it): 2026.11's system settings win.
with_both(True, False)
check(run(expr, User())["email_verified"] is False, "both modules importable: the system settings are read, not the "
                                                    "tenant (setting on there, off in the tenant: not verified)")
with_both(False, True)
check(run(expr, User())["email_verified"] is True, "both modules importable: the system settings are read, not the "
                                                   "tenant (setting off there, on in the tenant: verified)")
# authentik.admin.utils fails with something other than an ImportError: no fallback, fail closed.
with_broken_admin_utils()
c = run(expr, User("alice@example.org"))
check(c == {"email": "alice@example.org", "email_verified": False},
      "authentik.admin.utils fails with an error that is not an ImportError: not verified (no fallback to the tenant), "
      "the address still sent")
# Neither module can be imported (an authentik that moved it again): fail closed, and the address is still sent.
without_authentik()
c = run(expr, User("alice@example.org"))
check(c == {"email": "alice@example.org", "email_verified": False},
      "neither authentik.admin.utils nor authentik.tenants.utils can be imported: not verified, the address still "
      "sent (both imports are inside the try)")
# An expression that imports authentik.tenants at its top, as the one up to 2026.8 did, raises out of the mapping on
# 2026.11 (authentik then sends no email claim at all). This one names the module only in the ImportError fallback.
check(expr.count("authentik.tenants") == 1
      and "except ImportError:\n        from authentik.tenants.utils import get_current_tenant as get_system_settings"
      in expr and expr.index("from authentik.admin.utils import get_system_settings") < expr.index("authentik.tenants"),
      "the expression reads the system settings of authentik 2026.11 (authentik.admin.utils) first, and 2026.8's "
      "tenant only on an ImportError")
with_settings(False)
check(set(run(expr, User())) == {"email", "email_verified"}, "with the settings back, the claim is the two keys again")
with_settings(False)
c = run(expr, User("alice@example.org", broken=True))
check(c["email_verified"] is False and c["email"] == "alice@example.org",
      "the groups' attributes cannot be read: not verified, the address still sent")

# Only the claim it sets: nothing is created and nothing but the two claims comes back.
with_settings(False)
check(set(run(expr, User())) == {"email", "email_verified"} and "create" not in expr,
      "the mapping returns the email and email_verified claims only and creates nothing")

sys.exit(1 if failures else 0)
