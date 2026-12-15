"""Run the frozen incremental collector and checkpoint safe P15 fetch attempts."""
from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from yfinance.exceptions import YFPricesMissingError

from engine import collect
from engine.lib import db
from engine.lib.data_quality import observation_reasons
from engine.lib.provenance import canonical_sha256
from engine.lib.settings import DEFAULT_DB
from engine.lib.util import table_exists

from . import p15_price_fetch_attempts

ExactHistory = Callable[[str, date, date], object]
MAX_OPEN_LABEL_FETCHES = 20


def _history(provider_ticker: str, start: date, end: date):
    debug = collect.yf.config.debug
    previous = debug.hide_exceptions
    try:
        debug.hide_exceptions = False
        return collect.yf.Ticker(provider_ticker).history(
            start=start.isoformat(), end=end.isoformat(), interval="1d",
            auto_adjust=False, actions=False, timeout=30,
        )
    finally:
        debug.hide_exceptions = previous


def _fetch_exact(
    obligation: dict, *, requested_at: datetime, history: ExactHistory,
    sleep: Callable[[float], None],
) -> tuple[dict | None, object | None]:
    ticker = obligation["ticker"]
    provider = obligation["provider_ticker"]
    market_date = obligation["market_date"]
    request_sha = p15_price_fetch_attempts.open_label_request_sha256(
        ticker, provider, market_date,
    )
    for attempt in range(2):
        try:
            raw = history(provider, market_date, market_date + timedelta(days=1))
        except YFPricesMissingError as exc:
            if not collect.is_no_data(exc):
                if attempt == 0:
                    sleep(2)
                    continue
                return None, None
            reason = (
                p15_price_fetch_attempts.OPEN_LABEL_MISSING_REASON
                if exc.yahoo_reason is not None
                else p15_price_fetch_attempts.OPEN_LABEL_NO_PRICE_DATA_REASON
            )
            response_sha = p15_price_fetch_attempts.open_label_missing_response_sha256(reason)
            return ({**obligation, "status": "missing", "requested_at": requested_at,
                     "outcome_reason": reason,
                     "request_sha256": request_sha, "response_sha256": response_sha}, None)
        except Exception:  # noqa: BLE001 - one bounded retry, then no evidence
            if attempt == 0:
                sleep(2)
                continue
            return None, None
        frame = collect._frame_from_sub(raw, ticker)
        if frame is not None:
            exact = frame.loc[frame["date"] == market_date]
            if not exact.empty and (len(exact) != 1 or any(
                    observation_reasons(row) for row in exact.to_dict("records"))):
                return None, exact
            if len(exact) == 1:
                response_sha = canonical_sha256([
                    {
                        key: value.isoformat() if isinstance(value, date) else value
                        for key, value in row.items()
                    }
                    for row in exact.to_dict(orient="records")
                ])
                return ({**obligation, "status": "present", "requested_at": requested_at,
                         "outcome_reason": None,
                         "request_sha256": request_sha,
                         "response_sha256": response_sha}, exact)
        if attempt == 0:
            sleep(2)
    return None, None


def _persistent_reject_timestamps(con, tickers: list[str]) -> dict[str, datetime]:
    """Latest reject time for tickers with >= 2 unresolved daily reject batches."""
    if not tickers or not table_exists(con, "price_observation_rejects"):
        return {}
    placeholders = ",".join("?" for _ in tickers)
    rows = con.execute(
        f"""
        SELECT r.ticker, MAX(r.recorded_at)
        FROM price_observation_rejects r
        LEFT JOIN prices p ON p.ticker = r.ticker AND p.date = r.date
        WHERE r.interval = '1d'
          AND r.reason NOT IN (
              'replacement_predecessor',
              'identical_duplicate',
              'provisional_replacement_skipped'
          )
          AND r.ticker IN ({placeholders})
          AND (p.ticker IS NULL OR p.fetched_at IS NULL OR p.fetched_at < r.recorded_at)
        GROUP BY r.ticker
        HAVING COUNT(DISTINCT r.batch_id) >= 2
        """,
        tickers,
    ).fetchall()
    return {
        ticker: (
            recorded_at.astimezone(timezone.utc).replace(tzinfo=None)
            if recorded_at.tzinfo is not None
            else recorded_at
        )
        for ticker, recorded_at in rows
        if recorded_at is not None
    }


def _recover_basis(database, obligation, start, end, *, history, sleep):
    """One context request with the existing single retry; never an absence receipt."""
    for attempt in range(2):
        try:
            raw = history(obligation["provider_ticker"], start, end)
            frame = collect._frame_from_sub(raw, obligation["ticker"])
        except Exception:  # noqa: BLE001 - one retry, no fabricated evidence
            frame = None
        if frame is not None:
            collect._upsert_batch(database, frame)
            return
        if attempt == 0:
            sleep(2)


def run(
    database: Path = DEFAULT_DB, *, now: datetime | None = None,
    history: ExactHistory = _history, sleep: Callable[[float], None] = time.sleep,
) -> dict:
    requested, failed = collect.mode_incremental(database, force=False)
    attempted_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    collect.write_meta(database, "incremental", requested, failed)
    if requested == 0:
        return {
            "status": "not_session", "requested": requested, "failed": failed,
            "attempt_count": 0,
        }
    con = db.connect(database)
    try:
        market_date = db.latest_operational_market_date(con)
        if market_date is None:
            return {
                "status": "withheld", "reason": "operational_market_date_unavailable",
                "requested": requested, "failed": failed, "attempt_count": 0,
            }
        obligations = p15_price_fetch_attempts.open_label_obligations(
            con, through_date=market_date, known_at=attempted_at,
        )
        obligation_tickers = list({o["ticker"] for o in obligations})
        recovery = collect.basis_recovery_starts(con, obligation_tickers)
        persistent_rejects = _persistent_reject_timestamps(con, obligation_tickers)
    finally:
        con.close()
    if persistent_rejects:
        obligations = sorted(
            obligations,
            key=lambda item: (
                1 if item["ticker"] in persistent_rejects else 0,
                persistent_rejects.get(item["ticker"], datetime.min),
            ),
        )
    outstanding = len(obligations)
    receipts = []
    exact_completed = 0
    exact_failed = 0
    fetches_left = MAX_OPEN_LABEL_FETCHES
    recovered = set()
    failed_tickers = set()
    exact_requested = 0
    for obligation in obligations:
        if fetches_left == 0:
            break
        ticker = obligation["ticker"]
        if ticker in failed_tickers:
            continue
        if ticker in recovery and ticker not in recovered:
            fetches_left -= 1
            recovered.add(ticker)
            _recover_basis(database, obligation, recovery[ticker], market_date + timedelta(days=1),
                           history=history, sleep=sleep)
        if fetches_left == 0:
            break
        fetches_left -= 1
        exact_requested += 1
        receipt, frame = _fetch_exact(
            obligation, requested_at=attempted_at, history=history, sleep=sleep,
        )
        if receipt is None:
            if frame is not None:
                collect._upsert_batch(database, frame)
            exact_failed += 1
            failed_tickers.add(ticker)
            continue
        if frame is not None:
            if collect._upsert_batch(database, frame) != len(frame):
                exact_failed += 1
                failed_tickers.add(ticker)
                continue
        else:
            receipts.append(receipt)
        exact_completed += 1
    completed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    con = db.connect(database)
    try:
        with db.transaction(con):
            result = p15_price_fetch_attempts.record(
                con, market_date=market_date, attempted_at=attempted_at,
                requested_count=requested, failed_count=failed,
            )
            for receipt in receipts:
                p15_price_fetch_attempts.record_open_label_receipt(
                    con, completed_at=completed_at, **receipt,
                )
        return {
            **result, "requested": requested, "failed": failed,
            "open_label_requested": outstanding,
            "open_label_completed": exact_completed,
            "open_label_missing": sum(row["status"] == "missing" for row in receipts),
            "open_label_failed": exact_failed,
            "open_label_deferred": outstanding - exact_requested,
            "open_label_outstanding": outstanding,
        }
    finally:
        con.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DEFAULT_DB)
    args = parser.parse_args(argv)
    print(json.dumps(run(args.database), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
