"""Opt-in study diagnostics. Not used by the registered gate or report writers."""
from __future__ import annotations

import math
from datetime import date
from fractions import Fraction
from statistics import mean, stdev
from typing import Iterable

import numpy as np

from farm.stats.deflation_v2 import deflated_sharpe
from farm.study import benchmark as benchmarks
from farm.study.stats import TradeObservation


def clustered_trade_stats(trades: Iterable[TradeObservation]) -> dict:
    """Intercept-only CR1, clustering the actual input floats by entry session."""
    sums: dict[date, Fraction] = {}
    counts: dict[date, int] = {}
    for trade in trades:
        day, value = trade.entry_session, float(trade.net_return)
        if not math.isfinite(value):
            raise ValueError("trade returns must be finite")
        sums[day] = sums.get(day, 0) + Fraction(value)
        counts[day] = counts.get(day, 0) + 1
    n, groups = sum(counts.values()), len(sums)
    center = sum(sums.values()) / n if n else math.nan
    se = math.nan
    if groups > 1:
        # Subtract the exact weighted center before converting the scores to floats.
        # No tolerance: do not flatten distinct group means.
        scores = (float((total - counts[day] * center) / n) for day, total in sums.items())
        se = math.sqrt(groups / (groups - 1)) * math.hypot(*scores)
    return {"n": n, "entry_session_clusters": groups, "mean": float(center), "se": se,
            "one_sided_t": float(center) / se if se > 0 else math.nan}


def session_estimates(dates: Iterable[date], returns: Iterable[float], *, census_n: int,
                      periods_per_year: int = 252) -> dict:
    """Inference on one calendar or fold slice; no change to fold selection or recency."""
    days, values = tuple(dates), np.asarray(tuple(returns), dtype=float)
    if values.shape != (len(days),) or not np.all(np.isfinite(values)):
        raise ValueError("session dates and returns must be finite and aligned")
    if list(days) != sorted(set(days)):
        raise ValueError("session dates must be sorted and unique")
    points = values.tolist()
    n = len(points)
    center = mean(points) if n else math.nan
    sd = stdev(points) if n > 1 else math.nan
    se = sd / math.sqrt(n) if n > 1 else math.nan
    sr = center / sd if sd > 0 else math.nan
    dsr, _, sr0 = deflated_sharpe(values, census_n)
    return {"n_sessions": n, "mean": center, "se": se,
            "one_sided_t": center / se if se > 0 else math.nan,
            "sharpe_annual": sr * math.sqrt(periods_per_year), "sharpe_per_session": sr,
            "deflated_sharpe": dsr, "sr0": sr0, "census_n": census_n}


def compare(strategy_net, benchmark_gross, benchmark: benchmarks.Benchmark, *,
            allocation_cost_returns=None) -> benchmarks.Comparison:
    if np.size(strategy_net) == 0:
        raise ValueError("a comparison needs at least one observed return")
    return benchmarks.compare(strategy_net, benchmark_gross, benchmark,
                              allocation_cost_returns=allocation_cost_returns)


def match_cells(mdv60, volatility, beta, *, buckets: int = 3) -> np.ndarray:
    if isinstance(buckets, bool) or not isinstance(buckets, (int, np.integer)) or buckets < 1:
        raise ValueError("matching buckets must be a positive integer")
    return benchmarks.match_cells(mdv60, volatility, beta, buckets=int(buckets))


def skill_excess(weights, gross_returns_, cells) -> np.ndarray:
    w, r = np.asarray(weights, dtype=float), np.asarray(gross_returns_, dtype=float)
    if not np.all(np.isfinite(w)) or np.any(np.isinf(r)):
        raise ValueError("weights must be finite and returns must be finite or missing")
    return benchmarks.skill_excess(w, r, cells)
