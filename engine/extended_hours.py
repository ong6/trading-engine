#!/usr/bin/env python
"""Bounded extended-hours data capture and session frames.

This module is deliberately separate from the live intraday admission path.  It
keeps the engine's next-open fill contract intact while making the full
04:00--20:00 New York tape, plus the overnight gap, inspectable as data.

The free yfinance window is short (7 days of 1-minute bars, 60 days of 5-minute
bars), so collection is a bounded prototype rather than a producer.  It reads a
published snapshot read-only, writes host-only Parquet partitions, and reports
missing coverage honestly.  It never creates an order or a fill.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from engine.lib import db
from engine.lib import resources as rsc
from engine.lib.log import get_logger
from engine.lib.settings import DATA_DIR, DEFAULT_DB, REPO_ROOT
from sim import nyse

log = get_logger("extended_hours")

NEW_YORK = ZoneInfo("America/New_York")
UTC = timezone.utc
BENCHMARKS = ("SPY", "QQQ", "IWM", "DIA")
SESSIONS = ("premarket", "regular", "afterhours", "overnight", "unsupported_calendar")
INTERVALS = {"1m": timedelta(minutes=1), "5m": timedelta(minutes=5)}
PERIODS = {"1m": "7d", "5m": "60d"}
BATCH_SIZE = 40
BATCH_SLEEP_S = 1.5
RETRY_SLEEP_S = 20
REQUEST_BUDGET = 8
LARGE_CAP_MIN_MARKET_CAP = 10_000_000_000.0
UNIVERSE_ETF_LIMIT = 40
UNIVERSE_LARGE_CAP_LIMIT = 40
LIVE_FRAME_CUTOFF = clock_time(8, 30)

DEFAULT_STORE_DIR = REPO_ROOT / "store" / "extended-hours"
DEFAULT_REPORT_DIR = DATA_DIR / "reports" / "extended-hours"
DEFAULT_SNAPSHOT = DEFAULT_DB.parent / "snapshots" / "market-latest.duckdb"
SNAPSHOT_ENV = "TRADING_ENGINE_SNAPSHOT"

FRAME_COLUMNS = (
    "ticker", "ts_utc", "session", "open", "high", "low", "close", "volume",
    "source", "fetched_at", "available_at",
)

_YF_FIELDS = {"Open": "open", "High": "high", "Low": "low", "Close": "close", "Volume": "volume"}


class RequestBudgetExceeded(RuntimeError):
    """Raised before a network request would exceed the hard budget."""


@dataclass
class RequestBudget:
    limit: int
    used: int = 0

    def can_spend(self) -> bool:
        return self.used < self.limit

    def spend(self) -> None:
        if not self.can_spend():
            raise RequestBudgetExceeded(f"request budget exhausted at {self.used}/{self.limit}")
        self.used += 1


@dataclass(frozen=True)
class Universe:
    benchmarks: tuple[str, ...]
    etfs: tuple[str, ...]
    large_caps: tuple[str, ...]
    tickers: tuple[str, ...]
    yf_by_ticker: dict[str, str] = field(compare=False, repr=False)
    snapshot_date: str | None = None
    sha256: str = ""

    def as_dict(self) -> dict:
        return {
            "benchmarks": list(self.benchmarks),
            "etfs": list(self.etfs),
            "large_caps": list(self.large_caps),
            "tickers": list(self.tickers),
            "snapshot_date": self.snapshot_date,
            "sha256": self.sha256,
        }


def _snapshot_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    raw = os.environ.get(SNAPSHOT_ENV)
    if not raw:
        return DEFAULT_SNAPSHOT
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_absolute() else REPO_ROOT / candidate


def _table_exists(con, name: str) -> bool:
    return con.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema='main' AND table_name=?",
        [name],
    ).fetchone() is not None


def _utc_naive(value: datetime | pd.Timestamp) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        return stamp
    return stamp.tz_convert("UTC").tz_localize(None)


def _aware_utc(value: datetime | pd.Timestamp | None) -> pd.Timestamp:
    stamp = pd.Timestamp(value) if value is not None else pd.Timestamp.now(tz="UTC")
    if stamp.tzinfo is None:
        return stamp.tz_localize("UTC")
    return stamp.tz_convert("UTC")


def _date_key(value: date | datetime | str | pd.Timestamp) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return pd.Timestamp(value).date()


def live_frame_cutoff(day: date | datetime | str | pd.Timestamp) -> pd.Timestamp:
    """The latest observation time allowed in a live frame for one session.

    08:30 New York leaves the P15 pre-open and the 09:30 next-open fill on the
    safe side of the availability boundary.  It is deliberately earlier than
    any 09:25 shortcut.
    """
    session_day = _date_key(day)
    wall = datetime.combine(session_day, LIVE_FRAME_CUTOFF, tzinfo=NEW_YORK)
    return pd.Timestamp(wall).tz_convert("UTC")


def classify_session(ts: datetime | str | pd.Timestamp) -> str:
    """Classify one bar-start timestamp into the four New York sessions.

    A bar at 09:30 is regular; a bar at the scheduled close is afterhours.  The
    NYSE calendar supplies early closes, holidays and DST is handled by the
    America/New_York conversion.
    """
    stamp = pd.Timestamp(ts)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    ny = stamp.tz_convert(NEW_YORK)
    day = ny.date()
    if not nyse.is_session(day):
        return "unsupported_calendar"
    wall = ny.timetz().replace(tzinfo=None)
    regular_close = nyse.session_close(day)
    if clock_time(4) <= wall < clock_time(9, 30):
        return "premarket"
    if clock_time(9, 30) <= wall < regular_close:
        return "regular"
    if regular_close <= wall < clock_time(20):
        return "afterhours"
    return "overnight"


def _select_universe(con) -> Universe:
    snapshot_date = con.execute("SELECT MAX(date) FROM prices").fetchone()[0]
    fundamentals = ""
    if _table_exists(con, "fundamentals"):
        fundamentals = """
        , latest_fund AS (
            SELECT ticker, market_cap FROM (
                SELECT ticker, market_cap,
                       ROW_NUMBER() OVER (
                           PARTITION BY ticker ORDER BY as_of DESC, fetched_at DESC
                       ) AS rn
                FROM fundamentals
                WHERE market_cap IS NOT NULL
            ) WHERE rn = 1
        )
        """
    join_fund = "LEFT JOIN latest_fund f USING (ticker)" if fundamentals else ""
    fund_col = "f.market_cap" if fundamentals else "NULL::DOUBLE AS market_cap"
    rows = con.execute(
        f"""
        WITH recent AS (
            SELECT p.ticker, p.close * p.volume AS dollar_volume,
                   ROW_NUMBER() OVER (PARTITION BY p.ticker ORDER BY p.date DESC) AS rn
            FROM prices p
            WHERE p.date >= (SELECT MAX(date) FROM prices) - INTERVAL 40 DAY
        ), mdv AS (
            SELECT ticker, median(dollar_volume) AS mdv
            FROM recent
            WHERE rn <= 20
            GROUP BY ticker
            HAVING COUNT(*) >= 5
        )
        {fundamentals}
        SELECT u.ticker, u.yf_ticker, u.etf, m.mdv, {fund_col}
        FROM universe u
        JOIN mdv m USING (ticker)
        {join_fund}
        WHERE u.active AND u.liquid
        ORDER BY m.mdv DESC, u.ticker
        """
    ).fetchall()

    etfs: list[str] = []
    large_caps: list[str] = []
    yf_by_ticker: dict[str, str] = {}
    for ticker, yf_ticker, is_etf, _mdv, market_cap in rows:
        ticker = str(ticker).upper()
        yf_by_ticker.setdefault(ticker, str(yf_ticker or ticker))
        if ticker in BENCHMARKS:
            continue
        if is_etf and len(etfs) < UNIVERSE_ETF_LIMIT:
            etfs.append(ticker)
        elif (
            not is_etf
            and market_cap is not None
            and float(market_cap) >= LARGE_CAP_MIN_MARKET_CAP
            and len(large_caps) < UNIVERSE_LARGE_CAP_LIMIT
        ):
            large_caps.append(ticker)

    tickers: list[str] = []
    for ticker in (*BENCHMARKS, *etfs, *large_caps):
        if ticker not in tickers:
            tickers.append(ticker)
            yf_by_ticker.setdefault(ticker, ticker)
    digest = hashlib.sha256(json.dumps(tickers, separators=(",", ":")).encode()).hexdigest()
    return Universe(
        benchmarks=tuple(BENCHMARKS),
        etfs=tuple(etfs),
        large_caps=tuple(large_caps),
        tickers=tuple(tickers),
        yf_by_ticker={ticker: yf_by_ticker[ticker] for ticker in tickers},
        snapshot_date=None if snapshot_date is None else str(snapshot_date),
        sha256=digest,
    )


def build_universe(snapshot_path: str | Path | None = None) -> Universe:
    """Freeze the prototype universe from the published snapshot read-only."""
    path = _snapshot_path(snapshot_path)
    if not path.exists():
        raise FileNotFoundError(
            f"published snapshot not found: {path}; set {SNAPSHOT_ENV} or pass --snapshot"
        )
    con = db.connect(path, read_only=True, wait_s=0)
    try:
        return _select_universe(con)
    finally:
        con.close()


def _batches(items: list, size: int) -> Iterable[list]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _frame_from_sub(sub: pd.DataFrame, ticker: str, interval: str) -> pd.DataFrame | None:
    if sub is None or sub.empty:
        return None
    sub = sub.reset_index()
    sub = sub.rename(columns={sub.columns[0]: "ts"})
    out = sub.reindex(columns=["ts", "Open", "High", "Low", "Close", "Volume"]).rename(
        columns=_YF_FIELDS
    )
    out["ticker"] = ticker
    out["interval"] = interval
    out["ts"] = pd.to_datetime(out["ts"], utc=True).dt.tz_localize(None)
    for column in ("open", "high", "low", "close", "volume"):
        out[column] = pd.to_numeric(out[column], errors="coerce")
    out = out.dropna(subset=["open", "high", "low", "close", "volume"])
    out = out[(out[["open", "high", "low", "close"]] > 0).all(axis=1)]
    out = out[(out["volume"] >= 0) & (out["volume"] == out["volume"].round())]
    if out.empty:
        return None
    out["volume"] = out["volume"].astype("int64")
    return out[["ticker", "ts", "interval", "open", "high", "low", "close", "volume"]]


def _extract_long(raw: pd.DataFrame, yf_to_canon: dict[str, str], interval: str) -> pd.DataFrame:
    if raw is None or raw.empty:
        return pd.DataFrame()
    frames: list[pd.DataFrame] = []
    if isinstance(raw.columns, pd.MultiIndex):
        available = set(raw.columns.get_level_values(0))
        for yf_ticker, ticker in yf_to_canon.items():
            if yf_ticker in available:
                frame = _frame_from_sub(raw[yf_ticker], ticker, interval)
                if frame is not None:
                    frames.append(frame)
    elif len(yf_to_canon) == 1:
        ((yf_ticker, ticker),) = yf_to_canon.items()
        frame = _frame_from_sub(raw, ticker, interval)
        if frame is not None:
            frames.append(frame)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _download(
    tickers: list[str],
    *,
    interval: str,
    period: str,
    budget: RequestBudget,
) -> pd.DataFrame:
    """One polite yfinance batch, with one retry only while budget remains."""
    kwargs = dict(
        period=period,
        interval=interval,
        prepost=True,
        group_by="ticker",
        auto_adjust=False,
        threads=False,
        progress=False,
    )
    budget.spend()
    try:
        return yf.download(tickers, **kwargs)
    except Exception as exc:  # noqa: BLE001 - network failure is data, not a crash
        log.warning("[extended-hours] %s batch failed (%s)", interval, exc)
        if not budget.can_spend():
            raise
        time.sleep(RETRY_SLEEP_S)
        budget.spend()
        return yf.download(tickers, **kwargs)


def _prepare_bars(
    raw: pd.DataFrame,
    yf_to_canon: dict[str, str],
    interval: str,
    now: pd.Timestamp,
) -> pd.DataFrame:
    frame = _extract_long(raw, yf_to_canon, interval)
    if frame.empty:
        return frame
    now_naive = _utc_naive(now)
    frame["ts_utc"] = frame["ts"]
    frame["fetched_at"] = now_naive
    frame["available_at"] = frame["ts_utc"] + INTERVALS[interval]
    # Explicit point-in-time rule: a bar is usable only after its interval has
    # closed and only after this capture actually fetched it.
    frame = frame[frame["available_at"] <= now_naive].copy()
    if frame.empty:
        return frame
    frame["session"] = frame["ts_utc"].map(classify_session)
    frame["source"] = f"yfinance:{interval}"
    return frame[[
        "ticker", "ts_utc", "session", "open", "high", "low", "close", "volume",
        "source", "fetched_at", "available_at", "interval",
    ]]


def _select_frame(frames: list[pd.DataFrame]) -> pd.DataFrame:
    if not frames:
        return pd.DataFrame(columns=FRAME_COLUMNS)
    combined = pd.concat(frames, ignore_index=True)
    if combined.empty:
        return pd.DataFrame(columns=FRAME_COLUMNS)
    combined["_priority"] = combined["interval"].map({"1m": 0, "5m": 1}).fillna(9)
    combined = combined.sort_values(["ticker", "ts_utc", "_priority"])
    combined = combined.drop_duplicates(["ticker", "ts_utc"], keep="first")
    return combined[list(FRAME_COLUMNS)].reset_index(drop=True)


def _write_parquet(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    con = db.connect(":memory:")
    try:
        with db.registered_frame(con, "extended_hours_frame", frame):
            target = str(temp_path).replace("'", "''")
            con.execute(
                f"COPY (SELECT * FROM extended_hours_frame) TO '{target}' (FORMAT PARQUET)"
            )
        os.replace(temp_path, path)
    finally:
        con.close()
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


def load_session_frame(
    day: date | datetime | str | pd.Timestamp,
    *,
    store_dir: str | Path | None = None,
    as_of: datetime | str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Read one date's Parquet partition without touching the operational store.

    `as_of` is optional and explicit.  It filters on both `available_at` (the
    bar's interval end) and `fetched_at` (when this capture observed it).  Pass
    ``"live"`` to use the 08:30 New York cutoff for that date.
    """
    path = Path(store_dir or DEFAULT_STORE_DIR) / f"{_date_key(day).isoformat()}.parquet"
    if not path.exists():
        return pd.DataFrame(columns=FRAME_COLUMNS)
    con = db.connect(":memory:")
    try:
        frame = con.execute("SELECT * FROM read_parquet(?)", [str(path)]).df()
    finally:
        con.close()
    for column in ("ts_utc", "fetched_at", "available_at"):
        frame[column] = pd.to_datetime(frame[column], utc=True)
    if as_of is not None:
        cutoff = live_frame_cutoff(day) if as_of == "live" else _aware_utc(as_of)
        frame = frame[(frame["available_at"] <= cutoff) & (frame["fetched_at"] <= cutoff)]
    return frame[list(FRAME_COLUMNS)].sort_values(["ticker", "ts_utc"]).reset_index(drop=True)


def _coverage_for(frame: pd.DataFrame) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    if frame.empty:
        return out
    counts = frame.groupby(["ticker", "session"], sort=True).size()
    for (ticker, session), count in counts.items():
        out.setdefault(str(ticker), {})[str(session)] = int(count)
    return out


def _partition_dates(frame: pd.DataFrame) -> pd.Series:
    return pd.to_datetime(frame["ts_utc"], utc=True).dt.tz_convert(NEW_YORK).dt.date


def _previous_session(day: date) -> date:
    cursor = day - timedelta(days=1)
    while not nyse.is_session(cursor):
        cursor -= timedelta(days=1)
    return cursor


def overnight_gap(
    day: date | datetime | str | pd.Timestamp,
    *,
    store_dir: str | Path | None = None,
    as_of: datetime | str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Derive the gap from adjacent closes; never invent an overnight bar."""
    session_day = _date_key(day)
    if not nyse.is_session(session_day):
        return pd.DataFrame(columns=[
            "ticker", "previous_session", "previous_close", "next_session", "next_open", "gap",
        ])
    previous_day = _previous_session(session_day)
    previous = load_session_frame(previous_day, store_dir=store_dir, as_of=as_of)
    current = load_session_frame(session_day, store_dir=store_dir, as_of=as_of)
    previous = previous[previous["session"] == "regular"].sort_values(["ticker", "ts_utc"])
    current = current[current["session"].isin(["premarket", "regular"])].sort_values(
        ["ticker", "ts_utc"]
    )
    if previous.empty or current.empty:
        return pd.DataFrame(columns=[
            "ticker", "previous_session", "previous_close", "next_session", "next_open", "gap",
        ])
    previous_close = previous.groupby("ticker", as_index=False).tail(1)[["ticker", "close"]]
    next_open = current.groupby("ticker", as_index=False).head(1)[["ticker", "open"]]
    merged = previous_close.merge(next_open, on="ticker", how="inner")
    merged = merged.rename(columns={"close": "previous_close", "open": "next_open"})
    merged["previous_session"] = previous_day
    merged["next_session"] = session_day
    merged["gap"] = merged["next_open"] / merged["previous_close"] - 1.0
    return merged[[
        "ticker", "previous_session", "previous_close", "next_session", "next_open", "gap",
    ]].sort_values("ticker").reset_index(drop=True)


def collect(
    now: datetime | pd.Timestamp | None = None,
    *,
    snapshot_path: str | Path | None = None,
    store_dir: str | Path | None = None,
    report_dir: str | Path | None = None,
    request_budget: int = REQUEST_BUDGET,
    download: Callable[..., pd.DataFrame] | None = None,
    universe: Universe | None = None,
    sleep_s: float = BATCH_SLEEP_S,
) -> dict:
    """Pull both free windows, partition by New York date, and report coverage."""
    if request_budget < 0:
        raise ValueError("request_budget must be non-negative")
    now_utc = _aware_utc(now)
    frozen = universe or build_universe(snapshot_path)
    budget = RequestBudget(request_budget)
    downloader = download or _download
    frames: list[pd.DataFrame] = []
    failed_batches = 0
    budget_exhausted = False
    yf_to_canon = {frozen.yf_by_ticker[ticker]: ticker for ticker in frozen.tickers}

    for interval, period in PERIODS.items():
        yf_tickers = [frozen.yf_by_ticker[ticker] for ticker in frozen.tickers]
        for batch in _batches(yf_tickers, BATCH_SIZE):
            if not budget.can_spend():
                budget_exhausted = True
                break
            try:
                raw = downloader(
                    batch, interval=interval, period=period, budget=budget,
                )
            except RequestBudgetExceeded:
                budget_exhausted = True
                failed_batches += 1
                break
            except Exception as exc:  # noqa: BLE001 - report a missing batch, keep going
                failed_batches += 1
                log.warning("[extended-hours] %s batch failed (%s)", interval, exc)
                continue
            frame = _prepare_bars(raw, {ticker: yf_to_canon[ticker] for ticker in batch}, interval, now_utc)
            if not frame.empty:
                frames.append(frame)
            if sleep_s:
                time.sleep(sleep_s)
        if budget_exhausted:
            break

    selected = _select_frame(frames)
    store_path = Path(store_dir or DEFAULT_STORE_DIR)
    report_path = Path(report_dir or DEFAULT_REPORT_DIR)
    dates = sorted(set(_partition_dates(selected))) if not selected.empty else []
    all_raw = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    written: list[str] = []

    for day in dates:
        day_key = day.isoformat()
        day_selected = selected[_partition_dates(selected) == day]
        _write_parquet(day_selected, store_path / f"{day_key}.parquet")
        day_raw = all_raw[_partition_dates(all_raw) == day]
        coverage: dict[str, dict[str, dict[str, int]]] = {}
        missing: dict[str, list[str]] = {}
        for interval in INTERVALS:
            interval_frame = day_raw[day_raw["interval"] == interval]
            interval_coverage = _coverage_for(interval_frame)
            missing[interval] = [ticker for ticker in frozen.tickers if ticker not in interval_coverage]
            for ticker in frozen.tickers:
                coverage.setdefault(ticker, {})[interval] = interval_coverage.get(ticker, {})
        manifest = {
            "date": day_key,
            "generated_at": now_utc.isoformat(),
            "universe": frozen.as_dict(),
            "requests": {
                "limit": request_budget,
                "used": budget.used,
                "failed_batches": failed_batches,
                "budget_exhausted": budget_exhausted,
            },
            "rows": {
                "selected": int(len(day_selected)),
                "1m": int((day_raw["interval"] == "1m").sum()),
                "5m": int((day_raw["interval"] == "5m").sum()),
            },
            "session_support": {
                "premarket": "supported",
                "regular": "supported",
                "afterhours": "supported",
                "overnight": "unsupported_source_window",
                "unsupported_calendar": "unsupported_calendar",
            },
            "overnight_gap": "derived from the prior regular close and the next session's first premarket or regular open; no overnight bars are fabricated",
            "coverage": coverage,
            "missing": missing,
        }
        rsc.write_text_atomic(
            report_path / f"{day_key}.json",
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        )
        written.append(day_key)

    return {
        "generated_at": now_utc.isoformat(),
        "universe": frozen.as_dict(),
        "dates_written": written,
        "rows_selected": int(len(selected)),
        "requests": {
            "limit": request_budget,
            "used": budget.used,
            "failed_batches": failed_batches,
            "budget_exhausted": budget_exhausted,
        },
        "store_dir": str(store_path),
        "report_dir": str(report_path),
    }


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Extended-hours data and session-frame prototype")
    parser.add_argument("--snapshot", default=None, help="published snapshot path")
    parser.add_argument("--store-dir", default=None, help="host-only Parquet directory")
    parser.add_argument("--report-dir", default=None, help="host-only manifest directory")
    parser.add_argument("--request-budget", type=int, default=REQUEST_BUDGET)
    parser.add_argument("--now", default=None, help="UTC timestamp for a deterministic run")
    args = parser.parse_args()
    result = collect(
        now=args.now,
        snapshot_path=args.snapshot,
        store_dir=args.store_dir,
        report_dir=args.report_dir,
        request_budget=args.request_budget,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
