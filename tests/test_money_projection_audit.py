"""Immutable event evidence, not row counts, identifies an offline replay prefix."""
from datetime import datetime

import pytest

from sim import ledger
from sim.costs import FeeBreakdown
from sim.schema import set_portfolio_account
from tests.conftest import SESSIONS


def _different_states(expected, observed):
    return [str(day) for day in expected if not ledger.states_match(expected[day], observed[day])]


def _latest_delta(expected, observed):
    positions = {}
    for ticker in sorted(expected["positions"].keys() | observed["positions"].keys()):
        a, b = expected["positions"].get(ticker, {}), observed["positions"].get(ticker, {})
        if not ledger.states_match(a, b):
            positions[ticker] = {"replayed": a, "cached": b}
    def lots(state):
        return {(r["instrument_id"], r["opened_session"], r["open_order_id"]): r for r in state["lots"]}

    a, b = lots(expected), lots(observed)
    return {
        "cash_delta": expected["cash"] - observed["cash"],
        "positions": positions,
        "lots": [{"key": k, "replayed": a.get(k), "cached": b.get(k)}
                 for k in sorted(a.keys() | b.keys()) if not ledger.states_match(a.get(k), b.get(k))],
    }


def audit_book_projection(source, book, days):
    """Production fold comparison for one read-only source; all mutations are in memory."""
    days = sorted(set(days))
    full = ledger.projected_states_at_closes(source, book, days)
    cached = ledger.state(source, book)
    with ledger.projection_checkpoints():
        incremental = {}
        chunk = max(1, (len(days) + 2) // 3)
        for start in range(0, len(days), chunk):
            incremental.update(ledger.projected_states_at_closes(source, book, days[start:start+chunk]))
        repeated = ledger.projected_states_at_closes(source, book, days)

    with ledger.replay_connection(source, book, offline=True) as scratch:
        tables = {t for (t,) in scratch.execute("SHOW TABLES").fetchall()}
        sizes = {}
        for table in ("sim_fills", "sim_fill_details", "sim_fill_fees", "sim_dividends",
                      "sim_settlements", "sim_cash_events", "split_adjustments"):
            if table not in tables:
                continue
            sizes[table] = scratch.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            scratch.execute(f"CREATE TEMP TABLE reversed_input AS SELECT * FROM {table} ORDER BY rowid DESC")
            scratch.execute(f"DELETE FROM {table}")
            scratch.execute(f"INSERT INTO {table} SELECT * FROM reversed_input ORDER BY rowid")
            scratch.execute("DROP TABLE reversed_input")
        permuted = ledger.projected_states_at_closes(scratch, book, days)
        ledger.rebuild_state(scratch, [book], through=days[-1])
        rebuilt = ledger.state(scratch, book)
        ledger.rebuild_state(scratch, [book], through=days[-1])
        rerun = ledger.state(scratch, book)
    return {
        "closes": len(days), "last_close": str(days[-1]), "inputs": sizes,
        "incremental_mismatches": _different_states(full, incremental),
        "checkpoint_retry_mismatches": _different_states(full, repeated),
        "physical_permutation_mismatches": _different_states(full, permuted),
        "full_rebuild_differs": not ledger.states_match(full[days[-1]], rebuilt),
        "repeat_rebuild_differs": not ledger.states_match(rebuilt, rerun),
        "persisted_matches": ledger.states_match(full[days[-1]], cached),
        "persisted_differences": _latest_delta(full[days[-1]], cached),
    }


def test_book_fold_audit_permutations_include_sell_before_buy_and_fees(con, book):
    d1, d2 = SESSIONS[:2]
    con.executemany("INSERT INTO sim_fills VALUES (?,?,'AAA',?,?,?,?,?,0,0)", [
        (1, book, "buy", 1, d1, 9, 9),
        (3, book, "buy", 2, d2, 11, 11),
        (4, book, "sell", 1, d2, 11, 11),
    ])
    ledger._persist_fees(con, 1, FeeBreakdown("ibkr_pro_tiered_v1", commission=1, total_usd=1))
    ledger.rebuild_state(con, [book])
    original = ledger.state(con, book)
    report = audit_book_projection(con, book, [d1, d2])
    assert report["inputs"]["sim_fills"] == 3
    assert report["persisted_matches"] and ledger.state(con, book) == original
    assert not any(report[k] for k in ("incremental_mismatches", "checkpoint_retry_mismatches",
                   "physical_permutation_mismatches", "full_rebuild_differs", "repeat_rebuild_differs"))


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


def test_reordered_fill_details_rebuild_fifo_priority(con, book):
    d1, d2 = SESSIONS[:2]
    set_portfolio_account(con, book, engine="account")
    for oid, side, day, price, hour in [
        (1, "buy", d1, 10, 14), (2, "buy", d1, 20, 15), (3, "sell", d2, 30, 16),
    ]:
        con.execute("INSERT INTO sim_fills VALUES (?,?,'AAA',?,1,?,?,?,0,0)",
                    [oid, book, side, day, price, price])
        con.execute("INSERT INTO sim_fill_details (order_id,fill_ts) VALUES (?,?)",
                    [oid, datetime.combine(day, datetime.min.time()).replace(hour=hour)])
    with ledger.projection_checkpoints():
        initial = ledger.projected_states_at_closes(con, book, [d2])[d2]
        # Offline restore/rebuild of the detail table: same IDs, different timing evidence.
        con.execute("UPDATE sim_fill_details SET fill_ts=fill_ts + INTERVAL 2 HOURS WHERE order_id=1")
        corrected = ledger.projected_states_at_closes(con, book, [d2])[d2]
    assert initial["lots"][0]["open_order_id"] == 2
    assert corrected == ledger.projected_state(con, book, through=d2)
    assert corrected["lots"][0]["open_order_id"] == 1


def test_rewinding_to_shorter_prefix_rebuilds_state(con, book):
    d1, d2 = SESSIONS[:2]
    con.execute("INSERT INTO sim_fills VALUES (1,?,'AAA','buy',2,?,10,10,0,0)", [book, d1])
    con.execute("INSERT INTO sim_fills VALUES (2,?,'BBB','buy',1,?,20,20,0,0)", [book, d2])
    with ledger.projection_checkpoints():
        ledger.projected_states_at_closes(con, book, [d2])
        initial = ledger.projected_states_at_closes(con, book, [d1])[d1]
    assert initial == ledger.projected_state(con, book, through=d1)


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
