"""Reconstruct W3 scope, requests and source lineage without running a producer."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from engine import bitemporal_facts
from engine.lib import db
from engine.lib.provenance import canonical_sha256
from server import p15_scoring_store
from server import p16_filing_client as client
from server import p16_filing_runner as runner
from server import p16_filing_store as store
from sim import nyse

NOW = datetime(2026, 9, 27, 12, tzinfo=timezone.utc)
ACCESSION = "0000320193-26-000001"
MAP_BODY = b"map.json"
MAP_SHA = hashlib.sha256(MAP_BODY).hexdigest()


def _receipt(con, name, at, *, dataset="filing_document", body=None):
    if body is None and dataset == "filing_index":
        body = (f"<html><body><div>Accession Number: {ACCESSION}</div>"
                "<div>Accepted: 2026-09-27 08:01:00</div></body></html>").encode()
    body = name.encode() if body is None else body
    endpoint = ("https://www.sec.gov/files/company_tickers.json" if dataset == "ticker_map"
                else f"https://www.sec.gov/Archives/edgar/data/320193/"
                     f"{ACCESSION.replace('-', '')}/{name}")
    return bitemporal_facts.record_receipt(
        con, source="sec-edgar", dataset=dataset, endpoint=endpoint,
        request={"name": name}, requested_at=at, received_at=at, http_status=200,
        content_type="application/json" if dataset == "ticker_map" else "text/html",
        body=body, license_class="public",
    )["receipt_sha256"]


def _size(con, receipt):
    return con.execute(
        "SELECT response_size_bytes FROM source_response_receipts WHERE receipt_sha256=?",
        [receipt],
    ).fetchone()[0]


def _database(path, securities=("AAPL",)):
    con = db.connect(path)
    store.init_schema(con)
    universe = {"0000320193": {
        "entered_at": (NOW - timedelta(hours=1)).isoformat(),
        "securities": list(securities), "security_tickers": {item: item for item in securities},
        "primary_security_id": securities[0], "selection_sha256": "e" * 64,
    }}
    scan = store.start_scan(
        con, policy_id=store.POLICY_ID, session_date=NOW.date(),
        activation_at=NOW - timedelta(hours=1), started_at=NOW, universe=universe,
        map_sha256=MAP_SHA,
    )
    submissions = {"cik": 320193, "filings": {"recent": {
        "accessionNumber": [ACCESSION], "acceptanceDateTime": ["untrusted"],
        "filingDate": ["2026-09-27"], "form": ["8-K"], "items": ["2.02"],
        "primaryDocument": ["filing.htm"], "reportDate": ["2026-06-30"],
    }}}
    raw = json.dumps(submissions).encode()
    response = runner.p16_filing_sources.SecResponse(
        200, "application/json", {}, raw, NOW, NOW,
        runner.p16_filing_sources.submissions_url(320193), len(raw), True,
    )
    store.commit_cik_success(
        con, scan_id=scan, cik="0000320193", response=response,
        request_payload={"scan_id": scan}, ingested_at=NOW,
    )
    available = NOW + timedelta(minutes=2)
    map_receipt = _receipt(con, "map.json", NOW, dataset="ticker_map", body=MAP_BODY)
    index = _receipt(con, f"{ACCESSION}-index.htm", available, dataset="filing_index")
    primary = _receipt(con, "filing.htm", available)
    store.record_acceptance(
        con, policy_id=store.POLICY_ID, accession=ACCESSION,
        index_receipt_sha256=index, resolved_at=available,
    )
    text = "Item 2.02 Results were above plan."
    source_sha = hashlib.sha256(b"filing.htm").hexdigest()
    normalized_sha = hashlib.sha256(text.encode()).hexdigest()
    evidence = {"source_sha256": source_sha, "filename": "filing.htm",
                "parser_version": "p16-filings-parser-v2", "normalized_sha256": normalized_sha,
                "start": 0, "end": len(text), "text": text}
    evidence["evidence_id"] = canonical_sha256({key: value for key, value in evidence.items()
                                                 if key != "text"})
    components = [
        {"role": "map", "accession": None, "receipt_sha256": map_receipt,
         "received_at": NOW.isoformat(), "ingested_at": NOW.isoformat(),
         "byte_count": _size(con, map_receipt)},
        {"role": "acceptance_index", "accession": ACCESSION, "receipt_sha256": index,
         "received_at": available.isoformat(), "ingested_at": available.isoformat(),
         "byte_count": _size(con, index)},
        {"role": "primary", "accession": ACCESSION, "receipt_sha256": primary,
         "received_at": available.isoformat(), "ingested_at": available.isoformat(),
         "byte_count": _size(con, primary)},
    ]
    bundle = store.record_bundle(
        con, policy_id=store.POLICY_ID, accession=ACCESSION, components=components,
        normalized_payload={"cik": "0000320193", "accession": ACCESSION,
                            "items": ["2.02"], "spans": [evidence], "truncated": False,
                            "documents": [{"filename": "filing.htm",
                                           "normalized_sha256": normalized_sha}]},
        status="primary_only", exhibit_status="absent",
    )
    store.queue_score_work(
        con, policy_id=store.POLICY_ID, accession=ACCESSION,
        security_ids=list(securities), session_date=NOW.date(), queued_at=available,
    )
    con.close()
    return bundle


def _assessment(ticker):
    return {"ticker": ticker, "p_outperform_5": 0.6, "expected_excess_bp_5": 20,
            "expected_excess_bp_10": 30, "action": "watch", "thesis": "Evidence supports upside.",
            "invalidation": "The trend reverses.", "evidence_ids": [], "event_kind": "earnings",
            "guidance_change": "none", "headline_surprise": "unknown",
            "one_off_items": [], "tone": 0.1}


def _scope_history(con, liquidity):
    db.init_schema(con)
    days, current = [], NOW.date() - timedelta(days=1)
    while len(days) < 60:
        if nyse.is_session(current):
            days.append(current)
        current -= timedelta(days=1)
    con.executemany(
        "INSERT INTO universe_snapshot VALUES (?,?,?,?,?,?,?,?)",
        [(NOW.date(), ticker, ticker, "NYSE", False, "test", True, True)
         for ticker in liquidity],
    )
    con.executemany(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume,source,fetched_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        [(ticker, day, 9.0, 11.0, 8.0, 10.0, volume // 10, "fixture",
          (NOW - timedelta(minutes=1)).replace(tzinfo=None))
         for ticker, volume in liquidity.items() for day in days],
    )


def _result(payload, *, drift=False):
    assessment = _assessment(payload["ticker"])
    assessment["evidence_ids"] = payload["allowed_evidence_ids"]
    identity = client.identity()
    request = client.request_payload(payload)
    return client.FilingConnectorResult(
        output={"schema_version": 1, "assessments": [assessment]},
        response_id="response-1", model="wrong" if drift else identity["model"],
        model_version=identity["model_version"], proxy_version=identity["required_proxy_version"],
        proxy_source_sha256=identity["required_proxy_source_sha256"],
        traecli_runtime="traecli 0.210.1",
        upstream_model_family=identity["upstream_model_family"], upstream_request_id="upstream-1",
        model_catalog_entry_sha256=identity["model_catalog_entry_sha256"],
        request_sha256=canonical_sha256(request),
        usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        raw_response_sha256="f" * 64,
    )


def test_readiness_is_derived_from_sec_caller_inventory(monkeypatch):
    assert runner.readiness(environ={})["status"] == "unconfigured"
    configured = {"TRADING_ENGINE_SEC_USER_AGENT": "research test@example.com"}
    inventory = tuple(
        {**item, "activation": "inert"} if item["consumer"] == "p15-events" else item
        for item in runner.DEFAULT_SEC_CALLER_INVENTORY
    )
    monkeypatch.setattr(runner, "SEC_CALLER_INVENTORY", inventory)
    assert runner.readiness(environ=configured)["status"] == "ready"
    monkeypatch.setattr(runner, "SEC_CALLER_INVENTORY", runner.DEFAULT_SEC_CALLER_INVENTORY)
    blocked = runner.readiness(environ=configured)
    assert blocked["status"] == "shared_dispatch_required"
    assert blocked["conflicting_callers"] == ["p15-events"]
    assert {item["path"] for item in runner.sec_caller_inventory()} == {
        "tools/sec_edgar_capture.py", "engine/p16_filing_sources.py", "farm/replay/sources.py",
    }


def test_frozen_scope_uses_only_p15_and_template_liquidity(con, monkeypatch):
    p15_scoring_store.init_schema(con)
    bitemporal_facts.init_schema(con)
    body = {"market_date": NOW.date().isoformat(),
            "candidates": [{"ticker": "GOOG"}, {"ticker": "GOOGL"}]}
    universe = {**body, "bundle_sha256": canonical_sha256(body)}
    run = p15_scoring_store.create_run(
        con, market_date=NOW.date(), universe=universe, context={},
        information_cutoff_at=NOW - timedelta(minutes=2),
        started_at=NOW - timedelta(minutes=2), news_receipts=[],
    )
    p15_scoring_store.complete_run(
        con, run["run_id"], trace_sha256="e" * 64,
        completed_at=NOW - timedelta(minutes=1),
    )
    map_body = json.dumps({
        "0": {"cik_str": 320193, "ticker": "GOOG"},
        "1": {"cik_str": 320193, "ticker": "GOOGL"},
        "2": {"cik_str": 789019, "ticker": "UNRELATED"},
    }).encode()
    map_sha = hashlib.sha256(map_body).hexdigest()
    _receipt(con, "map.json", NOW - timedelta(minutes=3), dataset="ticker_map", body=map_body)
    _scope_history(con, {"GOOG": 10, "GOOGL": 20})
    liquidity_calls = []
    original_liquidity = runner.p16_screen_inputs.security_liquidity_as_known

    def liquidity(connection, tickers, **kwargs):
        liquidity_calls.append(set(tickers))
        return original_liquidity(connection, tickers, **kwargs)

    monkeypatch.setattr(runner.p16_screen_inputs, "security_liquidity_as_known", liquidity)
    result = runner.frozen_scope(
        con, market_date=NOW.date(), scan_started_at=NOW, map_sha256=map_sha,
    )
    assert result["status"] == "ready"
    assert result["universe"]["0000320193"]["primary_security_id"] == "GOOGL"
    assert result["p15"]["run_id"] == run["run_id"]
    assert result["screen"]["status"] == "unavailable"
    assert liquidity_calls[0] == {"GOOG", "GOOGL"}

    store.init_schema(con)
    store.start_scan(
        con, policy_id=store.POLICY_ID, session_date=NOW.date(),
        activation_at=NOW - timedelta(hours=1), started_at=NOW,
        universe=result["universe"], map_sha256=map_sha,
    )
    later = runner.frozen_scope(
        con, market_date=NOW.date(), scan_started_at=NOW + timedelta(minutes=5),
        map_sha256=map_sha,
    )
    assert later["universe"]["0000320193"]["entered_at"] == NOW.isoformat()
    store.start_scan(
        con, policy_id=store.POLICY_ID, session_date=NOW.date(),
        activation_at=NOW - timedelta(hours=1), started_at=NOW + timedelta(minutes=6),
        universe={}, map_sha256=map_sha,
    )
    reentered = runner.frozen_scope(
        con, market_date=NOW.date(), scan_started_at=NOW + timedelta(minutes=7),
        map_sha256=map_sha,
    )
    assert reentered["universe"]["0000320193"]["entered_at"] == (
        NOW + timedelta(minutes=7)
    ).isoformat()

    with pytest.raises(runner.FilingRunError, match="security master"):
        runner.frozen_scope(
            con, market_date=NOW.date(), scan_started_at=NOW, map_sha256=map_sha,
            aliases={"GOOG": "MSFT"},
        )
    stale = runner.frozen_scope(
        con, market_date=NOW.date(), scan_started_at=NOW + timedelta(days=8),
        map_sha256=map_sha,
    )
    assert stale["status"] == "map_stale"
    con.execute(
        "UPDATE source_response_receipts SET response_body=? WHERE response_sha256=?",
        [b"tampered", map_sha],
    )
    with pytest.raises(runner.FilingRunError, match="identity"):
        runner.frozen_scope(
            con, market_date=NOW.date(), scan_started_at=NOW, map_sha256=map_sha,
        )

    with pytest.raises(runner.FilingRunError, match="timezone"):
        runner.frozen_scope(
            con, market_date=NOW.date(), scan_started_at=NOW.replace(tzinfo=None),
            map_sha256=map_sha,
        )


def test_p15_snapshot_normalizes_duckdb_host_local_timestamp(con):
    con.execute("SET TimeZone='Asia/Singapore'")
    p15_scoring_store.init_schema(con)
    body = {"market_date": NOW.date().isoformat(), "candidates": [{"ticker": "AAPL"}]}
    universe = {**body, "bundle_sha256": canonical_sha256(body)}
    run = p15_scoring_store.create_run(
        con, market_date=NOW.date(), universe=universe, context={},
        information_cutoff_at=NOW - timedelta(minutes=2),
        started_at=NOW - timedelta(minutes=2), news_receipts=[],
    )
    p15_scoring_store.complete_run(
        con, run["run_id"], trace_sha256="e" * 64,
        completed_at=NOW - timedelta(minutes=1),
    )
    snapshot = runner._p15_snapshot(con, NOW)
    assert snapshot is not None
    assert snapshot["completed_at"] == (NOW - timedelta(minutes=1)).isoformat()


def test_reconstruct_model_request_and_verify_its_identity(tmp_path):
    database = tmp_path / "filing.duckdb"
    bundle = _database(database)
    cutoff = NOW + timedelta(minutes=3)
    with db.connect(database, read_only=True) as con:
        work_id, = con.execute(
            "SELECT work_id FROM p16_filing_work_events WHERE work_kind='score' AND status='queued'"
        ).fetchone()
        work = runner._work(con, work_id)
        payload = runner.build_input(con, work, cutoff_at=cutoff)
        assert payload["source_bundle_sha256"] == bundle
        assert payload["call_id"] == work_id
        assert payload["information_cutoff_at"] == cutoff.isoformat()
        assert payload["evidence"][0]["text"] == "Item 2.02 Results were above plan."
        request = client.request_payload(payload)
        assert json.loads(request["input"]) == payload
        result = _result(payload)
        runner._validate_identity(result, request)
        with pytest.raises(runner.FilingRunError, match="identity differs"):
            runner._validate_identity(_result(payload, drift=True), request)
        with pytest.raises(runner.FilingRunError, match="identity differs"):
            runner._validate_identity(result, {**request, "input": "{}"})
        with pytest.raises(runner.FilingRunError, match="timezone"):
            runner.build_input(con, work, cutoff_at=cutoff.replace(tzinfo=None))


@pytest.mark.parametrize("target", [
    "normalized", "evidence", "components", "scope", "accession", "response", "receipt",
    "receipt_metadata",
])
def test_build_input_rejects_tampered_retained_lineage(tmp_path, target):
    database = tmp_path / f"{target}.duckdb"
    _database(database)
    con = db.connect(database)
    if target in {"normalized", "evidence"}:
        value = json.loads(con.execute(
            "SELECT normalized_json FROM p16_filing_bundles"
        ).fetchone()[0])
        if target == "normalized":
            value["spans"][0]["text"] += " altered"
        else:
            value["spans"][0]["evidence_id"] = "0" * 64
        con.execute("UPDATE p16_filing_bundles SET normalized_json=?", [json.dumps(value)])
    elif target == "components":
        value = json.loads(con.execute(
            "SELECT components_json FROM p16_filing_bundles"
        ).fetchone()[0])
        value[0]["byte_count"] += 1
        con.execute("UPDATE p16_filing_bundles SET components_json=?", [json.dumps(value)])
    elif target == "scope":
        value = json.loads(con.execute("SELECT universe_json FROM p16_filing_scans").fetchone()[0])
        value["0000320193"]["security_tickers"]["AAPL"] = "MSFT"
        con.execute("UPDATE p16_filing_scans SET universe_json=?", [json.dumps(value)])
    elif target == "accession":
        con.execute("UPDATE p16_filing_accessions SET primary_security_id='MSFT'")
    elif target == "response":
        con.execute("UPDATE p16_filing_cik_responses SET accessions_json='[]'")
    elif target == "receipt":
        receipt = con.execute("SELECT receipt_sha256 FROM p16_filing_cik_responses").fetchone()[0]
        con.execute(
            "UPDATE source_response_receipts SET response_body=? WHERE receipt_sha256=?",
            [b"tampered", receipt],
        )
    else:
        receipt = con.execute("SELECT receipt_sha256 FROM p16_filing_cik_responses").fetchone()[0]
        con.execute(
            "UPDATE source_response_receipts SET content_type='text/plain' WHERE receipt_sha256=?",
            [receipt],
        )
    work_id = con.execute(
        "SELECT work_id FROM p16_filing_work_events WHERE status='queued' AND work_kind='score'"
    ).fetchone()[0]
    with pytest.raises(runner.FilingRunError, match="identity|lineage"):
        runner.build_input(con, runner._work(con, work_id), cutoff_at=NOW + timedelta(minutes=3))
    con.close()
