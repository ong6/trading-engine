"""Account session settlement across fills, fees, controls and late bars."""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from engine.accounts import service
from engine.accounts.settle import settle_session
from engine.lib import db
from sim import costs, ledger, shorts
from sim.schema import next_order_id, set_portfolio_account
from tests.conftest import SESSIONS, insert_bars

DAY = date(2026, 10, 12)
PRIOR = date(2026, 10, 9)
NEW_YORK = ZoneInfo("America/New_York")
SETTLED_AT = datetime(2026, 10, 13, 8, tzinfo=timezone.utc)


def _account(
    con, account_id, *, capital=50_000, rule="pdt_25k_legacy", allow_short=True,
    account_type="margin",
):
    con.execute(
        "INSERT INTO portfolios "
        "(id,name,strategy,config,created,active,cash,initial_cash,execution_profile) "
        "VALUES (?,?, 'none','{}',?,TRUE,?,?, 'baseline_v1')",
        [account_id, account_id, PRIOR, capital, capital],
    )
    set_portfolio_account(
        con,
        account_id,
        engine="account",
        cost_profile="ibkr_pro_tiered_v1",
        account_type=account_type,
        visibility="private",
        status="active",
        price_source="prices",
        day_trade_rule=rule,
        allow_short=allow_short,
        updated_at=datetime(2026, 10, 9, 20),
    )


def _order(
    con,
    account_id,
    ticker,
    side,
    qty,
    order_type,
    received,
    *,
    signal_date=DAY,
    limit_px=None,
    contingent_on=None,
    instrument_kind="stock",
    parent_order_id=None,
):
    order_id = next_order_id(con)
    con.execute(
        "INSERT INTO sim_orders VALUES (?,?,?,?,?,?,'pending',NULL)",
        [order_id, account_id, ticker, side, qty, signal_date],
    )
    con.execute(
        "INSERT INTO sim_order_details "
        "(order_id,instrument_id,instrument_kind,order_type,side,tif,limit_px,"
        "session_date,received_at,parent_order_id,contingent_on,state,state_at) "
        "VALUES (?,?,?,?,?,'day',?,?,?,?,?,'queued',?)",
        [order_id, ticker, instrument_kind, order_type, side, limit_px, signal_date,
         received, parent_order_id, contingent_on, received],
    )
    return order_id


def _daily(con, ticker, *, open_=100, close=100, mdv=100_000_000):
    history = [date(2026, 10, value) for value in (5, 6, 7, 8, 9)]
    insert_bars(con, ticker, history, open_=100, close=100, volume=mdv / 100)
    insert_bars(con, ticker, [DAY], open_=open_, close=close, volume=mdv / 100)
    con.execute(
        "UPDATE prices SET fetched_at='2026-10-12 21:00:00' WHERE ticker=?",
        [ticker],
    )


def _settle(con, day=DAY, **kwargs):
    kwargs.setdefault("settled_at", SETTLED_AT)
    return settle_session(con, day, **kwargs)


def _minute_table(con):
    con.execute(
        "CREATE TABLE IF NOT EXISTS intraday_prices (ticker VARCHAR,ts TIMESTAMP,"
        "interval VARCHAR,open DOUBLE,high DOUBLE,low DOUBLE,close DOUBLE,volume BIGINT,"
        "source VARCHAR,as_of DATE,PRIMARY KEY(ticker,ts,interval))"
    )


def test_nightly_fold_cannot_book_a_close_before_it_happens(con):
    _account(con, "auction")
    _daily(con, "XYZ", open_=80, close=90)
    # A provider can return a running daily candle while the market is open.
    con.execute("UPDATE prices SET first_fetched_at='2026-10-12 18:00:00',"
                "fetched_at='2026-10-12 18:00:00' WHERE date=?", [DAY])
    _order(con, "auction", "XYZ", "buy", 2.5, "moc",
           datetime(2026, 10, 12, 14, tzinfo=NEW_YORK))
    before = datetime(2026, 10, 12, 15, 59, 59, tzinfo=NEW_YORK)
    with pytest.raises(ValueError, match="session has not closed"):
        settle_session(con, DAY, settled_at=before)
    assert con.execute("SELECT status FROM sim_orders").fetchall() == [("pending",)]
    assert con.execute("SELECT count(*) FROM sim_equity WHERE date=?", [DAY]).fetchone() == (0,)
    assert con.execute("SELECT count(*) FROM sim_fills").fetchone() == (0,)
    assert con.execute("SELECT cash FROM portfolios").fetchone() == (50_000,)

    con.execute("UPDATE prices SET close=85,fetched_at='2026-10-12 20:00:00' WHERE date=?", [DAY])
    assert settle_session(con, DAY, settled_at=before.replace(hour=16, minute=0, second=0))[
        "filled"] == 1
    assert con.execute("SELECT reference_px FROM sim_fill_details").fetchall() == [(85,)]


def test_preclose_late_run_recovers_prior_order_without_marking_today(con):
    from engine.accounts.late import settle

    _account(con, "auction")
    _daily(con, "XYZ")
    for day in (PRIOR, DAY):
        _order(con, "auction", "XYZ", "buy", 1, "moc",
               datetime.combine(day, time(14), NEW_YORK),
               signal_date=day)
    before = datetime(2026, 10, 12, 15, 59, tzinfo=NEW_YORK)
    result = settle(con, session_date=PRIOR, settled_at=before)
    assert result["errors"] == {}
    assert con.execute("SELECT fill_date FROM sim_fills ORDER BY fill_date").fetchall() == [(PRIOR,)]
    assert con.execute("SELECT date FROM sim_equity ORDER BY date").fetchall() == [(PRIOR,)]
    assert con.execute("SELECT status FROM sim_orders ORDER BY id").fetchall() == [
        ("filled",), ("pending",)]


def test_unchanged_retry_preserves_receipts_but_records_reverted_marks(con):
    _account(con, "receipt")
    _daily(con, "XYZ")
    _order(con, "receipt", "XYZ", "buy", 2.5, "moo",
           datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK))
    tables = ("portfolios", "sim_orders", "sim_fills", "sim_fill_details", "sim_fill_fees",
              "sim_positions", "sim_position_lots", "sim_day_trades", "sim_dividends",
              "sim_cash_events", "sim_equity")

    def rows():
        return [con.execute(f"SELECT * FROM {t} ORDER BY ALL").fetchall() for t in tables]

    def receipts():
        return con.execute("SELECT * FROM account_events ORDER BY id").fetchall()

    assert _settle(con)["filled"] == 1
    initial, original_receipts = rows(), receipts()
    now = SETTLED_AT + timedelta(minutes=1)
    assert not _settle(con, settled_at=now)["errors"]
    assert (rows(), receipts()) == (initial, original_receipts)
    for close in (99, 100):
        now += timedelta(minutes=1)
        con.execute("UPDATE prices SET low=least(low,?),close=?,fetched_at=? "
                    "WHERE ticker='XYZ' AND date=?", [close, close, now, DAY])
        assert not _settle(con, late=True, settled_at=now)["errors"]
    corrected_receipts = receipts()
    assert corrected_receipts[:len(original_receipts)] == original_receipts
    assert [json.loads(row[3]) for row in corrected_receipts[len(original_receipts):]] == [
        {"date": DAY.isoformat(), "marks": {"XYZ": 99}},
        {"date": DAY.isoformat(), "marks": {"XYZ": 100}},
    ]
    assert not _settle(con, late=True, settled_at=now + timedelta(minutes=1))["errors"]
    assert (rows(), receipts()) == (initial, corrected_receipts)


def _historical_fill(con, account_id, ticker, side, qty, price, day, order_id):
    ledger.apply_fill(con, {
        "order_id": order_id, "portfolio_id": account_id, "ticker": ticker,
        "side": side, "qty": qty, "fill_px": price, "fill_date": day,
    })
    con.execute(
        "INSERT INTO sim_fills VALUES (?,?,?,?,?,?,?,?,0,0)",
        [order_id, account_id, ticker, side, qty, day, price, price],
    )
    con.execute(
        "INSERT INTO sim_fill_details (order_id,fill_ts,fill_kind,price_source,multiplier) "
        "VALUES (?,CAST(? AS TIMESTAMP),'open_auction','prices',1)",
        [order_id, f"{day.isoformat()} 13:30:00"],
    )


def test_every_fill_kind_charges_fee_and_cash(con):
    _account(con, "moo")
    _account(con, "moc")
    _account(con, "market")
    _account(con, "limit")
    for ticker in ("AAA", "BBB", "CCC", "DDD"):
        _daily(con, ticker)
    _minute_table(con)
    con.executemany(
        "INSERT INTO intraday_prices VALUES "
        "(?,'2026-10-12 14:18:00','1m',100,101,98,100,1000,'fixture',?)",
        [("CCC", DAY), ("DDD", DAY)],
    )
    moo = _order(con, "moo", "AAA", "buy", 2.5, "moo",
                 datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK))
    _historical_fill(con, "moc", "BBB", "buy", 2.5, 100, PRIOR, 90)
    moc = _order(con, "moc", "BBB", "sell", 2.5, "moc",
                 datetime(2026, 10, 12, 15, 49, tzinfo=NEW_YORK))
    market = _order(con, "market", "CCC", "buy", 2.5, "market",
                    datetime(2026, 10, 12, 10, 17, tzinfo=NEW_YORK))
    limit = _order(con, "limit", "DDD", "buy", 2.5, "limit",
                   datetime(2026, 10, 12, 10, 17, tzinfo=NEW_YORK), limit_px=99)
    cash_before = {
        account: con.execute("SELECT cash FROM portfolios WHERE id=?", [account]).fetchone()[0]
        for account in ("moo", "moc", "market", "limit")
    }

    result = _settle(con)

    assert result["filled"] == 4
    assert con.execute(
        "SELECT order_id,fill_kind FROM sim_fill_details WHERE order_id<>90 ORDER BY order_id"
    ).fetchall() == [
        (moo, "open_auction"), (moc, "close_auction"),
        (market, "intraday_bar"), (limit, "limit_touch"),
    ]
    fees = dict(con.execute(
        "SELECT order_id,total_usd FROM sim_fill_fees ORDER BY order_id"
    ).fetchall())
    assert all(fees[order_id] > 0 for order_id in (moo, moc, market, limit))
    assert con.execute("SELECT cash FROM portfolios WHERE id='moo'").fetchone()[0] == (
        pytest.approx(cash_before["moo"] - 2.5 * con.execute(
            "SELECT fill_px FROM sim_fills WHERE order_id=?", [moo]
        ).fetchone()[0] - fees[moo])
    )


def test_aggregate_liquidity_includes_league_fill_and_receipt_order(con):
    _account(con, "acct-a")
    _account(con, "acct-b")
    _daily(con, "XYZ", mdv=100_000)
    con.execute(
        "INSERT INTO sim_fills VALUES (900,'league','XYZ','buy',4,?,100,100,0,0)",
        [DAY],
    )
    first = _order(con, "acct-a", "XYZ", "buy", 3, "moo",
                   datetime(2026, 10, 12, 9, 27, 1, tzinfo=NEW_YORK))
    second = _order(con, "acct-b", "XYZ", "buy", 4, "moo",
                    datetime(2026, 10, 12, 9, 27, 2, tzinfo=NEW_YORK))

    result = _settle(con)

    assert result["filled"] == 1
    assert result["rejected"] == 1
    assert con.execute("SELECT status FROM sim_orders WHERE id=?", [first]).fetchone() == (
        "filled",
    )
    assert con.execute(
        "SELECT status,reject_reason FROM sim_orders WHERE id=?", [second]
    ).fetchone() == ("rejected", "illiquid_aggregate")


def test_aggregate_liquidity_combines_buy_with_cover_direction(con):
    _account(con, "acct-a")
    _daily(con, "XYZ", mdv=100_000)
    con.execute(
        "INSERT INTO sim_fills VALUES (900,'league','XYZ','buy',4,?,100,100,0,0)",
        [DAY],
    )
    _historical_fill(con, 'acct-a', 'XYZ', 'short', 7, 100, PRIOR, 90)
    cover = _order(
        con, "acct-a", "XYZ", "cover", 7, "moc",
        datetime(2026, 10, 12, 15, 49, tzinfo=NEW_YORK),
    )
    _settle(con)
    assert con.execute(
        "SELECT status,reject_reason FROM sim_orders WHERE id=?", [cover]
    ).fetchone() == ("rejected", "illiquid_aggregate")


def test_contingent_moc_uses_exact_fractional_moo_quantity(con):
    _account(con, "acct-a")
    _daily(con, "XYZ", open_=100, close=105)
    moo = _order(con, "acct-a", "XYZ", "buy", 7.25, "moo",
                 datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK))
    moc = _order(con, "acct-a", "XYZ", "sell", 999, "moc",
                 datetime(2026, 10, 12, 9, 27, 1, tzinfo=NEW_YORK),
                 contingent_on=moo)

    result = _settle(con)

    assert result["filled"] == 2
    assert con.execute(
        "SELECT order_id,qty FROM sim_fills ORDER BY order_id"
    ).fetchall() == [(moo, 7.25), (moc, 7.25)]
    assert con.execute(
        "SELECT qty FROM sim_positions WHERE portfolio_id='acct-a' AND ticker='XYZ'"
    ).fetchone() == (0.0,)


def test_execution_time_precedes_receipt_order_for_contingent_pair(con):
    _account(con, "acct-a")
    _daily(con, "XYZ", open_=100, close=105)
    moo = _order(
        con, "acct-a", "XYZ", "buy", 7.25, "moo",
        datetime(2026, 10, 12, 9, 27, 2, tzinfo=NEW_YORK),
    )
    # The child arrived first, but executes at the close after its opening parent.
    moc = _order(
        con, "acct-a", "XYZ", "sell", 7.25, "moc",
        datetime(2026, 10, 12, 9, 27, 1, tzinfo=NEW_YORK),
        contingent_on=moo,
    )

    result = _settle(con)

    assert result["filled"] == 2
    assert con.execute(
        "SELECT order_id FROM sim_fill_details ORDER BY fill_ts,order_id"
    ).fetchall() == [(moo,), (moc,)]


def test_global_liquidity_is_allocated_by_global_receipt(con):
    _account(con, "close-order")
    _account(con, "open-order")
    _daily(con, "XYZ", mdv=100_000)
    moc = _order(
        con, "close-order", "XYZ", "buy", 6, "moc",
        datetime(2026, 10, 9, 16, 1, tzinfo=NEW_YORK),
    )
    moo = _order(
        con, "open-order", "XYZ", "buy", 6, "moo",
        datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK),
    )

    _settle(con)

    assert con.execute(
        "SELECT status,reject_reason FROM sim_orders WHERE id=?", [moc]
    ).fetchone() == ("filled", None)
    assert con.execute(
        "SELECT status,reject_reason FROM sim_orders WHERE id=?", [moo]
    ).fetchone() == ("rejected", "illiquid_aggregate")


def test_contingent_child_keeps_its_received_at_position(con):
    _account(con, "acct-a", capital=10_000)
    _daily(con, "XYZ")
    parent = _order(
        con, "acct-a", "XYZ", "buy", 60, "moo",
        datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK),
    )
    child = _order(
        con, "acct-a", "XYZ", "sell", 999, "moc",
        datetime(2026, 10, 12, 9, 27, 1, tzinfo=NEW_YORK),
        contingent_on=parent,
    )
    later = _order(
        con, "acct-a", "XYZ", "buy", 60, "moo",
        datetime(2026, 10, 12, 9, 27, 2, tzinfo=NEW_YORK),
    )
    result = _settle(con)
    assert result["filled"] == 2
    assert con.execute(
        "SELECT id,status FROM sim_orders WHERE id IN (?,?,?) ORDER BY id",
        [parent, child, later],
    ).fetchall() == [(parent, "filled"), (child, "filled"), (later, "rejected")]


def test_contingent_moc_does_nothing_when_moo_is_refused(con):
    _account(con, "acct-a")
    _daily(con, "XYZ")
    moo = _order(con, "acct-a", "XYZ", "buy", 7.25, "moo",
                 datetime(2026, 10, 12, 9, 28, 1, tzinfo=NEW_YORK))
    moc = _order(con, "acct-a", "XYZ", "sell", 7.25, "moc",
                 datetime(2026, 10, 12, 9, 28, 2, tzinfo=NEW_YORK),
                 contingent_on=moo)

    _settle(con)

    assert con.execute("SELECT COUNT(*) FROM sim_fills").fetchone() == (0,)
    assert con.execute(
        "SELECT id,reject_reason FROM sim_orders ORDER BY id"
    ).fetchall() == [(moo, "cutoff"), (moc, "contingent_not_filled")]


@pytest.mark.parametrize(
    ("kind", "parent"), [("option", None), ("stock", 123)],
)
def test_unsupported_instrument_and_multileg_structure_are_refused(con, kind, parent):
    _account(con, "acct-a")
    _daily(con, "XYZ")
    order_id = _order(
        con, "acct-a", "XYZ", "buy", 1, "moo",
        datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK),
        instrument_kind=kind, parent_order_id=parent,
    )
    _settle(con)
    assert con.execute(
        "SELECT reject_reason FROM sim_orders WHERE id=?", [order_id]
    ).fetchone() == ("instrument_not_executable",)


def test_short_in_threshold_name_is_refused_without_fill(con):
    _account(con, "acct-a", allow_short=True)
    _daily(con, "XYZ", open_=10, close=10, mdv=10_000_000)
    con.execute("CREATE TABLE universe (ticker VARCHAR,liquid BOOLEAN)")
    con.execute("INSERT INTO universe VALUES ('XYZ',TRUE)")
    con.execute(
        "CREATE TABLE regsho_threshold "
        "(ticker VARCHAR,session_date DATE,publication_date DATE)"
    )
    con.execute(
        "CREATE TABLE finra_short_interest "
        "(ticker VARCHAR,settlement_date DATE,days_to_cover DOUBLE,publication_date DATE)"
    )
    con.execute("INSERT INTO regsho_threshold VALUES ('XYZ',?,?)", [DAY, DAY])
    order_id = _order(con, "acct-a", "XYZ", "short", 10, "moo",
                      datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK))
    _settle(con, short_con=con)
    assert con.execute(
        "SELECT status,reject_reason FROM sim_orders WHERE id=?", [order_id]
    ).fetchone() == ("rejected", "no_locate")
    assert con.execute("SELECT COUNT(*) FROM sim_fills").fetchone() == (0,)


def test_missing_short_data_rejects_short_but_other_order_and_mark_complete(con):
    _account(con, "short", allow_short=True)
    _account(con, "other")
    _daily(con, "XYZ", open_=10, close=10, mdv=10_000_000)
    short_order = _order(
        con, "short", "XYZ", "short", 10, "moo",
        datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK),
    )
    other_order = _order(
        con, "other", "XYZ", "buy", 10, "moo",
        datetime(2026, 10, 12, 9, 27, 1, tzinfo=NEW_YORK),
    )
    con.execute("UPDATE sim_order_details SET state_reason='bar_missing'")
    con.execute(
        "CREATE TABLE IF NOT EXISTS account_events (id BIGINT PRIMARY KEY,portfolio_id VARCHAR,"
        "kind VARCHAR,payload VARCHAR,created_at TIMESTAMP)"
    )
    result = _settle(con, late=True)
    assert result["filled"] == result["rejected"] == 1
    assert con.execute(
        "SELECT status,reject_reason FROM sim_orders WHERE id=?", [short_order]
    ).fetchone() == ("rejected", "locate_unavailable")
    assert con.execute(
        "SELECT kind FROM account_events WHERE portfolio_id='short' AND kind='locate_unavailable'"
    ).fetchone() == ("locate_unavailable",)
    assert con.execute(
        "SELECT status FROM sim_orders WHERE id=?", [other_order]
    ).fetchone() == ("filled",)
    assert con.execute(
        "SELECT equity FROM sim_equity WHERE portfolio_id='other' AND date=?", [DAY]
    ).fetchone() is not None


def test_stale_locate_is_recorded_for_results(con):
    _account(con, "acct-a", allow_short=True)
    _daily(con, "XYZ", open_=10, close=10, mdv=10_000_000)
    con.execute("CREATE TABLE universe (ticker VARCHAR,liquid BOOLEAN)")
    con.execute("INSERT INTO universe VALUES ('XYZ',TRUE)")
    con.execute(
        "CREATE TABLE regsho_threshold "
        "(ticker VARCHAR,session_date DATE,publication_date DATE)"
    )
    con.execute(
        "CREATE TABLE finra_short_interest "
        "(ticker VARCHAR,settlement_date DATE,days_to_cover DOUBLE,publication_date DATE)"
    )
    con.execute(
        "INSERT INTO finra_short_interest VALUES "
        "('XYZ','2026-09-01',1,'2026-09-01')"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS account_events (id BIGINT PRIMARY KEY,portfolio_id VARCHAR,"
        "kind VARCHAR,payload VARCHAR,created_at TIMESTAMP)"
    )
    _order(con, "acct-a", "XYZ", "short", 10, "moo",
           datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK))
    result = _settle(con, short_con=con)
    assert result["filled"] == 1
    assert con.execute(
        "SELECT kind FROM account_events WHERE portfolio_id='acct-a' AND kind='locate_data_stale'"
    ).fetchone() == ("locate_data_stale",)


def test_threshold_buy_in_covers_next_open_with_penalty(con):
    _account(con, "acct-a", allow_short=True)
    _daily(con, "XYZ")
    next_day = date(2026, 10, 13)
    insert_bars(con, "XYZ", [next_day], open_=100, close=100, volume=1_000_000)
    con.execute(
        "UPDATE prices SET fetched_at='2026-10-13 21:00:00' "
        "WHERE ticker='XYZ' AND date=?",
        [next_day],
    )
    _historical_fill(
        con, "acct-a", "XYZ", "short", 2.5, 100, date(2026, 10, 5), 90,
    )
    con.execute(
        "CREATE TABLE regsho_threshold "
        "(ticker VARCHAR,session_date DATE,publication_date DATE)"
    )
    con.executemany(
        "INSERT INTO regsho_threshold VALUES ('XYZ',?,?)",
        [(date(2026, 10, value), date(2026, 10, value))
         for value in (6, 7, 8, 9, 12)],
    )
    order_id, = shorts.queue_buy_ins(con, con, DAY)

    result = _settle(
        con, next_day,
        settled_at=datetime(2026, 10, 14, 8, tzinfo=timezone.utc),
    )

    assert result["filled"] == 1
    fill_px = con.execute(
        "SELECT fill_px FROM sim_fills WHERE order_id=?", [order_id]
    ).fetchone()[0]
    assert fill_px == pytest.approx(100 * (1 + 60 / 10_000))
    assert con.execute(
        "SELECT kind,amount,ref_order_id FROM sim_cash_events WHERE kind='buy_in_penalty'"
    ).fetchone() == ("buy_in_penalty", 0.0, order_id)
    assert con.execute(
        "SELECT qty FROM sim_positions WHERE portfolio_id='acct-a' AND ticker='XYZ'"
    ).fetchone() == (0.0,)


def test_r10_settings_diverge_on_fourth_moo_moc_day_trade(con):
    _account(con, "legacy", capital=10_000, rule="pdt_25k_legacy")
    _account(con, "current", capital=10_000, rule="intraday_margin_2026")
    _daily(con, "XYZ")
    for account in ("legacy", "current"):
        for index, day in enumerate((date(2026, 10, 7), date(2026, 10, 8), date(2026, 10, 9))):
            base = 100 + (0 if account == 'legacy' else 20) + 2 * index
            _historical_fill(con, account, 'OLD', 'buy', 1, 100, day, base)
            _historical_fill(con, account, 'OLD', 'sell', 1, 100, day, base + 1)
    legacy_open = _order(
        con, "legacy", "XYZ", "buy", 1, "moo",
        datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK),
    )
    legacy = _order(
        con, "legacy", "XYZ", "sell", 99, "moc",
        datetime(2026, 10, 12, 9, 27, 1, tzinfo=NEW_YORK),
        contingent_on=legacy_open,
    )
    current_open = _order(
        con, "current", "XYZ", "buy", 1, "moo",
        datetime(2026, 10, 12, 9, 27, 2, tzinfo=NEW_YORK),
    )
    current = _order(
        con, "current", "XYZ", "sell", 99, "moc",
        datetime(2026, 10, 12, 9, 27, 3, tzinfo=NEW_YORK),
        contingent_on=current_open,
    )

    _settle(con)

    assert con.execute(
        "SELECT status,reject_reason FROM sim_orders WHERE id=?", [legacy]
    ).fetchone() == ("rejected", "pdt_limit")
    assert con.execute(
        "SELECT status,reject_reason FROM sim_orders WHERE id=?", [current]
    ).fetchone() == ("filled", None)


def test_late_settle_fills_only_missing_bar_account_and_restates_its_equity(con):
    _account(con, "late")
    _account(con, "untouched", capital=12345)
    insert_bars(con, "XYZ", [PRIOR], open_=100, close=100, volume=1_000_000)
    order_id = _order(con, "late", "XYZ", "buy", 1.5, "moo",
                      datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK))
    con.executemany(
        "INSERT INTO sim_equity VALUES (?,?,?,?,?)",
        [("late", DAY, 50000, 50000, 0), ("untouched", DAY, 12345, 12345, 0)],
    )
    first = _settle(con)
    assert first["pending"] == 1
    untouched_equity = con.execute(
        "SELECT equity FROM sim_equity WHERE portfolio_id='untouched' AND date=?", [DAY]
    ).fetchone()[0]
    insert_bars(con, "XYZ", [DAY], open_=100, close=101, volume=1_000_000)
    con.execute(
        "UPDATE prices SET fetched_at='2026-10-13 07:00:00' "
        "WHERE ticker='XYZ' AND date=?",
        [DAY],
    )

    late = settle_session(
        con, DAY, late=True,
        settled_at=datetime(2026, 10, 13, 7, 45, tzinfo=ZoneInfo("UTC")),
    )

    assert late["late_settled"] == 1
    assert late["affected_accounts"] == ["late"]
    assert con.execute(
        "SELECT late_settled FROM sim_fill_details WHERE order_id=?", [order_id]
    ).fetchone() == (True,)
    assert con.execute(
        "SELECT equity FROM sim_equity WHERE portfolio_id='late' AND date=?", [DAY]
    ).fetchone()[0] > 50000
    assert con.execute(
        "SELECT equity FROM sim_equity WHERE portfolio_id='untouched' AND date=?", [DAY]
    ).fetchone() == (untouched_equity,)


def test_account_fill_mark_and_risk_roll_back_together_then_retry(con, monkeypatch):
    _account(con, "acct-a")
    _daily(con, "XYZ")
    order_id = _order(
        con, "acct-a", "XYZ", "buy", 1, "moo",
        datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK),
    )
    from engine.accounts import settle as module

    original = module._mark_account
    monkeypatch.setattr(
        module, "_mark_account",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("mark crash")),
    )
    failed = _settle(con)
    assert failed["errors"]["acct-a"]["message"] == "mark crash"
    assert con.execute("SELECT COUNT(*) FROM sim_fills WHERE order_id=?", [order_id]).fetchone() == (0,)
    assert con.execute("SELECT status FROM sim_orders WHERE id=?", [order_id]).fetchone() == ("cancelled",)

    monkeypatch.setattr(module, "_mark_account", original)
    retried = _settle(con)
    assert retried["filled"] == 0
    assert con.execute("SELECT pa_status FROM portfolio_accounts_v WHERE portfolio_id='acct-a'").fetchone() == ("halted",)
    assert con.execute(
        "SELECT equity FROM sim_equity WHERE portfolio_id='acct-a' AND date=?", [DAY]
    ).fetchone() is not None


def test_committed_fill_without_mark_is_recovered(con):
    _account(con, "acct-a")
    _daily(con, "XYZ")
    ledger.apply_fill(con, {
        "order_id": 91, "portfolio_id": "acct-a", "ticker": "XYZ", "side": "buy",
        "qty": 1, "fill_px": 100, "fill_date": DAY,
    })
    con.execute(
        "INSERT INTO sim_fills VALUES (91,'acct-a','XYZ','buy',1,?,100,100,0,0)", [DAY]
    )
    con.execute(
        "INSERT INTO sim_fill_details (order_id,fill_ts,fill_kind,price_source,multiplier) "
        "VALUES (91,'2026-10-12 13:30:00','open_auction','prices',1)"
    )

    result = _settle(con, late=True)

    assert result["recovered_marks"] == ["acct-a"]
    assert con.execute(
        "SELECT equity FROM sim_equity WHERE portfolio_id='acct-a' AND date=?", [DAY]
    ).fetchone() is not None


def test_missing_current_mark_carries_short_liability_and_flags_stale(con):
    _account(con, "acct-a")
    _historical_fill(con, "acct-a", "XYZ", "short", 10, 100, PRIOR, 90)

    result = _settle(con)

    assert result["carried"] == {"acct-a": ["XYZ"]}
    equity = con.execute(
        "SELECT equity FROM sim_equity WHERE portfolio_id='acct-a' AND date=?", [DAY]
    ).fetchone()[0]
    assert equity == pytest.approx(50_000)
    payload = con.execute(
        "SELECT payload FROM account_events WHERE portfolio_id='acct-a' AND kind='stale_mark'"
    ).fetchone()[0]
    assert '"instrument_id":"XYZ"' in payload


def test_halted_account_executes_risk_forced_close(con):
    _account(con, "acct-a")
    _daily(con, "XYZ")
    _historical_fill(con, "acct-a", "XYZ", "buy", 10, 100, PRIOR, 90)
    set_portfolio_account(con, "acct-a", status="halted")
    forced = _order(
        con, "acct-a", "XYZ", "sell", 10, "next_open",
        datetime(2026, 10, 9, 16, tzinfo=NEW_YORK), signal_date=PRIOR,
    )
    con.execute(
        "UPDATE sim_order_details SET state_reason='margin_call' WHERE order_id=?", [forced]
    )

    result = _settle(con)

    assert result["filled"] == 1
    assert con.execute("SELECT status FROM sim_orders WHERE id=?", [forced]).fetchone() == ("filled",)
    assert con.execute(
        "SELECT qty FROM sim_positions WHERE portfolio_id='acct-a' AND ticker='XYZ'"
    ).fetchone() == (0.0,)


def test_halted_account_queues_and_executes_regsho_buy_in(con):
    _account(con, "acct-a", allow_short=True)
    _daily(con, "XYZ")
    next_day = date(2026, 10, 13)
    insert_bars(con, "XYZ", [next_day], open_=100, close=100, volume=1_000_000)
    con.execute(
        "UPDATE prices SET fetched_at='2026-10-13 21:00:00' "
        "WHERE ticker='XYZ' AND date=?", [next_day],
    )
    _historical_fill(con, "acct-a", "XYZ", "short", 2, 100, PRIOR, 90)
    set_portfolio_account(con, "acct-a", status="halted")
    con.execute(
        "CREATE TABLE regsho_threshold "
        "(ticker VARCHAR,session_date DATE,publication_date DATE)"
    )
    con.execute(
        "CREATE TABLE finra_short_interest "
        "(ticker VARCHAR,settlement_date DATE,days_to_cover DOUBLE,publication_date DATE)"
    )
    con.executemany(
        "INSERT INTO regsho_threshold VALUES ('XYZ',?,?)",
        [(date(2026, 10, value), date(2026, 10, value))
         for value in (6, 7, 8, 9, 12)],
    )

    first = _settle(con, short_con=con)
    forced = con.execute(
        "SELECT o.id,o.status,d.state_reason FROM sim_orders o "
        "JOIN sim_order_details d ON d.order_id=o.id WHERE d.state_reason='buy_in'"
    ).fetchone()
    assert first["completed"] == ["acct-a"]
    assert forced[1:] == ("pending", "buy_in")

    second = _settle(
        con, next_day, short_con=con,
        settled_at=datetime(2026, 10, 14, 8, tzinfo=timezone.utc),
    )
    assert second["filled"] == 1
    assert con.execute("SELECT status FROM sim_orders WHERE id=?", [forced[0]]).fetchone() == (
        "filled",
    )


def test_maintenance_breach_queues_reduction_even_when_halt_fires(con):
    _account(con, "acct-a", capital=10_000)
    _daily(con, "XYZ", close=20)
    _historical_fill(con, "acct-a", "XYZ", "buy", 190, 100, PRIOR, 90)
    con.execute(
        "INSERT INTO sim_equity VALUES ('acct-a',?,10000,-9000,1)", [PRIOR]
    )

    _settle(con)

    assert con.execute(
        "SELECT pa_status FROM portfolio_accounts_v WHERE portfolio_id='acct-a'"
    ).fetchone() == ("halted",)
    assert con.execute(
        "SELECT o.side,d.state_reason FROM sim_orders o JOIN sim_order_details d "
        "ON d.order_id=o.id WHERE o.portfolio_id='acct-a' AND o.status='pending'"
    ).fetchone() == ("sell", "margin_call")


def test_retirement_liquidates_then_finalizes(con):
    _account(con, "acct-a")
    _daily(con, "XYZ")
    _historical_fill(con, "acct-a", "XYZ", "buy", 10, 100, PRIOR, 90)
    requested = service.retire(
        con, "acct-a", now=datetime(2026, 10, 9, 20, 1, tzinfo=timezone.utc),
    )
    assert requested["status"] == "retiring"

    result = _settle(con)

    assert result["filled"] == 1
    assert con.execute(
        "SELECT pa_status FROM portfolio_accounts_v WHERE portfolio_id='acct-a'"
    ).fetchone() == ("retired",)
    assert con.execute("SELECT active FROM portfolios WHERE id='acct-a'").fetchone() == (False,)


def test_completion_path_halts_on_five_percent_day_loss(con):
    _account(con, "acct-a")
    _daily(con, "XYZ", close=70)
    _historical_fill(con, "acct-a", "XYZ", "buy", 100, 100, PRIOR, 90)
    con.execute(
        "INSERT INTO sim_equity VALUES ('acct-a',?,50000,40000,1)", [PRIOR]
    )

    _settle(con)

    assert con.execute(
        "SELECT pa_status FROM portfolio_accounts_v WHERE portfolio_id='acct-a'"
    ).fetchone() == ("halted",)
    assert con.execute(
        "SELECT kind FROM account_events WHERE portfolio_id='acct-a' "
        "AND kind='halt_daily_loss'"
    ).fetchone() == ("halt_daily_loss",)


def test_execution_rechecks_account_exposure_without_counting_own_reservation_twice(con):
    _account(con, "acct-a", capital=10_000)
    _daily(con, "XYZ")
    order_id = _order(
        con, "acct-a", "XYZ", "buy", 90, "moo",
        datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK),
    )
    result = _settle(con)
    assert result["filled"] == 1
    assert con.execute("SELECT status FROM sim_orders WHERE id=?", [order_id]).fetchone() == ("filled",)


def test_execution_isolated_from_other_account_exposure(con):
    _account(con, "acct-a", capital=10_000)
    _account(con, "acct-b", capital=10_000)
    _daily(con, "OLD")
    _daily(con, "NEW")
    ledger.apply_fill(con, {
        "order_id": 90, "portfolio_id": "acct-a", "ticker": "OLD", "side": "buy",
        "qty": 190, "fill_px": 100, "fill_date": PRIOR,
    })
    order_id = _order(
        con, "acct-b", "NEW", "buy", 20, "moo",
        datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK),
    )
    _settle(con)
    assert con.execute(
        "SELECT status,reject_reason FROM sim_orders WHERE id=?", [order_id]
    ).fetchone() == ("filled", None)


def test_late_moo_unblocks_and_fills_its_contingent_moc(con):
    _account(con, "late")
    insert_bars(con, "XYZ", [PRIOR], open_=100, close=100, volume=1_000_000)
    moo = _order(con, "late", "XYZ", "buy", 2.25, "moo",
                 datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK))
    moc = _order(con, "late", "XYZ", "sell", 999, "moc",
                 datetime(2026, 10, 12, 9, 27, 1, tzinfo=NEW_YORK),
                 contingent_on=moo)
    first = _settle(con)
    assert first["pending"] == 2
    assert con.execute(
        "SELECT state_reason FROM sim_order_details WHERE order_id=?", [moc]
    ).fetchone() == ("bar_missing",)
    insert_bars(con, "XYZ", [DAY], open_=100, close=101, volume=1_000_000)
    con.execute(
        "UPDATE prices SET fetched_at='2026-10-13 07:00:00' "
        "WHERE ticker='XYZ' AND date=?",
        [DAY],
    )
    result = settle_session(
        con, DAY, late=True,
        settled_at=datetime(2026, 10, 13, 7, 45, tzinfo=timezone.utc),
    )
    assert result["filled"] == 2
    assert con.execute(
        "SELECT order_id,qty FROM sim_fills ORDER BY order_id"
    ).fetchall() == [(moo, 2.25), (moc, 2.25)]


def test_intraday_capture_outage_stays_pending_for_late_retries(con):
    _account(con, "late")
    _daily(con, "XYZ")
    _minute_table(con)
    order_id = _order(
        con, "late", "XYZ", "buy", 1, "market",
        datetime(2026, 10, 12, 10, 17, tzinfo=NEW_YORK),
    )
    first = _settle(con)
    assert first["pending"] == 1
    assert con.execute(
        "SELECT status FROM sim_orders WHERE id=?", [order_id]
    ).fetchone() == ("pending",)
    final = settle_session(
        con, DAY, late=True,
        settled_at=datetime(2026, 10, 15, 20, tzinfo=timezone.utc),
    )
    assert final["rejected"] == 1
    assert con.execute(
        "SELECT status,reject_reason FROM sim_orders WHERE id=?", [order_id]
    ).fetchone() == ("rejected", "no_bar")


def test_cash_clamp_charges_fee_for_applied_fractional_quantity(con):
    _account(con, "cash", capital=100, account_type="cash_legacy")
    _daily(con, "XYZ", open_=100, close=100)
    order_id = _order(
        con, "cash", "XYZ", "buy", 2, "moo",
        datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK),
    )
    _settle(con)
    qty, price = con.execute(
        "SELECT qty,fill_px FROM sim_fills WHERE order_id=?", [order_id]
    ).fetchone()
    stored = con.execute(
        "SELECT total_usd FROM sim_fill_fees WHERE order_id=?", [order_id]
    ).fetchone()[0]
    expected = costs.charge(
        "ibkr_pro_tiered_v1", side="buy", qty=qty, price=price,
        fill_kind="open_auction", instrument={"kind": "stock", "multiplier": 1},
        session_date=DAY,
    )
    assert qty < 1
    assert stored == expected.total_usd


@pytest.mark.parametrize("side", ["buy", "sell", "cover"])
def test_participation_impact_uses_shares_executed_after_clamp(con, side):
    _account(con, "clamp", capital=100 if side == "buy" else 50_000,
             account_type="cash_legacy" if side == "buy" else "margin")
    con.execute("UPDATE portfolios SET execution_profile='participation_stress_v1'")
    _daily(con, "XYZ", open_=10, close=10, mdv=1_000_000)
    if side != "buy":
        _historical_fill(con, "clamp", "XYZ", "buy" if side == "sell" else "short",
                         12.5, 10, PRIOR, 90)
    order = _order(con, "clamp", "XYZ", side, 80, "moo",
                   datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK))
    before = con.execute("SELECT cash FROM portfolios").fetchone()[0]
    assert _settle(con)["filled"] == 1
    qty, price, share, impact, fee = con.execute(
        "SELECT f.qty,f.fill_px,c.participation,c.impact_bps,ff.total_usd "
        "FROM sim_fills f JOIN sim_fill_costs c USING(order_id) JOIN sim_fill_fees ff USING(order_id) "
        "WHERE f.order_id=?", [order]).fetchone()
    expected_share = qty * 10 / 1_000_000
    expected_impact = 10 * (expected_share / 0.01) ** 0.5
    direction = -1 if side == "sell" else 1
    assert 0 < qty < 80
    assert share == pytest.approx(expected_share)
    assert impact == pytest.approx(expected_impact)
    assert price == pytest.approx(10 * (1 + direction * (12.5 + expected_impact) / 10_000))
    if side != "cover":  # Overnight shorts also pay the opening borrow charge.
        cash = con.execute("SELECT cash FROM portfolios").fetchone()[0]
        assert cash == pytest.approx(before - direction * qty * price - fee)
        assert cash >= 0


@pytest.mark.parametrize("side,ratio,late_quote", [
    ("buy", 2, True), ("short", 0.5, True), ("buy", 2, False),
])
def test_dividend_uses_quote_units_at_capture_across_refolds(con, side, ratio, late_quote):
    db.init_actions_schema(con)
    _account(con, "acct")
    _daily(con, "XYZ")
    _historical_fill(con, "acct", "XYZ", side, 100, 100, PRIOR, 90)
    split_day = date(2026, 10, 13)
    seen = datetime(2026, 10, 13, 22, tzinfo=timezone.utc)
    before_split = datetime(2026, 10, 12, 22, tzinfo=timezone.utc)
    insert_bars(con, "XYZ", [split_day], open_=100 / ratio, close=100 / ratio)
    con.execute("INSERT INTO corporate_actions VALUES ('XYZ',?,'dividend',?,'yfinance',?),"
                "('XYZ',?,'split',?,'yfinance',?)",
                [DAY, 2 / ratio if late_quote else 2, seen if late_quote else before_split,
                 split_day, ratio, seen])
    signed = 100 if side == "buy" else -100
    cash = []
    for _ in range(2):
        assert not settle_session(con, split_day, settled_at=seen)["errors"]
        assert con.execute("SELECT qty,dps,amount FROM sim_dividends").fetchall() == [
            (signed, 2, signed * 2)]
        cash.append(con.execute("SELECT cash FROM portfolios WHERE id='acct'").fetchone()[0])
    assert cash[1] == pytest.approx(cash[0])


@pytest.mark.parametrize("side,ratio,late", [("buy", 4, False), ("short", 0.25, True)])
def test_split_and_special_dividend_at_one_open_with_pending_exit(con, side, ratio, late):
    db.init_actions_schema(con)
    _account(con, "acct")
    _daily(con, "XYZ", open_=100 / ratio, close=100 / ratio)
    _historical_fill(con, "acct", "XYZ", side, 10.5, 100, PRIOR, 90)
    close = "sell" if side == "buy" else "cover"
    order = _order(con, "acct", "XYZ", close, 2.5, "moo",
                   datetime(2026, 10, 9, 16, 5, tzinfo=NEW_YORK))
    con.execute("INSERT INTO corporate_actions VALUES ('XYZ',?,'split',?,'yfinance',?)",
                [DAY, ratio, SETTLED_AT])
    if late:
        assert _settle(con)["filled"] == 1
        assert not con.execute("SELECT * FROM sim_dividends").fetchall()
    received = datetime(2026, 10, 14, 22, tzinfo=timezone.utc) if late else SETTLED_AT
    # The capture says $6 per share but not which shares. A late discovery
    # must not un-fill a closing order already executed in the correct units.
    con.execute("INSERT INTO corporate_actions VALUES ('XYZ',?,'dividend',6,'yfinance',?)",
                [DAY, received])
    sign = 1 if side == "buy" else -1
    before = ledger.state(con, "acct")
    result = settle_session(con, DAY, settled_at=received, late=late)
    hold = result["held"]["acct"]
    assert (hold["reason_code"], hold["ticker"], hold["ex_date"]) == ("halt_dividend_units", "XYZ", str(DAY))
    assert con.execute("SELECT count(*) FROM sim_dividends").fetchone() == (0,)
    assert ledger.state(con, "acct") == before
    assert con.execute("SELECT qty FROM sim_orders WHERE id=?", [order]).fetchone() == (2.5,)
    if late:
        assert con.execute("SELECT qty FROM sim_fills WHERE order_id=?", [order]).fetchone() == (2.5 * ratio,)
        assert con.execute("SELECT qty FROM sim_positions").fetchone() == (sign * 8 * ratio,)
    else:
        assert not con.execute("SELECT qty FROM sim_fills WHERE order_id=?", [order]).fetchall()


def test_fill_and_state_transition_roll_back_together(con, monkeypatch):
    _account(con, "acct-a")
    _daily(con, "XYZ")
    order_id = _order(
        con, "acct-a", "XYZ", "buy", 1, "moo",
        datetime(2026, 10, 12, 9, 27, tzinfo=NEW_YORK),
    )
    before = con.execute(
        "SELECT cash FROM portfolios WHERE id='acct-a'"
    ).fetchone()[0]
    from engine.accounts import settle as module

    original = module._state

    def fail_after_persist(*args, **kwargs):
        if args[2] == "filled":
            raise RuntimeError("planted transition failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "_state", fail_after_persist)
    result = _settle(con)
    assert result["errors"]["acct-a"]["message"] == "planted transition failure"
    assert con.execute("SELECT COUNT(*) FROM sim_fills").fetchone() == (0,)
    assert con.execute("SELECT COUNT(*) FROM sim_fill_fees").fetchone() == (0,)
    assert con.execute(
        "SELECT cash FROM portfolios WHERE id='acct-a'"
    ).fetchone() == (before,)
    assert con.execute("SELECT status FROM sim_orders WHERE id=?", [order_id]).fetchone() == (
        "cancelled",
    )


def test_settle_session_closes_out_a_dropped_holding_and_replays_it(con):
    from tests.test_settle import WBD_QTY, delisted_name

    _account(con, "acct-a")
    con.execute("UPDATE portfolios SET created=? WHERE id='acct-a'", [SESSIONS[0]])
    delisted_name(con)
    con.execute("UPDATE prices SET fetched_at=CAST(date AS TIMESTAMP) + INTERVAL 21 HOUR")
    _historical_fill(con, "acct-a", "WBD", "buy", WBD_QTY, 30.9, SESSIONS[0], 90)
    cash = con.execute("SELECT cash FROM portfolios WHERE id='acct-a'").fetchone()[0]
    now = datetime(2024, 6, 25, 8, tzinfo=timezone.utc)

    result = settle_session(con, SESSIONS[14], settled_at=now)

    assert result["errors"] == {} and result["completed"] == ["acct-a"]
    assert con.execute(
        "SELECT COUNT(*) FROM sim_positions WHERE portfolio_id='acct-a' AND qty<>0"
    ).fetchone() == (0,)
    assert con.execute(
        "SELECT kind,price,effective FROM sim_settlements WHERE portfolio_id='acct-a'"
    ).fetchone() == ("cash", pytest.approx(30.94), SESSIONS[10])
    assert con.execute(
        "SELECT equity FROM sim_equity WHERE portfolio_id='acct-a' AND date=?", [SESSIONS[10]]
    ).fetchone() == (pytest.approx(cash + WBD_QTY * 30.94),)
    assert service.verify(con, "acct-a", now=now)["status"] == "ok"
    assert ledger.projected_state(con, "acct-a") == ledger.state(con, "acct-a")
