"""A complete signed ledger must conserve value at every event, not just the final close."""
from datetime import date, datetime, time
from decimal import Decimal

import pytest

from sim import ledger, settle
from sim.costs import FeeBreakdown
from sim.schema import set_portfolio_account
from tests.money_oracle import State


@pytest.mark.parametrize("reverse", [False, True])
def test_every_effective_event_and_repeated_fold(con, reverse):
    a, b, c = (date(2026, 10, i) for i in (6, 7, 8))
    con.execute("INSERT INTO portfolios (id,name,strategy,created,active,cash,initial_cash) "
                "VALUES ('p','p','none',?,TRUE,10000,10000)", [a])
    set_portfolio_account(con, "p", engine="account", status="active", account_type="margin")
    # Order IDs are not the clock: the lowest ID executes on the second day.
    fills = [(4, a, 14, "AAA", "buy", 3.5, 40, 0.35), (7, a, 15, "BBB", "short", 2.25, 80, 0.36),
             (1, b, 16, "AAA", "sell", 2, 20, 0.37), (3, b, 17, "BBB", "cover", 1, 90, 0.35)]
    for oid, day, hour, tk, side, qty, px, fee in reversed(fills) if reverse else fills:
        con.execute("INSERT INTO sim_fills VALUES (?,'p',?,?,?,?,?,?,0,0)",
                    [oid, tk, side, qty, day, px, px])
        con.execute("INSERT INTO sim_fill_details (order_id,fill_ts,multiplier) VALUES (?,?,1)",
                    [oid, datetime.combine(day, time(hour))])
        ledger._persist_fees(con, oid, FeeBreakdown("ibkr_pro_tiered_v1", commission=fee, total_usd=fee))
    con.execute("INSERT INTO account_events VALUES (1,'p','split',?,?)",
                ['{"instrument_id":"AAA","ex_date":"2026-10-07","ratio":2}', b])
    con.execute("INSERT INTO sim_dividends VALUES ('p','BBB',?,-2.25,0.4,-0.9)", [b])
    con.execute("INSERT INTO sim_cash_events (portfolio_id,event_date,seq,kind,amount,created_at) "
                "VALUES ('p',?,1,'margin_interest',-1.25,?),('p',?,2,'borrow_fee',-0.04,?)", [b]*4)
    settle.ensure_table(con)
    conversions = [("AAA", "stock", 5, 2, "CCC", 1.5), ("BBB", "cash", -1.25, 75, None, None)]
    for row in reversed(conversions) if reverse else conversions:
        con.execute("INSERT INTO sim_settlements VALUES ('p',?,?,?,?,?,?,?,'fixture',NULL,?)",
                    [*row, c, c])

    # Expected economic order and signed consideration are supplied independently of the fold.
    oracle = State(10000)

    def debit(amount):
        oracle.cash -= Decimal(amount)

    expected = [
        ("fill", lambda: oracle.execute("AAA", "buy", 3.5, 40, 0.35)),
        ("fill", lambda: oracle.execute("BBB", "short", 2.25, 80, 0.36)),
        ("cash", lambda: debit("1.25")), ("split", lambda: oracle.split("AAA", 2)),
        ("dividend", lambda: oracle.dividend("BBB", 0.4)), ("cash", lambda: debit("0.04")),
        ("fill", lambda: oracle.execute("AAA", "sell", 2, 20, 0.37)),
        ("fill", lambda: oracle.execute("BBB", "cover", 1, 90, 0.35)),
        ("settlement", lambda: oracle.settle("AAA", "stock", 2, "CCC", 1.5)),
        ("settlement", lambda: oracle.settle("BBB", "cash", 75)),
    ]

    marks = {"AAA": 40, "BBB": 80, "CCC": 12}
    for event, (kind, action) in zip(ledger.events(con, ["p"]), expected, strict=True):
        assert event.kind == kind
        before = oracle.equity(marks)
        action()
        if kind == "split":
            marks["AAA"] /= 2
            assert oracle.equity(marks) == before
        ledger.apply_event(con, event)
        actual = ledger.state(con, "p")
        assert actual["cash"] == pytest.approx(float(oracle.cash), rel=0, abs=1e-9)
        assert {k: v["qty"] for k, v in actual["positions"].items()} == {
            k: float(q) for k, q in oracle.positions.items()}
        marked = ledger.equity_checkpoint(con, "p", event.stamp.date(), actual, carried_marks=marks)
        assert marked["equity"] == pytest.approx(float(oracle.equity(marks)), rel=0, abs=1e-9)
        ledger.assert_lots_match_positions(con, "p")
    incremental = ledger.state(con, "p")
    for _ in range(2):
        ledger.rebuild_state(con, ["p"])
        assert ledger.state(con, "p") == incremental
