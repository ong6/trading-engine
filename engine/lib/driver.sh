#!/usr/bin/env bash
# Shared preamble for every engine/run_*.sh driver (architecture review
# 2026-09-02 §A2: the same 25 lines were copied into each driver). Sourced, not
# executed. A driver is now:
#
#   set -euo pipefail
#   DRIVER_NAME=run_daily            # header/breadcrumb label
#   DRIVER_LOCK=.nightly.lock        # per-driver overlap-guard file (repo root)
#   DRIVER_LOCK_MSG="another run_daily is still running (lock held) — aborting this nightly"
#   DRIVER_LOG_PREFIX=run            # logs/<prefix>-YYYY-MM-DD.log
#   DRIVER_LOG_APPEND=0              # 1 -> tee -a (default), 0 -> tee (truncate)
#   DRIVER_STAGE_FILE=logs/.last_stage   # optional: enables stage() + "stage=" in the breadcrumb
#   source "$(dirname "${BASH_SOURCE[0]}")/lib/driver.sh"
#   body() { stage foo; "${PY}" -m engine.foo; ... }
#   driver_main body
#
# Sourcing performs, in this order and exactly as the drivers used to inline:
#   1. REPO_ROOT resolved from THIS file's location (engine/lib -> repo), cd there.
#   2. Run overlap guard on fd 6 (${DRIVER_LOCK%.lock}.running.lock), then the producer
#      lock on fd 9 (${DRIVER_LOCK}); held -> print DRIVER_LOCK_MSG, exit 1.
#   3. PY=<repo>/.venv/bin/python, PYTHONUNBUFFERED=1 (keeps the tee'd log and
#      cron.log live), mkdir -p logs, LOG=logs/<prefix>-$(date +%F).log.
#   4. Stage breadcrumb state file (when DRIVER_STAGE_FILE is set): the tee'd
#      block is a pipeline and runs in a SUBSHELL, so a stage name set inside
#      it would not survive to the failure breadcrumb; stage() writes it to a
#      small file the breadcrumb reads back.
#
# driver_main runs the body inside the tee'd block and propagates failure.
#
# errexit + pipefail interplay (fixed 2026-09-02): with `set -e` armed in the
# driver's shell, a failing `{ … } | tee` pipeline exits the script right there,
# before `status="${PIPESTATUS[0]}"` ever runs — the breadcrumb was dead code
# (4 Tracebacks in logs/cron.log, 0 "TODO: run_daily failed" lines). So errexit
# is suspended in the parent around the pipeline ONLY, and re-armed as the first
# statement inside the block: the block is a subshell that inherits `set +e`,
# and a stage failure must still abort the remaining stages. Do NOT rewrite this
# as `… | tee && status=0 || status=$?` — bash ignores errexit for every command
# inside a compound command that sits on the left of `&&`/`||`, so a failed
# collect would silently run on into screen/league (proven with a harness).

: "${DRIVER_NAME:?driver.sh: set DRIVER_NAME before sourcing}"
: "${DRIVER_LOCK:?driver.sh: set DRIVER_LOCK before sourcing}"
: "${DRIVER_LOG_PREFIX:?driver.sh: set DRIVER_LOG_PREFIX before sourcing}"
DRIVER_LOCK_MSG="${DRIVER_LOCK_MSG:-another ${DRIVER_NAME} is still running (lock held) — aborting}"
DRIVER_LOG_APPEND="${DRIVER_LOG_APPEND:-1}"
DRIVER_STAGE_FILE="${DRIVER_STAGE_FILE:-}"
DRIVER_TIMINGS_FILE="${DRIVER_TIMINGS_FILE:-logs/stage-timings.jsonl}"

# Resolve repo root from this file's location (path-independent).
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${REPO_ROOT}"

# The run guard lasts through the snapshot tail and the done/failure marker. It
# never joins the publisher's capture locks: a second driver cannot overwrite
# log and stage-timing state while P15 and other writers may use the captured store.
exec 6>"${REPO_ROOT}/${DRIVER_LOCK%.lock}.running.lock"
if ! flock -n 6; then
  echo "ERROR: ${DRIVER_LOCK_MSG}"
  exit 1
fi

# Producer lock: publishing drivers explicitly unlock fd 9 before capture.
# The run guard above still covers the whole script body.
exec 9>"${REPO_ROOT}/${DRIVER_LOCK}"
if ! flock -n 9; then
  echo "ERROR: ${DRIVER_LOCK_MSG}"
  exit 1
fi

PY="${REPO_ROOT}/.venv/bin/python"
export PYTHONUNBUFFERED=1
mkdir -p "${REPO_ROOT}/logs"
LOG="${REPO_ROOT}/logs/${DRIVER_LOG_PREFIX}-$(date +%F).log"

if [ -n "${DRIVER_STAGE_FILE}" ]; then
  STAGE_FILE="${REPO_ROOT}/${DRIVER_STAGE_FILE}"
  : > "${STAGE_FILE}"
fi

STAGE_TIMINGS_PATH="${REPO_ROOT}/${DRIVER_TIMINGS_FILE}"
DRIVER_RUN_ID="${DRIVER_NAME}-$(date -u +%Y%m%dT%H%M%S.%NZ)-$$"
_DRIVER_STAGE_NAME=""
_DRIVER_STAGE_STARTED=""
_DRIVER_STAGE_STARTED_NS=""
_DRIVER_STAGE_EXIT=0
_DRIVER_STAGE_WORK=success
export TRADING_ENGINE_STAGE_METRICS=""

stage_warn() {
  if (( _DRIVER_STAGE_EXIT == 0 )); then _DRIVER_STAGE_EXIT="$1"; fi
  shift
  if (( $# )); then echo "$@"; fi
}

_finish_stage() {
  local exit_code="${1:-0}" work="${_DRIVER_STAGE_WORK}" ended ended_ns elapsed whole nanos seconds counters
  [ -n "${_DRIVER_STAGE_NAME}" ] || return 0
  if (( exit_code != 0 )); then
    work=terminal_failure
  elif (( _DRIVER_STAGE_EXIT != 0 )); then
    exit_code="${_DRIVER_STAGE_EXIT}"
    work=degraded
  fi
  ended="$(date -u +%FT%T.%NZ 2>/dev/null || true)"
  ended_ns="$(date -u +%s%N 2>/dev/null || true)"
  if [[ ! "${ended_ns}" =~ ^[0-9]+$ ]]; then
    ended_ns="${_DRIVER_STAGE_STARTED_NS}"
  fi
  elapsed=$((10#${ended_ns} - 10#${_DRIVER_STAGE_STARTED_NS}))
  [ "${elapsed}" -ge 0 ] || elapsed=0
  whole=$((elapsed / 1000000000))
  nanos=$((elapsed % 1000000000))
  printf -v seconds '%d.%09d' "${whole}" "${nanos}"
  printf 'STAGE driver=%s run_id=%s stage=%s started=%s ended=%s seconds=%s exit=%s work_status=%s\n' \
    "${DRIVER_NAME}" "${DRIVER_RUN_ID}" "${_DRIVER_STAGE_NAME}" \
    "${_DRIVER_STAGE_STARTED}" "${ended}" "${seconds}" "${exit_code}" "${work}"
  counters='"input_rows":null,"output_rows":null,"input_bytes":null,"output_bytes":null,"writer_hold_seconds":null,"lock_wait_seconds":null'
  if [ -s "${TRADING_ENGINE_STAGE_METRICS}" ]; then
    counters="$(awk '
      BEGIN { n=split("input_rows output_rows input_bytes output_bytes writer_hold_seconds lock_wait_seconds", fields, " ") }
      { count=split($0, parts, ","); for (i=1; i<=count; i++) {
          split(parts[i], pair, ":"); gsub(/[{}" ]/, "", pair[1]); gsub(/[{} ]/, "", pair[2]);
          if (pair[2] ~ /^[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?$/) {
            totals[pair[1]]+=pair[2]; seen[pair[1]]=1
          }
        }
      }
      END { for (i=1; i<=n; i++) printf "%s\"%s\":%s", (i>1 ? "," : ""), fields[i], (seen[fields[i]] ? sprintf("%.12g", totals[fields[i]]) : "null") }
    ' "${TRADING_ENGINE_STAGE_METRICS}" 2>/dev/null)" || counters='"input_rows":null,"output_rows":null,"input_bytes":null,"output_bytes":null,"writer_hold_seconds":null,"lock_wait_seconds":null'
  fi
  (
    flock -x 8
    printf '{"driver":"%s","run_id":"%s","stage":"%s","started":"%s","ended":"%s","seconds":%s,"exit":%s,"work_status":"%s",%s}\n' \
      "${DRIVER_NAME}" "${DRIVER_RUN_ID}" "${_DRIVER_STAGE_NAME}" \
      "${_DRIVER_STAGE_STARTED}" "${ended}" "${seconds}" "${exit_code}" "${work}" "${counters}" >&8
  ) 8>>"${STAGE_TIMINGS_PATH}" 2>/dev/null || true
  if [ -f "${TRADING_ENGINE_STAGE_METRICS}" ]; then
    rm -f -- "${TRADING_ENGINE_STAGE_METRICS}" || true
  fi
  TRADING_ENGINE_STAGE_METRICS=""
  _DRIVER_STAGE_NAME=""
}

stage() {
  _finish_stage 0
  _DRIVER_STAGE_NAME="$1"
  _DRIVER_STAGE_EXIT=0
  _DRIVER_STAGE_WORK=success
  TRADING_ENGINE_STAGE_METRICS="${REPO_ROOT}/logs/.stage-flow.${DRIVER_RUN_ID}"
  _DRIVER_STAGE_STARTED="$(date -u +%FT%T.%NZ)"
  _DRIVER_STAGE_STARTED_NS="$(date -u +%s%N)"
  if [ -n "${DRIVER_STAGE_FILE}" ]; then
    echo "$1" > "${STAGE_FILE}"
  fi
}

# driver_main <body-function>: tee the body into ${LOG}, then propagate the
# first failing stage's exit code with a TODO breadcrumb (read PIPESTATUS
# BEFORE re-arming errexit, which is itself a command).
driver_main() {
  local body="$1" status failed_stage
  local -a pipeline
  set +e
  if [ "${DRIVER_LOG_APPEND}" = "1" ]; then
    {
      set -e
      trap '_finish_stage "$?"' EXIT
      echo "=== ${DRIVER_NAME} $(date -u +%FT%TZ) ==="
      "${body}"
      _finish_stage 0
      trap - EXIT
      echo "=== done $(date -u +%FT%TZ) ==="
    } 2>&1 | tee -a "${LOG}"
  else
    {
      set -e
      trap '_finish_stage "$?"' EXIT
      echo "=== ${DRIVER_NAME} $(date -u +%FT%TZ) ==="
      "${body}"
      _finish_stage 0
      trap - EXIT
      echo "=== done $(date -u +%FT%TZ) ==="
    } 2>&1 | tee "${LOG}"
  fi
  pipeline=("${PIPESTATUS[@]}")
  status="${pipeline[0]}"
  if (( pipeline[1] != 0 )); then
    printf 'ERROR: %s could not write its run log (tee exit %s, body exit %s)\n' \
      "${DRIVER_NAME}" "${pipeline[1]}" "${status}" >&2
    if (( status != 0 )); then exit "${status}"; fi
    exit "${pipeline[1]}"
  fi
  set -e
  if [ "${status}" -ne 0 ]; then
    if [ -n "${DRIVER_STAGE_FILE}" ]; then
      failed_stage="$(cat "${STAGE_FILE}" 2>/dev/null)"
      echo "TODO: ${DRIVER_NAME} failed $(date -u +%FT%TZ) (stage=${failed_stage:-unknown} exit ${status}) — inspect ${LOG}" | tee -a "${LOG}"
    else
      echo "TODO: ${DRIVER_NAME} failed $(date -u +%FT%TZ) (exit ${status}) — inspect ${LOG}" | tee -a "${LOG}"
    fi
    exit "${status}"
  fi
}
