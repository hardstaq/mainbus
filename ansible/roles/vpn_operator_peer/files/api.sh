# Runs inside the wg-portal container (bash -c, from tasks/api.yml): one call
# to wg-portal's REST API v1 on localhost, as its local admin. Arguments:
# METHOD PATH; a body, if any, on stdin. Prints the response body and, on the
# last line, the HTTP status.
#
# The admin's name and API token are the pod's own environment
# (WG_PORTAL_CORE_ADMIN_USER, WG_PORTAL_CORE_ADMIN_API_TOKEN, from the Secret
# wg-portal-config): they never leave the pod, never reach Ansible, and are
# not in curl's arguments (curl reads them from a config on a file
# descriptor, written by bash's builtin printf).
set -euo pipefail
method=$1 path=$2
data=()
if [ "$method" != GET ]; then data=(--data-binary @-); fi
curl -sS --max-time 30 \
  -K <(printf 'user = "%s:%s"\n' "$WG_PORTAL_CORE_ADMIN_USER" "$WG_PORTAL_CORE_ADMIN_API_TOKEN") \
  -X "$method" -H 'Content-Type: application/json' "${data[@]}" \
  -w '\n%{http_code}' "http://127.0.0.1:8888/api/v1$path"
