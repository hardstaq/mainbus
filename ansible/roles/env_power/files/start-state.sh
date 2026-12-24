#!/bin/sh
# What `mainbus start` waits for, as one JSON object: the nodes, the Longhorn
# volumes, the platform database's CloudNativePG Cluster, the Flux Kustomizations and the
# pods that have not finished (a Job's finished pods are left out), each
# as `kubectl get -o json` prints it, or null when it could not be read (the
# API not answering yet, a CRD not there). The judgements are in
# ../vars/main.yml.
#
# Usage: start-state.sh <cnpg namespace> <cnpg name> <kubectl command...>
set -u
ns=$1 name=$2
shift 2

get() {
  if out=$("$@" -o json 2>/dev/null) && [ -n "$out" ]; then
    printf '%s' "$out"
  else
    printf 'null'
  fi
}

printf '{"nodes": %s,\n"volumes": %s,\n"cnpg": %s,\n"kustomizations": %s,\n"pods": %s}\n' \
  "$(get "$@" get nodes)" \
  "$(get "$@" get volumes.longhorn.io --all-namespaces)" \
  "$(get "$@" -n "$ns" get clusters.postgresql.cnpg.io "$name")" \
  "$(get "$@" get kustomizations.kustomize.toolkit.fluxcd.io --all-namespaces)" \
  "$(get "$@" get pods --all-namespaces --field-selector=status.phase!=Succeeded,status.phase!=Failed)"
