"""Offline listing observations. A provider interval is not proof of delisting or identity."""
from __future__ import annotations

import csv
import hashlib
import re
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from engine.free_sources import MAX_RESPONSE_BYTES, FreeSourceError, parse_tiingo_archive

_HEADER = ("Nasdaq Traded", "Symbol", "Security Name", "Listing Exchange", "Market Category",
           "ETF", "Round Lot Size", "Test Issue", "Financial Status", "CQS Symbol",
           "NASDAQ Symbol", "NextShares")
_FOOTER = re.compile(r"File Creation Time:\s*(\d{10}:\d{2})\|+")


def _receipt_time(at: datetime) -> datetime:
    if not isinstance(at, datetime) or at.utcoffset() is None:
        raise FreeSourceError("listing evidence requires a timezone-aware observation time")
    return at.astimezone(timezone.utc)


def nasdaq_rows(body: bytes, *, cache_date: date, available_at: datetime) -> list[dict]:
    """Treat each non-test, Nasdaq-traded entry as one point observation on the footer day.

    ``available_at`` is a verified receipt or the instant these bytes were read, not
    the cache file's mtime. The cache date is solely a bound on the publisher date.
    """
    at = _receipt_time(available_at)
    if type(cache_date) is not date or cache_date > at.date():
        raise FreeSourceError("invalid listing capture date")
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_RESPONSE_BYTES:
        raise FreeSourceError("invalid listing directory size")
    lines = body.decode("utf-8-sig").splitlines()
    footer = _FOOTER.fullmatch(lines[-1]) if len(lines) >= 3 else None
    if not footer:
        raise FreeSourceError("missing listing creation footer or body")
    wall = datetime.strptime(footer[1], "%m%d%Y%H:%M")
    created = wall.date()
    # Treat the publisher clock as New York time; at a DST ambiguity refuse the
    # earlier bound. This check never substitutes the footer for a receipt.
    zone = ZoneInfo("America/New_York")
    not_before = max(wall.replace(tzinfo=zone, fold=i).astimezone(timezone.utc) for i in (0, 1))
    if created > cache_date or not_before > at:
        raise FreeSourceError("listing creation is after capture or observation")
    reader = csv.reader(lines[:-1], delimiter="|", quoting=csv.QUOTE_NONE)
    if tuple(next(reader)) != _HEADER:
        raise FreeSourceError("unknown listing directory schema")
    digest = hashlib.sha256(body).hexdigest()
    seen, result = set(), []
    for n, row in enumerate(reader, 2):
        if len(row) != len(_HEADER) or any(row[i] not in {"Y", "N"} for i in (0, 5, 7, 11)):
            raise FreeSourceError("malformed listing directory row")
        ticker, exchange = row[1], row[3]
        if not ticker or ticker != ticker.strip() or not ticker.isprintable() or not exchange:
            raise FreeSourceError("missing or invalid listing identity")
        if ticker in seen:
            raise FreeSourceError("duplicate listing symbol in a directory")
        seen.add(ticker)
        if row[0] != "Y" or row[7] == "Y":
            continue
        result.append({"ticker": ticker, "valid_from": created, "valid_through": created,
                       "available_at": at, "source": "nasdaq_traded", "exchange": exchange,
                       "source_sha256": digest, "source_row": n, "is_etf": row[5] == "Y",
                       "end_reported": False})
    return result


def tiingo_rows(body: bytes, *, expected_sha256: str, available_at: datetime) -> list[dict]:
    """Keep vendor coverage intervals separate, even when exchange and ticker recur.

    An open end has no dated later endpoint: record only the reported start, never
    extend it to today. ``end_reported`` denotes a coverage end, not a delisting.
    """
    at = _receipt_time(available_at)
    if hashlib.sha256(body).hexdigest() != expected_sha256:
        raise FreeSourceError("listing archive digest differs")
    result = []
    for row in parse_tiingo_archive(body):
        end = row["end_date"] or row["start_date"]
        if end > at.date():
            raise FreeSourceError("listing coverage extends beyond observation time")
        result.append({"ticker": row["ticker"], "valid_from": row["start_date"],
                       "valid_through": end, "available_at": at, "source": "tiingo_usd_stock",
                       "exchange": row["exchange"], "source_sha256": expected_sha256,
                       "source_row": row["source_row"], "is_etf": None,
                       "end_reported": row["end_date"] is not None})
    return result
