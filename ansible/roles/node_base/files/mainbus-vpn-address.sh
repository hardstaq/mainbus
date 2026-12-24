#!/bin/bash
# Managed by MainBus (node_base, ADR-0038 "Addresses"). Changes here are
# overwritten.
#
# mainbus-vpn-address: makes Hetzner route the VPN Floating IP to this
# server while it is keepalived's MASTER. Run by mainbus-vpn-address.timer
# every 15 s and by keepalived's notify on MASTER (mainbus-vrrp-notify),
# through mainbus-vpn-address.service, so one run at a time.
#
#   mainbus-vpn-address [CONF]      CONF: /etc/mainbus/vpn-address.conf
#
# Reconciled, not left to the VRRP transition: a server cut off from the
# other two becomes MASTER before its etcd member notices, while the
# majority side's MASTER gets no new transition. So every run, only on a
# server whose keepalived runs and is MASTER: a fresh etcd /health check
# (a cut off member fails it), then one GET of the Floating IP, and an
# assign to this server only when Hetzner names another holder or none.
# The majority side's MASTER is then the last writer, within 15 s.
#
# A 5xx, a 429 or a network error ends the run (exit 1); the next run
# retries. No wait for RateLimit-Reset: that is when the count is full
# again, not when the next request passes (ADR-0038, facts table).
#
# Writes two gauges for Alloy's textfile collector, read by the alerts
# MainBusVPNAddressReconcileFailing and MainBusVPNAddressUnheld:
#   mainbus_vpn_address_held            1 when Hetzner names this server
#                                       (read or assigned by this run), else 0
#   mainbus_vpn_address_reconcile_ok    0 when this run, on the MASTER, failed
#
# The token is read from its file (root, 0400) and handed to curl on stdin
# as a config line, never on a command line, in the environment or in the
# output.
set -u

conf=${1:-/etc/mainbus/vpn-address.conf}
# shellcheck source=/dev/null
. "$conf"
endpoint=${MAINBUS_HCLOUD_ENDPOINT:?}
fip_name=${MAINBUS_VPN_FLOATING_IP:?}
fip_address=${MAINBUS_VPN_ADDRESS:?}
health_url=${MAINBUS_ETCD_HEALTH_URL:?}
health=${MAINBUS_ETCD_HEALTH:-/etc/mainbus/keepalived/etcd-health}
metadata_url=${MAINBUS_METADATA_URL:-http://169.254.169.254/hetzner/v1/metadata/instance-id}
token_file=${MAINBUS_TOKEN_FILE:-/etc/mainbus/hcloud-failover.token}
run=${MAINBUS_RUN_DIR:-/run/mainbus}
textfile=${MAINBUS_TEXTFILE:-/run/mainbus-vpn-address.prom}
keepalived=${MAINBUS_KEEPALIVED_UNIT:-keepalived.service}

log() { echo "mainbus-vpn-address: $*"; }

metrics() {
  local tmp
  tmp=$(mktemp "$(dirname "$textfile")/.mainbus-vpn-address.XXXXXX") || return 0
  {
    echo "# HELP mainbus_vpn_address_held 1 when Hetzner names this server as the VPN Floating IP's holder."
    echo "# TYPE mainbus_vpn_address_held gauge"
    echo "mainbus_vpn_address_held $1"
    echo "# HELP mainbus_vpn_address_reconcile_ok 0 when the last reconcile on the VRRP MASTER failed."
    echo "# TYPE mainbus_vpn_address_reconcile_ok gauge"
    echo "mainbus_vpn_address_reconcile_ok $2"
  } >"$tmp"
  chmod 0644 "$tmp"
  mv -f "$tmp" "$textfile"
}

# Not this server's turn: nothing to do, nothing failed.
skip() {
  [[ $# -gt 0 ]] && log "$*"
  metrics 0 1
  exit 0
}

fail() {
  log "$*"
  metrics 0 0
  exit 1
}

mkdir -p "$run"
work=$(mktemp -d "$run/.vpn-address.XXXXXX") || fail "cannot create a work directory in $run"
trap 'rm -rf "$work"' EXIT

# >>> Only the MASTER reconciles >>>
systemctl is-active --quiet "$keepalived" || skip
state=$(cat "$run/vrrp-state" 2>/dev/null)
[[ $state == MASTER ]] || skip
"$health" "$health_url" || skip "the local etcd member is not healthy ($health_url): not reconciling as MASTER"
# <<< Only the MASTER reconciles <<<

# Plain http only to the loopback (the tests' stub), so the token goes over
# TLS to the endpoint named and nowhere else; curl follows no redirect.
case $endpoint in
  https://*) proto='=https' ;;
  http://127.0.0.1:* | http://127.0.0.1/*) proto='=http' ;;
  *) fail "endpoint $endpoint is neither https nor the loopback" ;;
esac
[[ $fip_name =~ ^[A-Za-z0-9-]+$ ]] || fail "'$fip_name' is no Floating IP name"

[[ -r $token_file ]] || fail "no failover token at $token_file (mainbus up and mainbus rebuild write it)"
token=$(<"$token_file")
token=${token//[[:space:]]/}
[[ $token =~ ^[A-Za-z0-9]{64}$ ]] || fail "the failover token in $token_file is not 64 letters and digits"

# This server's id, from Hetzner's metadata service (no token, no API
# request counted), once per boot.
if [[ -s $run/server-id ]]; then
  server=$(<"$run/server-id")
else
  server=$(curl --silent --fail --max-time 2 --noproxy '*' --proto '=http,file' "$metadata_url") ||
    fail "the metadata service did not answer ($metadata_url)"
  [[ $server =~ ^[0-9]+$ ]] || fail "the metadata service gave no server id"
  echo "$server" >"$run/server-id"
fi

# api METHOD PATH [JSON]: sets status (000 on a network error) and leaves
# the answer in $work/body.
api() {
  local data=()
  [[ $# -gt 2 ]] && data=(--header 'Content-Type: application/json' --data "$3")
  status=$(printf 'header = "Authorization: Bearer %s"\n' "$token" |
    curl --config - --silent --show-error --max-time 10 --noproxy '*' --proto "$proto" --request "$1" "${data[@]}" \
      --output "$work/body" --write-out '%{http_code}' "$endpoint$2" 2>"$work/err") || status=000
}

# Why a request failed, without anything of the request itself.
why() {
  local code
  code=$(jq -r '.error.code // empty' "$work/body" 2>/dev/null)
  case $status in
    000) echo "no answer from $endpoint ($(head -c 200 "$work/err"))" ;;
    429) echo "429 ${code:-rate_limit_exceeded}: the project's 3600 requests an hour are spent; the next run retries" ;;
    401 | 403) echo "$status ${code:-unauthorized}: Hetzner refuses the failover token (revoked? mainbus hcloud-token-set --kind failover, then mainbus up)" ;;
    5*) echo "$status ${code:-server_error}: Hetzner failed; the next run retries" ;;
    *) echo "$status ${code:-unexpected}" ;;
  esac
}

api GET "/floating_ips?name=$fip_name"
[[ $status == 200 ]] || fail "reading Floating IP $fip_name: $(why)"
read -r count fip_id holder ip < <(jq -r '[(.floating_ips | length), (.floating_ips[0].id // "-"),
  (.floating_ips[0].server // "none"), (.floating_ips[0].ip // "-")] | map(tostring) | join(" ")' "$work/body") ||
  fail "reading Floating IP $fip_name: an answer that is not JSON"
[[ $count == 1 ]] || fail "Hetzner has $count Floating IPs named $fip_name, not one (mainbus reserve creates it)"
# The address mainbus reserve wrote to provider.yml, or no move: never another
# Floating IP of the project.
[[ $ip == "$fip_address" ]] ||
  fail "Floating IP $fip_name is $ip, not the VPN address $fip_address of provider.yml: not moving it"

if [[ $holder == "$server" ]]; then
  metrics 1 1
  exit 0
fi

api POST "/floating_ips/$fip_id/actions/assign" "{\"server\": $server}"
[[ $status == 201 ]] || fail "assigning $fip_address to server $server (held by $holder): $(why)"
log "assigned $fip_address ($fip_name) to this server, $server; Hetzner named $holder"
metrics 1 1
