#!/bin/sh
# The backup bucket's Object Lock, read with the backup store's key
# (README.md, "Object Lock"). Fails when the bucket has no Object Lock,
# its default retention is not COMPLIANCE, or keeps fewer days than
# MIN_RETENTION (<days>d); then, for the newest object of the first page of the bucket
# when it is less than two days old, when it carries no Compliance lock.
# Environment: ENDPOINT, BUCKET, REGION, MIN_RETENTION, ACCESS_KEY_ID,
# SECRET_ACCESS_KEY. The key reaches curl on a pipe, never as an argument.
set -eu

fail() { echo "FAIL: $*"; exit 1; }
esc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
s3() {
  printf 'user = "%s:%s"\n' "$(esc "$ACCESS_KEY_ID")" "$(esc "$SECRET_ACCESS_KEY")" |
    curl --silent --show-error --max-time 30 --aws-sigv4 "aws:amz:$REGION:s3" --config - "$@"
}
tag() { sed -n "s:.*<$1>\([^<]*\)</$1>.*:\1:p" | head -n 1; }

MIN_DAYS=$(printf '%s' "$MIN_RETENTION" | sed 's/d$//')
case $MIN_DAYS in
  '' | *[!0-9]*) fail "MIN_RETENTION is whole days, like 14d: $MIN_RETENTION" ;;
esac
url="$(printf '%s' "$ENDPOINT" | sed 's:/*$::')/$BUCKET"
answer=$(s3 --write-out '\n%{http_code}' "$url?object-lock") || fail "no answer from $ENDPOINT: $answer"
status=$(printf '%s\n' "$answer" | tail -n 1)
body=$(printf '%s\n' "$answer" | sed '$d')
echo "GET $BUCKET?object-lock: HTTP $status"
echo "$body"
[ "$status" = 200 ] || fail "$BUCKET answers HTTP $status $(printf '%s' "$body" | tag Code): no Object Lock configuration"
enabled=$(printf '%s' "$body" | tag ObjectLockEnabled)
mode=$(printf '%s' "$body" | tag Mode)
days=$(printf '%s' "$body" | tag Days)
years=$(printf '%s' "$body" | tag Years)
[ -n "$enabled" ] || enabled=none
[ -n "$mode" ] || mode=none
[ "$enabled" = Enabled ] || fail "$BUCKET has no Object Lock (ObjectLockEnabled: $enabled)"
[ "$mode" = COMPLIANCE ] || fail "$BUCKET's default retention is $mode, not COMPLIANCE"
if [ -n "$years" ]; then
  days=$((years * 365))
fi
case $days in
  '' | *[!0-9]*) fail "$BUCKET's default retention has no whole days" ;;
esac
[ "$days" -ge "$MIN_DAYS" ] || fail "$BUCKET keeps $days days under Object Lock, fewer than $MIN_DAYS"
echo "OK: $BUCKET has Object Lock, default retention COMPLIANCE $days days (at least $MIN_DAYS)"

# The newest object of the first page (up to 1000 keys, in key order, not
# by date: the bucket is too big to list whole every day), when it is less
# than two days old; older ones may predate the default retention.
list=$(s3 --fail "$url?list-type=2&max-keys=1000") || fail "cannot list $BUCKET"
newest=$(printf '%s' "$list" | sed 's:<Contents>:\n&:g' | sed -n \
  's:.*<Key>\([^<]*\)</Key>.*<LastModified>\([^<]*\)</LastModified>.*:\2 \1:p' | sort | tail -n 1)
if [ -z "$newest" ]; then
  echo "SKIP: no object in the first page of $BUCKET"
  exit 0
fi
when=$(printf '%s' "$newest" | cut -d ' ' -f 1)
key=$(printf '%s' "$newest" | cut -d ' ' -f 2-)
now=$(date -u +%s)
stamp=$(printf '%s' "$when" | cut -d . -f 1 | tr T ' ')
then_s=$(date -u -d "$stamp" +%s 2>/dev/null) || then_s=0
case $key in
  *[!A-Za-z0-9/._-]*) echo "SKIP: the newest key needs URL encoding: $key"; exit 0 ;;
esac
if [ $((now - then_s)) -gt 172800 ]; then
  echo "SKIP: the newest object of the first page, $key, is from $when, older than two days"
  exit 0
fi
head=$(s3 --head --fail "$url/$key") || fail "cannot read $key"
lock_mode=$(printf '%s\n' "$head" | tr -d '\r' | sed -n 's/^[Xx]-[Aa]mz-[Oo]bject-[Ll]ock-[Mm]ode: *//p')
until=$(printf '%s\n' "$head" | tr -d '\r' | sed -n 's/^[Xx]-[Aa]mz-[Oo]bject-[Ll]ock-[Rr]etain-[Uu]ntil-[Dd]ate: *//p')
[ -n "$lock_mode" ] || lock_mode="no lock"
[ "$lock_mode" = COMPLIANCE ] || fail "$key ($when) is not locked in COMPLIANCE mode ($lock_mode)"
echo "OK: $key ($when) is locked COMPLIANCE until $until"
