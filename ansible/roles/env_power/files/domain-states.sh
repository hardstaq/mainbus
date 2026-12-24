#!/bin/sh
# The state of each domain `stop` waits for, one line each: "<name> <state>"
# as `virsh domstate` prints it ("running", "shut off", "in shutdown"), or
# "<name> error: <virsh's message>" when virsh could not read it. Read in one
# go, so the wait covers every VM at once rather than one after the other.
# The judgements are in ../vars/main.yml.
#
# Usage: domain-states.sh <domain,domain,...> <virsh command...>
set -u
domains=$1
shift

set -f
old_ifs=$IFS
IFS=,
for d in $domains; do
  IFS=$old_ifs
  if state=$("$@" domstate "$d" 2>&1); then
    printf '%s %s\n' "$d" "$state"
  else
    printf '%s error: %s\n' "$d" "$(printf '%s' "$state" | tr '\n' ' ')"
  fi
done
