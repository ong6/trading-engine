"""Offline operational replay. Market inputs and the advancing books have different owners."""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from engine import actions, forward_review, market_date, screen, xs_forward_review
from engine.lib import db, store_limits
from sim import league, nyse

# The read side of the operational league. No book, order, rank or forward result
# is taken from the input file. Ranks are generated on the advancing checkpoint.
MARKET_TABLES = ("prices", "universe", "universe_snapshot", "price_quarantine",
                 "corporate_actions", "fundamentals", "earnings_calendar", "macro_signals")
# Read by the re-pin planner as well as the checkpoint guard below.
MONITOR_READERS = {
    "engine.forward_review": ("sim/session_replay.py",),
    "engine.xs_forward_review": ("sim/session_replay.py",),
}


def bind_market(con, capture: Path, day: date) -> None:
    resolved = capture.resolve(strict=True)
    if (store_limits.store_path_guarded(resolved) or resolved.name == "market.duckdb"
            or (db.DEFAULT_DB.exists() and resolved.samefile(db.DEFAULT_DB))):
        raise ValueError("replay requires a private decision-time capture outside the operational store")
    path = str(resolved).replace("'", "''")
    con.execute(f"ATTACH '{path}' AS captured (TYPE DUCKDB, READ_ONLY)")
    for table in MARKET_TABLES:
        con.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM captured.main.{table}")
    directory, latest = con.execute(
        "SELECT (SELECT max(snapshot_date) FROM universe_snapshot), (SELECT max(date) FROM prices)"
    ).fetchone()
    if (directory, latest) != (day, day):
        raise ValueError(f"not the market capture for {day}: directory={directory}, prices={latest}")
    if con.execute("SELECT 1 FROM corporate_actions WHERE value IS NULL OR "
                   "NOT isfinite(value) OR value<=0 LIMIT 1").fetchone():
        raise ValueError("corporate_actions contains an invalid captured value")
    # A January refetch trimmed to December market dates is not a December capture.
    for table, stamp in (("prices", "fetched_at"), ("corporate_actions", "fetched_at"),
                         ("price_quarantine", "greatest(confirmed_at,resolved_at)"),
                         ("fundamentals", "fetched_at"), ("earnings_calendar", "fetched_at"),
                         ("macro_signals", "fetch_as_of"), ("captured.main.split_adjustments",
                                                          "applied_at")):
        if con.execute(f"SELECT 1 FROM {table} WHERE {stamp} >= ? LIMIT 1",
                       [day + timedelta(days=1)]).fetchone():
            raise ValueError(f"{table} contains observations after {day}")
    if db.latest_operational_market_date(con) != day:
        raise ValueError(f"session {day} does not pass the nightly breadth gate")


def advance_share_basis(con, day: date) -> None:
    """A capture's prices are already reconciled. Apply only the book side, once.

    An amended watermark or a repair is not a new nightly split. Don't infer
    what happened to a held lot or pending order from two end states.
    """
    source = "captured.main.split_adjustments"
    if con.execute(f"SELECT 1 FROM {source} WHERE ratio IS NULL OR "
                   "NOT isfinite(ratio) OR ratio<=0 LIMIT 1").fetchone():
        raise ValueError("invalid captured split ratio; no book transition applied")
    if con.execute(f"SELECT * FROM split_adjustments EXCEPT SELECT * FROM {source} LIMIT 1"
                   ).fetchone():
        raise ValueError("split checkpoint changed; original reconciliation evidence required")
    new = con.execute(
        f"SELECT ticker,ex_date,ratio,outcome,applied_at FROM {source} "
        "ANTI JOIN split_adjustments USING(ticker,ex_date) ORDER BY applied_at,ticker,ex_date"
    ).fetchall()
    with db.transaction(con):
        for ticker, ex, ratio, outcome, stamp in new:
            if stamp is None or stamp.date() != day or ex > day:
                raise ValueError(f"out-of-sequence split watermark for {ticker} on {day}")
            exposed_refetch = outcome == "noop_restated" and ticker in actions.exposed_tickers(con)
            if exposed_refetch:
                rewrites = con.execute(
                    "SELECT payload FROM captured.main.audit_log WHERE actor=? AND action=? "
                    "AND json_extract_string(payload,'$.ticker')=? ORDER BY ts",
                    [actions.REWRITE_ACTOR, actions.REWRITE_ACTION, ticker],
                ).fetchall()
                actions._rescale_pending_orders(con, ticker, ex, ratio, actions._rewritten_signal_dates(
                    [json.loads(payload) for (payload,) in rewrites], ratio))
            if outcome == "applied":
                # Automatic reconciles rescale every eligible pending order. A
                # manual/partial repair is a different transition; don't replay it.
                proof = con.execute(
                    "SELECT 1 FROM captured.main.audit_log WHERE actor='actions.reconcile' "
                    "AND action='split_restated' AND ts::DATE=? "
                    "AND json_extract_string(payload,'$.ticker')=? "
                    "AND json_extract_string(payload,'$.ex_date')=? "
                    "AND json_extract(payload,'$.ratio')::DOUBLE=?",
                    [day, ticker, ex.isoformat(), ratio],
                ).fetchone()
                if not proof:
                    raise ValueError(f"{ticker}: missing automatic split reconciliation")
                actions._rescale_pending_orders(con, ticker, ex, ratio)
            elif outcome not in {"noop_restated", "noop_pre_history"} and not outcome.startswith("skipped_"):
                raise ValueError(f"{ticker}: unsupported split transition {outcome}")
            con.execute(f"INSERT INTO split_adjustments SELECT * FROM {source} "
                        "WHERE ticker=? AND ex_date=?", [ticker, ex])
            if outcome == "applied" or exposed_refetch:
                actions._rebuild_sim_state(con)


def checkpoint(con, day: date) -> date:
    if not nyse.is_session(day):
        raise ValueError(f"{day} is not an exchange session")
    market_date.validate_league_continuity(con, day)
    last = con.execute(
        "SELECT max(e.date) FROM sim_equity e JOIN portfolios p ON p.id=e.portfolio_id "
        "WHERE p.active AND p.id NOT IN (SELECT unnest(?::VARCHAR[]))",
        [list(market_date.P15_BOOK_IDS)],
    ).fetchone()[0]
    if last is None or (last != day and nyse.next_session(last) != day):
        raise ValueError(f"no preceding league checkpoint for {day}")
    latest_screen = con.execute("SELECT max(run_date) FROM screen_results").fetchone()[0]
    if latest_screen not in (last, day):
        raise ValueError(f"screen checkpoint {latest_screen} disagrees with league {last}")
    for table, column in (("sim_orders", "signal_date"), ("sim_fills", "fill_date"),
                          ("sim_execution_attempts", "attempt_date"), ("sim_dividends", "ex_date"),
                          ("sim_book_breaks", "break_date"), ("sim_settlements", "effective")):
        if con.execute(f"SELECT 1 FROM {table} WHERE {column}>? LIMIT 1", [day]).fetchone():
            raise ValueError(f"future {table} state; restore the prior checkpoint")
    if con.execute("SELECT 1 FROM portfolio_accounts_v WHERE pa_engine='account' LIMIT 1").fetchone():
        raise ValueError("account books require independent execution-source captures")
    return last


def run(con, data_dir: Path, day: date, capture: Path) -> int:
    last = checkpoint(con, day)
    policies = con.execute("SELECT DISTINCT coalesce(universe_policy,'all') FROM screen_results "
                           "WHERE run_date=(SELECT max(run_date) FROM screen_results)").fetchall()
    if len(policies) != 1:
        raise ValueError("missing or ambiguous screen policy at the restored checkpoint")
    bind_market(con, capture, day)
    monitors = (forward_review, xs_forward_review)
    priors = []
    for monitor in monitors:
        path = data_dir / "reports" / "forward" / f"{monitor.CANDIDATE_ID}.json"
        prior = json.loads(path.read_text())
        through = date.fromisoformat(prior["observation"]["as_of"])
        if prior["status"] == "INVALID" or (
            through != last and not (day == last and nyse.next_session(through) == day)
        ):
            raise ValueError(f"{monitor.CANDIDATE_ID}: report checkpoint disagrees with {last}")
        if monitor._runtime_contract_sha256() != monitor.EXPECTED_RUNTIME_CONTRACT_SHA256:
            raise ValueError(f"{monitor.CANDIDATE_ID}: forward runtime pin mismatch; no replay")
        if not all(p in monitor.RUNTIME_CONTRACT_FILES for p in MONITOR_READERS[monitor.__name__]):
            raise ValueError(f"{monitor.CANDIDATE_ID}: replay reader not in approved runtime closure")
        priors.append(prior)

    advance_share_basis(con, day)
    if screen._run(con, data_dir, day.isoformat(), rerun=False,
                   skip_if_done=True, universe_policy=policies[0][0]):
        return 1
    if league.step(con, day, data_dir, rerun=False, skip_if_done=True):
        return 1
    # Evaluate both against the very same captured market and ledger boundary.
    # No invalid report replaces a good checkpoint on a failed offline attempt.
    results = [monitor.evaluate(con, prior_result=prior)
               for monitor, prior in zip(monitors, priors, strict=True)]
    for monitor, result in zip(monitors, results, strict=True):
        if result["observation"]["as_of"] != day.isoformat():
            raise ValueError(f"{monitor.CANDIDATE_ID} did not reach {day}")
    for monitor, result in zip(monitors, results, strict=True):
        monitor.write_report(result, data_dir)
    return 0
