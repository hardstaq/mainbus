#!/usr/bin/env bash
# Trusts the environment's CA (mainbus-ca) on this workstation, replacing any
# earlier one of that environment, so rebuilt environments never pile up old
# CAs; the CAs of other environments stay as they are, one each:
#
#   scripts/trust-ca.sh environment            (mainbus trust-ca -e ...)
#   scripts/trust-ca.sh --remove environment   (mainbus trust-ca-remove -e ...)
#   scripts/trust-ca.sh --list                 (mainbus trust-ca-list)
#
# - environments/<env>/.secrets/mainbus-ca.crt: the environment's root CA,
#   which env_secrets creates once and keeps outside the cluster (ADR-0030).
#   Read, never written here. Its name constraints are shown; a root without
#   them (made by an older version) is trusted with a warning, which says
#   how to replace it (ADR-0030, "Name constraints"). When the cluster
#   answers (environments/<env>/.secrets/kubeconfig: the VIP on libvirt, the
#   Load Balancer on Hetzner Cloud), its ca.crt in cert-manager/mainbus-ca is
#   compared with it, and a difference (mainbus up has not replaced the old CA
#   yet) is said; a cluster that does not answer is fine.
# - Your NSS database (~/.pki/nssdb), read by Chromium, Brave and Chrome,
#   which ignore the system store: every entry of this environment is
#   removed, under the current name "MainBus CA (<env>, <domain>)" (of any
#   domain: the environment's may have changed) and under the names this
#   script wrote before, "MainBus CA (<env>)" and "MainBus local CA
#   (<env>)"; then the current CA is added once as
#   "MainBus CA (<env>, <domain>)". The domain tells two environments of
#   one name apart in the browser's list (two workstations' registries,
#   a renamed one).
# - The system store (curl, Firefox on Arch): one file per environment with a
#   fixed name, mainbus-ca-<env>.crt, overwritten; needs sudo, and is
#   skipped with the command printed when sudo cannot run.
# - The leftover of the manual procedure (mainbus-ca.crt in the anchors) is
#   removed.
#
# Restart the browser afterwards: quit it completely, not just the window.
#
# --remove takes this environment's entries off this workstation, under every
# name above, and its anchor: for an environment that is gone, or that this
# workstation no longer uses. It needs no registry entry (an orphan has
# none) and touches nothing of the environment.
#
# --list shows every MainBus CA this workstation trusts, whose environment
# it is and whether it holds that environment's root, flags the orphans
# (trusted for an environment no registered repository has), and gives each
# environment's state, as bin/mainbus envs shows it in its CA column
# (scripts/mainbus_locate.py trust-list). It changes nothing and needs no
# sudo.
#
# The environment is always named: it changes this workstation, so never
# MAINBUS_ENV (`mainbus use`) nor a default.
#
# Overridable for tests: MAINBUS_SECRETS_DIR (bin/mainbus locate honours it),
# MAINBUS_TRUST_ANCHORS (the anchors directory).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NSSDB="sql:$HOME/.pki/nssdb"
ANCHORS="${MAINBUS_TRUST_ANCHORS:-/etc/ca-certificates/trust-source/anchors}"

if [[ ${1:-} == --list ]]; then
  [[ $# -eq 1 ]] || { echo "trust-ca --list takes no environment: mainbus trust-ca-list" >&2; exit 2; }
  exec uv run --quiet --project="$ROOT" python -I "$ROOT/scripts/mainbus_locate.py" trust-list
fi
mode=trust
if [[ ${1:-} == --remove ]]; then mode=remove; shift; fi
[[ -n ${1:-} && $# -eq 1 ]] || {
  if [[ $mode == remove ]]; then
    echo "trust-ca --remove needs the environment by name: mainbus trust-ca-remove -e <name>" >&2
  else
    echo "trust-ca needs the environment by name: mainbus trust-ca -e <name>" >&2
  fi
  exit 2
}

# Every NSS nickname of environment $1, under any name this script wrote.
# No database yet (no cert9.db) is an empty one.
env_nicknames() {
  [[ -f $HOME/.pki/nssdb/cert9.db ]] || return 0
  local all
  all=$(certutil -d "$NSSDB" -L) || { echo "certutil -d $NSSDB -L failed" >&2; return 1; }
  # Four header lines, then each nickname, padded, and its trust
  # attributes, one word (C,,).
  tail -n +5 <<<"$all" | sed -E 's/[[:space:]]+[^[:space:]]+[[:space:]]*$//' \
    | { grep -E "^MainBus (CA \\($1(, [^()]*)?\\)|local CA \\($1\\))\$" || true; }
}

# Removes every NSS entry of environment $1 (several can exist under one
# nickname), and says which. It also runs in a command substitution, which
# set -e does not reach: every failure returns.
remove_nicknames() {
  local nicks nick
  nicks=$(env_nicknames "$1") || return 1
  [[ -n $nicks ]] || return 0
  while IFS= read -r nick; do
    while certutil -d "$NSSDB" -L -n "$nick" >/dev/null 2>&1; do
      certutil -d "$NSSDB" -D -n "$nick" || return 1
    done
    echo "NSS: removed '$nick'."
  done <<<"$nicks"
}

# Runs function $1 (the system store's commands, through sudo) and says $3,
# or, where sudo cannot run, prints $2, the same commands to run by hand.
as_root() {
  if sudo -n true 2>/dev/null || [[ -t 0 ]]; then
    "$1"
    echo "System store: $3"
  else
    echo "System store skipped (no sudo here). Run:"
    echo "  $2"
  fi
}

need_certutil() {
  command -v certutil >/dev/null || { echo "certutil missing (Arch: nss package)" >&2; exit 1; }
}

if [[ $mode == remove ]]; then
  [[ ! -f $HOME/.pki/nssdb/cert9.db ]] || need_certutil
  # No resolver: an orphan is in no registry. Only the name's form is
  # checked, so the anchor's path stays in the anchors directory.
  ENV_NAME=$1
  [[ $ENV_NAME =~ ^[a-z0-9][a-z0-9-]*$ ]] || { echo "Not an environment name: '$ENV_NAME'" >&2; exit 2; }
  ANCHOR="$ANCHORS/mainbus-ca-$ENV_NAME.crt"
  removed=$(remove_nicknames "$ENV_NAME")
  echo "${removed:-NSS: no entry of $ENV_NAME.}"
  if [[ -e $ANCHOR ]]; then
    remove_anchor() { sudo rm -f "$ANCHOR"; sudo trust extract-compat; }
    as_root remove_anchor "sudo rm -f $(printf %q "$ANCHOR") && sudo trust extract-compat" "$ANCHOR removed."
  else
    echo "System store: no $ANCHOR."
  fi
  echo "Quit the browser completely and start it again, so it forgets the CA."
  exit 0
fi

need_certutil
# The environment through the resolver (bin/mainbus locate,
# scripts/mainbus_locate.py): its files may be in an environment repository
# outside this checkout.
located=$("$ROOT/bin/mainbus" locate "$1" --sh --live) || exit 2
eval "$located"
ENV_NAME=$locate_name
DOMAIN=$locate_domain
SECRETS=$locate_secrets_dir
CRT="$SECRETS/mainbus-ca.crt"
[[ -n $DOMAIN ]] \
  || { echo "Environment $ENV_NAME names no domain (mainbus_env.domain in its environment.yml)." >&2; exit 2; }
NICK="MainBus CA ($ENV_NAME, $DOMAIN)"
ANCHOR="$ANCHORS/mainbus-ca-$ENV_NAME.crt"
export KUBECONFIG="$SECRETS/kubeconfig"
# The pinned kubectl of the environment's release (the resolver's bin_dir).
KUBECTL="$locate_bin_dir/kubectl"

# 1. The root, from the workstation.
openssl x509 -in "$CRT" -noout >/dev/null 2>&1 \
  || { echo "No root CA at $CRT: run mainbus secrets-init -e $ENV_NAME (or restore it, https://docs.hardstaq.com/mainbus/operator-records.html)" >&2; exit 1; }
fp() { openssl x509 -noout -fingerprint -sha256 2>/dev/null; }
echo "CA: $(openssl x509 -in "$CRT" -noout -subject -fingerprint -sha256 | tr '\n' ' ')"
constraints="$(openssl x509 -in "$CRT" -noout -ext nameConstraints 2>/dev/null \
  | sed -n 's/^ *\(DNS:.*\)$/\1/p' | paste -sd ' ' || true)"
if [[ -n $constraints ]]; then
  echo "Name constraints: signs only for $constraints and the names under it, no IP address."
else
  cat <<EOF
WARNING: this root CA has no name constraints (an older version made it):
  whoever holds its key could sign a certificate for any name on the internet, and this
  workstation would accept it. Newer roots sign only for their environment's domain.
  It is trusted anyway; replace it at the next fresh install or domain change, or now
  (ADR-0030, "Name constraints"; https://docs.hardstaq.com/mainbus/operator-records.html#replacing-the-root-ca):
    mv $CRT $CRT.unconstrained
    mv $SECRETS/mainbus-ca.key.age $SECRETS/mainbus-ca.key.age.unconstrained
    bin/mainbus up $ENV_NAME -e env_secrets_allow_new_ca=true   (no -e on a fresh install)
    mainbus trust-ca -e $ENV_NAME
EOF
fi
if [[ -x $KUBECTL && -f $KUBECONFIG ]]; then
  cluster="$("$KUBECTL" --request-timeout=10s -n cert-manager get secret mainbus-ca \
    -o jsonpath='{.data.ca\.crt}' 2>/dev/null | base64 -d 2>/dev/null | fp || true)"
  if [[ -z $cluster ]]; then
    echo "Cluster not reachable or no mainbus-ca yet: trusting the root without comparing."
  elif [[ $cluster != "$(fp <"$CRT")" ]]; then
    echo "NOTE: the cluster still signs with another CA. Run mainbus up -e $ENV_NAME (ADR-0030, Migration);" \
      "until then its sites stay untrusted."
  fi
fi
umask 022

# 2. NSS: remove every entry of this environment, under any name, then add
# the current CA once.
mkdir -p "$HOME/.pki/nssdb"
remove_nicknames "$ENV_NAME" >/dev/null
certutil -d "$NSSDB" -A -t "C,," -n "$NICK" -i "$CRT"
# NSS files a certificate under the nickname its subject already has, if any.
certutil -d "$NSSDB" -L -n "$NICK" >/dev/null 2>&1 \
  || { echo "NSS kept this CA under another nickname: see certutil -d $NSSDB -L and remove that entry." >&2; exit 1; }
echo "NSS: one '$NICK' entry, the current CA."

# 3. System store, one fixed file per environment.
install_anchor() {
  sudo install -m 0644 "$CRT" "$ANCHOR"
  sudo rm -f "$ANCHORS/mainbus-ca.crt"
  sudo trust extract-compat
}
as_root install_anchor "sudo install -m 0644 $(printf %q "$CRT") $(printf %q "$ANCHOR")\
 && sudo rm -f $(printf %q "$ANCHORS/mainbus-ca.crt") && sudo trust extract-compat" \
  "$ANCHOR (overwritten), leftovers removed."

echo "Quit the browser completely and start it again."
echo "e.g.: pkill -x brave"
