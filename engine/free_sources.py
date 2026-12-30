"""Isolated parsing and storage for P3's free survivor-data sources."""
from __future__ import annotations

import csv
import fcntl
import hashlib
import io
import json
import math
import os
import re
import stat
import time
import zipfile
from collections.abc import Callable, Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb

from engine.lib import db
from engine.lib.log import get_logger
from engine.lib.settings import REPO_ROOT
from sim import nyse

TIINGO_SOURCE = "tiingo_supported_tickers"
MASSIVE_SOURCE = "massive_grouped_daily"
TIINGO_COLUMNS = (
    "ticker", "exchange", "assetType", "priceCurrency", "startDate", "endDate"
)
US_STOCK_EXCHANGES = frozenset({
    "AMEX", "ARCA", "BATS", "CBOE", "IEX", "NASDAQ", "NYSE", "NYSE ARCA", "NYSE MKT",
    "NYSE NAT",
})
MAX_ARCHIVE_BYTES = 64_000_000
MAX_UNCOMPRESSED_BYTES = 128_000_000
MAX_RESPONSE_BYTES = 32_000_000
MAX_SPLIT_RESULTS = 1_000
SHA256 = re.compile(r"^[0-9a-f]{64}$")
MASSIVE_TICKER = re.compile(r"^[A-Z0-9][A-Za-z0-9./^-]{0,31}$")  # lowercase marks preferreds/warrants
MASSIVE_RATE_LOCK = Path.home() / ".local/state/massive-rate.lock"
MASSIVE_RATE_INTERVAL_SECONDS = 13.0
_NEW_YORK = ZoneInfo("America/New_York")
log = get_logger("free_sources")


class FreeSourceError(ValueError):
    """A free-source response or local artifact violates the Phase 0 contract."""


def wait_for_massive_rate_limit(
    *, lock_path: Path = MASSIVE_RATE_LOCK,
    interval_seconds: float = MASSIVE_RATE_INTERVAL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    check: Callable[[], None] | None = None,
) -> float:
    """Reserve one key-wide Massive call, serialized across local processes.

    The monotonic start time lives in the locked file. Holding the advisory lock while waiting
    means a daily and minute process cannot both reserve the next call. A value from before a
    reboot is safely ignored because the monotonic clock moves backwards across reboots.
    """
    if interval_seconds <= 0:
        raise FreeSourceError("Massive rate interval must be positive")
    lock_path = Path(lock_path).expanduser()
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise FreeSourceError("secure Massive rate-lock opening is unavailable")
    try:
        descriptor = os.open(lock_path, flags | nofollow, 0o600)
    except OSError as exc:
        raise FreeSourceError("Massive rate lock is unsafe or unreadable") from exc
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise FreeSourceError("Massive rate lock must be an owner-only regular file")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        os.lseek(descriptor, 0, os.SEEK_SET)
        raw = os.read(descriptor, 128)
        try:
            last_started = float(raw.decode("ascii").strip()) if raw else None
        except (UnicodeDecodeError, ValueError) as exc:
            raise FreeSourceError("Massive rate-lock timestamp is invalid") from exc
        current = clock()
        if last_started is not None and last_started <= current:
            remaining = interval_seconds - (current - last_started)
            if remaining > 0:
                sleep(remaining)
        if check is not None:
            check()
        started = clock()
        body = f"{started:.9f}\n".encode("ascii")
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.ftruncate(descriptor, 0)
        os.write(descriptor, body)
        os.fsync(descriptor)
        return started
    finally:
        os.close(descriptor)


def _configured_path(environ: Mapping[str, str], name: str, default: Path) -> Path:
    raw = environ.get(name)
    if not raw:
        return default
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_absolute() else REPO_ROOT / candidate


def default_database(environ: Mapping[str, str] = os.environ) -> Path:
    return _configured_path(
        environ, "TRADING_ENGINE_FREE_SOURCES_DB", REPO_ROOT / "store/pit/free-sources.duckdb"
    )


def default_data_dir(environ: Mapping[str, str] = os.environ) -> Path:
    return _configured_path(
        environ, "TRADING_ENGINE_FREE_SOURCES_DIR", REPO_ROOT / "store/pit/free-sources"
    )


def init_schema(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """CREATE TABLE IF NOT EXISTS free_security_master (
        source VARCHAR NOT NULL, source_sha256 VARCHAR NOT NULL, fetched_at TIMESTAMP NOT NULL,
        source_row BIGINT NOT NULL, ticker VARCHAR NOT NULL, exchange VARCHAR NOT NULL,
        asset_type VARCHAR NOT NULL, price_currency VARCHAR NOT NULL,
        start_date DATE NOT NULL, end_date DATE,
        PRIMARY KEY(source_sha256, source_row))"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS free_daily_bars (
        date DATE NOT NULL, ticker VARCHAR NOT NULL,
        o DOUBLE NOT NULL, h DOUBLE NOT NULL, l DOUBLE NOT NULL, c DOUBLE NOT NULL,
        volume DOUBLE NOT NULL, vwap DOUBLE, source VARCHAR NOT NULL,
        fetched_at TIMESTAMP NOT NULL, source_sha256 VARCHAR NOT NULL,
        PRIMARY KEY(source_sha256, date, ticker))"""
    )
    # Fractional-share trading makes consolidated volume non-integer; widen older tables.
    volume_type = con.execute(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name='free_daily_bars' AND column_name='volume'"
    ).fetchone()
    if volume_type and volume_type[0] != "DOUBLE":
        con.execute("ALTER TABLE free_daily_bars ALTER volume TYPE DOUBLE")
    con.execute(
        """CREATE TABLE IF NOT EXISTS free_daily_bars_rejected (
        date DATE NOT NULL, row_index BIGINT NOT NULL, ticker VARCHAR, reason VARCHAR NOT NULL,
        raw_item VARCHAR NOT NULL, source VARCHAR NOT NULL, fetched_at TIMESTAMP NOT NULL,
        source_sha256 VARCHAR NOT NULL, PRIMARY KEY(source_sha256, row_index))"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS free_splits (
        ticker VARCHAR NOT NULL, ex_date DATE NOT NULL,
        split_from DOUBLE NOT NULL, split_to DOUBLE NOT NULL,
        fetched_at TIMESTAMP NOT NULL, source_sha256 VARCHAR NOT NULL,
        status VARCHAR NOT NULL DEFAULT 'active',
        pending_withdrawal_at TIMESTAMP, pending_withdrawal_source_sha256 VARCHAR,
        withdrawn_at TIMESTAMP, withdrawn_source_sha256 VARCHAR,
        PRIMARY KEY(ticker, ex_date))"""
    )
    con.execute("ALTER TABLE free_splits ADD COLUMN IF NOT EXISTS status VARCHAR DEFAULT 'active'")
    con.execute(
        "ALTER TABLE free_splits ADD COLUMN IF NOT EXISTS pending_withdrawal_at TIMESTAMP"
    )
    con.execute(
        "ALTER TABLE free_splits ADD COLUMN IF NOT EXISTS pending_withdrawal_source_sha256 VARCHAR"
    )
    con.execute("ALTER TABLE free_splits ADD COLUMN IF NOT EXISTS withdrawn_at TIMESTAMP")
    con.execute(
        "ALTER TABLE free_splits ADD COLUMN IF NOT EXISTS withdrawn_source_sha256 VARCHAR"
    )
    con.execute(
        """CREATE OR REPLACE MACRO free_daily_bars_adjusted_asof(cutoff_date) AS TABLE (
        WITH canonical AS (
            SELECT *
            FROM free_daily_bars
            QUALIFY ROW_NUMBER() OVER (
                PARTITION BY date, ticker ORDER BY fetched_at DESC, source_sha256 DESC
            ) = 1
        ), adjusted AS (
            SELECT b.*,
                   COALESCE((
                       SELECT PRODUCT(s.split_to / s.split_from)
                       FROM free_splits s
                       WHERE s.ticker = b.ticker
                         AND s.status IN ('active', 'pending_withdrawal')
                         AND s.ex_date > b.date
                         AND s.ex_date > CAST(b.fetched_at AS DATE)
                         AND s.ex_date <= cutoff_date
                   ), 1.0) AS split_factor
            FROM canonical b
        )
        SELECT date, ticker,
               o / split_factor AS o, h / split_factor AS h,
               l / split_factor AS l, c / split_factor AS c,
               volume * split_factor AS volume,
               vwap / split_factor AS vwap,
               source, fetched_at, source_sha256
        FROM adjusted)"""
    )
    con.execute(
        """CREATE OR REPLACE VIEW free_daily_bars_adjusted AS
        SELECT * FROM free_daily_bars_adjusted_asof(
            CAST(CURRENT_TIMESTAMP AT TIME ZONE 'UTC' AS DATE)
        )"""
    )


def _utc_naive(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise FreeSourceError(f"{field} must be timezone-aware")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _iso_date(raw: object, field: str, *, optional: bool = False) -> date | None:
    if optional and raw == "":
        return None
    if not isinstance(raw, str):
        raise FreeSourceError(f"{field} is invalid")
    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise FreeSourceError(f"{field} is invalid") from exc
    if parsed.isoformat() != raw:
        raise FreeSourceError(f"{field} is not canonical")
    return parsed


def parse_tiingo_archive(body: bytes) -> list[dict]:
    """Return the USD Stock rows on named US exchanges from one exact Tiingo ZIP."""
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_ARCHIVE_BYTES:
        raise FreeSourceError("Tiingo archive size is invalid")
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            members = [item for item in archive.infolist() if not item.is_dir()]
            if len(members) != 1:
                raise FreeSourceError("Tiingo archive must contain one file")
            member = members[0]
            path = Path(member.filename)
            if (path.is_absolute() or ".." in path.parts or member.flag_bits & 0x1
                    or member.file_size > MAX_UNCOMPRESSED_BYTES):
                raise FreeSourceError("Tiingo archive member is unsafe")
            raw = archive.read(member)
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise FreeSourceError("Tiingo archive is unreadable") from exc
    if len(raw) > MAX_UNCOMPRESSED_BYTES:
        raise FreeSourceError("Tiingo archive expands beyond the size limit")
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig", errors="strict")))
    except UnicodeDecodeError as exc:
        raise FreeSourceError("Tiingo CSV is not UTF-8") from exc
    if tuple(reader.fieldnames or ()) != TIINGO_COLUMNS:
        raise FreeSourceError("Tiingo CSV columns are invalid")
    rows = []
    for source_row, raw_row in enumerate(reader, 2):
        if set(raw_row) != set(TIINGO_COLUMNS) or any(value is None for value in raw_row.values()):
            raise FreeSourceError(f"Tiingo row {source_row} shape is invalid")
        exchange = raw_row["exchange"].strip().upper()
        if (raw_row["assetType"].strip() != "Stock"
                or raw_row["priceCurrency"].strip().upper() != "USD"
                or exchange not in US_STOCK_EXCHANGES):
            continue
        ticker = raw_row["ticker"].strip().upper()
        if not ticker or len(ticker) > 64 or not ticker.isprintable():
            raise FreeSourceError(f"Tiingo row {source_row} ticker is invalid")
        start = _iso_date(raw_row["startDate"].strip(), f"Tiingo row {source_row} startDate")
        end = _iso_date(
            raw_row["endDate"].strip(), f"Tiingo row {source_row} endDate", optional=True
        )
        if end is not None and start > end:
            raise FreeSourceError(f"Tiingo row {source_row} interval is invalid")
        rows.append({
            "source_row": source_row, "ticker": ticker, "exchange": exchange,
            "asset_type": "Stock", "price_currency": "USD",
            "start_date": start, "end_date": end,
        })
    if not rows:
        raise FreeSourceError("Tiingo archive has no admitted US Stock rows")
    return rows


def load_security_master(
    con: duckdb.DuckDBPyConnection, body: bytes, *, fetched_at: datetime,
) -> dict:
    rows = parse_tiingo_archive(body)
    source_sha = hashlib.sha256(body).hexdigest()
    fetched = _utc_naive(fetched_at, "fetched_at")
    init_schema(con)
    before = int(con.execute(
        "SELECT COUNT(*) FROM free_security_master WHERE source_sha256=?", [source_sha]
    ).fetchone()[0])
    with db.transaction(con):
        con.executemany(
            """INSERT OR IGNORE INTO free_security_master VALUES
            (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [[TIINGO_SOURCE, source_sha, fetched, row["source_row"], row["ticker"],
              row["exchange"], row["asset_type"], row["price_currency"],
              row["start_date"], row["end_date"]] for row in rows],
        )
    stored = int(con.execute(
        "SELECT COUNT(*) FROM free_security_master WHERE source_sha256=?", [source_sha]
    ).fetchone()[0])
    if stored != len(rows):
        raise FreeSourceError("stored Tiingo batch differs from the source archive")
    return {
        "source": TIINGO_SOURCE, "source_sha256": source_sha, "row_count": len(rows),
        "inserted": stored - before, "replayed": before == stored,
    }


def _number(raw: object, field: str, *, positive: bool = True) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise FreeSourceError(f"Massive {field} is invalid")
    value = float(raw)
    if not math.isfinite(value) or (positive and value <= 0) or (not positive and value < 0):
        raise FreeSourceError(f"Massive {field} is invalid")
    return value


def _massive_reject(index: int, item: object, reason: str) -> dict:
    ticker = item.get("T") if isinstance(item, dict) else None
    return {"row_index": index, "ticker": ticker if isinstance(ticker, str) else None,
            "reason": reason,
            "raw_item": json.dumps(item, sort_keys=True, separators=(",", ":"))}


MASSIVE_MAX_REJECTED_SHARE = 0.05
# From the 2026-11-16 session the free tier labels grouped-daily responses DELAYED, as it
# already does for option aggregates; the capture fetches a closed session the next morning.
MASSIVE_DAILY_STATUSES = frozenset({"OK", "DELAYED"})


def parse_massive_grouped_daily_with_rejects(
    body: bytes, session_date: date,
) -> tuple[list[dict], list[dict]]:
    """Validate a recorded adjusted grouped-daily response without network access.

    The envelope is all-or-nothing. Individual bars that fail validation are returned as
    rejects with a reason instead of failing the date, because real consolidated data carries
    a few malformed prints; more than MASSIVE_MAX_REJECTED_SHARE rejects fails the date.
    """
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_RESPONSE_BYTES:
        raise FreeSourceError("Massive response size is invalid")
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, ValueError) as exc:
        raise FreeSourceError("Massive response is not valid JSON") from exc
    results = payload.get("results") if isinstance(payload, dict) else None
    count = payload.get("resultsCount") if isinstance(payload, dict) else None
    if isinstance(payload, dict) and payload.get("status") in MASSIVE_DAILY_STATUSES \
            and count == 0 and results is None:
        results = []
    if (payload.get("status") not in MASSIVE_DAILY_STATUSES or payload.get("adjusted") is not True
            or isinstance(count, bool) or not isinstance(count, int) or count < 0
            or not isinstance(results, list) or count != len(results)):
        raise FreeSourceError("Massive response envelope is invalid")
    parsed, rejected, seen = [], [], set()
    for index, item in enumerate(results):
        ticker = item.get("T") if isinstance(item, dict) else None

        if not isinstance(item, dict):
            rejected.append(_massive_reject(index, item, "shape"))
            continue
        timestamp = item.get("t")
        if not isinstance(ticker, str) or MASSIVE_TICKER.fullmatch(ticker) is None:
            rejected.append(_massive_reject(index, item, "ticker_format"))
            continue
        if ticker in seen:
            rejected.append(_massive_reject(index, item, "duplicate_ticker"))
            continue
        if isinstance(timestamp, bool) or not isinstance(timestamp, int):
            rejected.append(_massive_reject(index, item, "timestamp"))
            continue
        try:
            # Daily timestamps can be after UTC midnight while still in the requested session.
            event_date = datetime.fromtimestamp(timestamp / 1000, timezone.utc).astimezone(
                _NEW_YORK
            ).date()
        except (OSError, OverflowError, ValueError):
            rejected.append(_massive_reject(index, item, "timestamp"))
            continue
        if event_date != session_date:
            rejected.append(_massive_reject(index, item, "date_mismatch"))
            continue
        try:
            o, high, low, close = (
                _number(item.get("o"), "open"), _number(item.get("h"), "high"),
                _number(item.get("l"), "low"), _number(item.get("c"), "close"),
            )
            volume_value = _number(item.get("v"), "volume", positive=False)
            raw_vwap = item.get("vw")
            vwap = None if raw_vwap is None else _number(raw_vwap, "vwap")
        except FreeSourceError:
            rejected.append(_massive_reject(index, item, "number"))
            continue
        if low > min(o, high, close) or high < max(o, low, close):
            rejected.append(_massive_reject(index, item, "ohlc_relationship"))
            continue
        parsed.append({
            "date": session_date, "ticker": ticker, "o": o, "h": high, "l": low,
            "c": close, "volume": volume_value, "vwap": vwap,
        })
        seen.add(ticker)
    if results and len(rejected) > MASSIVE_MAX_REJECTED_SHARE * len(results):
        raise FreeSourceError(
            f"Massive rejected {len(rejected)} of {len(results)} bars, above the "
            f"{MASSIVE_MAX_REJECTED_SHARE:.0%} limit"
        )
    return parsed, rejected


def parse_massive_grouped_daily(body: bytes, session_date: date) -> list[dict]:
    """Return the accepted bars of a recorded grouped-daily response."""
    return parse_massive_grouped_daily_with_rejects(body, session_date)[0]


def load_daily_bars(
    con: duckdb.DuckDBPyConnection, body: bytes, *, session_date: date, fetched_at: datetime,
) -> dict:
    rows, rejected = parse_massive_grouped_daily_with_rejects(body, session_date)
    source_sha = hashlib.sha256(body).hexdigest()
    fetched = _utc_naive(fetched_at, "fetched_at")
    init_schema(con)
    before = int(con.execute(
        "SELECT COUNT(*) FROM free_daily_bars WHERE source_sha256=?", [source_sha]
    ).fetchone()[0])
    with db.transaction(con):
        if rows:
            con.executemany(
                """INSERT OR IGNORE INTO free_daily_bars VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [[row["date"], row["ticker"], row["o"], row["h"], row["l"], row["c"],
                  row["volume"], row["vwap"], MASSIVE_SOURCE, fetched, source_sha]
                 for row in rows],
            )
        if rejected:
            con.executemany(
                """INSERT OR IGNORE INTO free_daily_bars_rejected VALUES
                (?, ?, ?, ?, ?, ?, ?, ?)""",
                [[session_date, item["row_index"], item["ticker"], item["reason"],
                  item["raw_item"], MASSIVE_SOURCE, fetched, source_sha]
                 for item in rejected],
            )
    stored = int(con.execute(
        "SELECT COUNT(*) FROM free_daily_bars WHERE source_sha256=?", [source_sha]
    ).fetchone()[0])
    if stored != len(rows):
        raise FreeSourceError("stored Massive batch differs from the recorded response")
    return {
        "source": MASSIVE_SOURCE, "source_sha256": source_sha, "date": session_date.isoformat(),
        "row_count": len(rows), "inserted": stored - before, "replayed": before == stored,
        "rejected": len(rejected),
    }


def parse_massive_splits(body: bytes) -> tuple[list[dict], str | None]:
    """Validate one Massive reference-splits response page."""
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_RESPONSE_BYTES:
        raise FreeSourceError("Massive splits response size is invalid")
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, ValueError) as exc:
        raise FreeSourceError("Massive splits response is not valid JSON") from exc
    results = payload.get("results") if isinstance(payload, dict) else None
    count = payload.get("resultsCount", payload.get("count")) if isinstance(payload, dict) else None
    next_url = payload.get("next_url") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("status") != "OK"
        or not isinstance(results, list)
        or len(results) > MAX_SPLIT_RESULTS
        or (count is not None and (isinstance(count, bool) or count != len(results)))
        or (next_url is not None and (not isinstance(next_url, str) or not next_url))
    ):
        raise FreeSourceError("Massive splits response envelope is invalid")
    rows = []
    for item in results:
        if not isinstance(item, dict):
            raise FreeSourceError("Massive split row shape is invalid")
        ticker = item.get("ticker")
        ex_date = _iso_date(item.get("execution_date"), "Massive split execution_date")
        split_from = item.get("split_from")
        split_to = item.get("split_to")
        if (
            not isinstance(ticker, str)
            or MASSIVE_TICKER.fullmatch(ticker) is None
            or isinstance(split_from, bool)
            or not isinstance(split_from, (int, float))
            or isinstance(split_to, bool)
            or not isinstance(split_to, (int, float))
            or not math.isfinite(float(split_from))
            or not math.isfinite(float(split_to))
            or float(split_from) <= 0
            or float(split_to) <= 0
        ):
            raise FreeSourceError("Massive split row is invalid")
        rows.append({
            "ticker": ticker,
            "ex_date": ex_date,
            "split_from": float(split_from),
            "split_to": float(split_to),
        })
    return rows, next_url


def load_splits(
    con: duckdb.DuckDBPyConnection, body: bytes, *, fetched_at: datetime
) -> dict:
    """Insert or refresh the latest observed version of each ticker/ex-date split."""
    fetched = _utc_naive(fetched_at, "Massive split fetched_at")
    rows, next_url = parse_massive_splits(body)
    source_sha = hashlib.sha256(body).hexdigest()
    init_schema(con)
    before = con.execute("SELECT COUNT(*) FROM free_splits").fetchone()[0]
    existing = {
        (ticker, ex_date): (
            status, observed_at, pending_at, withdrawn_at,
        )
        for ticker, ex_date, status, observed_at, pending_at, withdrawn_at
        in con.execute(
            """SELECT ticker,ex_date,status,fetched_at,
                      pending_withdrawal_at,withdrawn_at
            FROM free_splits
            WHERE (ticker,ex_date) IN (
                SELECT UNNEST(?), UNNEST(?)
            )""",
            [
                [row["ticker"] for row in rows],
                [row["ex_date"] for row in rows],
            ],
        ).fetchall()
    } if rows else {}
    if rows:
        con.executemany(
            """INSERT INTO free_splits
            (ticker,ex_date,split_from,split_to,fetched_at,source_sha256,status,
             pending_withdrawal_at,pending_withdrawal_source_sha256,
             withdrawn_at,withdrawn_source_sha256)
            VALUES (?, ?, ?, ?, ?, ?, 'active', NULL, NULL, NULL, NULL)
            ON CONFLICT (ticker,ex_date) DO UPDATE SET
                split_from=excluded.split_from, split_to=excluded.split_to,
                fetched_at=excluded.fetched_at, source_sha256=excluded.source_sha256,
                status='active', pending_withdrawal_at=NULL,
                pending_withdrawal_source_sha256=NULL,
                withdrawn_at=NULL, withdrawn_source_sha256=NULL
            WHERE (
                free_splits.status='active'
                AND excluded.fetched_at > free_splits.fetched_at
            ) OR (
                free_splits.status='pending_withdrawal'
                AND excluded.fetched_at > free_splits.pending_withdrawal_at
            ) OR (
                free_splits.status='withdrawn'
                AND excluded.fetched_at > COALESCE(
                    free_splits.withdrawn_at, free_splits.fetched_at
                )
            )""",
            [[
                row["ticker"], row["ex_date"], row["split_from"], row["split_to"],
                fetched, source_sha,
            ] for row in rows],
        )
    after = con.execute("SELECT COUNT(*) FROM free_splits").fetchone()[0]
    def eligible(key: tuple[str, date]) -> bool:
        if key not in existing:
            return False
        status, observed_at, pending_at, withdrawn_at = existing[key]
        if status == "active":
            return fetched > observed_at
        if status == "pending_withdrawal":
            return pending_at is not None and fetched > pending_at
        return status == "withdrawn" and fetched > (withdrawn_at or observed_at)

    updated = sum(eligible((row["ticker"], row["ex_date"])) for row in rows)
    return {
        "source": "massive_reference_splits",
        "source_sha256": source_sha,
        "row_count": len(rows),
        "inserted": after - before,
        "updated": updated,
        "next_url": next_url,
    }


def reconcile_splits(
    con: duckdb.DuckDBPyConnection, *, observed: set[tuple[str, date]],
    start: date, through: date, fetched_at: datetime, source_sha256: str,
) -> dict:
    """Advance safe absences from active to pending, then pending to withdrawn."""
    start = _date_argument(start, "split reconciliation start")
    through = _date_argument(through, "split reconciliation through")
    fetched = _utc_naive(fetched_at, "split reconciliation fetched_at")
    if start > through or SHA256.fullmatch(source_sha256) is None:
        raise FreeSourceError("Massive split reconciliation identity is invalid")
    init_schema(con)
    current = {
        (ticker, ex_date): (status, last_observed)
        for ticker, ex_date, status, last_observed in con.execute(
            """SELECT ticker,ex_date,status,CASE WHEN status='active' THEN fetched_at
                     ELSE pending_withdrawal_at END FROM free_splits
            WHERE status IN ('active','pending_withdrawal')
              AND ex_date BETWEEN ? AND ?""",
            [start, through],
        ).fetchall()
    }
    absent = sorted(set(current) - observed)
    if current and not observed:
        message = (
            f"[free-splits] ALARM empty complete response with {len(current)} "
            "active or pending splits; withdrawal state unchanged"
        )
        log.error(message)
        return {"pending": 0, "withdrawn": 0, "alarm": message}
    absent_share = len(absent) / len(current) if current else 0.0
    if len(absent) > 3 or absent_share > 0.20:
        message = (
            f"[free-splits] ALARM suspicious absence set {len(absent)}/{len(current)} "
            "exceeds 3 or 20%; withdrawal state unchanged"
        )
        log.error(message)
        return {"pending": 0, "withdrawn": 0, "alarm": message}
    # A replay is not a second observation; never undo newer positive evidence either.
    newer = [key for key in absent if current[key][1] is not None and fetched > current[key][1]]
    pending = [key for key in newer if current[key][0] == "active"]
    withdrawn = [key for key in newer if current[key][0] == "pending_withdrawal"]
    if pending:
        con.executemany(
            """UPDATE free_splits
            SET status='pending_withdrawal', pending_withdrawal_at=?,
                pending_withdrawal_source_sha256=?
            WHERE ticker=? AND ex_date=? AND status='active'""",
            [[fetched, source_sha256, ticker, ex_date] for ticker, ex_date in pending],
        )
    if withdrawn:
        con.executemany(
            """UPDATE free_splits
            SET status='withdrawn', withdrawn_at=?, withdrawn_source_sha256=?
            WHERE ticker=? AND ex_date=? AND status='pending_withdrawal'""",
            [[fetched, source_sha256, ticker, ex_date] for ticker, ex_date in withdrawn],
        )
    return {
        "pending": len(pending), "withdrawn": len(withdrawn), "alarm": None,
    }


def _date_argument(value: date, field: str) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise FreeSourceError(f"{field} must be a date")
    return value


def daily_panel(
    con: duckdb.DuckDBPyConnection, start: date, end: date, *, as_of: date | None = None,
):
    """Return one canonical grouped-daily bar per date and ticker in ``[start, end]``."""
    start = _date_argument(start, "start")
    end = _date_argument(end, "end")
    as_of = None if as_of is None else _date_argument(as_of, "as_of")
    if start > end:
        raise FreeSourceError("daily panel start is after end")
    source = (
        "free_daily_bars_adjusted"
        if as_of is None
        else "free_daily_bars_adjusted_asof(?)"
    )
    params = [start, end] if as_of is None else [as_of, start, end]
    return con.execute(
        f"""SELECT date, ticker, o, h, l, c, volume, vwap
        FROM {source}
        WHERE date BETWEEN ? AND ?
        ORDER BY date, ticker""",
        params,
    ).df()


def mdv60(con: duckdb.DuckDBPyConnection, as_of: date):
    """Return trailing 60-NYSE-session median dollar volume strictly before ``as_of``.

    Dollar volume uses consolidated VWAP times volume when VWAP is present, and close times
    volume otherwise. Missing ticker sessions stay missing rather than pulling older bars into
    the 60-session calendar window.
    """
    as_of = _date_argument(as_of, "as_of")
    sessions: list[date] = []
    candidate = as_of - date.resolution
    while len(sessions) < 60:
        if nyse.is_session(candidate):
            sessions.append(candidate)
        candidate -= date.resolution
    window_start = sessions[-1]
    return con.execute(
        """WITH canonical AS (
            SELECT date, ticker, c, volume, vwap
            FROM free_daily_bars_adjusted_asof(?)
            WHERE date >= ? AND date < ?
        )
        SELECT ticker, MEDIAN(COALESCE(vwap, c) * volume) AS mdv60
        FROM canonical
        GROUP BY ticker
        ORDER BY ticker""",
        [as_of, window_start, as_of],
    ).df()
