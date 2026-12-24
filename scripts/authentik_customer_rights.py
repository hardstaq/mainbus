"""What the role customer-admin can do to groups in a running authentik, and the
one-time removal of what an installation from an older version still holds
(platform/authentik/README.md, "The customer's
administrators" and "Customer admins create no groups").

This file is not run by Python on the workstation: it is the code `ak shell`
reads on its standard input inside authentik's own pod, with the mode on a first
line of its own. The operator runs it by hand, through kubectl exec; mainbus
smoke runs the check mode:

    mode=show;   { echo "MODE = '$mode'"; cat scripts/authentik_customer_rights.py; } \\
      | kubectl -n mainbus-authentik exec -i deploy/authentik-worker -- ak shell 2>&1 | grep '^RIGHTS '

Modes:

  check   (default) reads the live role and the live groups and prints one line
          per finding: "RIGHTS ok ...", "RIGHTS WARN ..." or "RIGHTS FAIL ...".
          FAIL: the role holds a global permission that is not in the list the
          blueprint declares (add_group above all: authentik_core.add_group is
          the one the API checks for POST /api/v3/core/groups/, auth.add_group
          is Django's twin row); holds change_group, delete_group or any other
          right on a group that is not a member right, or a right on an object
          that is not a user or a group; has initial permissions that are not
          the three user ones; or a group that is not declared in Git has
          mainbus-vpn-users, mainbus-admins, mainbus-viewers, customer-admins or
          a superuser group among its ancestors (its members count as members
          of those, and the group page of the ancestor does not show them);
          or a person who is not the operator holds a role other than
          customer-admin (authentik Read-only reads every event, the mail
          bodies with their recovery links among them, and since authentik
          2026.11 it also opens the admin interface to read them in;
          authentik Agent-Users),
          is a member, direct or through a parent, of mainbus-admins,
          mainbus-viewers or any other mainbus-* group but mainbus-vpn-users, or is
          superuser: a customer admin cannot be stopped from putting a user it
          made in such a group (the user side of the group parents hole), so the operator has to
          see it; or a user whose name is one of the operators' while the role
          customer-admin holds an object permission on it (the initial
          permissions mark a user a customer admin created, so that user is an
          impostor: once appointed customer admin it renames itself to an
          operator's name that has no account yet, and is then judged as the
          operator by the groups claim and the alert; every name in
          operator.usernames must exist in authentik before the first customer
          admin is appointed, https://docs.hardstaq.com/mainbus/environments.html). The operators are read from
          the live invariant alert's policy, the list the groups claim and the
          alert use. Reads only.
  show    the listing the operator reads before repairing: every group that is
          not declared in Git, with its parents, its privileged ancestors, its
          members, the roles it holds, and which roles hold which object
          permission on it. Reads only.
  revoke  removes what check reports as a permission the role must not hold:
          every global permission outside the list, and change_group,
          delete_group or any other right outside the member rights on a
          group. Idempotent; prints each removal; then runs check. It touches
          no group, no member, no parent and no user: repairing an old group
          (its parents, its members, deleting it) is the operator's decision,
          made in the admin interface with the listing of show.

Only the standard library and authentik's own models (Django shell). Python 3.
"""

import re

from authentik.core.models import Group, User
from authentik.policies.expression.models import ExpressionPolicy
from authentik.rbac.models import InitialPermissions, Role
from guardian.models import RoleModelPermission, RoleObjectPermission

MODE = globals().get("MODE", "check")
ROLE = "customer-admin"
# The role's global permissions, exactly as blueprints/customer-admins.yaml declares
# them. add_group is not among them: a customer admin creates
# no group.
GLOBAL_OK = {
    "authentik_rbac.access_admin_interface",
    "authentik_core.add_user",
    "authentik_core.view_user",
    "authentik_core.view_group",
}
# Held without being declared, and harmless: authentik up to 2026.8 assigned a role
# entry's permission by codename in every app (RoleSerializer), so the role also got
# Django's auth.view_group, which no check in authentik asks for. 2026.11 assigns only
# the app_label.codename named (rbac/api/rbac.py, PermissionField), so a new
# installation lacks it and an upgraded one keeps it. Not a FAIL, not a WARN when
# missing, and revoke leaves it.
GLOBAL_TOLERATED = {"auth.view_group"}
INITIAL_OK = {"change_user", "delete_user", "reset_user_password"}
# On objects: the management of the users it made (initial permissions) and the
# member rights on groups (customer-groups.yaml, and groups made by
# an older version, which got them as initial permissions).
USER_OBJECT_OK = {"change_user", "delete_user", "reset_user_password"}
GROUP_OBJECT_OK = {"add_user_to_group", "remove_user_from_group"}
# Groups declared in Git (groups.yaml, customer-admins.yaml, customer-groups.yaml)
# and authentik's own (the administrators' group and the two its default
# blueprints create with a role each).
DECLARED = {
    "mainbus-admins",
    "mainbus-viewers",
    "mainbus-vpn-users",
    "customer-admins",
    "customer-developers",
    "customer-viewers",
    "authentik Admins",
    "authentik Agent-Users",
    "authentik Read-only",
}
# A member of a group that has one of these among its ancestors counts as a
# member of it: the VPN portal and the password manager (mainbus-vpn-users,
# mainbus-admins, customer-admins, through ak_is_group_member), authentik's own
# policies, or the role customer-admin itself (customer-admins).
# authentik Read-only and authentik Agent-Users each hold a role (every view permission; the agents'
# self service), so a group with one of them as its parent gives its members that role.
PRIVILEGED = {"mainbus-vpn-users", "mainbus-admins", "mainbus-viewers", "customer-admins", "customer-developers",
              "customer-viewers", "authentik Admins", "authentik Read-only", "authentik Agent-Users"}
# For a person who is not the operator: the roles and groups it must not hold. A role other than
# customer-admin (managed roles are authentik's own per-user object permissions, the outpost's), and a group
# of the operator layer, direct or inherited; customer-admins is the customer's own and is not listed.
CUSTOMER_ROLE = "customer-admin"
MANAGED_ROLE_PREFIX = "ak-managed-role--"
OPERATOR_GROUPS = {"mainbus-admins", "mainbus-viewers", "authentik Admins", "authentik Read-only", "authentik Agent-Users"}
CUSTOMER_FACING = {"mainbus-vpn-users"}
# MainBus's own service accounts (blueprints/vpn-leavers.yaml, blueprints/tenant-settings.yaml): each holds, directly,
# the role named after it, which is no person's. That role, and only for that user of type service_account, is not a
# finding; any other role or group of the operator layer on them still is. tests/render/validate.py pins the list.
SERVICE_ACCOUNTS = {"mainbus-vpn-leavers", "mainbus-tenant-settings"}
POLICY = "mainbus-authentik-invariant-changed"

failed = []


def say(level, text):
    print(f"RIGHTS {level} {text}")
    if level == "FAIL":
        failed.append(text)


def names(groups):
    return sorted(g.name for g in groups)


def risky_ancestors(g):
    """Names of the ancestors of an undeclared group whose members count as members of what the ancestor is or
    holds: a privileged group of the list, a superuser group, or any group that holds a role."""
    anc = Group.objects.filter(pk=g.pk).with_ancestors().exclude(pk=g.pk)
    return sorted(a.name for a in anc if a.name in PRIVILEGED or a.is_superuser or a.roles.exists())


def operator_names():
    """The operator's user names, as the live invariant alert's policy has them (the list of claims.yaml):
    None when the policy cannot be read."""
    pol = ExpressionPolicy.objects.filter(name=POLICY).first()
    m = re.search(r'operators = \{u for u in "([^"]*)"\.split\(","\) if u\} \| \{"akadmin"\}',
                  pol.expression if pol else "")
    return None if m is None else {u for u in m.group(1).split(",") if u} | {"akadmin"}


def customer_side_problems(operators):
    """(username, why) for each person who is not the operator and holds a role other than customer-admin, a group of
    the operator layer, or superuser, directly or through a parent."""
    out = []
    for u in User.objects.exclude(username__in=operators).order_by("username"):
        why = []
        own = {u.username} if u.username in SERVICE_ACCOUNTS and u.type == "service_account" else set()
        roles = sorted(r.name for r in u.all_roles()
                       if r.name != CUSTOMER_ROLE and r.name not in own and not r.name.startswith(MANAGED_ROLE_PREFIX))
        if roles:
            why.append(f"holds the role {', '.join(roles)}")
        groups = sorted(
            g.name for g in u.all_groups()
            if g.name in OPERATOR_GROUPS or (g.name.startswith("mainbus-") and g.name not in CUSTOMER_FACING)
        )
        if groups:
            why.append(f"counts as a member of {', '.join(groups)}")
        if u.is_superuser:
            why.append("is superuser")
        if why:
            out.append((u.username, " and ".join(why)))
    return out


def impostors(role, operators):
    """Names of the users who carry an operator's name while `role` holds an object permission on them: only the
    initial permissions give a role a right on a single user, so the role's holder created that user (or the operator
    gave the right by hand). It is not the operator's own account: a customer admin that is appointed and renames
    itself to an operator name that has no account yet is judged as an operator by the groups claim and by the
    alert, and skipped by customer_side_problems."""
    held = {
        str(pk) for pk in RoleObjectPermission.objects.filter(role=role, content_type__model="user")
        .values_list("object_pk", flat=True)
    }
    return sorted(u.username for u in User.objects.filter(username__in=operators) if str(u.pk) in held)


def role_rows(role):
    glob = sorted(
        f"{p.content_type.app_label}.{p.permission.codename}"
        for p in RoleModelPermission.objects.filter(role=role).select_related("content_type", "permission")
    )
    objects = [
        (p.permission.codename, p.content_type.model, p.object_pk)
        for p in RoleObjectPermission.objects.filter(role=role).select_related("content_type", "permission")
    ]
    return glob, objects


def orphans(role):
    """Rights on a group that no longer exists (authentik leaves the row when a group is deleted): harmless,
    nothing can have that primary key again; revoke tidies them."""
    _glob, objects = role_rows(role)
    pks = {str(pk) for c, model, pk in objects if model == "group"}
    live = {str(p) for p in Group.objects.filter(pk__in=pks).values_list("pk", flat=True)}
    return pks - live


def leftovers(role):
    """(global permissions, {group name: (pk, codenames)}, other-model rights) the role must not hold."""
    glob, objects = role_rows(role)
    gone = orphans(role)
    extra_global = [p for p in glob if p not in GLOBAL_OK | GLOBAL_TOLERATED]
    extra_group = {}
    for c, model, pk in objects:
        if model == "group" and c not in GROUP_OBJECT_OK and str(pk) not in gone:
            name = Group.objects.get(pk=pk).name
            extra_group.setdefault(name, (pk, []))[1].append(c)
    extra_other = sorted(
        (c, model, pk) for c, model, pk in objects if model not in ("group", "user") or (model == "user" and c not in USER_OBJECT_OK)
    )
    return extra_global, extra_group, extra_other


def check(role):
    glob, _objects = role_rows(role)
    extra_global, extra_group, extra_other = leftovers(role)
    for p in extra_global:
        why = (
            ", the permission POST /api/v3/core/groups/ asks for: the role creates groups (a group with mainbus-vpn-users, "
            "mainbus-admins or customer-admins as its parent hides its members in them)"
            if p == "authentik_core.add_group"
            else ", Django's twin of add_group (not the one the API asks for, but not in the list either)"
            if p == "auth.add_group"
            else ""
        )
        say("FAIL", f"role {ROLE} holds the global permission {p}, which is not in blueprints/customer-admins.yaml{why}")
    for p in sorted(GLOBAL_OK - set(glob)):
        say("WARN", f"role {ROLE} does not hold {p} that blueprints/customer-admins.yaml declares (the blueprint has not applied yet?)")
    for name, (pk, codes) in sorted(extra_group.items()):
        say(
            "FAIL",
            f"role {ROLE} holds {', '.join(sorted(codes))} on the group {name} ({pk}): with change_group it can set the "
            "group's parents (the group parents hole); only the member rights are allowed on a group",
        )
    for c, model, pk in extra_other:
        say("FAIL", f"role {ROLE} holds {c} on {model} {pk}, not a right it may hold")
    initial = InitialPermissions.objects.filter(role=role)
    bad_initial = sorted({p.codename for ip in initial for p in ip.permissions.all()} - INITIAL_OK)
    if bad_initial:
        say(
            "FAIL",
            f"the initial permissions of {ROLE} hold {', '.join(bad_initial)}: every group or object a customer admin "
            "creates gets them (blueprints/customer-admins.yaml gives the three user ones only)",
        )
    hidden = []
    for g in Group.objects.exclude(name__in=DECLARED).order_by("name"):
        priv = risky_ancestors(g)
        if priv:
            hidden.append(g.name)
            say(
                "FAIL",
                f"the group {g.name}, not declared in Git, has {', '.join(priv)} among its ancestors: its "
                f"{g.users.count()} member(s) count as members of them (run mode show, then repair it in the admin interface)",
            )
    operators = operator_names()
    people = []
    if operators is None:
        say("FAIL", f"the operator's user names cannot be read from the policy {POLICY} (blueprints/authentik-alerts.yaml "
                    "has not applied, or its list changed shape): the customer's people cannot be told from the operator")
    else:
        people = customer_side_problems(operators)
        for name, why in people:
            say("FAIL", f"the user {name}, who is not the operator, {why}: a customer admin puts a user it made in such a "
                        "group through the user endpoint, which no permission stops (the right to create users); the operator "
                        "removes it from the group or deletes the user, in the admin interface")
    fakes = [] if operators is None else impostors(role, operators)
    for name in fakes:
        say("FAIL", f"the user {name} carries the name of an operator and the role {ROLE} holds rights on it, so a customer "
                    "admin made it: the groups claim and the alert take it for the operator, so whatever groups it is put in "
                    "reach the tools; the operator deletes the user, makes the real account of that name (every name in "
                    "operator.usernames exists in authentik before the first customer admin is appointed), and runs the "
                    "check again")
    if not (extra_global or extra_group or extra_other or bad_initial or hidden or people or fakes or operators is None):
        say("ok", f"role {ROLE} holds only the declared global permissions, no group right but the member rights, "
                  "the three user initial permissions, no group hides its members in a privileged one, no one but "
                  "the operator holds another role or a group of the operator layer, and no operator's name is "
                  "carried by a user a customer admin made")


def show(role):
    glob, objects = role_rows(role)
    print(f"RIGHTS role {ROLE}: global {', '.join(glob) or 'none'}")
    by_group = {}
    for c, model, pk in objects:
        if model == "group":
            by_group.setdefault(str(pk), []).append(c)
    holders = {}
    for p in RoleObjectPermission.objects.filter(content_type__model="group").select_related("role", "permission"):
        holders.setdefault(str(p.object_pk), {}).setdefault(p.role.name, set()).add(p.permission.codename)
    others = Group.objects.exclude(name__in=DECLARED).order_by("name")
    print(f"RIGHTS groups not declared in Git: {others.count()}")
    for g in others:
        priv = risky_ancestors(g)
        members = sorted(u.username for u in g.users.all())
        shown = ", ".join(members[:12]) + (f" and {len(members) - 12} more" if len(members) > 12 else "")
        held = "; ".join(f"{r}: {', '.join(sorted(c))}" for r, c in sorted(holders.get(str(g.pk), {}).items())) or "none"
        print(
            f"RIGHTS group {g.name} ({g.pk}): parents [{', '.join(names(g.parents.all()))}]; "
            f"privileged ancestors [{', '.join(priv)}]{' <-- REPAIR' if priv else ''}; superuser {g.is_superuser}; "
            f"members {len(members)} [{shown}]; roles [{', '.join(sorted(r.name for r in g.roles.all()))}]; "
            f"object permissions held by roles: {held}"
        )
    declared = Group.objects.filter(name__in=DECLARED).order_by("name")
    for g in declared:
        parents = names(g.parents.all())
        if parents:
            print(f"RIGHTS declared group {g.name} has parents [{', '.join(parents)}] (Git declares none)")


def revoke(role):
    extra_global, extra_group, extra_other = leftovers(role)
    for p in extra_global:
        role.remove_perms(p)
        print(f"RIGHTS removed global {p} from {ROLE}")
    for name, (pk, codes) in sorted(extra_group.items()):
        obj = Group.objects.get(pk=pk)
        for c in sorted(codes):
            role.remove_perms(f"authentik_core.{c}", obj)
            print(f"RIGHTS removed {c} on group {name} from {ROLE}")
    gone = orphans(role)
    if gone:
        n, _ = RoleObjectPermission.objects.filter(role=role, content_type__model="group", object_pk__in=gone).delete()
        print(f"RIGHTS removed {n} rights of {ROLE} on {len(gone)} group(s) that no longer exist")
    for c, model, pk in extra_other:
        print(f"RIGHTS left {c} on {model} {pk}: not a group right, decide by hand")
    if not (extra_global or extra_group or gone):
        print("RIGHTS nothing to remove")


role_obj = Role.objects.filter(name=ROLE).first()
if role_obj is None:
    say("FAIL", f"the role {ROLE} does not exist (blueprints/customer-admins.yaml has not applied)")
elif MODE == "show":
    show(role_obj)
elif MODE == "revoke":
    revoke(role_obj)
    check(role_obj)
else:
    check(role_obj)
print(f"RIGHTS done {MODE}" + ("" if MODE == "show" else (" FAIL" if failed else " ok")))
