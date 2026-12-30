#!/usr/bin/env bash
# Installs the Ansible collections of requirements.yml into .collections, for
# mainbus deps, lint and test and for bin/mainbus on a new workstation. It
# leaves a copy of requirements.yml there when all of them are in, and does
# nothing, network included, while that copy equals the file.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
stamp=.collections/requirements.yml

installed() {
  cmp -s requirements.yml "$stamp" || return 1
  local name
  while read -r name; do
    [[ -f .collections/ansible_collections/${name/.//}/MANIFEST.json ]] || return 1
  done < <(sed -n 's/^  - name: //p' requirements.yml)
}

installed && exit 0
# One installation at a time (mainbus lint beside mainbus test): the second
# waits and then finds them there.
mkdir -p .collections
exec 9> .collections/.lock
flock 9
installed && exit 0
rm -f "$stamp"
# --force: a collection already there may be of another commit. --no-deps:
# resolving dependencies asks galaxy.ansible.com; requirements.yml names all.
GIT_TERMINAL_PROMPT=0 uv run ansible-galaxy collection install -r requirements.yml -p .collections --no-deps --force
cp requirements.yml "$stamp"
