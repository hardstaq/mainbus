#!/usr/bin/env bash
# One-time preparation of an Arch Linux workstation as the MainBus local
# hypervisor. Run once, with sudo:
#
#   sudo scripts/prepare-workstation.sh
#
# then log out and back in so the libvirt group applies.
#
# What it changes, and nothing else:
#   1. installs QEMU, libvirt and dnsmasq, and the compiler libvirt-python
#      builds with (pacman --needed: no reinstall); vim, only if none of
#      nvim, vim and vi is installed (the secret targets' editor);
#   2. enables the libvirt daemon;
#   3. adds the invoking user to the libvirt group;
#   4. if ufw is active, allows traffic on the bridges of the libvirt
#      environments only (each environment.yml's libvirt.network.bridge,
#      virbr-mainbus for local): DHCP and DNS to the host, forwarding for
#      NAT, and the environment's alerts port (alerting.webhook.port, TCP
#      9095 for local's alerts to an alert relay,
#      https://docs.hardstaq.com/mainbus/alerts.html);
#   5. installs a libvirt network hook (scripts/libvirt-network-hook.sh) so
#      that, whenever a network MainBus defined starts, systemd-resolved
#      sends that environment's domain (and only it) to the network's
#      dnsmasq, on its bridge. Other DNS is untouched.
#
# It does not touch the existing network configuration, other bridges or any
# existing ufw rule. The networks themselves (local's 10.77.0.0/24 on
# virbr-mainbus) are created later by `mainbus up`, through libvirt. Run it
# again after adding a libvirt environment, for its ufw rules; the hook
# serves it already.
#
#   scripts/prepare-workstation.sh --bridges [<environments directory>]
#
# only prints the bridge and alerts port of each libvirt environment, as
# step 4 reads them (default: the environments/ of every environment
# repository in the user's registry, ~/.config/mainbus/repos, as `mainbus
# repo add` writes it; the code checkout holds none, ADR-0040), and changes
# nothing; no sudo needed.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
TARGET_USER="${SUDO_USER:-}"

# Prints "<bridge> <alerts port>" for each libvirt environment in the
# environments directory ($1): libvirt.network.bridge and
# alerting.webhook.port of its environment.yml, "-" without a port. A small
# reader of that file's plain YAML (no YAML library is installed when this
# runs): keys by their indentation; comments, list items and the lines of
# multi-line values never form the two keys' paths.
libvirt_bridges() {
  local f
  for f in "$1"/*/inventory/environment.yml; do
    [[ -f $f ]] || continue
    awk '
      /^[[:space:]]*(#|-|$)/ { next }
      {
        line = $0; sub(/[[:space:]]+#.*$/, "", line)
        if (line !~ /^ *[A-Za-z0-9_.-]+:([[:space:]]|$)/) next
        match(line, /^ */); ind = RLENGTH
        key = line; sub(/^ */, "", key); sub(/:.*$/, "", key)
        val = line; sub(/^[^:]*:[[:space:]]*/, "", val); gsub(/^["\047]|["\047]$/, "", val)
        while (n > 0 && ind <= depth[n]) n--
        n++; depth[n] = ind; path[n] = key
        p = path[1]; for (i = 2; i <= n; i++) p = p "." path[i]
        if (p == "all.vars.mainbus_env.libvirt.network.bridge") bridge = val
        if (p == "all.vars.mainbus_env.alerting.webhook.port") port = val
      }
      END { if (bridge != "") print bridge, (port != "" ? port : "-") }' "$f"
  done | sort -u
}

# The environments/ of each repository in the registry of the user this
# prepares (the invoking user under sudo): one absolute path per line,
# comments and blank lines skipped, as scripts/mainbus_locate.py reads it.
registry_environments() {
  local home file line
  home=$(getent passwd "${TARGET_USER:-$(id -un)}" | cut -d: -f6)
  file="$home/.config/mainbus/repos"
  [[ -f $file ]] || return 0
  while IFS= read -r line; do
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -n $line && $line != \#* && $line == /* ]] || continue
    echo "${line%/}/environments"
  done <"$file"
}

all_bridges() {
  local d
  while IFS= read -r d; do libvirt_bridges "$d"; done < <(registry_environments) | sort -u
}

if [[ ${1:-} == --bridges ]]; then
  if [[ -n ${2:-} ]]; then libvirt_bridges "$2"; else all_bridges; fi
  exit 0
fi

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo $0" >&2
  exit 1
fi
if [[ -z "$TARGET_USER" || "$TARGET_USER" == root ]]; then
  echo "Run through sudo from your normal user, so it can be added to the libvirt group." >&2
  exit 1
fi
if ! command -v pacman >/dev/null; then
  echo "This script is for Arch Linux (pacman). Prepare other hosts by hand; see https://docs.hardstaq.com/mainbus/local-environment.html." >&2
  exit 1
fi

echo "==> Packages"
# qemu-base: KVM without the GUI frontends. dnsmasq: DHCP and DNS for the
# libvirt network. nftables: libvirt's NAT backend. gcc and pkgconf: `mainbus
# deps` builds libvirt-python, which PyPI ships as source only, against the
# libvirt headers (it calls pkg-config to find them).
pacman -S --needed --noconfirm qemu-base libvirt dnsmasq nftables gcc pkgconf

# The secret targets (mainbus secret-new, secret-edit) edit only in nvim, vim or
# vi, whatever EDITOR says (https://docs.hardstaq.com/mainbus/secrets.html).
# Installed only if none of the three is there, so a machine with nvim gets
# nothing new.
if ! command -v nvim >/dev/null && ! command -v vim >/dev/null && ! command -v vi >/dev/null; then
  pacman -S --needed --noconfirm vim
fi

echo "==> libvirt daemon"
systemctl enable --now libvirtd.service

echo "==> Group membership for $TARGET_USER"
usermod -aG libvirt "$TARGET_USER"

if command -v ufw >/dev/null && ufw status | grep -q '^Status: active'; then
  bridges=$(all_bridges)
  if [[ -z $bridges ]]; then
    echo "==> ufw is active, but no libvirt environment of a registered repository names a bridge (mainbus repo add <path>): no ufw rule added" >&2
  fi
  # ufw's forward policy drops routed traffic, which would cut the VMs off
  # from the internet. These rules are scoped to the environments' bridges;
  # ufw skips a rule it already has.
  while read -r bridge port; do
    [[ -n $bridge ]] || continue
    echo "==> ufw is active: allowing the MainBus bridge $bridge"
    ufw allow in on "$bridge" to any port 67 proto udp comment 'mainbus dhcp'
    ufw allow in on "$bridge" to any port 53 comment 'mainbus dns'
    ufw route allow in on "$bridge" comment 'mainbus nat out'
    ufw route allow out on "$bridge" comment 'mainbus nat return'
    # The lab's alerts: Alertmanager posts to an alert relay on the gateway
    # (environment.yml alerting.webhook,
    # https://docs.hardstaq.com/mainbus/alerts.html).
    if [[ $port != - ]]; then
      ufw allow in on "$bridge" to any port "$port" proto tcp comment 'mainbus alerts to the alert relay'
    fi
  done <<< "$bridges"
  ufw reload
fi

if command -v resolvectl >/dev/null; then
  echo "==> DNS for each MainBus network's domain via its dnsmasq (libvirt hook)"
  install -d -m 0755 /etc/libvirt/hooks/network.d
  install -m 0755 "$ROOT/scripts/libvirt-network-hook.sh" /etc/libvirt/hooks/network.d/mainbus-dns
  # libvirt reads hooks when the daemon starts.
  systemctl restart libvirtd.service
fi

cat <<EOF

Done. Next:
  1. Log out and back in (or reboot) so '$TARGET_USER' is in the libvirt group.
  2. From the repository: mainbus deps && mainbus up
EOF
