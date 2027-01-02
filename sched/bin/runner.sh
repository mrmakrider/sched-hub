#!/bin/sh
BASE="${SCHED_HOME:-$HOME/agent/sched}"
MAX_RUN="${1:-3300}"
TICK="${SCHED_TICK_S:-30}"
# A shell job may run this long, so the lock must not look stale sooner:
# heartbeat is refreshed during the job AND the stale threshold exceeds
# the job timeout. (Previously: 300s job vs 120s stale -> overlap.)
JOB_TIMEOUT="${SCHED_JOB_TIMEOUT_S:-300}"
LOCK_STALE="${SCHED_LOCK_STALE_S:-$((JOB_TIMEOUT + 120))}"
[ "$LOCK_STALE" -gt "$JOB_TIMEOUT" ] || LOCK_STALE=$((JOB_TIMEOUT + 120))
# Failed jobs are retried, but not hammered every tick.
RETRY_DELAY="${SCHED_RETRY_DELAY_S:-300}"
LOCK="$BASE/runner.lock"; DONE="$BASE/done.log"; DUE="$BASE/due.tsv"
ATTEMPTS="$BASE/attempts.log"
LOG="$BASE/logs/sched.log"; OUT="$BASE/outbox"
TAB="$(printf '\t')"
TOKEN="$$-$(date +%s)"

mkdir -p "$BASE/logs" "$OUT" 2>/dev/null
log() { printf '%s %s %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$1" "$2" >> "$LOG"; }
heartbeat() {
  printf '%s\n' "$(date +%s)" > "$BASE/.heartbeat.tmp.$$" &&
    mv "$BASE/.heartbeat.tmp.$$" "$BASE/heartbeat"
}
mtime() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null || echo 0; }
is_uint() { case "$1" in ''|*[!0-9]*) return 1 ;; *) return 0 ;; esac; }

release_lock() {
  # Only the owner removes the lock; a taken-over lock belongs to its new owner.
  if [ -f "$LOCK/owner" ] && [ "$(cat "$LOCK/owner" 2>/dev/null)" = "$TOKEN" ]; then
    rm -rf "$LOCK"
  fi
}
claim_lock() {
  mkdir "$LOCK" 2>/dev/null || return 1
  printf '%s\n' "$TOKEN" > "$LOCK/owner"
  heartbeat
}
acquire_lock() {
  claim_lock && return 0
  now=$(date +%s)
  # A just-claimed lock (fresh mtime) is never taken over, even if the
  # heartbeat file still shows the previous owner's last beat.
  lock_age=$((now - $(mtime "$LOCK")))
  [ "$lock_age" -lt 60 ] && return 1
  hb=$(cat "$BASE/heartbeat" 2>/dev/null || echo "")
  if is_uint "$hb"; then
    [ $((now - hb)) -lt "$LOCK_STALE" ] && return 1
  else
    # No usable heartbeat: only an old lock directory counts as stale.
    [ "$lock_age" -lt "$LOCK_STALE" ] && return 1
  fi
  # Stale: move the old lock aside atomically so only one contender wins.
  trash="$LOCK.stale.$$"
  mv "$LOCK" "$trash" 2>/dev/null || return 1
  if claim_lock; then
    log WARN "stale lock taken over (heartbeat=${hb:-none}, stale_after=${LOCK_STALE}s)"
    rm -rf "$trash"
    return 0
  fi
  return 1
}
if ! acquire_lock; then exit 0; fi
echo $$ > "$BASE/runner.pid"
trap release_lock EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
touch "$DONE" "$ATTEMPTS" 2>/dev/null

emit() {
  f="$OUT/$(printf '%s' "$1" | tr -c 'A-Za-z0-9._-' '_').txt"
  printf 'key: %s\nkind: %s\nscheduled_epoch: %s\nlate_seconds: %s\npayload: %s\n' \
    "$1" "$2" "$3" "$4" "$5" > "$f.tmp" && mv "$f.tmp" "$f" || return 1
  if command -v termux-notification >/dev/null 2>&1; then
    termux-notification --title "Reminder" --content "$5" 2>/dev/null
    return $?
  fi
  return 0
}
mark_done() { echo "$1" >> "$DONE"; }
# Attempt gate: record each attempt; defer retries inside RETRY_DELAY.
# Completion (done.log) is written only after success, so a failed or
# interrupted job is retried instead of being silently dropped.
attempt_deferred() {
  last=$(awk -F "$TAB" -v k="$1" '$1 == k { e = $2 } END { if (e) print e }' \
    "$ATTEMPTS" 2>/dev/null)
  is_uint "$last" || return 1
  [ $(( $(date +%s) - last )) -lt "$RETRY_DELAY" ]
}
record_attempt() { printf '%s\t%s\n' "$1" "$(date +%s)" >> "$ATTEMPTS"; }

fire() {
  ep="$1"; id="$2"; kind="$3"; grace="$4"; payload="$5"
  key="$id@$ep"; now=$(date +%s); late=$((now - ep))
  grep -qxF "$key" "$DONE" 2>/dev/null && return
  if [ "$late" -gt "$grace" ]; then
    attempt_deferred "$key" && return
    record_attempt "$key"
    if emit "$key" missed "$ep" "$late" "MISSED ($id): $payload"; then
      mark_done "$key"; log WARN "missed $key late=${late}s"
    else
      log ERROR "missed-notice failed for $key; will retry"
    fi
    return
  fi
  if attempt_deferred "$key"; then
    log INFO "retry deferred $key (last attempt < ${RETRY_DELAY}s ago)"
    return
  fi
  record_attempt "$key"
  case "$kind" in
    notify|agent_task)
      if emit "$key" "$kind" "$ep" "$late" "$payload"; then
        mark_done "$key"; log INFO "fired $key kind=$kind late=${late}s"
      else
        log ERROR "emit failed for $key kind=$kind; will retry"
      fi ;;
    shell)
      # Keep the heartbeat fresh for the whole job so no second runner
      # can mistake this one for dead and overlap it.
      ( while :; do sleep "$TICK"; heartbeat; done ) &
      hb_pid=$!
      timeout "$JOB_TIMEOUT" sh -c "$payload" >> "$BASE/logs/job-$id.log" 2>&1; rc=$?
      kill "$hb_pid" 2>/dev/null; wait "$hb_pid" 2>/dev/null
      heartbeat
      if [ "$rc" -eq 0 ]; then
        mark_done "$key"; log INFO "shell $key rc=0"
      else
        log WARN "shell $key rc=$rc; not marked complete, will retry"
        emit "$key" shell_failed "$ep" "$late" "Job $id failed rc=$rc" ||
          log ERROR "failure-notice emit failed for $key"
      fi ;;
    *) log ERROR "unknown kind '$kind' for $key" ;;
  esac
}
run_due() {
  [ -f "$DUE" ] || return 0
  now=$(date +%s)
  while IFS="$TAB" read -r ep id kind grace payload; do
    [ -n "$ep" ] || continue
    [ "$ep" -le "$now" ] && fire "$ep" "$id" "$kind" "$grace" "$payload"
  done < "$DUE"
}
end=$(( $(date +%s) + MAX_RUN )); last_prune=0
log INFO "runner start pid=$$ max=${MAX_RUN}s job_timeout=${JOB_TIMEOUT}s lock_stale=${LOCK_STALE}s"
while [ "$(date +%s)" -lt "$end" ]; do
  now=$(date +%s); heartbeat
  [ -f "$BASE/STOP" ] && { log INFO "STOP flag, exiting"; break; }
  if [ ! -f "$BASE/PAUSE" ]; then
    due_age=999999
    [ -f "$DUE" ] && due_age=$((now - $(mtime "$DUE")))
    if [ ! -f "$DUE" ] || [ "$BASE/schedule.yaml" -nt "$DUE" ] || [ "$due_age" -gt 900 ]; then
      # A failed compile must not fall back to the previous schedule:
      # removed/disabled jobs could still fire. Skip dispatch this tick.
      if python3 "$BASE/bin/compile.py" >> "$LOG" 2>&1; then
        run_due
      else
        log ERROR "compile failed; not running previous schedule"
      fi
    else
      run_due
    fi
  fi
  if [ $((now - last_prune)) -gt 3600 ]; then
    cut=$((now - 604800))
    awk -F@ -v c="$cut" '$NF >= c' "$DONE" > "$DONE.tmp" && mv "$DONE.tmp" "$DONE"
    awk -F "$TAB" -v c="$cut" '$2 >= c' "$ATTEMPTS" > "$ATTEMPTS.tmp" &&
      mv "$ATTEMPTS.tmp" "$ATTEMPTS"
    [ "$(wc -c < "$LOG")" -gt 524288 ] && mv "$LOG" "$LOG.1"
    last_prune=$now
  fi
  sleep "$TICK"
done
release_lock; trap - EXIT INT TERM
if [ "${SCHED_REEXEC:-1}" != "0" ] && [ ! -f "$BASE/STOP" ]; then
  nohup sh "$0" "$MAX_RUN" >> "$LOG" 2>&1 &
fi
