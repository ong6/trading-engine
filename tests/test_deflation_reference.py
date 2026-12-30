"""Independent arithmetic on synthetic return streams, not a registration replay."""
import math
from statistics import fmean, stdev, variance

import numpy as np
import pytest

from farm.p16_deflation_v2 import evaluate
from farm.stats.deflation_v2 import deflated_sharpe
from tests.test_p16_statistics import EPOCH, _dates


def _cdf(x):
    return math.erfc(-x / math.sqrt(2)) / 2


def _quantile(p):
    lo, hi = -12, 12
    for _ in range(60):
        mid = (lo + hi) / 2
        if _cdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _reference(sample, count, var):
    gamma = 0.5772156649015329
    hurdle = math.sqrt(var) * ((1 - gamma) * _quantile(1 - 1 / count)
                               + gamma * _quantile(1 - 1 / (math.e * count))) if count > 1 else 0
    mean = fmean(sample)
    m2, m3, m4 = [fmean((x - mean) ** order for x in sample) for order in (2, 3, 4)]
    sr = mean / stdev(sample)
    d = 1 - m3 / m2**1.5 * sr + (m4 / m2**2 - 1) * sr**2 / 4
    return _cdf((sr - hurdle) * math.sqrt((len(sample) - 1) / max(1e-12, d))), sr, hurdle


def _p16(streams, counted):
    dates = _dates(len(streams["candidate"]))
    rows = [{"trial_id": name, "observation_dates": dates, "returns": sample,
             "horizon": 5, "cost_basis": "fixture"} for name, sample in streams.items()]
    inventory = {"status": "complete", "selection_trial_count": len(counted),
                 "selection_trial_ids": sorted(counted), "register_sha256": "a" * 64}
    return evaluate(rows, candidate_trial_id="candidate", epoch_session=EPOCH,
                    trial_inventory=inventory)


def test_all_counted_trials_set_hurdle_only_comparable_series_set_variance():
    sample = [-0.031, 0.012, -0.008, 0.033, 0.004] * 12
    peer = [-0.012, 0.023, -0.01, 0.002, 0.031] * 12
    var = variance([fmean(xs) / stdev(xs) for xs in (sample, peer)])
    for extra in (0, 4, 30):
        names = ["candidate", "peer", *(f"unmeasured-{i}" for i in range(extra))]
        expected = _reference(sample, len(names), var)
        assert deflated_sharpe(np.array(sample), len(names), var) == pytest.approx(expected)
        result = _p16({"candidate": sample, "peer": peer}, names)
        assert result["trials"] == len(names) and result["compatible_trials"] == 2
        assert result["trial_sharpe_variance"] == pytest.approx(var)
        assert (result["probability"], result["sharpe"], result["sr0"]) == pytest.approx(expected)


@pytest.mark.parametrize("permute", [False, True])
def test_identical_measured_sharpes_have_zero_dispersion(permute):
    sample = [0.01, 0.02, -0.01] * 20
    rng = np.random.default_rng(123)
    streams = {name: rng.permutation(sample) if permute else sample for name in ["candidate", *"abcde"]}
    result = _p16(streams, streams)
    assert result["status"] == "dispersion_unavailable" and result["probability"] is None


def test_uncounted_peer_cannot_supply_dispersion():
    with pytest.raises(ValueError, match="counted"):
        _p16({"candidate": [-1, 1] * 30, "stranger": [-1, 2] * 30}, ["candidate", "peer"])


@pytest.mark.parametrize("value", [0.1, -0.1, 0])
def test_constant_series_has_no_sharpe_but_hurdle_is_independent(value):
    dsr, sr, hurdle = deflated_sharpe(np.full(60, value), 2)
    assert math.isnan(dsr) and math.isnan(sr)
    assert hurdle == pytest.approx(_reference([-1, 1] * 30, 2, 1 / 59)[2])


@pytest.mark.parametrize(("n", "var"), [(0, None), (True, 0.01), (1.5, None),
                                         (1, -1), (3, math.nan), (3, math.inf)])
def test_invalid_inputs_never_supply_a_hurdle(n, var):
    with pytest.raises(ValueError):
        deflated_sharpe(np.array([-1, 1] * 5), n, var)


def test_feasible_two_point_sample_near_psr_floor():
    low = 0.0026852747322257797
    sample = [low] * 10 + [low + 0.01] * 2
    # Select a synthetic variance placing SR0 just below SR to exercise the
    # denominator floor without saturating the probability at one.
    sr = fmean(sample) / stdev(sample)
    var = ((sr - 1e-7) / _reference(sample, 2, 1)[2])**2
    assert deflated_sharpe(sample, 2, var) == pytest.approx(_reference(sample, 2, var))
