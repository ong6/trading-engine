# A drain's process can succeed with jobs left pending. Forward its log as it
# runs, and translate only its explicit partial-work marker to the job status.
checked_drain() {
  local -a status
  # WORK PARTIAL describes the stage, not a failed or unfinished driver process.
  "$@" --report-partial | awk '/^PARTIAL: / { partial=75; $0="WORK " $0 } { print; fflush() } END { exit partial+0 }' \
    && return 0
  status=("${PIPESTATUS[@]}")
  if (( status[0] != 0 )); then return "${status[0]}"; fi
  return "${status[1]}"
}
