#!/bin/bash
# Managed by MainBus (node_base, ADR-0038 "Addresses"). Changes here are
# overwritten.
#
# Whether the local etcd member is healthy: keepalived's track script, and
# the fresh check of mainbus-vpn-address before it calls Hetzner.
#
#   mainbus-etcd-health URL     URL: http://<node-ip>:2381/health
#
# etcd's /health without serializable=true is linearizable: a member that
# knows no leader answers 503 "RAFT NO LEADER" at once; one cut off from its
# leader, or a leader cut off from its quorum, answers only after its
# request timeout (15 s with RKE2's 5 s election timeout), so the short
# --max-time fails it instead (etcd v3.6, server/etcdserver/api/etcdhttp/
# health.go). Healthy is HTTP 200 with "health":"true", nothing else.
set -u
url=${1:?usage: mainbus-etcd-health URL}
body=$(curl --silent --fail --max-time 2 --noproxy '*' --proto '=http,https' "$url") || exit 1
[[ $body == *'"health":"true"'* ]]
