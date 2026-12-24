#!/bin/bash
# Managed by MainBus (node_base, ADR-0046 "VPN address"). Changes here are
# overwritten.
#
# mainbus-vpn-address on aws: makes AWS deliver the VPN's Elastic IP to
# this node while it is keepalived's MASTER. The Elastic IP is associated
# to a floating SECONDARY private address (aws.network.vpn_private_ip),
# which this reconcile assigns to this node's network interface first.
# Installed where hcloud's script is (/etc/mainbus/vpn-address), run by the
# same mainbus-vpn-address.timer every 15 s and by keepalived's notify on
# MASTER, through mainbus-vpn-address.service, so one run at a time.
#
#   mainbus-vpn-address [CONF]      CONF: /etc/mainbus/vpn-address.conf
#
# Reconciled, not left to the VRRP transition, for hcloud's reason: a node
# cut off from the other two becomes MASTER before its etcd member notices.
# So every run, only on a node whose keepalived runs and is MASTER: a fresh
# etcd /health check, then one DescribeAddresses of the VPN's Elastic IP.
# Held when AWS names this node's interface and the floating address as its
# association: nothing more. Otherwise AssignPrivateIpAddresses of the
# floating address to this interface (AllowReassignment, unless the
# interface has it already), AssociateAddress of the Elastic IP to it
# (AllowReassociation), and DescribeAddresses again to see it held.
#
# A 5xx, throttling, any other refusal or no answer ends the run (exit 1);
# the next run retries.
#
# Writes the two gauges hcloud's writes, read by the same alerts:
#   mainbus_vpn_address_held            1 when AWS names this node's interface
#                                       and the floating address, else 0
#   mainbus_vpn_address_reconcile_ok    0 when this run, on the MASTER, failed
#
# Credentials: the instance profile's role (mainbus-<env>-node), whose
# temporary key the instance metadata service (IMDSv2) hands out; nothing
# is stored on the node. The key, its session token and the metadata token
# stay in shell variables and reach curl on stdin as config lines (-K -),
# never on a command line, in the environment, in a file or in the output.
# curl signs with SigV4 itself (--aws-sigv4); the answers are parsed with
# sed, no jq.
set -u

conf=${1:-/etc/mainbus/vpn-address.conf}
# shellcheck source=/dev/null
. "$conf"
region=${MAINBUS_AWS_REGION:?}
endpoint=${MAINBUS_EC2_ENDPOINT:?}
imds=${MAINBUS_IMDS_ENDPOINT:-http://169.254.169.254}
allocation=${MAINBUS_VPN_ALLOCATION_ID:?}
address=${MAINBUS_VPN_ADDRESS:?}
health_url=${MAINBUS_ETCD_HEALTH_URL:?}
health=${MAINBUS_ETCD_HEALTH:-/etc/mainbus/keepalived/etcd-health}
run=${MAINBUS_RUN_DIR:-/run/mainbus}
textfile=${MAINBUS_TEXTFILE:-/run/mainbus-vpn-address.prom}
keepalived=${MAINBUS_KEEPALIVED_UNIT:-keepalived.service}

log() { echo "mainbus-vpn-address: $*"; }

metrics() {
  local tmp
  tmp=$(mktemp "$(dirname "$textfile")/.mainbus-vpn-address.XXXXXX") || return 0
  {
    echo "# HELP mainbus_vpn_address_held 1 when AWS associates the VPN Elastic IP with this node's floating address."
    echo "# TYPE mainbus_vpn_address_held gauge"
    echo "mainbus_vpn_address_held $1"
    echo "# HELP mainbus_vpn_address_reconcile_ok 0 when the last reconcile on the VRRP MASTER failed."
    echo "# TYPE mainbus_vpn_address_reconcile_ok gauge"
    echo "mainbus_vpn_address_reconcile_ok $2"
  } >"$tmp"
  chmod 0644 "$tmp"
  mv -f "$tmp" "$textfile"
}

# Not this node's turn: nothing to do, nothing failed.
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

# The key goes over TLS to AWS's own endpoint, or to the loopback (the
# tests' harness), and nowhere else; curl follows no redirect. The whole
# host is matched: a case pattern's * would match a / too.
if [[ $endpoint =~ ^https://ec2\.[a-z0-9-]+\.amazonaws\.com/?$ ]]; then
  proto='=https'
elif [[ $endpoint =~ ^http://127\.0\.0\.1:[0-9]{1,5}/?$ ]]; then
  proto='=http'
else
  fail "endpoint $endpoint is neither https://ec2.<region>.amazonaws.com nor the loopback"
fi
endpoint=${endpoint%/}
case $imds in
  http://169.254.169.254 | http://127.0.0.1:*) ;;
  *) fail "metadata endpoint $imds is neither http://169.254.169.254 nor the loopback" ;;
esac
[[ $region =~ ^[a-z]{2}(-[a-z]+)+-[0-9]$ ]] || fail "'$region' is no AWS region"
[[ $allocation =~ ^eipalloc-[0-9a-f]{8,17}$ ]] || fail "'$allocation' is no Elastic IP allocation id"
[[ $address =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || fail "'$address' is no IPv4 address"

# >>> The instance metadata service (IMDSv2) >>>
# meta GET-PATH: the answer on stdout; the session token reaches curl on
# stdin. The token itself: PUT, 300 s, one per run.
imds_token=$(curl --silent --fail --max-time 2 --noproxy '*' --proto '=http' --request PUT \
  --header 'X-aws-ec2-metadata-token-ttl-seconds: 300' "$imds/latest/api/token") ||
  fail "the instance metadata service did not answer ($imds)"
[[ $imds_token =~ ^[A-Za-z0-9_=+/-]+$ ]] || fail "the instance metadata service gave no session token"

meta() {
  printf 'header = "X-aws-ec2-metadata-token: %s"\n' "$imds_token" |
    curl --config - --silent --fail --max-time 2 --noproxy '*' --proto '=http' "$imds/latest/meta-data/$1"
}

mac=$(meta mac) || fail "the metadata service gave no MAC address"
[[ $mac =~ ^[0-9a-f]{2}(:[0-9a-f]{2}){5}$ ]] || fail "the metadata service gave no MAC address"
eni=$(meta "network/interfaces/macs/$mac/interface-id") || fail "the metadata service gave no interface id"
[[ $eni =~ ^eni-[0-9a-f]{8,17}$ ]] || fail "the metadata service gave no interface id"
role=$(meta iam/security-credentials/) ||
  fail "the instance has no role (its instance profile mainbus-<env>-node, mainbus up gives it one)"
role=${role%%$'\n'*}
[[ $role =~ ^[A-Za-z0-9+=,.@_-]{1,64}$ ]] ||
  fail "the instance has no role (its instance profile mainbus-<env>-node, mainbus up gives it one)"
creds=$(meta "iam/security-credentials/$role") || fail "the metadata service gave no credentials for role $role"

# field NAME: the value of "NAME" : "value" in the credentials' JSON.
field() {
  printf '%s\n' "$creds" | sed -n "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" | head -n 1
}
[[ $(field Code) == Success ]] || fail "the metadata service's credentials for role $role are not Success"
key_id=$(field AccessKeyId)
secret=$(field SecretAccessKey)
session=$(field Token)
unset creds
[[ $key_id =~ ^[A-Z0-9]{16,128}$ && $secret =~ ^[A-Za-z0-9/+]{40}$ && $session =~ ^[A-Za-z0-9/+=]+$ ]] ||
  fail "the metadata service's credentials for role $role are not in AWS's shape"
# <<< The instance metadata service <<<

# ec2 ACTION [NAME=VALUE...]: one EC2 Query API call, POST, signed by curl
# for this region. Sets status (000 on a network error) and leaves the
# answer in $work/body.
ec2() {
  local action=$1 data
  shift
  data="Action=$action&Version=2016-11-15"
  for p in "$@"; do data="$data&$p"; done
  status=$(printf 'user = "%s:%s"\nheader = "x-amz-security-token: %s"\n' "$key_id" "$secret" "$session" |
    curl --config - --silent --show-error --max-time 10 --noproxy '*' --proto "$proto" \
      --aws-sigv4 "aws:amz:$region:ec2" --request POST \
      --header 'Content-Type: application/x-www-form-urlencoded; charset=utf-8' --data "$data" \
      --output "$work/body" --write-out '%{http_code}' "$endpoint/" 2>"$work/err") || status=000
}

# xml NAME: every value of <NAME> in the answer, one per line.
xml() {
  sed -n "s/.*<$1>\([^<]*\)<\/$1>.*/\1/p" "$work/body" 2>/dev/null | head -n 20
}
# Every element NAME in the answer on lines of their own first, so each is
# found whatever the answer's layout.
split_xml() {
  sed -i 's/></>\n</g' "$work/body" 2>/dev/null
}

# Why a request failed, without anything of the request itself.
why() {
  local code
  split_xml
  code=$(xml Code | head -n 1)
  [[ $status == 000 ]] && { echo "no answer from $endpoint ($(head -c 200 "$work/err"))"; return; }
  case $code in
    RequestLimitExceeded | Throttling | ThrottlingException)
      echo "$status $code: AWS throttles this account's EC2 calls; the next run retries" ;;
    UnauthorizedOperation | AuthFailure | AccessDenied* | InvalidToken | SignatureDoesNotMatch)
      echo "$status $code: AWS refuses the role $role (its policy, ADR-0046; mainbus aws-bootstrap)" ;;
    InvalidAllocationID.NotFound)
      echo "$status $code: AWS has no Elastic IP $allocation (mainbus reserve creates it; provider.yml names it)" ;;
    *)
      case $status in
        5*) echo "$status ${code:-ServerError}: AWS failed; the next run retries" ;;
        *) echo "$status ${code:-unexpected}" ;;
      esac
      ;;
  esac
}

# describe: the Elastic IP's association. Sets holder_eni and holder_ip
# ("" when not associated).
describe() {
  ec2 DescribeAddresses "AllocationId.1=$allocation"
  [[ $status == 200 ]] || fail "reading Elastic IP $allocation: $(why)"
  split_xml
  local count
  count=$(xml allocationId | grep -c .)
  [[ $count == 1 ]] || fail "AWS has $count Elastic IPs $allocation, not one (mainbus reserve creates it)"
  holder_eni=$(xml networkInterfaceId | head -n 1)
  holder_ip=$(xml privateIpAddress | head -n 1)
}

describe
if [[ $holder_eni == "$eni" && $holder_ip == "$address" ]]; then
  metrics 1 1
  exit 0
fi
was="${holder_eni:-no interface} (${holder_ip:-no address})"

# The floating address onto this interface, unless it has it already (a
# run that failed after the assign, or an association removed by hand).
ec2 DescribeNetworkInterfaces "NetworkInterfaceId.1=$eni"
[[ $status == 200 ]] || fail "reading interface $eni: $(why)"
split_xml
if ! xml privateIpAddress | grep -qxF "$address"; then
  ec2 AssignPrivateIpAddresses "NetworkInterfaceId=$eni" "PrivateIpAddress.1=$address" AllowReassignment=true
  [[ $status == 200 ]] || fail "assigning $address to interface $eni: $(why)"
fi

ec2 AssociateAddress "AllocationId=$allocation" "NetworkInterfaceId=$eni" "PrivateIpAddress=$address" \
  AllowReassociation=true
[[ $status == 200 ]] || fail "associating Elastic IP $allocation with $address on interface $eni: $(why)"

describe
[[ $holder_eni == "$eni" && $holder_ip == "$address" ]] ||
  fail "after the association AWS names ${holder_eni:-no interface} and ${holder_ip:-no address} for $allocation"
log "associated $allocation with $address on this node's interface $eni; AWS named $was before"
metrics 1 1
