#!/usr/bin/env python
"""Nightly EOD price cross-validator — a VERIFIER, not a failover.

The store has ONE price source (yfinance); stooq has been blocked since
2026-07-16. The obvious reaction is "add a failover", but the collector is
incremental and resumable, so a one-day yfinance outage costs almost nothing.
The expensive failure is yfinance being silently WRONG — a bad split
adjustment, a stale bar, a restated close — with nobody noticing. The repo
already carries a whole corporate-actions reconciler because of exactly that
class of problem. So this stage samples names each night, compares them against
an INDEPENDENT source, and reports disagreements honestly.

Source: Nasdaq's own quote-history API
    https://api.nasdaq.com/api/quote/{TICKER}/historical?assetclass={CLASS}&fromdate=&todate=
Verified live from this box (docs/data-sources-audit-2026-08-20.md + its
addendum, and re-verified on the day this file was written). Key-free, browser
UA required, genuinely independent of yfinance/Yahoo.

`assetclass` is REQUIRED and is NOT guessable from the symbol — `SPY` with
`assetclass=stocks` returns {"rCode":400,"errorMessage":"Symbol not exists."}.
The `universe` table carries the `etf` boolean, so the information exists; a
caller that ignores it silently loses ~45% of the universe including SPY, the
regime signal for the whole league. A name whose asset class we cannot look up
is `not_checked`, never guessed at.

WHAT IS COMPARED, AND WHAT IS DELIBERATELY NOT
    Two exemptions, both measured rather than assumed, and both for the same
    reason: a verifier that fires on an expected difference cries wolf nightly
    and is ignored within a week, which is the same as not having one.

    1. VOLUME IS NEVER A DISAGREEMENT. Measured 2026-08-20 over 875 bars: on
       SETTLED sessions the two sources agree to the share; on the newest
       session they differ by ~1-5% (SPY 1.2%, VITL 5.2%). Our stored same-day
       volume is captured before the tape settles.
    2. THE NEWEST SESSION'S OPEN/HIGH/LOW IS NEVER A DISAGREEMENT — but its
       CLOSE IS CHECKED. First real run, 177 names: 46 names disagreed, and
       every one of those 50 disagreements was on `as_of`, on open/high/low
       only. Re-probing the worst 18 over their settled sessions: worst gap
       3.1bp, and CLOSE never disagreed on any session anywhere. Same-day
       O/H/L are provisional in the store and get restated. The close is the
       number the league marks its books against tonight, so it is verified on
       every name, every session, with no exemption.

    Everything else — O/H/L/C on every settled session, close on all of them —
    is compared at the pre-registered tolerance below.

HARD RULES
  * This module NEVER writes a price row. It opens the store read-only and
    writes only its evidence receipt, its per-name detail report under
    data/reports/producer-detail/ and one key in data/_meta.json (merged, never
    clobbered): `price_verify` for the nightly sample, `price_verify_full` for
    the weekly full-universe pass, so neither overwrites the other. If the two sources
    disagree the honest output is a flagged disagreement, not a silent
    correction — we do not know which one is right.
  * It NEVER invents a number. A name the source does not return, cannot be
    parsed, or that shares no session with the store is `not_checked` with a
    reason. It is never counted as agreeing. (BUILDLOG 2026-08-20: in this
    codebase the dangerous outcome is not a crash, it is quietly reporting a
    number for a non-measurement.)
  * It is NON-CRITICAL and ALWAYS EXITS 0 — same posture as
    the retired news_analyst.sh (archive/agentic-2026-08/). A network failure,
    a source schema change or a locked store logs a breadcrumb and leaves the
    nightly untouched.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import math
import os
import random
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb
import requests

from engine.lib import db
from engine.lib import resources as rsc
from engine.lib.data_quality import open_fault_only, price_bar_reasons
from engine.lib.log import get_logger
from engine.lib.settings import DEFAULT_DB, REPO_ROOT  # noqa: F401
from engine.lib.settings import META_PATH as DEFAULT_META
from engine.lib.util import GlobalRateLimiter as _GlobalRateLimiter
from engine.lib.util import median

log = get_logger("verify")
META_KEY = "price_verify"            # nightly sample (run_daily.sh)
FULL_META_KEY = "price_verify_full"  # weekly full universe (run_weekly_verify.sh)
# Per-name results, relative to `_meta.json`'s directory. Each is rewritten in place
# per run so a data commit does not carry ~1.5 MB of per-ticker rows in `_meta.json`.
DETAIL_REPORTS = {META_KEY: "reports/producer-detail/price-verify.json",
                  FULL_META_KEY: "reports/producer-detail/price-verify-full.json"}

API_URL = "https://api.nasdaq.com/api/quote/{sym}/historical"
SOURCE_LABEL = "api.nasdaq.com/api/quote/{ticker}/historical"
MASSIVE_SOURCE_LABEL = "store/pit/free-sources.duckdb (massive_grouped_daily)"
MASSIVE_FALLBACK_SOURCE_LABEL = (
    "store/pit/free-sources.duckdb (massive_grouped_daily) "
    "+ api.nasdaq.com fallback/triangulation"
)
# A plain requests/curl default UA is refused by this endpoint; a browser UA is
# not a disguise here, it is the documented cost of entry (verified 2026-08-20).
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "accept": "application/json"}

PER_NAME_SLEEP = 0.4     # matches engine/earnings.py — do not hammer a free endpoint
RETRY_SLEEP = 3.0        # one short backoff, then the name is recorded as a gap
HTTP_TIMEOUT = 20.0
VERIFY_WORKERS = 4       # overlap network waits; one limiter still spaces every request



# --------------------------------------------------------------------------- #
# Pre-registered tolerance (decided BEFORE the first run, per house discipline)
# --------------------------------------------------------------------------- #
# A bar disagrees when BOTH of these are exceeded on any of open/high/low/close:
TOLERANCE_BP = 10.0        # 10 basis points = 0.10% relative
TOLERANCE_ABS_USD = 0.01   # ...and at least one cent absolute
#
# Why 10bp:
#   * Nasdaq publishes at most 4 decimal places (observed: 776.775, 775.4301,
#     11.1212); the store holds float64 straight off yfinance. Worst-case pure
#     ROUNDING error is 0.00005 absolute, which on the $3 price floor of the
#     liquid universe is 1.7bp. 10bp clears that with ~6x headroom, so a 4th
#     decimal difference can never register as a disagreement.
#   * Every defect class this is built to catch is one to three ORDERS OF
#     MAGNITUDE larger: a missed 2:1 split is 5000bp, a 10:1 is 9000bp, a stale
#     (previous-session) bar on a liquid name is typically 50-200bp, a restated
#     close is usually >>10bp. There is no real defect that hides under 10bp and
#     no rounding artefact that pokes above it — the gap between the two is why
#     a single flat threshold works.
#   * The 1-cent absolute floor stops a low-priced name generating a flag from
#     the last cent of a tick (1c on a $3 stock is 33bp on its own).
# A second, louder band is reported separately for triage:
MATERIAL_BP = 200.0        # >2% — not a rounding story under any explanation


class SourceError(RuntimeError):
    """Transport, HTTP, or API-level failure from the second source."""


class SymbolNotFound(SourceError):
    """The source does not carry this symbol at all (rCode 400 / code 1001).

    Distinct from a fetch failure and NOT retried: it is the normal answer for a
    delisted or acquired name the store still holds a position in (measured
    2026-08-20: EA and TALK, both held, both gone from the source). Reported as
    its own `not_checked` reason so "the source is down" and "this name no longer
    trades" never get averaged into one number.
    """


class SourceNoData(SourceError):
    """The requested Nasdaq route returned an explicit empty history."""


@dataclass(frozen=True, slots=True)
class NasdaqResponse:
    """Exact HTTP response material for independent-evidence retention."""

    body: bytes
    content_type: str
    status_code: int
    received_at: datetime


# --------------------------------------------------------------------------- #
# The fetch — structured so a FAILOVER collector could reuse it unchanged.
# It returns parsed bars and never touches the store. (Not building the failover
# now: the value here is the cross-check, not the redundancy.)
# --------------------------------------------------------------------------- #
def _num(raw, field: str) -> float | None:
    """Parse a Nasdaq numeric string ('$770.36', '40,306,020', 'N/A', '')."""
    if raw is None:
        return None
    s = str(raw).strip().replace("$", "").replace(",", "")
    if s in ("", "N/A", "--", "n/a"):
        return None
    try:
        value = float(s)
        if not math.isfinite(value):
            raise ValueError("nonfinite numeric value")
        return value
    except ValueError as exc:
        raise ValueError(f"{field}={raw!r}: {exc}") from exc


def fetch_nasdaq_response(
    ticker: str,
    *,
    assetclass: str,
    start: date,
    end: date,
    session: requests.Session | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> NasdaqResponse:
    """Return one exact Nasdaq response without interpreting or retaining it."""
    if assetclass not in ("etf", "stocks"):
        raise SourceError(f"bad assetclass {assetclass!r} for {ticker}")
    url = API_URL.format(sym=urllib.parse.quote(ticker, safe=""))
    params = {
        "assetclass": assetclass,
        "fromdate": start.isoformat(),
        "todate": end.isoformat(),
    }
    getter = session.get if session is not None else requests.get
    try:
        response = getter(url, params=params, headers=HEADERS, timeout=timeout)
        received_at = datetime.now(timezone.utc)
        body = bytes(response.content)
        status_code = int(response.status_code)
        content_type = response.headers.get("content-type", "")
    except (AttributeError, TypeError, ValueError, requests.RequestException) as exc:
        raise SourceError(f"transport: {exc}") from exc
    return NasdaqResponse(
        body=body,
        content_type=content_type,
        status_code=status_code,
        received_at=received_at,
    )


def parse_nasdaq_history(
    ticker: str,
    response: NasdaqResponse,
) -> dict:
    """Parse one exact Nasdaq response into normalized daily OHLCV bars.

    Returns {"symbol": str, "bars": {date: {open/high/low/close/volume}},
             "parse_errors": [str], "rows": int}.
    Raises SourceError on transport/HTTP/API-code failure or an unrecognisable
    envelope — the caller records that as `not_checked`, never as agreement.

    Parsing is defensive but LOUD: a row that will not parse is collected into
    `parse_errors` and reported upward, never silently dropped.

    The exact bytes remain available to callers that need durable provenance.
    """
    if not isinstance(response, NasdaqResponse):
        raise SourceError("invalid Nasdaq response")
    if response.status_code != 200:
        raise SourceError(f"HTTP {response.status_code}")
    if not response.content_type.lower().startswith("application/json"):
        raise SourceError("non-JSON content type")
    try:
        payload = json.loads(response.body)
    except (UnicodeDecodeError, ValueError) as exc:
        raise SourceError(
            f"non-JSON body ({len(response.body)} bytes): {exc}"
        ) from exc

    if not isinstance(payload, dict):
        raise SourceError("invalid Nasdaq envelope: expected object")
    status = payload.get("status")
    if not isinstance(status, dict):
        raise SourceError("invalid Nasdaq status: expected object")
    rcode = status.get("rCode")
    if rcode != 200:
        msg = status.get("bCodeMessage") or payload.get("message")
        if "not exists" in str(msg).lower():
            raise SymbolNotFound(f"rCode {rcode}: {msg}")
        raise SourceError(f"rCode {rcode}: {msg}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise SourceError("invalid Nasdaq data: expected object")
    symbol = data.get("symbol")
    if symbol is None and data.get("totalRecords") == 0 and data.get("tradesTable") is None:
        raise SourceNoData("source symbol identity differs: None")
    def normalize(value):
        return str(value).replace("/", ".").replace("-", ".").upper()
    if not symbol or normalize(symbol) != normalize(ticker):
        raise SourceError(f"source symbol identity differs: {symbol!r}")
    table = data.get("tradesTable")
    if not isinstance(table, dict):
        raise SourceError("invalid Nasdaq tradesTable: expected object")
    rows = table.get("rows")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise SourceError("invalid data.tradesTable.rows: expected array of objects")

    bars: dict[date, dict] = {}
    parse_errors: list[str] = []
    for row in rows:
        try:
            d = datetime.strptime(str(row["date"]).strip(), "%m/%d/%Y").date()
        except (KeyError, ValueError) as exc:
            parse_errors.append(f"{ticker}: date {row.get('date')!r}: {exc}")
            continue
        if d in bars:
            raise SourceError(f"duplicate source session for {ticker}: {d}")
        bar: dict = {}
        bad = False
        for field in ("open", "high", "low", "close", "volume"):
            try:
                bar[field] = _num(row.get(field), field)
            except ValueError as exc:
                parse_errors.append(f"{ticker} {d}: {exc}")
                bad = True
        if not bad:
            bars[d] = bar
    return {"symbol": symbol, "bars": bars,
            "parse_errors": parse_errors, "rows": len(rows)}


def fetch_nasdaq_history(ticker: str, *, assetclass: str,
                         start: date, end: date,
                         session: requests.Session | None = None,
                         timeout: float = HTTP_TIMEOUT) -> dict:
    """Daily OHLCV for one name from api.nasdaq.com.

    `assetclass` is required and never inferred from the symbol. Parsed data and
    the exact response bytes are returned together; a source refusal carries
    the same evidence on the exception so failed parsing cannot erase its cause.
    """
    # Class shares: the store's canonical 'BRK.B' is accepted and normalised by
    # the API to 'BRK/B' (verified). The yfinance form 'BRK-B' is NOT.
    response = fetch_nasdaq_response(
        ticker,
        assetclass=assetclass,
        start=start,
        end=end,
        session=session,
        timeout=timeout,
    )
    evidence = {
        "ticker": ticker, "assetclass": assetclass,
        "start": start.isoformat(), "end": end.isoformat(),
        "url": API_URL.format(sym=urllib.parse.quote(ticker, safe="")),
        "status_code": response.status_code, "content_type": response.content_type,
        "received_at": response.received_at.isoformat(),
        "body_sha256": hashlib.sha256(response.body).hexdigest(),
        "body_base64": base64.b64encode(response.body).decode("ascii"),
    }
    try:
        parsed = parse_nasdaq_history(ticker, response)
    except SourceError as exc:
        exc.evidence = evidence
        raise
    return {**parsed, "evidence": evidence}


# --------------------------------------------------------------------------- #
# Name selection
# --------------------------------------------------------------------------- #
CORE_ETFS = ["SPY", "QQQ", "IWM", "BIL"]


def _held_tickers(con) -> list[str]:
    """Names an active league book actually holds.

    A wrong price on an active holding affects current paper equity, so these
    names are checked every night rather than sampled. Retired books remain in
    the ledger for auditability but must not consume current verification slots.
    """
    try:
        rows = con.execute(
            """
            SELECT DISTINCT p.ticker
            FROM sim_positions p
            JOIN portfolios f ON f.id = p.portfolio_id
            WHERE f.active AND p.qty > 0
            ORDER BY 1
            """
        ).fetchall()
    except duckdb.Error:
        return []
    return [r[0] for r in rows]


def select_names(con, as_of: date, sample_n: int, max_names: int) -> list[tuple[str, str]]:
    """(ticker, why) in check order: core ETFs, active holdings, then a
    date-seeded deterministic sample of the liquid universe. Seeding by date
    means the same night re-runs identically (a re-run is a re-measurement, not
    a new lottery) while coverage still rotates across the universe over time.

    `sample_n` names are drawn and then deduped against the mandatory ones, so a
    name that is both held and sampled is checked once and the run is a few
    names short of core + held + sample_n. Counted honestly either way:
    `names_selected` in the output is the deduped list actually contacted."""
    picks: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(ticker: str, why: str) -> None:
        if ticker and ticker not in seen:
            seen.add(ticker)
            picks.append((ticker, why))

    for t in CORE_ETFS:
        add(t, "core")
    for t in _held_tickers(con):
        add(t, "held")

    pool = [r[0] for r in con.execute(
        """
        SELECT u.ticker
        FROM universe u
        WHERE u.active AND u.liquid
          AND EXISTS (SELECT 1 FROM prices p
                      WHERE p.ticker = u.ticker AND p.date = ?)
        ORDER BY u.ticker
        """, [as_of]).fetchall()]
    rng = random.Random(f"price-verify::{as_of.isoformat()}")
    for t in rng.sample(pool, k=min(sample_n, len(pool))):
        add(t, "sample")

    return picks[:max_names]


# --------------------------------------------------------------------------- #
# Comparison
# --------------------------------------------------------------------------- #
FIELDS = ("open", "high", "low", "close")
# The newest stored session is PROVISIONAL. Measured over the first real runs
# (177 names, 875 bars): every single OHLC disagreement sat on `as_of` and on
# open/high/low only — 46 of 175 names, worst 180bp — while every SETTLED
# session agreed to within 3.1bp across the worst 18 of them, and CLOSE never
# disagreed anywhere. yfinance's same-day open/high/low (and volume) are taken
# before the tape settles and are restated afterwards; Nasdaq publishes the
# consolidated figures. So the same discipline the audit demanded for volume
# applies to same-day O/H/L: measure it, report it, never alarm on it. The
# newest session's CLOSE is still checked on every name, because that is the
# number the league marks its books against tonight — when the source has it.
# At the nightly's ~22:35 UTC the source's newest row is still the previous
# session (every nightly receipt 10-05..10-14; the Saturday 02:00 pass has it),
# so the run reports `newest_session` as `not_checked: source_lag` rather than
# leaving a null; that close is compared one night later as a settled session.
PROVISIONAL_FIELDS = ("open", "high", "low")


def _diff_bp(store_v: float, src_v: float) -> float:
    denom = max(abs(store_v), abs(src_v))
    if denom == 0:
        return 0.0
    return abs(store_v - src_v) / denom * 10_000.0


def _comparison_reasons(
    bar: dict, *, provisional: bool, allow_fractional_volume: bool = False,
) -> list[str]:
    """Scalar faults; the store admits a provisional bar whose only fault is its open.

    That open is measured, never compared (PROVISIONAL_FIELDS), and the next night's
    settled re-fetch replaces the bar. Consolidated SIP sources (Massive) carry
    fractional-share volume as DOUBLE; allow finite non-negative floats on the
    source side without weakening store-side BIGINT validation.
    """
    vol = bar.get("volume")
    if allow_fractional_volume:
        reasons = price_bar_reasons(bar, check_volume=False)
        if vol is not None:
            try:
                v = float(vol)
                if not math.isfinite(v):
                    reasons.append("volume_unrepresentable")
                elif v < 0:
                    reasons.append("volume_negative")
            except (TypeError, ValueError, OverflowError):
                reasons.append("volume_unrepresentable")
    else:
        reasons = price_bar_reasons(bar, check_volume=vol is not None)
    return [] if provisional and open_fault_only(bar, reasons) else reasons


def _within_tolerance(
    store_v: float, src_v: float, tolerance_bp: float, tolerance_abs: float,
) -> bool:
    return (
        _diff_bp(store_v, src_v) <= tolerance_bp
        or abs(store_v - src_v) < tolerance_abs
    )


def _resolve_free_sources_db(
    con,
    *,
    free_sources_db: str | Path | None = None,
    params: dict | None = None,
) -> Path | None:
    """Locate the sibling free-sources.duckdb without touching unrelated checkouts."""
    raw = free_sources_db
    if raw is None and params and params.get("free_sources_db") is not None:
        raw = params["free_sources_db"]
    if raw is not None:
        return Path(raw).expanduser() if raw != "" else None
    env = os.environ.get("TRADING_ENGINE_FREE_SOURCES_DB")
    if env:
        candidate = Path(env).expanduser()
        return candidate if candidate.is_absolute() else REPO_ROOT / candidate
    try:
        for _seq, _name, filename in con.execute("PRAGMA database_list").fetchall():
            if filename:
                return Path(filename).resolve().parent / "pit" / "free-sources.duckdb"
    except duckdb.Error:
        pass
    return None


def _load_massive_bars(
    free_db: Path | None,
    tickers: list[str],
    start: date,
    as_of: date,
    deadline: float,
) -> tuple[dict[str, dict[date, dict]], dict | None]:
    """Bulk-load split-adjusted grouped-daily bars from local free-sources.duckdb.

    Read-only and fail-soft: returns ({}, None) when the database is absent,
    empty for the window, locked, or missing the expected table so the caller
    falls back cleanly to api.nasdaq.com.
    """
    if free_db is None or not tickers or not free_db.is_file():
        return {}, None
    lock_deadline = min(deadline, time.monotonic() + 10.0)
    try:
        fcon = db.connect(free_db, read_only=True, wait_s=10.0, deadline=lock_deadline)
    except Exception as exc:
        log.warning(f"[verify] could not open {free_db.name} read-only ({exc}); "
                    "falling back to Nasdaq")
        return {}, None
    try:
        has_bars = fcon.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_name = 'free_daily_bars'"
        ).fetchone()[0]
        if not has_bars:
            return {}, None
        has_macro = fcon.execute(
            "SELECT COUNT(*) FROM duckdb_functions() "
            "WHERE function_name = 'free_daily_bars_adjusted_asof'"
        ).fetchone()[0]
        if has_macro:
            rows = fcon.execute(
                """SELECT ticker, date, o, h, l, c, volume, source_sha256
                   FROM free_daily_bars_adjusted_asof(?)
                   WHERE date BETWEEN ? AND ?
                     AND ticker IN (SELECT UNNEST(?::VARCHAR[]))""",
                [as_of, start, as_of, tickers],
            ).fetchall()
        else:
            rows = fcon.execute(
                """SELECT ticker, date, o, h, l, c, volume, source_sha256
                   FROM free_daily_bars
                   WHERE date BETWEEN ? AND ?
                     AND ticker IN (SELECT UNNEST(?::VARCHAR[]))
                   QUALIFY ROW_NUMBER() OVER (
                       PARTITION BY date, ticker
                       ORDER BY fetched_at DESC, source_sha256 DESC
                   ) = 1""",
                [start, as_of, tickers],
            ).fetchall()
    except duckdb.Error as exc:
        log.warning(f"[verify] query on {free_db.name} failed ({exc}); "
                    "falling back to Nasdaq")
        return {}, None
    finally:
        fcon.close()

    bars: dict[str, dict[date, dict]] = {}
    session_shas: dict[str, set[str]] = {}
    for tk, d, o, h, low, c, v, sha in rows:
        day = d.date() if isinstance(d, datetime) else d
        bars.setdefault(tk, {})[day] = {
            "open": o, "high": h, "low": low, "close": c, "volume": v,
        }
        if sha:
            session_shas.setdefault(day.isoformat(), set()).add(str(sha))
    if not bars:
        return {}, None
    evidence = {
        "source": MASSIVE_SOURCE_LABEL,
        "as_of": as_of.isoformat(),
        "start": start.isoformat(),
        "adjusted": bool(has_macro),
        "tickers_loaded": len(bars),
        "session_sha256s": {d: sorted(shas) for d, shas in sorted(session_shas.items())},
    }
    return bars, evidence


def _recompute_worst(
    ticker: str,
    store_bars: dict[date, dict],
    primary_bars: dict[date, dict],
    override_bars: dict[tuple[date, str], float],
    as_of: date,
) -> dict | None:
    """Recompute the single worst compared field after triangulation overrides."""
    worst: dict | None = None
    for d in sorted(set(store_bars) & set(primary_bars)):
        sb, pb = store_bars[d], primary_bars[d]
        provisional = d >= as_of
        for field in FIELDS:
            if provisional and field in PROVISIONAL_FIELDS:
                continue
            sv = sb.get(field)
            rv = override_bars.get((d, field), pb.get(field))
            if sv is None or rv is None:
                continue
            bp = _diff_bp(float(sv), float(rv))
            item = {
                "ticker": ticker, "date": d.isoformat(), "field": field,
                "store": round(float(sv), 6), "source": round(float(rv), 6),
                "diff_bp": round(bp, 2),
            }
            if worst is None or bp > worst["diff_bp"]:
                worst = item
    return worst


def _triangulate_verdict(
    ticker: str,
    store_bars: dict[date, dict],
    massive_bars: dict[date, dict],
    verdict: dict,
    nasdaq_bars: dict[date, dict] | None,
    *,
    tol_bp: float,
    tol_abs: float,
    as_of: date,
    failure_reason: str | None = None,
    failure_detail: str = "",
) -> dict:
    """Resolve Yahoo-vs-Massive disagreements using Nasdaq as a 3rd-source tie-breaker.

    A field passes only when at least 2 independent sources agree with the store
    (Store+Nasdaq agree => Massive outlier). When Massive+Nasdaq agree against
    the store, all 3 disagree, or Nasdaq is unavailable, the disagreement stands.
    """
    verdict = dict(verdict)
    if nasdaq_bars is None:
        verdict["source"] = "massive"
        verdict["triangulation"] = {
            "outcome": "tiebreak_unavailable",
            "agreeing_sources": [],
            "reason": failure_reason or "fetch_failed",
            "detail": failure_detail[:120],
        }
        return verdict

    invalid_nasdaq = [
        {"date": day.isoformat(), "side": "nasdaq", "field": reason}
        for day, bar in nasdaq_bars.items()
        if day in store_bars
        for reason in _comparison_reasons(bar, provisional=False, allow_fractional_volume=True)
    ]
    if invalid_nasdaq:
        verdict["source"] = "massive"
        verdict["triangulation"] = {
            "outcome": "tiebreak_unavailable",
            "agreeing_sources": [],
            "reason": "invalid_comparison_price",
            "detail": f"nasdaq returned {len(invalid_nasdaq)} invalid comparison field(s)",
        }
        return verdict

    remaining: list[dict] = []
    resolved: list[dict] = []
    overrides: dict[tuple[date, str], float] = {}
    outcomes: list[str] = []

    for item in verdict["disagreements"]:
        day = date.fromisoformat(item["date"])
        field = item["field"]
        sv = float(store_bars[day][field])
        mv = float(massive_bars[day][field])
        nv_raw = nasdaq_bars.get(day, {}).get(field)
        if nv_raw is None:
            remaining.append(item)
            outcomes.append("tiebreak_unavailable")
            continue
        nv = float(nv_raw)
        if _within_tolerance(sv, nv, tol_bp, tol_abs):
            overrides[(day, field)] = nv
            resolved.append({
                "date": item["date"], "field": field,
                "store": item["store"], "massive": item["source"],
                "nasdaq": round(nv, 6),
                "store_vs_nasdaq_bp": round(_diff_bp(sv, nv), 2),
            })
            outcomes.append("massive_outlier")
        elif _within_tolerance(mv, nv, tol_bp, tol_abs):
            remaining.append(item)
            outcomes.append("store_outlier")
        else:
            remaining.append(item)
            outcomes.append("three_way_disagreement")

    checked_dates = sorted(d.isoformat() for d in set(store_bars) & set(nasdaq_bars))
    if not remaining:
        verdict["status"] = "agrees"
        verdict["disagreements"] = []
        verdict["source"] = "nasdaq_tiebreak"
        verdict["worst"] = _recompute_worst(ticker, store_bars, massive_bars, overrides, as_of)
        verdict["triangulation"] = {
            "outcome": "massive_outlier",
            "agreeing_sources": ["store", "nasdaq"],
            "resolved_count": len(resolved),
            "resolved": resolved,
            "nasdaq_checked_dates": checked_dates,
        }
        return verdict

    verdict["status"] = "disagrees"
    verdict["disagreements"] = remaining
    verdict["source"] = "massive"
    if overrides:
        verdict["worst"] = _recompute_worst(ticker, store_bars, massive_bars, overrides, as_of)
    if "store_outlier" in outcomes:
        outcome, agreeing = "store_outlier", ["massive", "nasdaq"]
    elif "three_way_disagreement" in outcomes:
        outcome, agreeing = "three_way_disagreement", []
    else:
        outcome, agreeing = "tiebreak_unavailable", []
    verdict["triangulation"] = {
        "outcome": outcome,
        "agreeing_sources": agreeing,
        "remaining_count": len(remaining),
        "resolved_count": len(resolved),
        "nasdaq_checked_dates": checked_dates,
    }
    return verdict


def compare_bars(ticker: str, store_bars: dict, src_bars: dict,
                 tolerance_bp: float, tolerance_abs: float,
                 as_of: date) -> dict:
    """Compare the overlapping sessions of one name. Returns a per-name verdict.

    Only dates present in BOTH series are compared. On a settled session all of
    O/H/L/C count; on `as_of` only the close counts and O/H/L are measured into
    `prov` (see PROVISIONAL_FIELDS). A date the source has and the store does
    not is counted (`store_missing`) and reported, but it is not a price
    disagreement — the collector is incremental and legitimately lags. When that
    date is `as_of` itself, the price the books are marked at was never compared:
    a name with no disagreement is then `not_checked`, not `agrees`.
    """
    common = sorted(set(store_bars) & set(src_bars))
    # A source session the store lacks is only meaningful INSIDE the window the
    # store actually covers (or after it — a stale name). The source window is
    # deliberately wider than `sessions` so holidays never shorten the compare;
    # counting those extra older dates as "missing" would be reporting a number
    # for something we never asked the store for.
    floor = min(store_bars) if store_bars else None
    missing = sorted(d.isoformat() for d in set(src_bars) - set(store_bars)
                     if floor is not None and d >= floor)
    out = {
        "ticker": ticker,
        "sessions_compared": len(common),
        "bars_compared": 0,
        "fields_compared": 0,
        "disagreements": [],
        "worst": None,
        "store_missing": missing,
        "volume_diffs_pct": [],
        "prov": [],          # (field, bp) on the provisional session — never alarmed on
        "newest_in_store": as_of in store_bars,
        "newest_compared": as_of in common,
        "source_latest_session": max(src_bars).isoformat() if src_bars else None,
    }
    invalid = [
        {"date": day.isoformat(), "side": side, "field": reason,
         "value": repr(bar)}
        for side, bars in (("store", store_bars), ("source", src_bars))
        for day, bar in bars.items()
        for reason in _comparison_reasons(
            bar, provisional=side == "store" and day >= as_of,
            allow_fractional_volume=side == "source",
        )
    ]
    if invalid:
        out.update(status="not_checked", reason="invalid_comparison_price", invalid_fields=invalid)
        return out
    if not common:
        out["status"] = "not_checked"
        out["reason"] = "no_overlapping_sessions"
        return out

    for d in common:
        sb, nb = store_bars[d], src_bars[d]
        out["bars_compared"] += 1
        provisional = d >= as_of
        for field in FIELDS:
            sv, nv = sb.get(field), nb.get(field)
            if sv is None or nv is None:
                continue
            bp = _diff_bp(float(sv), float(nv))
            item = {"ticker": ticker, "date": d.isoformat(), "field": field,
                    "store": round(float(sv), 6), "source": round(float(nv), 6),
                    "diff_bp": round(bp, 2)}
            if provisional and field in PROVISIONAL_FIELDS:
                out["prov"].append((field, bp))
                continue
            out["fields_compared"] += 1
            if out["worst"] is None or bp > out["worst"]["diff_bp"]:
                out["worst"] = item
            if bp > tolerance_bp and abs(float(sv) - float(nv)) >= tolerance_abs:
                out["disagreements"].append(item)
        # Volume is measured, NEVER alarmed on. Tagged by date so the run can
        # separate the newest (still-settling) session from settled history.
        svol, nvol = sb.get("volume"), nb.get("volume")
        if svol and nvol:
            out["volume_diffs_pct"].append(
                (d, abs(float(svol) - float(nvol)) / max(float(svol), float(nvol)) * 100.0))

    if out["fields_compared"] == 0:
        out["status"] = "not_checked"
        out["reason"] = "no_comparable_fields"
    elif out["disagreements"]:
        out["status"] = "disagrees"
    elif as_of in src_bars and as_of not in store_bars:
        out["status"] = "not_checked"
        out["reason"] = "newest_session_missing"
    else:
        out["status"] = "agrees"
    return out


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #
def run(
    params: dict | None,
    con,
    meta_path: str | Path = DEFAULT_META,
    *,
    release_connection: Callable[[], None] | None = None,
    free_sources_db: str | Path | None = None,
) -> dict:
    """Sample, cross-check, and return the accounting dict written under the
    `price_verify` key of data/_meta.json. `con` must be a READ-ONLY handle.

    When supplied, ``release_connection`` is called after all store data has
    been materialized and before the first network request. The scheduled CLI
    uses this hook so its multi-hour wide pass cannot block a DuckDB writer.
    """
    p = dict(params or {})
    sample_n = int(p.get("sample", 40))
    sessions = int(p.get("sessions", 5))
    tol_bp = float(p.get("tolerance_bp", TOLERANCE_BP))
    tol_abs = float(p.get("tolerance_abs", TOLERANCE_ABS_USD))
    max_names = int(p.get("max_names", 250))
    max_secs = float(p.get("max_secs", 900))
    self_test_bp = float(p.get("self_test_bp", 0.0))
    t0 = time.monotonic()
    deadline = t0 + max_secs

    as_of = con.execute("SELECT MAX(date) FROM prices").fetchone()[0]
    if as_of is None:
        raise RuntimeError("prices table is empty — nothing to verify")
    if isinstance(as_of, datetime):
        as_of = as_of.date()

    explicit = p.get("tickers")
    if explicit:
        if isinstance(explicit, str):
            explicit = [t.strip().upper() for t in explicit.split(",") if t.strip()]
        names = [(t, "explicit") for t in explicit][:max_names]
    else:
        names = select_names(con, as_of, sample_n, max_names)

    # The universe chooses the first route; an empty stocks route also tries ETFs.
    etf_flag = {r[0]: r[1] for r in con.execute(
        "SELECT ticker, etf FROM universe").fetchall()}

    # A window wide enough that `sessions` trading days always fit (holidays,
    # long weekends). Extra sessions are simply not compared.
    start = as_of - timedelta(days=sessions * 2 + 12)
    tickers = [t for t, _ in names]
    store: dict[str, dict] = {t: {} for t in tickers}
    if tickers:
        ph = ",".join("?" * len(tickers))
        for tk, d, o, h, low, c, v in con.execute(
                f"""SELECT ticker, date, open, high, low, close, volume
                    FROM prices WHERE ticker IN ({ph}) AND date BETWEEN ? AND ?""",
                tickers + [start, as_of]).fetchall():
            store[tk][d.date() if isinstance(d, datetime) else d] = {
                "open": o, "high": h, "low": low, "close": c, "volume": v}
    # Keep only the last `sessions` stored sessions per name.
    for bars in store.values():
        for d in sorted(bars)[:-sessions] if len(bars) > sessions else []:
            bars.pop(d)

    resolved_free_db = _resolve_free_sources_db(
        con, free_sources_db=free_sources_db, params=p,
    )

    if release_connection is not None:
        release_connection()

    massive_bars, massive_evidence = _load_massive_bars(
        resolved_free_db, tickers, start, as_of, deadline,
    )
    massive_used = bool(massive_bars)

    limiter = _GlobalRateLimiter(PER_NAME_SLEEP)
    thread_state = threading.local()
    http_sessions: list[requests.Session] = []
    http_sessions_lock = threading.Lock()
    source_evidence: dict[str, list[dict]] = {}
    if massive_evidence is not None:
        source_evidence["_massive"] = [massive_evidence]

    def worker_session() -> requests.Session:
        sess = getattr(thread_state, "session", None)
        if sess is None:
            sess = requests.Session()
            thread_state.session = sess
            with http_sessions_lock:
                http_sessions.append(sess)
        return sess

    def record_evidence(ticker: str, evidence: dict) -> None:
        with http_sessions_lock:
            source_evidence.setdefault(ticker, []).append(evidence)

    def not_checked(ticker: str, why: str, reason: str, detail: str = "") -> dict:
        return {"ticker": ticker, "why": why, "status": "not_checked",
                "reason": reason, "detail": detail}

    def fetch_nasdaq_for_ticker(
        ticker: str,
    ) -> tuple[dict[date, dict] | None, list[str], str | None, str]:
        """Fetch and validate Nasdaq historical bars for one ticker."""
        if time.monotonic() > deadline:
            return None, [], "time_budget", f"{max_secs:.0f}s budget spent"
        is_etf = etf_flag.get(ticker)
        if is_etf is None:
            # Not in the universe table -> asset class unknown. Never guess: a
            # guessed assetclass returns "Symbol not exists" and would look like
            # a source outage rather than our own gap.
            return None, [], "unknown_assetclass", "no universe row"

        fetched = None
        last_err = ""
        gone = False
        primary = None
        final_assetclass = "etf" if is_etf else "stocks"
        for assetclass in (["etf"] if is_etf else ["stocks", "etf"]):
            final_assetclass = assetclass
            no_data = False
            fetched, last_err, gone = None, "", False
            for attempt in (1, 2):
                if not limiter.wait(deadline):
                    return None, [], "time_budget", f"{max_secs:.0f}s budget spent"
                try:
                    fetched = fetch_nasdaq_history(
                        ticker, assetclass=assetclass, start=start, end=as_of,
                        session=worker_session())
                    if "evidence" in fetched:
                        record_evidence(ticker, fetched["evidence"])
                    no_data = not fetched["bars"] and fetched["rows"] == 0
                    break
                except (SymbolNotFound, SourceNoData) as exc:
                    if hasattr(exc, "evidence"):
                        record_evidence(ticker, exc.evidence)
                    last_err, gone, no_data = str(exc), isinstance(exc, SymbolNotFound), True
                    break
                except SourceError as exc:
                    if hasattr(exc, "evidence"):
                        record_evidence(ticker, exc.evidence)
                    last_err = str(exc)
                    if attempt == 1:
                        time.sleep(RETRY_SLEEP)
            if assetclass == "stocks" and no_data:
                primary = (fetched, last_err, gone)
                continue
            if primary is not None and no_data:
                # Both routes are empty: keep the original named gap and evidence.
                fetched, last_err, gone = primary
                break
            break
        if fetched is None:
            return None, [], ("symbol_not_found" if gone else "fetch_failed"), last_err[:200]
        item_parse_errors = fetched["parse_errors"]
        # The API normalises class shares ('BRK.B' -> 'BRK/B'); anything else is
        # a symbol we did not ask for and must not be compared as if we had.
        got = str(fetched["symbol"]).replace("/", ".").replace("-", ".").upper()
        if got != ticker.replace("-", ".").upper():
            return None, item_parse_errors, "symbol_mismatch", f"source returned {fetched['symbol']}"
        if not fetched["bars"]:
            detail = (f"{fetched['rows']} rows, none parseable" if fetched["rows"]
                      else "0 rows returned")
            return None, item_parse_errors, "no_source_rows", detail
        # An ETF answer with no volume on ANY row is not a traded price history,
        # even under the right symbol. Weekly 10-18: exactly six of 1,230 ETF
        # answers had no volume anywhere, all six disagreed, and every other ETF
        # answer carried volumes. VFLO and GFLW were index levels (84,130.335 vs a
        # $52.90 close); VTEL/VTEC/VTEI/VTES an untraded three-decimal series 10-49bp
        # off the consolidated prints. A price-ratio guard is deliberately NOT used:
        # it would hide a missed large reverse split, which this stage exists to catch.
        if final_assetclass == "etf" and all(
            bar.get("volume") is None for bar in fetched["bars"].values()
        ):
            return (
                None, item_parse_errors, "source_identity",
                f"etf answer has no volume on any of {len(fetched['bars'])} rows: "
                "an index level or indicative value, not trades",
            )
        return fetched["bars"], item_parse_errors, None, ""

    def verify_one(item: tuple[int, tuple[str, str]]) -> tuple[int, dict, list[str], list[tuple], list[tuple]]:
        i, (ticker, why) = item
        if time.monotonic() > deadline:
            return (i, not_checked(ticker, why, "time_budget",
                                   f"{max_secs:.0f}s budget spent"), [], [], [])

        store_bars = store.get(ticker) or {}
        if store_bars and self_test_bp and i == 1:
            # --- self-test only: corrupt ONE stored close so the detector has
            # something to find. Never runs in the nightly (--self-test refuses to
            # write _meta.json), and it is stamped in the output when it does.
            d0 = max(store_bars)
            store_bars = dict(store_bars)
            b = dict(store_bars[d0])
            b["close"] = float(b["close"]) * (1.0 + self_test_bp / 10_000.0)
            store_bars[d0] = b

        ticker_massive = massive_bars.get(ticker)
        if ticker_massive:
            if not store_bars:
                return (i, not_checked(ticker, why, "no_store_rows",
                                       f"no stored bars since {start}"), [], [], [])
            verdict = compare_bars(ticker, store_bars, ticker_massive, tol_bp, tol_abs, as_of)
            if verdict["status"] == "agrees":
                verdict["why"] = why
                verdict["source"] = "massive"
                item_vol_diffs = verdict.pop("volume_diffs_pct", [])
                item_prov_diffs = verdict.pop("prov", [])
                return i, verdict, [], item_vol_diffs, item_prov_diffs
            if verdict["status"] == "disagrees":
                nasdaq_bars, item_parse_errors, fail_reason, fail_detail = (
                    fetch_nasdaq_for_ticker(ticker)
                )
                verdict = _triangulate_verdict(
                    ticker, store_bars, ticker_massive, verdict, nasdaq_bars,
                    tol_bp=tol_bp, tol_abs=tol_abs, as_of=as_of,
                    failure_reason=fail_reason, failure_detail=fail_detail,
                )
                verdict["why"] = why
                item_vol_diffs = verdict.pop("volume_diffs_pct", [])
                item_prov_diffs = verdict.pop("prov", [])
                return i, verdict, item_parse_errors, item_vol_diffs, item_prov_diffs
            if verdict.get("reason") == "invalid_comparison_price" and any(
                inv.get("side") == "store" for inv in verdict.get("invalid_fields", [])
            ):
                verdict["why"] = why
                verdict["source"] = "massive"
                verdict.pop("volume_diffs_pct", None)
                verdict.pop("prov", None)
                return i, verdict, [], [], []
            # Massive had no overlapping sessions or an invalid source bar -> fall back to Nasdaq.

        nasdaq_bars, item_parse_errors, fail_reason, fail_detail = (
            fetch_nasdaq_for_ticker(ticker)
        )
        if nasdaq_bars is None:
            return (i, not_checked(ticker, why, fail_reason or "fetch_failed", fail_detail),
                    item_parse_errors, [], [])
        if not store_bars:
            return (i, not_checked(ticker, why, "no_store_rows",
                                   f"no stored bars since {start}"),
                    item_parse_errors, [], [])

        verdict = compare_bars(ticker, store_bars, nasdaq_bars, tol_bp, tol_abs, as_of)
        verdict["why"] = why
        if massive_used:
            verdict["source"] = "nasdaq_fallback"
        item_vol_diffs = verdict.pop("volume_diffs_pct", [])
        item_prov_diffs = verdict.pop("prov", [])
        return i, verdict, item_parse_errors, item_vol_diffs, item_prov_diffs

    completed: list[tuple[dict, list[str], list[tuple], list[tuple]] | None] = [
        None for _ in names
    ]
    try:
        with ThreadPoolExecutor(max_workers=VERIFY_WORKERS) as executor:
            futures = {
                executor.submit(verify_one, item): item[0]
                for item in enumerate(names, 1)
            }
            for future in as_completed(futures):
                i, verdict, item_errors, item_vol, item_prov = future.result()
                completed[i - 1] = (verdict, item_errors, item_vol, item_prov)
                ticker, why = names[i - 1]
                log.info(
                    f"[verify] {i}/{len(names)} {ticker:<6} {why:<7} {verdict['status']}"
                    + (f"  worst {verdict['worst']['diff_bp']:.2f}bp"
                       if verdict.get("worst") else "")
                )
    finally:
        for sess in http_sessions:
            sess.close()

    results: list[dict] = []
    reasons: dict[str, int] = {}
    parse_errors: list[str] = []
    vol_diffs: list[tuple] = []
    prov_diffs: list[tuple] = []
    for item in completed:
        if item is None:  # pragma: no cover - executor only omits on an exception
            continue
        verdict, item_errors, item_vol, item_prov = item
        results.append(verdict)
        parse_errors.extend(item_errors)
        vol_diffs.extend(item_vol)
        prov_diffs.extend(item_prov)
        if verdict["status"] == "not_checked":
            reasons[verdict["reason"]] = reasons.get(verdict["reason"], 0) + 1

    agreeing = [r for r in results if r["status"] == "agrees"]
    disagreeing = [r for r in results if r["status"] == "disagrees"]
    unchecked = [r for r in results if r["status"] == "not_checked"]
    all_disagreements = [d for r in disagreeing for d in r["disagreements"]]
    all_disagreements.sort(key=lambda d: -d["diff_bp"])
    by_field: dict[str, int] = {}
    by_date: dict[str, int] = {}
    for d in all_disagreements:
        by_field[d["field"]] = by_field.get(d["field"], 0) + 1
        by_date[d["date"]] = by_date.get(d["date"], 0) + 1
    checked = agreeing + disagreeing
    newest = _newest_session(as_of, checked)
    worsts = [r["worst"] for r in checked if r.get("worst")]
    worst_overall = max(worsts, key=lambda w: w["diff_bp"]) if worsts else None
    store_missing = {r["ticker"]: r["store_missing"] for r in checked if r.get("store_missing")}
    source_breakdown: dict[str, int] = {}
    triangulation_counts: dict[str, int] = {}
    for r in checked:
        src = r.get("source") or "nasdaq"
        source_breakdown[src] = source_breakdown.get(src, 0) + 1
        tri = r.get("triangulation")
        if isinstance(tri, dict) and tri.get("outcome"):
            out = str(tri["outcome"])
            triangulation_counts[out] = triangulation_counts.get(out, 0) + 1

    accounting = {
        "last_run": datetime.now(timezone.utc).isoformat(),
        "as_of": as_of.isoformat(),
        "source": MASSIVE_FALLBACK_SOURCE_LABEL if massive_used else SOURCE_LABEL,
        "source_breakdown": source_breakdown,
        "triangulation": triangulation_counts,
        "role": "verify-only; this source never writes a price row",
        "sessions_requested": sessions,
        "tolerance_bp": tol_bp,
        "tolerance_abs_usd": tol_abs,
        "material_bp": MATERIAL_BP,
        "fields": list(FIELDS),
        "names_selected": len(names),
        "names_checked": len(checked),
        "names_agreeing": len(agreeing),
        "names_disagreeing": len(disagreeing),
        "names_not_checked": len(unchecked),
        "not_checked_reasons": reasons,
        # Named, not just counted: "2 not_checked" is not an answer anyone can
        # act on, and a HELD name that silently stops being checkable is exactly
        # the thing this stage exists to make visible.
        "not_checked_names": [{"ticker": r["ticker"], "why": r.get("why"),
                               "reason": r["reason"], "detail": r.get("detail", "")[:120]}
                              for r in unchecked],
        "bars_compared": sum(r.get("bars_compared", 0) for r in checked),
        "field_comparisons": sum(r.get("fields_compared", 0) for r in checked),
        # The single worst gap ANYWHERE, disagreement or not — so a clean night
        # still publishes the measured noise floor instead of a bare zero.
        "worst": worst_overall,
        "worst_is_disagreement": bool(worst_overall
                                      and worst_overall["diff_bp"] > tol_bp
                                      and abs(worst_overall["store"] - worst_overall["source"])
                                      >= tol_abs),
        "disagreements": all_disagreements,
        "name_results": results,
        "source_evidence": source_evidence,
        "store_evidence": {
            ticker: {day.isoformat(): {
                field: (repr(value) if isinstance(value, float) and not math.isfinite(value) else value)
                for field, value in bar.items()
            } for day, bar in bars.items()} for ticker, bars in store.items()
        },
        "price_basis": {
            "store": "Yahoo auto_adjust=False; provider split adjustments",
            "reference": (
                "Massive consolidated SIP grouped-daily (free_daily_bars_adjusted_asof) "
                "with Nasdaq displayed historical OHLC fallback/triangulation"
                if massive_used else "Nasdaq displayed historical OHLC"
            ),
            "equivalence": "unverified: corporate actions may use different adjustment bases",
            "currency": "USD expected; raw provider identity retained, never converted",
        },
        "n_disagreements": len(all_disagreements),
        "disagreements_by_field": by_field,
        "disagreements_by_date": by_date,
        "n_material": sum(1 for d in all_disagreements if d["diff_bp"] > MATERIAL_BP),
        "parse_errors": parse_errors,
        "n_parse_errors": len(parse_errors),
        # Volume: EXPECTED to differ, NEVER counted as a disagreement. Measured
        # here only so a change in the pattern is visible. The pattern, measured
        # over the first real runs: SETTLED sessions match to the share, and only
        # the newest session differs (~1-5%) because our stored same-day volume
        # is captured before the tape settles and the vendor restates it later.
        # (The 2026-08-20 audit saw only the newest session and read the gap as
        # consolidated-vs-composite tape; over five sessions it is plainly a
        # settlement lag, not a tape difference.) Either way it is not a price
        # error, and a verifier that alarmed on it would cry wolf nightly.
        "volume_note": "volume differs by design on the newest session (same-day "
                       "volume settles after the close); measured, never alarmed on",
        "volume_median_abs_diff_pct_latest_session": (
            round(median([v for d, v in vol_diffs if d == as_of]), 2)
            if any(d == as_of for d, _ in vol_diffs) else None),
        "volume_median_abs_diff_pct_prior_sessions": (
            round(median([v for d, v in vol_diffs if d != as_of]), 2)
            if any(d != as_of for d, _ in vol_diffs) else None),
        "volume_bars_compared": len(vol_diffs),
        # Same story as volume, and measured the same way: the newest session's
        # open/high/low are provisional in the store and are NOT counted as
        # disagreements. Reported so the exemption stays visible and auditable —
        # if this median ever collapses to ~0, the exemption can be dropped.
        "newest_session": newest,
        "provisional_note": (
            f"on {as_of.isoformat()} (newest stored session) open/high/low are "
            "measured but never flagged; the close IS checked on every name"
            if newest["status"] == "checked" else
            f"on {as_of.isoformat()} (newest stored session) the source had a bar "
            f"for {newest['names_compared']} of {newest['names_with_store_bar']} "
            f"names ({newest['reason']}): the rest were not compared tonight and are "
            "compared on a later run as settled sessions"),
        "provisional_ohl_median_bp": (round(median([bp for _, bp in prov_diffs]), 2)
                                      if prov_diffs else None),
        "provisional_ohl_max_bp": (round(max(bp for _, bp in prov_diffs), 2)
                                   if prov_diffs else None),
        "provisional_ohl_over_tolerance": sum(1 for _, bp in prov_diffs if bp > tol_bp),
        "provisional_comparisons": len(prov_diffs),
        "store_missing_sessions": store_missing,
        "n_names_store_missing_sessions": len(store_missing),
        "secs": round(time.monotonic() - t0, 1),
    }
    if self_test_bp:
        accounting["self_test_bp"] = self_test_bp
        accounting["self_test"] = ("SYNTHETIC: one stored close was corrupted in "
                                   "memory to exercise the detector — not a real run")
    return accounting


def _newest_session(as_of: date, checked: list[dict]) -> dict:
    """Whether the newest stored session was compared at all, and why not.

    `source_lag`: every checked name the store has a bar for on `as_of` came back
    without that session (the source has not published it yet). Anything else
    uncompared is `source_missing_session`. Never inferred as agreement.
    """
    in_store = [r for r in checked if r.get("newest_in_store")]
    compared = [r for r in in_store if r.get("newest_compared")]
    uncompared = [r for r in in_store if not r.get("newest_compared")]
    latest = [r["source_latest_session"] for r in checked if r.get("source_latest_session")]
    lagging = all(
        r.get("source_latest_session") and r["source_latest_session"] < as_of.isoformat()
        for r in uncompared
    )
    if not in_store:
        status, reason = "not_checked", "no_store_bar"
    elif not uncompared:
        status, reason = "checked", None
    else:
        status = "partial" if compared else "not_checked"
        reason = "source_lag" if lagging else "source_missing_session"
    return {
        "session": as_of.isoformat(), "status": status, "reason": reason,
        "names_with_store_bar": len(in_store), "names_compared": len(compared),
        "source_latest_session": max(latest) if latest else None,
    }


EVIDENCE_KEYS = frozenset({"source_evidence", "store_evidence"})
# Receipts are complete evidence (~0.7 MB a nightly, ~15 MB a weekly pass) and
# are gitignored, so they are a local audit window, not an archive. The receipts
# `_meta.json` currently cites are kept regardless of age.
RECEIPT_RETENTION_DAYS = 35


def _without_evidence(accounting: dict) -> dict:
    return {key: value for key, value in accounting.items() if key not in EVIDENCE_KEYS}


def _cited_receipts(meta_path: str | Path) -> set[str]:
    meta = json.loads(Path(meta_path).read_text())
    return {meta[key]["evidence_receipt"]["sha256"] for key in (META_KEY, FULL_META_KEY)
            if isinstance(meta.get(key), dict) and "evidence_receipt" in meta[key]}


def prune_evidence(directory: Path, keep: set[str], *,
                   max_age_days: float = RECEIPT_RETENTION_DAYS,
                   now: float | None = None) -> list[str]:
    """Delete hash-named receipts older than the window that nothing cites."""
    cutoff = (time.time() if now is None else now) - max_age_days * 86_400
    removed = []
    for path in directory.glob("*.json"):
        digest = path.stem
        if len(digest) != 64 or digest.strip("0123456789abcdef") or digest in keep:
            continue
        try:
            if path.stat().st_mtime >= cutoff:
                continue
            path.unlink()
        except FileNotFoundError:
            continue
        removed.append(digest)
    return sorted(removed)


def retain_evidence(accounting: dict, directory: Path) -> dict:
    """Publish a complete immutable receipt before replacing the current summary."""
    body = json.dumps(accounting, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    digest = hashlib.sha256(body).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{digest}.json"
    fd, temporary = tempfile.mkstemp(prefix=".receipt-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.read_bytes() != body:
                raise RuntimeError("verification evidence hash collision or changed receipt") from None
    finally:
        os.unlink(temporary)
    summary = _without_evidence(accounting)
    summary["evidence_receipt"] = {
        "sha256": digest, "path": f"price-verify/{digest}.json", "bytes": len(body),
    }
    return summary


def publish_detail(summary: dict, data_dir: Path, meta_key: str) -> dict:
    """Write the per-name results to the key's detail report; return the summary
    that `_meta.json` carries, with a pointer to that report in their place."""
    summary = dict(summary)
    results = summary.pop("name_results", [])
    relative = DETAIL_REPORTS[meta_key]
    report = {"meta_key": meta_key, "last_run": summary.get("last_run"),
              "as_of": summary.get("as_of"),
              "evidence_receipt": (summary.get("evidence_receipt") or {}).get("sha256"),
              "name_results": results}
    body = json.dumps(report, separators=(",", ":"), allow_nan=False) + "\n"
    rsc.write_text_atomic(data_dir / relative, body)
    summary["name_results_report"] = {
        "path": relative, "names": len(results), "bytes": len(body.encode()),
        "sha256": hashlib.sha256(body.encode()).hexdigest(),
    }
    return summary


def summary_line(meta_key: str, summary: dict) -> str:
    """One stdout line for a run whose result went to `_meta.json` and its receipt.

    The nightly and weekly drivers tee stdout into their logs; the full summary is
    ~4k lines a night (~86k a weekly pass) and already lives in `_meta.json`, with
    the complete accounting in the receipt this line names.
    """
    newest = summary.get("newest_session") or {}
    receipt = summary.get("evidence_receipt") or {}
    return (f"[verify] {meta_key} as_of {summary.get('as_of')}: "
            f"selected {summary.get('names_selected')} checked {summary.get('names_checked')} "
            f"agree {summary.get('names_agreeing')} disagree {summary.get('names_disagreeing')} "
            f"not_checked {summary.get('names_not_checked')} "
            f"disagreements {summary.get('n_disagreements')} "
            f"material {summary.get('n_material')} parse_errors {summary.get('n_parse_errors')} "
            f"newest_session {newest.get('status')} secs {summary.get('secs')} "
            f"receipt {receipt.get('path')} ({receipt.get('bytes')} bytes)")


def _connect_ro(path: str | Path, tries: int = 6, retry_s: float = 5.0):
    """Read-only handle, retrying while another process holds the writer lock.
    DuckDB is single-writer on disk, so a transient failure here is normal, not
    exceptional — and it is a `not_checked` night, never a failed nightly."""
    # Thin wrapper over the one connection factory (engine.lib.db.connect).
    try:
        return db.connect(path, read_only=True, wait_s=max(1, tries) * retry_s)
    except Exception as exc:
        raise RuntimeError(f"could not open {path} read-only after {tries} attempts: {exc}") from exc


def run_connection_narrowed(
    params: dict | None,
    db_path: str | Path = DEFAULT_DB,
    meta_path: str | Path = DEFAULT_META,
    *,
    release_lock_fd: int | None = None,
) -> dict:
    """Materialize the store slice, then release DuckDB before HTTP requests."""
    con = _connect_ro(db_path)
    released = False

    def release() -> None:
        nonlocal released
        con.close()
        released = True
        if release_lock_fd is not None:
            fcntl.flock(release_lock_fd, fcntl.LOCK_UN)
            os.close(release_lock_fd)

    try:
        return run(
            params,
            con,
            meta_path=meta_path,
            release_connection=release,
        )
    finally:
        if not released:
            con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--meta", default=str(DEFAULT_META), help="_meta.json path")
    ap.add_argument("--sample", type=int, default=40,
                    help="random names sampled from the liquid universe (default 40)")
    ap.add_argument("--sessions", type=int, default=5,
                    help="most recent stored sessions to compare (default 5)")
    ap.add_argument("--tolerance-bp", type=float, default=TOLERANCE_BP)
    ap.add_argument("--tolerance-abs", type=float, default=TOLERANCE_ABS_USD)
    ap.add_argument("--max-names", type=int, default=250,
                    help="hard cap on names contacted in one run")
    ap.add_argument("--max-secs", type=float, default=900,
                    help="wall-clock budget; names past it are not_checked")
    ap.add_argument("--tickers", default=None, help="comma list, overrides sampling")
    ap.add_argument("--self-test", type=float, default=0.0, metavar="BP",
                    help="corrupt the first name's latest stored close by BP "
                         "basis points to prove the detector fires; implies "
                         "--no-meta")
    ap.add_argument("--no-meta", action="store_true", help="print only, write nothing")
    ap.add_argument("--meta-key", default=META_KEY, choices=(META_KEY, FULL_META_KEY),
                    help="_meta.json key: the nightly sample or the weekly full pass")
    ap.add_argument("--release-lock-fd", type=int, default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()
    # Redirected to a log, stdout is block-buffered and a multi-minute run looks
    # like a hung one until it finishes (BUILDLOG 2026-08-20: the defect is the
    # silence). run_daily.sh exports PYTHONUNBUFFERED, but a hand-run does not.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    # Everything below is best-effort. This stage is observability, not
    # trading data: it must never fail a nightly. Exit 0 on every path.
    try:
        acc = run_connection_narrowed(
            {"sample": args.sample, "sessions": args.sessions,
             "tolerance_bp": args.tolerance_bp,
             "tolerance_abs": args.tolerance_abs,
             "max_names": args.max_names, "max_secs": args.max_secs,
             "tickers": args.tickers, "self_test_bp": args.self_test},
            db_path=args.db,
            meta_path=args.meta,
            release_lock_fd=args.release_lock_fd,
        )
    except Exception as exc:
        log.error(f"TODO: price verify failed ({type(exc).__name__}: {exc}) — no "
              f"_meta.json update, nightly unaffected")
        return 0

    # stdout is tee'd into two logs. The complete accounting (base64 response
    # bodies included) goes to its receipt, the summary to `_meta.json`, and
    # stdout gets one line naming both. Only a run that writes nothing prints
    # the summary JSON, since stdout is then its only output.
    summary = _without_evidence(acc)
    if args.no_meta or args.self_test:
        print(json.dumps(summary, indent=2))
        log.info("[verify] --no-meta/--self-test: _meta.json NOT written")
        return 0
    receipts = Path(args.meta).parent / "price-verify"
    try:
        summary = retain_evidence(acc, receipts)
        summary = publish_detail(summary, Path(args.meta).parent, args.meta_key)
        rsc.merge_meta(args.meta, {args.meta_key: summary})
        log.info(f"[verify] merged '{args.meta_key}' into {args.meta}")
    except Exception as exc:
        print(json.dumps(summary, indent=2))
        log.error(f"TODO: price verify could not write _meta.json ({exc}) — result above only")
        return 0
    print(summary_line(args.meta_key, summary))
    try:
        removed = prune_evidence(receipts, _cited_receipts(args.meta))
        if removed:
            log.info(f"[verify] pruned {len(removed)} uncited receipts older than "
                     f"{RECEIPT_RETENTION_DAYS} days")
    except Exception as exc:
        log.error(f"TODO: price verify could not prune old receipts ({exc})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
