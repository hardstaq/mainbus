#!/bin/bash
# Managed by MainBus (node_base, ADR-0038 "Addresses"). Changes here are
# overwritten.
#
# keepalived's notify scripts (keepalived.conf): records the VRRP state this
# server is in, for mainbus-vpn-address, and on MASTER starts that
# reconcile at once instead of waiting for its timer.
#
#   mainbus-vrrp-notify MASTER|BACKUP|FAULT|STOP
#
# The state is only a hint: the reconcile also checks that keepalived runs
# (a crashed keepalived writes no STOP), and Hetzner, not this file, says
# who holds the address.
set -eu
state=${1:-}
case $state in
  MASTER | BACKUP | FAULT | STOP) ;;
  *)
    echo "mainbus-vrrp-notify: unknown state '$state'" >&2
    exit 2
    ;;
esac
run=${MAINBUS_RUN_DIR:-/run/mainbus}
mkdir -p "$run"
tmp=$(mktemp "$run/.vrrp-state.XXXXXX")
echo "$state" >"$tmp"
mv -f "$tmp" "$run/vrrp-state"
echo "mainbus-vrrp-notify: VRRP state $state"
if [[ $state == MASTER ]]; then
  # --no-block: keepalived waits for no API call. systemd runs one
  # reconcile at a time, so this and the timer never overlap.
  systemctl start --no-block mainbus-vpn-address.service
fi
