#!/bin/bash
# Prints `etcdctl member list -w json` of the etcd running on this server,
# through the etcdctl in RKE2's etcd static pod and RKE2's bundled crictl,
# as node_maintenance's etcd-state.sh reads it. The etcd drill reads the
# first server's members after the cluster reset and before each rejoin
# (../vars/main.yml, release_drill_etcd_reset_members_problems and
# release_drill_etcd_rejoin_problems).
set -euo pipefail

export CRI_CONFIG_FILE=/var/lib/rancher/rke2/agent/etc/crictl.yaml
crictl=/var/lib/rancher/rke2/bin/crictl
tls=/var/lib/rancher/rke2/server/tls/etcd

id="$("$crictl" ps --name '^etcd$' --state running --quiet | head -n 1)"
if [ -z "$id" ]; then
  echo "no running etcd container on $(hostname)" >&2
  exit 1
fi

"$crictl" exec "$id" etcdctl \
  --cert "$tls/server-client.crt" --key "$tls/server-client.key" \
  --cacert "$tls/server-ca.crt" member list -w json
