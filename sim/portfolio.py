"""Position / cash accounting and mark-to-market.

sim_positions and portfolios.cash are current state; sim_equity is persisted by
book/date and restatable only through an explicit league rerun.
State can always be reconstructed from fills, fees, dividends, settlements and
cash events (`rebuild_state`) — that replay is how `--rerun` restores exact
cash/positions after deleting a date's rows.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import duckdb

from engine.lib.util import table_exists

from .execution import FILL_MODEL_VERSION as FILL_MODEL_VERSION
from .ledger import MIN_FILL_USD as MIN_FILL_USD
from .ledger import apply_fill as ledger_apply_fill

# --------------------------------------------------------------------------- #
# fill model version — STAMPED INTO EVERY STORED RESULT
# --------------------------------------------------------------------------- #
# Bump this whenever apply_fill's arithmetic changes. Results produced under
# different versions are NOT comparable, and the only way that stays true rather
# than aspirational is for the version to travel with the numbers.
#   v1  (2026-07-18 → 2026-08-20)  buys clamped to floor(cash / px)
#   v2  (2026-08-20 → 2026-09-06) buys clamped to cash / px, MIN_FILL_USD floor
#   v3  (2026-09-06 → )            same, with simultaneous buys pro-rata scaled
#                                    before application (no order-ID/ticker bias)
#   v4  profile-aware market/fee costs, actual-quantity participation audit,
#       per-book capital, explicit quarantine; baseline_v1 remains v3-equivalent
#   v5  side-aware lots, dollar fees and phase-3 cash-event replay; legacy
#       baseline_v1 fill arithmetic remains v4-equivalent (version in execution.py)

# A buy whose affordable notional falls below this is dust, not a position:
# filling it writes a sim_fills row and an avg_cost for an amount that cannot
# move the book, and rejecting it is the honest outcome. v1 had no explicit
# floor — its effective floor was one whole share, which is $1 for a penny
# stock and $47,988 for a reverse-split-mangled leveraged ETF.
# --------------------------------------------------------------------------- #
# reads
# --------------------------------------------------------------------------- #
def get_positions(con: duckdb.DuckDBPyConnection, pf_id: str) -> dict[str, dict]:
    """{ticker: {'qty': float, 'avg_cost': float}} for open positions (qty != 0).

    Filter is `qty != 0` (not `qty > 0`) so any nonzero position — including an
    accidental short — always counts in mark-to-market and the strategy view,
    rather than silently vanishing (belt-and-braces for the apply_fill sell guard).
    """
    rows = con.execute(
        "SELECT ticker, qty, avg_cost FROM sim_positions "
        "WHERE portfolio_id = ? AND qty != 0",
        [pf_id],
    ).fetchall()
    return {t: {"qty": q, "avg_cost": c} for t, q, c in rows}


def get_cash(con: duckdb.DuckDBPyConnection, pf_id: str) -> float:
    return float(con.execute(
        "SELECT cash FROM portfolios WHERE id = ?", [pf_id]
    ).fetchone()[0])


def position_open_since(con: duckdb.DuckDBPyConnection, pf_id: str, ticker: str):
    """The fill_date the current open lot was opened on: the earliest buy after
    the most recent sell (or ever, if never sold). None if no buys. Used for the
    MR time stop.

    ORDER BY … LIMIT 1 instead of MIN/MAX on purpose: DuckDB 1.5.4 has an
    internal error ("Attempted to access index 0 within vector of size 0") when
    a MIN/MAX aggregate WITH a WHERE clause scans rows appended earlier in the
    SAME transaction — exactly what happens here, since the league day-step is
    one transaction and fill_pending appends to sim_fills before strategies run.
    Plain filtered scans and ORDER BY/LIMIT are unaffected. Don't "simplify"
    these back to MIN/MAX while the engine is on 1.5.x.
    """
    row = con.execute(
        "SELECT fill_date FROM sim_fills "
        "WHERE portfolio_id = ? AND ticker = ? AND side = 'sell' "
        "ORDER BY fill_date DESC LIMIT 1",
        [pf_id, ticker],
    ).fetchone()
    last_sell = row[0] if row else None
    if last_sell is None:
        row = con.execute(
            "SELECT fill_date FROM sim_fills "
            "WHERE portfolio_id = ? AND ticker = ? AND side = 'buy' "
            "ORDER BY fill_date ASC LIMIT 1",
            [pf_id, ticker],
        ).fetchone()
    else:
        row = con.execute(
            "SELECT fill_date FROM sim_fills "
            "WHERE portfolio_id = ? AND ticker = ? AND side = 'buy' AND fill_date > ? "
            "ORDER BY fill_date ASC LIMIT 1",
            [pf_id, ticker, last_sell],
        ).fetchone()
    return row[0] if row else None


def close_observation(con: duckdb.DuckDBPyConnection, ticker: str, d: date):
    """Latest trusted close with its actual session date."""
    from .bar_sources import latest_close_observation

    return latest_close_observation(con, ticker, d)


def close_observations(con: duckdb.DuckDBPyConnection, tickers,
                       d: date) -> dict[str, tuple[date, float] | None]:
    """The latest close that can mark each ticker, in one or two queries.

    `close_observation` plus same-night bars whose only fault is a provisional open
    (`markable_bar_sql`); a ticker without an admitted observation maps to None.
    """
    from engine.lib.data_quality import markable_bar_sql

    from . import calendar
    from .bar_sources import _columns

    names = sorted(set(tickers))
    out: dict[str, tuple[date, float] | None] = dict.fromkeys(names)
    if not names:
        return out
    cache = calendar.get_replay_cache(con)
    if cache is not None and cache.has_price_bars:
        for tk in names:
            out[tk] = cache.markable_close_observation(tk, d)
        return out
    columns = _columns(con, "prices")
    if not columns or not {"open", "high", "low", "close", "volume"} <= columns:
        return out
    # An admitted bar dated `d` is the latest one by definition, so only names
    # without one need the ordered search over earlier dates.
    rows = con.execute(
        "SELECT ticker,date,close FROM prices WHERE ticker IN (SELECT UNNEST(?::VARCHAR[])) "
        f"AND date=? AND {markable_bar_sql()}", [names, d],
    ).fetchall()
    rest = sorted(set(names) - {row[0] for row in rows})
    if rest:
        rows += con.execute(
            "SELECT ticker,date,close FROM (SELECT * FROM prices "
            "WHERE ticker IN (SELECT UNNEST(?::VARCHAR[])) AND date<=?) "
            f"WHERE {markable_bar_sql()} "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY date DESC)=1",
            [rest, d],
        ).fetchall()
    for ticker, day, close in rows:
        out[ticker] = None if close is None else (day, float(close))
    return out


def close_on(con: duckdb.DuckDBPyConnection, ticker: str, d: date):
    """(close, is_carried): the close on/last-known before d. Carried if the
    exact date's bar is missing (never fabricated — the last real close stands)."""
    observation = close_observation(con, ticker, d)
    if observation is None:
        return None, True
    observed_date, close = observation
    return close, observed_date != d


# --------------------------------------------------------------------------- #
# writes
# --------------------------------------------------------------------------- #
def apply_fill(con: duckdb.DuckDBPyConnection, fill: dict) -> float:
    """Delegate legacy buy/sell accounting to the common side-aware ledger."""
    return ledger_apply_fill(con, fill)


def mark_to_market(con: duckdb.DuckDBPyConnection, pf_id: str, d: date) -> dict:
    """Value a portfolio at d's close and persist its sim_equity row.

    equity = cash + Σ qty*close; a missing close carries the last known close
    (flagged in the returned dict). Idempotent per (portfolio, date) via the PK
    — callers guard against re-running a date at the league level.
    """
    cash = get_cash(con, pf_id)
    positions = get_positions(con, pf_id)
    observations = close_observations(con, positions, d)
    mkt = 0.0
    carried = []
    for tk, p in positions.items():
        # One batched read of (close, is_carried).
        observation = observations[tk]
        close, is_carried = ((None, True) if observation is None
                             else (observation[1], observation[0] != d))
        if close is None:
            carried.append(tk)  # no price at all — contributes 0, flagged
            continue
        if is_carried:
            carried.append(tk)
        mkt += p["qty"] * close
    from .money_inputs import finite_number

    equity = finite_number(cash + mkt, "marked equity")
    n_pos = len(positions)
    con.execute(
        "INSERT OR REPLACE INTO sim_equity "
        "(portfolio_id, date, equity, cash, n_positions) VALUES (?, ?, ?, ?, ?)",
        [pf_id, d, equity, cash, n_pos],
    )
    return {"equity": equity, "cash": cash, "n_positions": n_pos, "carried": carried}


# --------------------------------------------------------------------------- #
# corporate actions
# --------------------------------------------------------------------------- #
DIVIDEND_LOOKBACK_DAYS = 45  # how far back phase a0 looks for late-arriving rows
REPLAY_DIVIDEND_LOOKBACK_DAYS = 10  # a replay has every row from its first day


def dividend_quote_splits(con, start: date, through: date, *, known_at: datetime | None = None):
    """Later splits already effective and known to the source when it quoted a dividend."""
    from . import bar_sources

    columns = {col[0] for col in con.execute("SELECT * FROM corporate_actions LIMIT 0").description}
    if not {"source", "fetched_at"} <= columns:
        return []
    cutoff = " AND d.fetched_at<=?" if known_at is not None else ""
    rows = con.execute(
        "SELECT d.ticker,d.ex_date,s.ex_date,s.value,d.fetched_at FROM corporate_actions d "
        "JOIN corporate_actions s ON s.ticker=d.ticker AND s.kind='split' AND s.source=d.source "
        "AND s.ex_date>d.ex_date AND s.fetched_at<=d.fetched_at "
        "WHERE d.kind='dividend' AND d.source='yfinance' AND d.ex_date BETWEEN ? AND ? "
        f"AND s.value>0 AND isfinite(s.value){cutoff} ORDER BY s.ex_date",
        [start, through, *([known_at] if known_at is not None else [])],
    ).fetchall()
    return [(ticker, ex, split_ex, ratio) for ticker, ex, split_ex, ratio, quoted_at in rows
            if bar_sources.session_bounds(split_ex)[0] <= bar_sources._naive_utc(quoted_at)]


def coincident_splits(con, start: date, through: date, *, known_at: datetime | None = None):
    """A simultaneous split does not tell us whether the dividend is per old or new share."""
    from .bar_sources import _columns

    if _columns(con, "corporate_actions") == {"ticker", "ex_date", "kind", "value"}:
        # Preserve the legacy ledger's stored-DPS entitlement contract.
        return set()
    cutoff = " AND (fetched_at IS NULL OR fetched_at<=?)" if known_at is not None else ""
    return set(con.execute(
        "SELECT ticker,ex_date FROM corporate_actions WHERE kind='split' AND ex_date BETWEEN ? AND ? "
        f"AND value<>1 AND value>0 AND isfinite(value){cutoff}",
        [start, through, *([known_at] if known_at is not None else [])]).fetchall())


def _splits_in_dividend_quotes(con, since: date, through: date):
    """(ticker, dividend ex-date) -> later splits the source had already divided into that
    dividend: recorded by the same answer, for a name whose older lots are on the old scale
    (the ledger scales them at the split, or no run has settled the split yet)."""
    rows = dividend_quote_splits(con, since + timedelta(days=1), through)
    if not rows:
        return {}
    settled = {(t, ex): outcome for t, ex, outcome in con.execute(
        "SELECT ticker, ex_date, outcome FROM split_adjustments").fetchall()} \
        if table_exists(con, "split_adjustments") else {}
    out = {}
    for ticker, ex, split_ex, ratio in rows:
        outcome = settled.get((ticker, split_ex))
        restated = outcome in ("noop_restated", "superseded_by_refetch")
        if restated or outcome in (None, "applied", "skipped_no_bars", "skipped_sanity"):
            out.setdefault((ticker, ex), []).append((split_ex, float(ratio), restated))
    return out


def credit_dividends(con: duckdb.DuckDBPyConnection, d: date,
                     lookback_days: int | None = None, *,
                     portfolio_id: str | None = None) -> dict:
    """Phase a0 of the league day-step: pay every cash dividend with an ex-date in
    (d − lookback_days, d] that has not been credited yet.

    Why a window and not `ex_date = d`: the corporate-actions collector runs in
    the same nightly, and yfinance publishes a dividend the session AFTER its
    ex-date (actions_fetch_log: WBS ex 2026-08-10 appeared 08-11; JNJ ex 08-25
    appeared 08-26). An exact-date match therefore never saw a row in time, and
    from 2026-07-17 to 2026-09-01 not one dividend was credited to any book
    while `vs SPY` was computed against SPY's TOTAL return. The window catches a
    row up to 45 days late (INGR ex 2026-10-01 landed 28 days on, after the 10-day
    window of the time had closed); the (portfolio, ticker, ex_date) primary key on
    sim_dividends keeps every credit exactly-once.

    Entitlement is the signed position at the close of ex_date − 1, projected
    through the shared chronological ledger for both first runs and retries. Cash += qty × dps, one append-only
    sim_dividends row per credit, stamped with the TRUE ex_date so rebuild_state
    replays it at the right point in the cash trajectory. A short position has
    negative entitlement and therefore records and applies a dividend debit.

    Returns {'credited': n_rows, 'amount': total_cash}. A store without a
    corporate_actions table (an old copy) credits nothing rather than failing.
    """
    from . import calendar
    from .ledger import (
        _restated_from,
        _restated_splits_with_old_lots,
        projected_states_at_closes,
    )
    from .money_inputs import finite_number

    out = {"credited": 0, "amount": 0.0}
    cache = calendar.get_replay_cache(con)
    if lookback_days is None:
        lookback_days = DIVIDEND_LOOKBACK_DAYS if cache is None else REPLAY_DIVIDEND_LOOKBACK_DAYS
    since = d - timedelta(days=lookback_days)
    if cache is not None:
        if cache.div_dates is None:
            return out
        divs = cache.dividends_in_window(since, d)
    else:
        if not table_exists(con, "corporate_actions"):
            return out
        divs = con.execute(
            "SELECT ticker, ex_date, value FROM corporate_actions "
            "WHERE kind = 'dividend' AND ex_date > ? AND ex_date <= ? "
            "ORDER BY ex_date, ticker",
            [since, d],
        ).fetchall()
    if not divs:
        return out
    later_splits = _splits_in_dividend_quotes(con, since, d)
    coincident = coincident_splits(con, since + timedelta(days=1), d)
    for _tk, _ex, dps in divs:
        finite_number(dps, "dividend per share", positive=True)
    credits = []
    planned_cash = {}
    already = set(con.execute(
        "SELECT portfolio_id, ticker, ex_date FROM sim_dividends "
        "WHERE ex_date > ? AND ex_date <= ?", [since, d]
    ).fetchall())

    clause = "pa.pa_engine<>'account'" if portfolio_id is None else "p.id=?"
    params = [] if portfolio_id is None else [portfolio_id]
    for (pf_id,) in con.execute(
        "SELECT p.id FROM portfolios p JOIN portfolio_accounts_v pa ON pa.portfolio_id=p.id "
        f"WHERE p.active AND {clause} ORDER BY p.id", params,
    ).fetchall():
        tickers = {row[0] for row in con.execute(
            'SELECT DISTINCT ticker FROM sim_fills WHERE portfolio_id=?', [pf_id]).fetchall()}
        if table_exists(con, 'sim_settlements'):
            tickers.update(row[0] for row in con.execute(
                'SELECT into_ticker FROM sim_settlements WHERE portfolio_id=?', [pf_id]).fetchall())
        eligible = [(tk, ex, value) for tk, ex, value in divs
                    if tk in tickers and (pf_id, tk, ex) not in already]
        prefixes = projected_states_at_closes(
            con, pf_id, {ex - timedelta(days=1) for _, ex, _ in eligible})
        restated_from = _restated_from(con, pf_id) if later_splits else {}
        old_units = None
        for tk, ex, value in eligible:
            qty = prefixes[ex - timedelta(days=1)]['positions'].get(tk, {}).get('qty', 0.0)
            if abs(qty) < 1e-9:
                continue
            if (tk, ex) in coincident:
                raise ValueError(f"ambiguous same-day dividend units: {tk} {ex}")
            dps = float(value)
            for split_ex, ratio, restated in later_splits.get((tk, ex), ()):
                if restated:
                    if old_units is None:
                        old_units = {(t, day) for t, day, _ in _restated_splits_with_old_lots(con, pf_id)}
                    if (tk, split_ex) not in old_units:
                        continue
                if restated_from.get((tk, split_ex), split_ex) >= ex:
                    dps *= ratio  # quoted per new share; the entitlement counts the old ones
            amount = finite_number(qty * dps, "dividend amount")
            cash = planned_cash.get(pf_id, get_cash(con, pf_id))
            planned_cash[pf_id] = finite_number(cash + amount, "cash after dividend")
            credits.append((pf_id, tk, ex, qty, dps, amount))
    for pf_id, tk, ex, qty, dps, amount in credits:
        con.execute("UPDATE portfolios SET cash = cash + ? WHERE id = ?",
                    [amount, pf_id])
        con.execute(
            "INSERT INTO sim_dividends "
            "(portfolio_id, ticker, ex_date, qty, dps, amount) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [pf_id, tk, ex, qty, dps, amount],
        )
        out["credited"] += 1
        out["amount"] += amount
    return out


# --------------------------------------------------------------------------- #
# reconstruction (used by --rerun)
# --------------------------------------------------------------------------- #
def rebuild_state(
    con: duckdb.DuckDBPyConnection, portfolio_ids: list[str] | tuple[str, ...] | None = None,
) -> None:
    """Delegate all phase-ordered reconstruction to the common ledger."""
    from .ledger import rebuild_state as ledger_rebuild_state

    ledger_rebuild_state(con, portfolio_ids=portfolio_ids)
