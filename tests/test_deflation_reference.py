"""Synthetic multiplicity audits, independent of the normal and moment implementations."""
import math
from statistics import fmean, stdev, variance

import numpy as np
import pytest

from farm.p16_statistics import comparable_trial_variance
from farm.stats import inference
from farm.study.census import TrialRow
from tests.test_p16_statistics import EPOCH, _dates, _dsr


def _normal(z):
    return math.erfc(-z / math.sqrt(2)) / 2


def _quantile(p):
    lo, hi = -12.0, 12.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if _normal(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _reference(returns, trials, dispersion):
    mean = fmean(returns)
    centered = [x - mean for x in returns]
    m2, m3, m4 = [fmean(v ** order for v in centered) for order in (2, 3, 4)]
    g = 0.5772156649015329
    hurdle = math.sqrt(dispersion) * (
        (1 - g) * _quantile(1 - 1 / trials) + g * _quantile(1 - 1 / (math.e * trials))
    ) if trials > 1 else 0.0
    sr = mean / stdev(returns)
    d = 1 - m3 / m2 ** 1.5 * sr + (m4 / m2 ** 2 - 1) * sr ** 2 / 4
    return _normal((sr - hurdle) * math.sqrt((len(returns) - 1) / d)), sr, hurdle


def _inventory(ids):
    return {"status": "complete", "selection_trial_count": len(ids),
            "selection_trial_ids": sorted(ids), "register_sha256": "a" * 64}


def _trials(streams):
    return comparable_trial_variance([
        {"trial_id": name, "observation_dates": _dates(len(sample)), "returns": sample,
         "horizon": 5, "cost_basis": "h5-v1"} for name, sample in streams.items()
    ], candidate_trial_id="candidate", epoch_session=EPOCH)


def test_only_compatible_series_contribute_variance_but_all_counted_trials_set_hurdle():
    sample = [-0.031, 0.012, -0.008, 0.033, 0.004] * 12
    streams = {"candidate": sample, "other": [-0.012, 0.023, -0.01, 0.002, 0.031] * 12}
    disp = _trials(streams)
    v = variance(fmean(xs) / stdev(xs) for xs in streams.values())
    assert disp["trial_sharpe_variance"] == pytest.approx(v)
    probabilities = []
    for missing_trials in (0, 4, 30):
        ids = [*streams, *(f"unmeasured-{i}" for i in range(missing_trials))]
        expected = _reference(sample, len(ids), v)
        assert inference.deflated_sharpe(np.array(sample), len(ids), v) == pytest.approx(expected)
        actual = _dsr(sample, _inventory(ids), disp)
        assert actual["status"] == "available"
        assert (actual["probability"], actual["sharpe"], actual["sr0"]) == pytest.approx(expected)
        probabilities.append(actual["probability"])
    assert probabilities[0] > probabilities[1] > probabilities[2]


def test_six_identical_trial_sharpes_do_not_establish_dispersion():
    sample = [0.01, 0.02, -0.01] * 20
    streams = {name: sample for name in ["candidate", *"abcde"]}
    disp = _trials(streams)
    result = _dsr(sample, _inventory(streams), disp)
    assert result["status"] == "dispersion_unavailable" and result["probability"] is None


def test_comparison_cannot_use_an_uncounted_peer_to_establish_dispersion():
    sample = [0.01, 0.02, -0.01] * 20
    disp = _trials({"candidate": sample, "not-counted": [0.011, 0.021, -0.011] * 20})
    with pytest.raises(ValueError, match="counted trial"):
        _dsr(sample, _inventory(["candidate", "actual-peer"]), disp)


def test_comparison_cannot_omit_its_measurable_candidate_from_dispersion():
    sample = [0.01, 0.02, -0.01] * 20
    disp = _trials({"candidate": sample, "first": [0.011, 0.021, -0.011] * 20})
    disp["compatible_trial_ids"] = ["first", "second"]
    with pytest.raises(ValueError, match="candidate"):
        _dsr(sample, _inventory(["candidate", "first", "second"]), disp)


@pytest.mark.parametrize("value", [0.1, -0.1])
def test_zero_variance_does_not_depend_on_decimal_representation(value):
    x = np.full(60, value)
    assert stdev(x) == 0
    dsr, sr, hurdle = inference.deflated_sharpe(x, 10)
    assert math.isnan(dsr) and (sr, hurdle) == (0, 0)
    stats = inference.compute(x, x, 1.0, 10)
    assert stats.std == 0 and math.isnan(stats.t_stat) and math.isnan(stats.sharpe_per_trade)


@pytest.mark.parametrize("count", [0, -1, True, 1.5])
def test_invalid_census_cannot_become_a_one_trial_hurdle(count):
    with pytest.raises(ValueError, match="trial count"):
        inference.deflated_sharpe(np.array([0.01, -0.02, 0.04]), count)


@pytest.mark.parametrize("count", [True, 1.5, math.nan])
def test_census_rows_require_integral_counts_before_any_write(count):
    with pytest.raises(ValueError, match="census N"):
        TrialRow("fixture", "r", "a", "1", "development", "complete", count,
                 "s", "p", "v", "{}", "d")


@pytest.mark.parametrize("gross,net", [([0, 0.1, -0.2], [0.1, -0.2]),
                                       ([0, math.inf], [0, 0.2])])
def test_gross_and_net_returns_cannot_report_unpaired_or_nonfinite_evidence(gross, net):
    with pytest.raises(ValueError, match="returns"):
        inference.compute(np.array(gross), np.array(net), 1.0, None)


@pytest.mark.parametrize("var", [-0.1, math.inf, math.nan])
def test_invalid_trial_dispersion_is_not_a_hurdle(var):
    with pytest.raises(ValueError, match="variance"):
        inference.expected_max_sharpe(var, 2)


@pytest.mark.parametrize("n,skew,kurt", [(1, 0, 3), (60, math.nan, 3), (60, 4, 1)])
def test_impossible_moments_do_not_yield_a_psr(n, skew, kurt):
    with pytest.raises(ValueError):
        inference.probabilistic_sharpe(0.3, 0, n, skew, kurt)


def test_two_point_empirical_distribution_keeps_existing_psr_floor():
    # Equality in Pearson's moment inequality is feasible on a two-point law.
    low = 0.0026852747322257797
    x = np.r_[np.full(10, low), np.full(2, low + 0.01)]
    dsr, sr, hurdle = inference.deflated_sharpe(x, 2)
    assert dsr == 1.0 and sr > hurdle
    _, _, skew, kurt = inference._moments(x)
    near = sr - 1e-7
    assert inference.probabilistic_sharpe(sr, near, len(x), skew, kurt) == pytest.approx(
        _normal((sr - near) * math.sqrt(len(x) - 1) / 1e-6))


def test_iid_interval_counts_numpy_numbers_but_refuses_infinity_and_invalid_confidence():
    rows = np.array([1, 2, 3, 4], dtype=np.int32)
    assert inference.bootstrap_ci(rows, seed=12) == inference.bootstrap_ci(rows.tolist(), seed=12)
    with pytest.raises(ValueError, match="finite"):
        inference.bootstrap_ci([1, 2, np.inf])
    with pytest.raises(ValueError, match="confidence"):
        inference.bootstrap_ci([1, 2, 3], conf=0)


def selected_null_diagnostics():
    """DSR-only diagnostic, not the history screen or a clean sequential test."""
    innovations = np.random.default_rng(8031).normal(size=(2_000, 12, 80))
    counts = {}
    for rho in (0.0, 0.4):
        paths = innovations.copy()
        for day in range(1, paths.shape[2]):
            paths[:, :, day] = (rho * paths[:, :, day - 1]
                                + math.sqrt(1 - rho**2) * innovations[:, :, day])
        best = (paths.mean(axis=2) / paths.std(axis=2, ddof=1)).argmax(axis=1)
        winners = paths[np.arange(len(paths)), best]
        counts[rho] = [sum(inference.deflated_sharpe(x, n)[0] > 0.95 for x in winners)
                       for n in (1, paths.shape[1])]
        for sample in winners[:8]:
            native = inference.deflated_sharpe(sample, paths.shape[1])
            assert native == pytest.approx(_reference(sample, paths.shape[1], 1 / (len(sample) - 1)))
    return counts


def test_selected_null_dsr_changes_with_trial_count_and_serial_dependence():
    iid, serial = selected_null_diagnostics().values()
    assert 0 < iid[1] < iid[0] and 0 < serial[1] < serial[0]
    assert iid[1] < serial[1]
