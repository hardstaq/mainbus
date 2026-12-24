#!/usr/bin/env bash
# Whose an AWS access key is: sts:GetCallerIdentity, signed by curl itself
# (--aws-sigv4, curl 7.75 or later), so the typed keys of the cluster
# (backup-store, logs-store) are checked without any AWS client on the
# workstation and without the module mainbus_aws, which takes the
# operator's kinds only (ADR-0046, "Credentials"; https://docs.hardstaq.com/mainbus/aws.html#the-buckets).
#
#   sts-identity.sh ENDPOINT REGION
#
# ENDPOINT: https://sts.<region>.amazonaws.com (the tests: their loopback
# harness). The key on stdin, two lines: the access key id, then the
# secret. It reaches curl through its config on a pipe (-K -), never as an
# argument, so no process listing shows it; nothing here prints it.
#
# Prints the response's body, then a last line "HTTP <status>" (000 when
# nothing answered). Exits 0 whenever the request was made, whatever the
# status: the caller judges it. Exits 2 on wrong arguments.
set -euo pipefail

if [ $# -ne 2 ]; then
  echo "usage: sts-identity.sh ENDPOINT REGION, the key on stdin" >&2
  exit 2
fi
endpoint=${1%/} region=$2
# The whole host matched (a case pattern's * would match a / too): AWS's
# regional STS, or the loopback on a port (the tests' harness).
if ! [[ $endpoint =~ ^https://sts\.[a-z0-9-]+\.amazonaws\.com$ \
        || $endpoint =~ ^http://(127\.0\.0\.1|\[::1\]):[0-9]{1,5}$ ]]; then
  echo "sts-identity.sh: $endpoint is not an STS endpoint (https://sts.<region>.amazonaws.com)" >&2
  exit 2
fi
IFS= read -r key || true
IFS= read -r secret || true
if [ -z "$key" ] || [ -z "$secret" ]; then
  echo "sts-identity.sh: no key on stdin (two lines: access key id, secret)" >&2
  exit 2
fi

# curl's config syntax: a quoted string escapes backslash and double quote.
esc() { local s=${1//\\/\\\\}; printf '%s' "${s//\"/\\\"}"; }

out=$(printf 'user = "%s:%s"\n' "$(esc "$key")" "$(esc "$secret")" \
  | curl --silent --show-error --max-time 30 --proto =https,http --noproxy '*' \
    --aws-sigv4 "aws:amz:${region}:sts" --config - \
    --header 'Content-Type: application/x-www-form-urlencoded; charset=utf-8' \
    --data-binary 'Action=GetCallerIdentity&Version=2011-06-15' \
    --write-out '\nHTTP %{http_code}\n' -- "$endpoint/" 2>&1) || {
  rc=$?
  printf '%s\n' "$out" | sed '/^HTTP [0-9]*$/d'
  echo "HTTP 000 curl exit $rc"
  exit 0
}
printf '%s\n' "$out"
