#!/usr/bin/env python
"""M2 paper league — one idempotent day-step over the mock portfolios.

For a given date d the step runs in this fixed order:
  a0. Credit cash dividends going ex on d (portfolio.credit_dividends). Runs
      FIRST so entitlement is the position held at the close of d−1.
  a1. Close out delisted holdings at their last real traded close
      (settle.close_out_delisted), so no order is attempted on a dead name.
  a. Fill pending orders at d's OPEN (fills.py; t+1-open, slippage, guards).
  b. Mark every portfolio to market at d's CLOSE → append sim_equity. P15
     books are marked by their own window (sim/p15_books.run_window) after
     d's P15 fills, so the league never writes a provisional P15 mark.
  c. Generate new orders from d's close signals, per each strategy's cadence.
  d. Render data/reports/league.md and league.csv.

Idempotency: if sim_equity already has rows for d the step ABORTS. `--rerun`
deletes d's sim rows first and rebuilds cash/positions from the surviving fills
(portfolio.rebuild_state), so a re-run is exact. `--init` creates the 16
registered portfolios if absent. Reads prices/screen_results read-only; writes
only sim_* / portfolios.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date
from pathlib import Path

import numpy as np

from engine.accounts import settle as account_settle
from engine.accounts import sources as account_sources
from engine.lib import db, resources, store_limits
from engine.lib.data_quality import quarantine_reason
from engine.lib.log import get_logger
from engine.lib.session_inputs import use_session_directory
from engine.lib.settings import DATA_DIR as DEFAULT_DATA_DIR
from engine.lib.settings import REPO_ROOT  # noqa: F401
from engine.lib.util import table_exists

from . import book_breaks, calendar, costs, fills, ledger, p15_books, portfolio, settle
from .execution import DEFAULT_PROFILE_ID
from .schema import INITIAL_CASH, init_sim_schema, next_order_id, portfolio_account
from .strategies import PortfolioView, get_strategy
from .strategies.base import total_return_between
from .strategies.configs import CONFIGS

log = get_logger("league")


# --------------------------------------------------------------------------- #
# setup
# --------------------------------------------------------------------------- #
def resolve_date(con, requested: str | None) -> date:
    if requested:
        return date.fromisoformat(requested)
    row = con.execute("SELECT MAX(date) FROM prices").fetchone()[0]
    if row is None:
        raise SystemExit("[league] prices table is empty")
    return row


def init_portfolios(con, as_of: date) -> int:
    """Create any registered portfolio that doesn't exist yet. Returns #created."""
    created = 0
    for cfg in CONFIGS:
        exists = con.execute(
            "SELECT 1 FROM portfolios WHERE id = ?", [cfg["id"]]
        ).fetchone()
        if exists:
            continue
        con.execute(
            "INSERT INTO portfolios (id, name, strategy, config, created, active, "
            "cash, initial_cash, execution_profile)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [cfg["id"], cfg["name"], cfg["strategy"], json.dumps(cfg), as_of,
             bool(cfg.get("active", True)), INITIAL_CASH, INITIAL_CASH,
             DEFAULT_PROFILE_ID],
        )
        created += 1
    return created


def run_account_phases(con, d: date, *, verbose: bool = True) -> dict:
    """Run the required, consolidated account processor with production sources."""
    with account_sources.production_sources(con) as short_con:
        result = account_settle.settle_session(
            con, d, short_con=short_con, manage_transactions=True,
        )
    if result.get("carried") and verbose:
        log.warning(
            f"[league] WARN {sum(len(value) for value in result['carried'].values())} "
            "account position(s) used carried closes"
        )
    return result


# --------------------------------------------------------------------------- #
# day-step phases
# --------------------------------------------------------------------------- #
def close_out_delisted(con, d: date) -> int:
    """Phase a1. Close out the delisted holdings of active league books.

    P15 books are closed out by their own window and account books inside
    their fold, so each book's state keeps one writer. Returns #tickers.
    """
    ids = [
        pf_id for (pf_id,) in con.execute(
            "SELECT id FROM portfolios WHERE active ORDER BY id"
        ).fetchall()
        if pf_id not in p15_books.BOOK_IDS
        and portfolio_account(con, pf_id)["engine"] == "league"
    ]
    return len(settle.close_out_delisted(con, d, ids))


def fill_pending(con, d: date) -> dict:
    """Phase a. Attempt every pending order at the first settled open after its signal,
    booked on d. Sells first so freed cash funds same-day buys. Returns
    {'filled','rejected','pending'} counts."""
    # signal_date < d: an order signalled ON d (a discretionary ticket submitted
    # between tonight's collect and league stages carries signal_date = d) fills
    # at the NEXT session's open. Passing it to attempt_fill would trip the
    # look-ahead assert, roll back the whole day-step, and leave a permanent
    # hole in every book's record.
    pend = con.execute(
        "SELECT o.id, o.portfolio_id, o.ticker, o.side, o.qty, o.signal_date, "
        "COALESCE(p.execution_profile, ?) FROM sim_orders o "
        "JOIN portfolios p ON p.id = o.portfolio_id "
        "JOIN portfolio_accounts_v pa ON pa.portfolio_id = p.id "
        "WHERE o.status = 'pending' AND o.signal_date < ? AND pa.pa_engine = 'league' "
        "ORDER BY CASE o.side WHEN 'sell' THEN 0 ELSE 1 END, o.id",
        [DEFAULT_PROFILE_ID, d]
    ).fetchall()
    counts = {"filled": 0, "rejected": 0, "pending": 0}
    buy_candidates: dict[str, list[tuple]] = {}
    cost_profiles: dict[str, str] = {}
    traded_on: dict[int, date] = {}
    replay_cache = calendar.get_replay_cache(con)

    def fill_fees(pf_id: str, side: str, qty: float, px: float):
        cp = cost_profiles.get(pf_id)
        if cp is None:
            cp = book_breaks.effective_cost_profile(con, pf_id, d)
            cost_profiles[pf_id] = cp
        return costs.charge(
            cp,
            side=side,
            qty=qty,
            price=px,
            fill_kind="next_open",
            instrument={"kind": "stock", "multiplier": 1.0},
            session_date=d,
        )

    def reject(oid: int, reason: str) -> None:
        con.execute(
            "UPDATE sim_orders SET status = 'rejected', reject_reason = ? "
            "WHERE id = ?", [reason, oid])
        # Some portfolio-level guards run after an execution attempt was
        # recorded (cash dust / an unexpectedly empty position). Keep that
        # audit row consistent with the terminal order state when present.
        con.execute(
            "UPDATE sim_execution_attempts SET outcome = 'rejected', "
            "reject_reason = ? WHERE order_id = ? AND attempt_date = ?",
            [reason, oid, d],
        )
        counts["rejected"] += 1

    def record(oid: int, pf_id: str, tk: str, side: str, qty: float, sig: date,
               profile_id: str, res) -> None:
        if side == "sell":
            held = portfolio.get_positions(con, pf_id).get(tk, {}).get("qty", 0.0)
            actual = min(float(qty), float(held))
            if actual <= 0:
                reject(oid, "no_position_to_sell")
                return
            if abs(actual - qty) > 1e-12:
                res = fills.attempt_fill(
                    con, tk, side, actual, sig, traded_on[oid], profile_id)
            qty = actual
        fees = fill_fees(pf_id, side, qty, res.fill_px)
        applied = ledger.apply_fill(
            con,
            {
                "order_id": oid,
                "portfolio_id": pf_id,
                "ticker": tk,
                "side": side,
                "qty": qty,
                "fill_px": res.fill_px,
                "fill_date": d,
            },
            None if fees.profile_id == book_breaks.BASELINE_COST_PROFILE else fees,
        )
        if applied <= 0:
            reject(oid, "insufficient_cash" if side == "buy"
                   else "no_position_to_sell")
            return
        con.execute(
            "INSERT INTO sim_fills (order_id, portfolio_id, ticker, side, qty,"
            " fill_date, open_px, fill_px, slippage_bps, cost_bps)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [oid, pf_id, tk, side, applied, d, res.open_px, res.fill_px,
             res.slippage_bps, res.cost_bps],
        )
        con.execute(
            "INSERT INTO sim_fill_costs (order_id, execution_profile, "
            "participation, market_bps, impact_bps, fee_bps, total_bps) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [oid, res.execution_profile, res.participation, res.slippage_bps,
             res.impact_bps, res.fee_bps, res.cost_bps],
        )
        con.execute("UPDATE sim_orders SET status = 'filled' WHERE id = ?", [oid])
        counts["filled"] += 1

    for oid, pf_id, tk, side, qty, sig, profile_id in pend:
        from .money_inputs import order_refusal

        malformed = order_refusal(side, qty, sides=("buy", "sell"))
        if malformed:
            con.execute(
                "INSERT OR REPLACE INTO sim_execution_attempts "
                "(order_id,attempt_date,execution_profile,outcome,reject_reason) "
                "VALUES (?,?,?,'rejected',?)", [oid, d, profile_id, malformed],
            )
            reject(oid, malformed)
            continue
        if side == "buy":
            quarantine = (
                replay_cache.quarantine.get(tk) if replay_cache is not None
                else quarantine_reason(con, tk)
            )
        else:
            quarantine = None
        if quarantine:
            reason = f"data_quarantine: {quarantine}"
            con.execute(
                "INSERT OR REPLACE INTO sim_execution_attempts "
                "(order_id, attempt_date, execution_profile, outcome, reject_reason) "
                "VALUES (?, ?, ?, 'rejected', ?)",
                [oid, d, profile_id, reason],
            )
            reject(oid, reason)
            continue
        if side == "sell":
            held = portfolio.get_positions(con, pf_id).get(tk, {}).get("qty", 0.0)
            qty = min(float(qty), float(held))
            if qty <= 0:
                con.execute(
                    "INSERT OR REPLACE INTO sim_execution_attempts "
                    "(order_id, attempt_date, execution_profile, outcome, reject_reason) "
                    "VALUES (?, ?, ?, 'rejected', 'no_position_to_sell')",
                    [oid, d, profile_id],
                )
                reject(oid, "no_position_to_sell")
                continue
        traded_on[oid] = fills.first_open_session(con, tk, sig, d)
        res = fills.attempt_fill(con, tk, side, qty, sig, traded_on[oid], profile_id)
        raw_notional = (None if res.open_px is None
                        else float(qty) * float(res.open_px))
        participation = res.participation
        if (participation is None and raw_notional is not None
                and res.median_dollar_vol is not None
                and res.median_dollar_vol > 0):
            participation = raw_notional / res.median_dollar_vol
        con.execute(
            "INSERT OR REPLACE INTO sim_execution_attempts "
            "(order_id, attempt_date, execution_profile, raw_notional, "
            "median_dollar_vol, participation, outcome, reject_reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [oid, d, profile_id, raw_notional, res.median_dollar_vol,
             participation, res.status, res.reject_reason],
        )
        if res.status == "filled":
            if side == "sell":
                record(oid, pf_id, tk, side, qty, sig, profile_id, res)
            else:
                buy_candidates.setdefault(pf_id, []).append(
                    (oid, tk, qty, sig, profile_id, res))
        elif res.status == "rejected":
            reject(oid, res.reject_reason)
        else:
            counts["pending"] += 1

    # All executable buys for a portfolio are simultaneous intents.  When the
    # next-open gap and adverse costs make their total exceed available cash,
    # scale every leg by the same factor.  Filling by order ID used to exhaust
    # cash alphabetically and reject later tickers, unintentionally changing an
    # equal-weight strategy into a ticker-order bet.
    def basket_cost(pf_id, candidates, fraction):
        return math.fsum(
            float(qty) * fraction * float(res.fill_px)
            + fill_fees(pf_id, "buy", float(qty) * fraction, float(res.fill_px)).total_usd
            for _oid, _tk, qty, _sig, _profile, res in candidates
        )

    for pf_id, candidates in buy_candidates.items():
        cash = portfolio.get_cash(con, pf_id)
        if cash < portfolio.MIN_FILL_USD:
            for oid, *_ in candidates:
                reject(oid, "insufficient_cash")
            continue
        wanted = basket_cost(pf_id, candidates, 1.0)
        scale = min(1.0, (cash / wanted) * (1.0 - 1e-12)) if wanted > cash else 1.0
        for _attempt in range(3):
            scaled_total = basket_cost(pf_id, candidates, scale)
            if scaled_total <= cash or scaled_total <= 0:
                break
            scale *= (cash / scaled_total) * (1.0 - 1e-12)
        else:
            # Rounded minimum fees need not shrink proportionally. If the
            # estimate is still too large, use one affordable scale for all legs.
            if basket_cost(pf_id, candidates, scale) > cash:
                low, high = 0.0, scale
                for _ in range(sys.float_info.mant_dig):
                    mid = (low + high) / 2
                    if mid == low or mid == high:
                        break
                    if basket_cost(pf_id, candidates, mid) <= cash:
                        low = mid
                    else:
                        high = mid
                scale = low * (1.0 - 1e-12)
        for oid, tk, qty, sig, profile_id, res in candidates:
            scaled_qty = float(qty) * scale
            if scaled_qty <= 0:
                reject(oid, "insufficient_cash")
                continue
            if scale < 1.0:
                # Participation impact is quantity-dependent. Reprice the
                # cash-scaled intent at its actual quantity; baseline_v1 is
                # quantity-invariant, so this preserves compatibility exactly.
                res = fills.attempt_fill(
                    con, tk, "buy", scaled_qty, sig, traded_on[oid], profile_id)
                raw_notional = (None if res.open_px is None else
                                scaled_qty * float(res.open_px))
                con.execute(
                    "UPDATE sim_execution_attempts SET raw_notional = ?, "
                    "median_dollar_vol = ?, participation = ?, outcome = ?, "
                    "reject_reason = ? WHERE order_id = ? AND attempt_date = ?",
                    [raw_notional, res.median_dollar_vol,
                     res.participation, res.status, res.reject_reason, oid, d],
                )
                if res.status == "rejected":
                    reject(oid, res.reject_reason)
                    continue
                if res.status == "pending":
                    counts["pending"] += 1
                    continue
            if scaled_qty * float(res.fill_px) < portfolio.MIN_FILL_USD:
                reject(oid, "insufficient_cash")
            else:
                record(oid, pf_id, tk, "buy", scaled_qty, sig, profile_id, res)
    return counts


def mtm_all(
    con, d: date, verbose: bool = True, *, include_accounts: bool = True,
) -> dict:
    """Phase b. Mark every active portfolio to market → append sim_equity.

    P15 books are skipped. Their fills for `d` are applied only by
    `p15_books.run_window`, which runs after this step and writes their
    equity for `d`. A league mark here valued the pre-fill book and was then
    restated (p15_rule_control 2026-10-13: 9474.13 published, 9458.45 after
    the window), so the window is the only writer of a P15 mark.

    Returns {"carried": {pf_id: [ticker, ...]}} — the positions valued at a
    CARRIED close because the name printed no bar on `d`.

    WHY THIS RETURN VALUE EXISTS. `portfolio.mark_to_market` has always computed
    this flag honestly and returned it, and nothing ever read it. On 2026-08-20
    the new price verifier found `EA` and `TALK` — both `active = FALSE` in
    `universe`, both still HELD — being marked forever at their last print (EA's
    was 2026-08-10, ten days stale) by `high_52wk` and `low_vol`. The equity of
    those books therefore contains a number that will never move again, and
    NOTHING said so: not the log, not `league.md`, not `_meta.json`.

    That is the same defect this codebase keeps producing — the honest
    computation happens and then the result goes nowhere — so the flag is now
    surfaced at the only place that can act on it. A carried mark is not an
    error and must not fail the run: a halted name resumes, and a delisted one
    is closed out by phase a1 at its last real traded close (owner decision
    2026-10-15) once the evidence holds.
    """
    carried: dict[str, list[str]] = {}
    for (pf_id,) in con.execute(
        "SELECT id FROM portfolios WHERE active ORDER BY id"
    ).fetchall():
        if pf_id in p15_books.BOOK_IDS:
            continue
        if not include_accounts and portfolio_account(con, pf_id)["engine"] == "account":
            continue
        res = portfolio.mark_to_market(con, pf_id, d)
        if res.get("carried"):
            carried[pf_id] = sorted(res["carried"])
    if carried and verbose:
        n = sum(len(v) for v in carried.values())
        log.warning(f"[league] WARN {n} position(s) in {len(carried)} book(s) marked "
              f"at a CARRIED close on {d} — the name printed no bar:")
        for pf_id, tks in sorted(carried.items()):
            log.info(f"[league]   {pf_id}: {', '.join(tks)}")
    return {"carried": carried}


def generate_all(con, d: date) -> int:
    """Phase c. Generate new orders per cadence. Returns #orders created.

    Dedup guard: a new order is skipped if a PENDING sim_orders row already
    exists for the same (portfolio_id, ticker, side). Pending orders don't mutate
    sim_positions and can linger up to PENDING_MAX_DAYS on missing bars, and
    mr_overlay re-emits the same exit daily — so without this guard two pendings
    for the same leg could both fill and double-buy (negative cash) or
    double-sell (negative position). Skips are counted and logged.
    """
    n_new = 0
    n_skipped = 0
    for pf_id, strat_name, cfg_json, cash in con.execute(
        "SELECT id, strategy, config, cash FROM portfolios WHERE active ORDER BY id"
    ).fetchall():
        if portfolio_account(con, pf_id)["engine"] != "league":
            continue
        cfg = json.loads(cfg_json)
        cadence = cfg.get("cadence", "daily")
        if not _cadence_fires(con, cadence, d, pf_id):
            continue
        strat = get_strategy(strat_name)
        equity = con.execute(
            "SELECT equity FROM sim_equity WHERE portfolio_id = ? AND date = ?",
            [pf_id, d],
        ).fetchone()
        equity = equity[0] if equity else cash
        pv = PortfolioView(
            id=pf_id,
            params=cfg.get("params", {}),
            cash=cash,
            positions={t: p["qty"]
                       for t, p in portfolio.get_positions(con, pf_id).items()},
            equity=equity,
        )
        orders = strat.generate_orders(con, pv, d)
        for o in orders:
            dup = con.execute(
                "SELECT 1 FROM sim_orders WHERE portfolio_id = ? AND ticker = ? "
                "AND side = ? AND status = 'pending' LIMIT 1",
                [o.portfolio_id, o.ticker, o.side],
            ).fetchone()
            if dup:
                n_skipped += 1
                log.info(f"[league] dedup: skip {o.portfolio_id} {o.ticker} {o.side} "
                      f"— a pending order for this leg already exists")
                continue
            if o.side == "buy":
                rc = calendar.get_replay_cache(con)
                quarantine = (
                    rc.quarantine.get(o.ticker) if rc is not None
                    else quarantine_reason(con, o.ticker)
                )
            else:
                quarantine = None
            oid = next_order_id(con)
            con.execute(
                "INSERT INTO sim_orders (id, portfolio_id, ticker, side, qty,"
                " signal_date, status, reject_reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [oid, o.portfolio_id, o.ticker, o.side, o.qty, o.signal_date,
                 "rejected" if quarantine else "pending",
                 f"data_quarantine: {quarantine}" if quarantine else None],
            )
            n_new += 1
    if n_skipped:
        log.info(f"[league] dedup: skipped {n_skipped} duplicate pending order(s)")
    return n_new


def _cadence_fires(con, cadence: str, d: date, pf_id: str) -> bool:
    if cadence == "daily":
        return True
    if cadence == "weekly":
        return calendar.is_week_signal(con, d)
    if cadence == "monthly":
        return calendar.is_month_signal(con, d)
    if cadence == "once":
        n = con.execute(
            "SELECT COUNT(*) FROM sim_orders WHERE portfolio_id = ?", [pf_id]
        ).fetchone()[0]
        return n == 0
    return False


# --------------------------------------------------------------------------- #
# reporting
# --------------------------------------------------------------------------- #
def regime_label(con, d: date) -> str:
    cache = calendar.get_replay_cache(con)
    if cache is not None and cache.has_price_bars:
        c = cache.recent_closes("SPY", d, 200)
        if len(c) < 200:
            return "unknown"
        return "risk-on" if c[-1] > c.mean() else "risk-off"
    spy = con.execute(
        "SELECT close FROM prices WHERE ticker = 'SPY' AND date <= ? "
        "ORDER BY date DESC LIMIT 200", [d]
    ).fetchall()
    if len(spy) < 200:
        return "unknown"
    c = np.array([r[0] for r in spy], dtype=float)
    return "risk-on" if c[0] > c.mean() else "risk-off"


def _max_drawdown(equity: list[float]) -> float:
    peak = -1e18
    mdd = 0.0
    for e in equity:
        peak = max(peak, e)
        if peak > 0:
            mdd = min(mdd, e / peak - 1)
    return mdd


def _fmt_pct(v) -> str:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return "·"
    n = v * 100
    sign = "+" if n >= 0 else "−"
    return f"{sign}{abs(n):.2f}%"


def _spy_return(con, inception: date, d: date):
    """SPY TOTAL return since a book's inception — price plus the dividends that
    went ex in the window. The books now receive their own dividends as cash
    (day-step phase a0), so a price-only benchmark would flatter every book by
    SPY's ~1.2%/yr yield. The league column stays labelled "vs SPY"."""
    return total_return_between(con, "SPY", inception, d)


def write_reports(con, d: date, data_dir: Path) -> Path:
    all_public_ids = {
        row[0] for row in con.execute(
            "SELECT portfolio_id FROM portfolio_accounts_v "
            "WHERE pa_visibility='public'"
        ).fetchall()
    }
    rows = []
    for pf_id, name, created, initial_cash in con.execute(
        "SELECT id, name, created, COALESCE(initial_cash, ?) FROM portfolios "
        "WHERE active ORDER BY id",
        [INITIAL_CASH],
    ).fetchall():
        if pf_id not in all_public_ids:
            continue
        eq = con.execute(
            "SELECT date, equity FROM sim_equity WHERE portfolio_id = ? ORDER BY date",
            [pf_id],
        ).fetchall()
        if not eq:
            continue
        series = [e for _, e in eq]
        equity = series[-1]
        total_ret = equity / float(initial_cash) - 1
        spy_ret = _spy_return(con, created, d)
        vs_spy = None if spy_ret is None else total_ret - spy_ret
        mdd = _max_drawdown(series)
        last5 = series[-1] / series[-6] - 1 if len(series) >= 6 else None
        n_open = con.execute(
            "SELECT COUNT(*) FROM sim_positions WHERE portfolio_id = ? AND qty > 0",
            [pf_id]).fetchone()[0]
        n_fills = con.execute(
            "SELECT COUNT(*) FROM sim_fills WHERE portfolio_id = ?",
            [pf_id]).fetchone()[0]
        break_date = book_breaks.latest_break(con, pf_id)
        rows.append({
            "id": pf_id, "name": name, "inception": created, "equity": equity,
            "marked": eq[-1][0],
            "initial_cash": float(initial_cash), "total_ret": total_ret,
            "vs_spy": vs_spy, "mdd": mdd,
            "n_open": n_open, "n_fills": n_fills, "last5": last5,
            "break_date": break_date,
            "since_break": book_breaks.return_since_break(
                con, pf_id, equity, d
            ),
            "fees_paid": book_breaks.fees_paid(
                con, pf_id, since=break_date, through=d
            ) if break_date is not None else 0.0,
        })
    rows.sort(key=lambda r: r["total_ret"], reverse=True)

    lines = [
        f"# Paper League — {d.isoformat()}",
        "",
        "| # | Portfolio | Inception | Equity | Total ret | vs SPY | Max DD | "
        "Open | Fills | Last 5d |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for i, r in enumerate(rows, 1):
        earlier = " ‡" if r["marked"] < d else ""
        lines.append(
            f"| {i} | {r['name']} | {r['inception']} | "
            f"${r['equity']:,.0f}{earlier} | {_fmt_pct(r['total_ret'])} | "
            f"{_fmt_pct(r['vs_spy'])} | {_fmt_pct(r['mdd'])} | "
            f"{r['n_open']} | {r['n_fills']} | {_fmt_pct(r['last5'])} |"
        )
    lines += [
        "",
        f"_Regime: **{regime_label(con, d)}** · each return uses its book's "
        f"persisted starting capital · as of {d.isoformat()}._",
        "",
    ]
    # A P15 book's mark for d is written by its own window after d's P15 fills,
    # which runs after this report. Its row is its last completed mark, said so.
    for marked in sorted({r["marked"] for r in rows if r["marked"] < d}):
        names = ", ".join(r["name"] for r in rows if r["marked"] == marked)
        lines += [
            f"_‡ marked through {marked.isoformat()}: {names}. A P15 book is marked "
            "by its own window after that session's P15 fills, never "
            "provisionally by the league._",
            "",
        ]
    broken_rows = [
        row for row in rows
        if row["break_date"] is not None and row["break_date"] <= d
    ]
    break_dates = sorted({row["break_date"] for row in broken_rows})
    if break_dates:
        dates = ", ".join(value.isoformat() for value in break_dates)
        lines += [
            "## Commission break",
            "",
            "| Portfolio | Since break | Fees paid |",
            "|---|---:|---:|",
            *[
                f"| {row['name']} | {_fmt_pct(row['since_break'])} | "
                f"${row['fees_paid']:,.2f} |"
                for row in broken_rows
            ],
            "",
            f"_† commissions from the recorded cost-profile break ({dates}); "
            "evaluation clocks restart at each break._",
            "",
        ]

    # --- stale marks, on the dashboard rather than only in a log line -------
    # A held name that stopped printing is carried at its last close forever, so
    # the book's equity above contains a number that will never move again. That
    # belongs where the equity is READ, not only in a WARN nobody tails: the
    # 2026-08-20 verifier found EA (last print 2026-08-10) and TALK held by
    # `high_52wk` and `low_vol` with nothing anywhere saying so.
    # Keyed on the last bar that actually TRADED, not the last bar that exists.
    # yfinance keeps emitting a dead quote as a bar after a name stops trading:
    # EA's last real session was 2026-08-04 (volume 48,713,698 — a ~10x spike,
    # the acquisition-close signature) at $209.699997, followed by FOUR bars at
    # that identical price with volume 0, and then nothing. A detector keyed on
    # MAX(date) reported EA as 7 sessions stale when the truth was 11: the
    # phantom bars made a dead position look fresher than it was, and
    # `mark_to_market` saw a bar and did not flag a carried price at all.
    stale = con.execute(
        f"""
        SELECT p.portfolio_id, p.ticker, p.qty,
               MAX(pr.date) FILTER (WHERE {db.REAL_BAR_SQL}) AS last_traded
        FROM sim_positions p
        JOIN portfolios pf ON pf.id = p.portfolio_id
        JOIN prices pr ON pr.ticker = p.ticker
        WHERE pf.active AND p.qty > 0
        GROUP BY p.portfolio_id, p.ticker, p.qty
        HAVING MAX(pr.date) FILTER (WHERE {db.REAL_BAR_SQL}) < ?
        ORDER BY last_traded, p.portfolio_id, p.ticker
        """, [d]).fetchall()
    standings_ids = {row["id"] for row in rows}
    stale = [row for row in stale if row[0] in standings_ids]
    if stale:
        lines += [
            f"## ⚠ Stale marks — {len(stale)} position(s) carried at an old close",
            "",
            "These names have not TRADED since the date shown, so they are "
            "valued at a close that cannot change until they trade again. "
            "**Sessions stale counts from the last bar with real volume, not "
            "the last bar on file** — yfinance keeps emitting a dead quote as a "
            "zero-volume bar after a name stops trading, which makes a dead "
            "position look fresher than it is. A halt resolves itself. A name "
            "the exchange directory has dropped is closed out at its last real "
            f"traded close after {settle.DELISTED_AFTER_SESSIONS} sessions "
            "without a traded bar, or at sourced terms booked with `sim.settle`. "
            "**The equity above includes these marks.**",
            "",
            "| Book | Ticker | Qty | Last traded | Sessions stale | Frozen value | % of equity |",
            "|---|---|---|---|---|---|---|",
        ]
        eq_by_book = {r["id"]: r["equity"] for r in rows}
        for pf_id, tk, qty, last_bar in stale:
            # Sessions counted off SPY's calendar, not off `prices` for the dead
            # name itself — which by definition has none.
            n_sess = con.execute(
                "SELECT COUNT(DISTINCT date) FROM prices WHERE ticker = 'SPY' "
                "AND date > ? AND date <= ?", [last_bar, d]).fetchone()[0]
            px = con.execute(
                "SELECT close FROM prices WHERE ticker = ? AND date = ?",
                [tk, last_bar]).fetchone()
            val = qty * float(px[0]) if px else None
            eq = eq_by_book.get(pf_id)
            pct = (val / eq * 100) if (val is not None and eq) else None
            lines.append(
                f"| {pf_id} | {tk} | {qty:,.4f} | {last_bar} | {n_sess} | "
                f"{'·' if val is None else f'${val:,.2f}'} | "
                f"{'·' if pct is None else f'{pct:.2f}%'} |")
        lines.append("")

    reports_dir = data_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    md_path = reports_dir / "league.md"
    resources.write_text_atomic(md_path, "\n".join(lines))

    # full sim_equity export
    if all_public_ids:
        placeholders = ",".join("?" for _ in all_public_ids)
        csv_df = con.execute(
            "SELECT portfolio_id,date,equity FROM sim_equity "
            f"WHERE portfolio_id IN ({placeholders}) ORDER BY portfolio_id,date",
            sorted(all_public_ids),
        ).fetch_df()
    else:
        csv_df = con.execute(
            "SELECT portfolio_id,date,equity FROM sim_equity WHERE FALSE"
        ).fetch_df()
    resources.write_text_atomic(
        reports_dir / "league.csv", csv_df.to_csv(index=False)
    )
    from tools.stage_timings import record_flow
    record_flow(input_rows=len(csv_df), output_rows=len(csv_df),
                output_bytes=md_path.stat().st_size + (reports_dir / "league.csv").stat().st_size)
    return md_path


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #
def rerun_cleanup(con, d: date) -> None:
    """Delete date d's sim rows, then rebuild cash/positions from surviving fills.

    - sim_equity[d], sim_fills[fill_date=d] and sim_dividends[ex_date=d] are
      deleted (the day's dividend credits are re-paid by the re-run's phase a0).
    - Orders created on d (signal_date=d) are deleted.
    - Orders that filled on d now have no surviving fill → reset to pending so
      the re-run re-attempts them.
    - Rejected orders are left as-is: a reject is a deterministic outcome of the
      same data, so re-attempting d would reproduce it identically (documented).
    - State is rebuilt by replaying every surviving fill (exact).
    """
    account_ids = {
        row[0] for row in con.execute(
            "SELECT portfolio_id FROM portfolio_accounts_v WHERE pa_engine='account'"
        ).fetchall()
    }
    legacy_ids = [
        row[0] for row in con.execute("SELECT id FROM portfolios ORDER BY id").fetchall()
        if row[0] not in account_ids
    ]
    if not legacy_ids:
        return
    portfolio_marks = ",".join("?" for _ in legacy_ids)
    con.execute(
        f"DELETE FROM sim_equity WHERE date=? AND portfolio_id IN ({portfolio_marks})",
        [d, *legacy_ids],
    )
    filled_ids = [
        row[0] for row in con.execute(
            f"SELECT order_id FROM sim_fills WHERE fill_date=? "
            f"AND portfolio_id IN ({portfolio_marks})",
            [d, *legacy_ids],
        ).fetchall()
    ]
    fill_marks = ",".join("?" for _ in filled_ids)
    if table_exists(con, "sim_order_details"):
        if filled_ids:
            con.execute(
                "UPDATE sim_order_details SET state='queued' "
                f"WHERE state='filled' AND order_id IN ({fill_marks})",
                filled_ids,
            )
    for table in ("sim_fill_costs", "sim_fill_fees", "sim_fill_details"):
        if table_exists(con, table) and filled_ids:
            con.execute(
                f"DELETE FROM {table} WHERE order_id IN ({fill_marks})", filled_ids,
            )
    if filled_ids:
        con.execute(
            f"DELETE FROM sim_execution_attempts WHERE attempt_date=? "
            f"AND order_id IN ({fill_marks})", [d, *filled_ids],
        )
        con.execute(
            f"DELETE FROM sim_fills WHERE order_id IN ({fill_marks})", filled_ids,
        )
    con.execute(
        f"DELETE FROM sim_dividends WHERE ex_date=? "
        f"AND portfolio_id IN ({portfolio_marks})", [d, *legacy_ids],
    )
    # Orders the day-step CREATED are regenerated by the re-run; orders a
    # discretionary ticket created are not (the ticket is the owner's record and
    # points at the order by id) — deleting them left disc_tickets.order_id
    # dangling and the ticket 'submitted' forever.
    protected_order_queries = []
    protected_tables = (
        ("disc_tickets", "order_id"),
        ("daily_opportunity_order_attribution", "order_id"),
        ("agent_paper_order_attribution", "order_id"),
        ("paper_account_intakes", "order_id"),
        ("p15_order_intents", "sim_order_id"),
        ("p16_order_intents", "sim_order_id"),
        ("sim_order_details", "order_id"),
    )
    for table, column in protected_tables:
        columns = (
            {row[1] for row in con.execute(f"PRAGMA table_info('{table}')").fetchall()}
            if table_exists(con, table)
            else set()
        )
        if column in columns:
            protected_order_queries.append(
                f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL"
            )
    if protected_order_queries:
        protected = " UNION ".join(protected_order_queries)
        con.execute(
            f"DELETE FROM sim_orders WHERE signal_date=? "
            f"AND portfolio_id IN ({portfolio_marks}) AND id NOT IN ({protected})",
            [d, *legacy_ids],
        )
    else:
        con.execute(
            f"DELETE FROM sim_orders WHERE signal_date=? "
            f"AND portfolio_id IN ({portfolio_marks})", [d, *legacy_ids],
        )
    con.execute(
        "UPDATE sim_orders SET status = 'pending', reject_reason = NULL "
        f"WHERE status='filled' AND portfolio_id IN ({portfolio_marks}) "
        "AND id NOT IN (SELECT order_id FROM sim_fills)",
        legacy_ids,
    )
    portfolio.rebuild_state(con, legacy_ids)


def _safe_account_phases(
    con, d: date, *, no_accounts: bool, verbose: bool, reason: str | None = None,
) -> dict:
    if no_accounts:
        return {
            "completed": [], "errors": {}, "carried": {}, "skipped": True,
            "skip_reason": reason or "--no-accounts",
        }
    try:
        return {
            **run_account_phases(con, d, verbose=verbose),
            "skipped": False,
        }
    except Exception as exc:
        log.warning(
            f"[league] WARN account_phase_global_error {type(exc).__name__}: {exc}"
        )
        return {
            "completed": [],
            "errors": {"__account_phase__": {
                "exception_type": type(exc).__name__,
                "message": str(exc)[:1000],
            }},
            "carried": {},
            "skipped": False,
        }


def _log_account_status(result: dict, *, verbose: bool) -> None:
    for book, hold in result.get("held", {}).items():
        log.warning(f"[league] WARN dividend unit hold: {book} {hold['ticker']} {hold['ex_date']}")
    if result["skipped"]:
        if verbose:
            log.info(
                f"[league] ACCOUNT_STATUS skipped ({result['skip_reason']}); "
                "legacy_day_committed=true"
            )
        return
    if result["errors"]:
        log.error(
            "[league] ACCOUNT_STATUS failed; legacy_day_committed=true; "
            f"failed_accounts={','.join(sorted(result['errors']))}"
        )
        return
    if verbose:
        status = "held" if result.get("held") else "ok"
        log.info(
            f"[league] ACCOUNT_STATUS {status}; legacy_day_committed=true; "
            f"completed_accounts={len(result['completed'])}"
        )


def step(con, d: date, data_dir: Path, rerun: bool, verbose: bool = True,
         skip_if_done: bool = False, no_accounts: bool = False,
         report_policy: str = "session") -> int:
    """Step accounting; offline callers may defer reports until the fold ends."""
    if report_policy not in {"session", "deferred"}:
        raise ValueError(f"unknown report policy: {report_policy!r}")
    existing = con.execute(
        "SELECT COUNT(*) FROM sim_equity WHERE date = ?", [d]
    ).fetchone()[0]
    if existing and not rerun:
        # A P15 window or an independent account settlement may have marked d
        # before this step. Neither is evidence that the league committed d.
        p15_marks = ",".join("?" for _ in p15_books.BOOK_IDS)
        existing = con.execute(
            f"SELECT COUNT(*) FROM sim_equity e WHERE e.date = ? "
            f"AND e.portfolio_id NOT IN ({p15_marks}) AND NOT EXISTS ("
            "SELECT 1 FROM portfolio_accounts_v pa WHERE pa.portfolio_id=e.portfolio_id "
            "AND pa.pa_engine='account')",
            [d, *p15_books.BOOK_IDS],
        ).fetchone()[0]
    if existing and rerun:
        later = con.execute(
            "SELECT COUNT(DISTINCT date) FROM sim_equity WHERE date > ?", [d]
        ).fetchone()[0]
        if later:
            # Re-running d after d+1.. have been stepped would replay d's fills
            # (regenerating d's orders) while d+1's fills of the ORIGINAL orders
            # survive — a double-count that rebuild_state cannot detect. A
            # historical re-run must roll back from the latest date down to d.
            log.error(f"[league] ABORT: --rerun {d} refused — {later} later session(s) "
                  f"already stepped. Re-run from the latest date backwards.")
            return 1
    if existing:
        if not rerun:
            if skip_if_done:
                # Benign no-op: the date is already stepped (e.g. a weekend/holiday
                # nightly where MAX(date) hasn't advanced, or a re-run). Account
                # phases are idempotent and retry here after a prior account-only
                # failure; legacy rows remain untouched.
                account_result = _safe_account_phases(
                    con, d, no_accounts=no_accounts, verbose=verbose,
                )
                if report_policy == "session":
                    write_reports(con, d, data_dir)
                _log_account_status(account_result, verbose=verbose)
                if verbose:
                    log.info(f"[league] {d} already stepped ({existing} equity rows); "
                          "--skip-if-done → restored reports and retried accounts")
                return 1 if account_result["errors"] else 0
            if verbose:
                log.error(f"[league] ABORT: sim_equity already has {existing} rows for "
                      f"{d} — the step is idempotent. Pass --rerun to redo this date.")
            return 1
    # Legacy books retain one all-or-nothing transaction. Account-engine phases
    # run only after this commits, one transaction per account, so one private
    # account can fail without erasing the public league day.
    with db.transaction(con):
        if existing:  # reached only on --rerun (non-rerun already returned above)
            rerun_cleanup(con, d)
            if verbose:
                log.info(f"[league] --rerun: cleared {d} sim rows, rebuilt state")
        dv = portfolio.credit_dividends(con, d)
        closed = close_out_delisted(con, d)
        fc = fill_pending(con, d)
        # verbose is threaded through so a walk-forward replay (thousands of
        # sessions, verbose=False) does not print a carried-mark line per day,
        # while the nightly — the one run a human reads — always does.
        mm = mtm_all(con, d, verbose=verbose, include_accounts=False)
        nn = generate_all(con, d)

    account_result = _safe_account_phases(
        con, d, no_accounts=no_accounts or rerun, verbose=verbose,
        reason="legacy rerun" if rerun else None,
    )
    md_path = (write_reports(con, d, data_dir)
               if report_policy == "session" else "reports deferred")
    _log_account_status(account_result, verbose=verbose)
    if verbose:
        div_note = (f" divs={dv['credited']}/${dv['amount']:,.2f}"
                    if dv["credited"] else "")
        n_carried = sum(len(v) for v in mm["carried"].values())
        carry_note = f" carried_marks={n_carried}" if n_carried else ""
        close_note = f" delisted_closed_out={closed}" if closed else ""
        log.info(f"[league] {d}: fills={fc['filled']} rejected={fc['rejected']} "
              f"still_pending={fc['pending']} new_orders={nn}{div_note}"
              f"{carry_note}{close_note} → {md_path}")
    return 1 if account_result["errors"] else 0


def run(db_path: str, data_dir: Path, requested_date: str | None,
        do_init: bool, rerun: bool, skip_if_done: bool = False,
        no_accounts: bool = False) -> int:
    con = db.connect(db_path)
    try:
        db.init_schema(con)
        db.init_actions_schema(con)   # dividends are read by phase a0 / total_return
        init_sim_schema(con)
        d = resolve_date(con, requested_date)
        if requested_date is not None and (do_init or con.execute(
            "SELECT 1 FROM portfolio_accounts_v a JOIN portfolios p ON p.id=a.portfolio_id "
            "WHERE p.active AND a.pa_engine='league' "
            "AND p.strategy NOT IN ('discretionary','agent_only_policy') LIMIT 1"
        ).fetchone()):
            use_session_directory(con, d, nightly_retry=skip_if_done)

        if do_init:
            n = init_portfolios(con, d)
            log.info(f"[league] init: created {n} portfolios (as of {d})")

        have = con.execute("SELECT COUNT(*) FROM portfolios").fetchone()[0]
        if not have:
            log.info("[league] no portfolios — run with --init first")
            return 1

        return step(
            con, d, data_dir, rerun, skip_if_done=skip_if_done,
            no_accounts=no_accounts,
        )
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="M2 paper-league day-step.")
    ap.add_argument("--db", help="DuckDB path (default: configured store)")
    ap.add_argument("--data-dir", help="output dir (default: configured data directory)")
    ap.add_argument("--date", default=None, help="step date YYYY-MM-DD (default: latest bar)")
    ap.add_argument("--replay-inputs", type=Path, metavar="CAPTURE",
                    help="on an isolated restored checkpoint, replay the screen, books and both "
                         "forward reviews from an immutable session decision-time market capture")
    ap.add_argument(
        "--init", action="store_true", help="create configured portfolios if absent"
    )
    ap.add_argument("--rerun", action="store_true", help="redo an already-run date")
    ap.add_argument(
        "--no-accounts", action="store_true",
        help="commit only the legacy league day and skip every account-engine phase",
    )
    ap.add_argument("--skip-if-done", action="store_true",
                    help="exit 0 (not 1) if the date is already stepped — for the "
                         "unattended nightly, where a weekend/holiday run re-sees the "
                         "same MAX(date). Real errors still fail loudly.")
    args = ap.parse_args()
    if args.replay_inputs is not None:
        from . import session_replay

        if not args.date or args.init or args.rerun or args.no_accounts or args.skip_if_done:
            ap.error("--replay-inputs requires --date and owns the complete, restartable session")
        if not args.db or not args.data_dir:
            ap.error("--replay-inputs requires explicit working-copy --db and --data-dir")
        work = Path(args.db).resolve(strict=True)
        if (work.samefile(args.replay_inputs) or work == db.DEFAULT_DB.resolve()
                or store_limits.store_path_guarded(work)
                or Path(args.data_dir).resolve() in (DEFAULT_DATA_DIR.resolve(),
                                                     (REPO_ROOT / "data").resolve())):
            ap.error("offline replay refuses the operational store or report directory")
        with db.connect(work) as con:
            return session_replay.run(con, Path(args.data_dir), date.fromisoformat(args.date),
                                      args.replay_inputs)
    return run(
        args.db or str(db.DEFAULT_DB), Path(args.data_dir or DEFAULT_DATA_DIR),
        args.date, args.init, args.rerun,
        skip_if_done=args.skip_if_done, no_accounts=args.no_accounts,
    )


if __name__ == "__main__":
    raise SystemExit(main())
