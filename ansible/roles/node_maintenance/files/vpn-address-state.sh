#!/bin/bash
# Prints, as JSON, what this server says about the VPN Floating IP on
# Hetzner Cloud (ADR-0038, "Addresses"; node_base sets it up): the VRRP
# state keepalived's notify recorded, whether keepalived runs, and what the
# last run of mainbus-vpn-address wrote to its textfile: held is 1 when
# Hetzner named this server as the holder, written is when that run wrote
# the file, in seconds since the epoch by this server's clock (0: no file
# yet). Reads only, needs no token. Run by mainbus maintain on the other
# servers, before and after it stops keepalived on the one it drains.
#
#   vpn-address-state.sh VRRP_STATE_FILE TEXTFILE
set -euo pipefail

state_file=${1:?the VRRP state file}
textfile=${2:?the reconcile textfile}

state=$(cat "$state_file" 2>/dev/null || true)
case $state in
  MASTER | BACKUP | FAULT | STOP) ;;
  *) state="" ;;
esac

keepalived=false
if systemctl is-active --quiet keepalived.service; then
  keepalived=true
fi

held=0
written=0
if [[ -f $textfile ]]; then
  value=$(awk '$1 == "mainbus_vpn_address_held" { print $2 }' "$textfile")
  [[ $value == 1 ]] && held=1
  written=$(stat -c %Y "$textfile")
fi

printf '{"state": "%s", "keepalived": %s, "held": %s, "written": %s}\n' \
  "$state" "$keepalived" "$held" "$written"
