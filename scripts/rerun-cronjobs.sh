#!/usr/bin/env bash
# Before the smoke that ends a drill, mainbus test-full's recovery check after
# a failed drill and mainbus test-full's last smoke (after its drills,
# maintain, rebuild, stop and start), re-runs once each platform CronJob
# whose latest run failed inside that run's window, so the smoke judges a
# run made now instead of one the window broke (vpn-leavers ran at 09:17Z while
# authentik answered 500 after an etcd
# restore, and the drill's smoke failed on that run).
#
#   scripts/rerun-cronjobs.sh <env> <since>
#
# <since>: Unix seconds, when the window started. A run is the window's
# when it failed at or after <since> (its Failed condition's time; its
# creation when it has none). Nothing is hidden: the re-run becomes the
# CronJob's latest run, which the smoke judges as before (scripts/smoke.sh,
# "Per CronJob, only its latest Job counts"), and a re-run that fails or
# does not finish fails this script. A latest run that failed before
# <since> is not the window's: it is named and left to the smoke, which
# fails on it. That includes a run an earlier drill broke: a drill run
# again by hand after a failed one counts from its own start, so re-run
# that CronJob by hand first (kubectl create job --from=cronjob/<name>).
#
# Only a CronJob that declares a re-run safe, annotation
# mainbus.hardstaq.com/rerun-safe: "true" (its job is idempotent), is
# re-run; one without it is named and left to the smoke. Never in a
# customer namespace (label mainbus.hardstaq.com/layer=customer, or named
# c-*), never a suspended CronJob. A Job made with create job --from is not
# in the CronJob's .status.active, so concurrencyPolicy Forbid does not
# hold it back from a scheduled run starting meanwhile: accepted, both
# jobs are idempotent and the smoke judges the newer run. It creates Jobs,
# so it runs only under bin/mainbus's lock of the environment (a drill,
# mainbus test-full), checked as bin/mainbus checks it; with the workstation's
# kubeconfig, as the smoke: no RBAC of its own. Prints ok, rerun, WARN or
# FAIL per line and exits 1 when a re-run failed or a read did not answer,
# 2 on misuse.
set -uo pipefail

usage="usage: scripts/rerun-cronjobs.sh <env> <since, Unix seconds>"
ENV_NAME=${1:?$usage}
SINCE=${2:?$usage}
[[ $SINCE =~ ^[0-9]+$ ]] || { echo "since must be Unix seconds, not '$SINCE'" >&2; exit 2; }
ROOT=$(cd "$(dirname "$0")/.." && pwd)
# The environment through the resolver (bin/mainbus locate,
# scripts/mainbus_locate.py): its files may be in an environment repository
# outside this checkout. The pinned tools of its release first.
located=$("$ROOT/bin/mainbus" locate "$ENV_NAME" --sh --live) || exit 2
eval "$located"
export KUBECONFIG=$locate_kubeconfig
if [[ -n $locate_bin_dir ]]; then export PATH=$locate_bin_dir:$PATH; fi
# The pinned kubectl; MAINBUS_KUBECTL as for bin/mainbus (a stub in tests/bin).
KUBECTL=${MAINBUS_KUBECTL:-kubectl}
# Seconds the re-runs may take together (vpn-leavers' activeDeadlineSeconds),
# and between two reads of them.
TIMEOUT=${RERUN_CRONJOBS_TIMEOUT:-600}
POLL=${RERUN_CRONJOBS_POLL:-5}
ANNOTATION=mainbus.hardstaq.com/rerun-safe

# The lock as the run frame judges it (cli/src/run/lock.rs): bin/mainbus
# exports MAINBUS_LOCK_ENV and MAINBUS_LOCK_PID, that pid is alive, the lock
# file names it, and the lock is held (flock succeeding here would mean
# nobody holds it).
LOCK="${MAINBUS_LOCK_DIR:-/tmp}/mainbus-$ENV_NAME.lock"
if [[ ${MAINBUS_LOCK_ENV:-} != "$ENV_NAME" || ! ${MAINBUS_LOCK_PID:-} =~ ^[0-9]+$ ]] \
   || ! kill -0 "$MAINBUS_LOCK_PID" 2>/dev/null \
   || ! grep -q "^pid $MAINBUS_LOCK_PID, " "$LOCK" 2>/dev/null \
   || (exec 8<"$LOCK" && flock --nonblock 8) 2>/dev/null; then
  echo "scripts/rerun-cronjobs.sh creates Jobs: it runs only under bin/mainbus's lock of $ENV_NAME (a drill, mainbus test-full)." >&2
  exit 2
fi

k() { "$KUBECTL" --request-timeout=15s "$@"; }
tmp=$(mktemp -d) || exit 1
trap 'rm -rf "$tmp"' EXIT
for what in namespaces cronjobs jobs; do
  args=(get "$what" -o json)
  if [[ $what == namespaces ]]; then args+=(-l mainbus.hardstaq.com/layer=customer); else args+=(-A); fi
  k "${args[@]}" >"$tmp/$what.json" 2>"$tmp/err" \
    || { echo "FAIL could not read the $what: $(head -c 300 "$tmp/err")"; exit 1; }
done

# One line per platform CronJob whose latest Job (by creation, as the smoke
# picks it) failed, as the smoke judges a failure:
# <safe|unsafe> <ns> <cronjob> <job> <created> <during|before>, during
# when it failed at or after since (a Job created just before the window
# may fail inside it).
todo=$(jq -r --argjson since "$SINCE" --arg ann "$ANNOTATION" \
  --slurpfile ns "$tmp/namespaces.json" --slurpfile jobs "$tmp/jobs.json" '
  ([$ns[0].items[].metadata.name]) as $customer
  | [$jobs[0].items[] | {ns: .metadata.namespace, name: .metadata.name, t: .metadata.creationTimestamp,
       owner: ([.metadata.ownerReferences[]? | select(.kind == "CronJob") | .name][0]),
       failed_at: ([.status.conditions[]? | select(.type == "Failed" and .status == "True")
                    | .lastTransitionTime // empty][0] // .metadata.creationTimestamp),
       failed: ((.status.failed // 0) > 0 and (.status.succeeded // 0) == 0
                and any(.status.conditions[]?; .type == "Failed" and .status == "True"))}
     | select(.owner != null)] as $runs
  | .items[]
  | select(.spec.suspend != true)
  | select(.metadata.namespace | (IN($customer[]) or startswith("c-")) | not)
  | . as $c
  | ([$runs[] | select(.ns == $c.metadata.namespace and .owner == $c.metadata.name)] | max_by(.t)) as $last
  | select($last != null and $last.failed)
  | [if ($c.metadata.annotations[$ann] // "") == "true" then "safe" else "unsafe" end,
     $last.ns, $last.owner, $last.name, $last.t,
     if ($last.failed_at | fromdateiso8601) >= $since then "during" else "before" end]
  | join(" ")' "$tmp/cronjobs.json") || { echo "FAIL could not judge the CronJobs' runs"; exit 1; }

if [[ -z $todo ]]; then
  echo "ok   no platform CronJob's latest run has failed: nothing to re-run"
  exit 0
fi

now=$(date -u +%s)
fails=0 started=()
while read -r safe ns cj job t when; do
  if [[ $when == before ]]; then
    echo "WARN $ns/$cj: its latest run $job ($t) failed before this run's window; not re-run, the smoke judges it"
  elif [[ $safe != safe ]]; then
    echo "WARN $ns/$cj: its latest run $job ($t) failed in this run's window; no $ANNOTATION, not re-run, the smoke judges it"
  else
    # A Job name is at most 63 characters (its pods' job-name label).
    name="${cj:0:46}-rerun-$now"
    if out=$(k -n "$ns" create job "$name" --from="cronjob/$cj" 2>&1); then
      echo "rerun $ns/$cj: its latest run $job ($t) failed in this run's window; re-run as $name"
      started+=("$ns/$cj/$name")
    else
      echo "FAIL $ns/$cj: could not create the re-run $name: ${out:0:300}"
      fails=$((fails + 1))
    fi
  fi
done <<<"$todo"

# Wait for every re-run: Complete or Failed, at most TIMEOUT seconds. One
# still running would pass the smoke's general check unjudged.
deadline=$((SECONDS + TIMEOUT))
while ((${#started[@]})); do
  left=()
  for r in "${started[@]}"; do
    IFS=/ read -r ns cj name <<<"$r"
    st=$(k -n "$ns" get job "$name" -o json 2>/dev/null | jq -r '
      if any(.status.conditions[]?; .type == "Complete" and .status == "True") then "succeeded"
      elif any(.status.conditions[]?; .type == "Failed" and .status == "True") then "failed"
      else "running" end' 2>/dev/null)
    case $st in
      succeeded) echo "ok   $ns/$cj: the re-run $name succeeded" ;;
      failed) echo "FAIL $ns/$cj: the re-run $name failed too: a real failure, not the window's"; fails=$((fails + 1)) ;;
      *) left+=("$r") ;;
    esac
  done
  started=("${left[@]}")
  ((${#started[@]})) || break
  if ((SECONDS >= deadline)); then
    for r in "${started[@]}"; do
      IFS=/ read -r ns cj name <<<"$r"
      echo "FAIL $ns/$cj: the re-run $name did not finish in $TIMEOUT s"
      fails=$((fails + 1))
    done
    break
  fi
  sleep "$POLL"
done
((fails == 0))
