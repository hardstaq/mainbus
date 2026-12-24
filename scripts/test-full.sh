#!/usr/bin/env bash
# The full test cycle of one environment, from scratch to decommissioned.
# Run it as
#
#   mainbus test-full -e <env> [--target local] [--keep] [--ref <branch>] [--force]
#
# bin/mainbus test-full checks the target and the stage, takes the
# environment's lock and the Lease, and runs this with TEST_FULL_* set; each
# phase below is a bin/mainbus command (or smoke) that runs under
# that lock. Never on a schedule: a run destroys the environment.
#
# Phases, each timed and its result recorded, stopping at the first failure
# (but for the customer network check and a drill, below):
# down (never purge: the age key, the root CA and the typed secrets stay),
# up, a second up whose changed tasks are listed (the idempotency claim),
# smoke, the customer network boundary (mainbus test-customer-network),
# drill-pitr, drill-etcd, maintain, rebuild of the last server, stop, start, smoke again (after
# scripts/rerun-cronjobs.sh, below), and down, unless KEEP=yes. A failed
# customer network check fails the cycle but does not stop it: it changes
# nothing but its own namespaces, which it deletes
# and waits for, failing when they are not gone. A failed drill is followed
# by the recovery check: a settle of TEST_FULL_RECOVERY_SETTLE seconds
# (120), scripts/rerun-cronjobs.sh (below), then bin/mainbus drill health
# (no drill, it changes nothing: the
# cluster healthy as mainbus start judges it, the platform database with every
# instance included, etcd healthy with every member, and the smoke): if it
# passes, the cycle goes on (its result stays failed); if not, it stops
# there. With KEEP=yes a failed drill
# stops the cycle at once, so what it left stays for a look (maintain would
# reboot every node, rebuild wipe the last server's disks). A failure still
# writes the report and still decommissions (unless KEEP=yes). An interrupt
# (Ctrl+C, a cancelled workflow) writes the report and leaves the
# environment as the phase it cut left it, also when that is the
# decommission.
#
# The report: ${XDG_STATE_HOME:-~/.local/state}/mainbus/test-full/<UTC time>/
# report.md (the phases, durations, results, and every phase more than 30%
# and at least TEST_FULL_SLOWER_MIN seconds (30) slower than in the
# environment's previous report, of the phases that passed in both),
# phases.tsv (the same table, which the next run compares with) and one log
# per phase, the full terminal output.
set -uo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"

ENV_NAME=${TEST_FULL_ENV:-}
if [[ -z $ENV_NAME || ${MAINBUS_LOCK_ENV:-} != "$ENV_NAME" ]]; then
  echo "scripts/test-full.sh runs under bin/mainbus test-full (mainbus test-full), which holds the lock." >&2
  exit 2
fi
KEEP=${TEST_FULL_KEEP:-no}
LAST_NODE=${TEST_FULL_LAST_NODE:?}
# A phase is listed as slower only when it is also this many seconds
# slower, so the noise of a short phase is no alarm.
SLOWER_MIN=${TEST_FULL_SLOWER_MIN:-30}
# Seconds before the recovery check after a failed drill: longer than
# node-monitor-grace (50 s upstream, not set here), so a node dead since an
# etcd restore is NotReady by then, not Ready as the snapshot had it.
RECOVERY_SETTLE=${TEST_FULL_RECOVERY_SETTLE:-120}

run_id=$(date -u +%Y%m%dT%H%M%SZ)
start_epoch=$(date -u +%s)
state=${XDG_STATE_HOME:-$HOME/.local/state}/mainbus
REPORT=$state/test-full/$run_id
mkdir -p "$state/test-full" || exit 1
# Two runs in the same second (another environment) get a suffix.
for n in 2 3 4 5 6 7 8 9 ""; do
  mkdir -m 0700 "$REPORT" 2>/dev/null && break
  [[ -n $n ]] || { echo "Cannot create a report directory under $state/test-full" >&2; exit 1; }
  REPORT=$state/test-full/$run_id-$n
done
# The workflow uploads the report even when a phase failed.
if [[ -n ${GITHUB_OUTPUT:-} ]]; then echo "report=$REPORT" >>"$GITHUB_OUTPUT"; fi
echo "Report: $REPORT/report.md"

commit=$(git rev-parse HEAD 2>/dev/null || echo unknown)
branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)
dirty=""
[[ -z $(git status --porcelain 2>/dev/null) ]] || dirty=", with uncommitted changes"

names=() shown=() starts=() durations=() results=() logs=()
# failed_phase lists every blocking phase that failed, in order.
verdict=passed failed_phase="" cancelled="" idempotency="" comparison=""
trap 'cancelled=1' INT TERM

# The result's where: "at X", but "before X" and "after X" as they are.
where_text() {
  case $failed_phase in
    "") ;;
    before\ *|after\ *) printf '%s' "$failed_phase" ;;
    *) printf 'at %s' "$failed_phase" ;;
  esac
}

human() {
  local s=$1
  if (( s >= 3600 )); then printf '%dh%02dm%02ds' $((s / 3600)) $((s % 3600 / 60)) $((s % 60))
  elif (( s >= 60 )); then printf '%dm%02ds' $((s / 60)) $((s % 60))
  else printf '%ds' "$s"; fi
}

write_report() {
  local i total=$(( $(date -u +%s) - start_epoch ))
  {
    echo "# Full test cycle of $ENV_NAME, $run_id"
    echo
    echo "| | |"
    echo "|---|---|"
    echo "| Result | **$verdict**${failed_phase:+ ($(where_text))} |"
    echo "| Environment | $ENV_NAME, stage ${TEST_FULL_STAGE:-?}, release ${TEST_FULL_RELEASE:-?} |"
    echo "| Target | ${TEST_FULL_TARGET:-local} |"
    echo "| Ansible from | $commit ($branch$dirty) in $ROOT |"
    echo "| Flux syncs | ${TEST_FULL_FLUX_REF:-?} (${TEST_FULL_FLUX_SOURCE:-?}) |"
    echo "| Run by | $(id -un)@$(uname -n)${GITHUB_RUN_ID:+, GitHub run $GITHUB_RUN_ID} |"
    echo "| Keep | $KEEP |"
    echo "| Duration | $(human "$total") |"
    echo
    echo "## Phases"
    echo
    echo "| # | Phase | Command | Started (UTC) | Duration | Result | Log |"
    echo "|---|---|---|---|---|---|---|"
    for i in "${!names[@]}"; do
      echo "| $((i + 1)) | ${names[i]} | \`${shown[i]}\` | ${starts[i]} | ${durations[i]:+$(human "${durations[i]}")} | ${results[i]} | ${logs[i]:+${logs[i]##*/}} |"
    done
    if [[ -n $idempotency ]]; then
      echo
      echo "## The second up"
      echo
      echo "$idempotency"
    fi
    if [[ -n $comparison ]]; then
      echo
      echo "## Compared with the previous run"
      echo
      echo "$comparison"
    fi
    local records
    records=$(find "$state/drills" -maxdepth 1 -type f -newermt "@$start_epoch" 2>/dev/null | sort)
    if [[ -n $records ]]; then
      echo
      echo "## Drill records"
      echo
      while read -r f; do echo "- \`$f\`"; done <<<"$records"
    fi
    echo
    echo "Logs are in $REPORT; each holds a phase's whole output, its Ansible log path at the top."
  } >"$REPORT/report.md.new" && mv "$REPORT/report.md.new" "$REPORT/report.md"
  {
    printf 'phase\tstarted\tseconds\tresult\n'
    for i in "${!names[@]}"; do printf '%s\t%s\t%s\t%s\n' "${names[i]}" "${starts[i]}" "${durations[i]}" "${results[i]}"; done
  } >"$REPORT/phases.tsv"
}

# cancel_exit <where>: an interrupt, before, during or after a phase. The
# report, with the comparison, and the environment left as it is at that
# point: no phase runs after it. The message names the phase, so a cut
# decommission is not read as an environment left up.
cancel_exit() {
  write_report
  compare_with_previous
  write_report
  if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then cat "$REPORT/report.md" >>"$GITHUB_STEP_SUMMARY"; fi
  echo "Cancelled $1: the environment is left as it is at that point, no phase runs after it. Report: $REPORT/report.md" >&2
  exit 130
}

# A phase that does not run, and why.
skip_phase() {
  names+=("$1") shown+=("$2") starts+=("") durations+=("") results+=("skipped: $3") logs+=("")
  write_report
}

# run_phase <name> <blocking yes|no> <shown command> <command...>: runs it
# with no stdin, its output on the terminal and in the phase's log. A failed
# blocking phase fails the cycle and returns its exit code (the caller
# stops, or for a drill runs the recovery check); a failed non-blocking one
# is recorded and the cycle goes on.
run_phase() {
  local name=$1 blocking=$2 text=$3 i=${#names[@]} t0 rc log
  shift 3
  # An interrupt between two phases: no new one starts.
  # After a failure the verdict stays failed, and the result says where
  # the run was cut.
  if [[ -n $cancelled ]]; then
    if [[ $verdict == passed ]]; then verdict=cancelled failed_phase="before $name"
    else failed_phase+=", cancelled before $name"; fi
    cancel_exit "before $name"
  fi
  log=$(printf '%s/%02d-%s.log' "$REPORT" "$((i + 1))" "$name")
  names+=("$name") shown+=("$text") starts+=("$(date -u +%FT%TZ)") durations+=("") results+=(running) logs+=("$log")
  write_report
  echo "== $(date -u +%T) phase $((i + 1)): $name: $text"
  t0=$(date -u +%s)
  "$@" </dev/null 2>&1 | tee "$log"
  rc=${PIPESTATUS[0]}
  durations[i]=$(( $(date -u +%s) - t0 ))
  if [[ -n $cancelled ]]; then
    results[i]="cancelled"
    # A failure before it stays the verdict; the result says where it was cut.
    if [[ $verdict == passed ]]; then verdict=cancelled failed_phase=$name
    else failed_phase+=", cancelled at $name"; fi
  elif (( rc == 0 )); then
    results[i]=passed
  elif [[ $blocking == yes ]]; then
    results[i]="failed (exit $rc)"
    if [[ $verdict != cancelled ]]; then verdict=failed failed_phase=${failed_phase:+$failed_phase, }$name; fi
  else
    results[i]="failed (exit $rc, not blocking)"
  fi
  [[ -z $cancelled ]] || cancel_exit "during $name"
  write_report
  [[ $blocking == no ]] || return "$rc"
}

# The second up should change nothing. Its log's PLAY RECAP gives the
# count, the default callback's "changed:" lines the tasks.
judge_second_up() {
  local log=${logs[-1]} changed tasks
  changed=$(awk '/^PLAY RECAP/ {r = 1; next} r && /changed=/ {
      for (i = 1; i <= NF; i++) if ($i ~ /^changed=/) { split($i, a, "="); n += a[2] } }
    END { if (r) print n + 0 }' "$log")
  tasks=$(awk '/^TASK \[/ { t = $0; sub(/^TASK \[/, "", t); sub(/\] \**$/, "", t) }
    /^changed: / && t != "" && !seen[t]++ { print "- " t }' "$log")
  if [[ -z $changed ]]; then
    results[-1]="passed (no PLAY RECAP found)"
    idempotency="No PLAY RECAP in its log: the idempotency claim was not checked."
  elif (( changed == 0 )); then
    results[-1]="passed, nothing changed"
    idempotency="Nothing changed: the claim that a second \`mainbus up\` changes nothing held."
  else
    results[-1]="passed, $changed changes"
    idempotency=$(printf '%s\n\n%s' \
      "It changed $changed task results, so the claim that a second \`mainbus up\` changes nothing did not hold. The tasks:" \
      "${tasks:-(none named in the log)}")
  fi
  write_report
}

# drill_phase <name> <drill>: a failed drill leaves the cycle failed, and
# the recovery check decides whether the phases after it run: they do when
# it passes, and the cycle stops when it fails. What it does not see (a
# watcher serving a cache from before a restore, say) the later phases may
# still trip on, and fail. The smoke alone is not enough: it misses a
# platform database instance or a pod not Ready for under five minutes, and
# maintain checks nodes, etcd and Longhorn but not the database. With
# --keep the cycle stops at the failed drill: maintain and rebuild would
# destroy what it left (the etcd drill's db-before-drill-<id>,
# https://docs.hardstaq.com/mainbus/drills.html).
drill_phase() {
  run_phase "$1" yes "bin/mainbus drill $E $2 --force" "$M" drill "$E" "$2" --force && return
  local rc=$?
  [[ $KEEP != yes ]] || return "$rc"
  run_phase "$1-recovery" yes \
    "sleep $RECOVERY_SETTLE, scripts/rerun-cronjobs.sh $E $WINDOW, then bin/mainbus drill $E health" recovery_check
}

# A health reading on a running environment may be stale: after an etcd
# restore every status comes from the snapshot, and bin/mainbus start on
# VMs that already run counts a Ready from before (it only rejects those
# after it booted a VM) and never reads etcd. So first the settle, then
# drill health (drill.yml): mainbus start's wait (nodes, Longhorn volumes, the
# platform database with every instance, Flux, every pod), etcd's members
# and their health as maintain reads them, and the smoke. It changes
# nothing and writes no drill record. Before it, as before the last smoke
# (rerun_then_smoke), the CronJobs whose latest run failed since the drills
# began run once more: a failed drill re-runs none (it stopped before its
# smoke), and the smoke of drill health would otherwise fail on a run the
# failed drill's restore broke. A re-run that fails
# again fails the check, after drill health has run all the same.
recovery_check() {
  local rc=0
  echo "Settling for $RECOVERY_SETTLE s, so what the snapshot held as Ready is judged again."
  sleep "$RECOVERY_SETTLE" || return
  scripts/rerun-cronjobs.sh "$E" "$WINDOW" || rc=$?
  "$M" drill "$E" health || return
  return "$rc"
}

# Every phase more than 30% and SLOWER_MIN seconds slower than in
# the most recent earlier report of this environment in the same directory
# (the run directories sort by their UTC time). Only phases that passed in
# both runs: a failed or cancelled phase's time says nothing. Not the first
# down: its time is what the run before left (an environment kept up, or
# nothing). A phase renamed or removed since has no comparison.
compare_with_previous() {
  local d prev="" out slower compared name now was
  for d in "$state"/test-full/*/; do
    d=${d%/}
    [[ ${d##*/} < ${REPORT##*/} && -e $d/phases.tsv ]] || continue
    head -n 1 "$d/report.md" 2>/dev/null | grep -qF "# Full test cycle of $ENV_NAME, " && prev=$d
  done
  if [[ -z $prev ]]; then
    comparison="No earlier report of $ENV_NAME in $state/test-full to compare with."
    return
  fi
  # An empty file would make awk read this run's table as the earlier one.
  if [[ ! -s $prev/phases.tsv || ! -r $prev/phases.tsv ]]; then
    comparison="Could not read $prev/phases.tsv: no comparison."
    return
  fi
  if ! out=$(awk -F '\t' -v min="$SLOWER_MIN" '
    function ok() { return FNR > 1 && $1 != "down" && $3 ~ /^[0-9]+$/ && $4 ~ /^passed/ }
    NR == FNR { if (ok()) was[$1] = $3; next }
    ok() && ($1 in was) { n++; if (was[$1] > 0 && $3 * 10 > was[$1] * 13 && $3 - was[$1] >= min) print $1, $3, was[$1] }
    END { print "compared", n + 0 }' "$prev/phases.tsv" "$REPORT/phases.tsv") \
    || [[ ! ${out##*$'\n'} =~ ^compared\ [0-9]+$ ]]; then
    comparison="Could not compare with ${prev##*/}: awk failed on the two phases.tsv."
    return
  fi
  compared=${out##*compared }
  slower=$(grep -v '^compared ' <<<"$out")
  local what="phases compared: $compared, those that passed in both runs, not the first down"
  if (( compared == 0 )); then
    comparison="No phase passed in both this run and ${prev##*/} (the first down left out): nothing compared."
    return
  fi
  if [[ -z $slower ]]; then
    comparison="No phase more than 30% (and ${SLOWER_MIN} s) slower than in ${prev##*/}; $what."
    return
  fi
  comparison="More than 30% (and ${SLOWER_MIN} s) slower than in ${prev##*/} ($what):"$'\n'
  while read -r name now was; do
    comparison+=$'\n'"- $name: $(human "$now"), was $(human "$was") ($(( (now - was) * 100 / was ))% slower)"
  done <<<"$slower"
}

# The last smoke follows the drills, maintain, rebuild, stop and start,
# which shake the platform for an hour or more: an hourly CronJob runs in
# there, and its run may fail on a component that is down at that moment
# (vpn-leavers while authentik answered 500 after an etcd
# restore). So first each platform CronJob whose latest run failed since
# the drills began is run once more (scripts/rerun-cronjobs.sh), and the
# smoke judges that run; a re-run that fails again fails the phase, after
# the smoke has run all the same. WINDOW: when the first drill starts.
WINDOW=""
rerun_then_smoke() {
  local rc=0
  scripts/rerun-cronjobs.sh "$E" "$WINDOW" || rc=$?
  scripts/smoke.sh "$E" || return
  return "$rc"
}

M=bin/mainbus
E=$ENV_NAME
cycle() {
  run_phase down yes "bin/mainbus down $E --force" "$M" down "$E" --force || return
  run_phase up yes "bin/mainbus up $E" "$M" up "$E" || return
  run_phase up-again yes "bin/mainbus up $E" "$M" up "$E" || return
  judge_second_up
  run_phase smoke yes "scripts/smoke.sh $E" scripts/smoke.sh "$E" || return
  # Fails the cycle, but does not stop it (above).
  run_phase customer-network yes "uv run python tests/customer_layer/network_live.py --env $E" \
    uv run python tests/customer_layer/network_live.py --env "$E" || :
  WINDOW=$(date -u +%s)
  drill_phase drill-pitr pitr || return
  drill_phase drill-etcd etcd-restore || return
  run_phase maintain yes "bin/mainbus maintain $E" "$M" maintain "$E" || return
  run_phase rebuild yes "bin/mainbus rebuild $E $LAST_NODE --force" "$M" rebuild "$E" "$LAST_NODE" --force || return
  run_phase stop yes "bin/mainbus stop $E" "$M" stop "$E" || return
  run_phase start yes "bin/mainbus start $E" "$M" start "$E" || return
  run_phase smoke-again yes "scripts/rerun-cronjobs.sh $E $WINDOW, then scripts/smoke.sh $E" rerun_then_smoke || return
}

cycle
if [[ $KEEP == yes ]]; then
  skip_phase decommission "bin/mainbus down $E --force" "--keep, the environment stays up"
else
  run_phase decommission yes "bin/mainbus down $E --force" "$M" down "$E" --force || true
fi
# A signal after the last phase returned: the report says so, as for one
# during a phase, naming the last phase that ran (with KEEP=yes the
# decommission is only a skipped row).
if [[ -n $cancelled ]]; then
  last=""
  for i in "${!names[@]}"; do [[ ${results[i]} == skipped:* ]] || last=${names[i]}; done
  where="after ${last:-the last phase}"
  [[ ${results[-1]} != skipped:* ]] || where+=", ${names[-1]} skipped"
  if [[ $verdict == passed ]]; then verdict=cancelled failed_phase=$where
  else failed_phase+=", cancelled $where"; fi
  cancel_exit "$where"
fi
compare_with_previous
write_report
if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then cat "$REPORT/report.md" >>"$GITHUB_STEP_SUMMARY"; fi
echo "Full cycle of $ENV_NAME: $verdict${failed_phase:+ $(where_text)}. Report: $REPORT/report.md"
[[ $verdict == passed ]]
