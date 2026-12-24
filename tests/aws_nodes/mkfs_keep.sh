#!/usr/bin/env bash
# The workstation's mkfs.ext4 for tests/aws_nodes: runs the real one, then
# keeps a copy of each seed it built in STUB_SEED_DIR (seed-<n>.img) for the
# test to open (the role deletes its own directory). -V passes through.
set -euo pipefail

if [ "${1-}" = -V ]; then
  exec mkfs.ext4 -V
fi
mkfs.ext4 "$@"
args=("$@")
image=${args[$((${#args[@]} - 2))]}
n=$(find "$STUB_SEED_DIR" -maxdepth 1 -name 'seed-*.img' | wc -l)
cp -- "$image" "$STUB_SEED_DIR/seed-$n.img"
