"""Shared trade, calendar-session, fold, risk, and capacity statistics."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import NormalDist
from typing import Iterable, Mapping

import numpy as np

from farm.stats import equity, inference
from farm.walkforward.monthly import block_bootstrap_ci

ONE_SIDED_5PCT_T = NormalDist().inv_cdf(0.95)


@dataclass(frozen=True)
class TradeObservation:
    entry_session: date
    net_return: float
    notional: float
    mdv60: float | None
    auction_volume: float | None = None


def _t_stat(values: np.ndarray) -> tuple[float, float, float]:
    mean = float(values.mean()) if len(values) else float("nan")
    se = float(values.std(ddof=1) / math.sqrt(len(values))) if len(values) > 1 else float("nan")
    return mean, se, mean / se if se > 0 else float("nan")


def _report_t_stat(values: np.ndarray) -> tuple[float, float, float]:
    # Keep the reported mean (also used for fold recency), but not a spurious
    # standard error from subtracting its rounded value from a constant sample.
    if len(values) > 1 and np.all(values == values[0]):
        return float(values.mean()), 0.0, float("nan")
    return _t_stat(values)


def clustered_trade_stats(trades: Iterable[TradeObservation]) -> dict:
    observations = tuple(trades)
    values = np.asarray([trade.net_return for trade in observations], dtype=float)
    if not np.all(np.isfinite(values)):
        raise ValueError("trade returns must be finite")
    anchor = float(values[0]) if len(values) else float("nan")
    groups: dict[date, list[float]] = {}
    for trade in observations:
        groups.setdefault(trade.entry_session, []).append(trade.net_return - anchor)
    count = len(groups)
    # CR1 for an intercept: each date contributes n_g * (mean_g - mean).
    # Center on one group so identical cluster means have exactly zero dispersion.
    means = [(len(group), math.fsum(group) / len(group)) for group in groups.values()]
    first = means[0][1] if means else float("nan")
    offset = math.fsum(n * (m - first) for n, m in means) / len(values) if means else 0.0
    mean = anchor + (first + offset)
    se = (math.sqrt(count / (count - 1) * math.fsum(
        (n * ((m - first) - offset)) ** 2 for n, m in means)) / len(values)
          if count > 1 else float("nan"))
    return {"n": len(values), "entry_session_clusters": count, "mean": mean, "se": se,
            "one_sided_t": mean / se if se > 0 else float("nan")}


def event_capital(max_concurrent_slots: int, slot_notional: float) -> float:
    capital = max_concurrent_slots * slot_notional
    if max_concurrent_slots < 1 or not math.isfinite(capital) or capital <= 0:
        raise ValueError("event capital inputs must be positive")
    return float(capital)


def calendar_day_series(sessions: Iterable[date], pnl_by_session: Mapping[date, float], *,
                        capital: float) -> np.ndarray:
    days = tuple(sessions)
    if list(days) != sorted(set(days)) or capital <= 0 or not math.isfinite(capital):
        raise ValueError("calendar sessions must be sorted and capital positive")
    unknown = set(pnl_by_session) - set(days)
    if unknown:
        raise ValueError(f"PnL outside the calendar window: {sorted(unknown)}")
    values = np.asarray([pnl_by_session.get(day, 0.0) / capital for day in days], dtype=float)
    if not np.all(np.isfinite(values)):
        raise ValueError("calendar returns must be finite")
    return values


def _worst_month(dates: list[date], curve: np.ndarray) -> float | None:
    """Worst calendar month, the first one measured from the starting capital."""
    if not dates or (dates[0].year, dates[0].month) == (dates[-1].year, dates[-1].month):
        return None
    before = dates[0].replace(day=1) - timedelta(days=1)
    return equity.worst_month([before, *dates], np.r_[1.0, curve])


def calendar_statistics(dates: list[date], returns: Iterable[float], *, census_n: int,
                        periods_per_year: int = 252, gross_exposure: Iterable[float] | None = None,
                        traded_notional: float = 0.0, capital: float = 1.0,
                        bootstrap_seed: int = inference.BOOTSTRAP_SEED,
                        bootstrap_draws: int = inference.BOOTSTRAP_DRAWS,
                        bootstrap_mean_block: float = 4.0) -> dict:
    values = np.asarray(tuple(returns), dtype=float)
    if len(dates) != len(values) or not np.all(np.isfinite(values)):
        raise ValueError("calendar dates and returns must be finite and aligned")
    if list(dates) != sorted(set(dates)):
        raise ValueError("calendar dates must be sorted and unique")
    if type(census_n) is not int or census_n < 1:
        raise ValueError("census_n must be a positive integer")
    mean, se, t_stat = _report_t_stat(values)
    std = float(values.std(ddof=1)) if se > 0 else se
    sharpe = mean / std * math.sqrt(periods_per_year) if std > 0 else float("nan")
    dsr, per_period_sharpe, sr0 = inference.deflated_sharpe(values, census_n)
    curve = np.cumprod(1 + values)
    exposures = np.asarray(tuple(gross_exposure), dtype=float) if gross_exposure is not None else None
    if exposures is not None and (exposures.shape != values.shape or not np.all(np.isfinite(exposures))):
        raise ValueError("gross exposure must be finite and calendar-aligned")
    ci = block_bootstrap_ci(values, stat="mean", seed=bootstrap_seed,
                            n_boot=bootstrap_draws, mean_block=bootstrap_mean_block)
    return {
        "n_sessions": len(values), "mean": mean, "se": se, "one_sided_t": t_stat,
        "sharpe_annual": sharpe, "deflated_sharpe": dsr, "sharpe_per_session": per_period_sharpe,
        "sr0": sr0, "census_n": census_n, "stationary_bootstrap_ci": ci,
        "max_drawdown": equity.max_drawdown(np.r_[1.0, curve]),
        "worst_month": _worst_month(dates, curve),
        "exposure": float(exposures.mean() / capital) if exposures is not None and len(values) else None,
        "turnover": float(traded_notional / capital),
    }


def fold_statistics(dates: list[date], returns: Iterable[float], folds: Iterable[object]) -> dict:
    values = np.asarray(tuple(returns), dtype=float)
    if len(dates) != len(values):
        raise ValueError("fold dates and returns must be aligned")
    rows = []
    for fold in folds:
        sample = values[[fold.split_date < day <= fold.validate_end for day in dates]]
        mean, se, t_stat = _report_t_stat(sample)
        rows.append({"fold": fold.index, "start": fold.split_date.isoformat(),
                     "end": fold.validate_end.isoformat(), "n": len(sample),
                     "mean": mean, "se": se, "one_sided_t": t_stat,
                     "positive": bool(mean > 0)})
    return {"folds": rows, "positive_folds": sum(row["positive"] for row in rows),
            "recency": rows[-3:]}


def capacity_statistics(trades: Iterable[TradeObservation]) -> dict:
    rows, mdv, auction = [], [], []
    for trade in trades:
        mdv_share = trade.notional / trade.mdv60 if trade.mdv60 and trade.mdv60 > 0 else None
        auction_share = (trade.notional / trade.auction_volume
                         if trade.auction_volume and trade.auction_volume > 0 else None)
        rows.append({"notional": trade.notional, "mdv60_share": mdv_share,
                     "auction_volume_share": auction_share})
        if mdv_share is not None:
            mdv.append(mdv_share)
        if auction_share is not None:
            auction.append(auction_share)
    return {"orders": rows, "max_mdv60_share": max(mdv, default=None),
            "max_auction_volume_share": max(auction, default=None)}


def _tail_mean(scores: np.ndarray, returns: np.ndarray, count: int, *, high: bool) -> float:
    cutoff = scores[-count] if high else scores[count - 1]
    inside = scores > cutoff if high else scores < cutoff
    slots = count - np.count_nonzero(inside)
    return (returns[inside].sum() + slots * returns[scores == cutoff].mean()) / count


def _midranks(values: np.ndarray) -> np.ndarray:
    ordered = np.sort(values)
    return (ordered.searchsorted(values, "left") + ordered.searchsorted(values, "right") - 1) / 2


def volatility_neutral_spread(periods: Iterable, score: np.ndarray, forward_return: np.ndarray,
                              volatility: np.ndarray, *, buckets: int = 5) -> dict:
    """Mean gross return of high-score minus low-score names of similar volatility.

    A rank IC can come from volatility alone: volatile names have a low median return and a few
    large winners, so ranking them low predicts ranks without predicting money. This compares
    means inside volatility buckets instead. ``positive`` (a one-sided 5% t-test over periods) is
    required before any portfolio-construction work. Returns are simple, before cost, over
    non-overlapping periods; score and volatility are known when the period starts.
    """
    period = np.asarray(periods)
    columns = [np.asarray(item, dtype=float) for item in (score, forward_return, volatility)]
    if any(item.shape != period.shape or item.ndim != 1 or not np.all(np.isfinite(item))
           for item in columns):
        raise ValueError("periods, scores, returns and volatility must be finite and aligned")
    spreads, ics = [], []
    for value in np.unique(period):
        ranks, returns, risk = (item[period == value] for item in columns)
        names = len(ranks)
        if names < buckets * buckets:
            raise ValueError(f"a period needs at least {buckets * buckets} names")
        bucket = np.empty(names, dtype=int)
        bucket[np.argsort(risk, kind="stable")] = np.arange(names) * buckets // names
        order = np.lexsort((ranks, bucket))
        total = np.r_[0.0, np.cumsum(returns[order])]
        edges = np.searchsorted(bucket[order], np.arange(buckets + 1))
        start, stop = edges[:-1], edges[1:]
        tail = (stop - start) // buckets
        bucket_spreads = (total[stop] - total[stop - tail] - total[start + tail] + total[start]) / tail
        if buckets > 1:
            ordered = ranks[order]
            lo, hi = start + tail - 1, stop - tail
            tied = (ordered[lo] == ordered[lo + 1]) | (ordered[hi] == ordered[hi - 1])
            # Only a tie crossing a selection boundary changes the tail weights.
            for i in np.flatnonzero(tied):
                idx = order[start[i]:stop[i]]
                bucket_spreads[i] = (_tail_mean(ranks[idx], returns[idx], tail[i], high=True)
                                     - _tail_mean(ranks[idx], returns[idx], tail[i], high=False))
        spreads.append(float(bucket_spreads.mean()))
        if np.ptp(ranks) == 0 or np.ptp(returns) == 0:
            ics.append(float("nan"))
        else:
            ics.append(float(np.corrcoef(_midranks(ranks), _midranks(returns))[0, 1]))
    mean, se, t_stat = _t_stat(np.asarray(spreads))
    # A period with no score or return ordering has no rank IC; it is not a zero.
    defined = np.asarray(ics)
    ic, _, ic_t = _t_stat(defined[np.isfinite(defined)])
    return {"periods": len(spreads), "mean_spread": mean, "se": se, "one_sided_t": t_stat,
            "positive": bool(t_stat >= ONE_SIDED_5PCT_T), "rank_ic": ic, "rank_ic_t": ic_t}
