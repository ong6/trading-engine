"""Provider admission and exact-response market-data tests."""
from __future__ import annotations

import json
import subprocess
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import pytest

from engine.lib import db
from server import market_data_sources, official_quote_source
from tests.test_tradingview_source import SYMBOL, _history_transcript, _quote_transcript
from tools import market_data_source as source_cli

NOW = datetime(2026, 9, 24, 10, 0, tzinfo=timezone.utc)
ADMITTED = {
    "TRADING_ENGINE_ALPACA_DATA_TERMS_ACCEPTED":
        market_data_sources.ALPACA_TERMS_ACCEPTANCE,
    "APCA_API_KEY_ID": "test-key", "APCA_API_SECRET_KEY": "test-secret",
}


def _response(payload: dict, *, received_at: datetime = NOW, status: int = 200):
    return market_data_sources.SourceResponse(
        json.dumps(payload, separators=(",", ":")).encode(), "application/json", status,
        received_at - timedelta(seconds=1), received_at,
    )


def _secure_database(path):
    con = db.connect(path)
    db.init_schema(con)
    con.close()
    path.chmod(0o600)


def _snapshot(price: float = 100.0, *, event_at: datetime | None = None):
    return {"snapshots": {"AAPL": {
        "latestTrade": {"p": price, "t": (event_at or NOW).isoformat(), "x": "V"},
        "latestQuote": {"bp": price - 0.01, "ap": price + 0.01,
                        "t": (event_at or NOW).isoformat(),
                        "bx": "V", "ax": "V"},
    }}}


def test_source_registry_admits_tradingview_and_gates_alpaca():
    tradingview = market_data_sources.source_status(market_data_sources.TRADINGVIEW, {})
    missing = market_data_sources.source_status(market_data_sources.ALPACA, {})
    admitted = market_data_sources.source_status(market_data_sources.ALPACA, ADMITTED)

    assert tradingview["status"] == "admitted"
    assert tradingview["execution_authority"] == "none"
    assert tradingview["historical_authority"] == "retrieval_time_research_only"
    assert missing["status"] == "unavailable"
    assert admitted["status"] == "admitted"
    assert admitted["venue_scope"] == "IEX single-exchange"
    assert admitted["consolidated"] is False
    assert market_data_sources.source_status(
        market_data_sources.ALPACA, {**ADMITTED,
        "TRADING_ENGINE_ALPACA_DATA_TERMS_ACCEPTED": "accepted"})["status"] == "unavailable"


def test_observation_receipt_must_match_source_and_dataset(tmp_path):
    database = tmp_path / "market.duckdb"
    _secure_database(database)
    con = db.connect(database)
    db.init_schema(con)
    receipt = market_data_sources.retain_response(
        con, source_id=market_data_sources.ALPACA, dataset="realtime_snapshot",
        endpoint="https://example.test", request={}, response=_response(_snapshot()),
        environ=ADMITTED,
    )
    with pytest.raises(market_data_sources.MarketDataError, match="does not match"):
        market_data_sources.retain_observations(
            con, source_id=market_data_sources.ALPACA,
            receipt_sha256=receipt["receipt_sha256"], receipt_dataset="historical_daily_bars",
            received_at=NOW, observations=[{"ticker": "AAPL", "event_at": NOW,
                                          "payload": {"price": 100.0}}],
            fact_type="market.quote.realtime", source_version="test", environ=ADMITTED,
        )
    con.close()


def test_observation_receipt_time_must_match(tmp_path):
    database = tmp_path / "market.duckdb"
    _secure_database(database)
    con = db.connect(database)
    db.init_schema(con)
    receipt = market_data_sources.retain_response(
        con, source_id=market_data_sources.ALPACA, dataset="realtime_snapshot",
        endpoint="https://example.test", request={}, response=_response(_snapshot()),
        environ=ADMITTED)
    with pytest.raises(market_data_sources.MarketDataError, match="does not match"):
        market_data_sources.retain_observations(
            con, source_id=market_data_sources.ALPACA, receipt_sha256=receipt["receipt_sha256"],
            receipt_dataset="realtime_snapshot", received_at=NOW + timedelta(seconds=1),
            observations=[{"ticker": "AAPL", "event_at": NOW,
                          "payload": {"price": 100.0}}],
            fact_type="market.quote.realtime", source_version="test", environ=ADMITTED)
    con.close()


def test_missing_credentials_skip_network_and_database(tmp_path):
    called = []
    result = official_quote_source.capture_realtime(
        "AAPL", database=tmp_path / "missing.duckdb", environ={},
        fetch=lambda *_args: called.append(True),
    )
    assert result["status"] == "unavailable"
    assert called == []
    assert not (tmp_path / "missing.duckdb").exists()


def test_realtime_capture_retains_exact_bytes_and_revisions(tmp_path):
    database = tmp_path / "market.duckdb"
    _secure_database(database)
    first = _response(_snapshot())
    second = _response(_snapshot(101.0), received_at=NOW + timedelta(seconds=1))

    for response in (first, first, second):
        result = official_quote_source.capture_realtime(
            "AAPL", database=database, environ=ADMITTED,
            fetch=lambda *_, response=response: response,
        )
        assert result["status"] == "complete"
        assert result["observation"]["research_only"] is True
        assert result["observation"]["execution_authority"] == "none"

    con = db.connect(database, read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM source_response_receipts").fetchone() == (2,)
        assert con.execute("SELECT COUNT(*) FROM bitemporal_facts").fetchone() == (2,)
        assert con.execute(
            "SELECT MAX(revision) FROM bitemporal_facts WHERE entity_id='AAPL'"
        ).fetchone() == (2,)
        available, ingested = con.execute(
            "SELECT available_at,ingested_at FROM bitemporal_facts ORDER BY id LIMIT 1"
        ).fetchone()
        assert ingested > available
        assert bytes(con.execute(
            "SELECT response_body FROM source_response_receipts ORDER BY id LIMIT 1"
        ).fetchone()[0]) == first.body
        assert con.execute("SELECT COUNT(*) FROM prices").fetchone() == (0,)
    finally:
        con.close()


def test_batched_realtime_capture_uses_one_response(tmp_path):
    database = tmp_path / "market.duckdb"
    _secure_database(database)
    payload = _snapshot()
    payload["snapshots"]["MSFT"] = {
        "latestTrade": {"p": 200.0, "t": NOW.isoformat(), "x": "V"},
        "latestQuote": {"bp": 199.99, "ap": 200.01, "t": NOW.isoformat(),
                        "bx": "V", "ax": "V"},
    }
    calls = []
    observations = official_quote_source.capture_realtime_many(
        ["AAPL", "MSFT"], database=database, environ=ADMITTED,
        fetch=lambda symbols, _now: calls.append(symbols) or _response(payload),
    )
    assert calls == [["AAPL", "MSFT"]]
    assert [item["ticker"] for item in observations] == ["AAPL", "MSFT"]
    assert len({item["receipt_sha256"] for item in observations}) == 1
    con = db.connect(database, read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM source_response_receipts").fetchone() == (1,)
        assert con.execute("SELECT COUNT(*) FROM bitemporal_facts").fetchone() == (2,)
    finally:
        con.close()


def test_batched_malformed_response_retains_receipt_without_facts(tmp_path):
    database = tmp_path / "market.duckdb"
    _secure_database(database)
    with pytest.raises(official_quote_source.OfficialSourceError, match="shape"):
        official_quote_source.capture_realtime_many(
            ["AAPL", "MSFT"], database=database, environ=ADMITTED,
            fetch=lambda *_: _response(_snapshot()),
        )
    con = db.connect(database, read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM source_response_receipts").fetchone() == (1,)
        assert con.execute("SELECT COUNT(*) FROM bitemporal_facts").fetchone() == (0,)
    finally:
        con.close()


def test_error_without_content_type_is_retained_without_facts(tmp_path):
    database = tmp_path / "market.duckdb"
    _secure_database(database)
    response = market_data_sources.SourceResponse(
        b"upstream failure", "", 502, NOW - timedelta(seconds=1), NOW)
    with pytest.raises(official_quote_source.OfficialSourceError, match="metadata"):
        official_quote_source.capture_realtime_many(
            ["AAPL"], database=database, environ=ADMITTED, fetch=lambda *_: response)
    con = db.connect(database, read_only=True)
    try:
        assert con.execute(
            "SELECT http_status,content_type,response_body FROM source_response_receipts"
        ).fetchone() == (502, "application/octet-stream", b"upstream failure")
        assert con.execute("SELECT COUNT(*) FROM bitemporal_facts").fetchone() == (0,)
    finally:
        con.close()


@pytest.mark.parametrize("payload,received,match", [
    (_snapshot(0), NOW, "trade price"),
    (_snapshot(event_at=NOW - timedelta(minutes=16)), NOW, "stale"),
    ({}, NOW, "shape"),
])
def test_realtime_parser_fails_closed(payload, received, match):
    with pytest.raises(official_quote_source.OfficialSourceError, match=match):
        official_quote_source.parse_realtime("AAPL", _response(payload, received_at=received))


def test_invalid_realtime_response_retains_receipt_but_no_fact(tmp_path):
    database = tmp_path / "market.duckdb"
    _secure_database(database)
    with pytest.raises(official_quote_source.OfficialSourceError, match="JSON"):
        official_quote_source.capture_realtime(
            "AAPL", database=database, environ=ADMITTED,
            fetch=lambda *_: market_data_sources.SourceResponse(
                b"bad-json", "application/json", 200, NOW - timedelta(seconds=1), NOW),
        )
    con = db.connect(database, read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM source_response_receipts").fetchone() == (1,)
        assert con.execute("SELECT COUNT(*) FROM bitemporal_facts").fetchone() == (0,)
    finally:
        con.close()


def test_history_is_bounded_retrieval_time_staging_only(tmp_path):
    database = tmp_path / "market.duckdb"
    _secure_database(database)
    payload = {"symbol": "AAPL", "next_page_token": None, "bars": [{
        "t": "2022-09-01T04:00:00Z", "o": 156.64, "h": 158.42,
        "l": 154.67, "c": 157.96, "v": 74229900,
    }]}
    result = official_quote_source.capture_history(
        "AAPL", date(2022, 9, 1), date(2022, 9, 2), database=database,
        environ=ADMITTED, fetch=lambda *_: _response(payload),
    )
    assert result["fact_count"] == 1
    assert result["historical_authority"] == "retrieval_time_staging_only"
    con = db.connect(database, read_only=True)
    try:
        row = con.execute(
            "SELECT fact_type,published_at,available_at,normalized_payload "
            "FROM bitemporal_facts"
        ).fetchone()
        assert row[0] == "market.ohlcv.1d.retrieved" and row[1] is None
        assert row[2] == NOW.replace(tzinfo=None)
        assert json.loads(row[3])["historical_authority"] == "retrieval_time_staging_only"
        assert con.execute("SELECT COUNT(*) FROM prices").fetchone() == (0,)
    finally:
        con.close()

    with pytest.raises(official_quote_source.OfficialSourceError, match="bounded"):
        official_quote_source.history_request("AAPL", date(2020, 1, 1), date(2022, 1, 2))
    outside = {**payload, "bars": [{**payload["bars"][0], "t": "2022-08-31T04:00:00Z"}]}
    with pytest.raises(official_quote_source.OfficialSourceError, match="timestamp"):
        official_quote_source.parse_history(
            "AAPL", date(2022, 9, 1), date(2022, 9, 2), _response(outside))
    high_volume = {**payload, "bars": [{**payload["bars"][0], "v": 200_000_000}]}
    assert official_quote_source.parse_history(
        "AAPL", date(2022, 9, 1), date(2022, 9, 2), _response(high_volume)
    )[0]["payload"]["volume"] == 200_000_000


def test_cli_rejects_partial_history_and_unavailable_capture(capsys):
    with pytest.raises(SystemExit) as exc:
        source_cli.main(["--history", "AAPL", "--start", "2022-09-01"])
    assert exc.value.code == 2
    assert source_cli.main(["--realtime", "AAPL"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"


def test_credential_file_is_owner_only_and_allowlisted(tmp_path, monkeypatch):
    path = tmp_path / "market-data.env"
    path.write_text("APCA_API_KEY_ID=test\nAPCA_API_SECRET_KEY=secret\n")
    path.chmod(0o644)
    assert source_cli.main(["--preflight", str(path)]) == 1
    path.chmod(0o600)
    loaded = source_cli._load_environment(path)
    assert loaded["APCA_API_KEY_ID"] == "test"
    path.write_text("PYTHONPATH=/tmp/evil\n")
    with pytest.raises(ValueError, match="invalid entry"):
        source_cli._load_environment(path)


@contextmanager
def held_store_reader(store, monkeypatch, seconds: float = 1.0):
    """Hold a read-only store connection in another process for ``seconds``.

    The API serving ``/meta`` or the dashboard does this, and DuckDB refuses every writer
    meanwhile. The lock-retry interval is shortened so a writer that waits gets in quickly.
    """
    monkeypatch.setattr(db, "_LOCK_RETRY_S", 0.2)
    monkeypatch.setenv("TRADING_ENGINE_LOCK_WAIT_S", "30")
    hold = ("import sys, time, duckdb; con = duckdb.connect(sys.argv[1], read_only=True); "
            "print('open', flush=True); time.sleep(float(sys.argv[2]))")
    with subprocess.Popen([sys.executable, "-c", hold, str(store), str(seconds)],
                          stdout=subprocess.PIPE, text=True) as reader:
        assert reader.stdout.readline().strip() == "open"
        yield


_BAR = {"t": "2022-09-01T04:00:00Z", "o": 156.64, "h": 158.42, "l": 154.67, "c": 157.96,
        "v": 74229900}
_CAPTURES = {
    "realtime": lambda database: official_quote_source.capture_realtime(
        "AAPL", database=database, environ=ADMITTED, fetch=lambda *_: _response(_snapshot())),
    "realtime_many": lambda database: official_quote_source.capture_realtime_many(
        ["AAPL"], database=database, environ=ADMITTED, fetch=lambda *_: _response(_snapshot())),
    "history": lambda database: official_quote_source.capture_history(
        "AAPL", date(2022, 9, 1), date(2022, 9, 2), database=database, environ=ADMITTED,
        fetch=lambda *_: _response({"symbol": "AAPL", "next_page_token": None, "bars": [_BAR]})),
    "tradingview_realtime": lambda database: official_quote_source.capture_tradingview_realtime(
        SYMBOL, database=database, fetch=lambda *_args, **_kwargs: _quote_transcript()),
    "tradingview_history": lambda database: official_quote_source.capture_tradingview_history(
        SYMBOL, date(2026, 9, 24), date(2026, 9, 24), database=database,
        fetch=lambda *_args, **_kwargs: _history_transcript()),
}


@pytest.mark.parametrize("capture", sorted(_CAPTURES))
def test_capture_waits_out_a_concurrent_store_reader(tmp_path, monkeypatch, capture):
    # Every capture opened the store writer once (wait_s=0), so a read connection held by
    # another process failed it, as it failed the P15 pre-open on 2026-10-13 and 10-14.
    database = tmp_path / "market.duckdb"
    _secure_database(database)
    with held_store_reader(database, monkeypatch):
        _CAPTURES[capture](database)
    con = db.connect(database, read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM source_response_receipts").fetchone() == (1,)
    finally:
        con.close()


def _fact_rows(con):
    return con.execute("SELECT * FROM bitemporal_facts ORDER BY id").fetchall()


def _retain_both_ways(tmp_path, batches):
    """Run each batch through retain_observations and through the per-row path."""
    outcomes = []
    for name, batched in (("batch", True), ("row", False)):
        database = tmp_path / f"{name}.duckdb"
        _secure_database(database)
        con = db.connect(database)
        db.init_schema(con)
        if not batched:
            con_batchable = market_data_sources._batchable
            market_data_sources._batchable = lambda *_args: False
        try:
            results = []
            for index, observations in enumerate(batches):
                received = NOW + timedelta(minutes=index // 2)
                receipt = market_data_sources.retain_response(
                    con, source_id=market_data_sources.TRADINGVIEW,
                    dataset="historical_daily_bars", endpoint="wss://example.test",
                    request={"batch": index // 2},
                    response=_response({"batch": index // 2}, received_at=received))
                try:
                    results.append(market_data_sources.retain_observations(
                        con, source_id=market_data_sources.TRADINGVIEW,
                        receipt_sha256=receipt["receipt_sha256"],
                        receipt_dataset="historical_daily_bars", received_at=received,
                        observations=observations, fact_type="market.ohlcv.1d.retrieved",
                        source_version="test", ingested_at=received + timedelta(seconds=5)))
                except (ValueError, TypeError) as exc:
                    results.append((type(exc).__name__, str(exc)))
            outcomes.append((results, _fact_rows(con)))
        finally:
            if not batched:
                market_data_sources._batchable = con_batchable
            con.close()
    return outcomes


def test_batched_observations_match_per_row_retention(tmp_path):
    day = datetime(2026, 9, 1, 13, 30, tzinfo=timezone.utc)
    sgt = timezone(timedelta(hours=8))

    def bar(ticker, offset, close, *, tz=timezone.utc):
        return {"ticker": ticker, "event_at": (day + timedelta(days=offset)).astimezone(tz),
                "payload": {"close": close}}

    first = [bar("AAA", 0, 10.0), bar("AAA", 1, 11.0), bar("BBB", 0, 20.0)]
    batches = [
        first,
        first,  # same receipt replay: prior-match replays
        # new receipt: unchanged (latest replay), revised, new, in-batch repeats
        [bar("AAA", 0, 10.0, tz=sgt), bar("AAA", 1, 11.5), bar("AAA", 1, 11.5),
         bar("AAA", 1, 11.0), bar("CCC", 2, 30.0), bar("BBB", 0, 20.0)],
        [bar("AAA", 1, 11.0), bar("AAA", 1, 12.0)],
        # errors after valid rows roll back the whole batch on both paths
        [bar("DDD", 3, 1.0), {"ticker": "DDD", "event_at": day, "payload": {"close": float("nan")}}],
        [bar("DDD", 3, 1.0), bar(" ", 3, 1.0)],
        [bar("DDD", 3, 1.0), {"ticker": "DDD", "event_at": day}],
        [bar("EEE", 0, 5.0), {"ticker": "EEE", "event_at": day + timedelta(days=30),
                              "payload": {"close": 5.0}}],
        [],
    ]
    (batch_results, batch_rows), (row_results, row_rows) = _retain_both_ways(tmp_path, batches)

    assert batch_results == row_results
    assert batch_rows == row_rows
    assert len(batch_rows) == 7
    assert [len(item) for item in batch_results[:4]] == [3, 3, 6, 2]
    assert all(isinstance(item, tuple) for item in batch_results[4:8])
    con = db.connect(tmp_path / "batch.duckdb", read_only=True)
    try:
        assert market_data_sources._batchable(con, first)
        assert not market_data_sources._batchable(con, [{**first[0], "event_at": NOW.replace(tzinfo=None)}])
    finally:
        con.close()


def test_market_data_source_cli_flags_dangling_symlink_and_forwards_database(tmp_path, monkeypatch):
    from tools import market_data_source

    dangling = tmp_path / "dangling.env"
    dangling.symlink_to(tmp_path / "missing-target")
    assert market_data_source._credential_file_status(dangling)["status"] == "unsafe"
    assert market_data_source.main(["--preflight", str(dangling)]) == 1

    seen = {}
    monkeypatch.setattr(market_data_source, "ENV_FILE", tmp_path / "absent.env")
    monkeypatch.setattr(
        "server.hourly_opportunity_observer.observe",
        lambda variant, **kwargs: seen.update(variant=variant, **kwargs) or {"status": "ok"},
    )
    custom_db = tmp_path / "custom.duckdb"
    assert market_data_source.main([
        "--database", str(custom_db), "--run-observer", "hourly_market_watch_v5",
    ]) == 0
    assert seen == {"variant": "hourly_market_watch_v5", "database": custom_db}
