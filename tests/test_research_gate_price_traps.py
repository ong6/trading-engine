"""Known-answer controls: only the quoted prices or the observed listings change."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from farm.study.benchmark import Benchmark
from farm.study.costs import calculate
from farm.study.data import Bar, MarketData, PriceSource
from farm.study.gate import CANNOT_PASS, Registration, clean_test, history_screen
from farm.study.report import build_report, gross_cost_net, price_cross_check
from farm.study.simulate import simulate_events, simulate_portfolio
from farm.study.spec import EventStrategy, ExitRule, FillPoint, Order, PortfolioStrategy
from farm.study.synthetic import SYNTHETIC_COSTS
from farm.study.universe import ListingInterval, Universe

START, CLEAN, END = date(2000, 1, 1), date(2006, 1, 1), date(2008, 1, 2)
SESSIONS = tuple(day for i in range((END - START).days + 1)
                 if (day := START + timedelta(days=i)).weekday() < 5)
BENCH = Benchmark("cash")


def _bar(name, day, open_, close):
    return Bar(name, day, open_, max(open_, close), min(open_, close), close, 1_000_000)


def _orders(view, day):
    if day.weekday() != 2:
        return []
    return [Order(name, "long", FillPoint.next_open(), ExitRule.same_session_close(), 10_000)
            for name in ("A", "B")]


def _market(kind):
    """Both names trade Thursday open to close; the overnight jump is not tradable."""
    observed, truth = [], []
    for day in SESSIONS:
        for name in ("A", "B"):
            open_ = 105 if day.weekday() == 3 else 100
            close = open_
            if kind in {"complete", "survivors"} and day.weekday() == 3:
                close *= 1.02 if name == "A" else 0.97
            truth.append(_bar(name, day, open_, close))
            if kind == "survivors" and name == "B":
                continue
            if kind == "stale" and day.weekday() == 3:
                open_ = 100  # the prior close, not the auction print
            if kind == "split":
                open_ /= 2  # adjusted opens combined with unadjusted closes
            observed.append(_bar(name, day, open_, close))
    status = "current_listings_only" if kind == "survivors" else "point_in_time"
    primary = PriceSource.declared(source="observed fixture", bars=observed, survivor_status=status)
    data = MarketData(primary, PriceSource.declared(source="truth fixture", bars=truth))
    listings = tuple(ListingInterval(name, START, END if name == "B" else None)
                     for name in primary.tickers)
    ledger = simulate_events(EventStrategy("fixture", "at_close", _orders, 2, 10_000),
                             data, Universe(primary, listings), SESSIONS, SYNTHETIC_COSTS, BENCH)
    return data, ledger


def _looks(ledger):
    values = ledger.calendar_returns()  # on a cash benchmark net is excess
    boundary = next(i for i, day in enumerate(ledger.sessions) if day >= CLEAN)
    folds = [SimpleNamespace(index=i, split_date=date(year - 1, 12, 31),
                             validate_end=date(year, 12, 31))
             for i, year in enumerate(range(START.year, CLEAN.year))]
    history = history_screen(list(ledger.sessions[:boundary]), {"fixture": values[:boundary]},
                             folds, census_n=1)
    clean = (clean_test(list(ledger.sessions[boundary:]), values[boundary:],
                        clean_start=CLEAN, looks=1) if history["passes"] else None)
    return history, clean


@pytest.mark.parametrize(("kind", "open_ratio"), [("stale", 100 / 105 - 1), ("split", -0.5)])
def test_corrupt_open_passes_numeric_gate_but_independent_source_has_no_edge(kind, open_ratio):
    data, ledger = _market(kind)
    _, clean = _looks(ledger)
    assert clean["status"] == "pass"
    cross = price_cross_check(data, ledger.cross_check_trades, hard_max_date=END)
    assert cross["trade_day_coverage"] == 1
    assert cross["fill_field_distributions"]["open"]["mean"] == pytest.approx(open_ratio)
    assert cross["secondary_trade_result"]["mean"] == 0
    truth = _market("honest")[1]
    assert not _looks(truth)[0]["passes"]
    assert all(row.gross_return == 0 and row.net_return < 0 for row in truth.trades)


def test_survivors_alone_reverse_the_screen_but_cannot_be_reported_as_a_clean_pass():
    assert not _looks(_market("complete")[1])[0]["passes"]
    data, ledger = _market("survivors")
    history, clean = _looks(ledger)
    assert clean["status"] == "pass"
    assert ledger.rejected_counts["not_in_universe"] > 0
    # A declaration for the report only: no registration, marker, or census write.
    registration = Registration("fixture", "fixture", "fixture", ("fixture",), 2.0,
                                "fixture", START, CLEAN, SYNTHETIC_COSTS, True)
    row = gross_cost_net(ledger)
    fields = dict(identity="fixture", data=data, costs=SYNTHETIC_COSTS, benchmark=BENCH,
                  variants=[dict(row, variant="fixture", excess_return=row["net_return"],
                                 benchmark_return=0.0, absolute_net_positive=True,
                                 trades=len(ledger.trades), one_sided_t=history["variants"]
                                 ["fixture"]["one_sided_t"])],
                  folds=[], hard_max_date=END, registration=registration, history=history,
                  runtime_seconds=0, worker_count=1, job_count=1, serial_parallel_identical=None)
    assert build_report(**fields)["gate"]["label"] == CANNOT_PASS
    with pytest.raises(ValueError, match="survivor-free"):
        build_report(**fields, clean=clean)


def _long(view, day):
    return {"A": 0.5}


def _short(view, day):
    return {"A": -0.5}


def _paired(view, day):
    return {"A": 0.25, "B": -0.25}


@pytest.mark.parametrize(("close", "terminal", "exit_px", "fallback"),
                         [(87, None, 87, False), (100, 0, 0, False), (None, None, 65, True)])
@pytest.mark.parametrize("weight", [0.5, -0.5])
def test_portfolio_settles_a_delisting_once_and_never_uses_a_post_listing_quote(
        close, terminal, exit_px, fallback, weight):
    days = [date(2000, 1, day) for day in (3, 4, 5, 6, 7)]
    bars = [_bar("B", day, 100, 100) for day in days]
    bars += [Bar("A", days[1], 100, 100, close, close, 1_000_000),
             _bar("A", days[3], 400, 400), _bar("A", days[4], 300, 300)]
    if terminal is not None:
        bars.append(_bar("A", days[2], 100, terminal))
    data = MarketData(PriceSource.declared(source="fixture", bars=bars))
    universe = Universe(data.primary, (ListingInterval("A", days[0], days[2]),
                                       ListingInterval("B", days[0])), delisting_return=-0.35)
    # The last rebalance deliberately schedules an otherwise valid order after delisting.
    strategy = PortfolioStrategy("fixture", "at_close", _long if weight > 0 else _short,
                                 (days[0], days[2]), FillPoint.next_open())
    ledger = simulate_portfolio(strategy, data, universe, days, SYNTHETIC_COSTS, BENCH)
    qty = strategy.initial_capital * weight / 100
    entry_side, exit_side = ("buy", "sell") if weight > 0 else ("sell", "buy")
    def fee(side, px):
        return (calculate(SYNTHETIC_COSTS.primary, side=side, notional=abs(qty) * px,
                          fill_price=px).total if px else 0)

    expected = strategy.initial_capital + qty * (exit_px - 100) - fee(entry_side, 100) - fee(
        exit_side, exit_px)
    row = gross_cost_net(ledger)
    fields = dict(identity="fixture", data=data, costs=SYNTHETIC_COSTS, benchmark=BENCH,
                  variants=[dict(row, variant="fixture", excess_return=row["net_return"],
                                 benchmark_return=0.0, absolute_net_positive=row["net_return"] > 0,
                                 trades=1, one_sided_t=None)],
                  ledger=ledger, folds=[], hard_max_date=days[-1], runtime_seconds=0,
                  worker_count=1, job_count=1, serial_parallel_identical=None)
    assert build_report(**fields)["delisting_fallback_count"] == int(fallback)
    assert build_report(**fields, delisting_fallback_count=9)["delisting_fallback_count"] == 9
    assert ledger.days[-1].nav == pytest.approx(expected)
    assert [row.gross_exposure for row in ledger.days[2:]] == [0, 0, 0]
    assert ledger.days[2].turnover == abs(qty) * exit_px
    assert ledger.days[2].costs_by_profile[SYNTHETIC_COSTS.primary] == pytest.approx(
        fee(exit_side, exit_px))
    assert ("delisting_fallback" if fallback else "delisting") in ledger.days[2].flags
    assert sum(row.turnover for row in ledger.days[3:]) == 0


def test_weekend_delistings_settle_before_monday_marks_and_count_each_fallback():
    thu, fri, sat, mon = (date(2000, 1, day) for day in (6, 7, 8, 10))
    bars = [_bar("C", day, 100, 100) for day in (thu, fri, mon)]
    for name in ("A", "B"):
        bars.extend([Bar(name, fri, 100, 100, None, None, 1_000_000),
                     _bar(name, mon, 999, 999)])
    data = MarketData(PriceSource.declared(source="fixture", bars=bars))
    universe = Universe(data.primary, (ListingInterval("A", thu, sat),
                                       ListingInterval("B", thu, sat), ListingInterval("C", thu)))
    ledger = simulate_portfolio(
        PortfolioStrategy("fixture", "at_close", _paired, (thu,), FillPoint.next_open()),
        data, universe, (thu, mon), SYNTHETIC_COSTS, BENCH)
    monday = ledger.days[-1]
    assert ledger.delisting_fallback_count == 2
    assert monday.gross_exposure == 0
    assert monday.turnover == 35_000  # each $25k leg closes at its declared 30% haircut
    # The equally sized long loss and short gain cancel. Only fees reduce NAV.
    assert monday.nav == pytest.approx(
        ledger.initial_capital - sum(row.costs_by_profile[SYNTHETIC_COSTS.primary]
                                     for row in ledger.days))


def _resize(view, day):
    return {"A": {3: 0.5, 4: 1.0, 5: 0.5}[day.day]}


def _resize_market(reduce, terminal_close, capital=100_000):
    days = [date(2000, 1, day) for day in range(3, 7 if reduce else 6)]
    bars = [_bar("B", day, 100, 100) for day in days]
    bars += [_bar("A", days[1], 100, 100)]
    bars.extend(Bar("A", day, 10, 10, None, terminal_close if day == days[-1] else None,
                    1_000_000) for day in days[2:])
    data = MarketData(PriceSource.declared(source="fixture", bars=bars))
    return simulate_portfolio(
        PortfolioStrategy("fixture", "at_close", _resize, tuple(days[:-1]), FillPoint.next_open(),
                          initial_capital=capital),
        data, Universe(data.primary, (ListingInterval("A", days[0], days[-1]),
                                      ListingInterval("B", days[0]))), days, SYNTHETIC_COSTS, BENCH)


@pytest.mark.parametrize("terminal_close", [None, 0])
def test_shares_added_after_a_close_cannot_exit_at_that_old_close(terminal_close):
    ledger = _resize_market(False, terminal_close)
    entry, final = ledger.days[1:]
    # First lot: 500 shares at 100. New lot: deploy remaining cash at 10.
    new_qty = (ledger.initial_capital - 50_000 - entry.costs_by_profile[SYNTHETIC_COSTS.primary]) / 10
    if terminal_close is None:
        # The earlier lot has an observed eligible close; the addition has none.
        proceeds = 500 * 100 + new_qty * 7
        assert ledger.delisting_fallback_count == 1
    else:
        proceeds = (500 + new_qty) * terminal_close
        assert ledger.delisting_fallback_count == 0
    assert final.nav == pytest.approx(proceeds - final.costs_by_profile[SYNTHETIC_COSTS.primary])
    assert final.gross_exposure == 0


def test_reduced_mixed_lots_without_a_common_close_have_no_unambiguous_value():
    with pytest.raises(ValueError, match="ambiguous.*delisting"):
        _resize_market(True, None)


def test_small_additions_settled_at_the_same_close_pay_one_exit_minimum():
    ledger = _resize_market(False, 10, capital=100)
    entry, final = ledger.days[1:]
    added = (50 - entry.costs_by_profile[SYNTHETIC_COSTS.primary]) / 10
    for profile in (SYNTHETIC_COSTS.primary, *SYNTHETIC_COSTS.sensitivities):
        addition_fee = calculate(profile, side="buy", notional=added * 10, fill_price=10)
        exit_fee = calculate(profile, side="sell", notional=(0.5 + added) * 10, fill_price=10)
        assert final.costs_by_profile[profile] == pytest.approx(addition_fee.total + exit_fee.total)


def test_after_close_print_on_the_last_listing_day_cannot_trade_against_an_earlier_close():
    day = date(2000, 1, 3)
    bar = Bar("A", day, 100, 100, 10, 100, 1_000_000, intraday_closes={"17:00": 10})
    data = MarketData(PriceSource.declared(source="fixture", bars=[bar]))
    with pytest.raises(ValueError, match="earlier terminal auction"):
        simulate_portfolio(
            PortfolioStrategy("fixture", "at_close", _long, "daily", FillPoint.bar_close("17:00")),
            data, Universe(data.primary, (ListingInterval("A", day, day),)),
            [day], SYNTHETIC_COSTS, BENCH)


def _flat_after_entry(view, day):
    return {"A": 0.5} if day == date(2000, 1, 3) else {}


def test_closed_position_has_no_after_close_order_on_its_terminal_day():
    days = [date(2000, 1, day) for day in (3, 4, 5)]
    bars = [Bar("A", day, 100, 100, 100, 100, 1_000_000, intraday_closes={"17:00": 100})
            for day in days]
    data = MarketData(PriceSource.declared(source="fixture", bars=bars))
    ledger = simulate_portfolio(
        PortfolioStrategy("fixture", "at_close", _flat_after_entry, "daily", FillPoint.bar_close("17:00")),
        data, Universe(data.primary, (ListingInterval("A", days[0], days[-1]),)),
        days, SYNTHETIC_COSTS, BENCH)
    assert [row.turnover for row in ledger.days] == [50_000, 50_000, 0]
    assert not ledger.days[-1].flags
