#!/usr/bin/env python
"""§12.7 job-queue runner — one DuckDB `jobs` table, no ad-hoc worker pools.

Every heavy job (backfill, market-data archive, backtest sweeps, and walk-forwards)
is enqueued as a row and drained here. Store-writing jobs run one at a time;
intraday, signals, earnings, fundamentals, and actions are supervised children that
lease the writer for checkpoints, while other store writers run in-process. Explicitly
``parallel_safe`` research jobs may run in isolated, read-only child processes,
capped at eight workers and by the combined memory budget. ``JOB_TYPES`` is the
dispatch and resource-policy boundary.

Before starting ANY job the runner enforces the §12.7 guards and logs honestly:
  * re-nice self to 19 + ionice class 3 (best-effort);
  * 5-min load > 28 OR free RAM < 8 GiB  -> start nothing, leave pending, exit 0
    (the runner is re-invoked later; jobs are resumable so pausing is safe);
  * a job whose declared memory need > 48 GiB would blow the engine budget
    -> refuse that job with an error; parallel batch width is also reduced to
    keep the sum of declared worker memory within 48 GiB;
  * disk watchdog: store/ excluding snapshots/ > 90 GiB soft -> set _meta.json
    disk_warning (merge), and snapshots/ over its own cap -> snapshot_disk_warning;
    store/ including snapshots > 120 GiB hard OR root free < 10 GiB -> refuse
    archive-type jobs; the store volume must also retain 70 GiB plus twice the
    primary's bytes (including WAL), leaving room for publication and recovery
    (EOD collection is the last thing to stop; here we only gate archive jobs).

CLI:
  queue_runner.py --enqueue <type> [--params JSON] [--priority N] [--mem-mb MB]
                                    [--timeout-s S]
  queue_runner.py --enqueue-nightly [--date YYYY-MM-DD | --weekday 1-7] [--dry-run]
                              the nightly's mining policy (see nightly_plan)
  queue_runner.py --run       drain pending jobs (respecting the guards); optional
                              --run-kind K --run-params JSON limits execution,
                              --kinds K[,K] limits it to whole kinds,
                              --skip-parallel-safe leaves research kinds pending
                              (the nightly), --report-partial prints a PARTIAL:
                              marker when selected jobs were left undone
  queue_runner.py --status    print the jobs table
Common: --db (default store/market.duckdb), --meta (default data/_meta.json).

Per-job timeout (2026-09-03): every row carries `timeout_s` (NULL = the kind's
default in JOB_TYPES). It is enforced on child processes, including the long
HTTP miners and parallel research batches — a timed-out child is killed and the
row goes `failed`. Other in-process store-writing kinds cannot be killed from
inside the same process; they remain bounded by the drain budget as before.

Supersede (2026-09-03): a kind flagged `supersedes` in JOB_TYPES marks older
pending rows of the SAME kind with DIFFERENT params 'superseded' when a new one
is enqueued (identical params still dedup as before), so a guard-tripped night
cannot leave a stack of stale variants to drain later.

Research isolation (2026-10-20): `parallel_safe` research rows run only in
drains that select them. The weekday nightly passes --skip-parallel-safe, so a
weekend leftover can no longer land in Monday's drain and overlap the 02:30
scoring or 13:05 pre-open. Their children read the published snapshot
(store/snapshots/market-latest.duckdb) when it is fresh, so they no longer hold
a read-only handle that blocks every live writer for hours.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb

from engine.lib import db, snapshots, store_limits
from engine.lib import resources as rsc
from engine.lib.settings import META_PATH as DEFAULT_META
from engine.lib.settings import REPO_ROOT, STORE_DIR
from engine.lib.util import table_exists

# §12.7 caps
# 5-min load ceiling. Kept at 28 after measurement (2026-08-20): a width-8
# parallel batch of replay workers at 4 DuckDB threads each sustains ~2.5-3
# cores per worker (~20-24 load incl. nightly stages), and even a deliberate
# 16-worker burst only pushed the 5-MIN average to ~16 (1-min hit 28.4). The
# guard EXITS the drain when nothing of ours is running, so margin matters:
# tripping it on a Sunday grid parks the remaining jobs until the next Sunday
# (the nightly skips research rows since 2026-10-20). Inside a rolling pool it
# only holds launches while workers run (RESOURCE_SETTLE_S). Raising it is
# not needed for width 8 and would erode the §12.7 promise that the farm never
# starves the nightly or the interactive API (~24 of 32 cores for the farm).
LOAD_5MIN_MAX = 28.0
FREE_RAM_MIN_GB = 8.0       # refuse to start below this much free RAM
ENGINE_RAM_BUDGET_MB = 48000  # one in-process job or combined parallel batch
STORE_SOFT_GB = rsc.STORE_SOFT_GB  # soft cap on store/ minus snapshots/ -> warn
STORE_HARD_GB = 120.0       # operational capacity on the current store volume
ROOT_FREE_MIN_GB = 10.0     # refuse archive jobs below this root free space
# Concurrency for `parallel_safe` job kinds ONLY (see JOB_TYPES). Default 1 =
# the historical strictly-sequential drain; nothing changes unless --jobs is
# passed. Capped so a wide fan-out cannot starve the box or blow the RAM
# budget: each walkforward/backtest/sweep worker declares 4.5 GB (measured
# 2026-08-20, see JOB_TYPES).
#
# Width 8 chosen from measurement (2026-08-20, 32-core box, baseline load ~6
# incl. one live sweep worker at ~3.7 cores): a fixed unit of 8 identical
# 1-fold ew_benchmark replays ran at 205 jobs/h with 2 workers x 8 DuckDB
# threads, 355 with 4x4, 505 with 8x2, and 523 with 8x4 — width, not threads,
# is the throughput lever. 16 workers measured 670 jobs/h but drove the 1-min
# load to 28.4 and would put 16 x 3.4 GB = ~54 GB of real peak RSS on a 62 GB
# box for production 10-fold jobs — infeasible. 8 wide keeps sustained load
# ~20-24 with the nightly's own stages on top, under LOAD_5MIN_MAX with margin.
PARALLEL_JOBS_MAX = 8
# Seconds between launching successive workers in the pool. See the stagger
# comment in _run_parallel_pool: the RSS peak is front-loaded into
# build_scratch, so simultaneous starts stack every peak at the same instant.
BATCH_STAGGER_S = 4.0
# How long the drain waits to reacquire the write lock after a parallel pool.
# Must exceed the longest single writer stage a nightly can hold (collect,
# ~4 min) or a batch that ends inside that window sinks the whole drain.
BATCH_REACQUIRE_WAIT_S = 900.0

# Wall-clock ceiling for a single drain (env-tunable). Once elapsed exceeds this
# we STOP starting new jobs and exit 0, leaving them pending for the next drain —
# an in-flight job is never killed (its timeout_s bounds it), so a driver's real
# end is budget + the longest selected timeout_s.
DRAIN_BUDGET_DEFAULT_S = 4 * 3600  # 4 hours

# Per-job wall-clock ceiling when a kind declares none (see JOB_TYPES
# `timeout_s`). 4 h = the drain budget: generous, and no kind has ever
# legitimately needed longer except a sweep grid.
TIMEOUT_DEFAULT_S = 4 * 3600
# The pool's resource guard no longer latches (2026-10-20). Its own workers are
# part of the 5-min load, so while any worker runs a tripped guard only holds
# further launches. With the pool idle it waits this long for the 5-min average
# to decay (~95% in 15 min) before deferring the rest. On 2026-10-19 the latch
# left the pool idle for hours: 4 done, 4 timed out, 10 deferred.
RESOURCE_SETTLE_S = 15 * 60
# A parallel_safe child reads the published snapshot only when it is at most
# this old. Four days spans a weekend plus a missed nightly; anything older
# falls back to the live store (with a warning) rather than replay stale data.
RESEARCH_SNAPSHOT_MAX_AGE_S = 4 * 86400
# Line prefix the scheduled-driver log parser (server/driver_log.py) reads as
# "the run finished but its drain left selected work undone".
PARTIAL_MARKER = "PARTIAL: "
WF_SCRATCH_ROOT = REPO_ROOT / "scratch"
WF_ACTIVE_LOCK = ".active.lock"
WF_KEEP_MARKER = ".keep"
WF_SHARED_RUN_ENV = "TRADING_ENGINE_WF_SHARED_RUN"


# --------------------------------------------------------------------------- #
# dispatch table — the seam for new job types (backtest sweeps plug in here)
# --------------------------------------------------------------------------- #
def _load_intraday():
    from engine import intraday
    return intraday.run


def _load_intraday_connection_narrowed():
    from engine import intraday
    return intraday.run_connection_narrowed


def _load_fundamentals():
    from engine import fundamentals
    return fundamentals.run


def _load_fundamentals_connection_narrowed():
    from engine import fundamentals
    return fundamentals.run_connection_narrowed


def _load_earnings():
    from engine import earnings
    return earnings.run


def _load_earnings_connection_narrowed():
    from engine import earnings
    return earnings.run_connection_narrowed


def _load_actions():
    from engine import actions
    return actions.run


def _load_actions_connection_narrowed():
    from engine import actions
    return actions.run_connection_narrowed


def _load_signals():
    from engine import signals
    return signals.run


def _load_signals_connection_narrowed():
    from engine import signals
    return signals.run_connection_narrowed


def _load_experiment():
    from farm import experiment
    return experiment.run_job


def _load_experiment_forward():
    from farm import experiment_runner
    return experiment_runner.run_job


def _load_backtest():
    from farm.backtest import replay
    return replay.run_job


def _load_sweep():
    from farm.sweep import sweep
    return sweep.run_job


def _load_walkforward():
    from farm.walkforward import runner
    return runner.run_job


def _load_capital_sensitivity():
    from farm import capital_sensitivity
    return capital_sensitivity.run_job


def _load_tradingview_history_connection_narrowed():
    from engine import tradingview_history_archive
    return tradingview_history_archive.run_connection_narrowed


JOB_TYPES: dict[str, dict] = {
    # type      loader (lazy)        archive?  default declared memory (MB)
    # Optional keys:
    #   parallel_safe  read-only on the store -> may batch as a subprocess
    #   timeout_s      per-job ceiling (default TIMEOUT_DEFAULT_S). Rule: 3x the
    #                  measured typical where BUILDLOG states one, else 4 h.
    #   supersedes     a new enqueue marks older pending rows of this kind with
    #                  different params 'superseded' (see cmd_enqueue)
    #
    # intraday: the archive universe is top-500 dollar-volume ∪ the LATEST
    # screen's passers, so a pending pull left over from a guard-tripped night
    # is obsolete the moment tonight's is enqueued — hence supersedes.
    "intraday":     {"loader": _load_intraday,     "archive": True,  "mem_mb": 4000,
                     "supersedes": True, "releases_writer": True,
                     "detached_loader": _load_intraday_connection_narrowed},
    # fundamentals ~70-80 min full pass (BUILDLOG 2026-07-18) -> 3x = 4 h.
    "fundamentals": {"loader": _load_fundamentals, "archive": True,  "mem_mb": 2000,
                     "timeout_s": 4 * 3600, "releases_writer": True,
                     "detached_loader": _load_fundamentals_connection_narrowed},
    # earnings ~50-70 min/day (BUILDLOG 2026-07-18) -> 3x ≈ 3.5 h, rounded to 4 h.
    "earnings":     {"loader": _load_earnings,     "archive": True,  "mem_mb": 1000,
                     "timeout_s": 4 * 3600, "releases_writer": True,
                     "detached_loader": _load_earnings_connection_narrowed},
    # actions backfill ~1.5-2 h over 12k names (BUILDLOG 2026-07-29) -> 3x = 6 h.
    "actions":      {"loader": _load_actions,      "archive": True,  "mem_mb": 1000,
                     "timeout_s": 6 * 3600, "releases_writer": True,
                     "detached_loader": _load_actions_connection_narrowed},
    # Macro/regime signal collector. archive=False: `macro_signals` is a few tens
    # of thousands of small rows a year, nothing the disk watchdog needs to gate.
    # The nightly (incremental) pass is a handful of small HTTP fetches plus one
    # session of breadth SQL; a --mode backfill job is the heavy one and is run
    # by hand, not by cron.
    "signals":      {"loader": _load_signals,      "archive": False, "mem_mb": 500,
                     "releases_writer": True,
                     "detached_loader": _load_signals_connection_narrowed},
    "tradingview_history": {"loader": lambda: None, "archive": True, "mem_mb": 500,
                            "releases_writer": True, "timeout_s": 4 * 3600,
                            "detached_loader": _load_tradingview_history_connection_narrowed},
    "experiment":   {"loader": _load_experiment,   "archive": False, "mem_mb": 2000},
    # Forward (out-of-sample) experiment record. Milliseconds of work, so the
    # nightly runs it inline after the league (see run_daily.sh) rather than
    # queueing it; this entry exists so a missed night can be replayed through
    # the normal job path.
    "experiment_forward": {"loader": _load_experiment_forward,
                           "archive": False, "mem_mb": 500},
    # §12.3 historical-backtest farm: one (book, window) replay per job on a
    # scratch copy of the store. archive=False — a backtest writes only into
    # scratch/ (deleted per job) and data/reports/, never into store/, so the
    # disk watchdog's archive gate does not apply to it; the guard that matters
    # is the load/RAM one, which applies to every job.
    # mem_mb 8000 -> 4500 (2026-08-20): measured, not guessed. A live 10-fold
    # sweep worker's lifetime peak RSS (VmHWM) after 4.5 h of a full grid was
    # 3,409 MB; a 2-fold walkforward replay peaked at 2,308 MB (1s sampling —
    # the peak is the build_scratch parquet export, first ~15 s). 4500 MB =
    # measured worst case +32% headroom. The old 8000 was a 5.3x over-
    # declaration of steady-state and throttled batches to 48000//8000 = 6.
    "backtest":     {"loader": _load_backtest,     "archive": False, "mem_mb": 4500,
                     "parallel_safe": True},
    # §12.3 weekly walk-forward re-validation: one job per ACTIVE league book,
    # every fold replayed on a scratch copy. archive=False for the same reason
    # as `backtest` — it writes scratch/ (deleted per job) and data/reports/,
    # never store/. Feeds the Sunday review loop (execution design §6).
    # mem_mb 4500: same measurement as `backtest` above (2026-08-20).
    # timeout_s 7 h (2026-10-20): the 4 h default killed jobs 835-866 on
    # 2026-10-19 ("timeout: killed after 14400s") under the v2 replay slowdown.
    # The 2026-10-18 06:00 grid (18 books, width 8) drained in 2.8 h, so no
    # book took longer; the slowest is ~2.3 h, and 3x ≈ 7 h. The Sunday
    # driver's 8 h launch budget + 7 h ends by ~21:00 UTC Sunday.
    "walkforward":  {"loader": _load_walkforward,  "archive": False, "mem_mb": 4500,
                     "parallel_safe": True, "timeout_s": 7 * 3600},
    "capital_sensitivity": {"loader": _load_capital_sensitivity,
                            "archive": False, "mem_mb": 4500,
                            "parallel_safe": True,
                            "timeout_s": 24 * 3600},
    # Parameter sweep over an existing strategy class (farm/sweep/sweep.py). Same
    # profile as walkforward -- read-only on the store, writes only scratch/ and
    # data/reports/sweeps/ -- so it batches the same way. One job = one GRID, and
    # the grid runs its candidates in-process, so the batch width multiplies with
    # the candidate count: keep sweep jobs to a couple per drain.
    # mem_mb 4500: measured on THIS kind — the live meanrev sweep worker's
    # VmHWM was 3,409 MB four+ hours into a 10-fold grid (2026-08-20).
    # timeout_s: a single grid worker was measured 4.5 h+ into a 10-fold grid
    # (2026-08-20) and the Saturday drain budget is 12 h -> 3x ≈ 14 h.
    "sweep":        {"loader": _load_sweep,        "archive": False, "mem_mb": 4500,
                     "parallel_safe": True, "timeout_s": 14 * 3600},
}


def default_timeout_s(kind: str) -> int:
    """The kind's declared ceiling, else TIMEOUT_DEFAULT_S."""
    return int(JOB_TYPES.get(kind, {}).get("timeout_s", TIMEOUT_DEFAULT_S))


def _is_parallel_safe(kind: str) -> bool:
    return bool(JOB_TYPES.get(kind, {}).get("parallel_safe"))


def supersede_stale_pending(con, kind: str, older_than_s: float, reason: str, *,
                            dry_run: bool = False) -> list[int]:
    """Mark pending rows of `kind` created more than `older_than_s` ago 'superseded'.

    For cohort kinds whose rows differ in params per member (the walk-forward
    grid enqueues one row per book), so `supersedes` cannot express "last
    week's leftovers are obsolete once this week's grid is enqueued".
    """
    if not table_exists(con, "jobs"):  # a dry run against a fresh store
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_s)
    stale = [jid for (jid,) in con.execute(
        "SELECT id FROM jobs WHERE kind = ? AND state IN ('queued', 'pending') "
        "AND created_at < ? ORDER BY id",
        [kind, cutoff],
    ).fetchall()]
    for jid in stale:
        print(f"[queue] {'would supersede' if dry_run else 'superseded'} stale "
              f"pending job {jid} ({kind}) — {reason}")
        if not dry_run:
            _set_state(con, jid, "superseded", last_error=reason)
    return stale


def ensure_schema(con) -> None:
    """Base + queue schema plus the runner-owned `timeout_s` column.

    ADD COLUMN IF NOT EXISTS, so it is safe against the live single-writer store
    and against the pre-2026-09-03 rows (they read NULL = kind default).
    """
    db.init_schema(con)
    db.init_queue_schema(con)
    con.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS timeout_s INTEGER")


# --------------------------------------------------------------------------- #
# nightly enqueue policy (moved out of run_daily.sh's bash, 2026-09-03)
# --------------------------------------------------------------------------- #
# Priorities: the nightly loop preempts the farm (§12.7) and these three/four
# mining jobs sit ahead of every research kind (backtests 140-165, walk-forward
# 170-176, sweeps 900). signals sits between intraday and earnings; nothing in
# the fatal path depends on it (the collector warns-and-continues per source,
# the book votes 0 on any series it cannot see). fundamentals is weekly, Friday
# (ISO weekday 5, UTC — the nightly is a weekday 22:30 UTC cron), so the
# point-in-time rows land on week-close data.
NIGHTLY_PLAN = (
    # kind, priority, params (exact string: dedup compares the stored text)
    ("intraday", 100, "{}"),
    ("signals", 105, '{"mode": "incremental"}'),
    ("earnings", 110, "{}"),
    ("tradingview_history", 130,
     '{"cohort_id":"liquid-current-v1","start":"2022-01-01","max_chunks":50}'),
)
NIGHTLY_FRIDAY_PLAN = (
    ("fundamentals", 120, "{}"),
)
COLLECTION_POLICY_PATH = REPO_ROOT / "server/collection-policy.json"


def _tradingview_history_collection_enabled(
    policy_path: Path = COLLECTION_POLICY_PATH,
) -> bool:
    try:
        policy = json.loads(policy_path.read_text())
    except (OSError, ValueError) as exc:
        raise RuntimeError("collection policy is unreadable") from exc
    if (not isinstance(policy, dict)
            or set(policy) != {"schema_version", "tradingview_history"}
            or policy["schema_version"] != 1
            or not isinstance(policy["tradingview_history"], bool)):
        raise RuntimeError("collection policy is invalid")
    return policy["tradingview_history"]


def nightly_plan(day: date | None = None, *, weekday: int | None = None,
                 kinds: set[str] | None = None,
                 ) -> list[tuple[str, int, str]]:
    """What the nightly enqueues on `day` (UTC today by default).

    `weekday` (ISO 1=Mon..7=Sun) overrides the date's weekday — the test/CLI
    knob. Optional `kinds` narrows the plan to a subset of job kinds (so the
    nightly can enqueue/drain fast core miners before publishing its snapshot
    and defer slow enrichment miners until after). Returns [(kind, priority,
    params_json)] in enqueue order.
    """
    if weekday is None:
        weekday = (day or datetime.now(timezone.utc).date()).isoweekday()
    if not 1 <= int(weekday) <= 7:
        raise ValueError(f"weekday must be 1..7 (ISO), got {weekday}")
    plan = [item for item in NIGHTLY_PLAN
            if item[0] != "tradingview_history"
            or _tradingview_history_collection_enabled()]
    if int(weekday) == 5:
        plan += list(NIGHTLY_FRIDAY_PLAN)
    if kinds is not None:
        plan = [item for item in plan if item[0] in kinds]
    return plan


def cmd_enqueue_nightly(con, day: date | None = None, *, weekday: int | None = None,
                        kinds: set[str] | None = None,
                        dry_run: bool = False) -> int:
    """Enqueue the nightly plan; exit non-zero if ANY enqueue refused.

    Every job is attempted even after a refusal (the bash section did the same
    and reported the per-job codes), so one bad enqueue never starves the rest.
    """
    plan = nightly_plan(day, weekday=weekday, kinds=kinds)
    wd = weekday if weekday is not None else (day or datetime.now(timezone.utc).date()).isoweekday()
    summary = ", ".join(f"{k}@{p}" for k, p, _ in plan) or "(none)"
    print(f"[queue] nightly plan (ISO weekday {wd}{', Friday: +fundamentals' if wd == 5 else ''}"
          f"{', DRY RUN' if dry_run else ''}): {summary}")
    worst = 0
    for kind, prio, params in plan:
        rc = cmd_enqueue(con, kind, params, prio, None, dry_run=dry_run)
        if rc != 0:
            print(f"[queue] nightly enqueue of {kind} failed (rc={rc})")
            worst = max(worst, rc)
    return worst


# --------------------------------------------------------------------------- #
# jobs table helpers
# --------------------------------------------------------------------------- #
def _next_id(con) -> int:
    return con.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM jobs").fetchone()[0]


def _set_state(con, jid: int, state: str, *, progress: str | None = None,
               last_error: str | None = None) -> None:
    con.execute(
        "UPDATE jobs SET state = ?, updated_at = ?, "
        "progress = COALESCE(?, progress), last_error = COALESCE(?, last_error) "
        "WHERE id = ?",
        [state, datetime.now(timezone.utc), progress, last_error, jid],
    )


def _parse_params(value: str):
    """Strictly parse queue JSON; Python's non-standard NaN/Infinity are forbidden."""
    def reject_constant(constant: str):
        raise ValueError(f"non-finite JSON constant {constant}")

    return json.loads(value, parse_constant=reject_constant)


def _canonical_params(value: str) -> str:
    return json.dumps(_parse_params(value), sort_keys=True, separators=(",", ":"))


def _same_params(left: str, right: str) -> bool:
    """Compare parameters by canonical JSON, preserving bool/number distinctions."""
    try:
        return _canonical_params(left) == _canonical_params(right)
    except (TypeError, ValueError, json.JSONDecodeError):
        return left == right


def cmd_enqueue(con, jtype: str, params: str, priority: int, mem_mb: int | None,
                timeout_s: int | None = None, *, dry_run: bool = False,
                once: bool = False) -> int:
    """Insert one pending job. Returns a process exit code (0 ok / 1 refused).

    timeout_s  NULL in the row = the kind's default at run time (so raising a
               kind's default later applies to rows already queued).
    dry_run    run every check and print what WOULD happen; write nothing.
    """
    if jtype not in JOB_TYPES:
        # An unknown type would only become a dead 'failed' row at drain — refuse it.
        print(f"[queue] ERROR: unknown job type '{jtype}' "
              f"(known: {', '.join(JOB_TYPES)}); refusing to enqueue")
        return 1
    # validate params JSON early so a bad payload fails at enqueue, not at run
    try:
        parsed_params = _parse_params(params)
        if not isinstance(parsed_params, dict):
            raise ValueError("top-level value must be an object")
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"[queue] refusing to enqueue: --params is not valid JSON ({exc})")
        return 1

    # Dedup: if an identical (kind, params) job is already pending, don't stack a
    # duplicate. When the resource guard leaves jobs pending, back-to-back nightly
    # re-enqueues otherwise pile up N identical rows that all drain later (N
    # redundant yfinance pulls).
    candidates = con.execute(
        "SELECT id, params, state FROM jobs WHERE kind = ? "
        "AND state IN ('pending', 'running', 'done') ORDER BY id",
        [jtype],
    ).fetchall()
    matching = [row for row in candidates if _same_params(row[1], params)]
    # For one-shot work, a completed row is authoritative even if an ordinary
    #/manual enqueue has subsequently left another equivalent row pending.
    dup = next((row for row in matching if once and row[2] == "done"), None)
    dup = dup or next((row for row in matching if row[2] in {"pending", "running"}), None)
    if dup is not None:
        if once and dup[2] == "done" and not dry_run:
            pending_dupes = [row for row in matching if row[2] == "pending"]
            for pending_id, _pending_params, _state in pending_dupes:
                _set_state(
                    con,
                    pending_id,
                    "superseded",
                    last_error=f"one-shot work already completed as job {dup[0]}",
                )
                print(f"[queue] superseded duplicate pending job {pending_id}; "
                      f"equivalent one-shot job {dup[0]} is already done")
        print(f"[queue] job {dup[0]} ({jtype}) already {dup[2]} with same params; "
              f"skipping duplicate enqueue{' (one-shot)' if once else ''}"
              f"{' (dry run)' if dry_run else ''}")
        return 0

    # Supersede: older pending rows of the same kind with DIFFERENT params are
    # obsolete once this one exists (kinds that opt in via JOB_TYPES). 'queued'
    # is the pre-M4 default state some backfill rows still carry.
    if JOB_TYPES[jtype].get("supersedes"):
        stale = con.execute(
            "SELECT id, params FROM jobs WHERE kind = ? AND params <> ? "
            "AND state IN ('queued', 'pending') ORDER BY id",
            [jtype, params],
        ).fetchall()
        for sid, sparams in stale:
            print(f"[queue] {'would supersede' if dry_run else 'superseded'} job {sid} "
                  f"({jtype} params={sparams}) — newer {jtype} enqueue replaces it")
            if not dry_run:
                _set_state(con, sid, "superseded",
                           last_error="superseded by a newer enqueue of the same kind")

    if mem_mb is None:
        mem_mb = JOB_TYPES.get(jtype, {}).get("mem_mb", 0)

    if dry_run:
        print(f"[queue] DRY RUN would enqueue: {jtype} priority={priority} "
              f"mem_mb={mem_mb} timeout_s={timeout_s or default_timeout_s(jtype)} "
              f"params={params}")
        return 0

    jid = _next_id(con)
    now = datetime.now(timezone.utc)
    con.execute(
        "INSERT INTO jobs (id, kind, params, state, progress, priority, mem_mb, "
        "last_error, created_at, updated_at, timeout_s) "
        "VALUES (?, ?, ?, 'pending', ?, ?, ?, NULL, ?, ?, ?)",
        [jid, jtype, params, "queued", priority, mem_mb, now, now, timeout_s],
    )
    print(f"[queue] enqueued job {jid}: {jtype} priority={priority} "
          f"mem_mb={mem_mb} params={params}")
    return 0


def cmd_status(con) -> int:
    rows = con.execute(
        "SELECT id, kind, state, priority, mem_mb, progress, last_error, updated_at "
        "FROM jobs ORDER BY id"
    ).fetchall()
    if not rows:
        print("[queue] no jobs")
        return 0
    hdr = f"{'id':>3}  {'kind':<12} {'state':<9} {'prio':>4} {'mem_mb':>7} " \
          f"{'progress':<12} {'updated_at':<26} last_error"
    print(hdr)
    print("-" * len(hdr))
    for jid, kind, state, prio, mem, prog, err, upd in rows:
        print(f"{jid:>3}  {kind or '':<12} {state or '':<9} "
              f"{('' if prio is None else prio):>4} "
              f"{('' if mem is None else mem):>7} {(prog or ''):<12} "
              f"{str(upd or ''):<26} {err or ''}")
    return 0


# --------------------------------------------------------------------------- #
# supervised child execution
# --------------------------------------------------------------------------- #
# WHY SUBPROCESSES AND NOT THREADS. DuckDB is single-writer and a connection is
# not shareable across workers, so a parallel batch cannot borrow the drain's
# write connection. Each child opens its OWN READ-ONLY connection, which is why
# only kinds that never write `store/` may be marked `parallel_safe`: they work
# inside their own scratch/ store and emit JSON/markdown reports. Store-writing
# kinds remain sequential. Actions, intraday, signals, earnings, and fundamentals are
# connection-narrowed: their children open the writer only for short
# transactional checkpoints.
#
# The parent RELEASES its write connection for the duration of the batch --
# otherwise the children could not open the file at all (DuckDB permits many
# readers OR one writer, never both) -- then reopens it to record outcomes.
# Children never touch the `jobs` table; the parent owns all state transitions,
# so a killed child is reclaimed by the usual orphan sweep on the next drain.

def cmd_run_one(jid: int, db_path: str | None, meta_path: str | Path) -> int:
    """Child entry: execute one read-only or connection-narrowed job.

    Exit code is the whole protocol -- 0 done, non-zero failed. State is the
    parent's business, deliberately: a child that dies mid-job leaves the row
    'running' and the next drain's orphan sweep returns it to 'pending'.
    """
    rsc.apply_niceness()
    con = db.connect(db_path or db.DEFAULT_DB, read_only=True)
    try:
        row = con.execute("SELECT kind, params FROM jobs WHERE id = ?", [jid]).fetchone()
        if row is None:
            print(f"[queue:{jid}] no such job")
            return 2
        kind, params_json = row
        spec = JOB_TYPES.get(kind)
        if spec is None:
            print(f"[queue:{jid}] no dispatch entry for '{kind}'")
            return 2
        if not (spec.get("parallel_safe") or spec.get("releases_writer")):
            print(f"[queue:{jid}] '{kind}' cannot run as a child - refusing")
            return 2
        params = json.loads(params_json) if params_json else {}
        if spec.get("releases_writer"):
            con.close()
            con = None
            spec["detached_loader"]()(params, db_path=db_path, meta_path=meta_path)
        else:
            con.close()
            con = None
            con = _research_connection(jid, db_path)
            spec["loader"]()(params, con, meta_path=meta_path)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[queue:{jid}] FAILED: {exc}")
        return 1
    finally:
        if con is not None:
            con.close()


def _research_connection(jid: int, db_path):
    """Read-only connection for a parallel_safe child's whole run.

    A read-only handle on the live store blocks every writer (accounts settle,
    TradingView history, the P15 pre-open) for as long as the child runs: up to
    the kind's timeout. The published snapshot is an immutable full copy, and
    publication waits on the drain lock, so every child of one drain reads the
    same file. Fall back to the live store only when no fresh snapshot exists.
    """
    live = Path(db_path) if db_path else db.DEFAULT_DB
    info = snapshots.latest_snapshot(live)
    if info is None:
        reason = "no valid published snapshot"
    else:
        age_s = (datetime.now(timezone.utc) - info.as_of).total_seconds()
        if age_s > RESEARCH_SNAPSHOT_MAX_AGE_S:
            reason = f"snapshot {info.path.name} is {age_s / 3600:.0f} h old"
        else:
            try:
                con = db.connect(info.path, read_only=True, wait_s=0)
            except duckdb.Error as exc:
                reason = f"snapshot {info.path.name} unreadable ({exc})"
            else:
                print(f"[queue:{jid}] reading published snapshot {info.path.name} "
                      f"(as of {info.as_of:%Y-%m-%dT%H:%M:%SZ})")
                return con
    print(f"[queue:{jid}] WARN: {reason}; reading the live store read-only, "
          "which blocks live writers while this job runs")
    return db.connect(live, read_only=True)


def _child_cmd(jid: int, db_path, meta_path) -> list[str]:
    """argv for one parallel child. Separate so tests can substitute a stub."""
    cmd = [sys.executable, "-m", "engine.queue_runner",
           "--run-one", str(jid), "--meta", str(meta_path)]
    if db_path:
        cmd += ["--db", str(db_path)]
    return cmd


def _child_env() -> dict[str, str]:
    """Return an isolated child environment for per-run variables."""
    return os.environ.copy()


def _walkforward_open_paths(root: Path) -> set[Path]:
    """Read Linux process descriptors once and retain targets below ``root``."""
    prefix = str(root.resolve()) + os.sep
    found: set[Path] = set()
    proc = Path("/proc")
    if not proc.exists():
        return found
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            descriptors = list((process / "fd").iterdir())
        except (FileNotFoundError, PermissionError):
            continue
        for descriptor in descriptors:
            try:
                target = os.readlink(descriptor)
            except (FileNotFoundError, PermissionError, OSError):
                continue
            target = target.removesuffix(" (deleted)")
            if target.startswith(prefix):
                found.add(Path(target))
    return found


def _walkforward_directory_bytes(path: Path) -> int:
    total = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
        for name in files:
            try:
                total += (Path(root) / name).lstat().st_size
            except FileNotFoundError:
                pass
    return total


def _walkforward_directory_is_held(
    directory: Path, open_paths: set[Path]
) -> bool:
    prefix = str(directory) + os.sep
    if any(str(path) == str(directory) or str(path).startswith(prefix)
           for path in open_paths):
        return True
    try:
        fd = os.open(directory / WF_ACTIVE_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    except FileNotFoundError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _sweep_walkforward_orphans(root: Path = WF_SCRATCH_ROOT) -> dict[str, int]:
    """Remove unheld ``wf__*`` directories before a queue drain starts."""
    root = Path(root)
    if not root.exists():
        return {"removed": 0, "bytes": 0, "held": 0, "kept": 0}
    open_paths = _walkforward_open_paths(root)
    stats = {"removed": 0, "bytes": 0, "held": 0, "kept": 0}
    for directory in sorted(root.glob("wf__*")):
        if directory.is_symlink() or not directory.is_dir():
            continue
        if (directory / WF_KEEP_MARKER).exists():
            stats["kept"] += 1
            continue
        if _walkforward_directory_is_held(directory, open_paths):
            stats["held"] += 1
            continue
        stats["bytes"] += _walkforward_directory_bytes(directory)
        shutil.rmtree(directory)
        stats["removed"] += 1
    return stats


# Poll interval while waiting on a batch's children. Coarse on purpose: these
# jobs run for minutes to hours, and the timeout is a ceiling, not a stopwatch.
BATCH_POLL_S = 0.5
# Grace between SIGTERM and SIGKILL for a timed-out child.
KILL_GRACE_S = 10.0


def _wait_batch(procs, *, poll_s: float = BATCH_POLL_S) -> dict:
    """Wait on [(jid, kind, Popen, deadline_monotonic)]; enforce each deadline.

    Returns {jid: rc} where rc is the child's exit code, or the string
    'timeout' for a child that was killed at its deadline.
    """
    results: dict[int, object] = {}
    live = list(procs)
    while live:
        still = []
        for jid, kind, pr, deadline in live:
            rc = pr.poll()
            if rc is not None:
                results[jid] = rc
                print(f"[queue] job {jid} ({kind}) {'done' if rc == 0 else f'FAILED rc={rc}'}")
                continue
            if time.monotonic() >= deadline:
                pr.terminate()
                try:
                    pr.wait(timeout=KILL_GRACE_S)
                except Exception:  # noqa: BLE001 - subprocess.TimeoutExpired
                    pr.kill()
                    pr.wait()
                results[jid] = "timeout"
                print(f"[queue] job {jid} ({kind}) TIMEOUT — killed at its timeout_s ceiling")
                continue
            still.append((jid, kind, pr, deadline))
        live = still
        if live:
            time.sleep(poll_s)
    return results


def _run_parallel_pool(pool, db_path, meta_path, con, *, width: int,
                       drain_deadline: float, _clock=time.monotonic,
                       _sleep=time.sleep) -> tuple[dict, object, str | None]:
    """Run ordered parallel-safe jobs in a rolling, resource-bounded pool.

    ``pool`` contains queue rows ``(id, kind, params, mem_mb, timeout_s,
    priority)`` in queue order. A freed slot takes the next row immediately;
    priority therefore controls launch order without imposing a barrier between
    tiers. The first non-parallel job remains a hard barrier in ``_drain``.

    The writer is released for the whole pool, exactly as for the former batch
    path. Child outcomes are retained in memory and recorded only after every
    launched child exits, in the original job order rather than completion
    order. The return reason is ``None`` when every row launched, otherwise
    ``budget`` or ``resources``; unlaunched rows are restored to pending. A
    tripped resource guard only holds launches while a worker runs; it ends the
    pool with ``resources`` after ``RESOURCE_SETTLE_S`` with nothing running.
    """
    import subprocess

    wf_run_id = f"{os.getpid()}-{time.time_ns()}"
    shared_dirs: set[Path] = set()
    for _jid, kind, params_json, _mem_mb, _timeout_s, _priority in pool:
        if kind != "walkforward":
            continue
        params = _parse_params(params_json) if params_json else {}
        scratch_root = Path(params.get("scratch_root") or WF_SCRATCH_ROOT)
        shared_dirs.add(scratch_root / f"wf__shared__{wf_run_id}")

    for jid, _kind, _params, _mem_mb, _timeout_s, _priority in pool:
        _set_state(con, jid, "running", progress="waiting (parallel pool)")
    con.close()

    results: dict[int, object] = {}
    active = []
    next_index = 0
    active_mem_mb = 0
    last_launch: float | None = None
    stop_reason: str | None = None
    # When the resource guard last saw a worker running while tripped (or first
    # tripped); None while it is clear.
    guard_since: float | None = None
    try:
        while active or (next_index < len(pool) and stop_reason is None):
            now = _clock()
            still = []
            for row, process, deadline in active:
                jid, kind, _params, mem_mb, _timeout_s, _priority = row
                rc = process.poll()
                if rc is not None:
                    results[jid] = rc
                    active_mem_mb -= mem_mb or 0
                    print(f"[queue] job {jid} ({kind}) "
                          f"{'done' if rc == 0 else f'FAILED rc={rc}'}")
                    continue
                if now >= deadline:
                    process.terminate()
                    try:
                        process.wait(timeout=KILL_GRACE_S)
                    except Exception:  # noqa: BLE001 - subprocess.TimeoutExpired
                        process.kill()
                        process.wait()
                    results[jid] = "timeout"
                    active_mem_mb -= mem_mb or 0
                    print(f"[queue] job {jid} ({kind}) TIMEOUT — "
                          "killed at its timeout_s ceiling")
                    continue
                still.append((row, process, deadline))
            active = still

            launched = False
            while (stop_reason is None and next_index < len(pool)
                   and len(active) < width):
                now = _clock()
                if now >= drain_deadline:
                    stop_reason = "budget"
                    break
                load5 = rsc.load_5min()
                free_gb = rsc.free_ram_gb()
                if load5 > LOAD_5MIN_MAX or free_gb < FREE_RAM_MIN_GB:
                    # Never latch (see RESOURCE_SETTLE_S): hold launches while
                    # our own workers run, and give an idle pool time to settle.
                    if guard_since is None:
                        guard_since = now
                        print(f"[queue] resource guard holding launches (5-min load "
                              f"{load5:.1f}, free RAM {free_gb:.1f} GiB, "
                              f"{len(active)} running)")
                    if active:
                        guard_since = now
                    elif now - guard_since >= RESOURCE_SETTLE_S:
                        stop_reason = "resources"
                    break
                if guard_since is not None:
                    print(f"[queue] resource guard cleared (5-min load {load5:.1f}, "
                          f"free RAM {free_gb:.1f} GiB)")
                    guard_since = None
                row = pool[next_index]
                jid, kind, _params, mem_mb, timeout_s, _priority = row
                declared = mem_mb or 0
                if active_mem_mb + declared > ENGINE_RAM_BUDGET_MB:
                    break
                if (last_launch is not None
                        and now < last_launch + BATCH_STAGGER_S):
                    break

                limit = int(timeout_s) if timeout_s else default_timeout_s(kind)
                child_env = _child_env()
                if kind == "walkforward":
                    child_env[WF_SHARED_RUN_ENV] = wf_run_id
                process = subprocess.Popen(
                    _child_cmd(jid, db_path, meta_path), cwd=str(REPO_ROOT),
                    env=child_env,
                )
                active.append((row, process, now + limit))
                active_mem_mb += declared
                last_launch = now
                next_index += 1
                launched = True
                print(f"[queue] started job {jid} ({kind}, priority {_priority}) "
                      f"in rolling slot {len(active)}/{width}")

            if active or (next_index < len(pool) and stop_reason is None):
                wait_s = BATCH_POLL_S
                if (BATCH_STAGGER_S > 0 and not launched and last_launch is not None
                        and len(active) < width):
                    # Wake early only for a pending stagger slot. Anything else
                    # holding a launch (the resource guard, the memory budget)
                    # waits a full poll rather than spinning.
                    stagger_left = last_launch + BATCH_STAGGER_S - _clock()
                    if stagger_left > 0:
                        wait_s = min(wait_s, stagger_left)
                if wait_s > 0:
                    _sleep(wait_s)
    except BaseException:
        for _row, process, _deadline in active:
            if process.poll() is None:
                process.terminate()
        for _row, process, _deadline in active:
            if process.poll() is None:
                try:
                    process.wait(timeout=KILL_GRACE_S)
                except Exception:  # noqa: BLE001 - best-effort child teardown
                    process.kill()
                    process.wait()
        raise

    for directory in shared_dirs:
        shutil.rmtree(directory, ignore_errors=True)

    # Reacquiring the writer can collide with a nightly that started while the
    # pool ran (collect holds it for ~4 min). Preserve the established 15-minute
    # wait and the one-writer discipline.
    new_con = (db.connect(db_path, wait_s=BATCH_REACQUIRE_WAIT_S) if db_path
               else db.connect(wait_s=BATCH_REACQUIRE_WAIT_S))
    for jid, kind, _params, _mem_mb, timeout_s, _priority in pool:
        if jid not in results:
            _set_state(new_con, jid, "pending",
                       progress=f"deferred ({stop_reason})")
            continue
        rc = results[jid]
        if rc == 0:
            _set_state(new_con, jid, "done", progress="complete")
        elif rc == "timeout":
            limit = int(timeout_s) if timeout_s else default_timeout_s(kind)
            _set_state(new_con, jid, "failed", progress="timeout",
                       last_error=f"timeout: killed after {limit}s")
        else:
            _set_state(new_con, jid, "failed",
                       last_error=f"parallel worker exited {rc}")
    ordered_results = {
        jid: results[jid]
        for jid, _kind, _params, _mem_mb, _timeout_s, _priority in pool
        if jid in results
    }
    return ordered_results, new_con, stop_reason


def _run_releasing_job(job, db_path, meta_path, con) -> tuple[object, object]:
    """Supervise one store-writing child that leases rather than pins DuckDB.

    The drain lock remains held by the parent for job ownership. The child is
    still sequential with respect to every other queue job, but can release its
    DB connections during network waits so API/UI readers are not blocked for
    the job's full duration.
    """
    import subprocess

    jid, kind, timeout_s = job
    _set_state(con, jid, "running", progress="started (connection-narrowed)")
    con.close()
    limit = int(timeout_s) if timeout_s else default_timeout_s(kind)
    process = subprocess.Popen(_child_cmd(jid, db_path, meta_path), cwd=str(REPO_ROOT))
    result = _wait_batch([(jid, kind, process, time.monotonic() + limit)])[jid]
    new_con = (db.connect(db_path, wait_s=BATCH_REACQUIRE_WAIT_S) if db_path
               else db.connect(wait_s=BATCH_REACQUIRE_WAIT_S))
    if result == 0:
        _set_state(new_con, jid, "done", progress="complete")
    elif result == "timeout":
        _set_state(new_con, jid, "failed", progress="timeout",
                   last_error=f"timeout: killed after {limit}s")
    else:
        _set_state(new_con, jid, "failed", last_error=f"worker exited {result}")
    return result, new_con


# --------------------------------------------------------------------------- #
# the drain loop
# --------------------------------------------------------------------------- #
_DRAIN_LOCK_FD: int | None = None


def acquire_drain_lock() -> bool:
    """Take the exclusive drain lock, or return False if another drain holds it.

    MUST be called BEFORE opening the DuckDB write connection. Order matters:
    a second drain that connects first would sit through db.connect's retry
    window and then die non-zero, which in the nightly's farm subshell reads as
    a farm failure. Declining early and cleanly is the correct outcome — the
    queue is already being worked, and the jobs stay pending for the next drain.

    The fd is deliberately leaked for the process lifetime: the lock must
    outlive this function and be released by process exit.
    """
    global _DRAIN_LOCK_FD
    fd = os.open(str(REPO_ROOT / ".queue-drain.lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    _DRAIN_LOCK_FD = fd
    return True


def cmd_run(con, meta_path: str | Path, *, db_path=None, jobs: int = 1,
            run_kind: str | None = None, run_params: list[str] | None = None,
            kinds: set[str] | None = None, skip_parallel_safe: bool = False,
            report_partial: bool = False) -> int:
    # Line-buffer the drain's own stdout. Redirected to a log it is otherwise
    # block-buffered, so a batch's children (separate processes, own buffers)
    # write through while the parent's "--- parallel batch [...] ---" line sits
    # unflushed for minutes — a tailed log then shows work with no record of
    # what started it.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:  # noqa: BLE001 - observability only, never fatal
        pass
    rsc.apply_niceness()

    # --- ONE DRAIN AT A TIME, enforced independently of the DuckDB writer ----
    # The orphan sweep below reclaims every 'running' row on the grounds that no
    # other drain can be alive. Until 2026-08-20 that was guaranteed by holding
    # the DuckDB write connection, since DuckDB permits exactly one writer.
    #
    # PARALLELISM BROKE THAT INVARIANT. `_run_parallel_pool` RELEASES the writer
    # for the pool's whole duration — which, now that the nightly drains with
    # --jobs 4, is most of a drain's life. A second drain starting in that
    # window (the 22:30 nightly landing while a weekend sweep is still going)
    # would acquire the writer, see the first drain's live children as orphans,
    # reclaim them to 'pending' and RE-RUN THEM: two processes writing the same
    # data/reports/sweeps/<grid>/results/*.json, after which the first drain's
    # reacquire stamps them 'done'. Verified reachable on 2026-08-20 with jobs
    # 209/210 'running', a live child, and the writer free.
    #
    # The per-script flocks (.sweeps.lock, .walkforward.lock) do not help: they
    # guard their own script, not the drain. So the drain takes its own lock and
    # holds it for its ENTIRE life, batches included, restoring the invariant
    # the orphan sweep depends on. A second drain exits 0 leaving jobs pending,
    # which is the correct non-fatal outcome — the nightly must never fail
    # because the farm is busy.
    # main() takes the lock BEFORE opening the write connection (see
    # acquire_drain_lock); reaching here without it is a programming error.
    if _DRAIN_LOCK_FD is None:
        raise RuntimeError("cmd_run called without the drain lock — call "
                           "acquire_drain_lock() first")
    return _drain(
        con, meta_path, db_path=db_path, jobs=jobs,
        run_kind=run_kind, run_params=run_params, kinds=kinds,
        skip_parallel_safe=skip_parallel_safe, report_partial=report_partial,
    )


def _drain(con, meta_path: str | Path, *, db_path=None, jobs: int = 1,
           run_kind: str | None = None, run_params: list[str] | None = None,
           kinds: set[str] | None = None, skip_parallel_safe: bool = False,
           report_partial: bool = False) -> int:
    """The drain proper. Called ONLY by cmd_run, which holds the drain lock —
    the precondition the orphan sweep below relies on.

    kinds               only rows of these kinds are selected.
    skip_parallel_safe  research rows stay pending for the driver that owns
                        them (the weekday nightly, so a weekend leftover cannot
                        run into the 02:30 scoring or the 13:05 pre-open).
    report_partial      print a PARTIAL: marker line when any selected row was
                        left pending, timed out or failed; the scheduled-driver
                        monitor reports such a run 'partial', not 'ok'.
    """
    scratch = _sweep_walkforward_orphans()
    if scratch["removed"] or scratch["held"]:
        print(f"[queue] walk-forward scratch sweep removed {scratch['removed']} "
              f"director{'y' if scratch['removed'] == 1 else 'ies'} "
              f"({scratch['bytes']} bytes); kept {scratch['held']} held")

    # Reclaim jobs a killed drain left in 'running'. Safe ONLY because the drain
    # lock above proves no other drain is alive; the DuckDB writer no longer
    # proves it, since batches release it.
    running = con.execute(
        "SELECT id, kind, params FROM jobs WHERE state = 'running'"
    ).fetchall()
    for sid, _kind, _params in running:
        _set_state(con, sid, "pending", progress="reclaimed")
        print(f"[queue] reclaimed stale running job {sid} -> pending (prior drain died)")

    pending = con.execute(
        "SELECT id, kind, params, mem_mb, timeout_s, priority "
        "FROM jobs WHERE state = 'pending' "
        "ORDER BY priority ASC, created_at ASC"
    ).fetchall()
    if run_kind is not None:
        allowed = run_params or []
        pending = [
            row for row in pending
            if row[1] == run_kind and any(_same_params(row[2], item) for item in allowed)
        ]
    if kinds is not None:
        pending = [row for row in pending if row[1] in kinds]
    if skip_parallel_safe:
        held = sorted({row[1] for row in pending if _is_parallel_safe(row[1])})
        if held:
            n_held = sum(1 for row in pending if _is_parallel_safe(row[1]))
            print(f"[queue] leaving {n_held} parallel-safe research job(s) "
                  f"({', '.join(held)}) pending for their own driver")
        pending = [row for row in pending if not _is_parallel_safe(row[1])]
    if not pending:
        scope = f" matching authorized {run_kind} parameters" if run_kind else ""
        if kinds is not None:
            scope += f" of kind {', '.join(sorted(kinds))}"
        if skip_parallel_safe:
            scope += " outside the parallel-safe research kinds"
        print(f"[queue] no pending jobs{scope}; nothing to do")
        return 0
    print(f"[queue] {len(pending)} pending job(s)")

    rc, con = _drain_rows(con, pending, meta_path, db_path=db_path, jobs=jobs)
    outcome = _drain_outcome(con, [row[0] for row in pending])
    print(f"[queue] drain outcome: {_format_outcome(outcome)}")
    if report_partial and outcome["done"] < len(pending):
        print(f"{PARTIAL_MARKER}queue drain left selected work undone "
              f"({_format_outcome(outcome)})")
    return rc


def _drain_outcome(con, ids: list[int]) -> dict[str, int]:
    """Classify the rows one drain selected by their state after it."""
    outcome = {"selected": len(ids), "done": 0, "timed_out": 0, "failed": 0,
               "pending": 0, "other": 0}
    rows = con.execute(
        "SELECT state, progress FROM jobs WHERE list_contains(?, id)", [ids]
    ).fetchall()
    for state, progress in rows:
        if state == "done":
            outcome["done"] += 1
        elif state == "failed" and progress == "timeout":
            outcome["timed_out"] += 1
        elif state == "failed":
            outcome["failed"] += 1
        elif state == "pending":
            outcome["pending"] += 1
        else:
            outcome["other"] += 1
    return outcome


def _format_outcome(outcome: dict[str, int]) -> str:
    text = (f"{outcome['done']} done, {outcome['timed_out']} timed out, "
            f"{outcome['failed']} failed, {outcome['pending']} left pending")
    if outcome["other"]:
        text += f", {outcome['other']} other"
    return f"{text} of {outcome['selected']} selected"


def _drain_rows(con, pending: list[tuple], meta_path: str | Path, *, db_path=None,
                jobs: int = 1) -> tuple[int, object]:
    """Run the selected rows; return (exit code, the current write connection).

    A parallel pool closes and reopens the writer, so the caller must use the
    returned connection for anything it records afterwards.
    """
    budget_s = float(os.environ.get("TRADING_ENGINE_DRAIN_BUDGET_S",
                                    DRAIN_BUDGET_DEFAULT_S))
    drain_start = time.monotonic()

    # --- concurrency for `parallel_safe` kinds, IN PRIORITY ORDER -----------
    # A rolling pool consumes only a contiguous parallel-safe region of the
    # already-sorted queue. It may overlap priority tiers once every earlier
    # job has STARTED, but never launches a lower-priority job first and never
    # crosses a store-writing job. This removes slowest-member batch barriers
    # without reviving the old parallel pre-pass priority inversion.
    jobs = max(1, min(int(jobs), PARALLEL_JOBS_MAX))
    if jobs > 1:
        print(f"[queue] parallel width {jobs} for parallel_safe kinds "
              f"(store-writing kinds stay strictly sequential)")

    idx = 0
    while idx < len(pending):
        jid, kind, params_json, mem_mb, _timeout_s, priority = pending[idx]
        remaining = len(pending) - idx

        # --- wall-clock budget: stop STARTING new jobs once the window is up ---
        elapsed = time.monotonic() - drain_start
        if elapsed > budget_s:
            print(f"[queue] drain budget exhausted after {elapsed / 3600:.1f}h — "
                  f"leaving {remaining} pending job(s) for next drain")
            return 0, con

        # --- global resource guard: load / RAM (start nothing if tripped) ---
        load5 = rsc.load_5min()
        free_gb = rsc.free_ram_gb()
        if load5 > LOAD_5MIN_MAX or free_gb < FREE_RAM_MIN_GB:
            reason = []
            if load5 > LOAD_5MIN_MAX:
                reason.append(f"5-min load {load5:.1f} > {LOAD_5MIN_MAX:.0f}")
            if free_gb < FREE_RAM_MIN_GB:
                reason.append(f"free RAM {free_gb:.1f} GiB < {FREE_RAM_MIN_GB:.0f}")
            print(f"[queue] resource guard tripped ({'; '.join(reason)}); "
                  f"leaving {remaining} job(s) pending and exiting 0 (resumable)")
            return 0, con

        # --- roll through a RUN of consecutive parallel_safe jobs --------
        # Children open their own READ-ONLY connections, so the parent must let
        # go of the write lock for the batch. That is also why this matters
        # operationally: a sweep run in-process pins the single writer for its
        # whole life, and the API/UI answer 503 for as long as it lasts.
        if jobs > 1 and JOB_TYPES.get(kind, {}).get("parallel_safe"):
            run = []
            j = idx
            # A sequential/store-writing row is the lock-discipline barrier.
            # Otherwise the sorted queue itself supplies deterministic launch
            # order across kinds and priority tiers.
            while (j < len(pending)
                   and JOB_TYPES.get(pending[j][1], {}).get("parallel_safe")):
                run.append(pending[j])
                j += 1
            oversized = next((r for r in run
                              if (r[3] or 0) > ENGINE_RAM_BUDGET_MB), None)
            if oversized is not None:
                ojid, okind, _oparams, omem, _otimeout, _opriority = oversized
                msg = (f"declared memory {omem} MB > {ENGINE_RAM_BUDGET_MB} MB "
                       "engine budget")
                print(f"[queue] job {ojid} ({okind}) refused: {msg}")
                _set_state(con, ojid, "failed", last_error=msg)
                # Leave earlier queue rows ahead of the refused row eligible for
                # this pool; the failed row itself is omitted from execution.
                run = [r for r in run if r[0] != ojid]
                if not run:
                    idx = j
                    continue
            print(f"[queue] --- rolling pool {[r[0] for r in run]} "
                  f"({', '.join(sorted({r[1] for r in run}))}, load {load5:.1f}, "
                  f"free RAM {free_gb:.1f} GiB) ---")
            _res, con, stopped = _run_parallel_pool(
                run, db_path, meta_path, con, width=jobs,
                drain_deadline=drain_start + budget_s,
            )
            idx = j
            if stopped is not None:
                remaining = con.execute(
                    "SELECT COUNT(*) FROM jobs WHERE state = 'pending'"
                ).fetchone()[0]
                label = "drain budget exhausted" if stopped == "budget" else (
                    "resource guard tripped"
                )
                print(f"[queue] {label} inside rolling pool — leaving "
                      f"{remaining} pending job(s)")
                return 0, con
            continue

        # Everything below runs the job IN-PROCESS on the write connection.
        # Advance the cursor here so the body's `continue`s (refused / skipped
        # / failed job) cannot spin.
        idx += 1

        # --- per-job memory budget guard (sequential => budget is one job) ---
        declared = mem_mb or 0
        if declared > ENGINE_RAM_BUDGET_MB:
            msg = (f"declared memory {declared} MB > {ENGINE_RAM_BUDGET_MB} MB "
                   f"engine budget")
            print(f"[queue] job {jid} ({kind}) refused: {msg}")
            _set_state(con, jid, "failed", last_error=msg)
            continue

        # --- disk watchdog (always refresh the soft warning) ---
        # Snapshots have their own retention and cap, so the soft cap reads the
        # live store; the hard cap still guards the whole of store/.
        primary = Path(db_path) if db_path is not None else STORE_DIR / "market.duckdb"
        store_gb = rsc.live_store_gb(primary.parent)
        snapshot_gb = rsc.snapshots_gb(primary.parent)
        total_gb = store_gb + snapshot_gb
        root_free = rsc.root_free_gb("/")
        rsc.update_disk_warning(meta_path, store_gb, STORE_SOFT_GB, snapshots_gb=snapshot_gb)
        is_archive = JOB_TYPES.get(kind, {}).get("archive", False)
        why = None
        if is_archive:
            if total_gb > STORE_HARD_GB:
                why = f"store/ {total_gb:.1f} GiB > {STORE_HARD_GB:.0f} hard"
            elif root_free < ROOT_FREE_MIN_GB:
                why = f"root free {root_free:.1f} GiB < {ROOT_FREE_MIN_GB:.0f}"
            else:
                try:
                    store_limits.require_free_space(
                        primary.parent, purpose=f"archive job {jid} ({kind})",
                        need_bytes=2 * store_limits.file_bytes(primary),
                    )
                except OSError as exc:
                    why = str(exc)
        if why is not None:
            print(f"[queue] disk watchdog: refusing archive job {jid} ({kind}): {why}; "
                  f"leaving it pending")
            continue

        # --- dispatch ---
        spec = JOB_TYPES.get(kind)
        if spec is None:
            msg = f"no dispatch entry for job type '{kind}'"
            print(f"[queue] job {jid} failed: {msg}")
            _set_state(con, jid, "failed", last_error=msg)
            continue

        try:
            params = _parse_params(params_json) if params_json else {}
        except (ValueError, json.JSONDecodeError) as exc:
            _set_state(con, jid, "failed", last_error=f"bad params JSON: {exc}")
            print(f"[queue] job {jid} failed: bad params JSON ({exc})")
            continue

        if spec.get("releases_writer"):
            print(f"[queue] --- running job {jid}: {kind} connection-narrowed "
                  f"(load {load5:.1f}, free RAM {free_gb:.1f} GiB, "
                  f"store {store_gb:.2f} GiB) ---")
            _result, con = _run_releasing_job(
                (jid, kind, _timeout_s), db_path, meta_path, con
            )
            continue

        print(f"[queue] --- running job {jid}: {kind} "
              f"(load {load5:.1f}, free RAM {free_gb:.1f} GiB, "
              f"store {store_gb:.2f} GiB) ---")
        _set_state(con, jid, "running", progress="started")
        try:
            fn = spec["loader"]()
            fn(params, con, meta_path=meta_path)
            _set_state(con, jid, "done", progress="complete")
            print(f"[queue] job {jid} ({kind}) done")
        except Exception as exc:  # noqa: BLE001 - one job failing must not sink the queue
            _set_state(con, jid, "failed", last_error=str(exc)[:500])
            print(f"[queue] job {jid} ({kind}) FAILED: {exc}")

    return 0, con


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="§12.7 job-queue runner.")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--enqueue", metavar="TYPE", help="enqueue a job of this type")
    g.add_argument("--enqueue-nightly", action="store_true",
                   help="enqueue the nightly mining plan (intraday 100, signals 105, "
                        "earnings 110, TradingView history 130; +fundamentals 120 Fridays)")
    g.add_argument("--run", action="store_true", help="drain pending jobs (guarded)")
    g.add_argument("--status", action="store_true", help="print the jobs table")
    g.add_argument("--run-one", type=int, metavar="JOB_ID",
                   help="internal: execute one supervised read-only or "
                        "connection-narrowed child (not for manual use)")
    ap.add_argument("--params", default="{}", help="params JSON for --enqueue")
    ap.add_argument("--priority", type=int, default=100,
                    help="lower runs first (nightly loop < farm); default 100")
    ap.add_argument("--mem-mb", type=int, default=None,
                    help="declared memory need MB (default: per-type)")
    ap.add_argument("--timeout-s", type=int, default=None,
                    help="per-job wall-clock ceiling for --enqueue (default: per-type; "
                         "enforced on supervised children)")
    ap.add_argument("--date", default=None, metavar="YYYY-MM-DD",
                    help="--enqueue-nightly: plan as of this date (default: UTC today)")
    ap.add_argument("--weekday", type=int, default=None, metavar="N",
                    help="--enqueue-nightly: override the ISO weekday (1=Mon..7=Sun)")
    ap.add_argument("--dry-run", action="store_true",
                    help="--enqueue/--enqueue-nightly: print what would be enqueued; "
                         "opens the store read-only and writes nothing")
    ap.add_argument("--db", default=None, help="DuckDB path (default store/market.duckdb)")
    ap.add_argument("--meta", default=str(DEFAULT_META), help="_meta.json path")
    ap.add_argument("--jobs", type=int, default=1,
                    help=f"max concurrent parallel_safe jobs (1 = sequential, "
                         f"max {PARALLEL_JOBS_MAX}); store-writing kinds always "
                         f"run one at a time")
    ap.add_argument("--once", action="store_true",
                    help="--enqueue: do not enqueue if equivalent work already completed")
    ap.add_argument("--run-kind", default=None,
                    help="--run: execute only this job kind (requires --run-params)")
    ap.add_argument("--run-params", action="append", default=[], metavar="JSON",
                    help="--run: exact authorized params object; repeat for multiple jobs")
    ap.add_argument("--kinds", default=None, metavar="K[,K]",
                    help="--run/--enqueue-nightly: limit selection to these job kinds "
                         "(comma-separated)")
    ap.add_argument("--skip-parallel-safe", action="store_true",
                    help="--run: leave parallel_safe research rows pending (the "
                         "weekday nightly; research runs only in its own driver)")
    ap.add_argument("--report-partial", action="store_true",
                    help="--run: print a 'PARTIAL: ' marker line when selected jobs "
                         "were left pending, timed out or failed")
    args = ap.parse_args()

    if args.once and not args.enqueue:
        ap.error("--once applies only to --enqueue")
    if (args.run_kind or args.run_params) and not args.run:
        ap.error("--run-kind/--run-params apply only to --run")
    if args.kinds is not None and not (args.run or args.enqueue_nightly):
        ap.error("--kinds applies only to --run or --enqueue-nightly")
    if (args.skip_parallel_safe or args.report_partial) and not args.run:
        ap.error("--skip-parallel-safe/--report-partial apply only to --run")
    kinds = None
    if args.kinds is not None:
        kinds = {k.strip() for k in args.kinds.split(",") if k.strip()}
        unknown = sorted(kinds - set(JOB_TYPES))
        if not kinds or unknown:
            ap.error(f"--kinds needs known job kinds (unknown: {', '.join(unknown) or 'none given'})")
    if args.run and bool(args.run_kind) != bool(args.run_params):
        ap.error("targeted --run requires both --run-kind and at least one --run-params")
    if args.run_kind and args.run_kind not in JOB_TYPES:
        ap.error(f"unknown --run-kind {args.run_kind!r}")
    for item in args.run_params:
        try:
            parsed = _parse_params(item)
        except (ValueError, json.JSONDecodeError) as exc:
            ap.error(f"--run-params is not valid JSON: {exc}")
        if not isinstance(parsed, dict):
            ap.error("--run-params must be a JSON object")

    # Child mode opens its own connections inside cmd_run_one; taking the write
    # lock here would deadlock it against its own parent.
    if args.run_one is not None:
        return cmd_run_one(args.run_one, args.db, args.meta)

    if args.run and not acquire_drain_lock():
        print("[queue] another drain holds the drain lock — leaving all jobs "
              "pending and exiting 0 (the queue is already being worked)")
        if args.report_partial:
            print(f"{PARTIAL_MARKER}queue drain did not start: another drain "
                  "holds the drain lock")
        return 0

    # A dry run must not take the writer or migrate the schema on the live store.
    if args.dry_run and not (args.enqueue or args.enqueue_nightly):
        ap.error("--dry-run only applies to --enqueue / --enqueue-nightly")
    con = db.connect(args.db, read_only=args.dry_run)
    try:
        if not args.dry_run:
            ensure_schema(con)
        if args.enqueue:
            return cmd_enqueue(con, args.enqueue, args.params, args.priority, args.mem_mb,
                               args.timeout_s, dry_run=args.dry_run, once=args.once)
        if args.enqueue_nightly:
            day = date.fromisoformat(args.date) if args.date else None
            return cmd_enqueue_nightly(
                con, day, weekday=args.weekday, kinds=kinds, dry_run=args.dry_run
            )
        if args.status:
            return cmd_status(con)
        return cmd_run(
            con, args.meta, db_path=args.db, jobs=args.jobs,
            run_kind=args.run_kind, run_params=args.run_params, kinds=kinds,
            skip_parallel_safe=args.skip_parallel_safe,
            report_partial=args.report_partial,
        )
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
