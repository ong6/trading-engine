"""Compare documented money rules with the engine on deterministic synthetic inputs."""
from datetime import date, datetime, time, timedelta, timezone
from random import Random
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from engine.accounts import actions
from engine.accounts.settle import _persist_fill
from engine.lib import db
from sim import costs, fills, ledger, order_types, settle
from sim.execution import ExecutionProfile
from sim.schema import set_portfolio_account
from tests import money_oracle as oracle
from tests.conftest import SESSIONS, insert_bars

NY = ZoneInfo("America/New_York")
DAY = date(2026, 10, 8)
PRIOR = DAY - timedelta(days=1)
NOW = datetime(2026, 10, 15, 23, tzinfo=timezone.utc)
OPEN = datetime.combine(DAY, time(9, 30), NY)
CLOSE = datetime.combine(DAY, time(16), NY)
# Account documentation does not specify the magnitude of auction spread. Isolate
# the reference-price and fee rules with a declared frictionless auction profile.
NO_SPREAD = ExecutionProfile("oracle_fixture", "Test only", spread_multiplier=0,
                             fixed_adverse_bps=0)


def _charge(day, kind, side, qty, price):
    return costs.charge("ibkr_pro_tiered_v1", side=side, qty=qty, price=price,
                        fill_kind=kind, instrument="stock", session_date=day)


@pytest.mark.parametrize("qty,price,frozen_usd,public_usd", [
    (0.05, 15, 0.01, 0.01), (0.5, 10, 0.05, 0.05), (0.5, 200, 0.35, 1.00),
])
def test_frozen_subshare_commission_against_public_disclosure(qty, price, frozen_usd, public_usd):
    # The first two trades are the broker's examples. At $100 notional the
    # v1 minimum/cap formula undercharges; record the gap without re-pricing v1.
    current = _charge(date(2026, 12, 30), "open_auction", "buy", qty, price).commission
    assert current == pytest.approx(frozen_usd)
    assert float(oracle.subshare_commission(qty, price)) == public_usd


def test_frozen_pass_through_differs_at_cent_boundary():
    # The public FINRA pass-through observed on this date is 0.00056 times
    # commission, vs 0.000565 in v1. No October effective date is inferred.
    day = date(2026, 12, 30)
    charged = _charge(day, "open_auction", "buy", 681, 100)
    assert charged.total_usd == 3.55
    assert float(oracle.fee(day, "moo", "buy", 681, 100)) == 3.54


@pytest.mark.slow
def test_seeded_open_close_orders(con):
    rng = Random(812531)
    con = db.GuardedConnection(con, versioned=False)
    # All historical dollar volumes are in the documented most-liquid tier.
    # Each scenario has a different order; multiple orders may observe the same bar.
    tape = {}
    for i in range(32):
        symbol = f"T{i}"
        start, finish = rng.randint(300, 25000) / 100, rng.randint(300, 25000) / 100
        mdv = rng.randint(50_000_000, 100_000_000)
        insert_bars(con, symbol, [PRIOR], open_=1, close=1, volume=mdv)
        if i % 8:
            insert_bars(con, symbol, [DAY], open_=start, close=finish)
        tape[symbol] = (start, finish, mdv, bool(i % 8))
    con.execute("SET threads = 1")

    for case in range(3072):
        kind = rng.choice(("moo", "moc", "next_open"))
        side = rng.choice(("buy", "sell", "short", "cover"))
        symbol = rng.choice(list(tape))
        start, finish, mdv, has_bar = tape[symbol]
        qty = 1 + rng.randint(0, 1300) / rng.choice((1, 4, 16))
        if rng.randrange(7) == 0:
            qty = mdv / 100 / min(start, finish) * 2
        deadline = {"moo": OPEN - timedelta(minutes=2),
                    "moc": CLOSE - timedelta(minutes=10), "next_open": OPEN}[kind]
        received = deadline + timedelta(microseconds=rng.choice((-1, 0, 1, -10_000_000)))
        allowed = oracle.eligible(kind, received, OPEN, CLOSE)
        signal = PRIOR if kind == "next_open" else DAY
        assert order_types.received_at_allowed(kind, signal, received) == allowed, case
        if kind == "next_open":
            if not allowed:
                continue  # Intake owns this cutoff; the next-open fill API takes a signal date.
            result = fills.attempt_next_open_fill(con, symbol, side, qty, PRIOR, DAY)
        else:
            result = fills.attempt_auction_fill(
                con, symbol, side, qty, DAY, received, kind, profile=NO_SPREAD)
        reference = finish if kind == "moc" else start
        expected_status = ("rejected" if not allowed else "pending" if not has_bar else
                           "rejected" if qty * reference > mdv * 0.01 else "filled")
        assert result.status == expected_status, (case, kind, side, qty, result)
        if result.status != "filled":
            continue
        px = oracle.quote(kind, side, start, finish, 10 if kind == "next_open" else 0)
        assert result.reference_px == reference, case
        assert result.fill_px == pytest.approx(float(px), abs=1e-10, rel=0), case
        stamp = CLOSE if kind == "moc" else OPEN
        assert result.fill_ts == stamp.astimezone(timezone.utc).replace(tzinfo=None), case
        fee = _charge(DAY, result.fill_kind, side, qty, result.fill_px)
        assert fee.total_usd == float(oracle.fee(DAY, kind, side, qty, px)), case


def _check_state(con, book, state, marks):
    actual = ledger.state(con, book)
    expected_qty = {k: float(v) for k, v in state.positions.items() if v}
    assert actual["cash"] == pytest.approx(float(state.cash), rel=0, abs=1e-7), book
    assert {k: v["qty"] for k, v in actual["positions"].items()} == pytest.approx(expected_qty)
    actual_mark = ledger.equity_checkpoint(con, book, DAY, actual, carried_marks=marks)
    assert actual_mark["equity"] == pytest.approx(float(state.equity(marks)), rel=0, abs=1e-7)


def _auction(con, state, book, ticker, order_id, day, kind, side, qty, start, finish):
    received = datetime.combine(day, time(8), NY)
    result = fills.attempt_auction_fill(con, ticker, side, qty, day, received, kind, profile=NO_SPREAD)
    assert result.status == "filled"
    fee = _charge(day, result.fill_kind, side, qty, result.fill_px)
    assert _persist_fill(con, {"order_id": order_id, "portfolio_id": book, "ticker": ticker,
                               "side": side, "qty": qty}, result, fee, day, NOW, False) == qty
    px = oracle.quote(kind, side, start, finish, 0)
    state.execute(ticker, side, qty, px, oracle.fee(day, kind, side, qty, px))


@pytest.mark.slow
def test_seeded_cash_postings(con):
    rng = Random(304971)
    con.execute("SET threads = 1")
    db.init_actions_schema(con)
    div_day, split_day = date(2026, 10, 9), date(2026, 10, 12)
    for i in range(24):
        book, ticker = f"account-{i}", f"T{i}"
        capital = rng.choice((10000, 50000, 100000))
        con.execute("INSERT INTO portfolios (id,name,strategy,config,created,active,cash,initial_cash)"
                    " VALUES (?,?,'none','{}',?,TRUE,?,?)", [book, book, DAY, capital, capital])
        set_portfolio_account(con, book, engine="account", account_type="margin", allow_short=True,
                              cost_profile="ibkr_pro_tiered_v1")
        state = oracle.State(capital)
        long = bool(i % 2)
        start, finish = rng.randint(600, 12000) / 100, rng.randint(600, 12000) / 100
        qty = rng.randint(16, 2000) / 8
        dps, ratio = rng.randint(1, 400) / 100, rng.choice((0.25, 0.5, 2, 4))
        kind = rng.choice(("moo", "moc"))
        side = "buy" if long else "short"
        marks = {ticker: finish, "NEW": finish / 2}
        insert_bars(con, ticker, [PRIOR], open_=100, close=100, volume=1_000_000)
        insert_bars(con, ticker, [DAY], open_=start, close=finish)
        _auction(con, state, book, ticker, 2 * i + 1, DAY, kind, side, qty, start, finish)
        _check_state(con, book, state, marks)

        con.execute("INSERT INTO corporate_actions VALUES (?,?,'dividend',?,'fixture',?)",
                    [ticker, div_day, dps, NOW])
        actions.credit_dividends(con, book, div_day, NOW)
        state.dividend(ticker, dps)
        _check_state(con, book, state, marks)

        insert_bars(con, ticker, [div_day], open_=finish, close=start)
        _auction(con, state, book, ticker, 2 * i + 2, div_day, "moc", "sell" if long else "cover",
                 qty / 2, finish, start)
        _check_state(con, book, state, marks)

        ledger.apply_split(con, book, ticker, split_day, ratio)
        state.split(ticker, ratio)
        marks[ticker] /= ratio
        _check_state(con, book, state, marks)

        kind = ("cash", "stock", "worthless")[i % 3]
        price = 0 if kind == "worthless" else rng.randint(1, 2000) / 100
        into, conversion = ("NEW", rng.choice((0.5, 2, 4))) if kind == "stock" else (None, None)
        # A v2 replay takes its effective-date quantity, not the original booked quantity.
        settle.apply_settlement_event(con, book, ticker, kind, 99, price, into, conversion)
        state.settle(ticker, kind, price, into, conversion)
        _check_state(con, book, state, marks)


def test_seeded_delisting_evidence(con):
    rng = Random(7351)
    prices, listings, expected = [], [], {}
    check = 15
    for i in range(2048):
        symbol = f"D{i}"
        trade = rng.randint(3, 15)
        dropped = rng.choice((None, 2, 5, 10, 12, 15, 16))
        end = rng.randint(1, 30000) / 100
        # A zero-volume quote must not be mistaken for a real trade. Future
        # re-listings and bars must not invalidate evidence available as of check.
        for ix, px, vol in ((trade, end, 100), (trade + 1, end + 5, 0), (20, end + 30, 500)):
            prices.append((symbol, SESSIONS[ix], px, px, px, px, vol))
        listings.extend([(SESSIONS[0], symbol, True), (SESSIONS[20], symbol, True)])
        if dropped is not None:
            listings.append((SESSIONS[dropped], symbol, False))
        inactive = SESSIONS[dropped] if dropped is not None and dropped <= check else None
        price = oracle.delisting(SESSIONS[trade], end, inactive, check - trade)
        if price is not None:
            expected[symbol] = (SESSIONS[trade + 1], float(price))
    columns = "ticker,date,open,high,low,close,volume"
    con.register("observations", pd.DataFrame(prices, columns=columns.split(",")))
    con.register("listings", pd.DataFrame(listings, columns=["snapshot_date", "ticker", "active"]))
    con.execute(f"INSERT INTO prices ({columns}) SELECT * FROM observations")
    con.execute("CREATE TABLE universe_snapshot AS SELECT * FROM listings")
    observed = settle.delistings(con, SESSIONS[check], [f"D{i}" for i in range(2048)])
    assert {x.ticker: (x.effective, x.close) for x in observed} == expected
