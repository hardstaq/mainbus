#!/bin/bash
# Prints the sha256 of a libvirt volume, and nothing else:
#   volume-sha256.sh URI POOL VOLUME
# The pool directory is root 0711, so the file cannot be read in place.
# vol-download writes into a FIFO and sha256sum reads the other end: no copy
# on disk, no sudo. Not /dev/stdout: virsh appends a newline there.
# Any virsh failure exits non-zero before a digest is printed, so a partial
# stream never counts as a match or a mismatch.
set -euo pipefail

uri=$1 pool=$2 volume=$3
tmp=$(mktemp -d)
reader=
# The reader blocks opening the FIFO if virsh fails before writing to it.
trap '[ -z "$reader" ] || kill "$reader" 2>/dev/null || true; rm -rf "$tmp"' EXIT
mkfifo "$tmp/volume"
sha256sum <"$tmp/volume" >"$tmp/sum" &
reader=$!
virsh --connect "$uri" vol-download --pool "$pool" "$volume" "$tmp/volume"
wait "$reader"
reader=
cut -d' ' -f1 "$tmp/sum"
