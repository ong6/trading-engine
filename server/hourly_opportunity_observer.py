"""Bounded hourly/four-hour P9 quote and headline observations; never trades."""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Callable

import duckdb

from engine import bitemporal_facts
from engine.lib import db
from engine.lib.provenance import canonical_sha256
from engine.lib.resources import advisory_file_lock
from engine.lib.settings import DEFAULT_DB, REPO_ROOT

from . import (
    agent_evaluation,
    agent_model_client,
    daily_opportunity_news,
    intraday_source,
    model_providers,
    official_quote_source,
)
from .daily_opportunity_runner import _model_input, _validate_output
from .file_utils import read_bytes

REGISTRATION = REPO_ROOT / "server" / "agent-cadence-registration.json"
MAX_QUOTES = 5
LOCK_PATH = REPO_ROOT / ".hourly-opportunity.lock"
# Capture takes roughly two minutes, longer under load. Both P9 cadences use this lease.
STORE_WAIT_S = 300.0
STORE_DEADLINE_S = 580.0  # inside the ten-minute unit, with twenty seconds to unwind


class _DatabaseLease:
    """Writer owned by _observe, released while news/model generation is in flight."""

    def __init__(self, database: Path, *, deadline: float | None = None):
        self.database = database
        self.deadline = monotonic() + STORE_DEADLINE_S if deadline is None else deadline
        self.connection = db.connect(database, wait_s=STORE_WAIT_S, deadline=self.deadline)

    def __getattr__(self, name):
        if self.connection is None:
            raise RuntimeError("observer database lease is not acquired")
        return getattr(self.connection, name)

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def reacquire(self) -> None:
        if self.connection is not None:
            raise RuntimeError("observer database lease is already acquired")
        self.connection = db.connect(self.database, wait_s=STORE_WAIT_S, deadline=self.deadline)


def _tradingview_symbol(ticker: str, exchange: str | None) -> str:
    from engine.tradingview_history_archive import EXCHANGE_PREFIX
    return f"{EXCHANGE_PREFIX.get(exchange, 'NASDAQ')}:{ticker}"


def _variants() -> dict[str, dict]:
    payload = json.loads(read_bytes(REGISTRATION, label="agent cadence registration"))
    return {
        item["id"]: item for item in payload["variants"]
        if item.get("active", True)
    }


def _capture_quotes(
    tickers: list[tuple[str, str]], *, database: Path, observed_at: datetime,
    fetch=intraday_source._fetch,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    connection: duckdb.DuckDBPyConnection | None = None,
) -> tuple[list[dict], list[dict]]:
    """Retain exact responses before admitting bounded quotes to a prompt."""
    quotes, failures = [], []
    write_con = connection or db.connect(
        database, wait_s=STORE_WAIT_S, deadline=monotonic() + STORE_DEADLINE_S,
    )
    try:
        for ticker, provider_ticker in tickers[:MAX_QUOTES]:
            try:
                request = intraday_source.request_identity(provider_ticker)
                endpoint = intraday_source.endpoint_url(provider_ticker)
                response = fetch(provider_ticker, observed_at)
                try:
                    bars = intraday_source.parse(ticker, provider_ticker, response)
                except intraday_source.IntradaySourceError as exc:
                    bitemporal_facts.init_schema(write_con)
                    receipt = bitemporal_facts.record_receipt(
                        write_con, source="yfinance", dataset="intraday_quote",
                        endpoint=endpoint, request=request, requested_at=response.requested_at,
                        received_at=response.received_at, http_status=response.status_code,
                        content_type=response.content_type or "application/octet-stream",
                        body=response.body, license_class="provider-terms-research",
                    )
                    failures.append({"ticker": ticker, "reason": str(exc)[:200],
                                     "receipt_sha256": receipt["receipt_sha256"]})
                    continue
                bitemporal_facts.init_schema(write_con)
                retained = bitemporal_facts.record_intraday_quote_batch(
                    write_con, source="yfinance", endpoint=endpoint,
                    request=request, requested_at=response.requested_at,
                    received_at=response.received_at, content_type=response.content_type,
                    body=response.body, quotes=bars,
                    interval=intraday_source.INTERVAL,
                    source_version=intraday_source.source_version(),
                    license_class="provider-terms-research",
                    ingested_at=clock(),
                )
                bars = sorted(bars, key=lambda item: item["event_at"])
                if len(bars) < 2:
                    failures.append({
                        "ticker": ticker,
                        "reason": "intraday response has fewer than two usable bars",
                        "receipt_sha256": retained["receipt_sha256"],
                    })
                    continue
                last, prior = bars[-1], bars[-2]
                body = {
                    "ticker": ticker, "observed_at": response.received_at.isoformat(),
                    "event_at": last["event_at"].isoformat(), "last": last["close"],
                    "change_5m": last["close"] / prior["close"] - 1,
                    "last_volume": last["volume"],
                    "receipt_sha256": retained["receipt_sha256"],
                }
                quotes.append({**body, "evidence_id": canonical_sha256(body)})
            except (
                intraday_source.IntradaySourceError, bitemporal_facts.FactError,
                db.DBBusyError, duckdb.Error, OSError, ValueError,
            ) as exc:
                failures.append({"ticker": ticker, "reason": str(exc)[:200]})
    finally:
        if connection is None:
            write_con.close()
    return quotes, failures


def _capture_cross_checks(
    tickers: list[str], *, database: Path, observed_at: datetime,
    provider_symbols: dict[str, str] | None = None,
    capture=official_quote_source.capture_tradingview_many,
    connection: duckdb.DuckDBPyConnection | None = None,
) -> tuple[list[dict], list[dict], dict]:
    status = official_quote_source.market_data_sources.source_status(
        official_quote_source.market_data_sources.TRADINGVIEW
    )
    if status["status"] != "admitted":
        return [], [], status
    try:
        requested = [provider_symbols.get(ticker, ticker) if provider_symbols else ticker
                     for ticker in tickers[:MAX_QUOTES]]
        return capture(
            requested,
            database=database,
            observed_at=observed_at,
            connection=connection,
        ), [], status
    except (official_quote_source.OfficialSourceError,
            official_quote_source.tradingview_source.TradingViewSourceError,
            official_quote_source.market_data_sources.MarketDataError,
            bitemporal_facts.FactError, db.DBBusyError, duckdb.Error, OSError) as exc:
        return [], [{"ticker": "*", "reason": str(exc)[:200]}], status


def _unavailable_assessment(candidate: dict, failures: list[dict], market_date: str) -> dict:
    failure = next(
        (item for item in failures if item.get("ticker") == candidate["ticker"]),
        {"reason": "fresh intraday evidence is unavailable"},
    )
    evidence_ids = [candidate["evidence_id"]]
    if failure.get("receipt_sha256"):
        evidence_ids.append(failure["receipt_sha256"])
    return {
        "ticker": candidate["ticker"],
        "decision": "unavailable",
        "action": "none",
        "horizon_sessions": 5,
        "confidence": 0.0,
        "thesis": "Fresh intraday evidence was unavailable for this window.",
        "invalidation": "A later scheduled window may reassess fresh retained evidence.",
        "evidence_ids": evidence_ids,
        "alert": None,
        "market_date": market_date,
        "availability_status": "unavailable",
        "unavailable_reason": failure["reason"],
    }


def _observe_connected(
    variant_id: str, *, connection: _DatabaseLease,
    database: Path = DEFAULT_DB, now: datetime | None = None,
    generate=model_providers.REGISTERED["intraday_opportunity"],
    fetch_news=daily_opportunity_news._fetch,
    fetch_quote=intraday_source._fetch, capture_cross_checks=_capture_cross_checks,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict:
    variant = _variants().get(variant_id)
    if variant is None or variant["execution_authority"] != "none":
        raise ValueError("observation variant is invalid")
    observed = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    target = REPO_ROOT / "logs" / f"{variant_id}.jsonl"
    window_hour = observed.hour if variant["cadence"] == "hourly" else observed.hour // 4 * 4
    window = f"{observed.date().isoformat()}T{window_hour:02d}"
    existing = target.read_text().splitlines() if target.exists() else []
    prior = next((json.loads(line) for line in existing if json.loads(line).get("window") == window), None)
    if prior is not None:
        with db.transaction(connection):
            agent_evaluation.init_schema(connection)
            trace = agent_evaluation.replay_artifact_trace(
                prior, source_identifier=f"{target.name}:{window}"
            )
            agent_evaluation.record_trace(connection, trace)
            agent_evaluation.label_mature(
                connection, labeled_at=clock()
            )
        return {"status": "completed", "variant_id": variant_id,
                "quote_count": len(prior["quotes"]),
                "required_quote_count": prior.get("required_quote_count", len(prior["quotes"])),
                "unavailable_count": prior.get("unavailable_count", 0),
                "unavailable_ratio": prior.get("unavailable_ratio", 0.0),
                "headline_count": len(prior["headlines"]),
                "assessment_count": len(prior["assessments"]),
                "execution_authority": "none", "replayed": True,
                "artifact_sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
    market_date = db.latest_operational_market_date(connection)
    if market_date is None:
        raise ValueError("no breadth-qualified market date")
    from engine.daily_opportunities import detect

    bundle = detect(connection, market_date, limit=variant["candidate_limit"])
    tickers = [item["ticker"] for item in bundle["candidates"]]
    provider_tickers = dict(connection.execute(
        "SELECT ticker,COALESCE(NULLIF(yf_ticker,''),ticker) FROM universe "
        f"WHERE ticker IN ({','.join(['?'] * len(tickers))})", tickers,
    ).fetchall()) if tickers else {}
    exchanges = dict(connection.execute(
        "SELECT ticker,exchange FROM universe "
        f"WHERE ticker IN ({','.join(['?'] * len(tickers))})", tickers,
    ).fetchall()) if tickers else {}
    quotes, quote_failures = _capture_quotes(
        [(ticker, provider_tickers.get(ticker, ticker)) for ticker in tickers],
        database=database, observed_at=observed, fetch=fetch_quote, clock=clock,
        connection=connection,
    )
    tradingview_symbols = {ticker: _tradingview_symbol(ticker, exchanges.get(ticker))
                           for ticker in tickers}
    cross_checks, cross_check_failures, cross_check_status = capture_cross_checks(
        tickers, database=database, observed_at=observed, provider_symbols=tradingview_symbols,
        connection=connection,
    )
    if not quotes:
        return {"status": "skipped", "variant_id": variant_id,
                "reason": "fresh intraday evidence is unavailable for every candidate",
                "quote_count": len(quotes), "required_quote_count": len(tickers),
                "quote_failures": quote_failures, "realtime_cross_check_count": len(cross_checks),
                "realtime_cross_check_failures": cross_check_failures,
                "realtime_cross_check_source": cross_check_status,
                "execution_authority": "none", "replayed": False}
    fresh_tickers = {item["ticker"] for item in quotes}
    scoring_bundle = {
        **bundle,
        "candidates": [
            {**candidate}
            for candidate in bundle["candidates"]
            if candidate["ticker"] in fresh_tickers
        ],
    }
    # Detection and append-only quote/cross-check receipts are retained before release.
    # The observer file lock still protects this window's artifact throughout generation.
    connection.close()
    news = daily_opportunity_news.capture(["SPY", *tickers], now=observed, fetch=fetch_news)
    for candidate in scoring_bundle["candidates"]:
        quote = next((item for item in quotes if item["ticker"] == candidate["ticker"]), None)
        candidate["intraday_observation"] = quote
        cross_check = next((item for item in cross_checks
                            if item["ticker"] == candidate["ticker"]), None)
        candidate["realtime_cross_check"] = cross_check
    model_input, allowed = _model_input(scoring_bundle, news, [])
    for ticker, values in allowed.items():
        quote = next((item for item in quotes if item["ticker"] == ticker), None)
        if quote is not None:
            values.add(quote["evidence_id"])
        cross_check = next((item for item in cross_checks if item["ticker"] == ticker), None)
        if cross_check is not None:
            values.add(cross_check["evidence_id"])
    model_input["task"] = variant["prompt_role"]
    model_input["variant_id"] = variant_id
    model_input["execution_authority"] = "none"
    model_input["realtime_cross_check_source"] = cross_check_status
    model_input["allowed_evidence_ids"] = sorted(set().union(*allowed.values()) if allowed else set())
    information_cutoff_at = clock()
    generation_started = time.monotonic()
    response = generate(model_input)
    latency_ms = (time.monotonic() - generation_started) * 1000
    scored = _validate_output(response.output, scoring_bundle, allowed, set())
    scored_by_ticker = {item["ticker"]: item for item in scored}
    assessments = [
        scored_by_ticker.get(candidate["ticker"])
        or _unavailable_assessment(candidate, quote_failures, bundle["market_date"])
        for candidate in bundle["candidates"]
    ]
    unavailable_count = len(tickers) - len(quotes)
    artifact = {
        "schema_version": 1, "variant_id": variant_id, "cadence": variant["cadence"],
        "prompt_role": variant["prompt_role"], "observed_at": observed.isoformat(),
        "market_date": market_date.isoformat(), "quotes": quotes,
        "quote_failures": quote_failures,
        "required_quote_count": len(tickers),
        "unavailable_count": unavailable_count,
        "unavailable_ratio": unavailable_count / len(tickers),
        "realtime_cross_checks": cross_checks,
        "realtime_cross_check_failures": cross_check_failures,
        "realtime_cross_check_source": cross_check_status,
        "news_status": news["status"], "headlines": news["observations"],
        "news_receipts": [
            {key: value for key, value in receipt.items() if key != "response_body"}
            | {"response_body_hex": receipt["response_body"].hex()}
            for receipt in news["receipts"]
        ],
        "assessments": assessments, "model": response.model,
        "model_version": response.model_version, "response_id": response.response_id,
        "usage": response.usage,
        "completed_at": clock().isoformat(),
        "information_cutoff_at": information_cutoff_at.isoformat(),
        "latency_ms": latency_ms,
        "model_input": model_input,
        "model_response": {
            "output": response.output, "response_id": response.response_id,
            "model": response.model, "model_version": response.model_version,
            "request_sha256": response.request_sha256,
            "instructions_sha256": agent_model_client.identity(role="opportunity")[
                "instructions_sha256"
            ],
            "toolset_sha256": agent_model_client.identity(role="opportunity")[
                "toolset_sha256"
            ],
            "model_catalog_entry_sha256": response.model_catalog_entry_sha256,
            "proxy_source_sha256": response.proxy_source_sha256,
            "traecli_runtime": response.traecli_runtime,
            "upstream_model_family": response.upstream_model_family,
            "upstream_request_id": response.upstream_request_id,
            "usage": response.usage,
        },
        "execution_authority": "none",
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    artifact["window"] = window
    artifact["observation_sha256"] = canonical_sha256(artifact)
    with target.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(artifact, sort_keys=True, separators=(",", ":")) + "\n")
    connection.reacquire()
    with db.transaction(connection):
        agent_evaluation.init_schema(connection)
        # record_trace checks the current window's identity and allocates IDs live;
        # label_mature rereads sessions, prices, decisions and existing label keys.
        # No mutable persistence inputs survive the disconnected phase. The prompt
        # stays bound to its retained evidence and original cutoff, even if prices advance.
        agent_evaluation.record_trace(
            connection,
            agent_evaluation.artifact_trace(
                artifact, source_identifier=f"{target.name}:{window}",
                latency_ms=latency_ms,
            ),
        )
        agent_evaluation.label_mature(
            connection, labeled_at=clock()
        )
    return {"status": "completed", "variant_id": variant_id,
            "quote_count": len(quotes), "required_quote_count": len(tickers),
            "unavailable_count": unavailable_count,
            "unavailable_ratio": unavailable_count / len(tickers),
            "headline_count": len(news["observations"]),
            "assessment_count": len(assessments),
            "execution_authority": "none", "replayed": False,
            "artifact_sha256": hashlib.sha256(target.read_bytes()).hexdigest()}


def _observe(
    variant_id: str, *, database: Path = DEFAULT_DB, now: datetime | None = None,
    generate=model_providers.REGISTERED["intraday_opportunity"],
    fetch_news=daily_opportunity_news._fetch,
    fetch_quote=intraday_source._fetch, capture_cross_checks=_capture_cross_checks,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    store_deadline: float | None = None,
) -> dict:
    connection = _DatabaseLease(database, deadline=store_deadline)
    try:
        return _observe_connected(
            variant_id,
            connection=connection,
            database=database,
            now=now,
            generate=generate,
            fetch_news=fetch_news,
            fetch_quote=fetch_quote,
            capture_cross_checks=capture_cross_checks,
            clock=clock,
        )
    finally:
        connection.close()


def observe(
    variant_id: str, *, database: Path = DEFAULT_DB, now: datetime | None = None,
    generate=model_providers.REGISTERED["intraday_opportunity"],
    fetch_news=daily_opportunity_news._fetch,
    fetch_quote=intraday_source._fetch, capture_cross_checks=_capture_cross_checks,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict:
    deadline = monotonic() + STORE_DEADLINE_S
    with advisory_file_lock(LOCK_PATH, deadline=deadline):
        return _observe(variant_id, database=database, now=now, generate=generate,
                        fetch_news=fetch_news, fetch_quote=fetch_quote,
                        capture_cross_checks=capture_cross_checks, clock=clock,
                        store_deadline=deadline)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "variant_id",
        choices=("hourly_market_watch_v5", "four_hour_opportunity_review_v5"),
    )
    args = parser.parse_args()
    print(json.dumps(observe(args.variant_id), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
