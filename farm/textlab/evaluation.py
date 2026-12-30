"""Offline mechanics for registered cross-sectional event studies. No study defaults."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache

import numpy as np
import pandas as pd

from farm.textlab.events import ET, Rule, sessions_for
from sim import nyse
from sim.costs.ibkr_size_v1 import IBKR_SIZE_HARSH_V1, IBKR_SIZE_V1, volume_cap_usd


@dataclass(frozen=True)
class Design:
    first: date
    last: date
    cutoff: time
    hold: int
    trailing: int
    long_lag: int
    skip_lag: int
    clip: float
    blocks: int
    block_length: int
    picks: int
    capital: float
    benchmark: str
    critical_t: float
    upper_multiplier: float
    close_below: float
    min_coverage: float
    max_invalid: float
    market_comparator: str = "matched"

    @classmethod
    def from_dict(cls, fields: dict):
        return cls(**(fields | {"first": date.fromisoformat(fields["first"]), "last": date.fromisoformat(fields["last"]),
                               "cutoff": time.fromisoformat(fields["cutoff"])}))


@lru_cache(maxsize=1024)
def sessions(first: date, last: date) -> tuple:
    days = (first + timedelta(days=i) for i in range((last-first).days+1))
    return tuple(day for day in days if nyse.is_session(day))


@lru_cache(maxsize=2048)
def history_dates(cut: date, n: int) -> tuple:
    day, dates = cut, []
    while len(dates) < n:
        day -= timedelta(days=1)
        if nyse.is_session(day):
            dates.append(day)
    return tuple(reversed(dates))


def check_clock(accepted: datetime, entry: date, exit_day: date, spec: Design):
    if accepted.tzinfo is None:
        raise ValueError("acceptance requires a timezone")
    if (not spec.first <= entry <= spec.last or (entry, exit_day) != sessions_for(
            accepted, Rule(entry_cutoff=spec.cutoff, hold_sessions=spec.hold))):
        raise ValueError("mis-timed entry or exit")


def controls(stock: pd.DataFrame, market: pd.DataFrame, cut: date, spec: Design) -> dict:
    """Use only the exact prior sessions; never substitute newer bars for short histories.

    Inputs are split-consistent total-return closes and as-traded dollar volume. ``known``
    is the market session on which each closing input became public, not its archive date.
    """
    dates = list(history_dates(cut, max(spec.long_lag+1, spec.trailing+1)))
    frames = [f.reindex(dates) for f in (stock, market)]
    for frame in frames:
        if (frame["known"].isna().any() or (frame["known"] >= cut).any()
                or pd.isna(frame["total_close"]).any()):
            raise ValueError("missing or future control bar")
    a, b = [f.total_close.to_numpy(float) for f in frames]
    if not all(np.isfinite(x).all() and (x > 0).all() for x in (a, b)):
        raise ValueError("invalid control close")
    r, m = [(x[1:]/x[:-1]-1)[-spec.trailing:] for x in (a, b)]
    mdvs = frames[0].dollar_volume.to_numpy(float)[-spec.trailing:]
    vol, var = r.std(ddof=1), m.var(ddof=1)
    if var <= 0 or vol <= 0 or not np.isfinite(mdvs).all() or min(mdvs) <= 0:
        raise ValueError("undefined control")
    mdv = float(np.median(mdvs))
    momentum = a[-1-spec.skip_lag]/a[-1-spec.long_lag] - 1
    return {"beta": float(np.cov(r, m)[0, 1]/var), "log_vol": math.log(vol), "momentum": momentum,
            "log_mdv": math.log(mdv), "mdv": mdv, "vol": float(vol)}


def weekly_products(scores, excess, controls_matrix, clip: float):
    """Weekly standardized midranks. Leading axes can contain independent simulated weeks."""
    x = np.asarray(controls_matrix, float)
    y, s = np.asarray(excess, float), np.asarray(scores, float)
    if s.shape != y.shape or x.shape[0] != y.shape[-1] or not all(np.isfinite(v).all() for v in (s, y, x)):
        raise ValueError("incomplete weekly observations")
    x = x.clip(*np.quantile(x, [clip, 1-clip], axis=0))
    x = np.column_stack((np.ones(len(x)), x))
    if len(x) <= x.shape[1] or np.linalg.matrix_rank(x) < x.shape[1]:
        raise ValueError("insufficient weekly design")
    residual = y - (y @ np.linalg.pinv(x).T) @ x.T

    def standard(values):
        rank = pd.DataFrame(values.reshape(-1, values.shape[-1])).rank(axis=1).to_numpy().reshape(values.shape)
        sd = rank.std(axis=-1, keepdims=True)
        return (rank-rank.mean(axis=-1, keepdims=True))/np.where(sd > 0, sd, 1)

    # Treat roundoff from projection of identical returns as a tie, not a ranking signal.
    return standard(s) * standard(residual.round(14))


def block_summary(means, upper_multiplier):
    """Studentized mean of equal-weight non-overlapping blocks; one-sided upper bound."""
    values = np.asarray(means, float)
    if values.shape[-1] < 2 or not np.isfinite(values).all():
        raise ValueError("incomplete blocks")
    ic = values.mean(axis=-1)
    se = values.std(axis=-1, ddof=1)/math.sqrt(values.shape[-1])
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where(ic == 0, 0., ic/se)
    return ic, se, ratio, ic + upper_multiplier*se


def quality(eligible, readable, attempted, unusable, recall_passed, identity_matches, spec):
    if not 0 <= readable <= eligible or not 0 <= unusable <= attempted:
        raise ValueError("inconsistent denominators")
    reasons = []
    if not identity_matches:
        reasons.append("identity mismatch")
    if not recall_passed:
        reasons.append("recall probe")
    if not eligible or readable < spec.min_coverage * eligible:
        reasons.append("text coverage")
    if not attempted or unusable > spec.max_invalid * attempted:
        reasons.append("unparseable scores")
    return reasons


def verdict(stat, upper, vs_ew, vs_market, spec, void_reasons=()):
    if void_reasons:
        return {"verdict": "VOID", "close_lane": None, "reasons": list(void_reasons)}
    if any(math.isnan(v) for v in (stat, upper, vs_ew, vs_market)):
        raise ValueError("undefined comparison")
    return {"verdict": "FORWARD YEAR" if stat > spec.critical_t and min(vs_ew, vs_market) > 0 else "KILL",
            "close_lane": bool(upper < spec.close_below)}


def ranks(frame: pd.DataFrame, spec: Design):
    calendar = sessions(spec.first, spec.last)
    if not 0 <= len(calendar)-spec.blocks*spec.block_length < spec.block_length:
        raise ValueError("block grid does not match calendar")
    grid = {day: i//spec.block_length for i, day in enumerate(calendar)}
    scored = frame.loc[frame.score.notna()].copy()
    scored["week"] = [d-timedelta(days=d.weekday()) for d in scored.entry]
    for _, week in scored.groupby("week"):
        scored.loc[week.index, "product"] = weekly_products(
            week.score, week.gross-week.market, week[["beta", "log_vol", "momentum", "log_mdv"]], spec.clip)
    means = scored.groupby(scored.entry.map(grid)).product.mean().reindex(range(spec.blocks)).to_numpy()
    ic, se, stat, upper = block_summary(means, spec.upper_multiplier)
    return {"ic": float(ic), "se": float(se), "block_t": float(stat), "upper": float(upper),
            "blocks": means.tolist(), "tail_sessions": len(calendar) % spec.block_length}


def books(frame: pd.DataFrame, spec: Design, profile=IBKR_SIZE_V1, *, market_hold: float | None = None) -> dict:
    """Fixed slots. Rank before pricing; report matched exposure and the specified gross comparator."""
    slots = spec.hold*spec.picks
    notional = spec.capital/slots
    week = frame.entry.map(lambda d: d-timedelta(days=d.weekday()))
    ew = frame.groupby(week).gross.mean()
    top = frame.dropna(subset=["score"]).sort_values(["entry", "score", "ticker"], ascending=[True, False, True])
    gross, fee, matched_market, n, capped = 0., 0., 0., 0, 0
    for row in top.groupby("entry", sort=False).head(spec.picks).itertuples():
        if notional > volume_cap_usd(mdv60=row.mdv, fill_kind="moo"):
            capped += 1
            continue
        qty = notional/row.open_price
        sold = qty*row.share_ratio*row.close_price
        if sold > volume_cap_usd(mdv60=row.mdv, fill_kind="moc"):
            raise ValueError("exit exceeds registered cost capacity")
        sides = [profile.cost(side=side, notional=size, price=px, mdv60=row.mdv, daily_volatility=row.vol,
                              fill_kind=kind, session_date=day).total_usd for side, size, px, kind, day in (
            ("buy", notional, row.open_price, "moo", row.entry), ("sell", sold, row.close_price, "moc", row.exit))]
        fee += sum(sides)/spec.capital
        gross += row.gross/slots
        matched_market += row.market/slots
        n += 1
    # The reference book does not shrink when the strategy skips a trade.
    ew_gross = sum(ew[d-timedelta(days=d.weekday())]/spec.hold for d in sorted(set(frame.entry)))
    if spec.market_comparator == "matched":
        market = matched_market
    elif spec.market_comparator == "buy_hold" and market_hold is not None and math.isfinite(market_hold):
        market = market_hold
    else:
        raise ValueError("missing calendar benchmark")
    net = gross-fee
    return {"profile": profile.id, "profile_sha256": profile.sha256, "trades": n, "capacity_skips": capped,
            "matched_market_gross": matched_market, "market_comparator": spec.market_comparator,
            "gross": gross, "cost": fee, "net": net, "ew_gross": ew_gross, "market_gross": market,
            "vs_ew": net-ew_gross, "vs_market": net-market}


def evaluate(events: list[dict], prices: dict[str, pd.DataFrame], spec: Design) -> dict:
    """Prices must be a frozen, deduplicated panel; no missing label becomes a zero or a later exit."""
    market = prices[spec.benchmark]
    rows = []
    for row in events:
        day, end, accepted = row["entry"], row["exit"], row["accepted"]
        check_clock(accepted, day, end, spec)
        stock = prices[row["ticker"]]
        cut = min(accepted.astimezone(ET).date(), row["prior_to"])
        x = controls(stock, market, cut, spec)
        start, close = stock.loc[day], stock.loc[end]
        values = (start.open_price, close.close_price, start.total_open, close.total_close,
                  market.at[day, "total_open"], market.at[end, "total_close"], start.split_factor, close.split_factor)
        if not all(math.isfinite(v) and v > 0 for v in values):
            raise ValueError("missing or invalid execution price")
        rows.append(row | x | {"gross": values[3]/values[2]-1, "market": values[5]/values[4]-1,
                               "open_price": values[0], "close_price": values[1], "share_ratio": values[7]/values[6]})
    frame = pd.DataFrame(rows)
    if frame.duplicated(["ticker", "entry"]).any():
        raise ValueError("duplicate event")
    statistic = ranks(frame, spec)
    last_close = sessions_for(datetime.combine(spec.last, spec.cutoff, ET),
                              Rule(entry_cutoff=spec.cutoff, hold_sessions=spec.hold))[1]
    hold = market.at[last_close, "total_close"]/market.at[spec.first, "total_open"]-1
    base, harsh = [books(frame, spec, model, market_hold=hold) for model in (IBKR_SIZE_V1, IBKR_SIZE_HARSH_V1)]
    decision = verdict(statistic["block_t"], statistic["upper"], base["vs_ew"], base["vs_market"], spec)
    return decision | {"statistic": statistic, "primary": base, "sensitivity": harsh}
