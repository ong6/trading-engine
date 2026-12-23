"""Research data-quality labels and deterministic store fingerprints."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas as pd
import pandas_market_calendars as mcal

from engine.lib.util import table_exists

FIXED_ETF_HISTORY = "fixed_etf_history"
CURRENT_UNIVERSE_SURVIVOR_BIASED = "current_universe_survivor_biased"
STATIC_FUNDAMENTAL_LOOKAHEAD = "static_fundamental_lookahead"

PRICE_VALIDATOR_VERSION = "price-admission-v15.2"
OHLC = ("open", "high", "low", "close")
NEW_YORK = ZoneInfo("America/New_York")
GEOMETRY_REASONS = frozenset({"high_geometry", "low_geometry"})
# A same-night open-fault newcomer that would displace a stored bar with complete
# geometry is retained as evidence under this reason; it is not an invalid date.
PROVISIONAL_REPLACEMENT_SKIPPED = "provisional_replacement_skipped"
COMMON_SPLIT_FACTORS = (1.5, 2, 3, 4, 5, 6, 8, 10, 12, 15, 20, 25, 50, 100, 200, 500, 1000)


@lru_cache(maxsize=128)
def session_schedule(year: int) -> pd.DataFrame:
    """Historical NYSE sessions, including early closes and exceptional closures."""
    return mcal.get_calendar("NYSE").schedule(
        start_date=f"{year}-01-01", end_date=f"{year}-12-31",
    )


@lru_cache(maxsize=4096)
def _session_bounds(day: date) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """One session's (open, close), or None off the calendar; a pandas row lookup
    per bar dominated validating a night's intraday bars."""
    schedule = session_schedule(day.year)
    key = pd.Timestamp(day)
    if key not in schedule.index:
        return None
    row = schedule.loc[key]
    return row.market_open, row.market_close


def price_bar_reasons(bar, *, check_volume: bool = True) -> list[str]:
    """Scalar invariants only: unusual returns and flat trades are valid."""
    reasons = []
    values = {}
    for field in OHLC:
        value = bar.get(field)
        if value is None or value is pd.NA:
            reasons.append(f"{field}_null")
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            reasons.append(f"{field}_nonfinite")
            continue
        if not math.isfinite(number):
            reasons.append(f"{field}_nonfinite")
        elif number <= 0:
            reasons.append(f"{field}_nonpositive")
        else:
            values[field] = number
    if len(values) == 4:
        if values["high"] < max(values["open"], values["close"], values["low"]):
            reasons.append("high_geometry")
        if values["low"] > min(values["open"], values["close"], values["high"]):
            reasons.append("low_geometry")
    if check_volume:
        try:
            volume = bar.get("volume")
            # Preserve integral BIGINT values without converting them through float.
            integer = int(volume)
            if integer < 0:
                reasons.append("volume_negative")
            elif integer > 2**63 - 1 or integer != volume:
                reasons.append("volume_unrepresentable")
        except (TypeError, ValueError, OverflowError):
            reasons.append("volume_unrepresentable")
    return reasons


def observation_reasons(bar, *, intraday: bool = False) -> list[str]:
    reasons = price_bar_reasons(bar)
    ticker = bar.get("ticker")
    if not isinstance(ticker, str) or not ticker.strip() or ticker != ticker.strip().upper():
        reasons.append("invalid_ticker")
    try:
        if intraday:
            ts = pd.Timestamp(bar.get("ts"))
            if pd.isna(ts):
                raise ValueError("missing timestamp")
            ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
            day = ts.tz_convert("America/New_York").date()
        else:
            ts = pd.Timestamp(bar.get("date"))
            if pd.isna(ts) or ts.time() != datetime.min.time():
                raise ValueError("not a daily date")
            day = ts.date()
        bounds = _session_bounds(day)
        if bounds is None:
            reasons.append("off_calendar")
        elif intraday:
            market_open, market_close = bounds
            interval = bar.get("interval")
            if interval not in ("1m", "5m"):
                reasons.append("invalid_interval")
            elif not market_open <= ts < market_close:
                reasons.append("off_calendar")
            elif (ts - market_open).total_seconds() % (60 if interval == "1m" else 300):
                reasons.append("invalid_interval")
    except (TypeError, ValueError, OverflowError):
        reasons.append("invalid_date")
    return reasons


def bar_is_provisional(bar_date, fetched_at, latest_session=None) -> bool:
    """True while a daily bar's last fetch fell on or before its New York session date.

    The nightly collect (~18:30 New York) stores yfinance's same-session bar; the
    next night's re-fetch rewrites it and moves ``fetched_at``, which clears the
    flag. A naive ``fetched_at`` is UTC as stored; unknown is not provisional.
    With ``latest_session`` (the store's newest session), a bar dated before it was
    never re-fetched: it is stale and treated as settled.
    """
    if fetched_at is None or fetched_at is pd.NA or bar_date is None:
        return False
    try:
        stamp = pd.Timestamp(fetched_at)
        day = pd.Timestamp(bar_date)
    except (TypeError, ValueError, OverflowError):
        return False
    if pd.isna(stamp) or pd.isna(day):
        return False
    if latest_session is not None and day.date() < pd.Timestamp(latest_session).date():
        return False
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    return stamp.tz_convert(NEW_YORK).date() <= day.date()


def open_fault_only(bar, reasons: list[str]) -> bool:
    """The bar's ONLY scalar fault is its open lying outside [low, high].

    ``reasons`` are the bar's own validator reasons. With the open set to the close
    every invariant still holds: prices positive and finite, high >= low, the close
    inside the range, and (when it was checked) the volume representable.
    """
    if not reasons or not set(reasons) <= GEOMETRY_REASONS:
        return False
    return not price_bar_reasons({**bar, "open": bar.get("close")}, check_volume=False)


def provisional_open_only_fault(bar, reasons: list[str], latest_session=None) -> bool:
    """A provisional daily bar whose only fault is its open's geometry.

    yfinance's same-session open can sit outside its own range until the next
    night's re-fetch settles it (2026-10-19: 228 of 4,058 bars, every close inside).
    Such a bar is admissible as fetched, with no clamping; the same fault on a
    settled bar (including a stale one dated before ``latest_session``, the store's
    newest session), or any other fault, stays rejected.
    """
    return open_fault_only(bar, reasons) and bar_is_provisional(
        bar.get("date"), bar.get("fetched_at"), latest_session)


def provisional_open_fault(bar_date, open_, high, low, fetched_at) -> bool:
    """Python twin of ``provisional_open_fault_sql``: a never-settled bar whose open
    lies outside [low, high]. Stale or not, its open is never consumed."""
    try:
        inside = float(low) <= float(open_) <= float(high)
    except (TypeError, ValueError, OverflowError):
        return False
    return not inside and bar_is_provisional(bar_date, fetched_at)


def never_settled_sql(table: str = "") -> str:
    """SQL twin of ``bar_is_provisional`` without ``latest_session``: the bar's last
    fetch fell on or before its own New York session date (naive UTC as stored)."""
    p = f"{table}." if table else ""
    return (f"({p}fetched_at IS NOT NULL AND CAST(timezone('America/New_York', "
            f"timezone('UTC', {p}fetched_at)) AS DATE) <= {p}date)")


def provisional_open_fault_sql(table: str = "") -> str:
    """SQL twin of a never-settled bar whose open lies outside [low, high].

    Paths that consume a daily OPEN exclude it (``AND NOT ...``) so they behave exactly
    as if the bar had not been admitted until the settled re-fetch replaces it. It is
    fetch-based only: a stale admitted bar (never re-fetched) stays excluded too.
    ``fetched_at`` is naive UTC as stored (``bar_is_provisional``).
    """
    p = f"{table}." if table else ""
    return (f"({p}fetched_at IS NOT NULL AND CAST(timezone('America/New_York', "
            f"timezone('UTC', {p}fetched_at)) AS DATE) <= {p}date "
            f"AND NOT ({p}low <= {p}open AND {p}open <= {p}high))")


def split_like_factor(ratio: float) -> float | None:
    """Match the registered ±8% log band without applying any adjustment."""
    if ratio <= 0 or not math.isfinite(ratio):
        return None
    return next((factor for factor in (*COMMON_SPLIT_FACTORS,
                                       *(1 / f for f in COMMON_SPLIT_FACTORS))
                 if abs(math.log(ratio / factor)) <= math.log(1.08)), None)

def price_bar_sql(open_col="open", high_col="high", low_col="low",
                  close_col="close", volume_col="volume") -> str:
    """SQL counterpart of scalar admission; zero-volume observations are valid."""
    o, h, lo, c, v = open_col, high_col, low_col, close_col, volume_col
    finite = " AND ".join(f"isfinite({col}) AND {col}>0" for col in (o, h, lo, c))
    return (f"({finite} AND isfinite({v}) AND {v}>=0 AND {v}=trunc({v}) "
            f"AND {v}<=9223372036854775807 AND {h}>={o} AND {h}>={c} "
            f"AND {h}>={lo} AND {lo}<={o} AND {lo}<={c})")


def trusted_bar_sql(open_col="open", high_col="high", low_col="low",
                    close_col="close", volume_col="volume") -> str:
    """Admission geometry plus the money path's existing traded-volume gate."""
    scalar = price_bar_sql(open_col, high_col, low_col, close_col, volume_col)
    return f"({scalar} AND {volume_col}>0)"


def markable_bar_sql() -> str:
    """A bar whose CLOSE can value a holding: trusted, or faulted only in an open that the
    next night will settle. Admission keeps such a bar for its close; a mark reads no open."""
    return (f"({trusted_bar_sql()} OR ({provisional_open_fault_sql()} "
            f"AND {trusted_bar_sql(open_col='close')}))")


def trusted_bar(values) -> bool:
    """Use admission's scalar rule before requiring a traded money observation."""
    if values is None or len(values) != 5:
        return False
    bar = dict(zip((*OHLC, "volume"), values, strict=True))
    return not price_bar_reasons(bar) and bar["volume"] > 0


FIXED_ETF_STRATEGIES = frozenset({
    "spy_benchmark", "dual_momentum", "dual_momentum_gated",
    "sector_momentum", "multi_asset_trend", "sleeve_alloc",
})
STATIC_FUNDAMENTAL_STRATEGIES = frozenset({"low_vol", "ew_sector_capped"})


def quality_class(strategy: str) -> str:
    if strategy in STATIC_FUNDAMENTAL_STRATEGIES:
        return STATIC_FUNDAMENTAL_LOOKAHEAD
    if strategy in FIXED_ETF_STRATEGIES:
        return FIXED_ETF_HISTORY
    return CURRENT_UNIVERSE_SURVIVOR_BIASED


def quarantine_reason(con, ticker: str) -> str | None:
    """Reason for an explicitly active primary-data quarantine, if any."""
    if not table_exists(con, "price_quarantine"):
        return None
    row = con.execute(
        "SELECT reason FROM price_quarantine WHERE ticker = ? AND status = 'active'",
        [ticker.upper()],
    ).fetchone()
    return None if row is None else str(row[0])


def active_quarantines(con) -> list[dict]:
    if not table_exists(con, "price_quarantine"):
        return []
    return [
        {"ticker": tk, "reason": reason, "evidence": evidence,
         "confirmed_at": _json_value(confirmed)}
        for tk, reason, evidence, confirmed in con.execute(
            "SELECT ticker, reason, evidence, confirmed_at FROM price_quarantine "
            "WHERE status = 'active' ORDER BY ticker"
        ).fetchall()
    ]


def _json_value(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _table_summary(con, table: str, date_col: str,
                   watermark_col: str | None = None) -> dict:
    if not table_exists(con, table):
        return {"exists": False, "rows": 0, "min_date": None,
                "max_date": None, "latest_fetch": None}
    watermark = (
        f", MAX({watermark_col})" if watermark_col else ", NULL"
    )
    row = con.execute(
        f"SELECT COUNT(*), MIN({date_col}), MAX({date_col}){watermark} FROM {table}"
    ).fetchone()
    return {
        "exists": True,
        "rows": int(row[0]),
        "min_date": _json_value(row[1]),
        "max_date": _json_value(row[2]),
        "latest_fetch": _json_value(row[3]),
    }


def data_snapshot(con) -> dict:
    """Small deterministic identity for research-relevant source tables."""
    tables = {
        "prices": _table_summary(con, "prices", "date", "fetched_at"),
        "corporate_actions": _table_summary(
            con, "corporate_actions", "ex_date", "fetched_at"),
        "universe_snapshot": _table_summary(
            con, "universe_snapshot", "snapshot_date"),
        "fundamentals": _table_summary(con, "fundamentals", "as_of", "fetched_at"),
    }
    quarantines = active_quarantines(con)
    tables["price_quarantine"] = {
        "active_count": len(quarantines),
        "active_tickers": [q["ticker"] for q in quarantines],
    }
    payload = json.dumps(tables, sort_keys=True, separators=(",", ":"))
    return {"sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "tables": tables}
