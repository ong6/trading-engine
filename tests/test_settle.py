"""sim/settle.py — settling a dead position at owner-supplied terms."""
from datetime import date, datetime, time, timedelta, timezone

import pytest

from engine.lib.util import table_exists
from sim import league, ledger, portfolio, settle
from sim.schema import INITIAL_CASH, set_portfolio_account
from tests.conftest import SESSIONS, insert_bars

D1, D2, D3, D4, D5 = (date(2024, 6, 3), date(2024, 6, 4), date(2024, 6, 5),
                      date(2024, 6, 6), date(2024, 6, 7))
SRC = "https://example.com/deal-close-press-release"


def _book(con, pf_id="b"):
    con.execute("INSERT INTO portfolios (id, name, strategy, created, active, cash) "
                "VALUES (?, ?, 'x', ?, TRUE, ?)", [pf_id, pf_id, D1, INITIAL_CASH])
    return pf_id


def _fill(con, pf, tk, side, qty, px, d, oid):
    con.execute("INSERT INTO sim_orders (id, portfolio_id, ticker, side, qty, "
                "signal_date, status) VALUES (?, ?, ?, ?, ?, ?, 'filled')",
                [oid, pf, tk, side, qty, d])
    con.execute("INSERT INTO sim_fills (order_id, portfolio_id, ticker, side, qty, "
                "fill_date, open_px, fill_px, slippage_bps, cost_bps) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 10, 10)",
                [oid, pf, tk, side, qty, d, px, px])
    portfolio.apply_fill(con, {"portfolio_id": pf, "ticker": tk, "side": side,
                               "qty": qty, "fill_px": px})


def _pending(con, pf, tk, side, qty, d, oid):
    con.execute("INSERT INTO sim_orders (id, portfolio_id, ticker, side, qty, "
                "signal_date, status) VALUES (?, ?, ?, ?, ?, ?, 'pending')",
                [oid, pf, tk, side, qty, d])


def _dead_name(con, tk="EA", last=D2):
    """Real bars through `last`, then two zero-volume phantom bars (yfinance style)."""
    insert_bars(con, tk, [D1, last], open_=200.0, close=209.7, volume=5_000_000)
    insert_bars(con, tk, [D3, D4], open_=209.7, close=209.7, volume=0)


def _terms(**kw):
    base = dict(ticker="EA", kind="cash", price=209.70, effective=D3, source=SRC)
    base.update(kw)
    return settle.Terms(**base)


def _state(con, pf):
    return portfolio.get_cash(con, pf), portfolio.get_positions(con, pf)


# cash --------------------------------------------------------------------------
def test_announced_terms_cannot_move_legacy_cash_before_effective_date(con):
    book = _book(con)
    _dead_name(con)
    _fill(con, book, "EA", "buy", 1, 200, D1, 1)
    before = _state(con, book)
    # UTC has rolled to June 5 but New York is still on June 4.
    with pytest.raises(settle.SettlementRefused, match="not yet effective"):
        settle.settle(con, _terms(), apply=True, now=datetime(2024, 6, 5, 0, 1))
    assert _state(con, book) == before
    assert not table_exists(con, "sim_settlements")


def test_unclosed_account_settlement_refuses_before_changing_any_book(con):
    from tests.test_accounts_settle import _historical_fill

    _dead_name(con)
    league_id, account = _book(con, "a"), _book(con, "b")
    set_portfolio_account(con, account, engine="account", account_type="margin", status="active")
    _fill(con, league_id, "EA", "buy", 1, 200, D1, 1)
    _historical_fill(con, account, "EA", "buy", 1, 200, D1, 2)
    before = [_state(con, book) for book in (league_id, account)]
    with pytest.raises(settle.SettlementRefused, match="session has not closed"):
        settle.settle(con, _terms(), apply=True, now=datetime(2024, 6, 5, 19, 59))
    assert [_state(con, book) for book in (league_id, account)] == before
    assert not table_exists(con, "sim_settlements")


def test_cash_settle_credits_and_zeroes(con):
    pf = _book(con)
    _dead_name(con)
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    cash0 = portfolio.get_cash(con, pf)

    plans = settle.settle(con, _terms(), apply=False)          # dry run
    assert plans[0].cash_after == pytest.approx(cash0 + 2097.0)
    assert portfolio.get_cash(con, pf) == cash0                 # nothing written
    assert not table_exists(con, "sim_settlements")

    settle.settle(con, _terms(), apply=True)
    cash, pos = _state(con, pf)
    assert cash == pytest.approx(cash0 + 10 * 209.70)
    assert "EA" not in pos
    row = con.execute("SELECT portfolio_id, ticker, kind, qty, price, effective, source "
                      "FROM sim_settlements").fetchone()
    assert row == (pf, "EA", "cash", 10.0, 209.70, D3, SRC)


def test_settles_every_active_holder_not_inactive_or_nonholder(con):
    a, b, c = _book(con, "a"), _book(con, "b"), _book(con, "c")
    con.execute("UPDATE portfolios SET active = FALSE WHERE id = 'c'")
    _dead_name(con)
    _fill(con, a, "EA", "buy", 10, 200.0, D1, 1)
    _fill(con, c, "EA", "buy", 5, 200.0, D1, 2)
    plans = settle.settle(con, _terms(), apply=True)
    assert [p.portfolio_id for p in plans] == ["a"]
    assert portfolio.get_positions(con, c)["EA"]["qty"] == 5
    assert portfolio.get_cash(con, b) == INITIAL_CASH


def test_worthless_zeroes_without_cash(con):
    pf = _book(con)
    _dead_name(con, "FBRX")
    _fill(con, pf, "FBRX", "buy", 100, 200.0, D1, 1)
    cash0 = portfolio.get_cash(con, pf)
    settle.settle(con, _terms(ticker="FBRX", kind="worthless", price=0.0), apply=True)
    assert portfolio.get_cash(con, pf) == cash0
    assert "FBRX" not in portfolio.get_positions(con, pf)


def test_apply_cancels_matching_pending_orders_and_audits(con):
    pf = _book(con)
    other = _book(con, "other")
    _dead_name(con)
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    _pending(con, pf, "EA", "sell", 10, D2, 2)
    _pending(con, pf, "SPY", "buy", 1, D2, 3)
    _pending(con, other, "EA", "buy", 1, D2, 4)

    plans = settle.settle(
        con, _terms(), apply=True, now=datetime(2024, 6, 8, 12, 0, 0))

    assert plans[0].pending_order_ids == [2]
    assert con.execute(
        "SELECT id, status, reject_reason FROM sim_orders ORDER BY id"
    ).fetchall() == [
        (1, "filled", None),
        (2, "cancelled", "cancelled by settlement effective 2024-06-05"),
        (3, "pending", None),
        (4, "pending", None),
    ]
    action, payload = con.execute(
        "SELECT action, payload FROM audit_log ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    assert action == "settlement_applied"
    assert '"cancelled_order_ids": [2]' in payload


def test_apply_keeps_linked_discretionary_ticket_consistent(con):
    pf = _book(con)
    _dead_name(con)
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    _pending(con, pf, "EA", "sell", 10, D2, 2)
    con.execute(
        "INSERT INTO disc_tickets (id, ticker, side, qty, status, order_id, created_at) "
        "VALUES (1, 'EA', 'sell', 10, 'submitted', 2, ?)",
        [datetime(2024, 6, 4, 12, 0, 0)],
    )

    settle.settle(con, _terms(), apply=True)

    assert con.execute("SELECT status FROM disc_tickets WHERE id = 1").fetchone()[0] == (
        "cancelled"
    )


def test_dry_run_reports_pending_orders_without_mutating(con):
    pf = _book(con)
    _dead_name(con)
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    _pending(con, pf, "EA", "sell", 10, D2, 2)

    plans = settle.settle(con, _terms(), apply=False)

    assert plans[0].pending_order_ids == [2]
    assert "pending order(s) 2: would cancel" in settle._render(
        _terms(), plans, applied=False)
    assert con.execute("SELECT status FROM sim_orders WHERE id = 2").fetchone()[0] == "pending"


def test_reconcile_cancels_only_orders_present_by_settlement_booking(con):
    pf = _book(con)
    _dead_name(con)
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    booked = datetime(2024, 6, 5, 12, 0, 0)
    settle.settle(con, _terms(), apply=True, now=booked)
    _pending(con, pf, "EA", "sell", 10, D2, 2)
    _pending(con, pf, "EA", "buy", 10, D4, 3)
    _pending(con, pf, "EA", "buy", 10, D3, 4)
    con.execute(
        "INSERT INTO disc_tickets (id, ticker, side, qty, status, order_id, created_at) "
        "VALUES (1, 'EA', 'sell', 10, 'submitted', 2, ?)",
        [datetime(2024, 6, 4, 12, 0, 0)],
    )

    plans = settle.reconcile_settled_pending_orders(con, apply=False)
    assert [p.order_id for p in plans] == [2]
    assert con.execute("SELECT status FROM sim_orders WHERE id = 2").fetchone()[0] == "pending"

    applied = settle.reconcile_settled_pending_orders(
        con, apply=True, now=datetime(2024, 6, 8, 12, 0, 0))
    assert [p.order_id for p in applied] == [2]
    assert con.execute(
        "SELECT id, status, reject_reason FROM sim_orders WHERE id IN (2, 3, 4) ORDER BY id"
    ).fetchall() == [
        (2, "cancelled", "cancelled by booked settlement effective 2024-06-05"),
        (3, "pending", None),
        (4, "pending", None),
    ]
    action, payload = con.execute(
        "SELECT action, payload FROM audit_log ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    assert action == "settlement_pending_orders_reconciled"
    assert '"order_ids": [2]' in payload
    assert con.execute("SELECT status FROM disc_tickets WHERE id = 1").fetchone()[0] == (
        "cancelled"
    )


def test_rebuild_does_not_cancel_order_created_after_settlement(con):
    pf = _book(con)
    _dead_name(con)
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    settle.settle(con, _terms(), apply=True,
                  now=datetime(2024, 6, 5, 12, 0, 0))
    _pending(con, pf, "EA", "buy", 1, D4, 2)

    portfolio.rebuild_state(con)

    assert con.execute("SELECT status FROM sim_orders WHERE id = 2").fetchone()[0] == "pending"


# rebuild -----------------------------------------------------------------------
def test_rebuild_state_reproduces_settlement(con):
    pf = _book(con)
    _dead_name(con)
    insert_bars(con, "SPY", [D1, D2, D3, D4, D5])
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    _fill(con, pf, "SPY", "buy", 20, 100.0, D2, 2)
    settle.settle(con, _terms(), apply=True)
    _fill(con, pf, "SPY", "buy", 5, 100.0, D4, 3)     # a fill after the settlement
    live = _state(con, pf)
    portfolio.rebuild_state(con)
    assert _state(con, pf) == live
    assert live[0] == pytest.approx(INITIAL_CASH - 2000 - 2000 + 2097 - 500)


def test_rerun_cleanup_and_rebuild_keep_settlement(con, capsys):
    pf = _book(con)
    _dead_name(con)
    insert_bars(con, "SPY", [D1, D2, D3, D4, D5])
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    settle.settle(con, _terms(), apply=True)
    con.execute("INSERT INTO sim_equity (portfolio_id, date, equity, cash) "
                "VALUES (?, ?, 1, 1)", [pf, D3])
    live = _state(con, pf)
    league.rerun_cleanup(con, D3)                     # d == effective
    assert _state(con, pf) == live
    assert con.execute("SELECT COUNT(*) FROM sim_settlements").fetchone()[0] == 1
    assert "WARN" not in capsys.readouterr().out


def test_settled_name_leaves_stale_marks_table(con):
    pf = _book(con)
    _dead_name(con)
    insert_bars(con, "SPY", [D1, D2, D3, D4, D5])
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    stale_sql = ("SELECT p.ticker FROM sim_positions p JOIN prices pr ON pr.ticker = p.ticker "
                 "WHERE p.qty > 0 GROUP BY p.ticker "
                 "HAVING MAX(pr.date) FILTER (WHERE pr.volume > 0) < ?")
    assert con.execute(stale_sql, [D5]).fetchall() == [("EA",)]
    settle.settle(con, _terms(), apply=True)
    assert con.execute(stale_sql, [D5]).fetchall() == []
    # and the live report: EA is gone from the stale section
    portfolio.mark_to_market(con, pf, D5)
    md = league.write_reports(con, D5, __import__("pathlib").Path(
        __import__("tempfile").mkdtemp())).read_text()
    assert "Stale marks" not in md


def test_league_stale_marks_exclude_inactive_books(con, monkeypatch):
    active = _book(con, "active")
    inactive = _book(con, "inactive")
    con.execute("UPDATE portfolios SET active = FALSE WHERE id = ?", [inactive])
    _dead_name(con)
    _fill(con, active, "EA", "buy", 10, 200.0, D1, 1)
    _fill(con, inactive, "EA", "buy", 5, 200.0, D1, 2)
    portfolio.mark_to_market(con, active, D5)

    settle.settle(con, _terms(portfolios=(active,)), apply=True)
    atomic_paths = []
    real_atomic_write = league.resources.write_text_atomic

    def recording_atomic_write(path, text):
        atomic_paths.append(path)
        real_atomic_write(path, text)

    monkeypatch.setattr(league.resources, "write_text_atomic", recording_atomic_write)
    data_dir = __import__("pathlib").Path(__import__("tempfile").mkdtemp())
    md_path = league.write_reports(con, D5, data_dir)
    md = md_path.read_text()

    assert "Stale marks" not in md
    assert atomic_paths == [md_path, data_dir / "reports" / "league.csv"]


def test_equity_history_before_effective_untouched(con):
    pf = _book(con)
    _dead_name(con)
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    portfolio.mark_to_market(con, pf, D2)
    before = con.execute("SELECT * FROM sim_equity ORDER BY date").fetchall()
    settle.settle(con, _terms(), apply=True)
    assert con.execute("SELECT * FROM sim_equity ORDER BY date").fetchall() == before
    assert con.execute("SELECT COUNT(*) FROM prices WHERE ticker = 'EA'").fetchone()[0] == 4


# refusals ----------------------------------------------------------------------
def test_refuses_live_ticker(con):
    pf = _book(con)
    insert_bars(con, "EA", [D1, D2, D3, D4], close=209.7, volume=1_000)   # still trading
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    with pytest.raises(settle.SettlementRefused, match="traded on/after"):
        settle.settle(con, _terms(effective=D3), apply=True)
    assert portfolio.get_positions(con, pf)["EA"]["qty"] == 10
    assert not table_exists(con, "sim_settlements")


def test_refuses_without_source(con):
    pf = _book(con)
    _dead_name(con)
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    for src in ("", "   "):
        with pytest.raises(settle.SettlementRefused, match="--source is required"):
            settle.settle(con, _terms(source=src), apply=True)


def test_refuses_bad_shapes(con):
    pf = _book(con)
    _dead_name(con)
    _fill(con, pf, "EA", "buy", 10, 200.0, D1, 1)
    with pytest.raises(settle.SettlementRefused):
        settle.settle(con, _terms(kind="cash", price=0.0))
    with pytest.raises(settle.SettlementRefused):
        settle.settle(con, _terms(kind="worthless", price=1.0))
    with pytest.raises(settle.SettlementRefused, match="no real bar"):
        settle.settle(con, _terms(kind="stock", price=0.0, into_ticker="NOPX", ratio=0.5))
    with pytest.raises(settle.SettlementRefused, match="no active book"):
        settle.settle(con, _terms(ticker="TALK"))


# stock -------------------------------------------------------------------------
def test_stock_conversion_produces_acquirer_position(con):
    pf = _book(con)
    _dead_name(con, "TALK")
    insert_bars(con, "ACQ", [D1, D2, D3, D4, D5], close=50.0)
    _fill(con, pf, "TALK", "buy", 10, 200.0, D1, 1)
    cash0 = portfolio.get_cash(con, pf)
    settle.settle(con, _terms(ticker="TALK", kind="stock", price=0.0,
                              into_ticker="ACQ", ratio=4.0), apply=True)
    cash, pos = _state(con, pf)
    assert cash == cash0                                  # pure swap, no cash leg
    assert "TALK" not in pos
    assert pos["ACQ"]["qty"] == pytest.approx(40.0)
    assert pos["ACQ"]["avg_cost"] == pytest.approx(50.0)  # 200 / 4: basis carried
    live = _state(con, pf)
    portfolio.rebuild_state(con)
    assert _state(con, pf) == live


def test_stock_conversion_merges_into_existing_acquirer_lot(con):
    pf = _book(con)
    _dead_name(con, "TALK")
    insert_bars(con, "ACQ", [D1, D2, D3, D4, D5], close=50.0)
    _fill(con, pf, "TALK", "buy", 10, 200.0, D1, 1)
    _fill(con, pf, "ACQ", "buy", 40, 60.0, D1, 2)
    settle.settle(con, _terms(ticker="TALK", kind="stock", price=1.0,   # $1/sh cash leg
                              into_ticker="ACQ", ratio=4.0), apply=True)
    pos = portfolio.get_positions(con, pf)
    assert pos["ACQ"]["qty"] == pytest.approx(80.0)
    assert pos["ACQ"]["avg_cost"] == pytest.approx((40 * 60 + 40 * 50) / 80)
    assert portfolio.get_cash(con, pf) == pytest.approx(INITIAL_CASH - 2000 - 2400 + 10)


@pytest.mark.parametrize(("kind", "price", "expected_cash"), [
    ("cash", 209.70, INITIAL_CASH + 2_000 - 2_097),
    ("worthless", 0.0, INITIAL_CASH + 2_000),
])
def test_short_cash_and_worthless_settlements_are_signed_and_replay(
    con, kind, price, expected_cash,
):
    pf = _book(con)
    set_portfolio_account(con, pf, engine="account", account_type="margin", status="active")
    _dead_name(con)
    ledger.apply_fill(con, {
        "order_id": 1, "portfolio_id": pf, "ticker": "EA", "side": "short",
        "qty": 10, "fill_px": 200, "fill_date": D1,
    })
    con.execute(
        "INSERT INTO sim_fills VALUES (1,?,'EA','short',10,?,200,200,0,0)", [pf, D1]
    )
    con.execute(
        "INSERT INTO sim_fill_details (order_id,fill_ts,fill_kind,price_source,multiplier) "
        "VALUES (1,'2024-06-03 13:30:00','open_auction','prices',1)"
    )

    settle.settle(con, _terms(kind=kind, price=price), apply=True)

    assert portfolio.get_cash(con, pf) == pytest.approx(expected_cash)
    assert "EA" not in portfolio.get_positions(con, pf)
    live = _state(con, pf)
    portfolio.rebuild_state(con)
    assert _state(con, pf) == live


def test_short_stock_conversion_creates_short_acquirer_lots_and_replays(con):
    pf = _book(con)
    set_portfolio_account(con, pf, engine="account", account_type="margin", status="active")
    _dead_name(con, "TALK")
    insert_bars(con, "ACQ", [D1, D2, D3, D4, D5], close=50)
    con.execute('UPDATE prices SET fetched_at=CAST(date AS TIMESTAMP)')
    ledger.apply_fill(con, {
        "order_id": 1, "portfolio_id": pf, "ticker": "TALK", "side": "short",
        "qty": 10, "fill_px": 200, "fill_date": D1,
    })
    con.execute(
        "INSERT INTO sim_fills VALUES (1,?,'TALK','short',10,?,200,200,0,0)", [pf, D1]
    )
    con.execute(
        "INSERT INTO sim_fill_details (order_id,fill_ts,fill_kind,price_source,multiplier) "
        "VALUES (1,'2024-06-03 13:30:00','open_auction','prices',1)"
    )

    settle.settle(
        con,
        _terms(ticker="TALK", kind="stock", price=0, into_ticker="ACQ", ratio=4),
        apply=True,
    )

    assert portfolio.get_positions(con, pf)["ACQ"]["qty"] == pytest.approx(-40)
    assert con.execute(
        "SELECT SUM(qty) FROM sim_position_lots WHERE portfolio_id=? AND instrument_id='ACQ'",
        [pf],
    ).fetchone() == (pytest.approx(-40),)
    live = _state(con, pf)
    portfolio.rebuild_state(con)
    assert _state(con, pf) == live


@pytest.mark.parametrize("side,sign", [("buy", 1), ("short", -1)])
def test_sourced_symbol_conversion_preserves_signed_entitlement_and_cancels_old_order(
    con, side, sign,
):
    from engine.lib import db
    from tests.test_accounts_settle import _historical_fill, _order

    pf = _book(con)
    set_portfolio_account(con, pf, engine="account", account_type="margin", status="active")
    _dead_name(con, "OLD")
    # A converted short needs an already observable mark for opening borrow.
    insert_bars(con, "NEW", [D2, D3] if sign < 0 else [D3], open_=200, close=200)
    _historical_fill(con, pf, "OLD", side, 2.75, 200, D1, 90)
    pending = _order(con, pf, "OLD", "sell" if sign == 1 else "cover", 1.25, "moo",
                     datetime(2024, 6, 5, 21, tzinfo=timezone.utc), signal_date=D4)
    db.init_actions_schema(con)
    con.execute("INSERT INTO corporate_actions VALUES ('OLD',?,'dividend',3,'fixture',?)",
                [D3, datetime(2024, 6, 5, 20)])
    now = datetime(2024, 6, 5, 22, tzinfo=timezone.utc)
    terms = _terms(ticker="OLD", kind="stock", into_ticker="NEW", ratio=1.0, price=0.0)
    settle.settle(con, terms, apply=True, now=now)

    assert portfolio.get_positions(con, pf) == {"NEW": {"qty": 2.75 * sign, "avg_cost": 200}}
    assert con.execute("SELECT qty,dps,amount FROM sim_dividends").fetchall() == [
        (2.75 * sign, 3, 8.25 * sign)]
    financing = con.execute("SELECT coalesce(sum(amount),0) FROM sim_cash_events "
                            "WHERE kind IN ('borrow_fee','margin_interest')").fetchone()[0]
    assert portfolio.get_cash(con, pf) == pytest.approx(INITIAL_CASH - 541.75 * sign + financing)
    assert con.execute("SELECT instrument_id,qty,avg_px FROM sim_position_lots").fetchall() == [
        ("NEW", 2.75 * sign, 200)]
    assert con.execute("SELECT o.status,d.state FROM sim_orders o JOIN sim_order_details d "
                       "ON d.order_id=o.id WHERE id=?", [pending]).fetchone() == (
                           "cancelled", "cancelled")
    before = _state(con, pf)
    portfolio.rebuild_state(con)
    assert _state(con, pf) == before


def test_newly_issued_short_successor_without_opening_mark_fails_closed(con):
    from engine.accounts import service
    from engine.lib import db
    from tests.test_accounts_settle import _historical_fill

    pf = _book(con)
    set_portfolio_account(con, pf, engine="account", account_type="margin", status="active")
    _dead_name(con, "OLD")
    insert_bars(con, "NEW", [D3], open_=200, close=200)
    _historical_fill(con, pf, "OLD", "short", 2.75, 200, D1, 90)
    before = _state(con, pf)
    with pytest.raises(service.VerificationError) as failure, db.transaction(con):
        settle.settle(con, _terms(ticker="OLD", kind="stock", into_ticker="NEW", ratio=1, price=0),
                      apply=True, now=datetime(2024, 6, 5, 22, tzinfo=timezone.utc))
    assert "no price ever observed" in str(failure.value.__cause__)
    assert _state(con, pf) == before
    assert not table_exists(con, "sim_settlements")


@pytest.mark.parametrize("old_side,new_side", [("buy", "short"), ("short", "buy")])
def test_conversion_cannot_create_offsetting_lots_hidden_by_net_position(con, old_side, new_side):
    from tests.test_accounts_settle import _historical_fill

    pf = _book(con)
    set_portfolio_account(con, pf, engine="account", account_type="margin", status="active")
    _dead_name(con, "OLD")
    insert_bars(con, "NEW", [D1, D3], open_=60, close=60)
    _historical_fill(con, pf, "OLD", old_side, 10.5, 200, D1, 90)
    _historical_fill(con, pf, "NEW", new_side, 10.5, 60, D1, 91)
    _pending(con, pf, "OLD", "sell" if old_side == "buy" else "cover", 1, D2, 1)
    before = ledger.state(con, pf)
    with pytest.raises(settle.SettlementRefused, match="opposite"):
        settle.settle(con, _terms(ticker="OLD", kind="stock", into_ticker="NEW", ratio=1, price=1),
                      apply=True, now=datetime(2024, 6, 5, 22, tzinfo=timezone.utc))
    assert ledger.state(con, pf) == before
    assert con.execute("SELECT status FROM sim_orders").fetchone() == ("pending",)
    assert not table_exists(con, "sim_settlements")


def test_spinoff_cannot_be_booked_as_a_symbol_conversion(con):
    holder = _book(con)
    _fill(con, holder, "PARENT", "buy", 2.75, 100, D1, 1)
    insert_bars(con, "PARENT", [D1, D3], open_=100, close=100)
    insert_bars(con, "CHILD", [D3], open_=20, close=20)
    _pending(con, holder, "PARENT", "sell", 1.5, D2, 2)
    before = _state(con, holder)
    with pytest.raises(settle.SettlementRefused, match="still prints"):
        settle.settle(con, _terms(ticker="PARENT", kind="stock", price=0, into_ticker="CHILD",
                                  ratio=0.25), apply=True)
    assert _state(con, holder) == before
    assert con.execute("SELECT status FROM sim_orders WHERE id=2").fetchone() == ("pending",)


# CLI ---------------------------------------------------------------------------
def test_cli_dry_run_is_read_only_and_apply_writes(tmp_path, capsys):
    import duckdb

    from engine.lib import db
    from sim.schema import init_sim_schema
    from tests.conftest import PRICES_DDL
    path = str(tmp_path / "t.duckdb")
    c = db.connect(path)
    c.execute(PRICES_DDL)
    init_sim_schema(c)
    pf = _book(c)
    _dead_name(c)
    _fill(c, pf, "EA", "buy", 10, 200.0, D1, 1)
    c.close()
    argv = ["--db", path, "--ticker", "EA", "--kind", "cash", "--price", "209.70",
            "--effective", D3.isoformat(), "--source", SRC]
    assert settle.main(argv) == 0
    assert "DRY RUN" in capsys.readouterr().out
    c = duckdb.connect(path, read_only=True)
    assert not table_exists(c, "sim_settlements")
    c.close()
    assert settle.main(argv + ["--apply"]) == 0
    assert "APPLIED" in capsys.readouterr().out
    c = duckdb.connect(path, read_only=True)
    assert c.execute("SELECT qty FROM sim_settlements").fetchone()[0] == 10.0
    assert c.execute("SELECT cash FROM portfolios").fetchone()[0] == pytest.approx(
        INITIAL_CASH - 2000 + 2097)
    c.close()
    assert settle.main(argv + ["--apply"]) == 2           # nothing left to settle
    assert "REFUSED" in capsys.readouterr().out


# delisting close-out (owner decision 2026-10-15) --------------------------------
WBD_QTY = 42.92221828802175


def delisted_name(con, tk="WBD", *, last=9, dropped=12, through=20):
    """WBD 2026-10 on SESSIONS: traded through SESSIONS[last] (close 30.94), a
    zero-open 40-share quote the next session, then nothing; the exchange
    directory lists it before SESSIONS[dropped] and not from then on."""
    insert_bars(con, tk, SESSIONS[:last + 1], open_=30.9, close=30.94, high=31.0,
                low=30.8, volume=50_000_000)
    con.execute("INSERT INTO prices (ticker, date, open, high, low, close, volume) "
                "VALUES (?, ?, 0, 30.99, 30.94, 30.95, 40)", [tk, SESSIONS[last + 1]])
    if not con.execute("SELECT COUNT(*) FROM prices WHERE ticker = 'SPY'").fetchone()[0]:
        insert_bars(con, "SPY", SESSIONS[:through + 1], open_=100, close=100,
                    high=101, low=99)
    con.execute("CREATE TABLE IF NOT EXISTS universe_snapshot "
                "(snapshot_date DATE, ticker VARCHAR, active BOOLEAN)")
    con.executemany("INSERT INTO universe_snapshot VALUES (?, ?, ?)",
                    [(day, tk, i < dropped) for i, day in enumerate(SESSIONS[:through + 1])])


def _league_book(con, pf_id="high_52wk", qty=WBD_QTY, *, oid=1, active=True):
    con.execute("INSERT INTO portfolios (id, name, strategy, config, created, active, "
                "cash, initial_cash, execution_profile) VALUES "
                "(?, ?, 'agent_only_policy', '{}', ?, ?, ?, ?, 'baseline_v1')",
                [pf_id, pf_id, SESSIONS[0], active, INITIAL_CASH, INITIAL_CASH])
    _fill(con, pf_id, "WBD", "buy", qty, 30.0, SESSIONS[0], oid)
    return pf_id


def test_league_closes_out_a_dropped_name_at_its_last_traded_close(con, tmp_path):
    pf = _league_book(con)
    delisted_name(con)
    cash0 = portfolio.get_cash(con, pf)
    day = SESSIONS[14]                                  # five sessions without a trade

    assert league.step(con, day, tmp_path, rerun=False, verbose=False,
                       no_accounts=True) == 0

    assert "WBD" not in portfolio.get_positions(con, pf)
    assert portfolio.get_cash(con, pf) == pytest.approx(cash0 + WBD_QTY * 30.94)
    kind, qty, price, effective, source = con.execute(
        "SELECT kind, qty, price, effective, source FROM sim_settlements").fetchone()
    assert (kind, effective) == ("cash", SESSIONS[10])
    assert (qty, price) == (pytest.approx(WBD_QTY), pytest.approx(30.94))
    assert source.startswith("delisting close-out:")
    assert con.execute("SELECT equity FROM sim_equity WHERE portfolio_id = ? AND date = ?",
                       [pf, day]).fetchone() == (pytest.approx(cash0 + WBD_QTY * 30.94),)
    assert "Stale marks" not in (tmp_path / "reports" / "league.md").read_text()
    live = _state(con, pf)
    portfolio.rebuild_state(con)
    assert _state(con, pf) == live


def test_close_out_waits_for_five_silent_sessions(con, tmp_path):
    pf = _league_book(con)
    delisted_name(con)

    assert league.step(con, SESSIONS[13], tmp_path, rerun=False, verbose=False,
                       no_accounts=True) == 0

    assert portfolio.get_positions(con, pf)["WBD"]["qty"] == pytest.approx(WBD_QTY)
    assert "Stale marks" in (tmp_path / "reports" / "league.md").read_text()


def test_name_dropped_while_still_trading_is_never_closed_out(con):
    pf = _league_book(con)
    delisted_name(con, dropped=8)                       # BURU/ISSC pattern

    assert settle.close_out_delisted(con, SESSIONS[20], [pf]) == []
    assert portfolio.get_positions(con, pf)["WBD"]["qty"] == pytest.approx(WBD_QTY)


def test_sourced_settlement_terms_are_reused_and_retired_books_frozen(con):
    holder = _league_book(con)
    retired = _league_book(con, "news_gated_momo", 7.0, oid=2, active=False)
    _pending(con, holder, "WBD", "sell", WBD_QTY, SESSIONS[9], 3)
    delisted_name(con)
    settle.ensure_table(con)
    con.execute("INSERT INTO sim_settlements VALUES ('low_vol', 'WBD', 'cash', 5, 31.0, "
                "NULL, NULL, ?, ?, NULL, ?)", [SESSIONS[11], SRC, datetime(2024, 6, 20)])
    cash0 = portfolio.get_cash(con, holder)

    booked = settle.close_out_delisted(con, SESSIONS[14], [holder, retired])

    assert [(t.ticker, t.price, t.effective, t.source) for t, _ in booked] == [
        ("WBD", 31.0, SESSIONS[11], SRC)]
    assert portfolio.get_cash(con, holder) == pytest.approx(cash0 + WBD_QTY * 31.0)
    assert portfolio.get_positions(con, retired)["WBD"]["qty"] == 7.0
    assert con.execute("SELECT status FROM sim_orders WHERE id = 3").fetchone() == (
        "cancelled",)
    assert settle.close_out_delisted(con, SESSIONS[15], [holder, retired]) == []


@pytest.mark.parametrize("effective_offset,receipt_delta,price", [
    (11, 0, 31.0), (11, 1, 30.94), (15, -1, 30.94), (11, None, 30.94),
])
def test_automatic_terms_need_both_effective_date_and_observed_booking(
    con, effective_offset, receipt_delta, price,
):
    holder = _league_book(con, qty=0.75)
    delisted_name(con)
    settle.ensure_table(con)
    # Morning-after processing may know new facts, but not a future effective date
    # or a receipt a microsecond later than the run's authoritative clock.
    day = SESSIONS[14]
    now = datetime.combine(SESSIONS[15], time(11, 45), timezone.utc)
    stamp = None if receipt_delta is None else now + timedelta(microseconds=receipt_delta)
    con.execute("INSERT INTO sim_settlements VALUES ('source','WBD','cash',1,31,"
                "NULL,NULL,?,?,NULL,?)", [SESSIONS[effective_offset], SRC, stamp])
    cash = portfolio.get_cash(con, holder)
    [(terms, _)] = settle.close_out_delisted(con, day, [holder], now=now)
    assert terms.price == price
    assert portfolio.get_cash(con, holder) == pytest.approx(cash + 0.75 * price)


def test_date_only_delisting_cannot_see_a_later_booked_receipt(con):
    holder = _league_book(con, qty=1.25)
    delisted_name(con)
    day = SESSIONS[14]
    settle.ensure_table(con)
    con.execute("INSERT INTO sim_settlements VALUES ('source','WBD','cash',1,31,"
                "NULL,NULL,?,?,NULL,?)",
                [SESSIONS[10], SRC, datetime.combine(SESSIONS[15], time(16))])
    [terms] = settle.delisting_terms(con, day, [holder])
    assert terms.price == 30.94


@pytest.mark.parametrize("future_symbol", ["WBD", "NEW"])
def test_automatic_delisting_uses_evidence_only_through_detection_session(con, future_symbol):
    holder = _league_book(con, qty=1.25)
    delisted_name(con)
    day = SESSIONS[14]
    insert_bars(con, future_symbol, [SESSIONS[15]], open_=50, close=50)
    if future_symbol == "NEW":
        settle.ensure_table(con)
        con.execute("INSERT INTO sim_settlements VALUES "
                    "('source','WBD','stock',1,0,'NEW',1,?,?,NULL,?)",
                    [SESSIONS[11], SRC, datetime.combine(day, time(14))])
    cash = portfolio.get_cash(con, holder)
    bookings = settle.close_out_delisted(con, day, [holder],
                                          now=datetime.combine(day, time(22), timezone.utc))
    if future_symbol == "NEW":
        # The acquirer is not yet markable. Keep the holding rather than inventing a price.
        assert bookings == []
        assert portfolio.get_positions(con, holder)["WBD"]["qty"] == 1.25
        assert portfolio.get_cash(con, holder) == cash
    else:
        assert len(bookings) == 1
        assert portfolio.get_cash(con, holder) == pytest.approx(cash + 1.25 * 30.94)


def test_halt_without_delisting_evidence_preserves_holding_and_order(con):
    holder = _league_book(con, qty=1.25)
    delisted_name(con, dropped=18)
    _pending(con, holder, "WBD", "sell", 0.75, SESSIONS[13], 2)
    before = _state(con, holder)
    assert settle.close_out_delisted(con, SESSIONS[14], [holder]) == []
    assert _state(con, holder) == before
    assert con.execute("SELECT status FROM sim_orders WHERE id=2").fetchone() == ("pending",)


@pytest.mark.parametrize("late_print", ["successor", "resumption"])
def test_unavailable_bar_on_detection_date_is_not_delisting_evidence(con, late_print):
    holder = _league_book(con, qty=1.25)
    delisted_name(con)
    day = SESSIONS[14]
    now = datetime.combine(day, time(22), timezone.utc)
    tk = "NEW" if late_print == "successor" else "WBD"
    insert_bars(con, tk, [day], open_=40, close=40)
    con.execute("UPDATE prices SET first_fetched_at=?,fetched_at=? WHERE ticker=? AND date=?",
                [now + timedelta(seconds=1), now + timedelta(seconds=1), tk, day])
    if late_print == "successor":
        settle.ensure_table(con)
        con.execute("INSERT INTO sim_settlements VALUES "
                    "('source','WBD','stock',1,0,'NEW',1,?,?,NULL,?)",
                    [SESSIONS[10], SRC, now])
    bookings = settle.close_out_delisted(con, day, [holder], now=now)
    if late_print == "successor":
        assert bookings == []
        assert portfolio.get_positions(con, holder)["WBD"]["qty"] == 1.25
    else:
        assert len(bookings) == 1 and bookings[0][0].price == 30.94


@pytest.mark.parametrize("values", [(31, 40), (40, 31), (31, 31)])
def test_disputed_simultaneous_receipts_never_choose_cash_by_row_order(con, values):
    holder = _league_book(con, qty=1.25)
    delisted_name(con)
    settle.ensure_table(con)
    day = SESSIONS[14]
    now = datetime.combine(day, time(22), timezone.utc)
    for i, price in enumerate(values):
        con.execute("INSERT INTO sim_settlements VALUES "
                    "(?,'WBD','cash',1,?,NULL,NULL,?,?,NULL,?)",
                    [f"source-{i}", price, SESSIONS[10], f"{SRC}-{i}", now])
    before = _state(con, holder)
    bookings = settle.close_out_delisted(con, day, [holder], now=now)
    if values[0] != values[1]:
        assert not bookings
        assert _state(con, holder) == before
    else:
        assert len(bookings) == 1 and bookings[0][0].price == 31


def test_never_traded_holding_is_left_carried(con):
    pf = _league_book(con)
    delisted_name(con)
    con.execute("DELETE FROM prices WHERE ticker = 'WBD'")

    assert settle.close_out_delisted(con, SESSIONS[20], [pf]) == []
    assert "WBD" in portfolio.get_positions(con, pf)


def test_zero_open_quote_does_not_block_owner_terms(con):
    pf = _league_book(con)
    delisted_name(con)

    settle.settle(con, _terms(ticker="WBD", price=31.0, effective=SESSIONS[10]), apply=True)

    assert "WBD" not in portfolio.get_positions(con, pf)


def test_delisting_and_owner_terms_key_on_the_trusted_bar_predicate(con, monkeypatch):
    # The money consumers share the same predicate for trading and settlement evidence.
    pf = _league_book(con)
    delisted_name(con)
    monkeypatch.setattr(settle, "TRUSTED_BAR_SQL", f"({settle.TRUSTED_BAR_SQL}) AND close > 31")

    assert settle.delistings(con, SESSIONS[20], ["WBD"]) == []      # it never traded
    assert settle.close_out_delisted(con, SESSIONS[20], [pf]) == []
    insert_bars(con, "ACQ", SESSIONS[10:12], open_=20, close=20, high=21, low=19)
    with pytest.raises(settle.SettlementRefused, match="no real bar"):
        settle.settle(con, _terms(ticker="WBD", kind="stock", price=0, into_ticker="ACQ",
                                  ratio=1.0, effective=SESSIONS[10]), apply=False)
