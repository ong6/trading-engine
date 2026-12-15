"""Tests for provider-agnostic agent strategy decoupling, policy switchboard, and P15 fixes."""
from __future__ import annotations

import json
import threading
from datetime import date, datetime, timezone

import pytest

from engine.lib import db
from engine.lib.provenance import canonical_sha256
from server import agent_backend, agent_model_client, p15_scoring_runner, schedule_contract
from sim.strategies import REGISTRY, PortfolioView, get_strategy
from sim.strategies import agent_scored as agent_scored_mod
from tests.conftest import SESSIONS, insert_bars
from tests.test_p15_scoring import P15_NOW, _p15_database
from tools import install_automation, ops_digest, publish_snapshot


def test_agent_backend_registry_and_null_backend():
    assert "trae_proxy" in agent_backend.list_backends()
    assert "disabled" in agent_backend.list_backends()
    null = agent_backend.get_backend("disabled")
    assert null.health()["ok"] is False
    assert null.health()["status"] == "disabled"
    with pytest.raises(agent_backend.BackendError):
        null.generate_json({"x": 1}, role="p15_scoring")

    class CustomFlow:
        name = "custom_flow"

        def health(self):
            return {"ok": True, "backend": self.name}

        def generate_json(self, input_payload, *, role):
            return agent_backend.BackendResult(
                output={"role": role, "echo": input_payload},
                backend=self.name,
                model="custom-v1",
                request_sha256=canonical_sha256(input_payload),
                response_id="resp-custom-1",
                usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                provider_meta={"workflow": "multi-agent"},
            )

    agent_backend.register_backend("custom_flow", CustomFlow)
    try:
        backend = agent_backend.get_backend("custom_flow")
        res = backend.generate_json({"ticker": "AAA"}, role="p15_scoring")
        assert res.backend == "custom_flow"
        assert res.provider_meta == {"workflow": "multi-agent"}
        assert res.output["role"] == "p15_scoring"
    finally:
        agent_backend._REGISTRY.pop("custom_flow", None)


def test_trae_proxy_backend_wraps_connector_result(monkeypatch):
    sample = agent_model_client.ConnectorResult(
        output={"schema_version": 1, "assessments": []},
        response_id="resp-1",
        model="GPT-6.1-Sol:max",
        model_version="unversioned-catalog-alias",
        proxy_version="0.7",
        proxy_source_sha256="a" * 64,
        traecli_runtime="traex 0.210.1",
        upstream_model_family="gpt-6.1-sol",
        upstream_request_id="up-1",
        model_catalog_entry_sha256="b" * 64,
        request_sha256="c" * 64,
        usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
    )
    monkeypatch.setitem(agent_backend._TRAE_ROLE_GENERATORS, "p15_scoring", lambda _p: sample)
    res = agent_backend.get_backend("trae_proxy").generate_json({"x": 1}, role="p15_scoring")
    assert res.backend == "trae_proxy"
    assert res.model == "GPT-6.1-Sol:max"
    assert res.provider_meta["runtime"] == "traex 0.210.1"
    assert res.provider_meta["upstream_model_family"] == "gpt-6.1-sol"


def test_agent_scored_strategy_filters_trend_and_fails_soft(con, tmp_path):
    agent_scored_mod.register()
    assert "agent_scored" in REGISTRY
    dates = SESSIONS[:10]
    for ticker, price in (("SPY", 500.0), ("MOVER1", 50.0), ("TREND1", 40.0), ("FUT1", 30.0)):
        insert_bars(con, ticker, dates, open_=price, close=price, high=price + 1, low=price - 1)
    as_of = dates[-1]
    signal_file = tmp_path / "signals.json"
    signal_file.write_text(json.dumps({
        "signals": [
            {"as_of": as_of.isoformat(), "ticker": "MOVER1", "score": 120.0,
             "action": "buy_candidate", "stratum": "mover", "tradeable": True},
            {"as_of": as_of.isoformat(), "ticker": "TREND1", "score": 300.0,
             "action": "buy_candidate", "stratum": "trend", "tradeable": True},
            {"as_of": date(2099, 1, 1).isoformat(), "ticker": "FUT1", "score": 500.0,
             "action": "buy_candidate", "stratum": "mover", "tradeable": True},
        ]
    }))
    strategy = get_strategy("agent_scored")
    pf = PortfolioView(
        id="agent_test",
        params={"signal_file": str(signal_file), "fallback_ticker": "SPY", "max_weight": 0.25},
        cash=10_000.0,
        positions={},
        equity=10_000.0,
    )
    orders = strategy.generate_orders(con, pf, as_of)
    tickers = {o.ticker for o in orders if o.side == "buy"}
    assert "MOVER1" in tickers
    assert "TREND1" not in tickers
    assert "FUT1" not in tickers
    assert "SPY" in tickers  # remaining weight parked in fallback sleeve

    # Fail-soft when backend/signal feed is absent: parks cleanly in fallback_ticker.
    missing_pf = PortfolioView(
        id="agent_test",
        params={"signal_file": str(tmp_path / "missing.json"), "fallback_ticker": "SPY"},
        cash=10_000.0,
        positions={},
        equity=10_000.0,
    )
    fallback_orders = strategy.generate_orders(con, missing_pf, as_of)
    assert [(o.ticker, o.side) for o in fallback_orders] == [("SPY", "buy")]


def test_agent_strategy_policy_controls_manifest_and_optional_gateway(tmp_path):
    policy_path = tmp_path / "agent-strategy-policy.json"
    policy_path.write_text(json.dumps({
        "schema_version": 1,
        "gateway_required": False,
        "strategies": {
            "p15_scoring": False,
            "p15_preopen": False,
            "p15_events": False,
            "daily_opportunity": False,
            "hourly_opportunity": False,
            "four_hour_opportunity": False,
            "agent_shadow": False,
        },
    }))
    repo_root = tmp_path / "repo"
    (repo_root / "server").mkdir(parents=True)
    (repo_root / "server" / "agent-strategy-policy.json").write_text(policy_path.read_text())
    assert schedule_contract.gateway_required(repo_root) is False
    assert len(schedule_contract.paused_agent_strategy_timers(repo_root)) == 7

    # Default repo policy pauses the 4 low-signal timers while keeping P15 active.
    default_paused = schedule_contract.paused_agent_strategy_timers()
    assert {
        "trading-engine-daily-opportunity.timer",
        "trading-engine-hourly-opportunity.timer",
        "trading-engine-four-hour-opportunity.timer",
        "trading-engine-agent-shadow.timer",
    } <= default_paused
    assert "trading-engine-p15-scoring.timer" not in default_paused
    assert default_paused <= install_automation.PAUSED_UNITS

    # When gateway is optional, an unreachable proxy produces an optional report
    # that does not add gateway findings or fail core ops.
    report = ops_digest.gateway(
        lambda _url, _timeout: (503, 1, b""),
        lambda _cmd, _timeout: "",
        repo_root=repo_root,
    )
    assert report["optional"] is True
    assert report["status"] == "fail"
    findings = ops_digest.findings({
        "runs": [], "stages": [], "signals": {}, "probes": [], "work": [],
        "contract": None, "gateway": report, "failed_runs": 0,
    })
    assert all(f["source"] != "gateway" for f in findings)


def test_p15_context_allows_spy_benchmark_candidate_citation():
    spy_eid = "1" * 64
    sg_eid = "2" * 64
    market_eid = "3" * 64
    bundle = {
        "market_date": "2026-12-14",
        "market": {"evidence_id": market_eid, "regime": "risk_off"},
        "candidates": [
            {"ticker": "SG", "held": True, "evidence_id": sg_eid},
            {"ticker": "SPY", "held": True, "evidence_id": spy_eid},
        ],
    }
    context, allowed = p15_scoring_runner._context(
        bundle, {"status": "available", "observations": []}, P15_NOW,
    )
    assert spy_eid in allowed["SG"]
    output = {
        "schema_version": 1,
        "assessments": [
            {
                "ticker": "SG",
                "p_outperform_5": 0.35,
                "expected_excess_bp_5": -110,
                "expected_excess_bp_10": -150,
                "action": "exit",
                "thesis": "Negative relative drift against benchmark.",
                "invalidation": "Sustained break above resistance.",
                "evidence_ids": [sg_eid, spy_eid],
            },
            {
                "ticker": "SPY",
                "p_outperform_5": 0.5,
                "expected_excess_bp_5": 0,
                "expected_excess_bp_10": 0,
                "action": "ignore",
                "thesis": "Benchmark sleeve.",
                "invalidation": "N/A.",
                "evidence_ids": [spy_eid],
            },
        ],
    }
    parsed = p15_scoring_runner._validate_output(output, context["candidates"], allowed)
    assert parsed["SG"]["action"] == "exit"
    assert parsed["SG"]["expected_excess_bp_5"] == -110.0


def test_p15_scoring_supports_bounded_parallel_chunks(tmp_path):
    database = tmp_path / "market.duckdb"
    _p15_database(database)
    # Build two chunks (> CHUNK_SIZE=10) by adding 11 candidates directly to context.
    con = db.connect(database)
    p15_scoring_runner.store.init_schema(con)
    candidates = [
        {"ticker": f"T{i:02d}", "held": False, "evidence_id": f"{i:064x}"}
        for i in range(12)
    ]
    bundle = {
        "market_date": "2026-09-21",
        "bundle_sha256": canonical_sha256(candidates),
        "market": {"evidence_id": "f" * 64, "regime": "risk_on"},
        "candidates": candidates,
    }
    context, allowed = p15_scoring_runner._context(
        bundle, {"status": "available", "observations": []}, P15_NOW,
    )
    context.update(information_cutoff_at=P15_NOW.isoformat(), news_receipts=[])
    created = p15_scoring_runner.store.create_run(
        con, market_date=date(2026, 9, 21), universe=bundle, context=context,
        information_cutoff_at=P15_NOW, started_at=P15_NOW, news_receipts=[],
    )
    con.close()

    thread_ids: set[int] = set()
    barrier = threading.Barrier(2, timeout=5)

    def generate(payload):
        thread_ids.add(threading.get_ident())
        if payload["sample_index"] == 0:
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
        req = agent_model_client.p15_scoring_request_payload(payload)
        identity = agent_model_client.identity(role="p15_scoring")
        return agent_model_client.ConnectorResult(
            output={
                "schema_version": 1,
                "assessments": [{
                    "ticker": c["ticker"], "p_outperform_5": 0.55,
                    "expected_excess_bp_5": 40, "expected_excess_bp_10": 60,
                    "action": "buy_candidate", "thesis": "Valid thesis.",
                    "invalidation": "Invalidation.", "evidence_ids": [c["evidence_id"]],
                } for c in payload["candidates"]],
            },
            response_id=f"r-{payload['chunk_index']}-{payload['sample_index']}",
            model=identity["model"],
            model_version=identity["model_version"],
            proxy_version=identity["required_proxy_version"],
            proxy_source_sha256=identity["required_proxy_source_sha256"],
            traecli_runtime="traecli 0.210.1",
            upstream_model_family=agent_model_client.UPSTREAM_MODEL_FAMILY,
            upstream_request_id=f"u-{payload['chunk_index']}-{payload['sample_index']}",
            model_catalog_entry_sha256=identity["model_catalog_entry_sha256"],
            request_sha256=canonical_sha256(req),
            usage={"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
        )

    aggregates, calls, exceeded = p15_scoring_runner._score_chunks(
        database, bundle, context, allowed, P15_NOW, created["run_id"],
        datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc),
        generate, lambda: P15_NOW, 1e18, max_workers=2,
    )
    assert not exceeded
    assert calls == 6
    assert len(thread_ids) == 2
    assert [item["ticker"] for item in aggregates] == [c["ticker"] for c in candidates]
    assert all(item["scoring_status"] == "available" for item in aggregates)


def test_publish_snapshot_blob_slicing_bounds():
    blob_spec = {"columns": [{"name": "id", "type": "BIGINT"}, {"name": "body", "type": "BLOB"}]}
    plain_spec = {"columns": [{"name": "id", "type": "BIGINT"}, {"name": "v", "type": "DOUBLE"}]}
    assert publish_snapshot._has_blob_column(blob_spec) is True
    assert publish_snapshot._has_blob_column(plain_spec) is False
    assert publish_snapshot._APPEND_VERIFY_BLOB_SLICE_THRESHOLD < (
        publish_snapshot._APPEND_VERIFY_SLICE_THRESHOLD
    )
    assert publish_snapshot._APPEND_VERIFY_BLOB_MAX_WORKERS <= 2
