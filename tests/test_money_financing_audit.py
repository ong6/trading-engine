"""Signed financing and maintenance checks at actual account settlement boundaries."""
from datetime import date, datetime, time, timedelta, timezone

import pytest

from engine.accounts.settle import settle_session
from sim import costs, margin, shorts
from tests.conftest import insert_bars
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
from tests.test_shorts import _liquid_market, _short_tables


def test_short_maintenance_takes_the_greater_requirement_for_each_stock(con):
    _account(con, "mixed", capital=3_400)
    for oid, (ticker, px) in enumerate((("LOW", 10), ("HIGH", 100)), 1):
        insert_bars(con, ticker, [DAY], open_=px, close=px)
        _historical_fill(con, "mixed", ticker, "short", 100, px, DAY, oid)
    state = margin.margin_state(con, "mixed", DAY)
    # LOW binds the $5/share floor and HIGH the 30% market-value floor.
    assert state.maintenance_requirement == pytest.approx(500 + 3_000)
    assert state.maintenance_excess == pytest.approx(-100)
    assert len(margin.queue_margin_reductions(con, "mixed", DAY)) == 2
    covers = con.execute("SELECT side,qty FROM sim_orders").fetchall()
    assert all(side == "cover" and qty == pytest.approx(100 / 35) for side, qty in covers)


@pytest.mark.parametrize("check", ["weekend_borrow", "forced_order"])
def test_unreceived_mark_cannot_accrue_or_generate_a_margin_call(con, check):
    _account(con, "short")
    _historical_fill(con, "short", "XYZ", "short", 100, 100, PRIOR, 1)
    insert_bars(con, "XYZ", [PRIOR, DAY], open_=1_000, close=1_000)
    con.execute("UPDATE prices SET first_fetched_at='2026-10-14 00:00:00'")
    for _ in range(2):
        settled = settle_session(con, DAY, settled_at=SETTLED_AT)
        assert settled["errors"] == {}
        if check == "weekend_borrow":
            assert con.execute(
                "SELECT amount FROM sim_cash_events WHERE kind='borrow_fee' AND event_date=?", [DAY]
            ).fetchall() == [(pytest.approx(-100 * 100 * 0.0025 * 3 / 360),)]
        else:
            assert not con.execute("SELECT * FROM account_events WHERE kind='margin_call'").fetchall()
            assert not con.execute("SELECT * FROM sim_orders WHERE status='pending'").fetchall()


def test_locate_cannot_borrow_a_future_universe_flag(con):
    _short_tables(con)
    _liquid_market(con)
    con.execute("CREATE TABLE universe_snapshot (snapshot_date DATE,ticker VARCHAR,liquid BOOLEAN)")
    assert shorts.locate(con, "XYZ", DAY).available  # empty legacy history
    con.execute("INSERT INTO universe_snapshot VALUES (?, 'XYZ', TRUE)", [DAY + timedelta(days=1)])
    result = shorts.locate(con, "XYZ", DAY)
    assert (result.available, result.reason) == (False, "not_liquid")


def test_margin_cash_and_cash_only_fills_accrue_their_own_debit(con):
    for book, kind in (("credit", "margin"), ("cash", "cash_legacy")):
        _account(con, book, capital=10_000, account_type=kind)
        con.execute("INSERT INTO paper_account_specs VALUES (?, ?, 'fixture', ?, 2)",
                    [book, '{"max_gross_fraction":1.5}', PRIOR])
        _order(con, book, "XYZ", "buy", 110, "moo",
               datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK))
    _daily(con, "XYZ")
    assert settle_session(con, DAY, settled_at=SETTLED_AT)["filled"] == 2
    balances = dict(con.execute("SELECT id,cash FROM portfolios").fetchall())
    assert balances["credit"] < -1_000
    assert balances["cash"] >= 0
    next_day = date(2026, 10, 13)
    for _ in range(2):
        assert not settle_session(con, next_day, settled_at=SETTLED_AT + timedelta(days=1))["errors"]
        interest = dict(con.execute(
            "SELECT portfolio_id,amount FROM sim_cash_events WHERE kind='margin_interest' AND event_date=?",
            [next_day],
        ).fetchall())
        assert interest == pytest.approx({"cash": 0, "credit": balances["credit"] * 0.0538 / 360})


def test_reserved_pdt_slots_age_out_by_exchange_session_and_allow_overnight_cover(con):
    _account(con, "legacy", capital=10_000)
    for n, d in enumerate((date(2026, 10, 5), date(2026, 10, 7), PRIOR)):
        _historical_fill(con, "legacy", "DAY", "buy", 1, 100, d, 10 + 2 * n)
        _historical_fill(con, "legacy", "DAY", "sell", 1, 100, d, 11 + 2 * n)
    _historical_fill(con, "legacy", "SHORT", "short", 2.5, 100, PRIOR, 30)
    for ticker in ("LONG", "SHORT"):
        _daily(con, ticker)
    received = datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK)
    _order(con, "legacy", "SHORT", "cover", 2.5, "moo", received)
    parent = _order(con, "legacy", "LONG", "buy", 1, "moo", received)
    _order(con, "legacy", "LONG", "sell", 1, "moc", received, contingent_on=parent)
    result = settle_session(con, DAY, settled_at=SETTLED_AT)
    assert result["errors"] == {} and result["filled"] == 3
    # Monday's first round trip fell outside Tue-Mon; the overnight cover wasn't a day trade.
    assert margin.trailing_day_trades(con, "legacy", DAY) == 3


@pytest.mark.parametrize("capital,state", [(25_000, "filled"), (24_999.99, "rejected")])
def test_fourth_day_trade_equity_boundary_uses_prior_close(con, capital, state):
    _account(con, "legacy", capital=capital)
    _daily(con, "NEW")
    for i, day in enumerate((date(2026, 10, 6), date(2026, 10, 7), PRIOR)):
        _historical_fill(con, "legacy", "OLD", "buy", 1, 100, day, 20 + 2 * i)
        _historical_fill(con, "legacy", "OLD", "sell", 1, 100, day, 21 + 2 * i)
    received = datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK)
    parent = _order(con, "legacy", "NEW", "buy", 1, "moo", received)
    close = _order(con, "legacy", "NEW", "sell", 1, "moc", received, contingent_on=parent)
    assert not settle_session(con, DAY, settled_at=SETTLED_AT)["errors"]
    assert con.execute("SELECT status,reject_reason FROM sim_orders WHERE id=?", [close]).fetchone() == (
        state, "pdt_limit" if state == "rejected" else None)


def test_debit_crosses_rate_boundary_without_resetting_or_duplicating(con):
    _account(con, "debit", capital=10_000)
    first = date(2026, 9, 30)
    con.execute("UPDATE portfolios SET created=? WHERE id='debit'", [first])
    _historical_fill(con, "debit", "X", "buy", 120, 100, first, 1)
    thu, fri = date(2026, 10, 1), date(2026, 10, 2)
    insert_bars(con, "X", [first, thu, fri], close=100)
    expected_thu = -2_000 * 0.0583 / 360
    expected_fri = (-2_000 + expected_thu) * 0.0538 / 360
    for _ in range(2):
        assert not settle_session(con, fri, settled_at=SETTLED_AT)["errors"]
        by_day = dict(con.execute(
            "SELECT event_date,amount FROM sim_cash_events WHERE kind='margin_interest'"
        ).fetchall())
        assert by_day == pytest.approx({first: 0, thu: expected_thu, fri: expected_fri})


@pytest.mark.parametrize("day,frozen,disclosed", [
    (date(2026, 10, 1), 0.0433, 0.0388),
    (date(2026, 10, 2), 0.0388, 0.0388),
    (date(2026, 12, 29), 0.0388, 0.0414),
])
def test_frozen_interest_against_archived_usd_benchmark(day, frozen, disclosed):
    # Broker's monthly USD benchmark archive; this comparison does not reprice v1.
    fee = costs.margin_interest(36_000, 1, session_date=day, profile="ibkr_pro_tiered_v1")
    assert fee == pytest.approx(100 * (0.015 + frozen))
    assert fee - 100 * (0.015 + disclosed) == pytest.approx(100 * (frozen - disclosed))


@pytest.mark.parametrize("reason,clock,expected_day", [
    ("margin_call", time(10), 13), ("buy_in", time(9, 30), 13),
    ("buy_in", time(9, 29, 59, 999999), 12),
])
def test_late_risk_order_cannot_execute_at_a_past_open(con, reason, clock, expected_day):
    _account(con, "risk", capital=10_000)
    _daily(con, "XYZ", open_=20, close=20)
    if reason == "margin_call":
        _historical_fill(con, "risk", "XYZ", "buy", 190, 100, PRIOR, 90)
        con.execute("UPDATE prices SET close=20,low=20 WHERE date=?", [PRIOR])
        short_con = None
    else:
        _historical_fill(con, "risk", "XYZ", "short", 2.5, 100, PRIOR, 90)
        _short_tables(con)
        for n in range(5):
            session = PRIOR - timedelta(days=n)
            con.execute("INSERT INTO regsho_threshold VALUES ('XYZ',?,?)", [session, session])
        short_con = con
    observed = datetime.combine(DAY, clock, NEW_YORK)
    assert not settle_session(con, PRIOR, settled_at=observed, short_con=short_con)["errors"]
    order, receipt = con.execute(
        "SELECT order_id,received_at FROM sim_order_details WHERE state_reason=?", [reason]
    ).fetchone()
    assert receipt == observed.astimezone(timezone.utc).replace(tzinfo=None)
    assert not settle_session(con, DAY, settled_at=SETTLED_AT, short_con=short_con)["errors"]
    if expected_day > DAY.day:
        assert not con.execute("SELECT * FROM sim_fills WHERE order_id=?", [order]).fetchall()
    next_day = DAY + timedelta(days=1)
    insert_bars(con, "XYZ", [next_day], open_=20, close=20)
    assert not settle_session(con, next_day, settled_at=SETTLED_AT + timedelta(days=1),
                              short_con=short_con)["errors"]
    stamp, = con.execute(
        "SELECT fill_ts FROM sim_fill_details WHERE order_id=?", [order]
    ).fetchone()
    assert stamp == datetime(2026, 10, expected_day, 13, 30)
