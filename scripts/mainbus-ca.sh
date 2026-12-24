#!/usr/bin/env bash
# The environment's private CA, on the workstation (ADR-0030,
# platform/mainbus-ca/README.md): a root kept outside the cluster and the
# intermediate that cert-manager signs with in the cluster.
#
#   scripts/mainbus-ca.sh root <env>          create the root once; check it
#   scripts/mainbus-ca.sh check <env>         is the cluster's intermediate good?
#   scripts/mainbus-ca.sh intermediate <env>  a new intermediate, as a Secret
#
# Files, in the environment's .secrets (gitignored; MAINBUS_SECRETS_DIR, which
# mainbus up sets to mainbus_secrets_dir, else bin/mainbus locate):
#   mainbus-ca.crt      the root certificate, public; what clients trust
#   mainbus-ca.key.age  the root key, encrypted to the environment's age key
#                       (age.key, the one SOPS uses). Irreplaceable: back it
#                       up with age.key
#                       (https://docs.hardstaq.com/mainbus/operator-records.html).
#
# The root key is never written to disk in clear: it is created in this
# process's memory and goes to disk only through `age -e`; to sign, `age -d`
# decrypts it into a pipe that openssl reads (process substitution, /dev/fd).
# The intermediate key is created the same way and leaves only on stdout,
# inside the Secret manifest, which the caller pipes to kubectl. No here-doc
# or here-string carries a key (bash may back those with a temporary file),
# and openssl writes no serial file (-set_serial).
#
# Name constraints (ADR-0030, "Name constraints"): the
# root and the intermediate carry a critical nameConstraints extension:
# permitted DNS <domain>, which RFC 5280 reads as the domain and every name
# under it, and excluded every IPv4 and IPv6 address. Everything the
# platform signs is a DNS name under <domain> (platform/mainbus-ca/README.md,
# "What it signs"), so a client that trusts this root trusts it for that
# domain only, not for any name on the internet. The domain is
# MAINBUS_DOMAIN, required by every command (mainbus_ca_script_env).
#
# root: with no mainbus-ca.key.age, creates both files (ECDSA P-256, 10
# years, CA:true, the name constraints). With one, checks that
# mainbus-ca.crt is there and is the certificate of that key. Prints
# "created", "unchanged", or "unchanged, no name constraints" for a root
# made before them, which is kept: a root is never replaced silently
# (ADR-0030). A root constrained to another domain than MAINBUS_DOMAIN is
# refused by every command: it could sign nothing the installation serves.
# Whether a new root may be created at all is env_secrets' decision
# (tasks/records.yml), taken before this runs.
#
# check: reads the cluster's Secret cert-manager/mainbus-ca on stdin as
# "<tls.crt base64> <ca.crt base64>" (either may be empty) and prints
# "current", or "renew: <reason>" when the intermediate is missing, does not
# chain to this root, is not followed by the root, carries another ca.crt,
# is not name-constrained to MAINBUS_DOMAIN (made before the constraints,
# or for another domain), or has less than MAINBUS_CA_RENEW_DAYS (90) days
# left.
#
# intermediate: prints a Secret cert-manager/mainbus-ca of type
# kubernetes.io/tls: tls.crt the new intermediate (ECDSA P-256, 1 year,
# CA:true, pathlen 0, the name constraints) followed by the root, tls.key
# its key, ca.crt the root. Constrained under a root without constraints
# too, so the one CA key in the cluster signs only for <domain>.
#
# Overridable for tests: MAINBUS_SECRETS_DIR, AGE, AGE_KEYGEN, OPENSSL.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cmd="${1:-}" env="${2:-}"
if [[ -z $cmd || -z $env ]]; then
  sed -n '6,8p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
fi
if [[ -n ${MAINBUS_SECRETS_DIR:-} ]]; then
  SECRETS=$MAINBUS_SECRETS_DIR
else
  SECRETS=$("$ROOT/bin/mainbus" locate "$env" --field secrets_dir) || exit 2
fi
# The pinned age of the environment's release (scripts/tools-bin.sh, through
# the resolver), unless AGE and AGE_KEYGEN are given (env_secrets gives
# mainbus_bin_dir's): then nothing else runs, so TMPDIR stays untouched.
BIN=""
if [[ -z ${AGE:-} || -z ${AGE_KEYGEN:-} ]]; then
  BIN="$("$ROOT/scripts/tools-bin.sh" "$env" 2>/dev/null || true)"
fi
AGE="${AGE:-$BIN/age}"
AGE_KEYGEN="${AGE_KEYGEN:-$BIN/age-keygen}"
OPENSSL="${OPENSSL:-openssl}"
AGE_KEY="$SECRETS/age.key"
CRT="$SECRETS/mainbus-ca.crt"
KEY="$SECRETS/mainbus-ca.key.age"
RENEW_DAYS="${MAINBUS_CA_RENEW_DAYS:-90}"
DOMAIN="${MAINBUS_DOMAIN:-}"
# Marks a root made here; env_secrets' records check tells it from the copy
# of the old in-cluster CA that `mainbus trust-ca` used to write to the same
# file (ADR-0030, "Migration").
ROOT_OU="Root CA outside the cluster"

die() { echo "mainbus-ca: $*" >&2; exit 1; }

command -v "$OPENSSL" >/dev/null || die "openssl is missing on this workstation"
[[ -x $AGE && -x $AGE_KEYGEN ]] || die "no pinned age in $BIN: run mainbus tools"
[[ -f $AGE_KEY ]] || die "no age key at $AGE_KEY: run mainbus secrets-init first"
# Lower case, two labels at least: it goes into an openssl config.
[[ $DOMAIN =~ ^([a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\.)+[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$ ]] \
  || die "MAINBUS_DOMAIN is '$DOMAIN', not a domain such as local.mainbus.test (the environment's domain)"

# The root key, decrypted to stdout. Only ever read through a pipe.
root_key() { "$AGE" -d -i "$AGE_KEY" "$KEY"; }

new_key() { "$OPENSSL" genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256; }

serial() { printf '0x%s' "$("$OPENSSL" rand -hex 16)"; }

# The extensions of a CA certificate, as an openssl config on a pipe. An IP
# constraint is an address and a mask of the same family: all of IPv4, all
# of IPv6.
ca_config() {
  printf '[req]\ndistinguished_name = dn\n[dn]\n[ca]\n'
  printf 'basicConstraints = critical,CA:true%s\n' "$1"
  printf 'keyUsage = critical,keyCertSign,cRLSign\n'
  printf 'subjectKeyIdentifier = hash\n'
  printf 'nameConstraints = critical,permitted;DNS:%s,excluded;IP:0.0.0.0/0.0.0.0,excluded;IP:::/::\n' "$DOMAIN"
  [[ -z ${2:-} ]] || printf 'authorityKeyIdentifier = keyid:always\n'
}

# The name constraints of the certificate on stdin, on one line:
# "<critical|noncritical> permitted=<names> excluded=<names>", the names
# comma separated as openssl prints them; nothing when it has none.
constraints() {
  "$OPENSSL" x509 -noout -ext nameConstraints 2>/dev/null | awk '
    /Name Constraints/ { c = ($0 ~ /critical/) ? "critical" : "noncritical"; next }
    /^ *Permitted:/ { s = "permitted"; next }
    /^ *Excluded:/ { s = "excluded"; next }
    NF { gsub(/^ +| +$/, ""); v[s] = v[s] (v[s] == "" ? "" : ",") $0 }
    END { if (c != "") printf "%s permitted=%s excluded=%s\n", c, v["permitted"], v["excluded"] }'
}

# Whether the certificate on stdin carries exactly ca_config's constraints
# for DOMAIN. openssl prints IPv6 at length or compressed, by version; both
# are all zeros.
constrained_to_domain() {
  local want="^critical permitted=DNS:${DOMAIN//./\\.} excluded=IP:0\\.0\\.0\\.0/0\\.0\\.0\\.0,IP:[0:]+/[0:]+\$"
  [[ "$(constraints)" =~ $want ]]
}

fingerprint() { "$OPENSSL" x509 -noout -fingerprint -sha256 2>/dev/null; }

check_root() {
  [[ -f $CRT ]] || die "$KEY is there but the root certificate $CRT is missing. Restore it from your
backup, or from the cluster while it runs:
  kubectl -n cert-manager get secret mainbus-ca -o jsonpath='{.data.ca\\.crt}' | base64 -d > $CRT
(https://docs.hardstaq.com/mainbus/operator-records.html). Nothing was changed."
  "$OPENSSL" x509 -in "$CRT" -noout -subject 2>/dev/null | grep -q "OU *= *$ROOT_OU" \
    || die "$CRT is not a root made by this script, but $KEY is there. Restore both from the same backup."
  cmp -s <(root_key | "$OPENSSL" pkey -pubout) <("$OPENSSL" x509 -in "$CRT" -noout -pubkey) \
    || die "$CRT is not the certificate of the key in $KEY (or age.key cannot decrypt it). Restore both
from the same backup (https://docs.hardstaq.com/mainbus/operator-records.html)."
  local have
  have="$(constraints <"$CRT")"
  [[ -z $have ]] || constrained_to_domain <"$CRT" \
    || die "$CRT is constrained to other names than $DOMAIN ($have), so it can sign nothing
this installation serves. A root is never replaced silently: if the domain changed on purpose,
replace the root (ADR-0030, \"Name constraints\"). Nothing was changed."
}

case "$cmd" in
  root)
    if [[ -f $KEY ]]; then
      check_root
      if [[ -z "$(constraints <"$CRT")" ]]; then
        echo "unchanged, no name constraints"
      else
        echo unchanged
      fi
      exit 0
    fi
    recipient="$("$AGE_KEYGEN" -y "$AGE_KEY")"
    key="$(new_key)"
    # Both to temporary names, then renamed: an interrupted run leaves no
    # half pair under the real names.
    printf '%s\n' "$key" | "$AGE" -e -a -r "$recipient" -o "$KEY.new"
    "$OPENSSL" req -new -x509 -key <(printf '%s\n' "$key") -sha256 -days 3650 -set_serial "$(serial)" \
      -subj "/O=MainBus/OU=$ROOT_OU/CN=MainBus $env root CA" \
      -config <(ca_config "") -extensions ca -out "$CRT.new"
    unset key
    chmod 0600 "$KEY.new"
    chmod 0644 "$CRT.new"
    mv -f "$CRT.new" "$CRT"
    mv -f "$KEY.new" "$KEY"
    echo created
    ;;

  check)
    check_root
    read -r tls_b64 ca_b64 || true
    tls="$(printf '%s' "${tls_b64:-}" | base64 -d 2>/dev/null || true)"
    ca="$(printf '%s' "${ca_b64:-}" | base64 -d 2>/dev/null || true)"
    if [[ -z $tls ]]; then
      echo "renew: the cluster has no intermediate yet"
      exit 0
    fi
    # The certificates of tls.crt, one per line as single-line base64.
    mapfile -t chain < <(printf '%s\n' "$tls" | awk '/-----BEGIN CERTIFICATE-----/{c=""; next}
      /-----END CERTIFICATE-----/{print c; next} {c = c $0}')
    pem() { printf -- '-----BEGIN CERTIFICATE-----\n%s\n-----END CERTIFICATE-----\n' "$1" | fold -w 64; }
    root_fp="$(fingerprint <"$CRT")"
    if [[ ${#chain[@]} -ne 2 ]] || [[ "$(pem "${chain[1]}" | fingerprint)" != "$root_fp" ]]; then
      echo "renew: tls.crt is not the intermediate followed by this root"
    elif [[ "$(printf '%s\n' "$ca" | fingerprint)" != "$root_fp" ]]; then
      echo "renew: ca.crt is not this root"
    elif ! "$OPENSSL" verify -x509_strict -CAfile "$CRT" <(pem "${chain[0]}") >/dev/null 2>&1; then
      echo "renew: the intermediate does not chain to this root"
    elif ! pem "${chain[0]}" | "$OPENSSL" x509 -noout -ext basicConstraints 2>/dev/null \
        | grep -q 'CA:TRUE, pathlen:0'; then
      echo "renew: the intermediate is not a CA with pathlen 0"
    elif ! pem "${chain[0]}" | constrained_to_domain; then
      echo "renew: the intermediate is not name-constrained to $DOMAIN"
    elif ! pem "${chain[0]}" | "$OPENSSL" x509 -noout -checkend $((RENEW_DAYS * 86400)) >/dev/null; then
      echo "renew: the intermediate expires within $RENEW_DAYS days"
    else
      echo current
    fi
    ;;

  intermediate)
    check_root
    key="$(new_key)"
    crt="$("$OPENSSL" req -new -x509 -key <(printf '%s\n' "$key") -sha256 -days 365 -set_serial "$(serial)" \
      -subj "/O=MainBus/CN=MainBus $env intermediate CA" \
      -CA "$CRT" -CAkey <(root_key) -config <(ca_config ",pathlen:0" aki) -extensions ca)"
    "$OPENSSL" verify -x509_strict -CAfile "$CRT" <(printf '%s\n' "$crt") >/dev/null \
      || die "the new intermediate does not verify against $CRT"
    b64() { base64 -w0; }
    # The fao label: cert-manager caches only labelled Secrets in full, and
    # reads unlabelled ones from the API on every use.
    printf '%s\n' \
      'apiVersion: v1' 'kind: Secret' 'type: kubernetes.io/tls' 'metadata:' '  name: mainbus-ca' \
      '  namespace: cert-manager' '  labels:' '    app.kubernetes.io/managed-by: mainbus' \
      '    controller.cert-manager.io/fao: "true"' \
      '  annotations:' \
      '    mainbus.hardstaq.com/source: "scripts/mainbus-ca.sh on the workstation (ADR-0030); mainbus up renews it"' \
      'data:'
    printf '  tls.crt: %s\n' "$(printf '%s\n%s\n' "$crt" "$(cat "$CRT")" | b64)"
    printf '  tls.key: %s\n' "$(printf '%s\n' "$key" | b64)"
    printf '  ca.crt: %s\n' "$(b64 <"$CRT")"
    unset key
    ;;

  *)
    die "unknown command: $cmd"
    ;;
esac
