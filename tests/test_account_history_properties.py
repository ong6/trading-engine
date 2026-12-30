"""Generated paper receipts: check economic state, not predictions or market returns."""
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from random import Random

import pytest

from engine.accounts import actions
from engine.accounts.settle import settle_session
from engine.lib import db
from sim import ledger, settle
from tests.conftest import insert_bars
from tests.money_oracle import State
from tests.test_accounts_settle import (
    DAY,
    NEW_YORK,
    PRIOR,
    SETTLED_AT,
    _account,
    _daily,
    _historical_fill,
    _order,
)


@dataclass
class History:
    state: State
    marks: dict
    order: int
    cover_qty: float
    terms: settle.Terms
    posted_dividend: float
    monday_flows: dict


def _history(con, seed, book, index, priority):
    rng = Random(seed + index)
    state = State(10_000)
    _account(con, book, capital=10_000)
    long, short, dead = (book + suffix for suffix in ("L", "S", "D"))
    split = rng.choice((0.5, 2, 4))
    dps = rng.randint(1, 12) / 8
    _daily(con, long, open_=100 / split, close=100 / split)
    _daily(con, short)
    insert_bars(con, dead, [PRIOR], open_=10, close=10)
    con.execute("INSERT INTO corporate_actions VALUES (?,?,'split',?,'fixture',?),"
                "(?,?,'dividend',?,'fixture',?)",
                [long, DAY, split, SETTLED_AT, short, DAY, dps, SETTLED_AT])
    order_id = 1000 * (1 + index)
    posted_dividend = 0.0

    def fill(ticker, side, qty, px):
        nonlocal order_id
        order_id += 1
        _historical_fill(con, book, ticker, side, qty, px, PRIOR, order_id)
        state.execute(ticker, side, qty, px, 0)
        _balances(con, book, state, posted_dividend)

    fill(long, "buy", 125, 100)
    for _ in range(rng.randint(2, 5)):
        fill(long, rng.choice(("buy", "sell")), rng.randint(1, 6) / 4, rng.randint(98, 102))
    held = rng.randint(1, 13) / 4
    fill(dead, "buy", held, 10)
    first, late = rng.randint(4, 16) / 4, rng.randint(1, 6) / 4
    fill(short, "short", first, 100)
    actions.credit_dividends(con, book, DAY, SETTLED_AT)
    posted_dividend = -first * dps
    fill(short, "short", late, 100)  # Previously unknown Friday execution.
    received = datetime.combine(PRIOR, time(16, priority), NEW_YORK)
    requested = first + late + rng.randint(1, 8)
    cover = _order(con, book, short, "cover", requested, "next_open", received, signal_date=PRIOR)
    assert state.cash < 0
    # The weekend interest uses Friday's debit, before Monday's opening flows.
    interest = state.cash * Decimal("0.0538") * 3 / 360
    borrow = -Decimal(str(first + late)) * 100 * Decimal("0.0025") * 3 / 360
    state.cash += interest
    state.split(long, split)
    state.dividend(short, dps)
    state.cash += borrow
    price = rng.choice((0, 5, 11.5))
    terms = settle.Terms(dead, "cash" if price else "worthless", DAY, "fixture", price=price)
    return History(state, {long: 100 / split, dead: 10}, cover, first + late, terms, posted_dividend,
                   {"margin_interest": float(interest), "borrow_fee": float(borrow),
                    "adjustment": -late * dps})


def _balances(con, book, state, posted_dividend=0):
    snapshot = ledger.state(con, book)
    assert snapshot["cash"] == pytest.approx(float(state.cash) + posted_dividend, abs=1e-8, rel=0)
    assert {k: v["qty"] for k, v in snapshot["positions"].items()} == {
        k: float(qty) for k, qty in state.positions.items()}
    lot_units = {}
    for lot in snapshot["lots"]:
        name = lot["instrument_id"]
        lot_units[name] = lot_units.get(name, 0) + lot["qty"]
    assert lot_units == {k: float(qty) for k, qty in state.positions.items()}
    return snapshot


def _check(con, book, state, marks):
    snapshot = _balances(con, book, state)
    marked, = con.execute("SELECT equity FROM sim_equity WHERE portfolio_id=? AND date=?",
                          [book, DAY]).fetchone()
    assert marked == pytest.approx(float(state.equity(marks)), abs=1e-8, rel=0)
    assert ledger.states_match(ledger.projected_state(con, book, through=DAY), snapshot)


def _night(con, seed, books):
    db.init_actions_schema(con)
    histories = {book: _history(con, seed, book, i, books.index(book))
                 for i, book in enumerate(sorted(books))}

    def night():
        return settle_session(con, DAY, settled_at=SETTLED_AT, manage_transactions=False)

    result = night()
    assert result["completed"] == books and result["filled"] == len(books)
    for book, history in histories.items():
        requested, qty, px, fee, day = con.execute(
            "SELECT o.qty,f.qty,fill_px,total_usd,fill_date FROM sim_fills f "
            "JOIN sim_orders o ON o.id=f.order_id JOIN sim_fill_fees ff ON ff.order_id=f.order_id "
            "WHERE f.order_id=?", [history.order]).fetchone()
        assert requested > qty == history.cover_qty and day == DAY
        assert con.execute("SELECT amount FROM sim_dividends WHERE portfolio_id=?", [book]).fetchall() == [
            (history.posted_dividend,)]
        flows = dict(con.execute("SELECT kind,SUM(amount) FROM sim_cash_events WHERE portfolio_id=? "
                                 "AND event_date=? GROUP BY kind", [book, DAY]).fetchall())
        assert flows == pytest.approx(history.monday_flows, abs=1e-10, rel=0)
        history.state.execute(book + "S", "cover", qty, px, fee)
        _check(con, book, history.state, history.marks)
        terms = history.terms
        settle.settle(con, terms, apply=True, now=SETTLED_AT, through=DAY)
        history.state.settle(terms.ticker, terms.kind, terms.price)
        _check(con, book, history.state, history.marks)

    def receipts():
        return [con.execute(f"SELECT * FROM {t} ORDER BY ALL").fetchall()
                for t in ("sim_orders", "sim_order_details", "sim_fills", "sim_fill_details",
                          "sim_fill_fees", "sim_fill_costs",
                          "sim_cash_events", "sim_dividends", "sim_settlements", "sim_equity",
                          "sim_day_trades", "account_events")]

    settled = receipts()
    states = {book: ledger.state(con, book) for book in books}
    assert night()["filled"] == 0
    assert receipts() == settled
    for book in books:
        assert ledger.states_match(states[book], ledger.state(con, book))
        ledger.rebuild_state(con, [book])
    assert receipts() == settled
    for book in books:
        assert ledger.states_match(states[book], ledger.state(con, book))
    return states, con.execute("SELECT * FROM sim_equity ORDER BY ALL").fetchall()


@pytest.mark.slow
@pytest.mark.parametrize("seed", [13, 29, 41, 67])
def test_random_histories_conserve_cash_and_commute_across_accounts(con, seed):
    con.execute("SET threads=1")
    results = []
    for order in (["east", "west"], ["west", "east"]):
        con.execute("BEGIN")
        try:
            results.append(_night(con, seed, order))
        finally:
            con.execute("ROLLBACK")
    assert results[0] == results[1]
