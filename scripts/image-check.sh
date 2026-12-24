#!/usr/bin/env bash
# mainbus image-check: builds MainBus's own image (bin/mainbus image-oci,
# in the builder pinned to the release file's BuildKit, so CI builds the
# digest a workstation builds) and checks that it is the digest the release in the
# making pins (mainbus.digest); then the same for the CI job image (bin/mainbus
# image-oci --ci-job, platform/ci-runners/job-image; ci_runners.job_image.digest,
# platform/ci-runners), where the release pins one. mainbus test cannot build; without this a change to rust/
# (sources, Cargo.toml, Cargo.lock) or the Dockerfile (a Dependabot bump of a base image)
# passes CI with a stale pin, and only mainbus up refuses it, when it
# will not push a build with another digest (ansible/roles/mainbus_image).
#
# The release in the making is the one file of releases/ whose
# mainbus.version is the Dockerfile's ARG VERSION (the version the build
# writes into the binaries), and it must be a draft. A certified one is
# accepted only until its tag vX.Y.Z is cut, and at the commit the tag
# names: after that, the next change starts the next release's draft file
# and moves ARG VERSION to its mainbus.version
# (https://docs.hardstaq.com/mainbus/releasing.html). Every other release
# is not built again, since the sources have moved on: an environment on
# it runs the code at its tag, which builds the digest the tag recorded.
# So its mainbus.digest only has to be unchanged since its tag; a release
# without a tag (never cut) is skipped. Without the tags in the clone (a
# shallow checkout) every other release is skipped: CI checks out with
# fetch-depth: 0.
#
# Needs docker with buildx. Builds once, prints both digests on a mismatch.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

mapfile -t versions < <(sed -n 's/^ARG VERSION=//p' Dockerfile)
if [[ ${#versions[@]} -ne 1 ]]; then
  echo "image-check: the Dockerfile must have exactly one ARG VERSION= line, it has ${#versions[@]}" >&2
  exit 1
fi

# One line per release file, ok, skip or FAIL, and for the release in the
# making, when it may be built, "pin <file> <digest>".
plan=$(uv run --quiet python - "${versions[0]}" <<'EOF'
import pathlib, subprocess, sys, yaml

version = sys.argv[1]


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def mainbus(text):
    data = yaml.safe_load(text)
    return (data.get("mainbus") or {}) if isinstance(data, dict) else {}


def ci_job(text):
    data = yaml.safe_load(text)
    ci = (data.get("ci_runners") or {}) if isinstance(data, dict) else {}
    return ci.get("job_image") or {}


def tag_commit(tag):
    r = git("rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}")
    return r.stdout.strip() if r.returncode == 0 else None


files = sorted(pathlib.Path("releases").glob("v*.yaml"))
making = [f for f in files if mainbus(f.read_text()).get("version") == version]

for f in [f for f in files if f not in making]:
    tag = f.stem
    if not tag_commit(tag):
        print(f"skip {f}: no tag {tag} in this clone, never cut")
        continue
    at = git("show", f"{tag}:{f}")
    if at.returncode != 0:
        print(f"FAIL {f}: its tag {tag} has no {f}")
        continue
    now, then = mainbus(f.read_text()).get("digest"), mainbus(at.stdout).get("digest")
    if now == then:
        print(f"ok   {f} pins {now}, unchanged since its tag {tag}")
    else:
        print(f"FAIL {f} pins {now}, its tag {tag} pinned {then}: a cut release's image never changes, "
              f"put {then} back")
    now, then = ci_job(f.read_text()).get("digest"), ci_job(at.stdout).get("digest")
    if now != then:
        print(f"FAIL {f} pins the CI job image {now}, its tag {tag} pinned {then}: a cut release's image never "
              f"changes, put {then} back")

if len(making) != 1:
    print(f"FAIL the Dockerfile's ARG VERSION is {version}, the mainbus.version of {len(making)} release files "
          f"({', '.join(map(str, making)) or 'none'}): exactly one, the release in the making, must have it")
    sys.exit(0)
f = making[0]
status = (yaml.safe_load(f.read_text()) or {}).get("status")
cut = tag_commit(f.stem)
head = git("rev-parse", "HEAD").stdout.strip()
if status == "draft" or (status == "certified" and cut in (None, head)):
    print(f"pin {f} {mainbus(f.read_text()).get('digest')}")
    if ci_job(f.read_text()).get("digest"):
        print(f"cipin {f} {ci_job(f.read_text()).get('digest')}")
else:
    print(f"FAIL {f} has the Dockerfile's version {version} but is {status}"
          + (f", cut as {f.stem} at {cut[:12]}" if cut else "")
          + ": start the next release's file at status: draft and set ARG VERSION to its mainbus.version")
EOF
) || exit 1

status=0
pin_file=
pin=
ci_pin=
while IFS= read -r line; do
  case $line in
    "pin "*) read -r _ pin_file pin <<<"$line" ;;
    "cipin "*) read -r _ _ ci_pin <<<"$line" ;;
    FAIL*) echo "$line"; status=1 ;;
    *) echo "$line" ;;
  esac
done <<<"$plan"
if [[ -z $pin_file ]]; then
  echo "image-check: no release to build" >&2
  exit 1
fi

bin/mainbus image-oci --output "$tmp/mainbus.tar" >"$tmp/build.log" 2>&1 || {
  cat "$tmp/build.log" >&2
  echo "image-check: the build failed" >&2
  exit 1
}
built=$(tar -xOf "$tmp/mainbus.tar" index.json \
  | uv run --quiet python -c 'import json, sys; print(json.load(sys.stdin)["manifests"][0]["digest"])')

if [[ $built == "$pin" ]]; then
  echo "ok   $pin_file pins $built, the digest the sources build"
else
  echo "FAIL $pin_file pins $pin, the sources build $built: put the built digest in mainbus.digest"
  status=1
fi

if [[ -n $ci_pin ]]; then
  bin/mainbus image-oci --ci-job --output "$tmp/ci-job.tar" >"$tmp/build-ci.log" 2>&1 || {
    cat "$tmp/build-ci.log" >&2
    echo "image-check: the CI job image's build failed" >&2
    exit 1
  }
  built=$(tar -xOf "$tmp/ci-job.tar" index.json \
    | uv run --quiet python -c 'import json, sys; print(json.load(sys.stdin)["manifests"][0]["digest"])')
  if [[ $built == "$ci_pin" ]]; then
    echo "ok   $pin_file pins the CI job image $built, the digest platform/ci-runners/job-image builds"
  else
    echo "FAIL $pin_file pins the CI job image $ci_pin, platform/ci-runners/job-image builds $built: put the" \
      "built digest in ci_runners.job_image.digest"
    status=1
  fi
fi
exit $status
