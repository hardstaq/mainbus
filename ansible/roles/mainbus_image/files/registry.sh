#!/usr/bin/env bash
# Talks to the installation's Forgejo registry (OCI distribution API under
# /v2) through `kubectl port-forward` to Forgejo's Service: plain HTTP on
# 127.0.0.1, inside the Kubernetes API's TLS. Run by tasks/main.yml on the
# workstation.
#
#   registry.sh check REPOSITORY DIGEST
#       prints "present" or "missing" for the manifest DIGEST
#   registry.sh push REPOSITORY DIGEST TAG LAYOUT BLOB...
#       uploads each BLOB (sha256:...) missing in the registry from the OCI
#       layout directory LAYOUT, then the manifest DIGEST as TAG, and checks
#       the registry answers with DIGEST
#
# Environment: KUBECTL, KUBECONFIG, NAMESPACE, SERVICE, SERVICE_PORT,
# REGISTRY_USER. The password comes on stdin, never as an argument or a
# variable of the environment, and reaches curl through a config on a file
# descriptor (bash's printf is a builtin), as in vpn_operator_peer's api.sh.
#
# Basic authentication on every request: Forgejo's container routes accept
# it directly (Forgejo 15.0.10, routers/api/packages/api.go,
# verifyContainerAuth with auth_method.Basic). Clients that follow the 401
# challenge would ask git.<domain>/v2/token (ROOT_URL), which the
# workstation reaches only through the VPN.
set -euo pipefail

mode=$1 repo=$2 digest=$3
IFS= read -r password || true
[ -n "$password" ] || { echo "ERROR: no password on stdin" >&2; exit 1; }

work=$(mktemp -d)
pf=
cleanup() {
  if [ -n "$pf" ]; then kill "$pf" 2>/dev/null || true; wait "$pf" 2>/dev/null || true; fi
  rm -rf "$work"
}
trap cleanup EXIT

# Port 0: kubectl picks a free local port and prints it.
"$KUBECTL" --kubeconfig "$KUBECONFIG" -n "$NAMESPACE" port-forward --address 127.0.0.1 \
  "svc/$SERVICE" ":$SERVICE_PORT" > "$work/port-forward.log" 2>&1 &
pf=$!
port=
for _ in $(seq 1 60); do
  port=$(sed -nE 's/^Forwarding from 127\.0\.0\.1:([0-9]+) .*/\1/p' "$work/port-forward.log" | head -n1)
  [ -n "$port" ] && break
  kill -0 "$pf" 2>/dev/null || { echo "ERROR: kubectl port-forward ended: $(cat "$work/port-forward.log")" >&2; exit 1; }
  sleep 1
done
[ -n "$port" ] || { echo "ERROR: kubectl port-forward printed no port" >&2; exit 1; }
base="http://127.0.0.1:$port/v2/$repo"

# reg METHOD URL [curl arguments]: the HTTP status on stdout, headers in
# $work/headers.
reg() {
  local method=$1 url=$2
  shift 2
  if [ "$method" = HEAD ]; then set -- -I "$@"; else set -- -X "$method" "$@"; fi
  curl -sS --max-time 300 -o "$work/body" -D "$work/headers" -w '%{http_code}' \
    -K <(printf 'user = "%s:%s"\n' "$REGISTRY_USER" "$password") "$@" "$url"
}
manifest_type=application/vnd.oci.image.manifest.v1+json

# exists WHAT URL: 0 if the registry has it, 1 if not; any other answer
# (401: the account or its password is wrong) stops the run.
exists() {
  local code
  code=$(reg HEAD "$2" -H "Accept: $manifest_type")
  case $code in
    200) return 0 ;;
    404) return 1 ;;
    *) echo "ERROR: HEAD of $1 answered $code" >&2; exit 1 ;;
  esac
}

case $mode in
  check)
    if exists "manifest $digest" "$base/manifests/$digest"; then echo present; else echo missing; fi
    ;;
  push)
    tag=$4 layout=$5
    shift 5
    for blob in "$@"; do
      file="$layout/blobs/sha256/${blob#sha256:}"
      [ -f "$file" ] || { echo "ERROR: blob $blob is not in the layout" >&2; exit 1; }
      if exists "blob $blob" "$base/blobs/$blob"; then
        echo "blob $blob: present"
        continue
      fi
      # A monolithic upload: one POST with the digest and the content.
      code=$(reg POST "$base/blobs/uploads/?digest=$blob" -H 'Content-Type: application/octet-stream' \
        --data-binary @"$file")
      [ "$code" = 201 ] || { echo "ERROR: upload of $blob answered $code: $(head -c 300 "$work/body")" >&2; exit 1; }
      echo "blob $blob: uploaded"
    done
    file="$layout/blobs/sha256/${digest#sha256:}"
    code=$(reg PUT "$base/manifests/$tag" -H "Content-Type: $manifest_type" --data-binary @"$file")
    [ "$code" = 201 ] || { echo "ERROR: manifest $tag answered $code: $(head -c 300 "$work/body")" >&2; exit 1; }
    got=$(tr -d '\r' < "$work/headers" | sed -nE 's/^[Dd]ocker-[Cc]ontent-[Dd]igest: *(sha256:[0-9a-f]{64}).*/\1/p' | head -n1)
    [ "$got" = "$digest" ] || { echo "ERROR: the registry stored $tag as ${got:-nothing}, not $digest" >&2; exit 1; }
    echo "manifest $digest: pushed as $tag"
    ;;
  *)
    echo "usage: registry.sh check|push ..." >&2
    exit 2
    ;;
esac
