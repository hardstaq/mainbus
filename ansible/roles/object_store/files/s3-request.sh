#!/usr/bin/env bash
# One S3 request, signed by curl itself (--aws-sigv4, curl 7.75 or later):
# no S3 client to install (https://docs.hardstaq.com/mainbus/hcloud.html#the-buckets).
#
#   s3-request.sh METHOD URL REGION [BODY]
#
# The key on stdin, two lines: the access key id, then the secret. It
# reaches curl through its config on a pipe, never as an argument, so no
# process listing shows it. With BODY (an XML document) also its
# Content-MD5, which PutObjectLockConfiguration requires.
#
# Prints the response's body, then a last line "HTTP <status>" (000 when
# nothing answered). Exits 0 whenever the request was made, whatever the
# status: the caller judges it. Exits 2 on wrong arguments.
set -euo pipefail

if [ $# -lt 3 ] || [ $# -gt 4 ]; then
  echo "usage: s3-request.sh METHOD URL REGION [BODY], the key on stdin" >&2
  exit 2
fi
method=$1 url=$2 region=$3 body=${4-}
IFS= read -r key || true
IFS= read -r secret || true
if [ -z "$key" ] || [ -z "$secret" ]; then
  echo "s3-request.sh: no key on stdin (two lines: access key id, secret)" >&2
  exit 2
fi

# curl's config syntax: a quoted string escapes backslash and double quote.
esc() { local s=${1//\\/\\\\}; printf '%s' "${s//\"/\\\"}"; }

args=(--silent --show-error --max-time 30 --aws-sigv4 "aws:amz:${region}:s3" --config -
      --write-out '\nHTTP %{http_code}\n')
case $method in
  HEAD) args+=(--head) ;;
  *) args+=(--request "$method") ;;
esac
if [ -n "$body" ]; then
  md5=$(printf '%s' "$body" | openssl md5 -binary | base64)
  args+=(--header "Content-MD5: $md5" --header 'Content-Type: application/xml' --data-binary "$body")
fi

out=$(printf 'user = "%s:%s"\n' "$(esc "$key")" "$(esc "$secret")" | curl "${args[@]}" -- "$url" 2>&1) || {
  rc=$?
  printf '%s\n' "$out" | sed '/^HTTP [0-9]*$/d'
  echo "HTTP 000 curl exit $rc"
  exit 0
}
printf '%s\n' "$out"
