"""Known-answer stress cases for the P28 history screen and first clean look."""
from datetime import date, timedelta

import numpy as np
import pytest

from farm.study.benchmark import Benchmark, money_excess
from farm.study.costs import CostSelection
from farm.study.data import Bar, MarketData, PriceSource
from farm.study.gate import clean_test, history_screen
from farm.study.simulate import simulate_events
from farm.study.spec import EventStrategy, ExitRule, FillPoint, Order
from farm.study.universe import ListingInterval, Universe
from farm.walkforward.protocol import Fold

CLEAN = date(2020, 1, 1)
COSTS = CostSelection("ibkr_size_v1", ("ibkr_size_harsh_v1",))
FOLDS = [Fold(i, date(year - 2, 12, 31), date(year - 1, 12, 31), date(year, 12, 31))
         for i, year in enumerate(range(2014, 2020), start=1)]


@pytest.fixture(scope="module")
def market():
    start, end = date(2013, 11, 1), date(2022, 1, 3)
    sessions = [start + timedelta(days=i) for i in range((end - start).days + 1)
                if (start + timedelta(days=i)).weekday() < 5]
    bars = []
    for ticker in ("INDEX", "WIN", "FLAT", "CHANGE"):
        price = 100.0
        for i, day in enumerate(sessions):
            drift = {"INDEX": 0, "WIN": 0.002, "FLAT": 0,
                     "CHANGE": 0.002 if day < CLEAN else -0.002}[ticker]
            shock = (0.004 if i % 2 else -0.004) if ticker != "INDEX" else 0
            close = price * (1 + drift + shock)
            bars.append(Bar(ticker, day, price, max(price, close), min(price, close),
                            close, 5e8 / close))
            price = close
    source = PriceSource.declared(source="synthetic-dependence", bars=bars)
    return MarketData(source), Universe(source, [
        ListingInterval(ticker, start) for ticker in source.tickers])


def _order(name):
    return Order(name, "long", FillPoint.next_open(),
                 ExitRule.after_n_sessions(2, at=FillPoint.close_auction()), 10_000)


def _single(view, day):
    return [_order("WIN")]


def _duplicate(view, day):
    return [_order("WIN"), _order("WIN")]


def _mixed(view, day):
    return [_order("WIN"), _order("FLAT")]


def _no_winner(view, day):
    return [_order("FLAT")]


def _regime(view, day):
    return [_order("CHANGE")]


def _run(market, orders, slots):
    data, universe = market
    strategy = EventStrategy("fixture", "at_close", orders, slots, 10_000,
                             already_held="allow", window_end="unevaluable",
                             dividend_withholding=0.30)
    # Run the two eras separately: no development trade exits in the clean sample.
    out = []
    for window in ((date(2014, 1, 1), CLEAN - timedelta(days=1)),
                   (CLEAN, date(2022, 1, 3))):
        ledger = simulate_events(strategy, data, universe, window, COSTS, Benchmark("ticker", "INDEX"))
        days = list(ledger.sessions)
        excess = money_excess(ledger, data, "INDEX")
        assert not ledger.rejected_orders and not ledger.open_positions
        assert len(ledger.trades) and all(t.entry_session < t.exit_session for t in ledger.trades)
        assert all(t.costs_by_profile[COSTS.primary]["total"] > 0 for t in ledger.trades)
        result = (history_screen(days, {"fixture": excess}, FOLDS, census_n=1)
                  if window[0] < CLEAN else clean_test(days, excess, clean_start=CLEAN, looks=1))
        out.append((ledger, excess, result))
    return out


def test_duplicating_overlapping_lots_does_not_duplicate_evidence(market):
    single = _run(market, _single, 3)
    duplicate = _run(market, _duplicate, 6)
    for (one, excess, result), (two, duplicate_excess, repeat) in zip(single, duplicate, strict=True):
        assert one.trades[0].entry_session < one.trades[1].entry_session < one.trades[0].exit_session
        assert len(two.trades) == 2 * len(one.trades)
        assert two.capital == 2 * one.capital
        np.testing.assert_array_equal(duplicate_excess, excess)
        assert repeat == result
    assert single[0][2]["passes"] and single[1][2]["status"] == "pass"


def test_one_dominant_name_pass_does_not_imply_breadth(market):
    history, clean = _run(market, _mixed, 6)
    ablated, _ = _run(market, _no_winner, 6)
    for ledger, _, _ in (history, clean):
        assert {t.ticker for t in ledger.trades} == {"FLAT", "WIN"}
        assert sum(t.net_return for t in ledger.trades if t.ticker == "FLAT") < 0
    assert history[2]["passes"] and clean[2]["status"] == "pass"
    assert not ablated[2]["passes"]


def test_regime_reversal_stops_at_first_clean_look(market):
    history, clean = _run(market, _regime, 3)
    assert history[2]["passes"]
    assert clean[2]["status"] == "stop" and clean[2]["decided_at_look"] == 1
