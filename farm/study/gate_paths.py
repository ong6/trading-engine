"""P28's serial-correlation check: the whole gate on simulated daily AR(1) paths.

    python -m farm.study.gate_paths --rho 0.1 --families 200000

Every family has five correlated variants, 15 years of history and four clean years, as in
``gate.simulate_gate``. Each cell is reported under the gate's statistic and under the plain iid
one, on the same paths. A family costs about a millisecond. Synthetic data only.
"""
from __future__ import annotations

import argparse
import math

import numpy as np

from farm.walkforward.monthly import newey_west_t

from .gate import (
    CLEAN_YEARS,
    MAX_VARIANTS,
    NW_LAG,
    POWER_SEED,
    SIBLING_SHARE,
    VARIANT_CORRELATION,
    clean_decisions,
    larger_se,
    screen_passes,
)

HISTORY_DAYS, RECENT_DAYS = 15 * 252, 3 * 252
LOOKS = tuple(round(252 * years) for years in CLEAN_YEARS)
# (information ratio, share of families with a false +1.0 in history only)
CELLS = ((0.0, 0.0), (0.0, 0.3), (0.0, 1.0), (0.5, 0.0), (0.5, 0.3), (0.8, 0.0), (0.8, 0.3),
         (1.2, 0.0), (1.2, 0.3), (2.0, 0.0), (2.0, 0.3))
_BATCH = 1_000


def _iid_se(daily: np.ndarray) -> np.ndarray:
    return daily.std(axis=0, ddof=1) / math.sqrt(len(daily))


def _correlate(noise: np.ndarray, rho: float) -> np.ndarray:
    """Turn independent rows into an AR(1) path with unit variance, in place."""
    if rho:
        noise[1:] *= math.sqrt(1 - rho * rho)
        for day in range(1, len(noise)):
            noise[day] += rho * noise[day - 1]
    return noise


def _check_statistic(rng: np.random.Generator) -> None:
    """The vectorised standard error must agree with the scalar helper before a long run."""
    sample = rng.standard_normal((800, 3))
    expected = [max(newey_west_t(column, NW_LAG)["se"], _iid_se(column)) for column in sample.T]
    if not np.allclose(larger_se(sample), expected, rtol=1e-9):
        raise RuntimeError("larger_se disagrees with newey_west_t")


def simulate_paths(rho: float, *, families: int, seed: int = POWER_SEED, cells=CELLS) -> list[dict]:
    """Pass rate and standard error per cell and statistic; one set of noise serves every cell."""
    if not -1 < rho < 1 or families < _BATCH or families % _BATCH:
        raise ValueError(f"need |rho| < 1 and a multiple of {_BATCH} families")
    rng = np.random.default_rng([seed, int(1000 * (rho + 1))])
    _check_statistic(rng)
    batches = []
    for _ in range(families // _BATCH):
        history = rng.standard_normal((HISTORY_DAYS, _BATCH, MAX_VARIANTS), dtype=np.float32)
        history *= math.sqrt(1 - VARIANT_CORRELATION)
        history += math.sqrt(VARIANT_CORRELATION) * rng.standard_normal(
            (HISTORY_DAYS, _BATCH, 1), dtype=np.float32)
        history = _correlate(history, rho)
        clean = _correlate(rng.standard_normal((LOOKS[-1], _BATCH), dtype=np.float32), rho)
        batches.append((
            history.mean(axis=0), history[-RECENT_DAYS:].sum(axis=0),
            np.stack([clean[:look].mean(axis=0) for look in LOOKS], axis=1),
            larger_se(history), np.stack([larger_se(clean[:look]) for look in LOOKS], axis=1),
            _iid_se(history), np.stack([_iid_se(clean[:look]) for look in LOOKS], axis=1)))
    mean, recent, clean_mean, *errors = (np.concatenate(part) for part in zip(*batches, strict=True))
    rows, draw = np.arange(families), rng.random(families)
    results = []
    for ir, artefact_share in cells:
        edge = np.full(MAX_VARIANTS, SIBLING_SHARE * ir) / math.sqrt(252)
        edge[0] = ir / math.sqrt(252)
        artefact = (draw < artefact_share) / math.sqrt(252)
        for name, history_se, clean_se in (("gate", *errors[:2]), ("iid", *errors[2:])):
            t = (mean + edge + artefact[:, None]) / history_se
            best = t.argmax(axis=1)
            screened = screen_passes(
                t[rows, best], recent[rows, best] + RECENT_DAYS * (edge[best] + artefact))
            passed = clean_decisions((clean_mean + edge[best][:, None]) / clean_se) > 0
            rate = float((screened & passed).mean())
            results.append({"rho": rho, "ir": ir, "artefact_share": artefact_share,
                            "statistic": name, "rate": rate,
                            "se": math.sqrt(rate * (1 - rate) / families)})
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rho", type=float, required=True)
    parser.add_argument("--families", type=int, default=200_000)
    args = parser.parse_args()
    for row in simulate_paths(args.rho, families=args.families):
        print("rho {rho:+.1f}  IR {ir:.1f}  false history {artefact_share:4.0%}  {statistic:<4}  "
              "{rate:.2%} ({se:.2%})".format(**row))


if __name__ == "__main__":
    main()
