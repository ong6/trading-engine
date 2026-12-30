"""Known answers for the inactive estimates; no study or trial inputs."""
import math
from datetime import date, timedelta
from statistics import mean, stdev

import numpy as np
import pytest

from farm.study.benchmark import Benchmark
from farm.study.cross_section_v2 import (
    clustered_trade_stats,
    compare,
    match_cells,
    session_estimates,
    skill_excess,
)
from farm.study.stats import TradeObservation, volatility_neutral_spread

DAY = date(2024, 1, 2)


def _cluster(groups, copies=1):
    return clustered_trade_stats(
        TradeObservation(DAY + timedelta(days=i), x, 100, None)
        for i, group in enumerate(groups) for x in group for _ in range(copies))


def test_identical_cluster_means_have_no_between_session_precision():
    result = _cluster([[0.01, 0.02] * i for i in (1, 2, 3)])
    assert result["se"] == 0
    assert math.isnan(result["one_sided_t"])


def test_unequal_clusters_exact_sandwich_and_within_date_replication():
    # In eighths: total 12 across six trades, so the three cluster sums
    # of deviations from 2 are -4, 8 and -4. CR1 variance is
    # (3/2) * (16+64+16) / (6*8)^2 = 1/16.
    groups = [[-2/8], [2/8, 4/8, 8/8], [0, 0]]
    for copies in (1, 7):
        result = _cluster(groups, copies)
        assert result["n"] == 6 * copies and result["entry_session_clusters"] == 3
        assert result["mean"] == 1/4
        assert result["se"] == pytest.approx(1/4)
        assert result["one_sided_t"] == pytest.approx(1)


def test_distinct_adjacent_floats_do_not_collapse_to_equal_cluster_means():
    x, y = 0.01, math.nextafter(0.01, math.inf)
    result = _cluster([[x], [y]])
    assert result["se"] == pytest.approx((y - x) / 2, rel=1e-14, abs=0)


def test_session_sample_with_zero_variance_has_no_t_or_sharpe():
    days = [DAY + timedelta(days=i) for i in range(3)]
    result = session_estimates(days, [0.003] * 3, census_n=1)
    assert result["se"] == 0
    assert result["mean"] == 0.003
    assert all(math.isnan(result[key]) for key in
               ("one_sided_t", "sharpe_annual", "sharpe_per_session", "deflated_sharpe"))
    assert result["sr0"] == 0  # one trial, no selection hurdle


@pytest.mark.parametrize("offsets", [(0, 1, 1), (2, 1, 0)])
def test_session_estimates_require_ordered_unique_dates(offsets):
    with pytest.raises(ValueError, match="ordered|sorted"):
        session_estimates([DAY + timedelta(days=i) for i in offsets], [-0.1, 0.1, 0], census_n=1)


def test_session_mean_and_sample_se_are_per_period():
    # Hand-calculated for [0, 1, 2] in eighths: sample variance = 1/64.
    days = [DAY + timedelta(days=i) for i in range(3)]
    result = session_estimates(days, [0, 1/8, 2/8], census_n=1)
    assert result["mean"] == 1/8
    assert result["se"] == pytest.approx(1 / (8 * math.sqrt(3)))
    assert result["one_sided_t"] == pytest.approx(math.sqrt(3))
    assert result["sharpe_annual"] == pytest.approx(math.sqrt(252))


def test_two_observations_can_have_a_sharpe_but_not_a_dsr():
    result = session_estimates([DAY, DAY + timedelta(days=1)], [0, 1/8], census_n=1)
    assert result["sharpe_per_session"] == pytest.approx(1 / math.sqrt(2))
    assert result["sharpe_annual"] == pytest.approx(math.sqrt(126))
    assert math.isnan(result["deflated_sharpe"])


def test_matched_skill_with_short_and_absent_unheld_peer():
    weights = [[0.5, 0, 0, 0, -0.25]]
    returns = [[0.2, -0.1, np.nan, -0.2, 0.4]]
    cells = [[0, 0, 0, 1, 1]]
    # Matched means 0.05, 0.10; 0.5*(0.2-0.05) - 0.25*(0.4-0.10) = 0.
    assert skill_excess(weights, returns, cells) == pytest.approx([0])
    weights[0][2] = 0.1
    with pytest.raises(ValueError, match="no return"):
        skill_excess(weights, returns, cells)


@pytest.mark.parametrize(("weight", "peer"), [(np.nan, 0), (np.inf, 0), (1, np.inf)])
def test_nonfinite_weight_or_infinite_unheld_peer_is_not_skill(weight, peer):
    with pytest.raises(ValueError, match="finite"):
        skill_excess([[weight, 0, 0]], [[0.02, peer, 0]], [[0, 0, 0]])


def test_empty_comparison_is_not_an_observed_zero_return():
    with pytest.raises(ValueError, match="observed|empty"):
        compare([], [], Benchmark("cash"))
    assert compare([0], [0], Benchmark("cash")).excess_return == 0


def test_no_bucket_count_cannot_silently_merge_liquidity_tiers():
    liquidity = [100] * 6 + [1e8] * 6
    with pytest.raises(ValueError, match="bucket"):
        match_cells(liquidity, np.ones(12), np.ones(12), buckets=0)
    assert len(set(match_cells(liquidity, np.ones(12), np.ones(12), buckets=1))) == 2


def test_registered_spread_scores_periods_and_shares_tied_score_slots():
    periods = np.repeat(range(3), 8)
    scores = np.tile([0, 1, 1, 2], 6)
    risk = np.tile(np.arange(8), 3)
    changes = np.array([0.5, 0.25, -0.125])
    # Two names in each tail: both tied names get half a slot and cancel.
    # A period-wide additive shock also cancels.
    returns = np.tile([0, 0.25, 0.75, 1], 6) * changes[periods] + periods / 8
    observed = volatility_neutral_spread(periods, scores, returns, risk, buckets=2)
    spread = changes / 2
    assert observed["periods"] == 3
    assert observed["mean_spread"] == pytest.approx(mean(spread))
    assert observed["se"] == pytest.approx(stdev(spread) / math.sqrt(3))
    assert observed["one_sided_t"] == pytest.approx(mean(spread) / (stdev(spread) / math.sqrt(3)))
