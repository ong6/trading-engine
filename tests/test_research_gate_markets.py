"""Known-answer audit of P28 using in-memory markets, not registrations or store data."""
from bisect import bisect_left
from datetime import date, timedelta
from math import sqrt
from statistics import NormalDist

import numpy as np
import pytest

from farm.study.benchmark import Benchmark, money_excess
from farm.study.costs import CostSelection
from farm.study.data import Bar, MarketData, PriceSource
from farm.study.gate import clean_test, history_screen
from farm.study.simulate import simulate_portfolio
from farm.study.spec import FillPoint, PortfolioStrategy
from farm.study.universe import ListingInterval, Universe
from farm.walkforward.protocol import Fold


def _half_year(year, month):
    # Exactly 126 weekday sessions per half year, matching P28's Monte Carlo clock.
    start = date(year, month, 1)
    days = (start + timedelta(days=i) for i in range(182))
    return [day for day in days if day.weekday() < 5][:126]


SEEDS = range(384)
IRS = (0.0, 1.2)
CLEAN_START = date(2016, 1, 1)
DAYS = [_half_year(2000, 7)[-1], *(d for y in range(2001, 2020)
        for month in (1, 7) for d in _half_year(y, month)), date(2020, 1, 2)]
CLEAN_INDEX = bisect_left(DAYS, CLEAN_START)
FOLDS = [Fold(y - 2000, date(2000, 1, 1), date(y - 1, 12, 31), date(y, 12, 31))
         for y in range(2001, 2016)]
COSTS = CostSelection("ibkr_size_v1", ("ibkr_size_harsh_v1",))
WEIGHT = 0.999  # Leave cash for the next-open fee, including in the negative control.


def _buy(view, session):
    assert view.value("SYN", "close") > 0
    return {"SYN": WEIGHT}


def _native_path(seed, ir):
    # Warm-up bars supply the real order's trailing cost inputs. No invented fill,
    # outcome-dependent feature, or leakage of warm-up returns into the verdict.
    warmup = _half_year(2000, 7)[-61:-1]
    dates = warmup + DAYS
    shocks = np.random.default_rng(seed).standard_normal(len(dates))
    close = 100.0 * np.cumprod(1 + 0.01 * (shocks + ir / sqrt(252)))
    opens = np.r_[100.0, close[:-1]]
    bars = (bar for d, o, c in zip(dates, opens, close, strict=True) for bar in (
        Bar("SYN", d, o, max(o, c), min(o, c), c, 1e9 / c),
        Bar("INDEX", d, 100.0, 100.0, 100.0, 100.0, 1e7)))
    source = PriceSource.declared(source="synthetic-iid", bars=bars)
    data = MarketData(source)
    universe = Universe(source, [ListingInterval(name, dates[0]) for name in source.tickers])
    strategy = PortfolioStrategy("known-answer", "at_close", _buy, (DAYS[0],),
                                 FillPoint.next_open(), dividend_withholding=0.30)
    ledger = simulate_portfolio(strategy, data, universe, DAYS, COSTS, Benchmark("cash"))
    excess = money_excess(ledger, data, "INDEX")
    entry = ledger.days[1]
    notional = ledger.initial_capital * WEIGHT
    assert entry.session == DAYS[1] and entry.turnover == pytest.approx(notional)
    assert not any(row.flags or (row.turnover and row is not entry) for row in ledger.days)
    fee = entry.costs_by_profile[COSTS.primary]
    assert 0 < fee < entry.costs_by_profile[COSTS.sensitivities[0]]
    # Independent NAV identity: shares are fixed from the next open, the one
    # fee is paid that day, and a flat index has no return on any session.
    cash = ledger.initial_capital - notional - fee
    assert cash > 0
    nav = np.r_[ledger.initial_capital, cash + (notional / opens[-len(DAYS) + 1])
                * close[-len(DAYS) + 1:]]
    np.testing.assert_allclose(excess, np.r_[0, np.diff(nav) / nav[:-1]], atol=1e-13, rtol=0)
    return excess


def _verdict(seed, ir):
    excess = _native_path(seed, ir)
    hist = history_screen(DAYS[1:CLEAN_INDEX], {"book": excess[1:CLEAN_INDEX]},
                          FOLDS, census_n=1)
    if not hist["passes"]:
        return "history_fail"
    return clean_test(DAYS[CLEAN_INDEX:], excess[CLEAN_INDEX:],
                      clean_start=CLEAN_START, looks=5)["status"]


def _wilson(k, n):
    z = NormalDist().inv_cdf(0.975)
    p = k / n
    center = p + z*z/(2*n)
    radius = z * sqrt(p*(1-p)/n + z*z/(4*n*n))
    return max(0, (center-radius)/(1+z*z/n)), min(1, (center+radius)/(1+z*z/n))


def measure_markets():
    """Offline measurement; each seed is a new independent market, paired across IRs."""
    from collections import Counter

    for ir in IRS:
        counts = Counter(_verdict(seed, ir) for seed in SEEDS)
        k, n = counts["pass"], len(SEEDS)
        print(f"IR={ir} pass={k}/{n} rate={k/n:.4%} Wilson95={_wilson(k, n)} {counts=}",
              flush=True)


def test_native_market_reaches_history_and_clean_verdicts():
    assert CLEAN_INDEX - 1 == 15 * 252 and len(DAYS) - CLEAN_INDEX - 1 == 4 * 252
    # Deterministic high-signal controls test the wiring, not statistical power.
    assert _verdict(0, -5.0) == "history_fail"
    assert _verdict(0, 5.0) == "pass"
