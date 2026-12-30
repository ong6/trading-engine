"""Synthetic P28 stress measurement and outstanding gate-input counterexamples.

Run as a module for the experiment, or explicitly with pytest for the negative tests.
No registrations, window markers, database or outside data are used.
"""
import math
from datetime import date, timedelta

import numpy as np
import pytest

from farm.study import gate
from farm.study.stats import volatility_neutral_spread
from farm.walkforward.protocol import Fold


def _weekdays(start, end):
    return [d for i in range((end - start).days)
            if (d := start + timedelta(days=i)).weekday() < 5]


def test_constant_series_cannot_cross_clean_boundary_on_roundoff():
    start = date(2010, 1, 1)
    days = _weekdays(start, date(2012, 1, 6))
    # Mean/SE is undefined: all values are the same floating-point number.
    with pytest.raises(ValueError):
        gate.clean_test(days, [0.003] * len(days), clean_start=start, looks=1)


def test_history_does_not_count_duplicate_profitable_sessions():
    days = _weekdays(date(2000, 1, 1), date(2006, 1, 1))
    folds = [Fold(i, date(1998, 1, 1), date(y - 1, 12, 31), date(y, 12, 31))
             for i, y in enumerate(range(2000, 2006))]
    values = np.where(np.arange(len(days)) % 2, 0.009, -0.010)
    assert not gate.history_screen(days, {"case": values}, folds, census_n=1)["passes"]
    repeats = np.where(values > 0, 3, 1)
    with pytest.raises(ValueError):
        gate.history_screen(np.repeat(days, repeats).tolist(), {"case": np.repeat(values, repeats)},
                            folds, census_n=1)


def _moving_sum(noise, length):
    if length == 1:
        return noise
    totals = np.cumsum(noise, axis=0, dtype=np.float64)
    return (totals[length - 1:] - np.concatenate((np.zeros_like(totals[:1]), totals[:-length]))) / math.sqrt(length)


def _reference_se(values):
    x = values - values.mean()
    n = len(x)
    hac = x @ x + 2 * sum((1 - i / (gate.NW_LAG + 1)) * (x[i:] @ x[:-i])
                          for i in range(1, min(n, gate.NW_LAG + 1)))
    return math.sqrt(max(np.var(values, ddof=1), hac / n) / n)


def measure(length, *, families=20_000, seed=1301):
    """Unit marginal variance; history and clean paths independent, five variant family."""
    rng = np.random.default_rng([seed, length])
    days = 15 * 252
    looks = [round(x * 252) for x in gate.CLEAN_YEARS]
    dead, planted = 0, 0
    for offset in range(0, families, 128):
        n = min(128, families - offset)
        noise = (math.sqrt(gate.VARIANT_CORRELATION) * rng.normal(size=(days + length - 1, n, 1))
                 + math.sqrt(1 - gate.VARIANT_CORRELATION)
                 * rng.normal(size=(days + length - 1, n, gate.MAX_VARIANTS)))
        history = _moving_sum(noise, length)
        clean = _moving_sum(rng.normal(size=(looks[-1] + length - 1, n)), length)
        hist_se = gate.larger_se(history)
        clean_se = np.stack([gate.larger_se(clean[:count]) for count in looks], axis=1)
        if not offset:
            np.testing.assert_allclose(hist_se[0, 0], _reference_se(history[:, 0, 0]), rtol=1e-10)
            for i, count in enumerate(looks):
                np.testing.assert_allclose(clean_se[0, i], _reference_se(clean[:count, 0]), rtol=1e-10)
        artefact = (rng.random((n, 1)) < 0.30) / math.sqrt(252)
        mean = history.mean(axis=0)
        recent = history[-3 * 252:].mean(axis=0)
        clean_mean = np.stack([clean[:count].mean(axis=0) for count in looks], axis=1)
        for ir in (0.0, 1.2):
            drift = np.full(gate.MAX_VARIANTS, gate.SIBLING_SHARE * ir / math.sqrt(252))
            drift[0] = ir / math.sqrt(252)
            t = (mean + drift + artefact) / hist_se
            best = t.argmax(axis=1)
            rows = np.arange(n)
            passed_history = gate.screen_passes(t[rows, best], (recent + drift + artefact)[rows, best])
            z = (clean_mean + drift[best, None]) / clean_se
            passed = int(np.sum(passed_history & (gate.clean_decisions(z) > 0)))
            if ir:
                planted += passed
            else:
                dead += passed
    for ir, passes in ((0, dead), (1.2, planted)):
        p = passes / families
        print(f"overlap={length} IR={ir} {passes}/{families}: {p:.3%}, "
              f"MC SE {math.sqrt(p * (1 - p) / families):.3%}", flush=True)


def test_tied_volatility_rows_cannot_determine_the_spread_verdict():
    names = np.arange(25)
    period, score = np.repeat(np.arange(12), 25), np.tile(names, 12)
    realized = (score * 0.001 - (score % 5) * 0.01) * (1 + 0.02 * period)
    volatility = np.ones(len(period))
    permuted = np.concatenate([d * 25 + names.reshape(5, 5).T.ravel() for d in range(12)])
    verdicts = [volatility_neutral_spread(period[i], score[i], realized[i], volatility[i])
                for i in (np.arange(len(period)), permuted)]
    assert verdicts[0]["positive"] == verdicts[1]["positive"]


if __name__ == "__main__":
    for length in (1, 21):
        measure(length)
