#!/bin/bash
# Creates and converges the customer repository (ADR-0024, "Customer
# namespaces: self service through Git") through Forgejo's API: the
# organisation mainbus-operator, visible only to its members (the operator),
# its repository customer-objects, the read-only account mainbus-flux that
# Flux reads it with, the repository's README files, and the registry
# account mainbus-images with its team (MainBus's own image, ADR-0029), and
# the MainBus UI's account mainbus-ui, which writes the repository, and the
# CI runner spawner's account mainbus-ci (platform/ci-runners), which belongs to no
# organisation until a customer adds it to one. Where the
# installation's stage is lab (ADR-0027), it also seeds the example customer
# namespace c-example. Run by the Job forgejo-customer-objects (job.yaml), as
# the local administrator.
#
# Idempotent: it creates what is missing and updates what differs, and a
# second run changes nothing. Customer content is never touched: the README
# files are the only files it updates, and the example is created only when
# missing. The one other thing it writes into customer content is
# team-access.yaml, in a namespace directory that has none ("Team access for
# the namespaces that predate it", below), and never again once it exists.
# It never deletes anything. The four accounts it creates are
# Forgejo machine accounts: mainbus-flux reads this repository alone,
# mainbus-images writes the organisation's packages alone, mainbus-ui writes
# this repository alone, mainbus-ci is given nothing here. It never creates
# an authentik user.
#
# No jq or python in Forgejo's image: responses are read with grep and sed,
# as in ../support/bootstrap.sh (Forgejo's JSON is compact, in the field order
# of its structs). Flux substitutes this file: variables are written as $var,
# never with braces.
set -euo pipefail

API=$FORGEJO_URL/api/v1
TMP=/tmp/bootstrap
mkdir -p "$TMP"
body=$TMP/body
auth=$TMP/auth
changes=0

log() { printf '%s\n' "$*"; }
fail() { log "ERROR: $*"; exit 1; }

# Basic authentication headers in files that curl reads (-H @file): no
# password appears in an argument, a printed variable or the log.
basic_header() { printf 'Authorization: Basic %s\n' "$(printf '%s:%s' "$1" "$(cat "$2")" | base64 | tr -d '\n')"; }
user=$(cat "$ADMIN_DIR/username")
basic_header "$user" "$ADMIN_DIR/password" > "$auth"
bot=$(cat "$BOT_DIR/username")
images=$(cat "$IMAGES_DIR/username")
ui=$(cat "$UI_DIR/username")
ci=$(cat "$CI_DIR/username")

# api METHOD PATH [curl arguments]: the response body goes to $body, the
# HTTP status to stdout.
api() {
  local method=$1 path=$2
  shift 2
  curl -sS --max-time 30 -o "$body" -w '%{http_code}' -X "$method" -H @"$auth" \
    -H 'Content-Type: application/json' "$@" "$API$path"
}

expect() {
  local code=$1
  shift
  for want in "$@"; do [ "$code" = "$want" ] && return 0; done
  fail "HTTP $code, expected $*: $(head -c 500 "$body")"
}

has() { grep -qF -- "$1" "$body"; }

changed() { changes=$((changes + 1)); log "$*"; }

# --- Wait for Forgejo -----------------------------------------------------
delay=2
deadline=$(($(date +%s) + 600))
until [ "$(curl -s --max-time 5 -o /dev/null -w '%{http_code}' "$API/version")" = 200 ]; do
  [ "$(date +%s)" -lt "$deadline" ] || fail "Forgejo did not answer at $API/version"
  log "waiting for Forgejo at $API ($delay s)"
  sleep "$delay"
  delay=$((delay * 2 > 30 ? 30 : delay * 2))
done
code=$(api GET /user)
expect "$code" 200
has "\"login\":\"$user\"" || fail "signed in as someone else than $user"
has '"is_admin":true' || fail "$user is not a site administrator"

# --- Organisation ---------------------------------------------------------
# private: visible to its members only (Forgejo 15, models/structs
# visible_type.go). Its members are the team Owners, which authentik's
# mainbus-admins join at sign-in (GROUP_TEAM_MAP of the login-source sidecar
# in ../helmrelease.yaml); site administrators see it anyway.
org_json=$(printf '{"full_name":"%s","description":"%s","visibility":"private"}' "$ORG_FULL_NAME" "$ORG_DESCRIPTION")
code=$(api GET "/orgs/$ORG")
if [ "$code" = 404 ]; then
  printf '{"username":"%s",%s' "$ORG" "$(printf '%s' "$org_json" | cut -c2-)" > "$TMP/req"
  expect "$(api POST /orgs --data-binary @"$TMP/req")" 201
  changed "organisation $ORG: created"
else
  expect "$code" 200
  if has "\"full_name\":\"$ORG_FULL_NAME\"" && has "\"description\":\"$ORG_DESCRIPTION\"" \
    && has '"visibility":"private"'; then
    log "organisation $ORG: unchanged"
  else
    expect "$(api PATCH "/orgs/$ORG" --data-binary "$org_json")" 200
    changed "organisation $ORG: updated"
  fi
fi

# --- Repository -----------------------------------------------------------
# Private, code only: the MainBus UI commits to master, Flux reads master.
code=$(api GET "/repos/$ORG/$REPO")
if [ "$code" = 404 ]; then
  printf '{"name":"%s","description":"%s","private":true,"auto_init":true,"default_branch":"master","object_format_name":"sha1"}' \
    "$REPO" "$REPO_DESCRIPTION" > "$TMP/req"
  expect "$(api POST "/orgs/$ORG/repos" --data-binary @"$TMP/req")" 201
  changed "repository $ORG/$REPO: created"
  expect "$(api GET "/repos/$ORG/$REPO")" 200
else
  expect "$code" 200
fi
units='"private":true "has_issues":false "has_wiki":false "has_pull_requests":false "has_projects":false'
units="$units \"has_releases\":false \"has_packages\":false \"has_actions\":false"
drift=0
for fragment in $units "\"description\":\"$REPO_DESCRIPTION\""; do
  has "$fragment" || drift=1
done
if [ "$drift" = 0 ]; then
  log "repository $ORG/$REPO: settings unchanged"
else
  printf '{%s,"description":"%s"}' "$(printf '%s' "$units" | tr ' ' ',')" "$REPO_DESCRIPTION" > "$TMP/req"
  expect "$(api PATCH "/repos/$ORG/$REPO" --data-binary @"$TMP/req")" 200
  changed "repository $ORG/$REPO: settings updated"
fi

# --- Branch -----------------------------------------------------------------
# The branch is master; a repository created before has
# main. Renamed by the API in steps any Forgejo has (no rename call needed):
# master created at main's commit, made the default, then main deleted, but
# only while both name the same commit. A main that moved on after the copy
# (a write to main during the rollout) is kept and said, never deleted: its
# commits are merged into master by hand, then main is deleted (../README.md,
# "Branch master"). Nothing changes on a repository with master alone. No
# braces in the variables: Flux substitutes this file (postBuild).
branch_sha() {
  local c
  c=$(api GET "/repos/$ORG/$REPO/branches/$1")
  [ "$c" = 404 ] && return 0
  expect "$c" 200
  grep -oE '"id":"[0-9a-f]{40}"' "$body" | head -n1 | cut -d'"' -f4
}
old_sha=$(branch_sha main)
new_sha=$(branch_sha master)
if [ -z "$new_sha" ]; then
  [ -n "$old_sha" ] || fail "$ORG/$REPO has neither master nor main"
  expect "$(api POST "/repos/$ORG/$REPO/branches" \
    --data-binary '{"new_branch_name":"master","old_branch_name":"main"}')" 201
  new_sha=$(branch_sha master)
  changed "branch master: created at main's commit $(printf '%.12s' "$old_sha")"
fi
expect "$(api GET "/repos/$ORG/$REPO")" 200
if has '"default_branch":"master"'; then
  log "repository $ORG/$REPO: default branch master, unchanged"
else
  expect "$(api PATCH "/repos/$ORG/$REPO" --data-binary '{"default_branch":"master"}')" 200
  changed "repository $ORG/$REPO: default branch master"
fi
if [ -z "$old_sha" ]; then
  log "branch main: none"
elif [ "$old_sha" = "$new_sha" ]; then
  expect "$(api DELETE "/repos/$ORG/$REPO/branches/main")" 204
  changed "branch main: deleted, master has its commit"
else
  log "WARNING: branch main at $(printf '%.12s' "$old_sha") differs from master at" \
    "$(printf '%.12s' "$new_sha"): main kept;" \
    "merge what it has into master by hand, then delete it"
fi

# --- Machine accounts ------------------------------------------------------
# account LOGIN DIR FULL_NAME: a local account (source 0), restricted (it
# sees only what it is given), private, never an administrator, with the
# password in DIR/password. The password is letters and digits (generated),
# so it needs no escaping in JSON; it is written to a request file, never
# printed. Signing in as the account answers whether the password still
# matches.
account() {
  local login=$1 dir=$2 full_name=$3 drift=0 pw_ok=0 fragment
  code=$(api GET "/users/$login")
  if [ "$code" = 404 ]; then
    printf '{"username":"%s","login_name":"%s","source_id":0,"email":"%s@%s","full_name":"%s","password":"%s","must_change_password":false,"send_notify":false,"restricted":true,"visibility":"private"}' \
      "$login" "$login" "$login" "$DOMAIN" "$full_name" "$(cat "$dir/password")" > "$TMP/req"
    expect "$(api POST /admin/users --data-binary @"$TMP/req")" 201
    rm -f "$TMP/req"
    changed "account $login: created"
    expect "$(api GET "/users/$login")" 200
  else
    expect "$code" 200
  fi
  for fragment in '"is_admin":false' '"restricted":true' '"prohibit_login":false' '"active":true' \
    '"visibility":"private"'; do
    has "$fragment" || drift=1
  done
  basic_header "$login" "$dir/password" > "$TMP/account-auth"
  [ "$(curl -sS --max-time 30 -o /dev/null -w '%{http_code}' -H @"$TMP/account-auth" "$API/user")" = 200 ] && pw_ok=1
  rm -f "$TMP/account-auth"
  if [ "$drift" = 0 ] && [ "$pw_ok" = 1 ]; then
    log "account $login: unchanged"
  else
    printf '{"login_name":"%s","source_id":0,"password":"%s","must_change_password":false,"admin":false,"restricted":true,"prohibit_login":false,"active":true,"visibility":"private"}' \
      "$login" "$(cat "$dir/password")" > "$TMP/req"
    expect "$(api PATCH "/admin/users/$login" --data-binary @"$TMP/req")" 200
    rm -f "$TMP/req"
    changed "account $login: updated"
  fi
}

# --- The account Flux reads with ------------------------------------------
account "$bot" "$BOT_DIR" "MainBus Flux (read-only)"
code=$(api GET "/repos/$ORG/$REPO/collaborators/$bot/permission")
if [ "$code" = 200 ] && has '"permission":"read"'; then
  log "account $bot: reads $ORG/$REPO, unchanged"
else
  expect "$(api PUT "/repos/$ORG/$REPO/collaborators/$bot" --data-binary '{"permission":"read"}')" 204
  changed "account $bot: reads $ORG/$REPO"
fi

# --- The account the MainBus UI writes with ---------------------------------
# The UI commits customer namespaces to master (platform/mainbus-ui README.md,
# "Namespaces"), with the person who asked as the commit's author. A
# collaborator with write, on this repository alone: restricted, it sees
# nothing else, and write is no admin (no settings, no collaborators).
account "$ui" "$UI_DIR" "MainBus UI (customer namespaces)"
code=$(api GET "/repos/$ORG/$REPO/collaborators/$ui/permission")
if [ "$code" = 200 ] && has '"permission":"write"'; then
  log "account $ui: writes $ORG/$REPO, unchanged"
else
  expect "$(api PUT "/repos/$ORG/$REPO/collaborators/$ui" --data-binary '{"permission":"write"}')" 204
  changed "account $ui: writes $ORG/$REPO"
fi

# --- The registry account -------------------------------------------------
# MainBus's own image lives in this organisation's container registry
# (ADR-0029): mainbus-operator/mainbus, private like the organisation. The
# account mainbus-images pushes it (`make up`) and the nodes pull it, as the
# only member of the team $IMAGES_TEAM, whose one unit is packages, write.
# No repository: the team includes none, and a restricted account sees
# nothing else. Forgejo 15.0.10 gives an organisation member the best access
# of its teams on the packages unit (services/packages/perm.go,
# DeterminePackageAccessMode).
account "$images" "$IMAGES_DIR" "MainBus images (registry)"
team_json=$(printf '{"name":"%s","description":"%s","permission":"write","includes_all_repositories":false,"can_create_org_repo":false,"units_map":{"repo.packages":"write"}}' \
  "$IMAGES_TEAM" "$IMAGES_TEAM_DESCRIPTION")
expect "$(api GET "/orgs/$ORG/teams/search?q=$IMAGES_TEAM")" 200
# No match (the first run, before the team exists) is not an error: under
# pipefail a grep that finds nothing would end the script silently.
team_id=$({ grep -oE "\"id\":[0-9]+,\"name\":\"$IMAGES_TEAM\"" "$body" || true; } | head -n1 | sed -E 's/"id":([0-9]+),.*/\1/')
if [ -z "$team_id" ]; then
  expect "$(api POST "/orgs/$ORG/teams" --data-binary "$team_json")" 201
  team_id=$({ grep -oE '^\{"id":[0-9]+' "$body" || true; } | cut -d: -f2)
  [ -n "$team_id" ] || fail "no id in the answer creating team $IMAGES_TEAM"
  changed "team $ORG/$IMAGES_TEAM: created"
else
  expect "$(api GET "/teams/$team_id")" 200
  if has '"includes_all_repositories":false' && has '"repo.packages":"write"' \
    && ! grep -qE '"repo\.(code|issues|pulls|releases|wiki|ext_wiki|ext_issues|projects|actions)":"(read|write|admin)"' "$body"; then
    log "team $ORG/$IMAGES_TEAM: unchanged"
  else
    expect "$(api PATCH "/teams/$team_id" --data-binary "$team_json")" 200
    changed "team $ORG/$IMAGES_TEAM: updated"
  fi
fi
code=$(api GET "/teams/$team_id/members/$images")
if [ "$code" = 200 ]; then
  log "account $images: in team $IMAGES_TEAM, unchanged"
else
  expect "$code" 404
  expect "$(api PUT "/teams/$team_id/members/$images")" 204
  changed "account $images: added to team $IMAGES_TEAM"
fi

# --- The CI runner spawner's account -----------------------------------------
# mainbus-ci (platform/ci-runners): restricted and private like the
# others, in no organisation and no team here. An organisation opts in to
# mainbus-ci's runners when one of its owners adds mainbus-ci to its Owners
# team (typed in full: a private account is not offered in the search):
# Forgejo 15.0.12 lets only an organisation's owners list its waiting jobs
# and register its runners (routers/api/v1/api.go, reqOrgOwnership). The
# spawner signs in once per start to make its token (write:organization,
# read:user) and uses only that.
account "$ci" "$CI_DIR" "MainBus CI runners"

# >>> Quota group (../README.md, "Limits") >>>
# quota_group OWNER...: the quota group $QUOTA_GROUP, with its one rule of
# the same name, no limit on everything (size:all), and each OWNER (a user
# or an organisation) in it. An owner in no group gets the default quota
# ([quota.default] TOTAL); an owner in a group gets only its group's rules
# (Forgejo 15, models/quota/group.go GetGroupsForUser). Whichever of the
# Jobs in customer-objects/ and support/ runs first creates the rule and
# the group; a 409 for the other is "already there". The same text in both
# scripts (make test).
quota_group() {
  local rule='"limit":-1,"subjects":["size:all"]' member code
  code=$(api GET "/admin/quota/rules/$QUOTA_GROUP")
  if [ "$code" = 404 ]; then
    code=$(api POST /admin/quota/rules --data-binary "{\"name\":\"$QUOTA_GROUP\",$rule}")
    expect "$code" 201 409
    changed "quota rule $QUOTA_GROUP: created"
  else
    expect "$code" 200
    if has "$rule"; then
      log "quota rule $QUOTA_GROUP: unchanged"
    else
      expect "$(api PATCH "/admin/quota/rules/$QUOTA_GROUP" --data-binary "{$rule}")" 200
      changed "quota rule $QUOTA_GROUP: updated"
    fi
  fi
  code=$(api GET "/admin/quota/groups/$QUOTA_GROUP")
  if [ "$code" = 404 ]; then
    expect "$(api POST /admin/quota/groups --data-binary "{\"name\":\"$QUOTA_GROUP\"}")" 201 409
    changed "quota group $QUOTA_GROUP: created"
    code=$(api GET "/admin/quota/groups/$QUOTA_GROUP")
  fi
  expect "$code" 200
  if has "{\"name\":\"$QUOTA_GROUP\",$rule}"; then
    log "quota group $QUOTA_GROUP: has its rule, unchanged"
  else
    expect "$(api PUT "/admin/quota/groups/$QUOTA_GROUP/rules/$QUOTA_GROUP")" 204 409
    changed "quota group $QUOTA_GROUP: rule added"
  fi
  for member in "$@"; do
    code=$(api PUT "/admin/quota/groups/$QUOTA_GROUP/users/$member")
    expect "$code" 204 409
    if [ "$code" = 204 ]; then
      changed "quota group $QUOTA_GROUP: $member added"
    else
      log "quota group $QUOTA_GROUP: $member in it, unchanged"
    fi
  done
}
# <<< Quota group <<<
# The operator's own owners: the organisation that holds the customer
# repository and MainBus's image (packages count against the owner they
# are pushed to, routers/api/packages/api.go enforcePackagesQuota), the
# three machine accounts and the break-glass administrator. Without it
# make up could not push the image once the organisation passed the
# default quota.
quota_group "$ORG" "$images" "$bot" "$ui" "$user"

# --- Files ----------------------------------------------------------------
# push_files DIR TARGET MODE: every file under DIR goes to TARGET/<its path>
# on master, in one commit. MODE converge updates a file that differs (the
# README files, which only MainBus writes); MODE seed only creates a missing
# one and never touches it again. Compared by Git blob hash, as in
# ../support/bootstrap.sh. ConfigMap volumes' ..data entries are skipped.
push_files() {
  local dir=$1 target=$2 mode=$3 ops='' f path local_sha content remote_sha op
  while IFS= read -r f; do
    path=$target$(printf '%s' "$f" | sed "s|^$dir/||")
    local_sha=$({ printf 'blob %d\0' "$(wc -c < "$f")"; cat "$f"; } | sha1sum | cut -d' ' -f1)
    code=$(api GET "/repos/$ORG/$REPO/contents/$path?ref=master")
    content=$(base64 < "$f" | tr -d '\n')
    if [ "$code" = 404 ]; then
      op=$(printf '{"operation":"create","path":"%s","content":"%s"}' "$path" "$content")
      log "file $path: to create"
    else
      expect "$code" 200
      remote_sha=$(grep -oE '"sha":"[0-9a-f]+"' "$body" | head -n1 | cut -d'"' -f4)
      if [ "$remote_sha" = "$local_sha" ] || [ "$mode" = seed ]; then
        log "file $path: unchanged"
        continue
      fi
      op=$(printf '{"operation":"update","path":"%s","content":"%s","sha":"%s"}' "$path" "$content" "$remote_sha")
      log "file $path: to update"
    fi
    ops=$ops$op,
  done < <(find -L "$dir" -mindepth 1 -name '..*' -prune -o -type f -print | sort)
  if [ -n "$ops" ]; then
    printf '{"branch":"master","message":"%s","files":[%s]}' "$4" "$(printf '%s' "$ops" | sed 's/,$//')" > "$TMP/req"
    expect "$(api POST "/repos/$ORG/$REPO/contents" --data-binary @"$TMP/req")" 201
    changed "files under $target/: committed"
  fi
}
push_files "$REPO_DIR" "" converge "Repository README from MainBus (platform/forgejo/customer-objects)"
# The example customer namespace, on a lab installation only (ADR-0027): a
# customer's own installation starts with none.
if [ "$STAGE" = lab ]; then
  push_files "$EXAMPLE_DIR" "namespaces/$EXAMPLE/" seed "Example customer namespace $EXAMPLE (lab only)"
else
  log "example $EXAMPLE: not seeded (stage $STAGE)"
fi

# --- Team access for the namespaces that predate it ---------------------------
# The groups customer-developers and customer-viewers
# are bound in each namespace by one more file, team-access.yaml, which the
# MainBus UI writes into every new namespace. A namespace made before it has
# none: it is added here, from the example's file with the namespace's name,
# in one commit. Create when missing, never touch again: a directory that has
# the file, whatever it holds, is left alone (the Job looks only whether the
# file exists and never reads what is inside, so it cannot restore a binding
# that is missing from it). So the operator keeps developers out of a sensitive
# namespace by committing its own team-access.yaml, viewers-only: the viewers'
# binding alone, with the annotation mainbus.hardstaq.com/developers=excluded,
# the one supported variant (mainbus smoke fails a namespace without the
# viewers' binding). Deleting the file brings the standard one back at the next
# run, developers on edit included: never delete it. access.yaml is never
# touched.
backfill_team_access() {
  local template=$EXAMPLE_DIR/team-access.yaml listing ns ops='' names='' content
  [ -f "$template" ] || fail "no $template: the team access of a namespace has nothing to be made from"
  code=$(api GET "/repos/$ORG/$REPO/contents/namespaces?ref=master")
  if [ "$code" = 404 ]; then
    log "team-access.yaml: no namespaces directory, nothing to add"
    return 0
  fi
  expect "$code" 200
  # The directories c-<name> (Forgejo's entries: name first, type before the
  # links), one per line. $body is rewritten by the next call.
  # (grep finds nothing in a repository without a namespace yet: not an error.)
  listing=$({ grep -oE '"name":"c-[a-z0-9]([-a-z0-9]*[a-z0-9])?"[^}]*"type":"dir"' "$body" || true; } \
    | sed 's/^"name":"\([^"]*\)".*/\1/' | sort)
  for ns in $listing; do
    code=$(api GET "/repos/$ORG/$REPO/contents/namespaces/$ns/team-access.yaml?ref=master")
    if [ "$code" = 404 ]; then
      content=$(sed "s/$EXAMPLE/$ns/g" "$template" | base64 | tr -d '\n')
      ops=$ops$(printf '{"operation":"create","path":"namespaces/%s/team-access.yaml","content":"%s"}' "$ns" "$content"),
      names="$names $ns"
      log "team-access.yaml: $ns: to create"
    else
      expect "$code" 200
      log "team-access.yaml: $ns: present, untouched"
    fi
  done
  if [ -n "$ops" ]; then
    printf '{"branch":"master","message":"Team access for the namespaces made before it:%s","files":[%s]}' \
      "$names" "$(printf '%s' "$ops" | sed 's/,$//')" > "$TMP/req"
    expect "$(api POST "/repos/$ORG/$REPO/contents" --data-binary @"$TMP/req")" 201
    changed "team-access.yaml: committed for$names"
  fi
}
backfill_team_access

# --- Notifications ----------------------------------------------------------
# The creator watches a new repository; the break-glass account's address is
# not a mailbox.
code=$(api GET "/repos/$ORG/$REPO/subscription")
if [ "$code" = 200 ]; then
  expect "$(api DELETE "/repos/$ORG/$REPO/subscription")" 204
  changed "watch of $user: removed"
else
  expect "$code" 404
  log "watch of $user: none"
fi

log "done: $changes change(s)"
