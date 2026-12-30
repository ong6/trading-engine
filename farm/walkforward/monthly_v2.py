"""Inactive arithmetic for monthly observations; no loader, writer or registered caller.

Inputs are already eligible book/control folds. Cohort checks and fold exclusions
belong to the caller. Missing month ends cannot form a return on either side.
Pair extraction may return disjoint stretches, but monthly inference requires one
uninterrupted stretch: compressing a hole changes both HAC and bootstrap lags.
"""
import math
from datetime import date

import numpy as np

from farm.stats.deflation_v2 import deflated_sharpe
from farm.walkforward import monthly


def _ordinal(label: str) -> int:
    month = date.fromisoformat(f"{label}-01")
    if month.isoformat()[:7] != label:
        raise ValueError("month must use YYYY-MM")
    return month.year * 12 + month.month


def monthly_returns(points) -> list[tuple[str, float]]:
    observed = []
    previous = None
    for label, value in points:
        ordinal = _ordinal(label)
        if previous is not None and ordinal <= previous:
            raise ValueError("equity months must be strictly chronological")
        previous = ordinal
        if value is None:
            continue
        equity = float(value)
        if math.isinf(equity):
            raise ValueError("observed equity must be finite")
        if not math.isnan(equity):
            observed.append((label, equity))
    returns = monthly.monthly_returns(observed)
    if not all(math.isfinite(value) for _, value in returns):
        raise ValueError("observed return must be finite")
    return returns


def _folds(result):
    folds = {}
    for fold in result.get("folds", ()):
        key = fold["split_date"], fold["validate_end"]
        if key in folds:
            raise ValueError("duplicate fold window")
        folds[key] = fold
    return folds


def _fold_returns(fold):
    points = fold.get("validate_monthly_equity") or []
    start, end = fold["split_date"][:7], fold["validate_end"][:7]
    if any(not start <= label <= end for label, _ in points):
        raise ValueError("equity month outside declared fold window")
    return dict(monthly_returns(points))


def paired_excess(book: dict, ctrl: dict, *, exclude: set[int]) -> list[dict]:
    """Arithmetic intersection only, after independent control/cohort authorization."""
    book_folds, ctrl_folds = _folds(book), _folds(ctrl)
    rows = []
    for key in sorted(book_folds.keys() & ctrl_folds.keys()):
        b, c = book_folds[key], ctrl_folds[key]
        if b["index"] in exclude or b["status"] != "ok" or c["status"] != "ok":
            continue
        b_returns, c_returns = _fold_returns(b), _fold_returns(c)
        for month in sorted(b_returns.keys() & c_returns.keys()):
            if rows and month <= rows[-1]["month"]:
                raise ValueError("paired months must not overlap between folds")
            book_r, ctrl_r = b_returns[month], c_returns[month]
            excess = book_r - ctrl_r
            if not math.isfinite(excess):
                raise ValueError("paired excess must be finite")
            rows.append({"month": month, "fold": b["index"], "book": book_r,
                         "control": ctrl_r, "excess": excess})
    return rows


def evaluate_excess(rows, *, n_trials: int) -> dict:
    """Summarize dated excess observations without changing the frozen verdict rule."""
    if isinstance(n_trials, bool) or not isinstance(n_trials, (int, np.integer)) or n_trials < 1:
        raise ValueError("trial count must be a positive integer")
    previous, values = None, []
    for row in rows:
        ordinal = _ordinal(row["month"])
        if previous is not None and ordinal != previous + 1:
            raise ValueError("inference requires consecutive calendar months")
        previous = ordinal
        value = row["excess"]
        if value is None or not math.isfinite(value):
            raise ValueError("paired observations must be finite")
        values.append(value)
    x = np.asarray(values, dtype=float)
    n = len(x)
    out = {"statistics_version": "monthly-v2", "n_months": n, "n_trials": int(n_trials)}
    if not n:
        return out
    constant = np.all(x == x[0])
    mean = float(x[0]) if constant else float(x.mean())
    if n >= 3 and constant:
        nw = {"n": n, "mean": mean, "se": 0., "t": math.nan, "lag": min(monthly.NW_LAG, n - 1)}
    else:
        nw = monthly.newey_west_t(x)
    dsr, sr, sr0 = deflated_sharpe(x, n_trials=int(n_trials))
    return {**out, "mean": mean, "median": float(np.median(x)), "beat_rate": float((x > 0).mean()),
            "mean_ci": monthly.block_bootstrap_ci(x, stat="mean"),
            "median_ci": monthly.block_bootstrap_ci(x, stat="median"), "nw": nw,
            "dsr": dsr if math.isfinite(dsr) else None, "sr0": sr0 if math.isfinite(sr0) else None,
            "sharpe_monthly": sr if math.isfinite(sr) else None,
            "sharpe_annual": sr * math.sqrt(12) if math.isfinite(sr) else None}
