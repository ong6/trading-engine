"""Trading-calendar helpers derived entirely from the `prices` table.

The set of trading days is public exchange-calendar knowledge (not look-ahead
into price *values*), so cadence and fill-timing may consult which dates are
trading sessions. Signal *computations* still only read price data with
date <= as_of_date; the no-same-bar-fill rule (fill_date > signal_date) lives in
fills.py and is the real look-ahead guard.
"""
from __future__ import annotations

from bisect import bisect_right
from contextlib import contextmanager
from datetime import date, timedelta

import duckdb
import numpy as np

from engine.lib.data_quality import markable_bar_sql, provisional_open_fault_sql, trusted_bar_sql
from engine.lib.util import median, table_exists

from . import nyse

_EPOCH = date(1970, 1, 1)
_REPLAY_CACHES: dict[int, ReplayCache] = {}


def _to_days(d: date) -> int:
    return (d - _EPOCH).days


def _from_days(days: int) -> date:
    return _EPOCH + timedelta(days=int(days))


def _unmask_float(arr) -> tuple[np.ndarray, np.ndarray | None]:
    if np.ma.isMaskedArray(arr):
        mask = np.ma.getmaskarray(arr)
        data = np.asarray(arr.data, dtype=np.float64)
        return data, mask
    return np.asarray(arr, dtype=np.float64), None


def _opt_float(arr: np.ndarray, mask: np.ndarray | None, idx: int) -> float | None:
    if mask is not None and mask[idx]:
        return None
    val = float(arr[idx])
    if np.isnan(val):
        return None
    return val


class ReplayCache:
    """Read-only in-memory snapshot of immutable replay market data for one connection."""

    def __init__(self, con: duckdb.DuckDBPyConnection):
        self.dates: list[date] = [
            row[0] for row in con.execute(
                "SELECT DISTINCT date FROM prices ORDER BY date"
            ).fetchall()
        ]
        # Per-ticker contiguous numpy views (zero pyarrow dependency, low RSS).
        self.bars: dict[str, tuple] = {}
        self.markable_closes: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray | None]] = {}
        self.provisional_opens: set[tuple[str, date]] = set()
        cols = {
            row[0] for row in con.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name='prices'"
            ).fetchall()
        }
        self.has_price_bars = {"ticker", "date", "open", "high", "low", "close", "volume"} <= cols
        if self.has_price_bars:
            markable, provisional = "trusted", "FALSE"
            if "fetched_at" in cols:
                # A trusted open needs no timestamp conversion in the full tape scan.
                markable = f"CASE WHEN trusted THEN TRUE ELSE {markable_bar_sql()} END"
                provisional = f"CASE WHEN trusted THEN FALSE ELSE {provisional_open_fault_sql()} END"
            data = con.execute(
                "SELECT ticker, CAST(date - DATE '1970-01-01' AS INTEGER) AS d_ord, "
                "CAST(open AS DOUBLE) AS open, CAST(high AS DOUBLE) AS high, "
                "CAST(low AS DOUBLE) AS low, CAST(close AS DOUBLE) AS close, "
                "CAST(volume AS DOUBLE) AS volume, "
                f"COALESCE({markable}, FALSE) AS markable, "
                f"COALESCE({provisional}, FALSE) AS provisional "
                f"FROM (SELECT *, {trusted_bar_sql()} AS trusted FROM prices) ORDER BY ticker, date"
            ).fetchnumpy()
            tks = data["ticker"]
            n_rows = len(tks)
            if n_rows:
                d_ord = np.asarray(data["d_ord"], dtype=np.int32)
                o_arr, o_m = _unmask_float(data["open"])
                h_arr, h_m = _unmask_float(data["high"])
                l_arr, l_m = _unmask_float(data["low"])
                c_arr, c_m = _unmask_float(data["close"])
                v_arr, v_m = _unmask_float(data["volume"])
                markable_rows = np.asarray(data["markable"], dtype=np.bool_)
                self.provisional_opens = {
                    (str(tks[i]), _from_days(d_ord[i])) for i in np.flatnonzero(data["provisional"])
                }
                # Find ticker group boundaries in C via numpy.
                changes = np.flatnonzero(tks[1:] != tks[:-1]) + 1
                starts = np.concatenate(([0], changes))
                ends = np.concatenate((changes, [n_rows]))
                for s, e in zip(starts, ends, strict=True):
                    tk = str(tks[s])
                    d_sl = d_ord[s:e]
                    o_sl, om_sl = o_arr[s:e], (None if o_m is None else o_m[s:e])
                    h_sl, hm_sl = h_arr[s:e], (None if h_m is None else h_m[s:e])
                    l_sl, lm_sl = l_arr[s:e], (None if l_m is None else l_m[s:e])
                    c_sl, cm_sl = c_arr[s:e], (None if c_m is None else c_m[s:e])
                    v_sl, vm_sl = v_arr[s:e], (None if v_m is None else v_m[s:e])
                    self.bars[tk] = (
                        d_sl, o_sl, om_sl, h_sl, hm_sl, l_sl, lm_sl,
                        c_sl, cm_sl, v_sl, vm_sl,
                    )
                    mark = markable_rows[s:e]
                    if mark.all():
                        self.markable_closes[tk] = (d_sl, c_sl, cm_sl)
                    elif mark.any():
                        self.markable_closes[tk] = (
                            d_sl[mark], c_sl[mark],
                            None if cm_sl is None else cm_sl[mark],
                        )

        # Corporate action dividends sorted by (ex_date, ticker).
        if table_exists(con, "corporate_actions"):
            div_rows = con.execute(
                "SELECT ticker, ex_date, value FROM corporate_actions "
                "WHERE kind = 'dividend' ORDER BY ex_date, ticker"
            ).fetchall()
            self.div_dates: list[date] | None = [r[1] for r in div_rows]
            self.div_rows: list[tuple] = div_rows
        else:
            self.div_dates = None
            self.div_rows = []

        # Active quarantine reasons.
        if table_exists(con, "price_quarantine"):
            self.quarantine: dict[str, str] = {
                str(tk): str(reason) for tk, reason in con.execute(
                    "SELECT ticker, reason FROM price_quarantine WHERE resolved_at IS NULL"
                ).fetchall()
            }
        else:
            self.quarantine = {}

        # Earliest inactive universe_snapshot date per ticker (for fast delisting skip).
        if table_exists(con, "universe_snapshot"):
            self.inactive_earliest: dict[str, date] | None = {
                str(tk): day for tk, day in con.execute(
                    "SELECT ticker, MIN(snapshot_date) FROM universe_snapshot "
                    "WHERE NOT active GROUP BY ticker"
                ).fetchall()
            }
        else:
            self.inactive_earliest = None

        # Applied split adjustments.
        if table_exists(con, "split_adjustments"):
            splits: dict[str, list[tuple[date, float]]] = {}
            for tk, ex_date, ratio in con.execute(
                "SELECT ticker, ex_date, ratio FROM split_adjustments "
                "WHERE outcome='applied' AND ratio IS NOT NULL AND ratio>0"
            ).fetchall():
                splits.setdefault(tk, []).append((ex_date, float(ratio)))
            self.splits: dict[str, list[tuple[date, float]]] = splits
        else:
            self.splits = {}

    def next_trading_day(self, d: date) -> date | None:
        idx = bisect_right(self.dates, d)
        return self.dates[idx] if idx < len(self.dates) else None

    def trading_days_between(self, a: date, b: date) -> int:
        if b <= a:
            return 0
        return bisect_right(self.dates, b) - bisect_right(self.dates, a)

    def recent_trading_days(self, as_of: date, n: int) -> list[date]:
        end = bisect_right(self.dates, as_of)
        start = max(0, end - n)
        return list(reversed(self.dates[start:end]))

    def bar_on(self, ticker: str, d: date) -> tuple | None:
        entry = self.bars.get(ticker)
        if entry is None:
            return None
        d_sl, o_sl, om, h_sl, hm, l_sl, lm, c_sl, cm, v_sl, vm = entry
        target = _to_days(d)
        idx = int(np.searchsorted(d_sl, target, side="left"))
        if idx < len(d_sl) and int(d_sl[idx]) == target:
            return (
                _opt_float(o_sl, om, idx),
                _opt_float(h_sl, hm, idx),
                _opt_float(l_sl, lm, idx),
                _opt_float(c_sl, cm, idx),
                _opt_float(v_sl, vm, idx),
            )
        return None

    def median_dollar_vol(self, ticker: str, as_of: date, bars: int) -> float | None:
        entry = self.bars.get(ticker)
        if entry is None:
            return None
        d_sl, _o, _om, _h, _hm, _l, _lm, c_sl, cm, v_sl, vm = entry
        end = int(np.searchsorted(d_sl, _to_days(as_of), side="left"))
        if end <= 0:
            return None
        start = max(0, end - bars)
        vals = []
        for idx in range(start, end):
            c = _opt_float(c_sl, cm, idx)
            v = _opt_float(v_sl, vm, idx)
            if c is not None and v is not None:
                vals.append(c * v)
        return median(vals)

    def markable_close_observation(self, ticker: str, d: date) -> tuple[date, float] | None:
        entry = self.markable_closes.get(ticker)
        if entry is None:
            return None
        d_sl, c_sl, cm = entry
        idx = int(np.searchsorted(d_sl, _to_days(d), side="right")) - 1
        if idx < 0:
            return None
        c = _opt_float(c_sl, cm, idx)
        return None if c is None else (_from_days(d_sl[idx]), c)

    def latest_close(self, ticker: str, as_of: date) -> float | None:
        entry = self.bars.get(ticker)
        if entry is None:
            return None
        d_sl, _o, _om, _h, _hm, _l, _lm, c_sl, cm, _v, _vm = entry
        idx = int(np.searchsorted(d_sl, _to_days(as_of), side="right")) - 1
        if idx < 0:
            return None
        return _opt_float(c_sl, cm, idx)

    def recent_closes(self, ticker: str, as_of: date, n: int) -> np.ndarray:
        entry = self.bars.get(ticker)
        if entry is None:
            return np.array([], dtype=float)
        d_sl, _o, _om, _h, _hm, _l, _lm, c_sl, cm, _v, _vm = entry
        end = int(np.searchsorted(d_sl, _to_days(as_of), side="right"))
        start = max(0, end - n)
        if cm is None:
            return np.array(c_sl[start:end], dtype=float)
        return np.array(
            [np.nan if cm[i] else c_sl[i] for i in range(start, end)], dtype=float
        )

    def recent_ohlc(self, ticker: str, as_of: date, n: int) -> list[tuple]:
        entry = self.bars.get(ticker)
        if entry is None:
            return []
        d_sl, _o, _om, h_sl, hm, _l, _lm, c_sl, cm, _v, _vm = entry
        end = int(np.searchsorted(d_sl, _to_days(as_of), side="right"))
        start = max(0, end - n)
        return [
            (_from_days(d_sl[i]), _opt_float(h_sl, hm, i), _opt_float(c_sl, cm, i))
            for i in range(start, end)
        ]

    def dividends_in_window(self, since: date, d: date) -> list[tuple]:
        if self.div_dates is None:
            return []
        lo = bisect_right(self.div_dates, since)
        hi = bisect_right(self.div_dates, d)
        return self.div_rows[lo:hi]


def get_replay_cache(con) -> ReplayCache | None:
    return _REPLAY_CACHES.get(id(con))


@contextmanager
def replay_price_cache(con: duckdb.DuckDBPyConnection):
    """Preload immutable replay market tables in memory for one scratch connection."""
    from engine.lib import db

    if not isinstance(con, (duckdb.DuckDBPyConnection, db.GuardedConnection)):
        yield None
        return
    if not table_exists(con, "prices"):
        yield None
        return
    key = id(con)
    if key in _REPLAY_CACHES:
        yield _REPLAY_CACHES[key]
        return
    cache = ReplayCache(con)
    _REPLAY_CACHES[key] = cache
    try:
        yield cache
    finally:
        _REPLAY_CACHES.pop(key, None)


def recent_trading_days(
    con: duckdb.DuckDBPyConnection, as_of: date, n: int = 10
) -> list[date]:
    """Up to `n` most recent trading sessions on or before `as_of`, newest first."""
    cache = _REPLAY_CACHES.get(id(con))
    if cache is not None:
        return cache.recent_trading_days(as_of, n)
    return [
        r[0] for r in con.execute(
            "SELECT DISTINCT date FROM prices WHERE date <= ? ORDER BY date DESC LIMIT ?",
            [as_of, n],
        ).fetchall()
    ]


def next_trading_day(con: duckdb.DuckDBPyConnection, d: date) -> date | None:
    """First trading session strictly after d, or None if d is the latest."""
    cache = _REPLAY_CACHES.get(id(con))
    if cache is not None:
        return cache.next_trading_day(d)
    row = con.execute(
        "SELECT MIN(date) FROM prices WHERE date > ?", [d]
    ).fetchone()
    return row[0] if row else None


def trading_days_between(con: duckdb.DuckDBPyConnection, a: date, b: date) -> int:
    """Count of trading sessions in (a, b] — i.e. how many sessions b is after a.

    COUNT(DISTINCT date), not COUNT(*): `prices` holds one row per (ticker, date),
    so a plain row count returns the number of price rows in the window (thousands
    per session) rather than the number of sessions.
    """
    cache = _REPLAY_CACHES.get(id(con))
    if cache is not None:
        return cache.trading_days_between(a, b)
    return con.execute(
        "SELECT COUNT(DISTINCT date) FROM prices WHERE date > ? AND date <= ?", [a, b]
    ).fetchone()[0]


def is_week_signal(con: duckdb.DuckDBPyConnection, d: date) -> bool:
    """True if d is the last trading session of its ISO week.

    Determined from the exchange calendar: the next trading session after d
    falls in a later ISO (year, week). If there is no next session in the DB
    (d is the latest bar — ALWAYS the case for the live league) the question is
    answered from the published NYSE holiday rules (`nyse.py`), which is public
    calendar knowledge and not a price peek. The old fallback (`weekday() == 4`)
    skipped every week whose last session was a Thursday (Good Friday,
    Christmas 2026, New Year 2027, …).
    """
    nxt = next_trading_day(con, d)
    if nxt is None:
        return nyse.is_last_session_of_week(d)
    return d.isocalendar()[:2] != nxt.isocalendar()[:2]


def is_month_signal(con: duckdb.DuckDBPyConnection, d: date) -> bool:
    """True if d is the last trading session of its calendar month.

    Latest-bar fallback uses the NYSE rule calendar (see is_week_signal). The old
    fallback fired only when the NEXT CALENDAR DAY rolled the month, so a month
    ending on a weekend (e.g. Oct 2026 → last session Fri 10-30) never produced a
    monthly signal for any monthly book: ~29% of month-ends were silently skipped.
    """
    nxt = next_trading_day(con, d)
    if nxt is None:
        return nyse.is_last_session_of_month(d)
    return (d.year, d.month) != (nxt.year, nxt.month)
