#!/bin/bash
# Prints the state of the cluster's etcd as JSON, using the etcdctl inside
# RKE2's etcd static pod through RKE2's bundled crictl, as RKE2 documents for
# troubleshooting etcd (Rancher docs, "Troubleshooting etcd Nodes", RKE2):
#   health   `endpoint health --cluster`: every member's client URL, from the
#            member list. An endpoint with an active alarm (NOSPACE, CORRUPT)
#            counts as unhealthy (etcdctl/ctlv3/command/ep_command.go).
#   members  `member list`
# Unhealthy endpoints make `endpoint health` exit 1 but it still prints the
# JSON; the caller judges, so that output is kept.
set -euo pipefail

export CRI_CONFIG_FILE=/var/lib/rancher/rke2/agent/etc/crictl.yaml
crictl=/var/lib/rancher/rke2/bin/crictl
tls=/var/lib/rancher/rke2/server/tls/etcd

id="$("$crictl" ps --name '^etcd$' --state running --quiet | head -n 1)"
if [ -z "$id" ]; then
  echo "no running etcd container on $(hostname)" >&2
  exit 1
fi

etcdctl() {
  "$crictl" exec "$id" etcdctl \
    --cert "$tls/server-client.crt" --key "$tls/server-client.key" \
    --cacert "$tls/server-ca.crt" "$@"
}

health="$(etcdctl endpoint health --cluster -w json || true)"
members="$(etcdctl member list -w json)"

printf '{"health": %s, "members": %s}\n' "${health:-[]}" "$members"
