"""Synthetic comparisons for the inactive monthly statistics reader."""
import math

import numpy as np
import pytest

from farm.walkforward import monthly as frozen
from farm.walkforward import monthly_v2 as reader


def _rows(values):
    return [{"month": f"{2016 + i // 12}-{i % 12 + 1:02d}", "excess": v}
            for i, v in enumerate(values)]


def _evaluate(rows, n_trials=1):
    return reader.evaluate_excess(rows, n_trials=n_trials)


def _fold(index, start, end, points):
    return {"index": index, "split_date": start, "validate_end": end, "status": "ok",
            "validate_monthly_equity": points}


@pytest.mark.parametrize("missing", [None, math.nan])
def test_unobserved_ends_remove_both_incident_returns(missing):
    pts = [("2020-01", 100), ("2020-02", missing), ("2020-03", 110), ("2020-04", 121)]
    assert reader.monthly_returns(pts) == [("2020-04", pytest.approx(11 / 110))]


def test_nonmonotone_equity_points_refuse_to_overwrite_a_month():
    with pytest.raises(ValueError, match="month"):
        reader.monthly_returns([("2020-01", 10), ("2020-02", 11), ("2020-02", 12)])


def test_infinite_equity_cannot_be_a_measurement():
    with pytest.raises(ValueError, match="finite"):
        reader.monthly_returns([("2020-01", 10), ("2020-02", math.inf)])


@pytest.mark.parametrize("side", [0, 1])
def test_duplicate_fold_identity_refused_on_either_side(side):
    fold = _fold(1, "2019-12-31", "2020-01-31", [("2019-12", 10), ("2020-01", 11)])
    pair = [{"folds": [fold]}, {"folds": [fold]}]
    pair[side]["folds"].append(dict(fold, validate_monthly_equity=[("2019-12", 10), ("2020-01", 1)]))
    with pytest.raises(ValueError, match="fold"):
        reader.paired_excess(*pair, exclude=set())


def test_overlapping_folds_cannot_count_the_same_return_twice():
    pts = [("2019-12", 10), ("2020-01", 11), ("2020-02", 12), ("2020-03", 13)]
    result = {"folds": [_fold(1, "2019-12-31", "2020-02-29", pts[:3]),
                        _fold(2, "2020-01-31", "2020-03-31", pts[1:])]}
    with pytest.raises(ValueError, match="month"):
        reader.paired_excess(result, result, exclude=set())
    assert [(r["month"], r["excess"]) for r in reader.paired_excess(result, result, exclude={1})
            ] == [("2020-02", 0), ("2020-03", 0)]


def test_only_returns_inside_the_declared_fold_can_be_paired():
    pts = [("2019-12", 10), ("2020-01", 11), ("2020-02", 12)]
    tape = {"folds": [_fold(1, "2019-12-31", "2020-01-31", pts)]}
    with pytest.raises(ValueError, match="outside"):
        reader.paired_excess(tape, tape, exclude=set())


def test_pairing_uses_only_the_intersection_of_adjacent_observed_months():
    labels = ["2019-12", "2020-01", "2020-02", "2020-03", "2020-04"]
    def tape(equity):
        return {"folds": [_fold(1, "2019-12-31", "2020-04-30", list(zip(labels, equity, strict=True)))]}
    rows = reader.paired_excess(tape([10, 20, None, 40, 20]), tape([10, 15, 12, 10, 20]),
                                exclude=set())
    assert [(r["month"], r["excess"]) for r in rows] == [("2020-01", 0.5), ("2020-04", -1.5)]
    with pytest.raises(ValueError, match="consecutive"):
        _evaluate(rows)


@pytest.mark.parametrize("bad", [None, math.nan, math.inf])
def test_missing_or_invalid_observation_cannot_qualify_a_sample(bad):
    with pytest.raises(ValueError, match="finite"):
        _evaluate(_rows([0.01, 0.02] * 11 + [0.01, bad]))


def test_missing_calendar_month_cannot_become_one_lag():
    rows = _rows([0.01, 0.02] * 12)
    del rows[1]
    with pytest.raises(ValueError, match="consecutive"):
        _evaluate(rows)


@pytest.mark.parametrize("n_trials", [False, 0, 1.5])
def test_invalid_trial_count_cannot_produce_a_different_count_in_dsr(n_trials):
    with pytest.raises(ValueError, match="trial"):
        _evaluate(_rows([0.01, 0.02, -0.03]), n_trials)


def test_zero_variance_is_not_newey_west_corroboration():
    # Every demeaned observation is zero, thus every lag covariance is zero.
    result = _evaluate(_rows([0.01] * 30))
    assert result["nw"]["se"] == 0 and math.isnan(result["nw"]["t"])
    assert result["sharpe_monthly"] is None and result["dsr"] is None
    assert (result["median_ci"]["lo"], result["median_ci"]["hi"]) == (0.01, 0.01)
    assert frozen.verdict(result) == "INDISTINGUISHABLE"


def test_bartlett_known_answer():
    # Centered on 3, lag 0..3 covariance numerators are 10, 4, -1, -4.
    # Bartlett weights 1, 3/4, 1/2, 1/4 give SE^2 = 13/25.
    nw = _evaluate(_rows([1, 2, 3, 4, 5]))["nw"]
    assert nw["se"] == pytest.approx(math.sqrt(13) / 5)
    assert nw["t"] == pytest.approx(15 / math.sqrt(13))


def test_block_bootstrap_mean_mse_matches_conditional_variance():
    x = np.repeat([-2., 0., 1., 3.], 5)
    n, block, draws = len(x), frozen.MEAN_BLOCK_MONTHS, 16_384
    d = x - x.mean()
    # At lag h, a restart gives independent indices; no restart gives a shifted
    # circular tape with probability q^h. Count n-h pairs at this lag.
    expected = (np.mean(d * d) + 2 * sum((1 - h/n) * (1 - 1/block)**h
                * np.mean(d * np.roll(d, h)) for h in range(1, n))) / n
    indices = frozen.stationary_bootstrap_indices(n, draws, block, np.random.default_rng(902))
    squared_error = (x[indices].mean(axis=1) - x.mean()) ** 2
    assert abs(squared_error.mean() - expected) < 5 * squared_error.std(ddof=1) / math.sqrt(draws)
