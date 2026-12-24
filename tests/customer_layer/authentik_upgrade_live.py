"""Proves in local Docker that MainBus moves from authentik 2026.8.7 to the image the
release file pins (2026.11.0), with every blueprint of the
repository, on a database upgraded from 2026.8.7 and on a fresh one. No cluster,
no installation, no lab is touched.

    uv run python tests/customer_layer/authentik_upgrade_live.py [--from-ref REF] [--keep]
        [--only upgrade,fresh,nobase]

Needs docker (or the daemon's socket) and the images both release files pin (it
pulls them when they are missing). Not part of mainbus test, like its sibling
tests/customer_layer/authentik_groups_live.py, whose scratch stack and customer
admin matrix it reuses; the expected output is kept in
tests/customer_layer/authentik_upgrade_live.expected. Run it before a release
that changes authentik's version (platform/authentik/README.md, "2026.11").

What it runs (every container is named authentik-ak2611-<scenario>-<part> and
removed at the end unless --keep; the users it makes exist only inside the
scratch database, never in an installation; the secrets are scratch values and
are never printed):

  upgrade  2026.8.7 (the image of --from-ref's releases/v0.2.0.yaml, default
           8d4f3b88, the release before this change) with that ref's fifteen
           blueprints and its support Job script, applied on an empty database:
           a customer admin, three people for the Vaultwarden email claim (one
           with a password), the support Job's run. What is read there: the
           system settings, each person's sub and email claim for the
           vaultwarden provider, the roles. Then the server and the worker are
           replaced by the pinned image with this checkout's blueprints, on the
           same database: the 2026.8 email mapping, still in the database until
           the worker applies the new blueprint, fails on 2026.11 (the import),
           while this checkout's mapping is right on 2026.8.7 (the tenant's
           setting) and on 2026.11 before the new worker has run (so applied
           first, it leaves no window); every blueprint applies; the settings, the subs, the claims and the
           password survive; the support Job of this checkout changes nothing,
           then sets back what an administrator changed; an empty base URL is
           refused; authentik Read-only opens the admin interface; the rights
           check passes with the leftover auth.view_group; the VPN leavers'
           calls answer; no metric carries a tenant label; JIT is off for the
           role; and the customer admin matrix of the sibling (status codes, the
           alert's verdicts on the real events, the check mode) holds.
  fresh    An empty database, the pinned image, this checkout's blueprints:
           every blueprint applies, the support Job sets the two settings the
           seeded base URL leaves, the claims, the role without auth.view_group
           and the check passing.
  nobase   The pinned image on an empty database without AUTHENTIK_WEB__BASE_URL:
           the automated install does not start (2026.11 requires it; the
           HelmRelease sets it).

Every container, network and temporary directory it makes is removed at the end.
"""

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
import authentik_groups_live as g  # noqa: E402 (the sibling's stack, matrix and checks)

ROOT = g.ROOT
BP_DIR = ROOT / "platform/authentik/blueprints"
DEFAULT_REF = "8d4f3b88"
PREFIX = "authentik-ak2611"
# What Flux substitutes, with fictitious values of a scratch installation.
FLUX = {"${operator_usernames}": "op1", "${mainbus_environment}": "scratch", "${mainbus_stage}": "lab",
        "${mainbus_domain}": "scratch.test", "${forgejo_host}": "git.scratch.test",
        "${headlamp_host}": "cluster.scratch.test", "${mainbus_ui_host}": "mainbus.scratch.test",
        "${monitoring_metrics_host}": "grafana.scratch.test", "${vaultwarden_host}": "pass.scratch.test",
        "${wg_portal_host}": "vpn.scratch.test", "${headlamp_context_b64}": "c2NyYXRjaA"}
BASE_URL = "https://auth.scratch.test"
AKADMIN = "scratchtoken0123456789"  # the sibling's AUTHENTIK_BOOTSTRAP_TOKEN
TS_TOKEN = "ak2611tenantsettings0123456789"
LV_TOKEN = "ak2611vpnleavers0123456789"
# The worker's !Env values (the client secrets and the two service account tokens), scratch ones.
SECRETS = {"MAINBUS_GRAFANA_CLIENT_SECRET": "scratch-grafana", "MAINBUS_HEADLAMP_CLIENT_SECRET": "scratch-headlamp",
           "MAINBUS_FORGEJO_CLIENT_SECRET": "scratch-forgejo", "MAINBUS_WG_PORTAL_CLIENT_SECRET": "scratch-wg-portal",
           "MAINBUS_VAULTWARDEN_CLIENT_SECRET": "scratch-vaultwarden", "MAINBUS_UI_CLIENT_SECRET": "scratch-ui",
           "MAINBUS_VPN_LEAVERS_TOKEN": LV_TOKEN, "MAINBUS_TENANT_SETTINGS_TOKEN": TS_TOKEN}
LINKS = [{"name": "Support: open a ticket in Forgejo",
          "href": "https://git.scratch.test/user/oauth2/MainBus?redirect_to=%2Fmainbus-support%2Fsupport"},
         {"name": "No account, or Forgejo down: support@scratch.test", "href": "mailto:support@scratch.test"}]
check, sh, row = g.check, g.sh, g.row
STACKS = []


def tag(image):
    """2026.11.0 from ghcr.io/goauthentik/server:2026.11.0@sha256:..."""
    return image.split("@")[0].rsplit(":", 1)[1]


def blueprint_files(ref):
    if ref is None:
        return sorted(p.name for p in BP_DIR.glob("*.yaml"))
    out = sh("git", "-C", str(ROOT), "ls-tree", "--name-only", f"{ref}:platform/authentik/blueprints").stdout
    return sorted(n for n in out.split() if n.endswith(".yaml"))


def blueprint_names(ref):
    names = []
    for f in blueprint_files(ref):
        names.append(yaml.safe_load(all_text(f, ref).split("\nentries:")[0])["metadata"]["name"])
    return names


def all_text(name, ref):
    path = f"platform/authentik/blueprints/{name}"
    text = (ROOT / path).read_text() if ref is None else sh("git", "-C", str(ROOT), "show", f"{ref}:{path}").stdout
    for var, value in FLUX.items():
        text = text.replace(var, value)
    if "${" in text:
        raise SystemExit(f"{name}: a Flux variable this proof does not know: {re.findall(r'[$][{][a-z0-9_]+[}]', text)}")
    return text


def release_image(ref):
    text = (ROOT / "releases/v0.2.0.yaml").read_text() if ref is None else \
        sh("git", "-C", str(ROOT), "show", f"{ref}:releases/v0.2.0.yaml").stdout
    return yaml.safe_load(text)["identity"]["authentik"]["image"]


def stack(tag, image, pg, ref, base_url=True):
    env = [x for k, v in SECRETS.items() for x in ("-e", f"{k}={v}")]
    st = g.Stack(tag, image, pg, prefix=PREFIX, blueprints=blueprint_files(ref), names=blueprint_names(ref),
                 text=all_text, extra_env=env)
    if not base_url:
        i = st.env.index("AUTHENTIK_WEB__BASE_URL=https://auth.scratch.test")
        del st.env[i - 1:i + 1]
    STACKS.append(st)
    return st


# --- Code that runs inside authentik (Django shell) -----------------------------------
# Three people of the scratch database, all in mainbus-vpn-users: one nobody lets change its address (verified), one
# whose own attribute lets it (not verified), one external (not verified). The first gets a password on 2026.8.7.
PEOPLE = '''
import json
from authentik.core.models import Group, User
vpn = Group.objects.get(name="mainbus-vpn-users")
for name, attrs, typ in (("ak2611-person", {}, "internal"),
                         ("ak2611-may-change", {"goauthentik.io/user/can-change-email": True}, "internal"),
                         ("ak2611-external", {}, "external")):
    u, _ = User.objects.get_or_create(username=name, defaults={"name": name, "email": name + "@scratch.test",
                                                                "attributes": attrs, "type": typ})
    vpn.users.add(u)
u = User.objects.get(username="ak2611-person")
try:  # 2026.8: on the user; 2026.11: on a password device (user.set_password raises)
    u.set_password("scratch-person-password")
    u.save()
except NotImplementedError:
    from authentik.stages.password.models import PasswordDevice
    PasswordDevice.set_password(u, "scratch-person-password")
print("OUT " + json.dumps({"made": sorted(u.username for u in vpn.users.filter(username__startswith="ak2611-"))}))
'''

# The vaultwarden provider's claims for each person, as its userinfo endpoint computes them (UserInfoView.get_claims,
# the same in 2026.8.7 and 2026.11.0), and the sub its sub_mode hashed_user_id gives (user.uid, id_token.py).
CLAIMS = '''
import json
from django.test import RequestFactory
from authentik.brands.models import Brand
from authentik.core.models import User
from authentik.providers.oauth2.models import AccessToken, OAuth2Provider
from authentik.providers.oauth2.views.userinfo import UserInfoView
provider = OAuth2Provider.objects.get(name="vaultwarden")
out = {"sub_mode": provider.sub_mode}
for name in ("ak2611-person", "ak2611-may-change", "ak2611-external"):
    user = User.objects.get(username=name)
    req = RequestFactory().get("/application/o/userinfo/")
    req.brand = Brand.objects.get(default=True)
    req.user = user
    token = AccessToken(provider=provider, user=user)
    token.scope = ["openid", "email", "profile"]
    view = UserInfoView()
    view.request = req
    claims = view.get_claims(provider, token)
    out[name] = {"sub": user.uid, "email": claims.get("email"), "email_verified": claims.get("email_verified"),
                 "groups": sorted(claims.get("groups") or [])}
print("OUT " + json.dumps(out))
'''

# The email mapping as it stands in the database, or (expression given) an unsaved one with that expression, evaluated
# directly for ak2611-person: on 2026.11 the one of 2026.8 imports a module that is gone.
def mapping_code(expression=None):
    return '''
import json
from django.test import RequestFactory
from authentik.brands.models import Brand
from authentik.core.models import User
from authentik.providers.oauth2.models import AccessToken, OAuth2Provider, ScopeMapping
EXPRESSION = %r
if EXPRESSION is None:
    m = ScopeMapping.objects.get(name="MainBus: OpenID 'email' (Vaultwarden)")
else:
    m = ScopeMapping(name="ak2611 scratch email", scope_name="email", expression=EXPRESSION)
provider = OAuth2Provider.objects.get(name="vaultwarden")
user = User.objects.get(username="ak2611-person")
req = RequestFactory().get("/application/o/userinfo/")
req.brand = Brand.objects.get(default=True)
req.user = user
try:
    value = m.evaluate(user=user, request=req, provider=provider, token=AccessToken(provider=provider, user=user))
    out = {"value": value}
except Exception as exc:
    cause = exc.__cause__ or exc
    out = {"raises": type(exc).__name__, "cause": type(cause).__name__, "message": str(cause)[:120]}
out["imports"] = sorted(set(l.strip() for l in m.expression.splitlines() if l.strip().startswith("from ")))
print("OUT " + json.dumps(out))
''' % (expression,)


class _Tagged(yaml.SafeLoader):
    """Reads a blueprint with its !Find, !KeyOf, !Env tags as None."""


_Tagged.add_multi_constructor("!", lambda loader, suffix, node: None)


def email_expression(ref):
    """The Vaultwarden email scope's expression in vaultwarden.yaml of `ref` (None: this checkout)."""
    doc = yaml.load(all_text("vaultwarden.yaml", ref), Loader=_Tagged)  # noqa: S506 (a SafeLoader subclass)
    return next(e for e in doc["entries"] if e.get("id") == "vaultwarden-email-scope")["attrs"]["expression"]
NEW_IMPORTS = ["from authentik.admin.utils import get_system_settings",
               "from authentik.tenants.utils import get_current_tenant as get_system_settings"]

PASSWORDS = '''
import json
from authentik.core.models import User
u = User.objects.get(username="ak2611-person")
out = {"person_password_checks": u.check_password("scratch-person-password"),
       "akadmin_password_checks": User.objects.get(username="akadmin").check_password("scratchpw")}
try:
    u.set_password("another")
    out["set_password"] = "accepted"
except NotImplementedError as exc:
    out["set_password"] = "NotImplementedError: " + str(exc)
for sa in ("mainbus-tenant-settings", "mainbus-vpn-leavers"):
    s = User.objects.get(username=sa)
    out[sa] = {"type": s.type, "usable_password": s.has_usable_password()}
print("OUT " + json.dumps(out))
'''


def roles_code(names):
    return '''
import json
from authentik.core.models import User
from authentik.rbac.models import Role
from guardian.models import RoleModelPermission
out = {}
for name in %r:
    r = Role.objects.filter(name=name).first()
    out[name] = None if r is None else sorted(
        f"{p.content_type.app_label}.{p.permission.codename}" for p in RoleModelPermission.objects.filter(role=r)
        if p.permission.codename in ("access_admin_interface", "view_group", "add_group", "view_user", "add_user",
                                     "view_system_settings", "edit_system_settings", "view_event"))
print("OUT " + json.dumps(out))
''' % (names,)


READONLY_MEMBER = '''
import json
from authentik.core.models import User
u = User.objects.get(username="nogroup-u4")
print("OUT " + json.dumps({"groups": sorted(g.name for g in u.groups.all()),
                           "admin_interface": u.has_perm("authentik_rbac.access_admin_interface"),
                           "view_event": u.has_perm("authentik_events.view_event")}))
'''


def settings(st):
    s, d = st.call("GET", "/admin/settings/", token=AKADMIN)
    return {k: d.get(k) for k in ("footer_links", "impersonation", "base_url", "default_user_change_email",
                                  "avatars")} if s == 200 else {"status": s}


def version(st):
    s, d = st.call("GET", "/admin/version/", token=AKADMIN)
    return d.get("version_current") if s == 200 else f"HTTP {s}"


def support_job(st, image, ref):
    """The support Job's script (of `ref`, or this checkout), in `image`, as the Job runs it: its own service account's
    token from a mounted file, plain HTTP to the server, a read-only root file system, uid 1000."""
    path = "platform/authentik/support/tenant_settings.py"
    text = (ROOT / path).read_text() if ref is None else sh("git", "-C", str(ROOT), "show", f"{ref}:{path}").stdout
    for d in ("script", "token"):
        (st.dir / d).mkdir(exist_ok=True)
    (st.dir / "script" / "tenant_settings.py").write_text(text)
    (st.dir / "token" / "token").write_text(TS_TOKEN + "\n")
    p = sh("docker", "run", "--rm", "--name", f"{st.name}-job", "--network", st.name, "--user", "1000:1000",
           "--read-only", "--entrypoint", "python3",
           "-e", f"AUTHENTIK_URL=http://{st.name}-server:9000", "-e", "TOKEN_FILE=/run/secrets/authentik/token",
           "-e", f"FOOTER_LINKS={json.dumps(LINKS)}", "-e", f"BASE_URL={BASE_URL}", "-e", "WAIT_SECONDS=300",
           "-v", f"{st.dir}/script:/etc/support/script:ro", "-v", f"{st.dir}/token:/run/secrets/authentik:ro",
           image, "-I", "/etc/support/script/tenant_settings.py", check_rc=False, timeout=400)
    out = [ln for ln in (p.stdout + p.stderr).splitlines() if not ln.startswith("waiting for")]
    for ln in out:
        print("     job: " + ln[:200])
    check(TS_TOKEN not in p.stdout + p.stderr, "the support Job's output never carries its token")
    return p.returncode, out


def metrics(st):
    """The authentik_* series of the server's and the worker's port 9300 that carry a tenant label, and which of the
    four metrics 2026.11 took the label from were exported."""
    code = ("import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:9300/metrics',timeout=20)"
            ".read().decode())")
    tenant, four = [], set()
    for part in ("server", "worker"):
        p = sh("docker", "exec", f"{st.name}-{part}", "python3", "-c", code, check_rc=False, timeout=60)
        for ln in p.stdout.splitlines():
            if ln.startswith("authentik_") and "tenant=" in ln:
                tenant.append(ln.split("{")[0])
            m = re.match(r"(authentik_(outposts_connected|outposts_last_update|policies_cached|flows_cached))\b", ln)
            if m:
                four.add(m.group(1))
    return sorted(set(tenant)), sorted(four)


def jit(st):
    p = sh("docker", "exec", "-e", "PGPASSWORD=scratch", f"{st.name}-db", "psql", "-h", "127.0.0.1", "-U", "authentik",
           "-d", "authentik", "-Atc",
           "select coalesce(array_to_string(s.setconfig, ','), '') from pg_db_role_setting s "
           "join pg_roles r on r.oid = s.setrole where r.rolname = 'authentik'", check_rc=False)
    return p.stdout.strip()


def leavers(st):
    """The two calls of the VPN leavers job (rust/src/leavers.rs), with its own service account's token."""
    s1, d = st.call("GET", "/core/groups/?name=mainbus-vpn-users", token=LV_TOKEN)
    pk = d["results"][0]["pk"] if s1 == 200 and d.get("results") else ""
    s2, d2 = st.call("GET", f"/core/users/?groups_by_pk={pk}&page=1&page_size=100", token=LV_TOKEN)
    users = sorted(u.get("username") for u in (d2 or {}).get("results", []) if s2 == 200)
    return s1, s2, users


# Who is in mainbus-vpn-users, and who is not, read from the database: the leavers job's filter must return exactly
# the members (2026.11 ignores a filter it no longer knows and returns every user).
VPN_MEMBERS = '''
import json
from authentik.core.models import Group, User
members = sorted(u.username for u in Group.objects.get(name="mainbus-vpn-users").users.all())
print("OUT " + json.dumps({"members": members,
                           "others": sorted(u.username for u in User.objects.exclude(username__in=members))}))
'''


def common_after(st, phase, image):
    """What holds on the pinned image, upgraded or fresh."""
    check(version(st) == tag(image), f"[{phase}] authentik answers version {version(st)}")
    claims = st.ak_shell(CLAIMS)
    check(claims["ak2611-person"]["email_verified"] is True
          and claims["ak2611-person"]["email"] == "ak2611-person@scratch.test"
          and claims["ak2611-may-change"]["email_verified"] is False
          and claims["ak2611-external"]["email_verified"] is False,
          f"[{phase}] the Vaultwarden email claim: verified for the person nobody lets change its address, not for the "
          f"one whose attribute lets it nor for an external user ({ {k: v for k, v in claims.items() if k != 'sub_mode'} })")
    s, _ = st.call("PATCH", "/admin/settings/", {"default_user_change_email": True}, token=AKADMIN)
    on = st.ak_shell(CLAIMS)
    s2, _ = st.call("PATCH", "/admin/settings/", {"default_user_change_email": False}, token=AKADMIN)
    check((s, s2) == (200, 200) and on["ak2611-person"]["email_verified"] is False
          and on["ak2611-person"]["email"] == "ak2611-person@scratch.test",
          f"[{phase}] with the system setting default_user_change_email on, the person's claim turns false, the address "
          f"still sent (read through get_system_settings; {s}/{s2})")
    pw = st.ak_shell(PASSWORDS)
    check(pw["set_password"].startswith("NotImplementedError") and pw["akadmin_password_checks"] is True
          and all(pw[sa]["usable_password"] is False for sa in ("mainbus-tenant-settings", "mainbus-vpn-leavers")),
          f"[{phase}] user.set_password() raises (passwords live on password devices); akadmin's bootstrap password "
          f"still checks; the two service accounts have no usable password ({pw})")
    roles = st.ak_shell(roles_code(["authentik Read-only", "customer-admin", "mainbus-tenant-settings",
                                    "mainbus-vpn-leavers"]))
    check("authentik_rbac.access_admin_interface" in (roles["authentik Read-only"] or []),
          f"[{phase}] the role authentik Read-only now holds access_admin_interface ({roles['authentik Read-only']})")
    s1, s2, users = leavers(st)
    vpn = st.ak_shell(VPN_MEMBERS)
    check((s1, s2) == (200, 200) and "ak2611-person" in users and users == vpn["members"]
          and "akadmin" in vpn["others"] and not set(users) & set(vpn["others"]),
          f"[{phase}] the VPN leavers' two calls answer with its own token ({s1}, {s2}), and the group filter holds: "
          f"exactly the {len(users)} members of mainbus-vpn-users, none of the {len(vpn['others'])} other users "
          f"(akadmin among them)")
    tenant, four = metrics(st)
    check(tenant == [], f"[{phase}] no authentik_* metric carries a tenant label (of the four that lost it, exported "
                        f"now: {four})")
    check(jit(st) == "jit=off", f"[{phase}] authentik turned PostgreSQL's JIT off for its own role ({jit(st)!r})")
    s, d = st.call("PATCH", "/admin/settings/", {"base_url": ""}, token=AKADMIN)
    check(s == 400, f"[{phase}] an empty base URL is refused by the API ({s} {d})")
    return claims, roles


def upgrade(ref, pg, new_image):
    old_image = release_image(ref)
    print(f"== {old_image.split('@')[0]} with the blueprints of {ref}", flush=True)
    st = stack("upgrade", old_image, pg, ref)
    st.start(ref)
    st.wait_blueprints()
    st.wait_group("authentik Read-only")
    st.wait_group("authentik Agent-Users")
    check(version(st) == tag(old_image), f"[2026.8.7] authentik answers version {version(st)}")
    check(st.ak_shell(g.SETUP) == {"superuser": False, "roles": ["customer-admin"], "groups": ["customer-admins"]},
          "[2026.8.7] a customer admin holding only the role customer-admin")
    s, _ = st.call("POST", "/core/users/", {"username": "nogroup-made-user", "name": "made", "type": "internal"})
    row("2026.8.7", "the customer admin creates a user (kept as the user it made)", s, 201)
    print("     people:", st.ak_shell(PEOPLE))
    rc, out = support_job(st, old_image, ref)
    check(rc == 0 and "done: 2 change(s)" in out and "base_url: unchanged" in out,
          "[2026.8.7] the support Job of that ref sets the footer links and impersonation; the base URL was already "
          "seeded from AUTHENTIK_WEB__BASE_URL")
    before = settings(st)
    claims_before = st.ak_shell(CLAIMS)
    roles_before = st.ak_shell(roles_code(["authentik Read-only", "customer-admin"]))
    tenant_before, four_before = metrics(st)
    print(f"     settings: {before}\n     roles: {roles_before}\n     tenant label on: {tenant_before} "
          f"(the four exported: {four_before})")
    check(claims_before["ak2611-person"]["email_verified"] is True
          and claims_before["ak2611-may-change"]["email_verified"] is False,
          "[2026.8.7] the email claim with the 2026.8 mapping: verified for the person, not for the one allowed")
    check("authentik_rbac.access_admin_interface" not in (roles_before["authentik Read-only"] or [])
          and "auth.view_group" in roles_before["customer-admin"],
          "[2026.8.7] authentik Read-only cannot open the admin interface; customer-admin got Django's "
          "auth.view_group twin row")
    check(st.rights("check")[-1] == "RIGHTS done check ok", "[2026.8.7] the rights check passes")
    new_expr = email_expression(None)
    staged = st.ak_shell(mapping_code(new_expr))
    s, _ = st.call("PATCH", "/admin/settings/", {"default_user_change_email": True}, token=AKADMIN)
    staged_on = st.ak_shell(mapping_code(new_expr))
    s2, _ = st.call("PATCH", "/admin/settings/", {"default_user_change_email": False}, token=AKADMIN)
    check(staged.get("value") == {"email": "ak2611-person@scratch.test", "email_verified": True}
          and staged_on.get("value") == {"email": "ak2611-person@scratch.test", "email_verified": False}
          and (s, s2) == (200, 200) and staged["imports"] == NEW_IMPORTS,
          f"[2026.8.7] this checkout's email mapping is right on 2026.8.7 too: it falls back to the tenant's setting "
          f"(off: verified; on: not verified, the address still sent; {s}/{s2}), so it can be applied before the image "
          f"moves")

    print(f"== Upgrade: {new_image.split('@')[0]} with this checkout's blueprints, on that database", flush=True)
    for part in ("worker", "server"):
        sh("docker", "rm", "-f", f"{st.name}-{part}")
    st.ak = new_image
    st.blueprints, st.names = blueprint_files(None), blueprint_names(None)
    swapped = time.time()
    st.put_blueprints(None)
    st.start_server()
    check(st.wait_ready(), "[upgraded] the 2026.11 server migrates the 2026.8.7 database and becomes ready")
    old_map = st.ak_shell(mapping_code())
    check(old_map.get("cause") == "ModuleNotFoundError" and "authentik.tenants" in old_map.get("message", ""),
          f"[upgraded] before the worker applies the new blueprint, the 2026.8 email mapping fails on 2026.11: "
          f"{old_map.get('cause')}: {old_map.get('message')} (authentik then sends no email claim, and Vaultwarden "
          f"refuses every SSO sign-in without one)")
    early = st.ak_shell(mapping_code(new_expr))
    check(early.get("value") == {"email": "ak2611-person@scratch.test", "email_verified": True},
          f"[upgraded] this checkout's mapping, had it been in the database already, evaluates on 2026.11 before the "
          f"new worker has run: no window ({early.get('value') or early})")
    st.start_worker()
    st.wait_blueprints(after=swapped, changed=("MainBus - Vaultwarden",))
    status = st.ak_shell(g.BP_STATUS)
    check(len(status) == 15 and all(v["status"] == "successful" for v in status.values()),
          f"[upgraded] every one of the {len(status)} MainBus blueprints applies on 2026.11")
    new_map = st.ak_shell(mapping_code())
    check(new_map.get("value", {}).get("email_verified") is True
          and new_map.get("imports") == NEW_IMPORTS,
          f"[upgraded] the new email mapping evaluates ({new_map})")
    after = settings(st)
    check(after == before, f"[upgraded] the system settings came over from the tenant unchanged ({after})")
    rc, out = support_job(st, new_image, None)
    check(rc == 0 and "done: 0 change(s)" in out and all(f"{k}: unchanged" in out
                                                          for k in ("footer_links", "impersonation", "base_url")),
          "[upgraded] the support Job of this checkout, in the 2026.11 image, finds nothing to change")
    s, _ = st.call("PATCH", "/admin/settings/", {"impersonation": True}, token=AKADMIN)
    rc, out = support_job(st, new_image, None)
    check(s == 200 and rc == 0 and "impersonation: true -> false" in out and "done: 1 change(s)" in out,
          "[upgraded] impersonation switched on by an administrator: the Job sets it back, alone")
    claims_after, roles_after = common_after(st, "upgraded", new_image)
    for name in ("ak2611-person", "ak2611-may-change", "ak2611-external"):
        check(claims_after[name]["sub"] == claims_before[name]["sub"]
              and claims_after[name]["email_verified"] == claims_before[name]["email_verified"],
              f"[upgraded] {name}: the sub Vaultwarden links its account to is unchanged "
              f"({claims_before[name]['sub'][:12]}...), and so is the claim ({claims_after[name]['email_verified']})")
    pw = st.ak_shell(PASSWORDS)
    check(pw["person_password_checks"] is True,
          "[upgraded] a password set on 2026.8.7 still checks after its move to a password device")
    check("auth.view_group" in roles_after["customer-admin"],
          f"[upgraded] customer-admin keeps the auth.view_group row 2026.8 gave it ({roles_after['customer-admin']})")
    out = st.rights("check")
    check(out[-1] == "RIGHTS done check ok" and not [ln for ln in out if ln.startswith(("RIGHTS WARN",
                                                                                         "RIGHTS FAIL"))],
          f"[upgraded] the rights check passes, the leftover auth.view_group tolerated ({out[-1]})")
    g.smoke_block(st, "upgraded", want_fail=False)
    print("== The customer admin matrix of authentik_groups_live.py, on the upgraded database", flush=True)
    g.refused_matrix(st, "upgraded")
    ro = st.ak_shell(READONLY_MEMBER)
    check(ro == {"groups": ["authentik Read-only"], "admin_interface": True, "view_event": True},
          f"[upgraded] a user a customer admin put in authentik Read-only now opens the admin interface and reads "
          f"the events ({ro}); the check and the alert above name it")
    print("     operator repair:", st.ak_shell(g.OPERATOR_REPAIR))
    out = st.rights("check")
    check(out[-1] == "RIGHTS done check ok", f"[upgraded] the check passes once the operator has repaired ({out[-1]})")


def fresh(ref, pg, image):
    print(f"== Fresh database, {image.split('@')[0]}, this checkout's blueprints", flush=True)
    st = stack("fresh", image, pg, None)
    st.start(None)
    st.wait_blueprints()
    st.wait_group("authentik Read-only")
    st.wait_group("authentik Agent-Users")
    status = st.ak_shell(g.BP_STATUS)
    check(len(status) == 15 and all(v["status"] == "successful" for v in status.values()),
          f"[fresh] every one of the {len(status)} MainBus blueprints applies")
    print("     people:", st.ak_shell(PEOPLE))
    check(settings(st)["base_url"] == BASE_URL, "[fresh] the base URL is seeded from AUTHENTIK_WEB__BASE_URL")
    rc, out = support_job(st, image, None)
    check(rc == 0 and "done: 2 change(s)" in out and "base_url: unchanged" in out
          and "impersonation: true -> false" in out,
          "[fresh] the support Job sets the footer links and impersonation off; the base URL is already right")
    rc, out = support_job(st, image, None)
    check(rc == 0 and "done: 0 change(s)" in out, "[fresh] its second run changes nothing")
    check(settings(st)["footer_links"] == LINKS, "[fresh] the footer links read back as the Job set them")
    _claims, roles = common_after(st, "fresh", image)
    check("auth.view_group" not in roles["customer-admin"]
          and sorted(roles["customer-admin"]) == ["authentik_core.add_user", "authentik_core.view_group",
                                                   "authentik_core.view_user", "authentik_rbac.access_admin_interface"],
          f"[fresh] customer-admin holds exactly the four permissions its blueprint names, no Django twin "
          f"({roles['customer-admin']})")
    check(roles["mainbus-tenant-settings"] == ["authentik_rbac.edit_system_settings",
                                              "authentik_rbac.view_system_settings"]
          and roles["mainbus-vpn-leavers"] == ["authentik_core.view_group", "authentik_core.view_user"],
          f"[fresh] the service accounts' roles hold exactly their lists ({roles['mainbus-tenant-settings']}, "
          f"{roles['mainbus-vpn-leavers']})")
    out = st.rights("check")
    check(out[-1] == "RIGHTS done check ok" and not [ln for ln in out if ln.startswith(("RIGHTS WARN",
                                                                                         "RIGHTS FAIL"))],
          f"[fresh] the rights check passes, no WARN for the missing twin row ({out[-1]})")


def nobase(pg, image):
    print("== Fresh database, the pinned image, no AUTHENTIK_WEB__BASE_URL", flush=True)
    st = stack("nobase", image, pg, None, base_url=False)
    st.put_blueprints(None)
    st.start_db()
    st.start_server()
    # Two minutes for the migrations and the bootstrap, then the state it stays in: the web workers refuse to boot
    # (authentik/core/setup/signals.py, post_startup_require_base_url), so readiness answers 503 from then on.
    time.sleep(120)
    states = []
    for _ in range(6):
        states.append(st.wait_ready(tries=1))
        time.sleep(5)
    p = sh("docker", "logs", f"{st.name}-server", check_rc=False)
    said = [ln for ln in (p.stdout + p.stderr).splitlines() if ln.startswith("No base URL is configured")]
    for ln in said[:1]:
        print("     server: " + ln.strip()[:200])
    check(not any(states) and said != [],
          f"[nobase] without AUTHENTIK_WEB__BASE_URL the automated install does not become ready (readiness over 30 s "
          f"after two minutes: {['ready' if s else 'not ready' for s in states]}), and says why")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--from-ref", default=DEFAULT_REF, help="git ref of the 2026.8.7 release, blueprints and Job")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--only", default="upgrade,fresh,nobase")
    args = ap.parse_args()
    only = set(args.only.split(","))
    new_image, pg = g.releases()
    g.TWINS = g.image_version(new_image) < (2026, 11)
    hits = "\n".join(ln for ln in sh("git", "-C", str(ROOT), "grep", "-n", r"\.set_password(", "--", "platform", "scripts",
                                      "rust", "ansible", check_rc=False).stdout.splitlines()
                     if not ln.split(":", 1)[0].endswith(".md"))
    check(hits == "", f"nothing MainBus runs inside authentik calls user.set_password(), which 2026.11 refuses ({hits!r})")
    try:
        if "upgrade" in only:
            upgrade(args.from_ref, pg, new_image)
        if "fresh" in only:
            fresh(args.from_ref, pg, new_image)
        if "nobase" in only:
            nobase(pg, new_image)
    finally:
        if not args.keep:
            for st in STACKS:
                st.stop()
    print(f"\n{len([r for r in g.rows if r[4]])}/{len(g.rows)} matrix rows as wanted; {len(g.failures)} checks failed")
    sys.exit(1 if g.failures else 0)


if __name__ == "__main__":
    main()
