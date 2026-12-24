#!/bin/bash
# What an etcd restore would put back older than the running system, one
# sorted line per fact: each Longhorn replica and engine with its volume and
# node, each claim with its volume, and the platform database's primary, target primary
# and instances. The etcd drill reads it before its snapshot and again right
# before the servers stop; the judgement (../vars/main.yml,
# release_drill_etcd_window_problems) refuses the restore when they differ.
# Exits non-zero when any reading fails: half a reading would look like a
# change, or worse, like none.
#
# Usage: fingerprint.sh <cnpg namespace> <cnpg name> <kubectl command...>
set -euo pipefail
shopt -s inherit_errexit
ns=$1 name=$2
shift 2

lines() {
  local prefix=$1
  shift
  local got
  got=$("$@")
  [ -z "$got" ] || printf '%s\n' "$got" | sed "s/^/$prefix /"
}

{
  lines replica "$@" -n longhorn-system get replicas.longhorn.io --no-headers \
    -o custom-columns=N:.metadata.name,V:.spec.volumeName,NODE:.spec.nodeID
  lines engine "$@" -n longhorn-system get engines.longhorn.io --no-headers \
    -o custom-columns=N:.metadata.name,V:.spec.volumeName,NODE:.spec.nodeID
  lines claim "$@" get pvc --all-namespaces --no-headers \
    -o custom-columns=NS:.metadata.namespace,N:.metadata.name,V:.spec.volumeName
  lines cnpg "$@" -n "$ns" get clusters.postgresql.cnpg.io "$name" \
    -o jsonpath='primary {.status.currentPrimary}{"\n"}target {.status.targetPrimary}'
  lines "cnpg instance" "$@" -n "$ns" get clusters.postgresql.cnpg.io "$name" \
    -o jsonpath='{range .status.instanceNames[*]}{@}{"\n"}{end}'
} | tr -s ' ' | sort
