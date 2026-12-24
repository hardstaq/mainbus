#!/usr/bin/env bash
# scripts/image-builder.sh NAME IMAGE: makes sure the buildx builder NAME
# exists, with the docker-container driver, running the BuildKit image IMAGE
# (the release file's toolchain.buildkit.image, through the CLI's
# BUILDKIT_IMAGE, cli/src/targets/image.rs). mainbus image and mainbus image-oci run it before every build.
#
# Why: the image's digest depends on BuildKit, not only on the sources and
# the base images. BuildKit gzips each layer itself, and two versions give
# other bytes for the same files (docker 29.7.2 and 29.9.2's built-in
# BuildKit built two digests from one commit). A builder of our own, pinned
# by digest, keeps docker upgrades on the workstation or in CI out of it.
#
# Idempotent: a builder already running IMAGE is left alone; one running
# another image (or none) is removed, with its build cache, and created
# again. It is never made the default builder (no --use), so plain
# `docker build` on the machine is untouched.
set -euo pipefail

name=${1:?usage: image-builder.sh NAME IMAGE}
image=${2:?usage: image-builder.sh NAME IMAGE}

if info=$(docker buildx inspect "$name" 2>/dev/null); then
  current=$(sed -n 's/^Driver Options: *image="\(.*\)"$/\1/p' <<<"$info")
  [[ $current == "$image" ]] && exit 0
  echo "image-builder: $name runs ${current:-no pinned image}, not $image: creating it again" >&2
  docker buildx rm "$name"
fi
docker buildx create --name "$name" --driver docker-container --driver-opt "image=$image" --bootstrap
