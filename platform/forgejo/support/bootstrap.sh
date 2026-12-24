#!/bin/bash
# Creates and converges the support organisation (ADR-0025) through Forgejo's
# API: organisation, repository and its units, labels, the repository's files
# (README.md and the issue forms) and a first wiki page. Run by the Job
# forgejo-support-bootstrap (job.yaml), as the local administrator.
#
# Idempotent: it creates what is missing and updates what differs from Git,
# and a second run changes nothing. It never deletes issues, wiki pages,
# labels, files or users, and never creates a user.
#
# No jq or python in Forgejo's image: responses are read with grep and sed.
# That works because Forgejo's JSON is compact, in the field order of its
# structs, and every value compared here needs no escaping (make test checks
# the labels and the settings). Flux substitutes this file (its ConfigMap is
# built by a Kustomization with postBuild): variables are written as $var,
# never with braces, which Flux would take as its own.
set -euo pipefail

API=$FORGEJO_URL/api/v1
TMP=/tmp/bootstrap
mkdir -p "$TMP"
body=$TMP/body
auth=$TMP/auth
changes=0

log() { printf '%s\n' "$*"; }
fail() { log "ERROR: $*"; exit 1; }

# The files name the fallback mail as @SUPPORT_EMAIL@; fill FILE prints FILE
# with the installation's (SUPPORT_EMAIL, environment.yml support.email). The
# address needs no sed escaping: make test and the preflight allow letters,
# digits and ._%+-@ only.
[ -n "$SUPPORT_EMAIL" ] || fail "SUPPORT_EMAIL is empty"
fill() { sed "s|@SUPPORT_EMAIL@|$SUPPORT_EMAIL|g" "$1"; }

# Basic authentication with the admin's password, as a header in a file that
# curl reads (-H @file): the password never appears in an argument, a
# variable that is printed, or the log. Forgejo 15 accepts a password on the
# API while the account has no 2FA (services/auth/method/basic.go).
user=$(cat "$ADMIN_DIR/username")
printf 'Authorization: Basic %s\n' "$(printf '%s:%s' "$user" "$(cat "$ADMIN_DIR/password")" | base64 | tr -d '\n')" > "$auth"

# api METHOD PATH [curl arguments]: the response body goes to $body, the
# HTTP status to stdout.
api() {
  local method=$1 path=$2
  shift 2
  curl -sS --max-time 30 -o "$body" -w '%{http_code}' -X "$method" -H @"$auth" \
    -H 'Content-Type: application/json' "$@" "$API$path"
}

# expect CODE WANTED... : fails with Forgejo's message unless CODE is wanted.
expect() {
  local code=$1
  shift
  for want in "$@"; do [ "$code" = "$want" ] && return 0; done
  fail "HTTP $code, expected $*: $(head -c 500 "$body")"
}

# has FRAGMENT: the last response contains FRAGMENT literally, for example
# "visibility":"limited".
has() { grep -qF -- "$1" "$body"; }

changed() { changes=$((changes + 1)); log "$*"; }

# --- Wait for Forgejo -----------------------------------------------------
# Flux starts the Job after the forgejo Kustomization is Ready, but a pod
# restart or a rollout can still be in progress. Back off from 2 s to 30 s,
# for about 10 minutes, then fail and let the Job's backoffLimit retry.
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
# limited: invisible from outside, visible to every signed-in user, who can
# then read the public repository and open issues (ADR-0025; Forgejo 15
# models/organization/org.go HasOrgOrUserVisible and
# models/perm/access/repo_permission.go).
org_json=$(printf '{"full_name":"%s","description":"%s","visibility":"%s"}' \
  "$ORG_FULL_NAME" "$ORG_DESCRIPTION" "$ORG_VISIBILITY")
code=$(api GET "/orgs/$ORG")
if [ "$code" = 404 ]; then
  printf '{"username":"%s",%s' "$ORG" "$(printf '%s' "$org_json" | cut -c2-)" > "$TMP/req"
  expect "$(api POST /orgs --data-binary @"$TMP/req")" 201
  changed "organisation $ORG: created"
else
  expect "$code" 200
  if has "\"full_name\":\"$ORG_FULL_NAME\"" && has "\"description\":\"$ORG_DESCRIPTION\"" \
    && has "\"visibility\":\"$ORG_VISIBILITY\""; then
    log "organisation $ORG: unchanged"
  else
    expect "$(api PATCH "/orgs/$ORG" --data-binary "$org_json")" 200
    changed "organisation $ORG: updated"
  fi
fi

# The team Owners exists in every organisation from its creation; authentik
# group mainbus-admins is mapped to it by the login source (GROUP_TEAM_MAP of
# the login-source sidecar in helmrelease.yaml). Only checked: there is
# nothing to converge.
expect "$(api GET "/orgs/$ORG/teams?limit=50")" 200
has '"name":"Owners"' || fail "organisation $ORG has no team Owners"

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
# Tickets and their attachments must never be refused for a quota.
quota_group "$ORG"

# --- Repository and its units ---------------------------------------------
# Issues and wiki on; pull requests, releases, packages, Actions and
# projects off. The code unit stays: Forgejo reads the issue forms from the
# default branch. Public inside a limited organisation (private would hide
# it from reporters who are not members).
code=$(api GET "/repos/$ORG/$REPO")
if [ "$code" = 404 ]; then
  printf '{"name":"%s","description":"%s","private":false,"auto_init":true,"default_branch":"master","object_format_name":"sha1"}' \
    "$REPO" "$REPO_DESCRIPTION" > "$TMP/req"
  expect "$(api POST "/orgs/$ORG/repos" --data-binary @"$TMP/req")" 201
  changed "repository $ORG/$REPO: created"
  expect "$(api GET "/repos/$ORG/$REPO")" 200
else
  expect "$code" 200
fi
units='"has_issues":true "has_wiki":true "has_pull_requests":false "has_projects":false'
units="$units \"has_releases\":false \"has_packages\":false \"has_actions\":false \"private\":false"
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

# --- Labels ---------------------------------------------------------------
# Each line of labels.jsonl is the body of a create or edit. A label is
# found by name; one that matches already is left alone; labels not in the
# file (added by the operator) are kept. Forgejo returns a label as
# {"id":N,"name":..,"exclusive":..,"is_archived":..,"color":"rrggbb",
# "description":..,"url":..} (modules/structs/issue_label.go, field order;
# the colour without "#", services/convert/issue.go ToLabel).
: > "$TMP/labels"
page=1
while :; do
  expect "$(api GET "/repos/$ORG/$REPO/labels?limit=50&page=$page")" 200
  [ "$(cat "$body")" = "[]" ] && break
  cat "$body" >> "$TMP/labels"
  page=$((page + 1))
done
while IFS= read -r line; do
  [ -n "$line" ] || continue
  name=$(printf '%s' "$line" | sed -n 's/.*"name":"\([^"]*\)".*/\1/p')
  color=$(printf '%s' "$line" | sed -n 's/.*"color":"#\([0-9a-f]*\)".*/\1/p')
  desc=$(printf '%s' "$line" | sed -n 's/.*"description":"\([^"]*\)".*/\1/p')
  want="\"name\":\"$name\",\"exclusive\":true,\"is_archived\":false,\"color\":\"$color\",\"description\":\"$desc\","
  if grep -qF -- "$want" "$TMP/labels"; then
    log "label $name: unchanged"
  elif ! grep -qF -- "\"name\":\"$name\"," "$TMP/labels"; then
    expect "$(api POST "/repos/$ORG/$REPO/labels" --data-binary "$line")" 201
    changed "label $name: created"
  else
    # Only the id's digits: the name may hold digits too (priority/p2).
    id=$(grep -oE "\\{\"id\":[0-9]+,\"name\":\"$name\"," "$TMP/labels" | head -n1 | sed -n 's/^{"id":\([0-9]*\),.*/\1/p')
    # Never fall back to creating: that would duplicate the label.
    [ -n "$id" ] || fail "label $name exists but its id cannot be read"
    expect "$(api PATCH "/repos/$ORG/$REPO/labels/$id" --data-binary "$line")" 200
    changed "label $name: updated"
  fi
done < "$SETTINGS_DIR/labels.jsonl"

# --- Files ----------------------------------------------------------------
# Every file under $REPO_DIR (README.md, .forgejo/issue_template/*) is pushed
# to the default branch in one commit when it is missing or differs. Git is
# their source: an edit in Forgejo's web editor is overwritten by the next
# run. Compared by Git blob hash (sha1 of "blob <size>\0<content>", what the
# contents API returns as "sha"), so nothing is downloaded. Files in the
# repository that are not here are left alone. ConfigMap volumes hold
# ..data and timestamped directories; names starting with .. are skipped.
# Each file is compared and pushed as fill writes it.
ops=''
while IFS= read -r f; do
  path=$(printf '%s' "$f" | sed "s|^$REPO_DIR/||")
  fill "$f" > "$TMP/file"
  local_sha=$({ printf 'blob %d\0' "$(wc -c < "$TMP/file")"; cat "$TMP/file"; } | sha1sum | cut -d' ' -f1)
  code=$(api GET "/repos/$ORG/$REPO/contents/$path?ref=master")
  content=$(base64 < "$TMP/file" | tr -d '\n')
  if [ "$code" = 404 ]; then
    op=$(printf '{"operation":"create","path":"%s","content":"%s"}' "$path" "$content")
    log "file $path: to create"
  else
    expect "$code" 200
    remote_sha=$(grep -oE '"sha":"[0-9a-f]+"' "$body" | head -n1 | cut -d'"' -f4)
    if [ "$remote_sha" = "$local_sha" ]; then
      log "file $path: unchanged"
      continue
    fi
    op=$(printf '{"operation":"update","path":"%s","content":"%s","sha":"%s"}' "$path" "$content" "$remote_sha")
    log "file $path: to update"
  fi
  ops=$ops$op,
done < <(find -L "$REPO_DIR" -mindepth 1 -name '..*' -prune -o -type f -print | sort)
if [ -n "$ops" ]; then
  printf '{"branch":"master","message":"Support repository content from MainBus (platform/forgejo/support)","files":[%s]}' \
    "$(printf '%s' "$ops" | sed 's/,$//')" > "$TMP/req"
  expect "$(api POST "/repos/$ORG/$REPO/contents" --data-binary @"$TMP/req")" 201
  changed "files: committed"
fi

# --- Wiki -----------------------------------------------------------------
# Only the first Home page. The wiki is the operator's knowledge base,
# written in Forgejo: an existing Home is never overwritten.
code=$(api GET "/repos/$ORG/$REPO/wiki/page/Home")
if [ "$code" = 404 ]; then
  printf '{"title":"Home","content_base64":"%s","message":"First page of the knowledge base"}' \
    "$(fill "$SETTINGS_DIR/wiki-home.md" | base64 | tr -d '\n')" > "$TMP/req"
  expect "$(api POST "/repos/$ORG/$REPO/wiki/new" --data-binary @"$TMP/req")" 201
  changed "wiki page Home: created"
else
  expect "$code" 200
  log "wiki page Home: exists, left alone"
fi

# --- Notifications ----------------------------------------------------------
# The creator of a repository watches it (AUTO_WATCH_NEW_REPOS, on by
# default), and so would the break-glass account: its address
# mainbus-admin@<domain> is not a mailbox, so it stops watching. Operators
# watch through the team Owners instead: Forgejo makes a user who joins a
# team watch the team's repositories (models/org_team.go AddTeamMember).
code=$(api GET "/repos/$ORG/$REPO/subscription")
if [ "$code" = 200 ]; then
  expect "$(api DELETE "/repos/$ORG/$REPO/subscription")" 204
  changed "watch of $user: removed"
else
  expect "$code" 404
  log "watch of $user: none"
fi

log "done: $changes change(s)"
