"""Immutable event evidence, not row counts, identifies an offline replay prefix."""
from datetime import datetime

import pytest

from sim import ledger
from sim.costs import FeeBreakdown
from sim.schema import set_portfolio_account
from tests.conftest import SESSIONS


def test_late_fee_receipt_invalidates_same_count_checkpoint(con, book):
    day = SESSIONS[0]
    con.execute("INSERT INTO sim_fills VALUES (1,?,'AAA','buy',2,?,10,10,0,0)", [book, day])
    with ledger.projection_checkpoints():
        original = ledger.projected_states_at_closes(con, book, [day])[day]
        ledger._persist_fees(con, 1, FeeBreakdown("ibkr_pro_tiered_v1", commission=1.25, total_usd=1.25))
        corrected = ledger.projected_states_at_closes(con, book, [day])[day]
    assert corrected == ledger.projected_state(con, book, through=day)
    assert corrected["cash"] == original["cash"] - 1.25


def test_late_split_receipt_invalidates_same_count_checkpoint(con, book):
    d1, d2 = SESSIONS[:2]
    set_portfolio_account(con, book, engine="account")
    con.execute("INSERT INTO sim_fills VALUES (1,?,'AAA','buy',2,?,10,10,0,0)", [book, d1])
    con.execute("INSERT INTO sim_fill_details (order_id,fill_ts) VALUES (1,?)",
                [datetime.combine(d1, datetime.min.time()).replace(hour=14)])
    with ledger.projection_checkpoints():
        original = ledger.projected_states_at_closes(con, book, [d2])[d2]
        con.execute("INSERT INTO account_events (id,portfolio_id,kind,payload,created_at) "
                    "VALUES (1,?,'split',?,?)", [book,
                    f'{{"instrument_id":"AAA","ex_date":"{d2}","ratio":2}}', d2])
        corrected = ledger.projected_states_at_closes(con, book, [d2])[d2]
    assert original["positions"]["AAA"]["qty"] == 2
    assert corrected == ledger.projected_state(con, book, through=d2)
    assert corrected["positions"]["AAA"]["qty"] == 4


def test_late_fill_detail_changes_fifo_priority_without_another_fill(con, book):
    d1, d2 = SESSIONS[:2]
    con.executemany("INSERT INTO sim_fills VALUES (?,?,'AAA',?,1,?,?,?,0,0)", [
        (1, book, "buy", d1, 10, 10), (2, book, "buy", d1, 20, 20),
        (3, book, "sell", d2, 30, 30),
    ])
    with ledger.projection_checkpoints():
        initial = ledger.projected_states_at_closes(con, book, [d2])[d2]
        # The second opening lot now has a known time; unstamped lots sort last.
        con.execute("INSERT INTO sim_fill_details (order_id,fill_ts) VALUES (2,?)",
                    [datetime.combine(d1, datetime.min.time()).replace(hour=16)])
        corrected = ledger.projected_states_at_closes(con, book, [d2])[d2]
    assert initial["lots"][0]["open_order_id"] == 2
    assert corrected == ledger.projected_state(con, book, through=d2)
    assert corrected["lots"][0]["open_order_id"] == 1


def test_failed_prefix_cannot_leak_partial_posts_into_retry(con, book):
    d1, d2, d3 = SESSIONS[:3]
    con.executemany("INSERT INTO sim_fills VALUES (?,?,?,?,?,?,10,10,0,0)", [
        (1, book, "AAA", "buy", 2, d1),
        (2, book, "BBB", "buy", 1, d2),
        (3, book, "AAA", "sell", 3, d3),
    ])
    with ledger.projection_checkpoints():
        ledger.projected_states_at_closes(con, book, [d1])
        with pytest.raises(ValueError, match="changed quantity"):
            ledger.projected_states_at_closes(con, book, [d3])
        # The missing, earlier-dated unit arrives without modifying any receipt.
        con.execute("INSERT INTO sim_fills VALUES (4,?,'AAA','buy',1,?,10,10,0,0)", [book, d2])
        corrected = ledger.projected_states_at_closes(con, book, [d3])[d3]
    assert corrected == ledger.projected_state(con, book, through=d3)
