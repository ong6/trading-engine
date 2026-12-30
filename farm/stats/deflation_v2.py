"""Inactive DSR diagnostic. No registered gate or standard report selects it."""
import math
from numbers import Integral, Real
from statistics import NormalDist

import numpy as np


def deflated_sharpe(returns, n_trials: int, var_sr: float | None = None):
    """Return (probability, sample Sharpe, expected maximum), per observation.

    The null-variance fallback and PSR denominator floor are the original
    conventions. An undefined sample Sharpe is not a measured zero.
    """
    if isinstance(n_trials, bool) or not isinstance(n_trials, Integral) or n_trials < 1:
        raise ValueError("trial count must be a positive integer")
    x = np.asarray(returns)
    if x.ndim != 1 or x.dtype.kind not in "ifu" or not np.all(np.isfinite(x)):
        raise ValueError("DSR needs a finite numeric return vector")
    if var_sr is not None and (isinstance(var_sr, bool) or not isinstance(var_sr, Real)
                               or not math.isfinite(var_sr) or var_sr < 0):
        raise ValueError("trial Sharpe variance must be finite and nonnegative")
    n = len(x)
    if n < 3:
        return math.nan, math.nan, math.nan
    v = 1 / (n - 1) if var_sr is None else var_sr
    normal, gamma = NormalDist(), 0.5772156649015329
    # Use the lower tail directly: 1 - 1/N can round to one.
    p = 1 / int(n_trials)
    hurdle = (0.0 if n_trials == 1 or not v else -math.sqrt(v) * (
        (1 - gamma) * normal.inv_cdf(p) + gamma * normal.inv_cdf(p / math.e)))
    if np.all(x == x[0]):
        return math.nan, math.nan, hurdle

    # Scale by a power of two before centering to preserve close observations
    # while keeping the second moment in range at large and small return units.
    x = np.ldexp(x.astype(float), -math.frexp(float(np.max(np.abs(x.astype(float)))))[1])
    offsets = x - x[0]
    center = math.fsum(offsets) / n
    residual = offsets - center
    sd = math.sqrt(float(residual @ residual) / n)
    if sd == 0:
        raise ValueError("nonconstant return dispersion is not representable")
    sr = (math.fsum(x) / n) / (sd * math.sqrt(n / (n - 1)))
    z = residual / sd
    # Mean square equals 1 - skew*SR + (kurtosis-1)*SR**2/4. The expanded
    # expression can round negative on a perfectly feasible two-point sample.
    influence = z - sr * (z*z - 1) / 2
    denom = math.sqrt(max(1e-12, float(influence @ influence) / n))
    return normal.cdf((sr - hurdle) * math.sqrt(n - 1) / denom), sr, hurdle
