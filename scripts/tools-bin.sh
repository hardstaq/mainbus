#!/usr/bin/env bash
# The directory of one release's pinned workstation tools (sops, age,
# kubectl, the Rust toolchain and the others of release.toolchain.workstation):
# ~/.cache/mainbus/bin/<release>, filled by mainbus tools
# (ansible/roles/workstation_tools; mainbus_bin_dir in
# ansible/inventory/group_vars/all.yml is the same path). One directory per
# release, so an environment on an older release keeps its own kubectl and
# sops while another runs a newer one, and two runs never relink each
# other's tools.
#
#   scripts/tools-bin.sh <environment>   that environment's release (environment.yml,
#                                        found by the resolver, whose bin_dir is this)
#   scripts/tools-bin.sh                 the newest release file under releases/,
#                                        what mainbus lint, mainbus test and Rust use
#
# Prints the path whether or not mainbus tools has filled it. The one place
# the CLI, bin/mainbus and the scripts find the tools.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ $# -gt 0 ]]; then
  # The environment's release, wherever its repository is (the resolver,
  # scripts/mainbus_locate.py; bin/mainbus locate).
  release=$(uv run --quiet --project="$ROOT" python -I "$ROOT/scripts/mainbus_locate.py" locate "$1" --field release) \
    || { echo "tools-bin: no environment $1" >&2; exit 1; }
else
  # Semantic order: a prerelease (v0.2.0-rc.1) before its release (v0.2.0),
  # which sort -V puts first only with the hyphen read as a tilde.
  release=$(find "$ROOT/releases" -maxdepth 1 -name 'v*.yaml' -printf '%f\n' | sed 's/\.yaml$//; s/-/~/' \
    | sort -V | tail -n 1 | sed 's/~/-/')
fi
if [[ ! $release =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?$ ]]; then
  echo "tools-bin: no release ${1:+for environment $1 }('$release')" >&2
  exit 1
fi
printf '%s/.cache/mainbus/bin/%s\n' "$HOME" "$release"
