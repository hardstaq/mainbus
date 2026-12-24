#!/usr/bin/env bash
# The documentation site's pages against this checkout, before a release
# rather than after it: with MAINBUS_DOCS_DIR naming a checkout of the
# documentation repository, its own checks (scripts/check.py) run with
# CODE_DIR set to this checkout over a fresh build of its pages in a
# temporary directory (the checkout is not written to), and the CLI's drift
# test reads its pages' sources (MAINBUS_DOCS_SRC): every docs URL the code
# prints, the alerts catalog, the hostnames, kubelogin, the examples E1 to
# E7, the restore procedure, and every mainbus command the pages show.
# Without MAINBUS_DOCS_DIR the suite is skipped, and says so; with
# MAINBUS_DOCS_REQUIRED=1 (a CI job that checks the documentation out) it
# fails instead, so a checkout that did not happen is red, not green.
set -euo pipefail
root=${1:?the checkout, as tests/suites.toml passes it}
site=${MAINBUS_DOCS_DIR:-}
if [[ -z $site && ${MAINBUS_DOCS_REQUIRED:-} == 1 ]]; then
  echo "FAIL MAINBUS_DOCS_DIR is not set and MAINBUS_DOCS_REQUIRED=1: the documentation's checkout is missing"
  exit 1
fi
if [[ -z $site ]]; then
  echo "skip docs_pages: MAINBUS_DOCS_DIR is not set (a checkout of the documentation repository)"
  exit 0
fi
if [[ ! -f $site/scripts/check.py || ! -f $site/src/SUMMARY.md || ! -f $site/book.toml ]]; then
  echo "FAIL MAINBUS_DOCS_DIR=$site is not a checkout of the documentation (scripts/check.py, src/SUMMARY.md, book.toml)"
  exit 1
fi
if ! command -v mdbook >/dev/null; then
  echo "FAIL mdbook is not on PATH: the pages are built to check their links and anchors"
  exit 1
fi
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cp -r "$site/src" "$site/scripts" "$site/book.toml" "$tmp/"
# The theme (book.toml's additional-css and favicons), when the site has one.
if [[ -d $site/theme ]]; then cp -r "$site/theme" "$tmp/"; fi
mdbook build "$tmp" >/dev/null
CODE_DIR=$root python3 "$tmp/scripts/check.py"
bin=${MAINBUS_BIN:?MAINBUS_BIN is set by mainbus test}
cd "$root/cli"
MAINBUS_DOCS_SRC="$site/src" CARGO_HOME="$HOME/.cache/mainbus/cargo" RUSTC="$bin/rustc" RUSTDOC="$bin/rustdoc" \
  PATH="$bin:$PATH" CARGO_TERM_COLOR=never "$bin/cargo" test --locked --test drift
