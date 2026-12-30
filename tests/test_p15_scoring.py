"""P15 scoring-universe and policy-contract tests."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import duckdb
import pytest

from engine import bitemporal_facts
from engine.daily_opportunities import OpportunityError, _p15_atr, p15_universe
from engine.lib import db
from engine.lib.provenance import canonical_sha256
from server import agent_evaluation, agent_model_client, p15_scoring_runner
from tests.conftest import SESSIONS, insert_bars
from tests.test_daily_opportunities import MARKET_DATE, _database, _news_response

P15_NOW = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)


def _p15_database(path):
    _database(path)
    con = db.connect(path)
    captured = P15_NOW.replace(hour=1).replace(tzinfo=None)
    con.execute("UPDATE prices SET fetched_at=?", [captured])
    con.executemany(
        "INSERT INTO earnings_fetch_log VALUES (?,?,?,?,?,?)",
        [("FAST", MARKET_DATE, "ok", 1, "test", captured),
         ("QUIET", MARKET_DATE, "empty", 0, "test", captured)],
    )
    con.execute(
        "INSERT INTO portfolios (id,name,strategy,config,created,active,cash,initial_cash,"
        "execution_profile) VALUES ('control','control','noop','{}',?,TRUE,100,100,'baseline_v1')",
        [MARKET_DATE],
    )
    con.execute("INSERT INTO sim_equity VALUES ('control',?,100,100,0)", [MARKET_DATE])
    con.close()


def test_p15_atr_ignores_non_real_and_post_cutoff_rows(con):
    dates = SESSIONS[:18]
    cutoff = datetime(2024, 6, 27, 12, tzinfo=timezone.utc)
    insert_bars(
        con, "ATR", dates, open_=100, close=100, high=101, low=99,
    )
    con.execute(
        "UPDATE prices SET fetched_at=? WHERE ticker='ATR'",
        [(cutoff - timedelta(minutes=1)).replace(tzinfo=None)],
    )
    con.execute(
        "UPDATE prices SET open=50,high=150,low=50,close=100,fetched_at=? "
        "WHERE ticker='ATR' AND date=?",
        [(cutoff + timedelta(minutes=1)).replace(tzinfo=None), dates[-2]],
    )
    con.execute(
        "UPDATE prices SET open=100,high=100,low=100,close=100,volume=0 "
        "WHERE ticker='ATR' AND date=?",
        [dates[-1]],
    )

    assert _p15_atr(con, "ATR", dates[-1], cutoff) == pytest.approx(2.0)


def test_p15_universe_keeps_p8_frozen_and_assigns_deterministic_strata(tmp_path):
    database = tmp_path / "market.duckdb"
    _database(database)
    con = db.connect(database)
    con.execute(
        "UPDATE prices SET open=119,high=120,low=118,close=119 "
        "WHERE ticker='QUIET' AND date=?",
        [MARKET_DATE],
    )
    before = p15_universe(con, MARKET_DATE, held_tickers={"FAST", "QUIET"})
    con.execute(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
        "VALUES ('FAST',?,?,?,?,?,?)",
        [MARKET_DATE + timedelta(days=1), 200, 201, 199, 200, 9_000_000],
    )
    con.execute(
        "INSERT INTO screen_results (run_date,ticker,close,rs_rank,template_score,"
        "passes_template,dist_50d,dist_200d,off_52w_low,off_52w_high,base_tight,"
        "vol_dryup,new_today,universe_policy) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'all')",
        [MARKET_DATE + timedelta(days=1), "QUIET", 119, 100, 9, True,
         0.2, 0.3, 1.0, -0.01, False, False, True],
    )
    after = p15_universe(con, MARKET_DATE, held_tickers={"FAST", "QUIET"})
    con.close()

    assert before == after
    assert before["universe_version"] == "p15-universe-v1"
    assert [(item["ticker"], item["stratum"]) for item in before["candidates"]] == [
        ("FAST", "mover"), ("QUIET", "held_only")
    ]
    assert before["candidates"][0]["held"] is True
    assert before["candidates"][1]["tradeable"] is False
    assert before["candidates"][1]["reason"] == "held_only"
    assert [item["selection_ordinal"] for item in before["candidates"]] == [1, 2]
    assert [item["baseline_score"] for item in before["candidates"]] == [2, 1]


def test_p15_universe_uses_prior_session_dollar_volume_and_quarantine(tmp_path):
    database = tmp_path / "market.duckdb"
    _database(database)
    con = db.connect(database)
    con.execute(
        "UPDATE prices SET volume=1000 WHERE ticker='FAST' AND date<?",
        [MARKET_DATE],
    )
    low_liquidity = p15_universe(con, MARKET_DATE, held_tickers={"FAST"})
    held = next(item for item in low_liquidity["candidates"] if item["ticker"] == "FAST")
    assert held["median_dollar_volume_20d"] < 20_000_000
    assert held["reason"] == "low_median_dollar_volume"
    assert held["stratum"] == "held_only" and held["tradeable"] is False

    con.execute(
        "UPDATE prices SET volume=1000000 WHERE ticker='FAST' AND date<?",
        [MARKET_DATE],
    )
    con.execute(
        "INSERT INTO price_quarantine "
        "(ticker,status,reason,evidence,confirmed_at,resolved_at,resolution) "
        "VALUES ('FAST','active','bad scale','receipt',CURRENT_TIMESTAMP,NULL,NULL)"
    )
    quarantined = p15_universe(con, MARKET_DATE, held_tickers={"FAST"})
    con.close()

    held = next(item for item in quarantined["candidates"] if item["ticker"] == "FAST")
    assert held["reason"] == "quarantined"
    assert held["stratum"] == "held_only" and held["tradeable"] is False

    check = db.connect(database, read_only=True)
    missing = p15_universe(check, MARKET_DATE, held_tickers={"MISSING"})
    check.close()
    missing_held = next(item for item in missing["candidates"] if item["ticker"] == "MISSING")
    assert missing_held["reason"] == "held_data_unavailable"


def test_p15_universe_excludes_post_cutoff_prices_and_earnings(tmp_path):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    cutoff = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)
    con = db.connect(database)
    con.execute(
        "UPDATE prices SET fetched_at=? WHERE ticker='QUIET'",
        [cutoff.replace(hour=3).replace(tzinfo=None)],
    )
    con.execute(
        "INSERT INTO earnings_calendar VALUES ('FAST',?,?,FALSE,'future',?)",
        [MARKET_DATE + timedelta(days=2), MARKET_DATE,
         cutoff.replace(hour=3).replace(tzinfo=None)],
    )

    bundle = p15_universe(con, MARKET_DATE, information_cutoff_at=cutoff)
    con.close()

    assert [item["ticker"] for item in bundle["candidates"]] == ["FAST"]
    assert bundle["candidates"][0]["earnings"]["next_date"] == "2026-10-01"


@pytest.mark.parametrize("fetched_at", [None, "2026-09-22 03:00:00"])
def test_p15_market_context_rejects_unavailable_spy_rows(tmp_path, fetched_at):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    cutoff = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)
    con = db.connect(database)
    con.execute("UPDATE prices SET fetched_at=? WHERE ticker='SPY'", [fetched_at])

    with pytest.raises(OpportunityError, match="SPY market-date bar is unavailable"):
        p15_universe(con, MARKET_DATE, information_cutoff_at=cutoff)
    con.close()


def test_p15_context_excludes_headlines_retrieved_after_cutoff(tmp_path):
    database = tmp_path / "market.duckdb"
    _database(database)
    con = db.connect(database, read_only=True)
    bundle = p15_universe(con, MARKET_DATE)
    con.close()
    cutoff = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)
    candidate = bundle["candidates"][0]
    before = {
        "ticker": candidate["ticker"], "evidence_id": "a" * 64,
        "retrieved_at": "2026-09-22T02:29:00+00:00",
    }
    after = {
        "ticker": candidate["ticker"], "evidence_id": "b" * 64,
        "retrieved_at": "2026-09-22T02:31:00+00:00",
    }

    context, allowed = p15_scoring_runner._context(
        bundle, {"status": "available", "observations": [before, after]}, cutoff
    )

    scored = next(item for item in context["candidates"]
                  if item["ticker"] == candidate["ticker"])
    assert scored["headlines"] == [before]
    assert "a" * 64 in allowed[candidate["ticker"]]
    assert "b" * 64 not in allowed[candidate["ticker"]]
    assert context["event_facts"] == [] and context["tradingview_quotes"] == []


def test_p15_scoring_uses_only_event_fact_revision_known_at_cutoff(tmp_path):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    cutoff = P15_NOW
    con = db.connect(database)
    bitemporal_facts.init_schema(con)

    def fact(*, entity, source, fact_type, available, ingested, payload):
        receipt = bitemporal_facts.record_receipt(
            con, source=source, dataset="test", endpoint=f"https://example.test/{entity}",
            request={"entity": entity, "ingested": ingested.isoformat()},
            requested_at=ingested - timedelta(seconds=1), received_at=ingested,
            http_status=200, content_type="application/json", body=b"{}",
            license_class="public",
        )
        return bitemporal_facts.record_fact(
            con, entity_id=entity, security_id=entity.split(":")[0],
            fact_type=fact_type, event_at=cutoff - timedelta(hours=3),
            published_at=cutoff - timedelta(hours=2), available_at=available,
            ingested_at=ingested, payload=payload, source=source,
            source_version="test", receipt_sha256=receipt["receipt_sha256"],
        )

    known = fact(
        entity="FAST:event", source="local_rss", fact_type="news.headline",
        available=cutoff - timedelta(hours=1), ingested=cutoff - timedelta(minutes=59),
        payload={"headline": "known at cutoff"},
    )
    fact(
        entity="FAST:event", source="local_rss", fact_type="news.headline",
        available=cutoff - timedelta(hours=1), ingested=cutoff + timedelta(minutes=1),
        payload={"headline": "late correction"},
    )
    fact(
        entity="FAST:future", source="local_rss", fact_type="news.headline",
        available=cutoff + timedelta(minutes=1), ingested=cutoff + timedelta(minutes=2),
        payload={"headline": "future"},
    )
    fact(
        entity="FAST:quote", source="tradingview_unofficial",
        fact_type="intraday.ohlcv.5m", available=cutoff - timedelta(minutes=10),
        ingested=cutoff - timedelta(minutes=9), payload={"close": 123.0},
    )
    con.close()

    calls = []

    def generate(payload):
        calls.append(payload)
        return _scoring_result(payload)

    result = p15_scoring_runner.run(
        database=database, now=cutoff, generate=generate,
        fetch_news=_news_response, clock=lambda: cutoff,
    )

    assert result["status"] == "completed"
    assert len(calls) == 3
    for payload in calls:
        assert [item["evidence_id"] for item in payload["event_facts"]] == [
            known["fact_sha256"]
        ]
        fast = next(item for item in payload["candidates"] if item["ticker"] == "FAST")
        quiet = next(item for item in payload["candidates"] if item["ticker"] == "QUIET")
        assert known["fact_sha256"] in fast["allowed_evidence_ids"]
        assert known["fact_sha256"] not in quiet["allowed_evidence_ids"]
        assert "late correction" not in json.dumps(payload)
        assert "future" not in json.dumps(payload)
        assert "tradingview_unofficial" not in json.dumps(payload)


def test_p15_trade_gates_rebind_candidate_and_bundle_evidence(tmp_path):
    database = tmp_path / "market.duckdb"
    _database(database)
    con = db.connect(database, read_only=True)
    original = p15_universe(con, MARKET_DATE)
    con.close()
    original["market"]["regime"] = "risk_off"

    gated = p15_scoring_runner._gate_candidates(original)

    assert gated is not original
    assert all(not item["tradeable"] and item["reason"] == "risk_off"
               for item in gated["candidates"])
    for candidate in gated["candidates"]:
        body = {key: value for key, value in candidate.items() if key != "evidence_id"}
        assert candidate["evidence_id"] == canonical_sha256(body)
    body = {key: value for key, value in gated.items() if key != "bundle_sha256"}
    assert gated["bundle_sha256"] == canonical_sha256(body)


def _scoring_result(payload, *, invalid=False):
    offset = payload["sample_index"] * 10.0
    assessments = []
    for candidate in payload["candidates"]:
        assessments.append({
            "ticker": candidate["ticker"], "p_outperform_5": 0.6,
            "expected_excess_bp_5": 75.0 + offset,
            "expected_excess_bp_10": 100.0 + offset,
            "action": "buy_candidate", "thesis": "Positive expected excess.",
            "invalidation": "Expected excess turns negative.",
            "evidence_ids": [candidate["evidence_id"]],
        })
    if invalid:
        assessments[0]["p_outperform_5"] = 2.0
    request = agent_model_client.p15_scoring_request_payload(payload)
    return agent_model_client.ConnectorResult(
        output={"schema_version": 1, "assessments": assessments},
        response_id=f"response-{payload['sample_index']}",
        model=agent_model_client.MODEL, model_version=agent_model_client.MODEL_VERSION,
        proxy_version="0.7",
        proxy_source_sha256=agent_model_client.REQUIRED_PROXY_SOURCE_SHA256,
        traecli_runtime="traecli 0.210.1",
        upstream_model_family=agent_model_client.UPSTREAM_MODEL_FAMILY,
        upstream_request_id=f"upstream-{payload['sample_index']}",
        model_catalog_entry_sha256=agent_model_client.MODEL_CATALOG_ENTRY_SHA256,
        request_sha256=canonical_sha256(request),
        usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )


def test_p15_aggregate_uses_numeric_medians_and_majority_action():
    candidate = {
        "ticker": "AAA", "evidence_id": "a" * 64, "baseline_score": 1,
        "baseline_rank": 1, "stratum": "mover", "held": False,
    }
    samples = []
    for index, (value, action) in enumerate(((50.0, "buy_candidate"),
                                               (70.0, "buy_candidate"),
                                               (90.0, "ignore"))):
        samples.append({"AAA": {
            "ticker": "AAA", "p_outperform_5": 0.5 + index * 0.1,
            "expected_excess_bp_5": value, "expected_excess_bp_10": value + 10,
            "action": action, "thesis": f"sample {index}",
            "invalidation": "invalidated", "evidence_ids": ["a" * 64],
        }})

    result = p15_scoring_runner._aggregate([candidate], samples)[0]

    assert result["p_outperform_5"] == 0.6
    assert result["expected_excess_bp_5"] == 70.0
    assert result["action"] == "buy_candidate" and result["thesis"] == "sample 1"
    assert len(result["sample_support"]) == 3


def test_p15_scoring_runner_retains_three_samples_and_replays_without_calls(tmp_path):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    now = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)
    calls = []

    def generate(payload):
        calls.append(payload)
        return _scoring_result(payload)

    first = p15_scoring_runner.run(
        database=database, now=now, generate=generate, fetch_news=_news_response,
        clock=lambda: now,
    )
    con = db.connect(database)
    con.execute(
        "UPDATE prices SET close=999 WHERE ticker='FAST' AND date=?", [MARKET_DATE]
    )
    con.execute(
        "UPDATE screen_results SET rs_rank=1 WHERE run_date=? AND ticker='FAST'",
        [MARKET_DATE],
    )
    con.close()
    second = p15_scoring_runner.run(
        database=database, now=now, generate=generate,
        fetch_news=lambda *_args: (_ for _ in ()).throw(AssertionError("news replayed")),
        clock=lambda: now,
    )

    assert first["candidate_count"] == 2 and first["model_call_count"] == 3
    assert first["unavailable_count"] == 0 and first["replayed"] is False
    assert first["books"] == {"status": "inactive", "filled": 0, "rejected": 0,
                              "pending": 0, "restored": 0, "queued": 0,
                              "counterfactual_labels": 0}
    assert second["replayed"] is True and second["model_call_count"] == 0
    assert len(calls) == 3
    assert all(sorted(item["ticker"] for item in call["candidates"]) == ["FAST", "QUIET"]
               for call in calls)
    assert len({tuple(item["ticker"] for item in call["candidates"]) for call in calls}) == 2
    con = db.connect(database, read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM p15_scoring_samples").fetchone() == (3,)
        assert con.execute(
            "SELECT COUNT(*) FROM agent_evaluation_decisions d "
            "JOIN agent_evaluation_traces t ON t.id=d.trace_id "
            "WHERE t.policy_id='p15-scoring-v1'"
        ).fetchone() == (2,)
        payloads = [row[0] for row in con.execute(
            "SELECT decision_payload FROM agent_evaluation_decisions ORDER BY ticker"
        ).fetchall()]
        assert all('"baseline_score"' in payload and '"expected_excess_bp_5":85.0' in payload
                   for payload in payloads)
    finally:
        con.close()
    con = db.connect(database)
    labeled_at = now + timedelta(days=1)
    for ticker in ("SPY", "FAST", "QUIET"):
        con.execute(
            "INSERT INTO prices (ticker,date,open,high,low,close,volume,fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [ticker, MARKET_DATE + timedelta(days=1), 100, 102, 99, 101, 1_000_000,
             labeled_at.replace(tzinfo=None)],
        )
    assert agent_evaluation.label_mature(con, labeled_at=now).get("v2_inserted", 0) == 0
    agent_evaluation.label_mature(con, labeled_at=labeled_at)
    assert con.execute(
        "SELECT COUNT(*) FROM agent_evaluation_labels"
    ).fetchone() == (0,)
    assert con.execute(
        "SELECT COUNT(*) FROM agent_evaluation_labels_v2 "
        "WHERE label_basis='next_session_open' AND horizon_sessions=1"
    ).fetchone() == (2,)
    con.close()


def test_p15_scoring_invalid_sample_marks_whole_chunk_unavailable(tmp_path):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    now = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)

    result = p15_scoring_runner.run(
        database=database, now=now,
        generate=lambda payload: _scoring_result(
            payload, invalid=payload["sample_index"] == 1
        ),
        fetch_news=_news_response, clock=lambda: now,
    )

    assert result["model_call_count"] == 3 and result["unavailable_count"] == 2
    con = db.connect(database, read_only=True)
    try:
        assert con.execute(
            "SELECT DISTINCT decision FROM agent_evaluation_decisions"
        ).fetchall() == [("unavailable",)]
        assert con.execute(
            "SELECT COUNT(*) FROM p15_scoring_samples "
            "WHERE status='failed' AND response_payload IS NOT NULL"
        ).fetchone() == (1,)
    finally:
        con.close()
    con = db.connect(database)
    labeled_at = now + timedelta(days=1)
    for ticker in ("SPY", "FAST", "QUIET"):
        con.execute(
            "INSERT INTO prices (ticker,date,open,high,low,close,volume,fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [ticker, MARKET_DATE + timedelta(days=1), 100, 102, 99, 101, 1_000_000,
             labeled_at.replace(tzinfo=None)],
        )
    assert agent_evaluation.label_mature(con, labeled_at=now).get("v2_inserted", 0) == 0
    agent_evaluation.label_mature(con, labeled_at=labeled_at)
    assert con.execute(
        "SELECT COUNT(*) FROM agent_evaluation_labels_v2 "
        "WHERE label_basis='next_session_open' AND horizon_sessions=1"
    ).fetchone() == (2,)
    con.close()


def test_p15_scoring_counts_failed_model_call_attempts(tmp_path):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    now = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)
    attempted = []

    def generate(payload):
        attempted.append(payload["sample_index"])
        if payload["sample_index"] == 1:
            raise agent_model_client.ConnectorError("test connector failure")
        return _scoring_result(payload)

    result = p15_scoring_runner.run(
        database=database, now=now, generate=generate,
        fetch_news=_news_response, clock=lambda: now,
    )

    assert attempted == [0, 1, 2]
    assert result["status"] == "completed"
    assert result["model_call_count"] == 3
    assert result["unavailable_count"] == 2


def test_p15_scoring_uses_bounded_database_waits(tmp_path, monkeypatch):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    now = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)
    original = db.connect
    waits = []

    def observed_connect(*args, **kwargs):
        if args[0] != ":memory:":  # ATR calculation uses a scratch connection.
            waits.append((kwargs.get("wait_s"), kwargs.get("deadline")))
        return original(*args, **kwargs)

    monkeypatch.setattr(p15_scoring_runner.db, "connect", observed_connect)
    result = p15_scoring_runner.run(
        database=database, now=now, generate=_scoring_result,
        fetch_news=_news_response, clock=lambda: now,
    )

    assert result["status"] == "completed"
    assert waits and all(0 < wait <= 9.5 * 3600 for wait, _deadline in waits)
    assert len({deadline for _wait, deadline in waits}) == 1
    assert waits[-1][0] <= waits[0][0]


def test_p15_scoring_recovers_after_real_database_lock_contention(tmp_path, monkeypatch):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    holder = subprocess.Popen(
        [
            sys.executable, "-c",
            "import duckdb,sys; c=duckdb.connect(sys.argv[1]); "
            "print('ready',flush=True); sys.stdin.readline(); c.close()",
            str(database),
        ],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "ready"
        monkeypatch.setattr(db, "_LOCK_RETRY_S", 0.05)
        monkeypatch.setattr(db.settings, "lock_wait_s", lambda: 0.5)
        release = threading.Timer(
            0.1, lambda: (holder.stdin.write("\n"), holder.stdin.flush()),
        )
        release.start()
        now = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)
        result = p15_scoring_runner._run(
            database=database, now=now, generate=_scoring_result,
            fetch_news=_news_response, clock=lambda: now,
        )
        release.join()
        assert result["status"] == "completed"
        con = db.connect(database, read_only=True, wait_s=0)
        try:
            assert con.execute(
                "SELECT COUNT(*) FROM p15_scoring_runs WHERE status='running'"
            ).fetchone() == (0,)
        finally:
            con.close()
    finally:
        if holder.poll() is None:
            holder.stdin.write("\n")
            holder.stdin.flush()
        holder.communicate(timeout=5)


def test_p15_scoring_duckdb_failure_records_explicit_unavailable(tmp_path, monkeypatch):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    now = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)
    original = p15_scoring_runner.store.complete_sample
    failed = False

    def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise duckdb.IOException("test lock contention")
        return original(*args, **kwargs)

    monkeypatch.setattr(p15_scoring_runner.store, "complete_sample", fail_once)
    result = p15_scoring_runner.run(
        database=database, now=now, generate=_scoring_result,
        fetch_news=_news_response, clock=lambda: now,
    )

    assert result["status"] == "completed"
    assert result["model_call_count"] == 3
    assert result["unavailable_count"] == 2
    con = db.connect(database, read_only=True)
    try:
        assert con.execute(
            "SELECT COUNT(*) FROM p15_scoring_samples WHERE status='failed'"
        ).fetchone() == (1,)
    finally:
        con.close()


def test_p15_scoring_restarts_started_sample_without_duplicate_call(tmp_path, monkeypatch):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    now = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)
    complete_sample = p15_scoring_runner.store.complete_sample
    fail_sample = p15_scoring_runner.store.fail_sample
    generated = []

    def generate(payload):
        generated.append(payload["sample_index"])
        return _scoring_result(payload)

    monkeypatch.setattr(
        p15_scoring_runner.store, "complete_sample",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            duckdb.IOException("test completion contention")
        ),
    )
    monkeypatch.setattr(
        p15_scoring_runner.store, "fail_sample",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            duckdb.IOException("test failure-write contention")
        ),
    )
    with pytest.raises(duckdb.Error, match="failure-write contention"):
        p15_scoring_runner._run(
            database=database, now=now, generate=generate,
            fetch_news=_news_response, clock=lambda: now,
        )

    monkeypatch.setattr(p15_scoring_runner.store, "complete_sample", complete_sample)
    monkeypatch.setattr(p15_scoring_runner.store, "fail_sample", fail_sample)
    resumed = p15_scoring_runner._run(
        database=database, now=now, generate=generate,
        fetch_news=_news_response, clock=lambda: now,
    )
    replay = p15_scoring_runner._run(
        database=database, now=now,
        generate=lambda _payload: (_ for _ in ()).throw(
            AssertionError("completed run called the model")
        ),
        fetch_news=lambda *_args: (_ for _ in ()).throw(
            AssertionError("completed run fetched news")
        ),
        clock=lambda: now,
    )

    assert generated == [0, 1, 2]
    assert resumed["status"] == "completed" and resumed["unavailable_count"] == 2
    assert replay["status"] == "completed" and replay["replayed"] is True
    assert replay["model_call_count"] == 0


def test_p15_scoring_dry_run_uses_copy_and_leaves_source_unchanged(tmp_path):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    before = database.read_bytes()
    now = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)

    result = p15_scoring_runner.dry_run(
        database=database, now=now, generate=_scoring_result,
        fetch_news=_news_response, clock=lambda: now,
        copier=lambda source, target: shutil.copy2(source, target),
    )

    assert result["dry_run"] is True and result["candidate_count"] == 2
    assert result["books"]["status"] == "completed"
    assert result["books"]["queued"] == 9
    assert database.read_bytes() == before
    con = db.connect(database, read_only=True)
    try:
        assert con.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_name LIKE 'p15_scoring_%'"
        ).fetchone() == (0,)
    finally:
        con.close()


def test_p15_dry_run_holds_production_lock_only_while_copying(tmp_path, monkeypatch):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    now = datetime(2026, 9, 22, 2, 30, tzinfo=timezone.utc)
    locks = []
    active_locks = set()

    @contextmanager
    def observed_lock(path, *, deadline):
        assert deadline is not None
        locks.append(path)
        active_locks.add(path)
        try:
            yield
        finally:
            active_locks.remove(path)

    def generate(payload):
        assert active_locks == set()
        return _scoring_result(payload)

    monkeypatch.setattr(p15_scoring_runner, "advisory_file_lock", observed_lock)
    result = p15_scoring_runner.dry_run(
        database=database, now=now, generate=generate,
        fetch_news=_news_response, clock=lambda: now,
        copier=lambda source, target: shutil.copy2(source, target),
    )

    assert result["status"] == "completed"
    assert locks == [p15_scoring_runner.NIGHTLY_LOCK]


def test_p15_scoring_rejects_d_plus_2_post_entry_retry_and_records_failure(tmp_path):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    next_session = MARKET_DATE + timedelta(days=1)
    late = datetime(2026, 9, 23, 2, 30, tzinfo=timezone.utc)

    con = db.connect(database)
    con.execute(
        "INSERT INTO universe VALUES "
        "('LAG','LAG','Lag','NYSE',FALSE,'test',?,TRUE,TRUE,TRUE)",
        [MARKET_DATE],
    )
    con.execute(
        "INSERT INTO prices "
        "(ticker,date,open,high,low,close,volume,fetched_at) "
        "VALUES ('LAG',?,?,?,?,?,?,?)",
        [MARKET_DATE, 100, 101, 99, 100, 1_000_000, late.replace(tzinfo=None)],
    )
    for ticker in ("SPY", "FAST", "QUIET"):
        con.execute(
            "INSERT INTO prices "
            "(ticker,date,open,high,low,close,volume,fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [ticker, next_session, 101, 102, 100, 101, 1_000_000,
             late.replace(tzinfo=None)],
        )
    assert db.latest_operational_market_date(con) == MARKET_DATE
    con.close()

    calls = []

    def fetch_news(ticker, observed_at):
        calls.append(("news", ticker))
        return _news_response(ticker, observed_at)

    def generate(payload):
        calls.append(("model", payload))
        return _scoring_result(payload)

    result = p15_scoring_runner._run(
        database=database, now=late, generate=generate,
        fetch_news=fetch_news, clock=lambda: late,
    )

    assert result == {
        "status": "failed",
        "market_date": MARKET_DATE.isoformat(),
        "reason": "outside_admissible_window",
        "model_call_count": 0,
        "replayed": False,
    }
    assert calls == []

    con = db.connect(database, read_only=True)
    try:
        assert con.execute(
            "SELECT market_date,status,reason FROM p15_scoring_runs"
        ).fetchone() == (
            MARKET_DATE,
            "failed",
            "outside_admissible_window",
        )
        assert con.execute(
            "SELECT COUNT(*) FROM p15_scoring_samples"
        ).fetchone() == (0,)
        assert con.execute(
            "SELECT COUNT(*) FROM p15_scoring_news_responses"
        ).fetchone() == (0,)
    finally:
        con.close()


def test_p15_scoring_records_noon_start_refusal_without_external_calls(
    tmp_path, monkeypatch,
):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    late = datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        p15_scoring_runner, "p15_universe",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("late refusal built a scoring universe")
        ),
    )

    result = p15_scoring_runner._run(
        database=database, now=late,
        generate=lambda _payload: (_ for _ in ()).throw(
            AssertionError("late run called model")
        ),
        fetch_news=lambda *_args: (_ for _ in ()).throw(
            AssertionError("late run fetched news")
        ),
        clock=lambda: late,
    )

    assert result == {
        "status": "failed", "market_date": MARKET_DATE.isoformat(),
        "reason": "deadline_start_refusal", "model_call_count": 0,
        "replayed": False,
    }

    con = db.connect(database, read_only=True)
    try:
        assert con.execute(
            "SELECT status,reason FROM p15_scoring_runs"
        ).fetchone() == ("failed", "deadline_start_refusal")
        assert con.execute("SELECT COUNT(*) FROM p15_scoring_samples").fetchone() == (0,)
    finally:
        con.close()


def test_p15_scoring_dry_run_rejects_late_start_before_copy(tmp_path):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    late = datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc)
    copied = []

    with pytest.raises(p15_scoring_runner.ScoringError, match="12:00 UTC"):
        p15_scoring_runner.dry_run(
            database=database, now=late, generate=_scoring_result,
            fetch_news=_news_response, clock=lambda: late,
            copier=lambda *_args: copied.append(True),
        )

    assert copied == []


def test_p15_runner_advances_book_safety_on_failed_scoring(tmp_path, monkeypatch):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    monkeypatch.setattr(p15_scoring_runner, "LOCK_PATH", tmp_path / "p15.lock")
    monkeypatch.setattr(p15_scoring_runner, "NIGHTLY_LOCK", tmp_path / "nightly.lock")
    calls = []
    monkeypatch.setattr(p15_scoring_runner, "_run", lambda **_kwargs: {
        "status": "failed", "market_date": MARKET_DATE.isoformat(),
        "reason": "model unavailable", "model_call_count": 3,
        "replayed": False,
    })
    monkeypatch.setattr(p15_scoring_runner.p15_books, "run_window", lambda *_args, **kwargs: (
        calls.append(kwargs) or {"status": "inactive", "queued": 0}
    ))

    result = p15_scoring_runner.run(database=database, now=P15_NOW, clock=lambda: P15_NOW)

    assert result["status"] == "failed"
    assert result["books"] == {"status": "inactive", "queued": 0}
    assert calls == [{"observed_at": P15_NOW}]


def test_p15_scoring_discards_complete_samples_if_finalization_crosses_noon(tmp_path):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    start = datetime(2026, 9, 22, 11, 59, tzinfo=timezone.utc)
    calls = 0

    def clock():
        nonlocal calls
        calls += 1
        return start if calls < 10 else start.replace(hour=12, minute=0)

    result = p15_scoring_runner.run(
        database=database, now=start, generate=_scoring_result,
        fetch_news=_news_response, clock=clock,
    )

    assert result["status"] == "failed" and result["reason"] == "deadline_exceeded"
    replay = p15_scoring_runner.run(
        database=database, now=start, generate=lambda _payload: (_ for _ in ()).throw(
            AssertionError("failed run retried")
        ), fetch_news=lambda *_args: (_ for _ in ()).throw(
            AssertionError("failed run refetched news")
        ), clock=lambda: start,
    )
    assert replay["status"] == "failed" and replay["replayed"] is True
    assert replay["model_call_count"] == 0
    con = db.connect(database, read_only=True)
    try:
        assert con.execute("SELECT status FROM p15_scoring_runs").fetchone() == ("failed",)
        assert con.execute("SELECT COUNT(*) FROM agent_evaluation_traces").fetchone() == (0,)
    finally:
        con.close()


@pytest.mark.parametrize('crossing', ['before_sample', 'after_response', 'between_samples'])
def test_p15_deadline_crossings_keep_attempts_and_publish_no_entries(tmp_path, monkeypatch, crossing):
    database = tmp_path / 'market.duckdb'
    _p15_database(database)
    start = datetime(2026, 9, 22, 11, 59, tzinfo=timezone.utc)
    current = start
    calls = []
    original = p15_scoring_runner.store.create_run

    def create(*args, **kwargs):
        nonlocal current
        result = original(*args, **kwargs)
        if crossing == 'before_sample':
            current = start.replace(hour=12, minute=0)
        return result

    def generate(payload):
        nonlocal current
        calls.append(payload['sample_index'])
        if crossing == 'after_response':
            current = start.replace(hour=12, minute=0)
        return _scoring_result(payload)

    complete = p15_scoring_runner.store.complete_sample

    def completed(*args, **kwargs):
        nonlocal current
        complete(*args, **kwargs)
        if crossing == 'between_samples':
            current = start.replace(hour=12, minute=0)

    monkeypatch.setattr(p15_scoring_runner.store, 'create_run', create)
    monkeypatch.setattr(p15_scoring_runner.store, 'complete_sample', completed)
    result = p15_scoring_runner._run(database=database, now=start, generate=generate,
                                   fetch_news=_news_response, clock=lambda: current)
    assert result['status'] == 'failed' and result['reason'] == 'deadline_exceeded'
    assert calls == ([] if crossing == 'before_sample' else [0])
    con = db.connect(database, read_only=True)
    try:
        assert con.execute('SELECT COUNT(*) FROM agent_evaluation_decisions').fetchone() == (0,)
        retained = con.execute('SELECT status,response_payload FROM p15_scoring_samples').fetchall()
        assert len(retained) == len(calls)
        if retained:
            assert retained[0][0] == ('failed' if crossing == 'after_response' else 'completed')
            assert retained[0][1] is not None
    finally:
        con.close()


def test_p15_request_identity_mismatch_is_unavailable_and_retained(tmp_path):
    from dataclasses import replace

    database = tmp_path / 'market.duckdb'
    _p15_database(database)
    result = p15_scoring_runner._run(database=database, now=P15_NOW,
             generate=lambda payload: replace(_scoring_result(payload), request_sha256='0'*64),
             fetch_news=_news_response, clock=lambda: P15_NOW)
    assert result['status'] == 'completed' and result['unavailable_count'] == 2
    con = db.connect(database, read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM p15_scoring_samples WHERE status='failed' AND error='P15 scoring request identity differs' AND response_payload IS NOT NULL").fetchone() == (3,)
        assert con.execute("SELECT COUNT(*) FROM agent_evaluation_decisions WHERE decision='buy'").fetchone() == (0,)
    finally:
        con.close()


def test_p15_completed_sample_recovery_makes_no_duplicate_calls(tmp_path, monkeypatch):
    database = tmp_path / 'market.duckdb'
    _p15_database(database)
    complete = p15_scoring_runner.store.complete_run
    monkeypatch.setattr(p15_scoring_runner.store, 'complete_run',
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('interrupted finalization')))
    with pytest.raises(RuntimeError, match='interrupted finalization'):
        p15_scoring_runner._run(database=database, now=P15_NOW, generate=_scoring_result,
                               fetch_news=_news_response, clock=lambda: P15_NOW)
    monkeypatch.setattr(p15_scoring_runner.store, 'complete_run', complete)
    def forbidden(*args, **kwargs):
        raise AssertionError('recovery called an external source')
    result = p15_scoring_runner._run(database=database, now=P15_NOW, generate=forbidden,
                                   fetch_news=forbidden, clock=lambda: P15_NOW)
    assert result['status'] == 'completed' and result['model_call_count'] == 0
    con = db.connect(database, read_only=True)
    try:
        assert con.execute('SELECT COUNT(*) FROM p15_scoring_samples').fetchone() == (3,)
        assert con.execute('SELECT COUNT(*) FROM agent_evaluation_traces').fetchone() == (1,)
    finally:
        con.close()
