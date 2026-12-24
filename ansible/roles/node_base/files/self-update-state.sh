#!/bin/bash
# Prints as JSON what decides whether this node can update or reboot by
# itself (ADR-0014): the state of transactional-update.timer, of a running
# transactional-update.service, of rebootmgr, and the REBOOT_METHOD that
# transactional-update would use. A unit that is not installed reads as "".
#
# REBOOT_METHOD is read the way transactional-update 5.0.9 reads it
# (sbin/transactional-update.in): its default, then /usr/etc, then the
# /usr/etc/...conf.d snippets, then /etc, each sourced, the last one wins.
set -euo pipefail

unit() {
  # is-enabled prints nothing on stdout for a unit that does not exist.
  systemctl "$1" "$2" 2>/dev/null | head -n 1 || true
}

reboot_method="$(
  REBOOT_METHOD=auto
  for f in /usr/etc/transactional-update.conf /usr/etc/transactional-update.conf.d/* \
           /etc/transactional-update.conf; do
    # shellcheck disable=SC1090
    [ -r "$f" ] && . "$f"
  done
  echo "$REBOOT_METHOD"
)"

printf '{"timer_enabled": "%s", "timer_active": "%s", "update_active": "%s", "rebootmgr_enabled": "%s", "rebootmgr_active": "%s", "reboot_method": "%s"}\n' \
  "$(unit is-enabled transactional-update.timer)" \
  "$(unit is-active transactional-update.timer)" \
  "$(unit is-active transactional-update.service)" \
  "$(unit is-enabled rebootmgr.service)" \
  "$(unit is-active rebootmgr.service)" \
  "$reboot_method"
