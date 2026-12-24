#!/bin/bash
# Prints the node's snapshot state as JSON: the snapshot it booted, the
# default snapshot (the one the next boot uses) and the reboot level that
# transactional-update recorded. A new snapshot is pending when the default
# differs from the booted one, or /run/reboot-needed exists.
#
# The two snapshot numbers are read the way transactional-update 5.0 reads
# them itself (sbin/transactional-update, CURRENT_SNAPSHOT_ID and
# DEFAULT_SNAPSHOT_ID). /run/reboot-needed is written by transactional-update
# after every successful transaction ("reboot" or "soft-reboot"), removed or
# restored when a transaction is aborted, and gone after a reboot (tmpfs).
set -euo pipefail

snapshot_of() {
  findmnt --target "$1" --raw --noheadings --output FSROOT --first-only \
    --direction backward --types btrfs \
    | sed -e 's|.*.snapshots/\(.*\)/snapshot.*|\1|g'
}

current="$(snapshot_of /usr)"
if [ -z "$current" ]; then
  current="$(snapshot_of /)"
fi
default="$(btrfs subvolume get-default / | sed -e 's|.*.snapshots/\(.*\)/snapshot|\1|g')"
reboot_needed=""
if [ -e /run/reboot-needed ]; then
  reboot_needed="$(cat /run/reboot-needed)"
  reboot_needed="${reboot_needed:-reboot}"
fi

for n in "$current" "$default"; do
  case "$n" in
    ""|*[!0-9]*) echo "unexpected snapshot numbers: current='$current' default='$default'" >&2; exit 1 ;;
  esac
done

printf '{"current": %s, "default": %s, "reboot_needed": "%s"}\n' \
  "$current" "$default" "$reboot_needed"
