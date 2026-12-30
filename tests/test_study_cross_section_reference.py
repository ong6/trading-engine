"""Independent small-panel arithmetic for trade clusters and matched comparisons."""
import math
from datetime import date, timedelta
from fractions import Fraction
from statistics import NormalDist, mean, stdev

import numpy as np
import pandas as pd
import pytest

from farm.study.benchmark import Benchmark, compare, match_cells, skill_excess
from farm.study.stats import (
    TradeObservation,
    calendar_statistics,
    clustered_trade_stats,
    fold_statistics,
    volatility_neutral_spread,
)
from farm.walkforward.protocol import Fold


def test_unequal_cluster_sizes_and_within_session_replication():
    # Exact intercept-only sandwich variance. Trades in a date share a shock;
    # copying each observation does not supply more independent dates.
    day = date(2023, 5, 1)
    groups = [[-9], [4, 2, 3, 7], [-1, 4], [6, 1, 8]]
    bps = [list(map(lambda x: Fraction(x, 10000), group)) for group in groups]
    n = sum(map(len, bps))
    centre = sum(map(sum, bps)) / n
    variance = (Fraction(len(bps), len(bps) - 1) / n**2
                * sum((sum(group) - len(group) * centre)**2 for group in bps))
    for copies in (1, 10):
        observed = clustered_trade_stats(
            TradeObservation(day + timedelta(days=i), float(x), 100, None)
            for i, group in enumerate(bps) for x in group for _ in range(copies))
        assert observed["n"] == copies * n and observed["entry_session_clusters"] == len(bps)
        assert observed["mean"] == pytest.approx(float(centre))
        assert observed["se"] == pytest.approx(math.sqrt(variance))
        assert observed["one_sided_t"] == pytest.approx(float(centre) / math.sqrt(variance))


def test_exactly_constant_nonbinary_returns_do_not_establish_precision():
    days = [date(2023, 4, i) for i in (3, 4, 5)]
    values = [0.003] * len(days)
    fold = Fold(1, date(2021, 1, 1), date(2022, 1, 1), date(2024, 1, 1))
    cluster = clustered_trade_stats(
        TradeObservation(d, v, 100, None) for d, v in zip(days, values, strict=True))
    calendar = calendar_statistics(days, values, census_n=1, bootstrap_draws=50)
    for result in (cluster, calendar, fold_statistics(days, values, [fold])["folds"][0]):
        assert result["mean"] == pytest.approx(values[0]) and result["se"] == 0
        assert math.isnan(result["one_sided_t"])
    assert math.isnan(calendar["sharpe_annual"])


def test_identical_cluster_means_do_not_inherit_within_cluster_variance():
    result = clustered_trade_stats(
        TradeObservation(date(2023, 4, day), value, 100, None)
        for day in (3, 4, 5) for value in (0.01, 0.02))
    assert result["se"] == 0 and math.isnan(result["one_sided_t"])


def test_calendar_statistics_refuses_to_count_one_session_twice():
    with pytest.raises(ValueError, match="sorted and unique"):
        calendar_statistics([date(2023, 4, 3)] * 3, [-0.01, 0.01, 0.02], census_n=1)


def _weighted_tail(score, realized, slots, high):
    remaining = slots
    total = 0
    for value in sorted(set(score), reverse=high):
        tied = realized[score == value]
        take = min(remaining, len(tied))
        total += take * mean(tied)
        remaining -= take
        if not remaining:
            return total / slots
    raise AssertionError("fixture cannot fill tail")


def test_score_boundary_ties_and_common_period_shocks_match_scalar_reference():
    rng = np.random.default_rng(718)
    periods, names, buckets = 12, 60, 3
    scores = rng.integers(0, 6, (periods, names))
    risk = rng.normal(size=(periods, names))
    returns = rng.normal(0, 0.02, (periods, 1)) + 0.001 * scores + rng.normal(0, 0.01, risk.shape)
    observed = volatility_neutral_spread(np.repeat(range(periods), names), scores.ravel(),
                                         returns.ravel(), risk.ravel(), buckets=buckets)
    spreads, ics = [], []
    for score, realized, vol in zip(scores, returns, risk, strict=True):
        # Distinct risk here: the frozen contract has no tie convention for risk.
        cells = np.array_split(np.argsort(vol), buckets)
        spreads.append(mean(
            _weighted_tail(score[cell], realized[cell], len(cell)//buckets, True)
            - _weighted_tail(score[cell], realized[cell], len(cell)//buckets, False) for cell in cells))
        ics.append(pd.Series(score).rank().corr(pd.Series(realized).rank()))
    se = stdev(spreads) / math.sqrt(periods)
    assert observed["mean_spread"] == pytest.approx(mean(spreads))
    assert observed["se"] == pytest.approx(se)
    assert observed["one_sided_t"] == pytest.approx(mean(spreads) / se)
    assert observed["rank_ic"] == pytest.approx(mean(ics))


def test_skill_returns_match_scalar_same_cell_reference_with_missing_peers():
    rng = np.random.default_rng(718)
    cells = np.tile(np.repeat(range(3), 5), (20, 1))
    returns = rng.normal(size=cells.shape)
    weights = rng.normal(size=cells.shape)
    weights[:, 7:11] = 0
    returns[:, 7:11] = np.nan
    expected = [sum(w * (r - mean(row[(group == cell) & np.isfinite(row)]))
                    for r, w, cell in zip(row, weight, group, strict=True) if w != 0)
                for row, weight, group in zip(returns, weights, cells, strict=True)]
    assert skill_excess(weights, returns, cells) == pytest.approx(expected)
    weights[0, 8] = 1
    with pytest.raises(ValueError, match="no matched comparator or no return"):
        skill_excess(weights, returns, cells)


@pytest.mark.parametrize(("weight", "peer"), [(np.nan, 0), (np.inf, 0), (1, np.inf)])
def test_infinite_peer_or_nonfinite_weight_cannot_report_skill(weight, peer):
    with pytest.raises(ValueError, match="finite"):
        skill_excess([[weight, 0, 0]], [[0.01, peer, -0.02]], [[0, 0, 0]])


def test_no_returns_or_zero_buckets_cannot_produce_comparisons():
    with pytest.raises(ValueError, match="at least one"):
        compare([], [], Benchmark("cash"))
    with pytest.raises(ValueError, match="buckets"):
        match_cells(np.r_[[100.] * 6, [1e8] * 6], np.ones(12), np.ones(12), buckets=0)


def tiny_panel_size(draws=4096):
    """Bounded replay of P28's declared normal cutoff with only three Gaussian periods."""
    rng = np.random.default_rng(731)
    rank, period = np.tile(np.arange(25), 3), np.repeat(np.arange(3), 25)
    passed = 0
    cutoff = NormalDist().inv_cdf(0.95)
    for _ in range(draws):
        shocks = rng.normal(0, 0.01, 3)
        returns = shocks[period] * (rank % 5) / 4
        observed = volatility_neutral_spread(period, rank, returns, rank)
        expected = mean(shocks) / (stdev(shocks) / math.sqrt(3))
        assert observed["one_sided_t"] == pytest.approx(expected)
        assert observed["positive"] == (expected >= cutoff)
        passed += int(observed["positive"])
    # Under the Gaussian null the t ratio has two degrees of freedom.
    exact = (1 - cutoff / math.sqrt(2 + cutoff**2)) / 2
    return {"passes": passed, "panels": draws, "rate": passed / draws, "exact_t2_tail": exact}


def test_three_period_precheck_scores_periods_not_individual_names():
    result = tiny_panel_size(draws=24)
    assert result["exact_t2_tail"] > 0.1
