from datetime import date

import pytest

from farm.study.benchmark import Benchmark
from farm.study.costs import CostSelection
from farm.study.data import Bar, MarketData, PriceSource
from farm.study.protocol import run_identity
from farm.study.simulate import simulate_events
from farm.study.spec import EventStrategy, ExitRule, FillPoint, Order
from farm.study.universe import ListingInterval, Universe

D0, D1, D2 = (date(2024, 1, day) for day in (2, 3, 4))
COSTS = CostSelection("ibkr_tiered_auction_v1", ("ibkr_fixed_v1",))


def _never(view, position):
    return False


def _conditional_order(view, session):
    return ([Order("AAA", "long", FillPoint.open_auction(),
                   ExitRule.first_condition(_never, 4), 1_000)] if session == D0 else [])


def _fixed_order(view, session):
    return ([Order("AAA", "long", FillPoint.open_auction(),
                   ExitRule.after_n_sessions(2, at=FillPoint.close_auction()), 1_000)]
            if session == D0 else [])


def _late_entry(view, session):
    return [Order("AAA", "long", FillPoint.bar_close("17:00"),
                  ExitRule.after_n_sessions(1, at=FillPoint.open_auction()), 1_000)]


def _market(bars):
    source = PriceSource.declared(source="followup-3", bars=bars)
    return (MarketData(source),
            Universe(source, (ListingInterval("AAA", D0), ListingInterval("MARKET", D0))))


def _bar(ticker, session):
    return Bar(ticker, session, 100, 101, 99, 100, 1_000_000)


def test_window_end_can_exclude_a_conditional_exit_beyond_the_run():
    data, universe = _market([_bar("AAA", day) for day in (D0, D1)])
    default = EventStrategy("strategy", "pre_open", _conditional_order, 1, 1_000,
                            close_as_indication=True)
    force_closed = simulate_events(default, data, universe, (D0, D1), COSTS, Benchmark("cash"))
    strict = EventStrategy("strategy", "pre_open", _conditional_order, 1, 1_000,
                           close_as_indication=True, window_end="unevaluable")
    excluded = simulate_events(strict, data, universe, (D0, D1), COSTS, Benchmark("cash"))
    assert len(force_closed.trades) == 1 and force_closed.trades[0].exit_session == D1
    assert excluded.trades == ()
    assert excluded.unfilled_counts == {"unevaluable_window_end": 1}
    assert run_identity(default, COSTS, data.primary.declaration.snapshot_sha256).sha256 != \
        run_identity(strict, COSTS, data.primary.declaration.snapshot_sha256).sha256


def test_fixed_exit_beyond_window_uses_real_final_close_only():
    bars = [_bar("AAA", D0), Bar("AAA", D1, 104, 105, 91, 91, 1_000_000),
            _bar("AAA", D2), _bar("MARKET", D1)]
    strategy = EventStrategy("fixed", "pre_open", _fixed_order, 1, 1_000)
    data, universe = _market(bars)
    ledger = simulate_events(strategy, data, universe, (D0, D1), COSTS, Benchmark("cash"))
    assert len(ledger.trades) == 1
    trade = ledger.trades[0]
    assert (trade.exit_session, trade.exit_field, trade.exit_price, trade.exit_reason) == (
        D1, "close", 91, "window_end")
    assert ledger.calendar_returns()[-1] == pytest.approx(trade.net_return)
    assert trade.net_return < -0.09 and not ledger.open_positions

    strict = EventStrategy("fixed", "pre_open", _fixed_order, 1, 1_000, window_end="unevaluable")
    excluded = simulate_events(strict, data, universe, (D0, D1), COSTS, Benchmark("cash"))
    assert not excluded.trades and excluded.unfilled_counts == {"unevaluable_window_end": 1}

    data, universe = _market([bar for bar in bars if (bar.ticker, bar.session) != ("AAA", D1)])
    missing = simulate_events(strategy, data, universe, (D0, D1), COSTS, Benchmark("cash"))
    assert not missing.trades and len(missing.open_positions) == 1


def test_fixed_window_end_cannot_exit_before_entry():
    data, universe = _market([Bar(
        "AAA", D0, 100, 101, 90, 100, 1_000_000, intraday_closes={"17:00": 90})])
    late = EventStrategy("late", "at_close", _late_entry, 1, 1_000)
    ledger = simulate_events(late, data, universe, [D0], COSTS, Benchmark("cash"))
    assert not ledger.trades and len(ledger.open_positions) == 1


@pytest.mark.parametrize("close", [0.0, -1.0])
def test_forced_window_end_accepts_zero_not_negative_prices(close):
    data, universe = _market([_bar("AAA", D0), Bar("AAA", D1, 100, 100, close, close, 1e6)])
    strategy = EventStrategy("fixed", "pre_open", _fixed_order, 1, 1_000)
    ledger = simulate_events(strategy, data, universe, (D0, D1), COSTS, Benchmark("cash"))
    if close == 0:
        assert len(ledger.trades) == 1 and ledger.trades[0].gross_return == -1
    else:
        assert not ledger.trades and len(ledger.open_positions) == 1


def test_complete_path_can_exclude_an_internal_missing_bar():
    data, universe = _market([_bar("AAA", D0), _bar("MARKET", D1), _bar("AAA", D2)])
    default = EventStrategy("strategy", "pre_open", _fixed_order, 1, 1_000)
    recorded = simulate_events(default, data, universe, (D0, D2), COSTS, Benchmark("cash"))
    strict = EventStrategy("strategy", "pre_open", _fixed_order, 1, 1_000,
                           require_complete_path=True)
    excluded = simulate_events(strict, data, universe, (D0, D2), COSTS, Benchmark("cash"))
    assert len(recorded.trades) == 1 and excluded.trades == ()
    assert excluded.unfilled_counts == {"unevaluable_incomplete_path": 1}
    assert run_identity(default, COSTS, data.primary.declaration.snapshot_sha256).sha256 != \
        run_identity(strict, COSTS, data.primary.declaration.snapshot_sha256).sha256
