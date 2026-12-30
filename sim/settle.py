#!/usr/bin/env python
"""Settle a dead position at owner-supplied terms, or close out a delisting.

The engine never invents a price (docs/how-it-works.md, rule 1). When a held
name stops trading — acquisition, delisting, bankruptcy — the fill model can
never sell it (no tradeable bar). The owner can look up the terms, cite them,
and the engine books exactly those terms. Otherwise (owner decision
2026-10-15) a holding the exchange directory has dropped is closed out at its
last real traded close once it has printed no traded bar for
DELISTED_AFTER_SESSIONS sessions (`close_out_delisted`); a sourced settlement
already booked for the ticker supplies the terms instead. Nothing here writes
to `prices`.

Kinds
  cash       every active book with a signed `ticker` holding receives qty × price
             in cash on `effective`; a short therefore pays the consideration.
  worthless  cash settlement at price 0 (bankruptcy / cancellation); a short
             liability disappears without an invented payment.
  stock      the signed position converts into `into_ticker` at `ratio` acquirer shares
             per held share (optionally plus `price` cash per share for mixed
             deals). Cost basis carries over: the acquirer lot's avg_cost is the
             dead lot's avg_cost ÷ ratio, so no P&L is realised on the swap.

Ledger
  `sim_settlements` is append-only, one row per (portfolio, ticker, effective).
  `portfolio.rebuild_state` replays settlements as an event kind at `effective`,
  phased between dividends and fills, so a settlement is part of the pure
  function state = f(sim_fills, sim_dividends, sim_settlements) and survives
  `--rerun`. Legacy `sim_equity` is retained: history before `effective` stays as
  it was, and rows between `effective` and the apply date keep the frozen mark
  they were written with (they are point-in-time records of what the league
  believed on that day). The next MTM reflects the settlement. Account-engine
  books verify their retained checkpoints and replay from before `effective`.

Safety
  Dry-run by default. `--apply` writes in one transaction through
  engine/lib/db.connect (the project's single-writer path). Refused when the
  ticker has a traded bar on/after `effective` (it is still trading), when
  `--source` is missing, when the acquirer has no stored prices, or when no
  active book holds the name.

    python -m sim.settle --db store/market.duckdb --ticker EA --kind cash \\
        --price 209.70 --effective 2026-08-05 --source "<URL>"          # dry run
    ... --apply                                                         # write
"""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timezone

import duckdb

from engine.lib import db
from engine.lib.data_quality import trusted_bar_sql
from engine.lib.log import get_logger
from engine.lib.util import table_exists

from . import bar_sources, calendar, money_inputs, nyse, portfolio

TRUSTED_BAR_SQL = trusted_bar_sql()

log = get_logger("settle")

KINDS = ("cash", "worthless", "stock")
# Sessions without a traded bar before a dropped name is closed out. Measured on
# the 2026-10-15 store copy (universe snapshots 2026-07-16..10-14): of ~713 names
# the directory dropped on or after their last traded bar, none traded again
# after a silence of 3+ sessions; the longest silence that did resume was 2
# (AVB). One trading week keeps a margin over that and gives the owner a week to
# book sourced deal terms first. The booked economics do not depend on N: the
# settlement is effective the session after the last traded bar, at its close.
DELISTED_AFTER_SESSIONS = 5
AUTO_SOURCE_PREFIX = "delisting close-out:"

SETTLEMENTS_DDL = """
CREATE TABLE IF NOT EXISTS sim_settlements (
    portfolio_id VARCHAR,
    ticker       VARCHAR,
    kind         VARCHAR,     -- 'cash' | 'worthless' | 'stock'
    qty          DOUBLE,      -- shares of `ticker` settled (the position at the time)
    price        DOUBLE,      -- cash per share (0 for worthless; cash leg of a stock deal)
    into_ticker  VARCHAR,     -- stock: acquirer ticker, else NULL
    ratio        DOUBLE,      -- stock: acquirer shares per held share, else NULL
    effective    DATE,        -- the date the terms took effect (replay point)
    source       VARCHAR,     -- owner-supplied citation: URL / filing / note
    note         VARCHAR,
    created_at   TIMESTAMP,
    PRIMARY KEY (portfolio_id, ticker, effective)
)
"""


def ensure_table(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(SETTLEMENTS_DDL)


class SettlementRefused(Exception):
    """The terms cannot be booked as given. Message says why."""


@dataclass(frozen=True)
class Terms:
    ticker: str
    kind: str
    effective: date
    source: str
    price: float = 0.0
    into_ticker: str | None = None
    ratio: float | None = None
    note: str | None = None
    portfolios: tuple[str, ...] | None = None   # None → every active book holding it


@dataclass
class BookPlan:
    portfolio_id: str
    qty: float
    avg_cost: float
    cash_before: float
    cash_after: float
    cash_credit: float
    into_qty_before: float = 0.0
    into_qty_after: float = 0.0
    frozen_value: float | None = None       # qty × last carried close (what MTM held)
    equity_rows_after_effective: int = 0    # sim_equity rows still carrying the frozen mark
    pending_order_ids: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PendingOrderPlan:
    """A stale pending order covered by an already-booked settlement."""

    order_id: int
    portfolio_id: str
    ticker: str
    side: str
    qty: float
    signal_date: date
    settlement_effective: date
    settlement_created_at: datetime


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def _numeric_terms(kind, price, ratio):
    try:
        money_inputs.finite_number(price, "settlement price", nonnegative=True)
        if kind == "cash":
            money_inputs.finite_number(price, "cash price", positive=True)
        if kind == "worthless" and price != 0:
            raise ValueError("worthless price must be zero")
        if kind == "stock":
            money_inputs.finite_number(ratio, "stock ratio", positive=True)
    except ValueError as exc:
        raise SettlementRefused(str(exc)) from exc


def _check_application(con, pf_id, ticker, kind, qty, price, into_ticker, ratio):
    """Check all consideration and basis arithmetic before the first write."""
    _numeric_terms(kind, price, ratio)
    try:
        cash = money_inputs.finite_number(portfolio.get_cash(con, pf_id), "cash")
        money_inputs.finite_number(qty, "settlement quantity")
        money_inputs.finite_number(cash + qty * price, "settled cash")
        position = portfolio.get_positions(con, pf_id).get(ticker, {})
        held = position.get("qty", 0.)
        basis = position.get("avg_cost", 0.)
        money_inputs.finite_number(held - qty, "remaining quantity")
        money_inputs.finite_number(basis, "basis", nonnegative=True)
        if kind == "stock":
            shares = qty * ratio
            money_inputs.finite_number(shares, "conversion shares")
            converted_basis = money_inputs.finite_number(basis / ratio, "converted basis")
            acq = portfolio.get_positions(con, pf_id).get(into_ticker, {})
            current = acq.get("qty", 0.)
            if (current > 0 and shares < 0) or (current < 0 and shares > 0):
                raise SettlementRefused("stock delivery against an opposite holding is unsupported")
            money_inputs.finite_number(current + shares, "acquirer quantity")
            money_inputs.finite_number(abs(current) * acq.get("avg_cost", 0.) + abs(shares) * converted_basis, "acquirer basis value")
            for lot_qty, lot_px in con.execute(
                "SELECT qty,avg_px FROM sim_position_lots WHERE portfolio_id=? AND instrument_id=?",
                [pf_id, ticker],
            ).fetchall():
                money_inputs.finite_number(lot_qty * ratio, "converted lot quantity")
                money_inputs.finite_number(lot_px / ratio, "converted lot basis")
    except ValueError as exc:
        raise SettlementRefused(str(exc)) from exc


def _observed_prices(con, known_at):
    if known_at is None:
        return "", []
    columns = bar_sources._columns(con, "prices")
    for stamp in ("first_fetched_at", "fetched_at"):
        if stamp in columns:
            return f" AND {stamp} <= ?", [known_at]
    return " AND FALSE", []


def _delisting_clock(day: date, now: datetime | None) -> datetime:
    # A date-only historical step has no later receipt clock. A late processor
    # can explicitly supply its actual observation time for effective terms.
    if now is None:
        now = min(datetime.combine(day, time.max, bar_sources.NEW_YORK), datetime.now(timezone.utc))
    return bar_sources._naive_utc(now)


def validate(con: duckdb.DuckDBPyConnection, t: Terms, *,
             through: date = date.max, known_at: datetime | None = None) -> None:
    _numeric_terms(t.kind, t.price, t.ratio)
    if t.kind not in KINDS:
        raise SettlementRefused(f"unknown kind {t.kind!r}; expected one of {KINDS}")
    if not t.source or not t.source.strip():
        raise SettlementRefused("--source is required: cite where the terms come from "
                                "(deal press release, 8-K/DEFM14A, exchange delisting "
                                "notice, court order). The engine does not infer terms.")
    if t.kind == "worthless" and t.price != 0.0:
        raise SettlementRefused("--kind worthless means price 0; do not pass --price")
    if t.kind == "cash" and not t.price > 0:
        raise SettlementRefused("--kind cash needs --price > 0 (use --kind worthless for 0)")
    if t.price < 0:
        raise SettlementRefused("price cannot be negative")
    observed, params = _observed_prices(con, known_at)
    if t.kind == "stock":
        if not t.into_ticker or t.ratio is None or not t.ratio > 0:
            raise SettlementRefused("--kind stock needs --into ACQ and --ratio R > 0")
        if t.into_ticker == t.ticker:
            raise SettlementRefused("--into must differ from --ticker")
        n_bars = con.execute(
            "SELECT COUNT(*) FROM prices WHERE ticker = ? AND date BETWEEN ? AND ? "
            f"AND {TRUSTED_BAR_SQL}{observed}",
            [t.into_ticker, t.effective, through, *params]).fetchone()[0]
        if n_bars == 0:
            raise SettlementRefused(
                f"acquirer {t.into_ticker} has no real bar in prices on/after "
                f"{t.effective}; converting into a name the engine cannot mark "
                "would recreate the problem being fixed")
    else:
        if t.into_ticker or t.ratio is not None:
            raise SettlementRefused("--into/--ratio only apply to --kind stock")

    traded = con.execute(
        "SELECT MAX(date), COUNT(*) FROM prices WHERE ticker = ? AND date BETWEEN ? AND ? "
        f"AND {TRUSTED_BAR_SQL}{observed}", [t.ticker, t.effective, through, *params]).fetchone()
    if traded and traded[1] > 0:
        raise SettlementRefused(
            f"{t.ticker} traded on/after {t.effective} (last traded bar: "
            f"{traded[0]}). A name that still prints is not dead; if it is a halt, "
            "wait; if the effective date is wrong, fix it.")


def holders(con: duckdb.DuckDBPyConnection, t: Terms) -> list[tuple[str, float, float]]:
    """[(portfolio_id, qty, avg_cost)] for active books holding `ticker`."""
    rows = con.execute(
        "SELECT p.portfolio_id, p.qty, p.avg_cost FROM sim_positions p "
        "JOIN portfolios pf ON pf.id = p.portfolio_id "
        "WHERE p.ticker = ? AND p.qty <> 0 AND pf.active ORDER BY p.portfolio_id",
        [t.ticker]).fetchall()
    if t.portfolios is not None:
        want = set(t.portfolios)
        missing = want - {r[0] for r in rows}
        if missing:
            raise SettlementRefused(
                f"{sorted(missing)} do not hold {t.ticker} (or are inactive)")
        rows = [r for r in rows if r[0] in want]
    if not rows:
        raise SettlementRefused(f"no active book holds {t.ticker}; nothing to settle")
    return [(r[0], float(r[1]), float(r[2])) for r in rows]


# --------------------------------------------------------------------------- #
# core
# --------------------------------------------------------------------------- #
def _plan_book(con, t: Terms, pf_id: str, qty: float, avg_cost: float, through, known_at) -> BookPlan:
    cash = portfolio.get_cash(con, pf_id)
    credit = qty * t.price
    plan = BookPlan(portfolio_id=pf_id, qty=qty, avg_cost=avg_cost,
                    cash_before=cash, cash_after=cash + credit, cash_credit=credit)
    if known_at is None:
        last_close, _ = portfolio.close_on(con, t.ticker, through)
    else:
        last_close = bar_sources.latest_close(con, t.ticker, through, available_at=known_at)
    if last_close is not None:
        plan.frozen_value = qty * last_close
    plan.equity_rows_after_effective = con.execute(
        "SELECT COUNT(*) FROM sim_equity WHERE portfolio_id = ? AND date >= ?",
        [pf_id, t.effective]).fetchone()[0]
    plan.pending_order_ids = [int(row[0]) for row in con.execute(
        "SELECT id FROM sim_orders WHERE portfolio_id = ? AND ticker = ? "
        "AND status = 'pending' ORDER BY id",
        [pf_id, t.ticker],
    ).fetchall()]
    if t.kind == "stock":
        row = con.execute(
            "SELECT qty FROM sim_positions WHERE portfolio_id = ? AND ticker = ?",
            [pf_id, t.into_ticker]).fetchone()
        plan.into_qty_before = float(row[0]) if row else 0.0
        plan.into_qty_after = plan.into_qty_before + qty * t.ratio
    already = 0
    if table_exists(con, "sim_settlements"):
        already = con.execute(
            "SELECT COUNT(*) FROM sim_settlements WHERE portfolio_id = ? AND ticker = ?",
            [pf_id, t.ticker]).fetchone()[0]
    if already:
        plan.warnings.append(f"{pf_id} already has {already} settlement row(s) for "
                             f"{t.ticker}; a position re-opened after a settlement "
                             "is unusual — check the ledger")
    _check_application(con, pf_id, t.ticker, t.kind, qty, t.price, t.into_ticker, t.ratio)
    return plan


def apply_settlement_event(con: duckdb.DuckDBPyConnection, pf_id: str, ticker: str,
                           kind: str, qty: float, price: float,
                           into_ticker: str | None, ratio: float | None, *, on_close=None) -> None:
    """Mutate sim_positions + portfolios.cash for one settlement. Used both by
    `settle(..., apply=True)` and by `portfolio.rebuild_state`'s replay, so the
    live path and the rebuild path are the same arithmetic by construction.

    Account terms settle the signed holding at the event's effective time, so
    an earlier late split or fill also corrects the consideration. The recorded
    quantity remains the original booking evidence. Legacy books retain their
    recorded quantity and frozen historical marks.
    """
    from .ledger import add_lot, assert_lots_match_positions, match_lots
    from .schema import portfolio_account

    row = con.execute(
        "SELECT qty, avg_cost FROM sim_positions WHERE portfolio_id = ? AND ticker = ?",
        [pf_id, ticker]).fetchone()
    held, avg_cost = (float(row[0]), float(row[1])) if row else (0.0, 0.0)
    if portfolio_account(con, pf_id)['engine'] == 'account':
        qty = held
    _check_application(con, pf_id, ticker, kind, qty, price, into_ticker, ratio)
    if abs(held - qty) > 1e-6:
        log.warning(f"[settle] WARN {pf_id} {ticker}: recorded settlement qty {qty:.6f} "
              f"!= position {held:.6f} at replay — fills before effective changed "
              f"after the settlement was booked; settling the recorded qty")
    if price:
        con.execute("UPDATE portfolios SET cash = cash + ? WHERE id = ?",
                    [qty * price, pf_id])
    matched_lots = match_lots(
        con, pf_id, ticker, abs(qty), closing_short=qty < 0,
    )
    if on_close is not None and kind != 'stock':
        on_close(con, matched_lots, 'cover' if qty < 0 else 'sell', abs(qty), price, 1.0, 0.0)
    if row:
        con.execute("UPDATE sim_positions SET qty = ? WHERE portfolio_id = ? "
                    "AND ticker = ?", [held - qty, pf_id, ticker])
    if kind == "stock":
        new_shares = qty * ratio
        basis_per_acq = avg_cost / ratio if ratio else 0.0
        for lot in matched_lots:
            add_lot(
                con, pf_id, into_ticker, lot.opened_session, lot.open_order_id,
                (-1 if qty < 0 else 1) * lot.qty * ratio, lot.avg_px / ratio,
            )
        acq = con.execute(
            "SELECT qty, avg_cost FROM sim_positions WHERE portfolio_id = ? AND ticker = ?",
            [pf_id, into_ticker]).fetchone()
        if acq:
            cur_q, cur_c = float(acq[0]), float(acq[1])
            new_q = cur_q + new_shares
            new_c = (
                (abs(cur_q) * cur_c + abs(new_shares) * basis_per_acq) / abs(new_q)
                if new_q else 0.0
            )
            con.execute("UPDATE sim_positions SET qty = ?, avg_cost = ? "
                        "WHERE portfolio_id = ? AND ticker = ?",
                        [new_q, new_c, pf_id, into_ticker])
        else:
            con.execute("INSERT INTO sim_positions (portfolio_id, ticker, qty, avg_cost) "
                        "VALUES (?, ?, ?, ?)",
                        [pf_id, into_ticker, new_shares, basis_per_acq])
    if portfolio_account(con, pf_id)["engine"] == "account":
        assert_lots_match_positions(con, pf_id)


def settle(con: duckdb.DuckDBPyConnection, t: Terms, apply: bool = False,
           now: datetime | None = None, *, fold: bool = True,
           through: date = date.max) -> list[BookPlan]:
    """Validate, plan per book, and (if `apply`) write. Returns the plans.

    The caller owns the transaction: `settle` issues no BEGIN/COMMIT so it can
    run inside an enclosing one (the CLI wraps it; tests run autocommit). A dry
    run works on a read-only connection (nothing is created). `fold=False` only
    records an account book's row, for a caller already inside that account's
    fold (the account settle run), which replays it.
    """
    known_at = None if through == date.max else _delisting_clock(through, now)
    validate(con, t, through=through, known_at=known_at)
    plans = [_plan_book(con, t, pf, q, c, through, known_at) for pf, q, c in holders(con, t)]
    if not apply:
        return plans
    from engine.accounts import service
    from engine.accounts.settle import fold_account, last_closed_session
    from sim.schema import portfolio_account

    ts = now or datetime.now(timezone.utc).replace(tzinfo=None)
    effective_now = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts
    if t.effective > effective_now.astimezone(bar_sources.NEW_YORK).date():
        raise SettlementRefused(f"terms for {t.effective} are not yet effective")
    accounts = {p.portfolio_id for p in plans
                if portfolio_account(con, p.portfolio_id)['engine'] == 'account'}
    if fold and accounts and t.effective > last_closed_session(effective_now):
        raise SettlementRefused(f"cannot settle {t.effective}: session has not closed")
    ensure_table(con)
    for p in plans:
        account = p.portfolio_id in accounts
        if account and fold:
            service.require_verified(con, p.portfolio_id, now=effective_now, manage_transaction=False)

        def record(p=p):
            con.execute(
                "INSERT INTO sim_settlements (portfolio_id, ticker, kind, qty, price, "
                "into_ticker, ratio, effective, source, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [p.portfolio_id, t.ticker, t.kind, p.qty, t.price, t.into_ticker,
                 t.ratio, t.effective, t.source, t.note, ts])
        if account and fold:
            try:
                fold_account(con, p.portfolio_id, t.effective, now=effective_now,
                             mutation=record, manage_transaction=False)
            except Exception as exc:
                raise service.VerificationError(service.failure_result(p.portfolio_id, exc)) from exc
        else:
            record()
            if not account:
                apply_settlement_event(con, p.portfolio_id, t.ticker, t.kind, p.qty,
                                       t.price, t.into_ticker, t.ratio)
        if p.pending_order_ids:
            reason = f"cancelled by settlement effective {t.effective.isoformat()}"
            con.execute(
                "UPDATE sim_orders SET status = 'cancelled', reject_reason = ? "
                "WHERE portfolio_id = ? AND ticker = ? AND status = 'pending'",
                [reason, p.portfolio_id, t.ticker],
            )
            if table_exists(con, "sim_order_details"):
                con.execute(
                    "UPDATE sim_order_details SET state = 'cancelled', state_reason = ?, "
                    "state_at = ? WHERE order_id IN (SELECT UNNEST(?::BIGINT[])) "
                    "AND state = 'queued'",
                    [reason, effective_now.astimezone(timezone.utc).replace(tzinfo=None),
                     p.pending_order_ids],
                )
            if table_exists(con, "disc_tickets"):
                con.execute(
                    "UPDATE disc_tickets SET status = 'cancelled' "
                    "WHERE order_id IN (SELECT UNNEST(?::BIGINT[])) "
                    "AND status = 'submitted'",
                    [p.pending_order_ids],
                )
    if table_exists(con, "audit_log"):
        con.execute(
            "INSERT INTO audit_log (ts, actor, action, payload) VALUES (?, ?, ?, ?)",
            [ts, "sim.settle", "settlement_applied", json.dumps({
                "ticker": t.ticker,
                "kind": t.kind,
                "effective": t.effective.isoformat(),
                "source": t.source,
                "portfolios": [p.portfolio_id for p in plans],
                "cancelled_order_ids": [
                    oid for p in plans for oid in p.pending_order_ids
                ],
            }, sort_keys=True)],
        )
    return plans


# --------------------------------------------------------------------------- #
# delisting close-out
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Delisting:
    ticker: str
    last_traded: date      # the last session the name traded
    close: float           # that session's close: the close-out price
    dropped_on: date       # first snapshot of the directory's current omission
    silent_sessions: int   # sessions after last_traded through the check date

    @property
    def effective(self) -> date:
        return nyse.next_session(self.last_traded)


def delistings(con: duckdb.DuckDBPyConnection, d: date,
               tickers, *, known_at: datetime | None = None) -> list[Delisting]:
    """Held names the evidence through `d` shows delisted.

    Both must hold, point-in-time as of `d`: (1) the exchange directory dropped
    the name — its latest universe snapshot is inactive and that omission began
    on or after its last traded bar (a name dropped while it still traded, like
    BURU and ISSC in 2026, traded again later); (2) it has printed no traded bar
    for DELISTED_AFTER_SESSIONS sessions. A name that never traded is not listed
    (there is no real close to book). Without snapshots nothing is detected.
    """
    tickers = sorted(set(tickers))
    if not tickers:
        return []
    cache = calendar.get_replay_cache(con)
    if cache is not None:
        if cache.inactive_earliest is None:
            return []
        if not any(
            (day := cache.inactive_earliest.get(tk)) is not None and day <= d
            for tk in tickers
        ):
            return []
    else:
        if not table_exists(con, "universe_snapshot"):
            return []
        # A delisting needs an inactive snapshot row for the name by `d`; without
        # one the query below is empty, so skip its scan of the held names' prices.
        if con.execute(
            "SELECT 1 FROM universe_snapshot WHERE ticker IN (SELECT UNNEST(?::VARCHAR[])) "
            "AND snapshot_date <= ? AND NOT active LIMIT 1", [tickers, d],
        ).fetchone() is None:
            return []
    observed, params = _observed_prices(con, known_at)
    rows = con.execute(
        f"""
        WITH held AS (SELECT UNNEST(?::VARCHAR[]) AS ticker),
        snap AS (
            SELECT s.ticker, s.snapshot_date, s.active FROM universe_snapshot s
            JOIN held h ON h.ticker = s.ticker WHERE s.snapshot_date <= ?),
        listed AS (SELECT ticker, MAX(snapshot_date) AS listed_on FROM snap
                   WHERE active GROUP BY ticker),
        latest AS (SELECT ticker, MAX(snapshot_date) AS latest FROM snap GROUP BY ticker),
        dropped AS (
            SELECT s.ticker, MIN(s.snapshot_date) AS dropped_on FROM snap s
            JOIN latest l ON l.ticker = s.ticker
            LEFT JOIN listed x ON x.ticker = s.ticker
            WHERE NOT s.active AND (x.listed_on IS NULL OR x.listed_on < l.latest)
              AND s.snapshot_date > COALESCE(x.listed_on, DATE '0001-01-01')
            GROUP BY s.ticker),
        traded AS (
            SELECT p.ticker, MAX(p.date) AS last_traded FROM prices p
            JOIN held h ON h.ticker = p.ticker
            WHERE p.date <= ? AND {TRUSTED_BAR_SQL}{observed} GROUP BY p.ticker)
        SELECT d.ticker, t.last_traded, p.close, d.dropped_on
        FROM dropped d JOIN traded t ON t.ticker = d.ticker
        JOIN prices p ON p.ticker = d.ticker AND p.date = t.last_traded
        WHERE d.dropped_on >= t.last_traded ORDER BY d.ticker
        """,
        [tickers, d, d, *params],
    ).fetchall()
    out = []
    for ticker, last_traded, close, dropped_on in rows:
        silent, day = 0, nyse.next_session(last_traded)
        while day <= d:
            silent, day = silent + 1, nyse.next_session(day)
        if silent >= DELISTED_AFTER_SESSIONS and close is not None and close > 0:
            out.append(Delisting(ticker, last_traded, float(close), dropped_on, silent))
    return out


def _sourced_terms(con: duckdb.DuckDBPyConnection, item: Delisting, through, known_at):
    """Latest effective terms whose booking the processor could already observe."""
    if not table_exists(con, "sim_settlements"):
        return None
    rows = con.execute(
        "SELECT kind,price,into_ticker,ratio,effective,MIN(source) FROM ("
        "SELECT * FROM sim_settlements "
        "WHERE ticker = ? AND effective > ? AND effective <= ? AND created_at <= ? "
        "AND NOT starts_with(source, ?) QUALIFY created_at=MAX(created_at) OVER ()) "
        "GROUP BY kind,price,into_ticker,ratio,effective",
        [item.ticker, item.last_traded, through, known_at, AUTO_SOURCE_PREFIX]).fetchall()
    if len(rows) > 1:
        raise SettlementRefused(f"{item.ticker} has conflicting contemporaneous settlement terms")
    return rows[0] if rows else None


def delisting_terms(con: duckdb.DuckDBPyConnection, d: date,
                    portfolio_ids, *, now: datetime | None = None) -> list[Terms]:
    """Settlement terms for every delisted holding of the given active books.

    A sourced settlement already booked for the ticker (the owner cited a deal)
    supplies the terms; otherwise the holding is closed out in cash at its last
    real traded close, effective the session after it.
    """
    ids = sorted(set(portfolio_ids))
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    held: dict[str, list[str]] = {}
    for pf_id, ticker in con.execute(
        "SELECT p.portfolio_id, p.ticker FROM sim_positions p "
        "JOIN portfolios f ON f.id = p.portfolio_id "
        f"WHERE f.active AND p.qty <> 0 AND p.portfolio_id IN ({marks}) "
        "ORDER BY p.ticker, p.portfolio_id", ids,
    ).fetchall():
        held.setdefault(ticker, []).append(pf_id)
    known_at = _delisting_clock(d, now)
    out = []
    for item in delistings(con, d, held, known_at=known_at):
        try:
            sourced = _sourced_terms(con, item, d, known_at)
        except SettlementRefused as exc:
            log.warning(f"[settle] WARN {exc}; holding left for review")
            continue
        if sourced is not None:
            kind, price, into_ticker, ratio, effective, source = sourced
            terms = Terms(item.ticker, kind, effective, source, float(price or 0.0),
                          into_ticker, ratio,
                          note=f"terms of the sourced {item.ticker} settlement; "
                               f"delisting detected {d.isoformat()}")
        else:
            terms = Terms(
                item.ticker, "cash", item.effective,
                f"{AUTO_SOURCE_PREFIX} dropped from the exchange directory from "
                f"{item.dropped_on.isoformat()}; last traded "
                f"{item.last_traded.isoformat()}, no traded bar in the "
                f"{item.silent_sessions} sessions through {d.isoformat()}",
                item.close,
                note="closed out at the last real traded close (owner decision 2026-10-15)")
        booked = set()
        if table_exists(con, "sim_settlements"):
            booked = {row[0] for row in con.execute(
                "SELECT portfolio_id FROM sim_settlements WHERE ticker = ? AND effective = ?",
                [terms.ticker, terms.effective]).fetchall()}
        books = tuple(pf for pf in held[item.ticker] if pf not in booked)
        for pf_id in sorted(set(held[item.ticker]) - set(books)):
            log.warning(f"[settle] WARN {pf_id} holds {item.ticker} again after its "
                        f"{terms.effective} settlement; left for review")
        if books:
            out.append(replace(terms, portfolios=books))
    return out


def close_out_delisted(con: duckdb.DuckDBPyConnection, d: date, portfolio_ids, *,
                       now: datetime | None = None,
                       fold: bool = True) -> list[tuple[Terms, list[BookPlan]]]:
    """Book every delisting detected on `d` for the given active books.

    Legacy books settle directly; an account book folds (or, with
    `fold=False`, only records for the caller's fold). Terms that cannot be
    booked (an acquirer without bars) are logged and the holding stays carried.
    """
    booked = []
    for terms in delisting_terms(con, d, portfolio_ids, now=now):
        try:
            plans = settle(con, terms, apply=True, now=now, fold=fold, through=d)
        except SettlementRefused as exc:
            log.warning(f"[settle] WARN {terms.ticker} delisting not closed out: {exc}")
            continue
        log.info(f"[settle] closed out {terms.ticker} in "
                 f"{', '.join(p.portfolio_id for p in plans)} at "
                 f"{terms.kind} {terms.price:g} effective {terms.effective}")
        booked.append((terms, plans))
    return booked


def settled_pending_orders(con: duckdb.DuckDBPyConnection,
                           ticker: str | None = None) -> list[PendingOrderPlan]:
    """Return pending orders that predate a matching booked settlement.

    The creation-date bound is deliberate. A settlement may be followed by an
    unusual but legitimate re-opening of the symbol; this repair must not use
    an old event to cancel later intent. Orders already present on the day the
    day before the settlement was booked are the narrowly provable lifecycle
    omission. Same-day intent is left alone because old orders have no creation
    timestamp with which to establish event ordering.
    """
    if not table_exists(con, "sim_settlements"):
        return []
    params: list[str] = []
    ticker_clause = ""
    if ticker is not None:
        ticker_clause = " AND o.ticker = ?"
        params.append(ticker.upper())
    rows = con.execute(
        "SELECT o.id, o.portfolio_id, o.ticker, o.side, o.qty, o.signal_date, "
        "s.effective, s.created_at FROM sim_orders o "
        "JOIN sim_settlements s ON s.portfolio_id = o.portfolio_id "
        "AND s.ticker = o.ticker "
        "WHERE o.status = 'pending' "
        "AND o.signal_date < CAST(s.created_at AS DATE)" + ticker_clause + " "
        "QUALIFY ROW_NUMBER() OVER (PARTITION BY o.id ORDER BY s.created_at DESC) = 1 "
        "ORDER BY o.id",
        params,
    ).fetchall()
    return [PendingOrderPlan(int(oid), pf, tk, side, float(qty), signal_date,
                             effective, created_at)
            for oid, pf, tk, side, qty, signal_date, effective, created_at in rows]


def reconcile_settled_pending_orders(
        con: duckdb.DuckDBPyConnection, *, apply: bool = False,
        ticker: str | None = None, now: datetime | None = None,
) -> list[PendingOrderPlan]:
    """Dry-run or cancel provably stale orders missed by older settlement code."""
    plans = settled_pending_orders(con, ticker)
    if not apply or not plans:
        return plans
    ts = now or datetime.now(timezone.utc).replace(tzinfo=None)
    for p in plans:
        reason = ("cancelled by booked settlement effective "
                  f"{p.settlement_effective.isoformat()}")
        con.execute(
            "UPDATE sim_orders SET status = 'cancelled', reject_reason = ? "
            "WHERE id = ? AND status = 'pending'",
            [reason, p.order_id],
        )
    if table_exists(con, "disc_tickets"):
        con.execute(
            "UPDATE disc_tickets SET status = 'cancelled' "
            "WHERE order_id IN (SELECT UNNEST(?::BIGINT[])) "
            "AND status = 'submitted'",
            [[p.order_id for p in plans]],
        )
    if table_exists(con, "audit_log"):
        con.execute(
            "INSERT INTO audit_log (ts, actor, action, payload) VALUES (?, ?, ?, ?)",
            [ts, "sim.settle", "settlement_pending_orders_reconciled", json.dumps({
                "ticker": ticker.upper() if ticker else None,
                "order_ids": [p.order_id for p in plans],
                "count": len(plans),
            }, sort_keys=True)],
        )
    return plans


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _render(t: Terms, plans: list[BookPlan], applied: bool) -> str:
    head = f"{t.ticker} {t.kind}"
    if t.kind == "stock":
        head += f" → {t.ratio:g} {t.into_ticker}/sh"
        if t.price:
            head += f" + ${t.price:,.4f}/sh cash"
    elif t.kind == "cash":
        head += f" @ ${t.price:,.4f}/sh"
    lines = [f"[settle] {'APPLIED' if applied else 'DRY RUN'}: {head}, effective "
             f"{t.effective}, {len(plans)} book(s)",
             f"[settle] source: {t.source}"]
    if t.note:
        lines.append(f"[settle] note: {t.note}")
    lines.append("")
    hdr = "| Book | Qty | Avg cost | Frozen value | Cash before | Cash after | Δ cash |"
    sep = "|---|---|---|---|---|---|---|"
    if t.kind == "stock":
        hdr = hdr[:-1] + f" {t.into_ticker} before | {t.into_ticker} after |"
        sep += "---|---|"
    lines += [hdr, sep]
    for p in plans:
        fv = "·" if p.frozen_value is None else f"${p.frozen_value:,.2f}"
        row = (f"| {p.portfolio_id} | {p.qty:,.6f} | ${p.avg_cost:,.4f} | {fv} | "
               f"${p.cash_before:,.2f} | ${p.cash_after:,.2f} | {p.cash_credit:+,.2f} |")
        if t.kind == "stock":
            row += f" {p.into_qty_before:,.6f} | {p.into_qty_after:,.6f} |"
        lines.append(row)
        if p.pending_order_ids:
            verb = "cancelled" if applied else "would cancel"
            ids = ", ".join(str(oid) for oid in p.pending_order_ids)
            lines.append(f"  - pending order(s) {ids}: {verb} with the settlement")
    lines.append("")
    n_eq = sum(p.equity_rows_after_effective for p in plans)
    if n_eq:
        lines.append(f"[settle] note: {n_eq} equity row(s) dated >= {t.effective}; "
                     "account-engine marks are verified and replayed. Legacy marks remain frozen.")
    for p in plans:
        for w in p.warnings:
            lines.append(f"[settle] WARN {w}")
    if not applied:
        lines.append("[settle] nothing written. Re-run with --apply to book it.")
    return "\n".join(lines)


def _render_reconciliation(plans: list[PendingOrderPlan], applied: bool) -> str:
    state = "APPLIED" if applied else "DRY RUN"
    lines = [f"[settle] {state}: {len(plans)} settled pending order(s)"]
    for p in plans:
        lines.append(
            f"- order {p.order_id}: {p.portfolio_id} {p.side} {p.qty:.6f} "
            f"{p.ticker}, signalled {p.signal_date}, settlement effective "
            f"{p.settlement_effective}"
        )
    if not applied:
        lines.append("[settle] nothing written. Re-run with --apply to cancel them.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    from engine.accounts import service, sources

    ap = argparse.ArgumentParser(
        description="Settle a dead position at owner-supplied terms (dry-run by default).")
    ap.add_argument("--db", default=str(db.DEFAULT_DB))
    ap.add_argument("--ticker")
    ap.add_argument("--kind", choices=KINDS)
    ap.add_argument("--price", type=float, default=None,
                    help="cash per share (cash: required; stock: optional cash leg)")
    ap.add_argument("--into", default=None, help="stock: acquirer ticker")
    ap.add_argument("--ratio", type=float, default=None,
                    help="stock: acquirer shares per held share")
    ap.add_argument("--effective", help="YYYY-MM-DD the terms took effect")
    ap.add_argument("--source",
                    help="citation for the terms (URL, filing, exchange notice)")
    ap.add_argument("--note", default=None)
    ap.add_argument("--portfolio", default="all",
                    help="'all' (default) or a comma-separated list of book ids")
    ap.add_argument("--apply", action="store_true", help="write (default is dry-run)")
    ap.add_argument(
        "--reconcile-pending", action="store_true",
        help="cancel pending orders covered by settlements booked before this fix",
    )
    args = ap.parse_args(argv)

    if args.reconcile_pending:
        con = db.connect(args.db, read_only=not args.apply)
        try:
            if not args.apply:
                plans = reconcile_settled_pending_orders(
                    con, apply=False, ticker=args.ticker)
                print(_render_reconciliation(plans, applied=False))
                return 0
            with db.transaction(con):
                plans = reconcile_settled_pending_orders(
                    con, apply=True, ticker=args.ticker)
            print(_render_reconciliation(plans, applied=True))
            return 0
        finally:
            con.close()

    missing = [name for name, value in (
        ("--ticker", args.ticker), ("--kind", args.kind),
        ("--effective", args.effective), ("--source", args.source),
    ) if not value]
    if missing:
        ap.error(f"the following arguments are required: {', '.join(missing)}")

    price = 0.0 if args.price is None else args.price
    pfs = None if args.portfolio == "all" else tuple(
        s.strip() for s in args.portfolio.split(",") if s.strip())
    t = Terms(ticker=args.ticker.upper(), kind=args.kind,
              effective=date.fromisoformat(args.effective), source=args.source,
              price=price, into_ticker=args.into.upper() if args.into else None,
              ratio=args.ratio, note=args.note, portfolios=pfs)

    # Dry run never opens the store for writing; --apply goes through the
    # project's single-writer path with its lock retry.
    con = db.connect(args.db, read_only=not args.apply)
    try:
        if not args.apply:
            print(_render(t, settle(con, t, apply=False), applied=False))
            return 0
        with sources.production_sources(con, tickers=[t.ticker]):
            with db.transaction(con):
                plans = settle(con, t, apply=True)
        print(_render(t, plans, applied=True))
        return 0
    except SettlementRefused as e:
        log.error(f"[settle] REFUSED: {e}")
        return 2
    except service.VerificationError as exc:
        with db.transaction(con):
            service.persist_mismatch(con, exc.result['account_id'], exc.result,
                                     now=datetime.now(timezone.utc))
        log.error(f'[settle] {exc}')
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
