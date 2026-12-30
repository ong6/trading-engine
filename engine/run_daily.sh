#!/usr/bin/env bash
# Nightly driver: refresh the universe, then collect the day's EOD bars.
# Calendar-gating lives inside collect.py (incremental mode exits 0 on holidays).
set -euo pipefail

# Shared preamble (engine/lib/driver.sh): resolve REPO_ROOT + cd, overlap guard
# (non-blocking flock on .nightly.lock), PY=, PYTHONUNBUFFERED, LOG=, stage
# breadcrumb, and the errexit/pipefail-safe tee wrap in driver_main.
DRIVER_NAME=run_daily
DRIVER_LOCK=.nightly.lock
DRIVER_LOCK_MSG="another run_daily is still running (lock held) — aborting this nightly"
DRIVER_LOG_PREFIX=run
DRIVER_LOG_APPEND=0   # the nightly log is truncated per day, not appended
DRIVER_STAGE_FILE=logs/.last_stage
source "$(dirname "${BASH_SOURCE[0]}")/lib/driver.sh"

# Seconds remaining before the 01:55 UTC enrichment cutoff (5 min ahead of
# 02:00 UTC daily-opportunity and 35 min ahead of 02:30 UTC run_p15_scoring).
# Between 01:55 and 04:30 UTC (the overnight producer window), return 0 so a
# late nightly skips slow enrichment rather than colliding with downstream jobs.
# Outside that window (e.g. a daytime manual run), cap at 12600s (3.5 h).
# TRADING_ENGINE_DAILY_CLOCK (a `date -d` string) is the test override.
_enrichment_budget_s() {
  local clock="${TRADING_ENGINE_DAILY_CLOCK:-now}"
  local h m s now_s cutoff_s window_end_s max_s rem
  read -r h m s <<< "$(date -u -d "${clock}" '+%H %M %S')"
  now_s=$(( 10#${h} * 3600 + 10#${m} * 60 + 10#${s} ))
  cutoff_s=$(( 1 * 3600 + 55 * 60 ))      # 01:55:00 UTC
  window_end_s=$(( 4 * 3600 + 30 * 60 ))  # 04:30:00 UTC
  max_s="${TRADING_ENGINE_ENRICHMENT_MAX_S:-12600}"
  if (( now_s >= cutoff_s && now_s < window_end_s )); then
    echo 0
    return 0
  fi
  if (( now_s < cutoff_s )); then
    rem=$(( cutoff_s - now_s ))
  else
    rem=$(( 86400 - now_s + cutoff_s ))
  fi
  if (( rem > max_s )); then
    rem="${max_s}"
  fi
  echo "${rem}"
}

_require_complete_checkout() {
  local marker
  for marker in rebase-merge rebase-apply; do
    if [ -d "$(git rev-parse --git-path "${marker}")" ]; then
      echo "ERROR: unfinished Git rebase (${marker}); resolve it before running the nightly"
      return 1
    fi
  done
}

body() {
  # Take only data from a configured upstream whose local tracking ref resolves:
  # the nightly never advances code (pinned code changes need their migrations,
  # which tools/auto_deploy.py runs). When every incoming commit touches only
  # data/, rebase onto it; otherwise run on the current code. Pin the remote and
  # branch explicitly so pull.rebase/pushRemote defaults cannot redirect it.
  _require_complete_checkout
  branch="$(git symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
  remote="$(git config --get "branch.${branch}.remote" 2>/dev/null || true)"
  merge_ref="$(git config --get "branch.${branch}.merge" 2>/dev/null || true)"
  remote_branch="${merge_ref#refs/heads/}"
  upstream_ref="$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null || true)"
  remote_exists=0
  if [ "${remote}" = "." ]; then
    remote_exists=1
  elif [ -n "${remote}" ] && git remote get-url "${remote}" >/dev/null 2>&1; then
    remote_exists=1
  fi
  if [ -n "${branch}" ] && [ -n "${remote}" ] \
      && [ "${merge_ref}" != "${remote_branch}" ] \
      && [ "${remote_exists}" -eq 1 ] \
      && [ -n "${upstream_ref}" ] \
      && git rev-parse --verify --quiet "${upstream_ref}^{commit}" >/dev/null; then
    if git fetch --quiet "${remote}" "${remote_branch}"; then
      incoming="$(git rev-list "HEAD..${upstream_ref}")"
      code_paths=""
      for commit in ${incoming}; do
        code_paths="${code_paths}$(git diff-tree --no-commit-id --name-only -r -m "${commit}" | grep -v '^data/' || true)"
      done
      if [ -z "${incoming}" ]; then
        echo "INFO: no incoming commits from ${upstream_ref}"
      elif [ -n "${code_paths}" ]; then
        echo "INFO: ${upstream_ref} carries code changes; running on the current code (the deployer advances it)"
      elif ! git rebase --quiet --autostash "${upstream_ref}"; then
        git rebase --abort 2>/dev/null || true
        _require_complete_checkout
        echo "WARN: git rebase --autostash ${upstream_ref} failed; continuing with local state"
      fi
    else
      echo "WARN: git fetch ${remote} ${remote_branch} failed; continuing with local state"
    fi
  else
    echo "INFO: no usable upstream configured; skipping pull"
  fi

  # universe.py raises if nasdaqtraded.txt is unreachable after retries; a stale
  # universe table (from a prior run) is fine since collect reads it from DuckDB,
  # so never let a failed refresh abort the whole nightly under set -e.
  stage universe
  "${PY}" -m engine.universe || echo "WARN: universe refresh failed; continuing with existing universe table"
  stage collect
  "${PY}" -m engine.account_watch \
    || echo "WARN: account freshness failed"
  "${PY}" -m server.p15_incremental_collect

  # --- Corporate actions: fetch, then reconcile. MUST run before screen and
  # league, because the league steps the books against `prices` and a stored
  # scale break makes a held name look like it crashed ~(1−1/ratio) overnight.
  #
  # Fatality semantics differ between the two on purpose:
  #  * the FETCH is warn-and-continue. It is a network call, and a night with no
  #    fresh actions data is not a night with wrong data: the reconciler still
  #    adjudicates everything already stored, and the independent >40%-move
  #    tripwire fires regardless of whether the fetch succeeded. Failing the
  #    nightly on a Yahoo hiccup would cost fills and league continuity for no
  #    correctness gain.
  #  * the RECONCILE is FATAL (deliberately un-`||`-guarded under set -e). If it
  #    cannot run we do not know whether the price scale the league is about to
  #    trade on is coherent, and trading on a broken scale is strictly worse than
  #    skipping a night. Note that a skipped_sanity verdict is NOT a failure — it
  #    is the designed "never guess" outcome and surfaces as a TODO breadcrumb in
  #    this log plus an audit_log row.
  stage actions
  "${PY}" -m engine.actions --mode incremental \
    || echo "WARN: corporate-actions fetch failed (exit $?) — reconcile still runs over stored actions; the >40% move tripwire is independent of this fetch"
  # A move near a split ratio is refused until an actions answer from a later night is stored.
  # Ask again now, before the books are marked; a failure leaves the bar for the next night.
  stage recheck-refused
  "${PY}" -m engine.collect --recheck-refused \
    || echo "WARN: recheck of refused prices failed (exit $?) — those names keep their last admitted close"
  stage reconcile
  "${PY}" -m engine.actions --mode reconcile

  # Freeze one breadth-qualified market date for both screen and league. A
  # partial batch or stray phantom quote may remain in prices for audit, but it
  # must not advance paper state. The resolver requires >=90% of active liquid
  # names (and >=1,000 names for a production-sized universe) to have real bars.
  stage market-date
  market_date="$("${PY}" -m engine.market_date)"
  if [[ ! "${market_date}" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
    echo "ERROR: invalid breadth-qualified market date: ${market_date}"
    return 1
  fi
  echo "INFO: breadth-qualified market date ${market_date}"

  # rank universe + trend template, write screens/eod. --skip-if-done: on a
  # weekend/holiday run collect no-ops so market_date is already screened — no-op
  # cleanly (exit 0) instead of aborting the nightly; real failures still exit 1.
  stage screen
  "${PY}" -m engine.screen --date "${market_date}" --skip-if-done

  # Paper league (exec-design §1 nightly order: … → screen → league → report → sync).
  # --init is idempotent (creates only absent portfolios); the step writes
  # data/reports/league.md + league.csv itself. --skip-if-done keeps a weekend/
  # holiday re-run (market_date unchanged) a clean exit 0; a real error still fails
  # the nightly loudly via set -e / PIPESTATUS below.
  stage league
  "${PY}" -m sim.league --date "${market_date}" --init --skip-if-done

  # Evaluate the selected strategy's frozen forward-paper kill rule. This is a
  # read-only monitor: it writes a report and never retires/promotes a book or
  # submits an order. A partial (<12 month) record stays ACCUMULATING.
  stage forward-review
  "${PY}" -m engine.forward_review \
    || echo "WARN: forward paper review failed (exit $?) — league state is unchanged"

  # Freeze and monitor raw 12-1 momentum against the screen benchmark. Until
  # both books execute their 2026-09-30 signal at the next open this writes a
  # safe WAITING report; like the sector monitor it is read-only and fail-soft.
  stage xs-forward-review
  "${PY}" -m engine.xs_forward_review \
    || echo "WARN: XS forward paper review failed (exit $?) — league state is unchanged"

  # --- E1 forward (out-of-sample) experiment record (§12.3). Milliseconds of
  # work — one SPY row per Monday — so it runs INLINE here rather than through
  # the farm queue. Position matters twice:
  #  * AFTER league, so it sits with the rest of the forward evidence;
  #  * BEFORE sync, so the regenerated report is committed the same night
  #    (the farm section runs post-sync and would miss the commit by a day).
  # Non-fatal by design: experiment reporting must NEVER block trading data.
  # On a non-Monday this is a no-op that just refreshes the report.
  stage experiment
  "${PY}" -m farm.experiment_runner --id e1-spy-monday \
    || echo "WARN: E1 forward experiment runner failed (exit $?) — no trading data" \
            "is affected; the runner is idempotent and will pick the Monday up" \
            "on the next run"

  # Sync is best-effort: a failure must NOT fail the nightly — the league/screen
  # results are already safe in DuckDB + data/ and will re-stage next nightly.
  stage sync
  "${PY}" -m engine.sync || echo "WARN: sync failed (exit $?) — league/screen results are safe in DuckDB + data/; will re-stage next nightly"

  # --- EOD price cross-check against a SECOND, independent source (Nasdaq's own
  # quote-history API). Samples ~40 names + the core ETFs + everything a league
  # book actually holds, and compares the last 5 sessions of OHLC against the
  # store. It NEVER writes a price row and NEVER corrects one: the store has a
  # single price source, and the risk it cannot see is yfinance being silently
  # WRONG (bad split adjustment, stale bar, restated close) rather than
  # yfinance being down — collect is incremental and resumable, so an outage
  # costs a day, while a bad price costs fills.
  #
  # Placement: AFTER league and sync, so it can never delay a trade or a commit.
  # The verifier starts first, materializes its store slice, then releases fd 7;
  # only then may the farm take DuckDB's writer lock. Its network work and the
  # farm drain run concurrently without violating the one-writer discipline.
  #
  # Non-fatal by construction — the script itself always exits 0 (the retired news-analyst driver's
  # posture: a network failure or a source change logs a breadcrumb and leaves
  # the nightly untouched), and the `||` is belt-and-braces under set -e.
  # Its only output is the `price_verify` key of data/_meta.json, merged. That
  # key is written after sync, so it reaches git on the FOLLOWING night's commit
  # — acceptable for an observability stage; moving it earlier would put a
  # multi-minute network call in front of the league's own commit.
  stage verify-and-farm
  verify_release_lock="${REPO_ROOT}/logs/.verify-prices-reader.lock"
  exec 7>"${verify_release_lock}"
  flock -x 7
  "${PY}" -m engine.verify_prices --sample 40 --sessions 5 --release-lock-fd 7 &
  verify_pid=$!
  exec 7>&-

  # --- Farm work: LOWEST priority (§12.7 — the nightly loop preempts the farm).
  # It waits only for the verifier's short read phase, then overlaps the network
  # phase. Only the fast core nightly miners (intraday, signals, earnings; ~100s)
  # enqueue and drain before snapshot publication; heavy background enrichment
  # jobs (fundamentals ~75 min, tradingview_history, manual actions backfills)
  # run after `stage snapshot` has published and released `.nightly.lock` so a
  # Friday or Monday backlog never blocks snapshot freshness.
  (
    exec 7>"${verify_release_lock}"
    flock -x 7
    set +e
    echo "--- farm (post-sync, lowest priority §12.7): fast nightly mining enqueue + drain ---"
    # The enqueue POLICY (intraday 100, signals 105 incremental, earnings 110,
    # fundamentals 120 on Fridays UTC, bounded TradingView history 130) lives in
    # engine/queue_runner.py
    # `nightly_plan` since 2026-09-03 — tested in tests/test_queue_runner.py
    # rather than expressed in bash. Every job is attempted even if one refuses.
    "${PY}" -m engine.queue_runner --enqueue-nightly --kinds intraday,signals,earnings
    en=$?
    # --skip-parallel-safe (2026-10-20): the nightly drains only the
    # store-writing kinds. Research kinds (walkforward, backtest, sweep,
    # capital_sensitivity) stay pending for the driver that owns them.
    # Pre-snapshot drain is further limited to the fast core nightly miners;
    # slow enrichment jobs drain in `stage farm-enrichment` after snapshot.
    "${PY}" -m engine.queue_runner --run --skip-parallel-safe --kinds intraday,signals,earnings
    rn=$?
    if [ "${en}" -ne 0 ] || [ "${rn}" -ne 0 ]; then
      echo "WARN: farm section had failures (enqueue-nightly=${en} run=${rn})" \
           "— nightly NOT failed; collect/screen/league/sync already succeeded"
    else
      echo "INFO: farm section OK (fast nightly mining enqueued + drained)"
    fi
    exit 0
  )

  verify_status=0
  wait "${verify_pid}" || verify_status=$?
  if [ "${verify_status}" -ne 0 ]; then
    echo "WARN: price verify exited non-zero (exit ${verify_status}) — it is designed to" \
         "exit 0 on every failure path, so this means the script itself" \
         "broke; no trading data is affected"
  fi

  stage snapshot
  # Hand fd 9 to the publisher without an unlocked gap for queued writers.
  # It unlocks the shared description after capture (also on early failure),
  # including the parent and tee aliases. fd 6 keeps the run guard through done.
  "${PY}" -m tools.publish_snapshot --held-lock .nightly.lock --release-lock-fd 9 \
    || echo "WARN: read-only snapshot publication failed; nightly outputs remain complete"
  # A killed publisher cannot run its unlock handler. Release the parent's
  # shared description too; this does not affect a later owner's flock.
  flock -u 9

  # --- Heavy background enrichment (post-snapshot, .nightly.lock released).
  # Enqueues slow nightly enrichment (fundamentals Fridays, tradingview_history
  # when enabled) and drains any remaining non-parallel-safe store-writing jobs
  # (including backlog fundamentals or manual actions backfills) inside the
  # nightly run window (keeping Friday postflight evidence timestamps inside
  # [started_at, finished_at]) without delaying snapshot publication.
  # Bounded strictly before 01:55 UTC so a backlog drain never collides with
  # 02:00 UTC daily-opportunity or 02:30 UTC run_p15_scoring.sh's snapshot lock.
  stage farm-enrichment
  enrichment_did_work=0
  enrichment_timed_out=0
  enrichment_budget_s="$(_enrichment_budget_s)"
  if [ "${enrichment_budget_s}" -le 0 ]; then
    echo "INFO: farm-enrichment skipped — past 01:55 UTC cutoff ($(date -u -d "${TRADING_ENGINE_DAILY_CLOCK:-now}" '+%H:%M') UTC)"
  else
    enrichment_out="${REPO_ROOT}/logs/.farm-enrichment.${DRIVER_RUN_ID}"
    : > "${enrichment_out}"
    enrichment_rc=0
    (
      set +e
      echo "--- farm-enrichment (post-snapshot): slow enrichment enqueue + drain (budget ${enrichment_budget_s}s) ---"
      "${PY}" -m engine.queue_runner --enqueue-nightly --kinds fundamentals,tradingview_history 2>&1 \
        | tee "${enrichment_out}"
      en=${PIPESTATUS[0]}
      TRADING_ENGINE_DRAIN_BUDGET_S="${enrichment_budget_s}" \
        timeout --kill-after=30 "${enrichment_budget_s}" \
        "${PY}" -m engine.queue_runner --run --skip-parallel-safe 2>&1 \
        | tee -a "${enrichment_out}"
      rn=${PIPESTATUS[0]}
      if [ "${rn}" -eq 124 ]; then
        echo "WARN: farm-enrichment drain hit 01:55 UTC cutoff (timeout ${enrichment_budget_s}s)" \
             "— leaving remaining work pending for next drain; nightly NOT failed"
        exit 124
      elif [ "${en}" -ne 0 ] || [ "${rn}" -ne 0 ]; then
        echo "WARN: farm-enrichment section had failures (enqueue-nightly=${en} run=${rn})" \
             "— nightly NOT failed; snapshot is already published"
      else
        echo "INFO: farm-enrichment OK (slow enrichment enqueued + remaining store-writing jobs drained)"
      fi
      exit 0
    ) || enrichment_rc=$?
    if [ "${enrichment_rc}" -eq 124 ]; then
      enrichment_timed_out=1
    fi
    if grep -qE '^\[queue\] (enqueued job |--- running job |reclaimed stale running job |superseded |job [0-9]+ .*(refused|failed|FAILED|done|TIMEOUT))' "${enrichment_out}"; then
      enrichment_did_work=1
    fi
    rm -f -- "${enrichment_out}"
  fi

  # If farm-enrichment actually enqueued or executed work and we are still
  # before 01:55 UTC (and did not hit the drain cutoff timeout), republish the
  # snapshot so jobs-table state (e.g. Friday's fundamentals job_id + status)
  # and data/_meta.json stay coherent even if Saturday's p15-scoring skips.
  # (.nightly.lock was already released during `stage snapshot` above.)
  if [ "${enrichment_did_work}" -eq 1 ]; then
    post_enrichment_budget_s="$(_enrichment_budget_s)"
    if [ "${enrichment_timed_out}" -eq 0 ] && [ "${post_enrichment_budget_s}" -gt 0 ]; then
      stage snapshot-enrichment
      "${PY}" -m tools.publish_snapshot \
        || echo "WARN: post-enrichment snapshot publication failed; enrichment outputs remain in store"
    else
      echo "INFO: post-enrichment snapshot skipped — past 01:55 UTC cutoff"
    fi
  fi

}

driver_main body
