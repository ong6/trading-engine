"""The P27 power study: its statistic, its calibration limits and its no-means promise."""
from __future__ import annotations

import numpy as np
import pytest

from farm.stats import p15_v2_power as power


def _design(prefix: str) -> power.Design:
    return next(design for design in power.DESIGNS if design.name.startswith(prefix))


def test_rank_ic_averages_ties_and_neutral_removes_exposures():
    assert power.ranks(np.array([3.0, 1.0, 3.0, 2.0])).tolist() == [3.5, 1.0, 3.5, 2.0]
    assert power.rank_ic(np.arange(9.0), np.arange(9.0) ** 3) == pytest.approx(1.0)
    rng = np.random.default_rng(1)
    beta, volatility = rng.standard_normal((2, 100))
    residual = power.neutral(2 * np.clip(beta, *np.quantile(beta, [0.01, 0.99])), beta, volatility)
    assert np.abs(residual).max() < 1e-9


def test_block_t_uses_every_session_in_equal_blocks():
    values = np.random.default_rng(2).standard_normal((3, 250))
    blocks = values.reshape(3, 25, 10).mean(axis=2)
    expected = blocks.mean(axis=1) / (blocks.std(axis=1, ddof=1) / 5)
    assert power.t_statistic(values, 10) == pytest.approx(expected)


def test_spread_reports_no_mean_and_ignores_the_level():
    values = np.random.default_rng(3).standard_normal(60)
    first = power.spread(list(range(60)), values.tolist())
    shifted = power.spread(list(range(60)), (values + 5).tolist())
    assert first == shifted
    assert set(first) == {"sessions", "sd", "acf", "variance_inflation_lag4"}


def test_futility_stop_blocks_a_later_pass():
    values = np.concatenate([np.full(120, -0.1), np.full(130, 1.0)])[None, :]
    values = values + np.random.default_rng(4).normal(0, 0.01, values.shape)
    design = _design("D: ")
    assert not power.passes(design, values, 0.0).any()
    assert power.passes(power.Design("x", 0, (), design.looks), values, 0.0).any()


def test_recommended_design_controls_false_passes_and_beats_v1_power():
    recommended, old = _design("D: "), _design("v1")
    rng = np.random.default_rng(5)
    stressed = power.noise(rng, 4000, 250, recommended.sd, recommended.acf, persistent=0.05)
    assert power.passes(recommended, stressed, 0.0).mean() < 0.06
    new = power.noise(rng, 4000, 250, recommended.sd, recommended.acf)
    before = power.noise(rng, 4000, 24, old.sd, old.acf)
    assert power.passes(recommended, new, 0.05).any(axis=1).mean() > 0.85
    assert power.passes(old, before, 0.05).any(axis=1).mean() < 0.2
