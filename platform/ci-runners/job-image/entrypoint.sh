#!/bin/sh
# The CI job image's entrypoint (Dockerfile): forgejo-runner with its
# arguments, after mainbus-ca is added to what the job trusts. The job pod
# mounts mainbus-ca's certificate at /run/mainbus-ca/ca.crt: Forgejo, its
# registry and every int.<domain> name are signed by it. git, curl and Go
# read SSL_CERT_FILE or their own variable, Node.js adds
# NODE_EXTRA_CA_CERTS to its own roots; the runner passes its environment
# on to the job's steps (the host executor).
set -eu
ca=/run/mainbus-ca/ca.crt
if [ -s "$ca" ]; then
  bundle=/tmp/ci-ca-bundle.pem
  cat /etc/ssl/certs/ca-certificates.crt "$ca" > "$bundle"
  export SSL_CERT_FILE="$bundle" GIT_SSL_CAINFO="$bundle" CURL_CA_BUNDLE="$bundle"
  export REQUESTS_CA_BUNDLE="$bundle" NODE_EXTRA_CA_CERTS="$ca"
fi
exec forgejo-runner "$@"
