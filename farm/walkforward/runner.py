#!/usr/bin/env python
"""Walk-forward re-validate ONE active league book — the workload's unit of work.

Same honesty rule as the historical-backtest farm: **nothing about a strategy is
reimplemented here.** A fold is a real `sim/league.py.step()` loop over real
sessions — orders from the real strategy class, fills from the real
`sim/fills.py` (t+1 open, slippage tiers, liquidity guard, no same-bar fill,
never an invented bar), dividends from the real phase a0. This module only
decides WHICH sessions each fold covers and where the equity curve is cut.

Shape of one job (one book, all its folds):

    live store (READ ONLY)
      └─ scratch/wf__shared__<run>/replay.duckdb  built ONCE, read-only
           └─ scratch/wf__<book>__p<pid>/replay.duckdb  writable overlay
                ├─ hist_screen over the span's sessions ONCE per book
                └─ per fold: wipe sim tables → insert the LIVE portfolio →
                   step sessions → slice equity → train/validate stats

Queue workers share the immutable price/action/universe/fundamental base for a
run. Each book keeps its own small writable simulation and screen overlay, so
parallel results remain isolated while the large export is built only once.

Entry points:
    CLI:   farm/walkforward/runner.py --config template_top5
    Queue: run_job(params, con, meta_path=None) — job kind 'walkforward',
           params {"config_id": …, optional protocol overrides}
"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import multiprocessing
import os
import shutil
import signal
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from engine.lib import db, resources
from engine.lib import leverage as lev
from engine.lib.data_quality import data_snapshot, quality_class
from engine.lib.log import get_logger
from engine.lib.provenance import research_provenance
from engine.lib.settings import DATA_DIR, REPO_ROOT
from engine.lib.util import median, pct
from farm.backtest import hist_screen, stats
from farm.backtest.replay import (
    DEFAULT_REQUIRED,
    NEEDS_SCREEN,
    REQUIRED,
    REQUIRED_LOOKBACK,
    build_scratch,
    cost_assumptions,
    dollar_fees,
    install_cost_assumptions,
    is_reader,
)
from farm.walkforward import monthly as wf_monthly
from farm.walkforward import protocol, runtime_contract
from farm.walkforward.controls import declaration as comparison_declaration
from sim import calendar, execution, league, ledger
from sim import portfolio as _pf
from sim.schema import INITIAL_CASH, init_sim_schema

log = get_logger("wf")

SCRATCH_ROOT = REPO_ROOT / "scratch"
WF_DIR = DATA_DIR / "reports" / "walkforward"
RESULTS_DIR = WF_DIR / "results"
ACTIVE_LOCK = ".active.lock"
SHARED_RUN_ENV = "TRADING_ENGINE_WF_SHARED_RUN"
FOLD_WORKERS_ENV = "TRADING_ENGINE_WF_FOLD_WORKERS"
# What one fold worker costs. Each holds its own replay price cache (numpy, outside
# DuckDB's memory_limit), so the limit alone does not bound it: measured RssAnon peak
# 2.9-3.1 GB with this limit on the 12-year span (12.6M bars, 2026-12-22), plus headroom.
FOLD_WORKER_DUCKDB_MB = 1125
FOLD_WORKER_PEAK_MB = 3500

_SHARED_TABLES = (
    "prices", "universe", "fundamentals", "corporate_actions", "price_quarantine",
)


def _provenance(config: dict) -> dict:
    return research_provenance(config)


def _exit_on_sigterm(signum, _frame) -> None:
    """Make normal Python ``finally`` cleanup run for queue timeouts."""
    raise SystemExit(128 + signum)


def _install_sigterm_exit():
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    return previous


@contextmanager
def _hold_scratch_directory(path: Path, *, shared: bool = False):
    """Hold a flock proving that ``path`` belongs to a live worker."""
    path.mkdir(parents=True, exist_ok=True)
    fd = os.open(path / ACTIVE_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@contextmanager
def _exclusive_file_lock(path: Path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _reset_incomplete_shared(directory: Path) -> None:
    for child in directory.iterdir():
        if child.name in {ACTIVE_LOCK, ".build.lock"}:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)


@contextmanager
def _shared_store(live_con, scratch_root: Path, start: date, end: date,
                  verbose: bool):
    run_id = os.environ.get(SHARED_RUN_ENV)
    if not run_id:
        yield None
        return
    if not run_id.replace("-", "").replace("_", "").isalnum():
        raise ValueError(f"invalid {SHARED_RUN_ENV}")

    directory = Path(scratch_root) / f"wf__shared__{run_id}"
    expected = {"start": start.isoformat(), "end": end.isoformat()}
    ready = directory / ".ready.json"
    with _hold_scratch_directory(directory, shared=True):
        with _exclusive_file_lock(directory / ".build.lock"):
            if ready.exists():
                actual = json.loads(ready.read_text())
                if actual != expected:
                    raise RuntimeError(
                        f"shared walk-forward store span mismatch: {actual} != {expected}"
                    )
            else:
                _reset_incomplete_shared(directory)
                build_scratch(live_con, directory, start, end, verbose=verbose)
                resources.write_text_atomic(
                    ready, json.dumps(expected, sort_keys=True) + "\n"
                )
        yield directory / "replay.duckdb"


def _open_overlay(shared_path: Path, scratch_dir: Path, *, in_memory: bool = False):
    """Open a small writable DB whose immutable inputs are shared read-only."""
    if in_memory:
        con = db.connect(":memory:")
    else:
        path = scratch_dir / "replay.duckdb"
        path.unlink(missing_ok=True)
        con = db.connect(path)
    try:
        db.init_schema(con)
        db.init_queue_schema(con)
        db.init_mining_schema(con)
        db.init_actions_schema(con)
        init_sim_schema(con)
        quoted = str(shared_path).replace("'", "''")
        con.execute(f"ATTACH '{quoted}' AS wf_shared (READ_ONLY)")
        for table in _SHARED_TABLES:
            con.execute(
                f"CREATE TEMP VIEW {table} AS SELECT * FROM wf_shared.{table}"
            )
        return con
    except BaseException:
        con.close()
        raise


def _shared_screen_parquet(
    shared_path: Path,
    con,
    all_sessions: list[date],
    policy: str,
    verbose: bool,
) -> Path:
    """Build once per shared walk-forward run and reuse across all NEEDS_SCREEN books."""
    safe_policy = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(policy))
    screen_file = shared_path.parent / f"screen_{safe_policy}.parquet"
    lock_file = shared_path.parent / f".screen_{safe_policy}.lock"
    with _exclusive_file_lock(lock_file):
        if not screen_file.exists():
            shared_sessions = [
                row[0] for row in con.execute(
                    "SELECT DISTINCT date FROM prices ORDER BY date"
                ).fetchall()
            ]
            # Restrict to dates after warmup so screen matches full shared span.
            build_con = _open_overlay(shared_path, shared_path.parent, in_memory=True)
            try:
                hist_screen.screen_sessions(
                    build_con, shared_sessions, membership="prices",
                    passing_only=True, universe_policy=policy, verbose=verbose,
                )
                tmp = shared_path.parent / f".screen_{safe_policy}.{os.getpid()}.parquet"
                quoted_tmp = str(tmp).replace("'", "''")
                build_con.execute(
                    f"COPY (SELECT * FROM screen_results) TO '{quoted_tmp}' (FORMAT PARQUET)"
                )
                os.replace(tmp, screen_file)
            finally:
                build_con.close()
    return screen_file


def _resolve_fold_workers(n_folds: int) -> int:
    """How many groups the folds are split into (1 = replay them in this process).

    Order ids run on from fold to fold within a group and reach the result through
    ``pending_orders``, so the grouping must not depend on memory: `_fold_concurrency`
    decides how many groups run at once.
    """
    if n_folds <= 1:
        return 1
    raw = os.environ.get(FOLD_WORKERS_ENV)
    if raw is not None:
        try:
            return max(1, min(n_folds, int(raw)))
        except ValueError:
            return 1
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return 1
    cores = os.cpu_count() or 1
    return min(n_folds, 4) if cores >= 16 else 1


def _fold_concurrency(n_groups: int, mem_mb: int | None) -> int:
    """How many fold workers the job's declared memory covers; at least one."""
    return max(1, min(n_groups, int(mem_mb or 0) // FOLD_WORKER_PEAK_MB))


def _run_fold_batch(
    base_db_path: str,
    screen_parquet_path: str | None,
    span_start: date,
    span_end: date,
    book: dict,
    fold_items: list[tuple[dict, list[date], bool]],
    scratch_dir_str: str,
    initial_cash: float,
    execution_profile: str,
    verbose: bool,
) -> list[dict]:
    """Execute a subset of folds in an isolated spawned worker sharing base_db_path."""
    scratch_dir = Path(scratch_dir_str)
    worker_dir = scratch_dir / f"_w{os.getpid()}"
    worker_dir.mkdir(parents=True, exist_ok=True)
    con = _open_overlay(Path(base_db_path), worker_dir, in_memory=True)
    try:
        con.execute("SET threads = 1")
        con.execute(f"SET memory_limit = '{FOLD_WORKER_DUCKDB_MB}MB'")
        con.execute(f"SET temp_directory = '{worker_dir}'")
        if screen_parquet_path is not None:
            quoted_sp = screen_parquet_path.replace("'", "''")
            con.execute(
                f"INSERT INTO screen_results SELECT * FROM read_parquet('{quoted_sp}') "
                "WHERE run_date >= ? AND run_date <= ?",
                [span_start, span_end],
            )
        out = []
        with calendar.replay_price_cache(con):
            for fold_dict, sessions, is_clamped in fold_items:
                f = protocol.Fold(
                    index=fold_dict["index"],
                    train_start=date.fromisoformat(fold_dict["train_start"]),
                    split_date=date.fromisoformat(fold_dict["split_date"]),
                    validate_end=date.fromisoformat(fold_dict["validate_end"]),
                )
                fr = run_fold(
                    con, book, f, sessions, worker_dir, verbose=verbose,
                    initial_cash=initial_cash, execution_profile=execution_profile,
                )
                fr["train_start_clamped_to_data_floor"] = is_clamped
                out.append(fr)
        return out
    finally:
        con.close()
        shutil.rmtree(worker_dir, ignore_errors=True)

# Sim tables wiped between folds. `portfolios` is included on purpose: each fold
# re-creates the book from the LIVE config (D-WF4) with a fresh reference
# notional and a `created` stamp at the fold's own start (D-WF2).
SIM_TABLES = ("sim_dividends", "sim_fill_costs", "sim_execution_attempts",
              "sim_fills", "sim_orders", "sim_positions", "sim_equity",
              "portfolios")


# --------------------------------------------------------------------------- #
# the live league's own books
# --------------------------------------------------------------------------- #
def active_books(live_con) -> list[dict]:
    """Every active row of the LIVE `portfolios` table — league.generate_all's
    exact source — with the excluded books removed and the reason kept."""
    columns = {r[1] for r in live_con.execute(
        "PRAGMA table_info('portfolios')").fetchall()}
    initial_expr = ("COALESCE(initial_cash, ?)" if "initial_cash" in columns else "?")
    profile_expr = ("COALESCE(execution_profile, ?)"
                    if "execution_profile" in columns else "?")
    rows = live_con.execute(
        f"SELECT id, name, strategy, config, created, {initial_expr}, "
        f"{profile_expr} FROM portfolios WHERE active ORDER BY id",
        [INITIAL_CASH, execution.DEFAULT_PROFILE_ID]).fetchall()
    out = []
    for pid, name, strat, cfg_json, created, initial_cash, profile_id in rows:
        try:
            cfg = json.loads(cfg_json) if cfg_json else {}
        except (TypeError, json.JSONDecodeError):
            cfg = {}
        out.append({"id": pid, "name": name, "strategy": strat, "config": cfg,
                    "created": created.isoformat() if created else None,
                    "initial_cash": float(initial_cash),
                    "execution_profile": profile_id,
                    "cost": cost_assumptions(live_con, pid),
                    "config_json": cfg_json,
                    "excluded": protocol.excluded_reason(pid, strat)})
    return out


def book_by_id(live_con, config_id: str) -> dict:
    for b in active_books(live_con):
        if b["id"] == config_id:
            return b
    raise SystemExit(f"[wf] {config_id!r} is not an active row in `portfolios` "
                     f"(the live league's book list). Nothing to re-validate.")


def data_floor(live_con, strategy: str,
               required_tickers: tuple[str, ...] | None = None) -> date:
    """Earliest session at which this book's required tickers all have enough bars."""
    floors = []
    for tk in required_tickers or tuple(REQUIRED.get(strategy, DEFAULT_REQUIRED)):
        row = live_con.execute(
            "SELECT date FROM prices WHERE ticker = ? ORDER BY date "
            "LIMIT 1 OFFSET ?", [tk, REQUIRED_LOOKBACK]).fetchone()
        if row is None:
            raise SystemExit(f"[wf] required ticker {tk} has fewer than "
                             f"{REQUIRED_LOOKBACK + 1} bars")
        floors.append(row[0])
    return max(floors)


def min_train_end(live_con, floor: date) -> date | None:
    """The session on which a training window opened at `floor` (itself a session)
    first holds protocol.MIN_TRAIN_SESSIONS sessions; None if the store ends first."""
    session = floor
    for _ in range(protocol.MIN_TRAIN_SESSIONS - 1):
        session = live_con.execute(
            "SELECT MIN(date) FROM prices WHERE date > ?", [session]).fetchone()[0]
        if session is None:
            return None
    return session


# --------------------------------------------------------------------------- #
# per-fold replay
# --------------------------------------------------------------------------- #
def _reset_sim(con) -> None:
    for t in SIM_TABLES:
        con.execute(f"DELETE FROM {t}")


def _insert_book(con, book: dict, created: date, initial_cash: float,
                 execution_profile: str) -> None:
    con.execute(
        "INSERT INTO portfolios (id, name, strategy, config, created, active, "
        "cash, initial_cash, execution_profile)"
        " VALUES (?, ?, ?, ?, ?, TRUE, ?, ?, ?)",
        [book["id"], book["name"], book["strategy"], book["config_json"],
         created, initial_cash, initial_cash, execution_profile])
    # A live book's fold pays its dollar fees from the book's own break (D0);
    # a candidate `book` without "cost" keeps the compatibility profile.
    install_cost_assumptions(con, book["id"], book.get("cost"))


def _slice(eq: list[tuple], lo: date | None, hi: date | None) -> tuple[list, list]:
    rows = [r for r in eq
            if (lo is None or r[0] >= lo) and (hi is None or r[0] <= hi)]
    return [r[0] for r in rows], [float(r[1]) for r in rows]


def _state_rebuild_matches(con, portfolio_id: str) -> bool:
    """Rebuild cash/positions from ledgers and compare with incremental state."""
    cash_before = float(con.execute(
        "SELECT cash FROM portfolios WHERE id = ?", [portfolio_id]
    ).fetchone()[0])
    positions_before = {
        ticker: (float(qty), float(avg_cost))
        for ticker, qty, avg_cost in con.execute(
            "SELECT ticker, qty, avg_cost FROM sim_positions "
            "WHERE portfolio_id = ? ORDER BY ticker", [portfolio_id]
        ).fetchall()
    }
    _pf.rebuild_state(con)
    cash_after = float(con.execute(
        "SELECT cash FROM portfolios WHERE id = ?", [portfolio_id]
    ).fetchone()[0])
    positions_after = {
        ticker: (float(qty), float(avg_cost))
        for ticker, qty, avg_cost in con.execute(
            "SELECT ticker, qty, avg_cost FROM sim_positions "
            "WHERE portfolio_id = ? ORDER BY ticker", [portfolio_id]
        ).fetchall()
    }
    if not math.isclose(cash_before, cash_after, rel_tol=1e-10, abs_tol=1e-6):
        return False
    if positions_before.keys() != positions_after.keys():
        return False
    return all(
        math.isclose(before[0], positions_after[ticker][0], rel_tol=1e-10, abs_tol=1e-8)
        and math.isclose(before[1], positions_after[ticker][1], rel_tol=1e-10, abs_tol=1e-8)
        for ticker, before in positions_before.items()
    )


def run_fold(con, book: dict, fold: protocol.Fold, sessions: list[date],
             data_dir: Path, verbose: bool = True,
             initial_cash: float | None = None,
             execution_profile: str | None = None, fold_prepare=None) -> dict:
    """Replay one fold in the scratch store and return its two stat packs."""
    if len(sessions) < 3:
        return {**fold.as_dict(), "status": "skipped",
                "reason": f"only {len(sessions)} session(s) in the fold window"}

    t0 = time.time()
    _reset_sim(con)
    if fold_prepare is not None:
        fold_prepare(con, book, fold, sessions)
    _insert_book(con, book, sessions[0], initial_cash, execution_profile)
    with calendar.replay_price_cache(con), ledger.projection_checkpoints():
        prev_threads = con.execute("SELECT current_setting('threads')").fetchone()[0]
        con.execute("SET threads = 1")
        try:
            for d in sessions:
                # A scratch replay holds no account book; never attach the live pit stores.
                league.step(con, d, data_dir, rerun=False, verbose=False,
                            report_policy="deferred", no_accounts=True)
        finally:
            con.execute(f"SET threads = {int(prev_threads)}")
    league.write_reports(con, sessions[-1], data_dir)

    eq = con.execute(
        "SELECT date, equity FROM sim_equity WHERE portfolio_id = ? ORDER BY date",
        [book["id"]]).fetchall()
    if len(eq) < 3:
        return {**fold.as_dict(), "status": "skipped",
                "reason": f"only {len(eq)} equity row(s) written"}

    split = max([r[0] for r in eq if r[0] <= fold.split_date],
                default=eq[0][0])
    tr_d, tr_e = _slice(eq, None, split)
    # The validate slice is BASED at the split row, so validate total return is
    # E_end / E_split − 1 and the two windows abut without double-counting a day.
    va_d, va_e = _slice(eq, split, None)

    bil = stats.bil_daily_returns(con, eq[0][0], eq[-1][0])
    n_fills = con.execute(
        "SELECT COUNT(*) FROM sim_fills WHERE portfolio_id = ?",
        [book["id"]]).fetchone()[0]
    fees_usd = dollar_fees(con, book["id"])
    n_rej = con.execute(
        "SELECT COUNT(*) FROM sim_orders WHERE portfolio_id = ? AND "
        "status = 'rejected'", [book["id"]]).fetchone()[0]
    pending_orders = [
        {"id": int(order_id), "ticker": ticker, "side": side,
         "signal_date": signal_date.isoformat()}
        for order_id, ticker, side, signal_date in con.execute(
            "SELECT id, ticker, side, signal_date FROM sim_orders "
            "WHERE portfolio_id = ? AND status = 'pending' "
            "ORDER BY id", [book["id"]]
        ).fetchall()
    ]
    n_pending = len(pending_orders)
    n_capacity_rejected = con.execute(
        "SELECT COUNT(*) FROM sim_execution_attempts a "
        "JOIN sim_orders o ON o.id = a.order_id "
        "WHERE o.portfolio_id = ? AND a.outcome = 'rejected' "
        "AND a.reject_reason LIKE 'illiquid:%'", [book["id"]]
    ).fetchone()[0]
    initial_entry_missing_assets: list[str] = []
    missing_required_signal_prices: list[dict] = []
    expected_assets = tuple(book.get("expected_assets") or ())
    if expected_assets:
        first_signal = con.execute(
            "SELECT MIN(signal_date) FROM sim_orders WHERE portfolio_id = ? "
            "AND side = 'buy'", [book["id"]]
        ).fetchone()[0]
        filled = set()
        if first_signal is not None:
            filled = {
                ticker for ticker, status in con.execute(
                    "SELECT ticker, status FROM sim_orders WHERE portfolio_id = ? "
                    "AND side = 'buy' AND signal_date = ?",
                    [book["id"], first_signal],
                ).fetchall()
                if status == "filled"
            }
        initial_entry_missing_assets = sorted(set(expected_assets) - filled)
        required_dates = [sessions[0]]
        if book.get("quarter_end_signals"):
            required_dates.extend(
                d for d in sessions[1:]
                if d.month in (3, 6, 9, 12) and calendar.is_month_signal(con, d)
            )
        placeholders = ",".join("?" for _ in expected_assets)
        for signal_date in required_dates:
            present = {
                ticker for (ticker,) in con.execute(
                    "SELECT ticker FROM prices WHERE date = ? AND close > 0 "
                    f"AND ticker IN ({placeholders})",
                    [signal_date, *expected_assets],
                ).fetchall()
            }
            missing = sorted(set(expected_assets) - present)
            if missing:
                missing_required_signal_prices.append({
                    "date": signal_date.isoformat(), "tickers": missing,
                })
    n_val_fills = con.execute(
        "SELECT COUNT(*) FROM sim_fills WHERE portfolio_id = ? AND fill_date > ?",
        [book["id"], split]).fetchone()[0]
    n_div = con.execute(
        "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM sim_dividends "
        "WHERE portfolio_id = ?", [book["id"]]).fetchone()

    # How many names this fold could actually see. The survivorship disclosure
    # printed in every report is a FLAT "~+7pp/yr", and that is wrong in shape:
    # `prices` holds only tickers listed TODAY, so the further back a fold
    # reaches the smaller and more winner-selected its cross-section becomes.
    # Measured 2026-08-20 against World Bank listing counts: the store covers
    # ~11% of the companies that existed in 1996, ~24% in 2003 and ~42% in 2014.
    # A reader comparing fold 1 to fold 10 is comparing two different universes,
    # and until now nothing on the page said so.
    n_universe = con.execute(
        "SELECT COUNT(DISTINCT ticker) FROM prices WHERE date BETWEEN ? AND ?",
        [split, sessions[-1]]).fetchone()[0]

    # A book that never bought anything did not "return 0.00%" — it did nothing.
    # Its equity curve is the initial cash, flat, and every stat derived from it
    # (return, drawdown, Sharpe) is an artefact of that, not a measurement. Three
    # separate defects in this codebase have surfaced as a plausible-looking 0%
    # row rather than an error (NEEDS_SCREEN allow-list, null cadence, and
    # ew_voltarget's min_obs > lookback), so the fold is labelled INERT and
    # excluded from every summary rather than ranked against real candidates.
    if n_fills == 0:
        return {**fold.as_dict(), "status": "inert",
                "sessions": len(sessions),
                "first_session": sessions[0].isoformat(),
                "last_session": sessions[-1].isoformat(),
                "runtime_s": round(time.time() - t0, 1),
                "reason": "0 fills over the whole fold — the book never traded, "
                          "so its flat equity is not a result"}

    out = {
        **fold.as_dict(),
        "status": "ok",
        "sessions": len(sessions),
        "first_session": sessions[0].isoformat(),
        "last_session": sessions[-1].isoformat(),
        "split_session": split.isoformat(),
        "n_fills": n_fills,
        "dollar_fees": fees_usd,
        "n_validate_fills": n_val_fills,
        "n_rejected": n_rej,
        "n_pending": n_pending,
        "pending_orders": pending_orders,
        "n_capacity_rejected": n_capacity_rejected,
        "initial_entry_missing_assets": initial_entry_missing_assets,
        "missing_required_signal_prices": missing_required_signal_prices,
        "n_dividend_credits": n_div[0],
        "validate_universe": n_universe,
        "dividend_cash": float(n_div[1]),
        "runtime_s": round(time.time() - t0, 1),
        "train": stats.equity_stats(tr_d, tr_e, bil, initial_cash),
        "validate": stats.equity_stats(va_d, va_e, bil),
        # Month-end equity of the validate slice (base row = the split
        # session), so monthly.py can pool paired monthly excess across folds
        # without a replay. Additive: nothing above reads it. (2026-09-02)
        "validate_monthly_equity": wf_monthly.month_end_points(va_d, va_e),
    }
    if book.get("verify_rebuild_state"):
        out["state_rebuild_matches"] = _state_rebuild_matches(con, book["id"])
    if verbose:
        v, t = out["validate"], out["train"]
        log.info(f"[wf]   fold {fold.index}: train {pct(t.get('total_return'))} "
              f"({t.get('start_date')}→{t.get('end_date')}) | "
              f"validate {pct(v.get('total_return'))} "
              f"({v.get('start_date')}→{v.get('end_date')}) "
              f"maxDD {pct(v.get('max_dd'))} fills {n_val_fills} "
              f"[{out['runtime_s']}s]")
    return out


# --------------------------------------------------------------------------- #
# the job
# --------------------------------------------------------------------------- #
_DEFAULT_RUN_FOLD = run_fold


def run_book(live_con, config_id: str, *,
             train_months: int = protocol.TRAIN_MONTHS,
             validate_months: int = protocol.VALIDATE_MONTHS,
             step_months: int = protocol.STEP_MONTHS,
             n_folds: int = protocol.N_FOLDS,
             anchor: date | None = None,
             scratch_root: Path = SCRATCH_ROOT,
             results_dir: Path = RESULTS_DIR,
             keep_scratch: bool = False, write_result: bool = True,
             # threads 16 -> 4 (2026-08-20): measured — throughput at batch
             # width 8 is identical with 4 threads vs 2 (and vs 8); DuckDB
             # threads only help the short scratch/screen phase while the
             # fold loop is Python-bound. Lower default keeps a width-8 batch
             # near ~2.5-3 cores/worker, under the load guard.
             verbose: bool = True, threads: int | None = 4,
             mem_mb: int | None = 8000, book: dict | None = None,
             initial_cash: float | None = None,
             execution_profile: str | None = None,
             scratch_prepare=None, fold_prepare=None,
             release_live: bool = False) -> dict:
    # `release_live` closes `live_con` once its start-of-run reads are done, so
    # an hours-long fold loop never holds a reader on the live store (a DuckDB
    # reader blocks every writer). Only an owner that will not reuse it opts in.
    # `book` is the CANDIDATE seam (farm/sweep). Production passes nothing and
    # the config is read from the live `portfolios` row, which is the whole
    # point of the walk-forward: it re-validates the rule the league is actually
    # trading, not a re-typed copy of it. A caller that passes `book` is
    # explicitly testing something that is NOT in the league -- a parameter
    # variant or a proposed rule -- and such a run must write to its own
    # results_dir so a candidate can never be mistaken for a live book's record.
    book = book if book is not None else book_by_id(live_con, config_id)
    initial_cash = float(
        book.get("initial_cash", INITIAL_CASH)
        if initial_cash is None else initial_cash)
    if not initial_cash > 0:
        raise ValueError("initial_cash must be positive")
    profile = execution.resolve_profile(
        execution_profile or book.get("execution_profile"))
    if book["excluded"]:
        raise SystemExit(f"[wf] {config_id} is excluded: {book['excluded']}")

    # Capture this before folds, scratch construction, or strategy execution.
    # A long run must identify the tree loaded at its start, not whichever tree
    # happens to be on disk when the result is finally serialized.
    run_provenance = _provenance(book["config"])
    run_data_snapshot = data_snapshot(live_con)
    run_comparison = book.get("comparison") or comparison_declaration(config_id)
    t0 = time.time()
    if anchor is None:
        anchor = live_con.execute("SELECT MAX(date) FROM prices").fetchone()[0]
    folds = protocol.make_folds(anchor, train_months=train_months,
                                validate_months=validate_months,
                                step_months=step_months, n_folds=n_folds)
    shared_span_start = min(f.train_start for f in folds)
    shared_span_end = max(f.validate_end for f in folds)

    floor = data_floor(
        live_con, book["strategy"], tuple(book.get("required_tickers") or ()))
    train_end = min_train_end(live_con, floor)
    kept: list[protocol.Fold] = []
    dropped: list[dict] = []
    clamped_ids: set[int] = set()
    for f in folds:
        # A fold whose VALIDATE window opens at or before the data floor has no
        # out-of-sample content for this book — dropped and said so, never
        # silently shortened into something that looks like a result.
        if f.split_date <= floor:
            dropped.append({**f.as_dict(), "status": "dropped",
                            "reason": f"validate window opens {f.split_date}, at "
                                      f"or before this book's data floor {floor}"})
            continue
        # A train window clamped below MIN_TRAIN_SESSIONS has no baseline at all:
        # dropped and said so, with the planned geometry like the drop above.
        if protocol.short_training_window(f, floor, train_end):
            n_train = len(hist_screen.sessions_between(live_con, floor, f.split_date))
            dropped.append({**f.as_dict(), "status": "dropped",
                            "reason": f"train window clamped to this book's data floor "
                                      f"{floor} holds {n_train} session(s) through "
                                      f"{f.split_date}, fewer than the protocol minimum "
                                      f"of {protocol.MIN_TRAIN_SESSIONS}"})
            continue
        # A short TRAIN window is a weaker baseline, not a wrong one: clamp and label.
        if f.train_start < floor:
            f = protocol.Fold(index=f.index, train_start=floor,
                              split_date=f.split_date,
                              validate_end=f.validate_end)
            clamped_ids.add(f.index)
        kept.append(f)

    if not kept:
        raise SystemExit(f"[wf] {config_id}: no fold survives the data floor {floor}")

    span_start = min(f.train_start for f in kept)
    span_end = max(f.validate_end for f in kept)
    span_start = live_con.execute(
        "SELECT MIN(date) FROM prices WHERE date >= ?", [span_start]).fetchone()[0]
    span_end = live_con.execute(
        "SELECT MAX(date) FROM prices WHERE date <= ?", [span_end]).fetchone()[0]
    all_sessions = hist_screen.sessions_between(live_con, span_start, span_end)

    log.info(f"[wf] {config_id} ({book['strategy']}): {len(kept)} fold(s), "
          f"{len(all_sessions)} sessions {span_start} → {span_end} "
          f"(anchor {anchor}, floor {floor})")
    log.info(protocol.describe(anchor, kept, train_months=train_months,
                            validate_months=validate_months,
                            step_months=step_months))

    # The writable overlay is namespaced by PID. Queue walk-forward workers
    # attach one immutable run-level base read-only; direct and sweep callers
    # without the queue's run token retain the standalone scratch path.
    scratch_dir = Path(scratch_root) / f"wf__{config_id}__p{os.getpid()}"
    shutil.rmtree(scratch_dir, ignore_errors=True)
    result: dict = {}
    con = None
    cleanup = ExitStack()
    previous_sigterm = _install_sigterm_exit()
    try:
        cleanup.enter_context(_hold_scratch_directory(scratch_dir))
        t_scratch = time.time()
        shared_path = cleanup.enter_context(
            _shared_store(
                live_con, Path(scratch_root), shared_span_start, shared_span_end,
                verbose,
            )
        )
        if shared_path is None:
            db_path = build_scratch(live_con, scratch_dir, span_start, span_end,
                                    verbose=verbose)
            con = db.connect(db_path)
        else:
            db_path = scratch_dir / "replay.duckdb"
            con = _open_overlay(shared_path, scratch_dir, in_memory=not keep_scratch)
        scratch_s = time.time() - t_scratch

        if threads:
            con.execute(f"SET threads = {int(threads)}")
        if mem_mb:
            con.execute(f"SET memory_limit = '{int(mem_mb)}MB'")
        con.execute(f"SET temp_directory = '{scratch_dir}'")
        research_input = (
            scratch_prepare(live_con, con, span_start, span_end, all_sessions)
            if scratch_prepare is not None else None
        )
        if release_live:
            live_con.close()

        t_screen = time.time()
        n_screen = 0
        screen_parquet: Path | None = None
        # Resolved once per book and RECORDED in the result JSON below — see the
        # same note in farm/backtest/replay.py. Every fold of a book shares one
        # screen, so one policy per book is the right granularity.
        policy = lev.resolve_policy(None)
        if book["strategy"] in NEEDS_SCREEN:
            if shared_path is not None and scratch_prepare is None:
                screen_parquet = _shared_screen_parquet(
                    shared_path, con, all_sessions, policy, verbose,
                )
                quoted_sp = str(screen_parquet).replace("'", "''")
                con.execute(
                    f"INSERT INTO screen_results SELECT * FROM read_parquet('{quoted_sp}') "
                    "WHERE run_date >= ? AND run_date <= ?",
                    [span_start, span_end],
                )
                n_screen = con.execute("SELECT COUNT(*) FROM screen_results").fetchone()[0]
            else:
                n_screen = hist_screen.screen_sessions(
                    con, all_sessions, membership="prices", passing_only=True,
                    universe_policy=policy, verbose=verbose)
        screen_s = time.time() - t_screen

        fold_workers = _resolve_fold_workers(len(kept))
        main_file = getattr(sys.modules.get("__main__"), "__file__", None)
        can_parallel = (
            fold_workers > 1
            and fold_prepare is None
            and scratch_prepare is None
            and not keep_scratch
            and run_fold is _DEFAULT_RUN_FOLD
            and main_file not in {None, "<stdin>", "<string>"}
        )
        if can_parallel:
            base_db = shared_path if shared_path is not None else db_path
            if book["strategy"] in NEEDS_SCREEN and screen_parquet is None:
                screen_parquet = scratch_dir / "screen_results.parquet"
                quoted_sp = str(screen_parquet).replace("'", "''")
                con.execute(
                    f"COPY (SELECT * FROM screen_results) TO '{quoted_sp}' (FORMAT PARQUET)"
                )
            con.close()
            con = None
            chunks: list[list[tuple[dict, list[date], bool]]] = [[] for _ in range(fold_workers)]
            for idx, f in enumerate(kept):
                fs = [d for d in all_sessions if f.train_start <= d <= f.validate_end]
                chunks[idx % fold_workers].append((f.as_dict(), fs, f.index in clamped_ids))
            ctx = multiprocessing.get_context("spawn")
            by_index: dict[int, dict] = {}
            workers: list = []
            try:
                with ProcessPoolExecutor(
                    max_workers=_fold_concurrency(fold_workers, mem_mb), mp_context=ctx,
                ) as pool:
                    futs = [
                        pool.submit(
                            _run_fold_batch,
                            str(base_db),
                            str(screen_parquet) if screen_parquet is not None else None,
                            span_start,
                            span_end,
                            book,
                            chunk,
                            str(scratch_dir),
                            initial_cash,
                            profile.id,
                            verbose,
                        )
                        for chunk in chunks if chunk
                    ]
                    workers = multiprocessing.active_children()
                    for fut in futs:
                        for fr in fut.result():
                            by_index[fr["index"]] = fr
            except BrokenProcessPool as exc:
                codes = sorted({p.exitcode for p in workers if p.exitcode})
                raise RuntimeError(
                    f"{config_id}: a fold worker died without a Python error "
                    f"(exit code(s) {', '.join(map(str, codes)) or 'unknown'}); -9 means the "
                    "operating system killed it, usually because the host ran out of memory"
                ) from exc
            fold_results = [by_index[f.index] for f in kept]
        else:
            fold_results = []
            cache_ctx = (
                calendar.replay_price_cache(con)
                if fold_prepare is None else ExitStack()
            )
            with cache_ctx:
                for f in kept:
                    fs = [d for d in all_sessions
                          if f.train_start <= d <= f.validate_end]
                    fr = run_fold(
                        con, book, f, fs, scratch_dir, verbose=verbose,
                        initial_cash=initial_cash, execution_profile=profile.id,
                        fold_prepare=fold_prepare)
                    fr["train_start_clamped_to_data_floor"] = f.index in clamped_ids
                    fold_results.append(fr)

        result = {
            "config_id": config_id,
            "name": book["name"],
            "strategy": book["strategy"],
            "cadence": book["config"].get("cadence"),
            "expectation": book["config"].get("expectation"),
            "kill_criterion": book["config"].get("kill_criterion"),
            "description": book["config"].get("description"),
            "initial_cash": initial_cash,
            "execution_profile": profile.as_dict(),
            "cost_profile": book.get("cost"),
            "data_quality_class": (
                book.get("data_quality_class") or quality_class(book["strategy"])
            ),
            "data_snapshot": run_data_snapshot,
            "comparison": run_comparison,
            # Stamped so results produced under different fill arithmetic can
            # never be silently compared. See sim/portfolio.FILL_MODEL_VERSION.
            "fill_model": _pf.FILL_MODEL_VERSION,
            "runtime_contract": runtime_contract.payload(),
            "data_floor": floor.isoformat(),
            "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "protocol": protocol.protocol_dict(
                anchor, kept, train_months=train_months,
                validate_months=validate_months, step_months=step_months),
            "dropped_folds": [d for d in dropped if d],
            "screen_rows": n_screen,
            "universe_policy": policy,
            "screen_source": "hist" if book["strategy"] in NEEDS_SCREEN
                             else "not-used",
            "registered": book.get("created"),
            **({"research_input": research_input} if research_input is not None else {}),
            **run_provenance,
            "span_start": span_start.isoformat(),
            "span_end": span_end.isoformat(),
            "sessions": len(all_sessions),
            "scratch_s": round(scratch_s, 1),
            "screen_s": round(screen_s, 1),
            "runtime_s": round(time.time() - t0, 1),
            "folds": fold_results,
            "summary": summarize(fold_results),
        }
        if write_result:
            results_dir.mkdir(parents=True, exist_ok=True)
            out = results_dir / f"{config_id}.json"
            resources.write_text_atomic(
                out, json.dumps(result, indent=2, sort_keys=True,
                                allow_nan=False) + "\n"
            )
            log.info(f"[wf] wrote {out}")
    finally:
        try:
            if con is not None:
                con.close()
        finally:
            try:
                cleanup.close()
            finally:
                try:
                    if keep_scratch:
                        (scratch_dir / ".keep").touch(exist_ok=True)
                    else:
                        shutil.rmtree(scratch_dir, ignore_errors=True)
                finally:
                    signal.signal(signal.SIGTERM, previous_sigterm)

    s = result.get("summary", {})
    wr = s.get("validate_win_rate")
    n_inert = s.get("n_folds_inert") or 0
    if n_inert:
        log.info(f"[wf] {config_id}: {n_inert} INERT fold(s) — the book placed 0 "
              f"fills there; excluded from the summary")
    log.info(f"[wf] {config_id} done in {result.get('runtime_s')}s: "
          f"{s.get('n_folds_ok')} fold(s), validate win rate "
          f"{'·' if wr is None else f'{wr * 100:.0f}%'}, mean validate "
          f"{pct(s.get('mean_validate_total'))}, mean decay "
          f"{pct(s.get('mean_decay_cagr'))}")
    return result


def summarize(folds: list[dict]) -> dict:
    ok = [f for f in folds if f.get("status") == "ok"]
    vt = [f["validate"].get("total_return") for f in ok
          if f["validate"].get("total_return") is not None]
    vc = [f["validate"].get("cagr") for f in ok
          if f["validate"].get("cagr") is not None]
    tc = [f["train"].get("cagr") for f in ok if f["train"].get("cagr") is not None]
    dd = [f["validate"].get("max_dd") for f in ok
          if f["validate"].get("max_dd") is not None]
    sh = [f["validate"].get("sharpe") for f in ok
          if f["validate"].get("sharpe") is not None
          and f["validate"]["sharpe"] == f["validate"]["sharpe"]]
    decay = [f["validate"]["cagr"] - f["train"]["cagr"] for f in ok
             if f["validate"].get("cagr") is not None
             and f["train"].get("cagr") is not None]
    inert = [f for f in folds if f.get("status") == "inert"]
    return {
        "n_folds_ok": len(ok),
        # Counted and carried, never dropped quietly: a candidate that is inert
        # in most of its folds is a broken config, and that has to be readable
        # off the summary without opening the fold list.
        "n_folds_inert": len(inert),
        "validate_win_rate": (sum(1 for v in vt if v > 0) / len(vt)) if vt else None,
        "mean_validate_total": (sum(vt) / len(vt)) if vt else None,
        "median_validate_total": median(vt),
        "worst_validate_total": min(vt) if vt else None,
        "best_validate_total": max(vt) if vt else None,
        "mean_validate_cagr": (sum(vc) / len(vc)) if vc else None,
        "mean_train_cagr": (sum(tc) / len(tc)) if tc else None,
        "mean_decay_cagr": (sum(decay) / len(decay)) if decay else None,
        "mean_validate_sharpe": (sum(sh) / len(sh)) if sh else None,
        "worst_validate_max_dd": min(dd) if dd else None,
        "latest_validate_total": (ok[-1]["validate"].get("total_return")
                                  if ok else None),
        "total_validate_fills": sum(f.get("n_validate_fills", 0) for f in ok),
    }


# --------------------------------------------------------------------------- #
# queue entry point
# --------------------------------------------------------------------------- #
def run_job(params: dict, con, meta_path=None) -> None:
    """Queue dispatch (job kind 'walkforward'), params {config_id, …overrides}.

    `con` is the runner's LIVE connection and is used READ-ONLY here (SELECTs
    plus `COPY … TO` parquet inside build_scratch); every write goes to the
    job's scratch store or to data/reports/walkforward/. A queue child's reader
    is closed once the scratch store is built, before the fold loop.
    """
    cfg_id = params.get("config_id")
    if not cfg_id:
        raise ValueError("walkforward job needs params {'config_id': …}")
    anchor = params.get("anchor")
    # `results_dir` / `scratch_root` exist so a shakedown on a COPY of the store
    # can be driven through the real queue path without writing proof numbers
    # into the committed data/reports/walkforward/. Production jobs omit both.
    results_dir = Path(params.get("results_dir") or RESULTS_DIR)
    scratch_root = Path(params.get("scratch_root") or SCRATCH_ROOT)
    run_book(
        con, cfg_id,
        train_months=int(params.get("train_months", protocol.TRAIN_MONTHS)),
        validate_months=int(params.get("validate_months",
                                       protocol.VALIDATE_MONTHS)),
        step_months=int(params.get("step_months", protocol.STEP_MONTHS)),
        n_folds=int(params.get("n_folds", protocol.N_FOLDS)),
        anchor=date.fromisoformat(anchor) if anchor else None,
        results_dir=results_dir, scratch_root=scratch_root,
        mem_mb=params.get("mem_mb", 4500),
        initial_cash=(float(params["initial_cash"])
                      if "initial_cash" in params else None),
        execution_profile=params.get("execution_profile"),
        release_live=is_reader(con),
    )
    if __package__:
        from . import report
    else:  # pragma: no cover
        from farm.walkforward import report
    report.write_reports(results_dir=results_dir, out_dir=results_dir.parent)


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(
        description="Walk-forward re-validate one active league book.")
    ap.add_argument("--db", default=str(db.DEFAULT_DB), help="LIVE store (read-only)")
    ap.add_argument("--config", required=True, help="book id, or 'list'")
    ap.add_argument("--train-months", type=int, default=protocol.TRAIN_MONTHS)
    ap.add_argument("--validate-months", type=int, default=protocol.VALIDATE_MONTHS)
    ap.add_argument("--step-months", type=int, default=protocol.STEP_MONTHS)
    ap.add_argument("--folds", type=int, default=protocol.N_FOLDS)
    ap.add_argument("--anchor", default=None, help="window anchor (default: last session)")
    ap.add_argument("--scratch-root", default=str(SCRATCH_ROOT))
    ap.add_argument("--results-dir", default=str(RESULTS_DIR))
    ap.add_argument("--keep-scratch", action="store_true")
    ap.add_argument("--no-result", action="store_true")
    ap.add_argument("--no-report", action="store_true")
    ap.add_argument("--threads", type=int, default=4)  # measured 2026-08-20: see run_book
    ap.add_argument("--initial-cash", type=float, default=None,
                    help="override the portfolio's persisted starting capital")
    ap.add_argument("--execution-profile", default=None,
                    choices=list(execution.PROFILES),
                    help="override the portfolio's persisted execution profile")
    args = ap.parse_args()

    live = db.connect(args.db, read_only=True)
    try:
        if args.config == "list":
            for b in active_books(live):
                mark = f"  EXCLUDED: {b['excluded']}" if b["excluded"] else ""
                print(f"{b['id']:<28} {b['strategy']:<24} "
                      f"{str(b['config'].get('cadence')):<8}{mark}")
            return 0
        run_book(live, args.config,
                 train_months=args.train_months,
                 validate_months=args.validate_months,
                 step_months=args.step_months, n_folds=args.folds,
                 anchor=date.fromisoformat(args.anchor) if args.anchor else None,
                 scratch_root=Path(args.scratch_root),
                 results_dir=Path(args.results_dir),
                 keep_scratch=args.keep_scratch,
                 write_result=not args.no_result, threads=args.threads,
                 initial_cash=args.initial_cash,
                 execution_profile=args.execution_profile,
                 release_live=True)
    finally:
        live.close()
    if not args.no_result and not args.no_report:
        from farm.walkforward import report
        for f in report.write_reports(results_dir=Path(args.results_dir)):
            log.info(f"[wf] report → {f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
