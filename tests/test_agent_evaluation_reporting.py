"""Canonical paired agent scoring and contamination diagnostics."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from engine.lib import db
from engine.lib.provenance import canonical_sha256
from engine.p16_features import exposure_snapshot, session_dates
from farm.agent_evaluation_analysis import contamination_diagnostics, expected_windows
from farm.p16_eval_inputs import load_origin
from farm.p16_factors import evaluate_origin
from server import (
    agent_evaluation,
    agent_evaluation_reporting,
    agent_model_client,
    daily_opportunity_store,
    p15_price_fetch_attempts,
    p15_scoring_runner,
    p15_scoring_store,
)
from sim import p15_books
from tests.conftest import insert_bars
from tests.test_p15_books import _activate
from tests.test_p15_event_runner import (
    _next_bar_label_for_validation as _event_label_for_validation,
)
from tools import p15_evidence_validation

NOW = datetime(2026, 9, 30, 12, tzinfo=timezone.utc)


def _trace(policy: str, action: str, confidence: float) -> dict:
    cadence = agent_evaluation.POLICIES[policy]
    return {
        "window_id": f"{policy}:window", "policy_id": policy, "cadence": cadence,
        "prompt_role": "test", "market_date": date(2026, 9, 1),
        "observed_at": NOW, "completed_at": NOW, "information_cutoff_at": NOW,
        "source_kind": "test", "source_identifier": policy,
        "source_refs": [{"kind": "test", "sha256": "a" * 64}],
        "input_payload": {"same": True}, "output_payload": {"action": action},
        "request_sha256": "b" * 64, "response_id": f"response-{policy}",
        "model": "test", "model_version": "v1",
        "instructions_sha256": "c" * 64, "toolset_sha256": "d" * 64,
        "model_catalog_entry_sha256": "e" * 64, "proxy_source_sha256": "f" * 64,
        "traecli_runtime": "test", "upstream_model_family": "test",
        "upstream_request_id": f"upstream-{policy}", "latency_ms": 100.0,
        "usage": {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10},
        "terminal_status": "completed", "execution_authority": "none",
        "decisions": [{"ticker": "SPY", "decision": "swing", "action": action,
                       "horizon_sessions": 5, "confidence": confidence}],
    }


def _label(con, policy: str, asset_return: float, prefix: str = "9" * 64) -> None:
    decision_id = con.execute(
        "SELECT d.id FROM agent_evaluation_decisions d JOIN agent_evaluation_traces t "
        "ON t.id=d.trace_id WHERE t.policy_id=?", [policy],
    ).fetchone()[0]
    label_id = con.execute(
        "SELECT COALESCE(MAX(id),0)+1 FROM agent_evaluation_labels"
    ).fetchone()[0]
    con.execute(
        "INSERT INTO agent_evaluation_labels "
        "(id,schema_version,decision_id,horizon_sessions,entry_date,exit_date,entry_open,"
        "exit_close,asset_return,spy_return,excess_return,maximum_adverse_excursion,"
        "maximum_favorable_excursion,price_prefix_sha256,labeled_at,label_sha256,"
        "round_trip_cost_bps,net_return,net_excess_return) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [label_id, 1, decision_id, 5, date(2026, 9, 2), date(2026, 9, 8),
         100.0, 100 * (1 + asset_return), asset_return, 0.01, asset_return - 0.01,
         -0.02, 0.04, prefix, NOW, f"{label_id:064x}", 20.0, asset_return,
         asset_return - 0.01],
    )
    label_v2_id = con.execute(
        "SELECT COALESCE(MAX(id),0)+1 FROM agent_evaluation_labels_v2"
    ).fetchone()[0]
    con.execute(
        "INSERT INTO agent_evaluation_labels_v2 VALUES ("
        + ",".join("?" for _ in range(22))
        + ")",
        [label_v2_id, 1, decision_id, 5, "common_entry", date(2026, 9, 2),
         date(2026, 9, 8), 100.0, 100 * (1 + asset_return), asset_return, 0.01,
         asset_return - 0.01, -0.02, 0.04, prefix, "complete", NOW,
         canonical_sha256({"schema_version": 1, "decision_id": decision_id,
                           "horizon_sessions": 5, "label_basis": "common_entry",
                           "entry_date": "2026-09-02", "exit_date": "2026-09-08",
                           "entry_open": 100.0, "exit_close": 100 * (1 + asset_return),
                           "asset_return": asset_return, "spy_return": 0.01,
                           "excess_return": asset_return - 0.01,
                           "maximum_adverse_excursion": -0.02,
                           "maximum_favorable_excursion": 0.04,
                           "price_prefix_sha256": prefix, "missing_bar_status": "complete",
                           "round_trip_cost_bps": 20.0, "net_return": asset_return,
                           "net_excess_return": asset_return - 0.01}),
         20.0, asset_return, asset_return - 0.01, None],
    )


def _schema2_common_label(
    con, *, labeled_at: datetime = datetime(2026, 9, 29, 2, 1, tzinfo=timezone.utc),
) -> int:
    db.init_schema(con)
    agent_evaluation.init_schema(con)
    trace = _trace("nightly_opportunity_tool_v1", "buy", 0.7)
    trace["decisions"][0]["ticker"] = "FAST"
    result = agent_evaluation.record_trace(con, trace)
    sessions = [date(2026, 9, 28)]
    insert_bars(con, "SPY", sessions, open_=100, close=101, high=102, low=99)
    insert_bars(con, "FAST", sessions, open_=50, close=51, high=52, low=49)
    con.execute(
        "UPDATE prices SET fetched_at=?",
        [(labeled_at - timedelta(hours=1)).replace(tzinfo=None)],
    )
    outcome = agent_evaluation._label_outcome(con, "FAST", sessions, labeled_at)
    decision_id = con.execute(
        "SELECT id FROM agent_evaluation_decisions WHERE trace_id=?", [result["trace_id"]]
    ).fetchone()[0]
    assert agent_evaluation._insert_v2_label(
        con, decision_id, 1, outcome, labeled_at,
    )
    return int(con.execute(
        "SELECT id FROM agent_evaluation_labels_v2 WHERE decision_id=?", [decision_id]
    ).fetchone()[0])


def _validate_common(con, generated_at: datetime = NOW) -> dict:
    return p15_evidence_validation.validate_common_labels(
        con, generated_at, agent_evaluation.EvaluationError,
        agent_evaluation._label_outcome,
    )


def test_common_label_refetch_with_identical_values_remains_verified(con):
    _schema2_common_label(con)
    con.execute("UPDATE prices SET fetched_at=?", [NOW.replace(tzinfo=None)])

    assert _validate_common(con) == p15_evidence_validation.revision_status()


def test_common_label_changed_refetch_is_reported_but_valid(con):
    label_id = _schema2_common_label(con)
    con.execute(
        "UPDATE prices SET close=52,fetched_at=? WHERE ticker='FAST'",
        [NOW.replace(tzinfo=None)],
    )

    expected = {
        **p15_evidence_validation.revision_status(), "labels_source_revised": 1,
        "labels_source_revised_ids": [label_id],
    }
    assert _validate_common(con) == expected
    report = agent_evaluation_reporting.build_report(con, generated_at=NOW)
    assert {key: report[key] for key in expected} == expected
    assert report["labels_source_unverifiable"] == 0
    assert report["labels_source_unverifiable_ids"] == []
    assert {key: agent_evaluation.status(con)[key] for key in expected} == expected
    markdown = agent_evaluation_reporting.p15_markdown(report)
    assert f"Source-revised labels: 1 (ids: [{label_id}])" in markdown
    assert "Source-unverifiable labels: 0 (ids: [])" in markdown


def test_common_label_settled_bar_noise_is_immaterial_and_visible(con):
    label_id = _schema2_common_label(con)
    con.execute("UPDATE prices SET open=50.004,high=52.005 WHERE ticker='FAST'")

    expected = {
        "labels_source_revised": 0, "labels_source_revised_ids": [],
        "labels_source_revised_immaterial": 1,
        "labels_source_revised_immaterial_ids": [label_id],
    }
    assert _validate_common(con) == expected
    report = agent_evaluation_reporting.build_report(con, generated_at=NOW)
    assert {key: report[key] for key in expected} == expected
    markdown = agent_evaluation_reporting.p15_markdown(report)
    assert "Source-revised labels: 0 (ids: [])" in markdown
    assert "Immaterial source revisions: 1" in markdown


@pytest.mark.parametrize("assignment,ticker", [
    ("open=50.2", "FAST"), ("close=51.2", "FAST"), ("high=52.2", "FAST"),
    ("low=48.8", "FAST"), ("close=101.2", "SPY"),
    # The asset hash is blind to SPY; scaling both prices (a split) keeps the return.
    ("open=open/2,high=high/2,low=low/2,close=close/2", "FAST"),
])
def test_common_label_material_revision_stays_flagged(con, assignment, ticker):
    label_id = _schema2_common_label(con)
    con.execute(f"UPDATE prices SET {assignment} WHERE ticker=?", [ticker])

    status = _validate_common(con)

    assert status["labels_source_revised_ids"] == [label_id]
    assert status["labels_source_revised_immaterial"] == 0


def test_common_label_one_cent_on_a_cheap_name_is_material_through_its_return():
    stored = {"entry_date": date(2026, 9, 28), "exit_date": date(2026, 9, 28),
              "missing_bar_status": "complete", "entry_open": 3.0, "exit_close": 3.0,
              "spy_return": 0.0, "net_excess_return": 0.0}
    current = {**stored, "exit_close": 3.009, "net_excess_return": 0.003}
    assert not p15_evidence_validation.material_revision(stored, stored)
    assert p15_evidence_validation.material_revision(stored, current)


def test_common_label_changed_session_set_still_fails(con):
    _schema2_common_label(con)
    con.execute("DELETE FROM prices WHERE ticker='SPY'")

    with pytest.raises(agent_evaluation.EvaluationError, match="label evidence differs"):
        _validate_common(con)


def test_common_label_tampered_body_still_fails(con):
    _schema2_common_label(con)
    con.execute("UPDATE agent_evaluation_labels_v2 SET net_return=-9")

    with pytest.raises(agent_evaluation.EvaluationError, match="common-entry label evidence"):
        _validate_common(con)


def test_common_label_before_exit_close_still_fails(con):
    _schema2_common_label(con)
    # Construct the inconsistent stored timestamps directly; the writer refuses them.
    con.execute("UPDATE agent_evaluation_labels_v2 SET labeled_at=TIMESTAMP '2026-09-28 18:00'")
    con.execute("UPDATE prices SET fetched_at=TIMESTAMP '2026-09-28 17:00'")

    with pytest.raises(agent_evaluation.EvaluationError, match="common-entry label evidence"):
        _validate_common(con)


def test_common_label_session_calendar_mismatch_still_fails(con):
    _schema2_common_label(con)
    con.execute("DELETE FROM prices WHERE ticker='SPY'")

    with pytest.raises(agent_evaluation.EvaluationError, match="common-entry label evidence"):
        _validate_common(con)


def _book_runtime_status_pair(con, *, intent_status: str, order_status: str) -> None:
    agent_evaluation.init_schema(con)
    p15_books.initialize_books(con, date(2026, 9, 24), initialized_at=NOW)
    con.execute(
        "INSERT INTO p15_order_intents VALUES "
        "(1,NULL,?,'AAA','buy',2,DATE '2026-09-29','entry',1,100,1,99,?,NULL,7,?)",
        [p15_books.BOOK_IDS[0], intent_status, NOW],
    )
    con.execute(
        "INSERT INTO sim_orders VALUES "
        "(7,?,'AAA','buy',2,DATE '2026-09-29',?,NULL)",
        [p15_books.BOOK_IDS[0], order_status],
    )


def test_book_runtime_accepts_filled_intent_with_p15_filled_order(con):
    _book_runtime_status_pair(
        con, intent_status="filled", order_status=p15_books.SIM_FILLED_STATUS,
    )

    agent_evaluation.validate_p15_evidence(con, generated_at=NOW)


def test_book_runtime_rejects_genuinely_different_status(con):
    _book_runtime_status_pair(
        con, intent_status="rejected", order_status=p15_books.SIM_FILLED_STATUS,
    )

    with pytest.raises(agent_evaluation.EvaluationError, match="book runtime evidence differs"):
        agent_evaluation.validate_p15_evidence(con, generated_at=NOW)


def _book_runtime_quantity_pair(
    con, *, ticker: str, role: str, intent_qty: float, executed_qty: float,
) -> None:
    agent_evaluation.init_schema(con)
    p15_books.initialize_books(con, date(2026, 9, 24), initialized_at=NOW)
    book_id = p15_books.BOOK_IDS[0]
    con.execute(
        "INSERT INTO p15_order_intents VALUES "
        "(1,NULL,?,?, 'buy',?,DATE '2026-09-29',?,99,100,NULL,NULL,"
        "'filled',NULL,7,?)",
        [book_id, ticker, intent_qty, role, NOW],
    )
    con.execute(
        "INSERT INTO sim_orders VALUES "
        "(7,?,?, 'buy',?,DATE '2026-09-29',?,NULL)",
        [book_id, ticker, executed_qty, p15_books.SIM_FILLED_STATUS],
    )
    con.execute(
        "INSERT INTO sim_fills VALUES "
        "(7,?,?, 'buy',?,DATE '2026-09-30',3000,3000,0,0)",
        [book_id, ticker, executed_qty],
    )
    con.execute(
        "INSERT INTO p15_book_fills VALUES "
        "(1,7,?,?, 'buy',?,DATE '2026-09-30',3000,3000,0,0,"
        "'baseline_v1',100000000,0,0,0)",
        [book_id, ticker, executed_qty],
    )


def test_book_runtime_accepts_cash_resized_spy_reinvestment(con):
    _book_runtime_quantity_pair(
        con, ticker="SPY", role="spy_reinvest", intent_qty=2, executed_qty=3,
    )

    agent_evaluation.validate_p15_evidence(con, generated_at=NOW)


def test_book_runtime_rejects_other_intent_fill_quantity_mismatch(con):
    _book_runtime_quantity_pair(
        con, ticker="AAA", role="entry", intent_qty=2, executed_qty=3,
    )

    with pytest.raises(agent_evaluation.EvaluationError, match="book runtime evidence differs"):
        agent_evaluation.validate_p15_evidence(con, generated_at=NOW)


def test_book_runtime_rejects_spy_resize_that_does_not_match_cash_rule(con):
    _book_runtime_quantity_pair(
        con, ticker="SPY", role="spy_reinvest", intent_qty=2, executed_qty=4,
    )

    with pytest.raises(agent_evaluation.EvaluationError, match="book runtime evidence differs"):
        agent_evaluation.validate_p15_evidence(con, generated_at=NOW)


def _mark_book_window(con, book_id: str, market_date: date) -> None:
    p15_books._mark_exact(con, book_id, market_date, NOW)


def _insert_nightly_equity(con, book_id: str, market_date: date) -> None:
    con.execute(
        "INSERT INTO sim_equity VALUES (?,?,?,?,0)",
        [book_id, market_date, p15_books.INITIAL_CASH, p15_books.INITIAL_CASH],
    )


def test_latest_nightly_book_equity_is_pending_until_window_is_written(con):
    _activate(con, date(2026, 9, 30))
    for book_id in p15_books.BOOK_IDS:
        _mark_book_window(con, book_id, date(2026, 10, 1))
        _insert_nightly_equity(con, book_id, date(2026, 10, 2))

    assert p15_evidence_validation.validate_book_links(
        con, agent_evaluation.EvaluationError,
    ) == {
        "book_windows_pending": 1,
        "book_windows_pending_dates": ["2026-10-02"],
    }


def test_missing_book_window_before_latest_processed_date_still_fails(con):
    _activate(con, date(2026, 9, 30))
    book_id = p15_books.BOOK_IDS[0]
    _insert_nightly_equity(con, book_id, date(2026, 10, 1))
    _mark_book_window(con, book_id, date(2026, 10, 2))

    with pytest.raises(agent_evaluation.EvaluationError, match="book evidence has orphan rows"):
        p15_evidence_validation.validate_book_links(con, agent_evaluation.EvaluationError)


def test_more_than_one_pending_book_window_date_fails(con):
    _activate(con, date(2026, 9, 29))
    first, second = p15_books.BOOK_IDS[:2]
    _mark_book_window(con, first, date(2026, 9, 30))
    _mark_book_window(con, second, date(2026, 9, 30))
    _insert_nightly_equity(con, first, date(2026, 10, 1))
    _insert_nightly_equity(con, second, date(2026, 10, 2))

    with pytest.raises(agent_evaluation.EvaluationError, match="book evidence has orphan rows"):
        p15_evidence_validation.validate_book_links(con, agent_evaluation.EvaluationError)


def test_completed_latest_book_window_clears_pending_status(con):
    _activate(con, date(2026, 9, 30))
    book_id = p15_books.BOOK_IDS[0]
    _mark_book_window(con, book_id, date(2026, 10, 1))
    _insert_nightly_equity(con, book_id, date(2026, 10, 2))
    _mark_book_window(con, book_id, date(2026, 10, 2))

    assert p15_evidence_validation.validate_book_links(
        con, agent_evaluation.EvaluationError,
    ) == {"book_windows_pending": 0, "book_windows_pending_dates": []}


def test_public_report_hashes_runtime_identity_but_retains_private_literal(con):
    private_runtime = "private runtime identity"
    agent_evaluation.init_schema(con)
    trace = _trace("nightly_opportunity_tool_v1", "none", 0.0)
    trace["traecli_runtime"] = private_runtime
    agent_evaluation.record_trace(con, trace)

    report = agent_evaluation_reporting.build_report(con, generated_at=NOW)
    version = report["trial_count_register"]["versions"][0]

    assert private_runtime not in json.dumps(report)
    assert version["identity"][6] == canonical_sha256(private_runtime)
    assert con.execute(
        "SELECT traecli_runtime FROM agent_evaluation_traces"
    ).fetchone() == (private_runtime,)


def _p15_trace_with_label(con):
    agent_evaluation.init_schema(con)
    candidate = {
        "ticker": "AAA", "stratum": "mover", "baseline_rank": 1,
        "baseline_score": 1, "evidence_id": "a" * 64,
    }
    bundle_body = {"market_date": "2026-09-01", "candidates": [candidate]}
    bundle = {**bundle_body, "bundle_sha256": canonical_sha256(bundle_body)}
    assessment = {
        **candidate, "scoring_status": "available",
        "p_outperform_5": 0.6, "expected_excess_bp_5": 50.0,
        "expected_excess_bp_10": 75.0, "baseline_score": 1,
        "action": "buy_candidate", "thesis": "test", "invalidation": "test",
        "evidence_ids": ["a" * 64],
    }
    context = {"news_receipts": [], "candidates": [candidate],
               "information_cutoff_at": NOW.isoformat()}
    p15_scoring_store.init_schema(con)
    run = p15_scoring_store.create_run(
        con, market_date=date(2026, 9, 1), universe=bundle, context=context,
        information_cutoff_at=NOW, started_at=NOW, news_receipts=[],
    )
    for sample_index in range(3):
        seed = p15_scoring_runner._seed("2026-09-01", 0, sample_index)
        sample_input = {"chunk_index": 0, "sample_index": sample_index,
                        "permutation_seed": seed,
                        "candidates": [candidate]}
        request = agent_model_client.p15_scoring_request_payload(sample_input)
        sample = p15_scoring_store.start_sample(
            con, run_id=run["run_id"], chunk_index=0, sample_index=sample_index,
            permutation_seed=seed, ticker_order=["AAA"],
            request_payload=request, started_at=NOW,
        )
        p15_scoring_store.fail_sample(
            con, sample["sample_id"], reason="test", completed_at=NOW,
        )
    trace = p15_scoring_runner._trace(
        run["run_id"], bundle, context, [assessment],
        p15_scoring_runner._stored_samples(con, run["run_id"]), NOW, NOW,
    )
    result = agent_evaluation.record_trace(con, trace)
    p15_scoring_store.complete_run(
        con, run["run_id"], trace_sha256=result["trace_sha256"], completed_at=NOW,
    )
    sessions = [date(2026, 9, day) for day in (2, 3, 4, 7, 8)]
    insert_bars(con, "AAA", sessions, open_=100, close=102, high=103, low=99)
    insert_bars(con, "SPY", sessions, open_=100, close=101, high=102, low=99)
    con.execute("UPDATE prices SET fetched_at=?", [NOW.replace(tzinfo=None)])
    outcome = agent_evaluation._label_outcome(con, "AAA", sessions, NOW)
    decision_id = con.execute(
        "SELECT id FROM agent_evaluation_decisions WHERE trace_id=?", [result["trace_id"]]
    ).fetchone()[0]
    agent_evaluation._insert_v2_label(
        con, decision_id, 5, outcome, NOW, label_basis="next_session_open"
    )
    return result["trace_id"], decision_id


@pytest.fixture
def refetched_p15_evidence(tmp_path):
    database = tmp_path / "market.duckdb"
    con = db.connect(database)
    _event_label_for_validation(con)
    _trace_id, decision_id = _p15_trace_with_label(con)
    _schema2_common_label(con)
    _activate(con, date(2026, 9, 1))
    for book_id in p15_books.BOOK_IDS:
        p15_books._mark_exact(con, book_id, date(2026, 9, 2), NOW)
    con.execute(
        "INSERT INTO p15_order_intents "
        "(id,decision_id,portfolio_id,ticker,side,qty,signal_date,order_role,priority,"
        "signal_close,entry_atr,limit_px,status,reason,sim_order_id,created_at) VALUES "
        "(1,?,?, 'AAA','buy',1,DATE '2026-09-01','entry',1,100,2,101.5,"
        "'rejected','limit_not_reached',NULL,?)",
        [decision_id, p15_books.BOOK_IDS[0], NOW.replace(tzinfo=None)],
    )
    con.execute(
        "INSERT INTO p15_limit_attempts VALUES "
        "(1,DATE '2026-09-02',101.5,102,102.1,'limit_not_reached',"
        "'limit_not_reached')"
    )
    assert p15_books.label_limit_counterfactuals(con, labeled_at=NOW) == 1
    counts = {
        table: int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in (
            "agent_evaluation_labels_v2", "p15_limit_labels",
            "p15_book_windows", "p15_event_labels",
        )
    }
    assert all(counts.values())
    refetched_at = NOW + timedelta(days=1)
    con.execute("UPDATE prices SET fetched_at=?", [refetched_at.replace(tzinfo=None)])
    con.close()
    return database, refetched_at


def test_all_p15_label_validation_survives_unchanged_nightly_refetch(
    refetched_p15_evidence, tmp_path,
):
    database, refetched_at = refetched_p15_evidence
    generated_at = refetched_at + timedelta(minutes=1)
    with db.connect(database, read_only=True, wait_s=0) as con:
        assert agent_evaluation.validate_p15_evidence(con, generated_at) == {
            **p15_evidence_validation.revision_status(),
            "labels_source_unverifiable": 0, "labels_source_unverifiable_ids": [],
            "book_windows_pending": 0, "book_windows_pending_dates": [],
        }
    output, p15_output = tmp_path / "report.json", tmp_path / "p15.md"
    assert agent_evaluation_reporting.main([
        "--database", str(database), "--output", str(output),
        "--p15-output", str(p15_output),
        "--contamination", str(tmp_path / "absent.json"),
    ]) == 0
    report = json.loads(output.read_text())
    assert report["labels_source_revised"] == 0
    assert report["labels_source_unverifiable"] == 0


def test_p15_label_validation_reports_source_revision_after_refetch(
    refetched_p15_evidence,
):
    database, refetched_at = refetched_p15_evidence
    with db.connect(database) as con:
        con.execute(
            "UPDATE prices SET close=close+1 WHERE ticker='AAA' AND date=DATE '2026-09-08'"
        )
    with db.connect(database, read_only=True, wait_s=0) as con:
        result = agent_evaluation.validate_p15_evidence(
            con, refetched_at + timedelta(minutes=1),
        )
    assert result["labels_source_revised"] == 2
    assert result["labels_source_unverifiable"] == 0


def test_p15_label_validation_still_rejects_stored_body_tamper(
    refetched_p15_evidence,
):
    database, refetched_at = refetched_p15_evidence
    with db.connect(database) as con:
        con.execute(
            "UPDATE agent_evaluation_labels_v2 SET net_return=-9 "
            "WHERE decision_id=(SELECT d.id FROM agent_evaluation_decisions d "
            "JOIN agent_evaluation_traces t ON t.id=d.trace_id "
            "WHERE t.policy_id='p15-scoring-v1')"
        )
    with db.connect(database, read_only=True, wait_s=0) as con:
        with pytest.raises(agent_evaluation.EvaluationError, match="P15 label evidence differs"):
            agent_evaluation.validate_p15_evidence(
                con, refetched_at + timedelta(minutes=1),
            )


def test_p16_input_adapter_accepts_canonical_validated_p15_origin(con):
    history = session_dates(date(2026, 9, 1), 253)
    closes = [100 + index / 10 for index in range(len(history))]
    for ticker, multiplier in (("AAA", 1.5), ("SPY", 1.0)):
        values = [value * multiplier for value in closes]
        insert_bars(con, ticker, history, open_=values, close=values,
                    high=[value + 1 for value in values],
                    low=[value - 1 for value in values])
    _p15_trace_with_label(con)
    after_label = NOW + timedelta(microseconds=1)

    origin = load_origin(
        con, market_date=date(2026, 9, 1), report_cutoff=after_label,
    )
    factors = exposure_snapshot(
        con, ["AAA"], date(2026, 9, 1), information_cutoff_at=NOW,
    )
    result = evaluate_origin(origin, factors)

    assert origin["status"] == "available" and origin["terminal_h5_count"] == 1
    assert origin["rows"][0]["rule_score"] == -1
    assert result["status"] == "insufficient"
    assert result["reason"] == "exposure_coverage_or_sample"


def test_report_scores_and_pairs_only_identical_outcome_prefixes(con):
    agent_evaluation.init_schema(con)
    left, right = list(agent_evaluation.POLICIES)[:2]
    left_trace = _trace(left, "buy", 0.8)
    left_trace.update(window_id="nightly:2026-09-25", market_date=date(2026, 9, 25))
    right_trace = _trace(right, "sell", 0.7)
    observed = datetime(2026, 9, 28, 14, tzinfo=timezone.utc)
    right_trace.update(
        window_id="hourly_market_watch_v5:2026-09-28T14",
        market_date=date(2026, 9, 25),
        observed_at=observed,
        information_cutoff_at=observed,
        completed_at=observed,
    )
    agent_evaluation.record_trace(con, left_trace)
    agent_evaluation.record_trace(con, right_trace)
    _label(con, left, 0.05)
    _label(con, right, 0.05)
    con.execute(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
        "VALUES ('SPY','2026-09-28',100,101,99,100,1000)"
    )

    report = agent_evaluation_reporting.build_report(con, generated_at=NOW)

    assert report["policies"][left]["directional_accuracy"] == 1.0
    assert report["policies"][left]["brier_score"] == pytest.approx(0.04)
    horizon = report["policies"][left]["by_horizon"]["5"]
    assert horizon == {
        "labeled_action_count": 1, "directional_accuracy": 1.0,
        "brier_score": pytest.approx(0.04), "mean_signed_return": 0.05,
        "mean_excess_return": 0.04, "mean_adverse_excursion": -0.02,
        "mean_favorable_excursion": 0.04,
        "agent_vs_long_candidate_delta": 0.0, "agent_vs_cash_delta": 0.05,
        "confusion_matrix": {"true_positive": 1, "false_positive": 0,
                             "true_negative": 0, "false_negative": 0},
    }
    assert report["policies"][right]["directional_accuracy"] == 0.0
    pair = next(item for item in report["pairs"]
                if item["left_policy"] == left and item["right_policy"] == right)
    assert pair["paired_count"] == 1
    assert pair["left_wins"] == 1
    assert pair["mean_signed_return_delta"] == pytest.approx(0.10)
    assert pair["same_input_count"] == 1
    con.execute(
        "UPDATE agent_evaluation_labels_v2 SET price_prefix_sha256=? WHERE decision_id=("
        "SELECT d.id FROM agent_evaluation_decisions d JOIN agent_evaluation_traces t "
        "ON t.id=d.trace_id WHERE t.policy_id=?)", ["8" * 64, right],
    )
    with pytest.raises(agent_evaluation.EvaluationError, match="common-entry label evidence"):
        agent_evaluation_reporting.build_report(con, generated_at=NOW)


def test_p8_trace_cannot_use_p15_decision_vocabulary(con):
    agent_evaluation.init_schema(con)
    trace = _trace("nightly_opportunity_tool_v1", "none", 0.5)
    trace["decisions"][0]["decision"] = "buy_candidate"

    with pytest.raises(agent_evaluation.EvaluationError, match="decision values"):
        agent_evaluation.record_trace(con, trace)


def test_common_entry_pairing_uses_first_window_and_reports_all_windows(con):
    agent_evaluation.init_schema(con)
    market_date = date(2026, 9, 25)
    observed = datetime(2026, 9, 28, 15, tzinfo=timezone.utc)
    nightly = _trace("nightly_opportunity_tool_v1", "buy", 0.7)
    nightly.update(
        window_id="nightly:2026-09-25",
        market_date=market_date,
        observed_at=datetime(2026, 9, 26, 2, tzinfo=timezone.utc),
        information_cutoff_at=datetime(2026, 9, 26, 2, tzinfo=timezone.utc),
        completed_at=datetime(2026, 9, 26, 2, tzinfo=timezone.utc),
    )
    hourly = _trace("hourly_market_watch_v5", "buy", 0.6)
    hourly.update(
        window_id="hourly_market_watch_v5:2026-09-28T14",
        market_date=market_date,
        observed_at=observed,
        information_cutoff_at=observed,
        completed_at=observed,
    )
    later = {**hourly, "window_id": "hourly_market_watch_v5:2026-09-28T15"}
    for trace in (nightly, hourly, later):
        trace["decisions"] = [{
            **trace["decisions"][0],
            "ticker": "FAST",
        }]
        agent_evaluation.record_trace(con, trace)
    for session, close in (
        (date(2026, 9, 28), 101.0),
        (date(2026, 9, 29), 103.0),
    ):
        for ticker in ("SPY", "FAST"):
            con.execute(
                "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
                "VALUES (?,?,?,?,?,?,?)",
                [ticker, session, close - 1, close + 1, close - 2, close, 1_000],
            )

    con.execute("UPDATE prices SET fetched_at=?", [NOW.replace(tzinfo=None)])
    agent_evaluation.label_mature(con, labeled_at=NOW)

    legacy_entries = dict(con.execute(
        "SELECT t.policy_id,MIN(l.entry_date) FROM agent_evaluation_labels l "
        "JOIN agent_evaluation_decisions d ON d.id=l.decision_id "
        "JOIN agent_evaluation_traces t ON t.id=d.trace_id "
        "WHERE l.horizon_sessions=1 GROUP BY t.policy_id"
    ).fetchall())
    assert legacy_entries == {
        "nightly_opportunity_tool_v1": date(2026, 9, 28),
        "hourly_market_watch_v5": date(2026, 9, 29),
    }
    common = con.execute(
        "SELECT COUNT(*),COUNT(DISTINCT entry_date),MIN(entry_date) "
        "FROM agent_evaluation_labels_v2 WHERE label_basis='common_entry' "
        "AND horizon_sessions=1"
    ).fetchone()
    assert common == (3, 1, date(2026, 9, 29))
    report = agent_evaluation_reporting.build_report(con, generated_at=NOW)
    primary = next(item for item in report["pairs"]
                   if item["right_policy"] == "hourly_market_watch_v5")
    secondary = next(item for item in report["pairs_all_windows"]
                     if item["right_policy"] == "hourly_market_watch_v5")
    assert primary["window_scope"] == "first" and primary["paired_count"] == 1
    assert primary["right_ambiguous_count"] == 0
    assert secondary["window_scope"] == "all" and secondary["paired_count"] == 2


@pytest.mark.parametrize("first_window", ["unavailable", "absent"])
def test_missing_first_window_is_not_replaced_in_primary_pairing(con, first_window):
    agent_evaluation.init_schema(con)
    market_date = date(2026, 9, 25)
    nightly = _trace("nightly_opportunity_tool_v1", "buy", 0.7)
    nightly.update(
        window_id="nightly:2026-09-25",
        market_date=market_date,
        observed_at=datetime(2026, 9, 26, 2, tzinfo=timezone.utc),
        information_cutoff_at=datetime(2026, 9, 26, 2, tzinfo=timezone.utc),
        completed_at=datetime(2026, 9, 26, 2, tzinfo=timezone.utc),
    )
    first = _trace("hourly_market_watch_v5", "none", 0.0)
    first.update(
        window_id="hourly_market_watch_v5:2026-09-28T14",
        market_date=market_date,
        observed_at=datetime(2026, 9, 28, 14, tzinfo=timezone.utc),
        information_cutoff_at=datetime(2026, 9, 28, 14, tzinfo=timezone.utc),
        completed_at=datetime(2026, 9, 28, 14, tzinfo=timezone.utc),
    )
    first["decisions"][0].update(
        ticker="FAST", decision="unavailable", action="none", confidence=0.0
    )
    later = _trace("hourly_market_watch_v5", "buy", 0.6)
    later.update(
        window_id="hourly_market_watch_v5:2026-09-28T15",
        market_date=market_date,
        observed_at=datetime(2026, 9, 28, 15, tzinfo=timezone.utc),
        information_cutoff_at=datetime(2026, 9, 28, 15, tzinfo=timezone.utc),
        completed_at=datetime(2026, 9, 28, 15, tzinfo=timezone.utc),
    )
    nightly["decisions"][0]["ticker"] = "FAST"
    later["decisions"][0]["ticker"] = "FAST"
    traces = (nightly, later) if first_window == "absent" else (nightly, first, later)
    for trace in traces:
        agent_evaluation.record_trace(con, trace)
    for session in (date(2026, 9, 28), date(2026, 9, 29)):
        for ticker in ("SPY", "FAST"):
            con.execute(
                "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
                "VALUES (?,?,?,?,?,?,?)",
                [ticker, session, 100, 102, 99, 101, 1_000],
            )

    con.execute("UPDATE prices SET fetched_at=?", [NOW.replace(tzinfo=None)])
    agent_evaluation.label_mature(con, labeled_at=NOW)
    report = agent_evaluation_reporting.build_report(con, generated_at=NOW)

    primary = next(item for item in report["pairs"]
                   if item["right_policy"] == "hourly_market_watch_v5")
    secondary = next(item for item in report["pairs_all_windows"]
                     if item["right_policy"] == "hourly_market_watch_v5")
    assert primary["paired_count"] == 0
    assert secondary["paired_count"] == 1


def test_precohort_trace_is_retained_but_excluded_from_evaluation(con):
    agent_evaluation.init_schema(con)
    trace = _trace("hourly_market_watch_v5", "none", 0.5)
    before_start = datetime(2026, 9, 25, 16, 55, tzinfo=timezone.utc)
    trace.update(
        window_id="hourly_market_watch_v5:2026-09-25T16",
        market_date=date(2026, 9, 24),
        observed_at=before_start,
        information_cutoff_at=before_start,
        completed_at=before_start,
    )
    trace["decisions"][0].update(decision="watch", action="none")
    agent_evaluation.record_trace(con, trace)
    _label(con, "hourly_market_watch_v5", 0.01)

    report = agent_evaluation_reporting.build_report(con, generated_at=NOW)

    assert con.execute("SELECT COUNT(*) FROM agent_evaluation_traces").fetchone() == (1,)
    assert report["policies"]["hourly_market_watch_v5"]["trace_count"] == 0
    assert report["coverage"]["decision_count"] == 0


def test_common_entry_labels_missing_path_at_last_available_close(con):
    agent_evaluation.init_schema(con)
    market_date = date(2026, 9, 25)
    nightly = _trace("nightly_opportunity_tool_v1", "buy", 0.7)
    nightly.update(
        window_id="nightly:2026-09-25",
        market_date=market_date,
        observed_at=datetime(2026, 9, 26, 2, tzinfo=timezone.utc),
        information_cutoff_at=datetime(2026, 9, 26, 2, tzinfo=timezone.utc),
        completed_at=datetime(2026, 9, 26, 2, tzinfo=timezone.utc),
    )
    hourly = _trace("hourly_market_watch_v5", "buy", 0.6)
    hourly.update(
        window_id="hourly_market_watch_v5:2026-09-28T15",
        market_date=market_date,
        observed_at=datetime(2026, 9, 28, 15, tzinfo=timezone.utc),
        information_cutoff_at=datetime(2026, 9, 28, 15, tzinfo=timezone.utc),
        completed_at=datetime(2026, 9, 28, 15, tzinfo=timezone.utc),
    )
    for trace in (nightly, hourly):
        trace["decisions"][0]["ticker"] = "FAST"
        agent_evaluation.record_trace(con, trace)
    sessions = [
        date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30),
        date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 5),
        date(2026, 10, 6), date(2026, 10, 7), date(2026, 10, 8),
    ]
    for index, session in enumerate(sessions):
        con.execute(
            "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
            "VALUES ('SPY',?,?,?,?,?,?)",
            [session, 100 + index, 102 + index, 99 + index, 101 + index, 1_000],
        )
    for index, session in enumerate(sessions[1:3]):
        con.execute(
            "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
            "VALUES ('FAST',?,?,?,?,?,?)",
            [session, 100 + index, 102 + index, 99 + index, 101 + index, 1_000],
        )
    con.execute(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
        "VALUES ('FAST',?,?,?,?,?,0)",
        [sessions[3], 50, 50, 50, 50],
    )
    con.execute(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
        "VALUES ('FAST',?,?,?,?,?,?)",
        [sessions[6], 102, 103, 101, 102, 1_000],
    )

    matured_at = datetime(2026, 10, 9, tzinfo=timezone.utc)
    con.execute("UPDATE prices SET fetched_at=?", [matured_at.replace(tzinfo=None)])
    agent_evaluation.label_mature(
        con, labeled_at=matured_at
    )

    rows = con.execute(
        "SELECT label_basis,missing_bar_status,entry_date,exit_date "
        "FROM agent_evaluation_labels_v2 WHERE horizon_sessions=5 ORDER BY decision_id"
    ).fetchall()
    assert rows == [
        ("common_entry", "last_available_close", date(2026, 9, 29), date(2026, 9, 30)),
        ("common_entry", "last_available_close", date(2026, 9, 29), date(2026, 9, 30)),
    ]


def test_v2_label_records_missing_entry_at_prior_last_close(con):
    agent_evaluation.init_schema(con)
    labeled_at = datetime(2026, 10, 1, tzinfo=timezone.utc)
    for session in (date(2026, 9, 29), date(2026, 9, 30)):
        con.execute(
            "INSERT INTO prices (ticker,date,open,high,low,close,volume,fetched_at) "
            "VALUES ('SPY',?,?,?,?,?,?,?)",
            [session, 100, 102, 99, 101, 1_000, labeled_at.replace(tzinfo=None)],
        )
    con.execute(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume,fetched_at) "
        "VALUES ('FAST','2026-09-28',100,102,99,101,1000,?)",
        [labeled_at.replace(tzinfo=None)],
    )

    outcome = agent_evaluation._label_outcome(
        con, "FAST", [date(2026, 9, 29), date(2026, 9, 30)], labeled_at
    )

    assert outcome["missing_bar_status"] == "missing_entry_last_available_close"
    assert outcome["entry_date"] == date(2026, 9, 28)
    assert outcome["exit_date"] == date(2026, 9, 28)
    assert outcome["label_basis_override"] == "missing_entry_last_available_close"
    assert outcome["net_excess_return"] == 0.0
    assert agent_evaluation._insert_v2_label(
        con, 999, 2, outcome, labeled_at,
        label_basis=agent_evaluation.NEXT_SESSION_OPEN_BASIS,
    ) is True
    assert con.execute(
        "SELECT label_basis,entry_date,exit_date FROM agent_evaluation_labels_v2 "
        "WHERE decision_id=999"
    ).fetchone() == (
        "missing_entry_last_available_close", date(2026, 9, 28), date(2026, 9, 28)
    )
    complete = {**outcome, "label_basis_override": None}
    complete.pop("label_basis_override")
    assert agent_evaluation._insert_v2_label(
        con, 999, 2, complete, labeled_at,
        label_basis=agent_evaluation.NEXT_SESSION_OPEN_BASIS,
    ) is False


def test_missing_horizon_bar_waits_for_late_bar_during_grace(con):
    db.init_schema(con)
    sessions = [date(2026, 9, day) for day in (21, 22, 23, 24, 25)]
    labeled_at = datetime(2026, 9, 26, tzinfo=timezone.utc)
    insert_bars(con, "SPY", sessions, open_=100, close=100, high=101, low=99)
    insert_bars(con, "FAST", sessions[:-1], open_=100, close=101, high=102, low=99)
    con.execute("UPDATE prices SET fetched_at=?", [labeled_at.replace(tzinfo=None)])

    assert agent_evaluation._label_outcome_when_ready(
        con, "FAST", sessions, labeled_at
    ) is None

    late = labeled_at + timedelta(days=1)
    insert_bars(con, "FAST", [sessions[-1]], open_=101, close=102, high=103, low=100)
    con.execute(
        "UPDATE prices SET fetched_at=? WHERE ticker='FAST' AND date=?",
        [late.replace(tzinfo=None), sessions[-1]],
    )
    outcome = agent_evaluation._label_outcome_when_ready(
        con, "FAST", sessions, late
    )
    assert outcome["missing_bar_status"] == "complete"
    assert outcome["exit_date"] == sessions[-1]


def test_missing_bar_requires_grace_and_later_ticker_bar(con):
    db.init_schema(con)
    sessions = [date(2026, 9, day) for day in (21, 22, 23, 24, 25)]
    later = [date(2026, 9, day) for day in (28, 29, 30)]
    labeled_at = datetime(2026, 10, 1, tzinfo=timezone.utc)
    insert_bars(con, "SPY", [*sessions, *later], open_=100, close=100, high=101, low=99)
    insert_bars(con, "FAST", [*sessions[:-1], later[0]],
                open_=100, close=101, high=102, low=99)
    con.execute("UPDATE prices SET fetched_at=?", [labeled_at.replace(tzinfo=None)])

    before_grace = agent_evaluation._label_outcome_when_ready(
        con, "FAST", sessions, labeled_at, grace_through=later[1]
    )
    after_grace = agent_evaluation._label_outcome_when_ready(
        con, "FAST", sessions, labeled_at, grace_through=later[2]
    )

    assert before_grace is None
    assert after_grace["missing_bar_status"] == "last_available_close"
    assert after_grace["exit_date"] == sessions[-2]


def test_missing_bar_fetch_attempt_confirms_after_grace(con):
    db.init_schema(con)
    agent_evaluation.init_schema(con)
    sessions = [date(2026, 9, day) for day in (21, 22, 23, 24, 25)]
    later = [date(2026, 9, day) for day in (28, 29, 30)]
    labeled_at = datetime(2026, 10, 1, tzinfo=timezone.utc)
    insert_bars(con, "SPY", [*sessions, *later], open_=100, close=100, high=101, low=99)
    insert_bars(con, "FAST", sessions[:-1], open_=100, close=101, high=102, low=99)
    con.execute("UPDATE prices SET fetched_at=?", [labeled_at.replace(tzinfo=None)])

    assert agent_evaluation._label_outcome_when_ready(
        con, "FAST", sessions, labeled_at
    ) is None
    con.execute(
        "INSERT INTO price_fetch_attempts VALUES "
        "(1,'FAST',?,?,'yfinance','failed',?,?)",
        [sessions[-1], labeled_at.replace(tzinfo=None), "d" * 64, "a" * 64],
    )
    assert agent_evaluation._label_outcome_when_ready(
        con, "FAST", sessions, labeled_at
    ) is None
    future = labeled_at + timedelta(minutes=1)
    con.execute(
        "INSERT INTO price_fetch_attempts VALUES "
        "(2,'FAST',?,?,'yfinance','missing',?,?)",
        [sessions[-1], future.replace(tzinfo=None), "e" * 64, "b" * 64],
    )
    assert agent_evaluation._label_outcome_when_ready(
        con, "FAST", sessions, labeled_at
    ) is None
    con.execute(
        "INSERT INTO price_fetch_attempts VALUES "
        "(3,'FAST',?,?,'yfinance','missing',?,?)",
        [sessions[-1], (labeled_at - timedelta(minutes=1)).replace(tzinfo=None),
         "f" * 64, "c" * 64],
    )

    con.execute(
        "INSERT INTO universe (ticker,yf_ticker,active,liquid,backfill_done) "
        "VALUES ('FAST','FAST',TRUE,TRUE,FALSE)"
    )
    with db.transaction(con):
        p15_price_fetch_attempts.record(
            con, market_date=sessions[-1],
            attempted_at=labeled_at - timedelta(seconds=1),
            requested_count=1, failed_count=0,
        )

    outcome = agent_evaluation._label_outcome_when_ready(
        con, "FAST", sessions, labeled_at
    )
    assert outcome["missing_bar_status"] == "last_available_close"
    assert outcome["net_excess_return"] == pytest.approx(
        outcome["net_return"] - outcome["spy_net_return"]
    )


def test_report_accounts_for_missing_labels_and_absent_forecasts(con):
    agent_evaluation.init_schema(con)
    policy = next(iter(agent_evaluation.POLICIES))
    trace = _trace(policy, "none", 0.5)
    trace["decisions"][0]["decision"] = "watch"
    agent_evaluation.record_trace(con, trace)

    report = agent_evaluation_reporting.build_report(con, generated_at=NOW)

    assert report["coverage"]["decision_count"] == 1
    assert report["coverage"]["mature_expected_label_count"] == 0
    assert report["coverage"]["missing_mature_label_count"] == 0
    assert report["coverage"]["immature_label_count"] == 4
    assert report["coverage"]["scheduled_window_status"] == "complete"
    assert report["policies"][policy]["abstention_rate"] == 1.0
    assert report["policies"][policy]["forecast_error"]["status"] == "unavailable"
    for offset in range(1, 3):
        session = date(2026, 9, 1 + offset)
        con.execute(
            "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
            "VALUES ('SPY',?,?,?,?,?,?)", [session, 100, 101, 99, 100, 1_000],
        )
    missing = agent_evaluation_reporting.build_report(con, generated_at=NOW)
    assert missing["coverage"]["mature_expected_label_count"] == 1
    assert missing["coverage"]["missing_mature_label_count"] == 1
    assert missing["coverage"]["immature_label_count"] == 3


def test_report_accounts_for_due_cadence_windows(con, tmp_path):
    agent_evaluation.init_schema(con)
    registration = tmp_path / "cadence.json"
    registration.write_text(json.dumps({
        "evaluation_start_at": "2026-09-23T00:00:00Z",
        "variants": [
            {"id": "nightly_opportunity_tool_v1", "cadence": "nightly",
             "timezone": "UTC", "scheduled_local_times": ["02:00"]},
            {"id": "hourly_market_watch_v5", "cadence": "hourly",
             "timezone": "America/New_York", "scheduled_local_times": ["09:15"]},
        ],
    }))
    con.execute(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
        "VALUES ('SPY','2026-09-23',100,101,99,100,1000)"
    )
    report = agent_evaluation_reporting.build_report(
        con, generated_at=datetime(2026, 9, 24, 1, tzinfo=timezone.utc),
        registration_path=registration,
    )
    assert report["coverage"]["scheduled_window_status"] == "incomplete"
    assert report["coverage"]["expected_window_count"] == 1
    assert report["coverage"]["missing_window_count"] == 1


def test_expected_windows_uses_dst_aware_utc_bucket_ids():
    variants = [{"id": "hourly_market_watch_v5", "cadence": "hourly",
                 "timezone": "America/New_York", "scheduled_local_times": ["09:15"]}]
    summer = expected_windows(
        datetime(2026, 7, 1, tzinfo=timezone.utc), datetime(2026, 7, 2, tzinfo=timezone.utc),
        [date(2026, 7, 1)], variants,
    )
    winter = expected_windows(
        datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2026, 12, 2, tzinfo=timezone.utc),
        [date(2026, 12, 1)], variants,
    )
    assert summer == {"hourly_market_watch_v5:2026-07-01T13"}
    assert winter == {"hourly_market_watch_v5:2026-12-01T14"}


def test_registry_retains_retired_v4_observers():
    registration = json.loads(
        agent_evaluation_reporting.DEFAULT_REGISTRATION.read_text()
    )
    variants = {item["id"]: item for item in registration["variants"]}

    assert set(variants) == {
        "hourly_market_watch_v4",
        "four_hour_opportunity_review_v4",
        "hourly_market_watch_v5",
        "four_hour_opportunity_review_v5",
        "nightly_opportunity_tool_v1",
    }
    assert variants["hourly_market_watch_v4"]["active"] is False
    assert variants["four_hour_opportunity_review_v4"]["active"] is False
    assert {
        item["id"] for item in registration["variants"]
        if item.get("active", True)
    } == {
        "hourly_market_watch_v5",
        "four_hour_opportunity_review_v5",
        "nightly_opportunity_tool_v1",
    }


def test_expected_windows_ignores_inactive_variants():
    variants = [
        {"id": "hourly_market_watch_v4", "active": False, "cadence": "hourly",
         "timezone": "America/New_York", "scheduled_local_times": ["09:15"]},
        {"id": "hourly_market_watch_v5", "cadence": "hourly",
         "timezone": "America/New_York", "scheduled_local_times": ["09:15"]},
    ]

    result = expected_windows(
        datetime(2026, 7, 1, tzinfo=timezone.utc),
        datetime(2026, 7, 2, tzinfo=timezone.utc),
        [date(2026, 7, 1)],
        variants,
    )

    assert result == {"hourly_market_watch_v5:2026-07-01T13"}




def test_contamination_report_never_claims_promotion(tmp_path):
    path = tmp_path / "result.json"
    path.write_text(json.dumps({
        "interpretation": "contaminated_retrospective_diagnostic_only",
        "known_contamination": ["possible_model_training_memory"],
        "results": [
            {"variant": "price_named", "decision_date": "2022-01-31",
             "selected_ticker": "XOM",
             "decision": {"direction": "up", "confidence": 0.6,
                          "expected_return_pct": 5.0}},
            {"variant": "price_blinded", "decision_date": "2022-01-31",
             "selected_ticker": "XOM",
             "decision": {"direction": "up", "confidence": 0.7,
                          "expected_return_pct": 4.0}},
        ],
    }))

    result = contamination_diagnostics((path,))

    assert result["promotion_authority"] == "none"
    assert result["probes"]["named_vs_blinded"] == "complete"
    assert result["probes"]["synthetic_perturbation"] == "not_run"
    assert result["choice_agreement"] == result["direction_agreement"] == 1.0
    assert result["variant_comparisons"]["price_blinded"]["choice_agreement"] == 1.0


def test_report_projects_execution_quality_without_ambiguous_columns(con):
    daily_opportunity_store.init_schema(con)
    con.execute(
        "INSERT INTO portfolios (id,initial_cash) VALUES ('daily_opportunity_agent_v1',10000)"
    )
    con.execute(
        "INSERT INTO sim_fills VALUES (1,'daily_opportunity_agent_v1','SPY','buy',2,"
        "'2026-09-02',101,101.1,10,10)"
    )
    con.execute(
        "INSERT INTO daily_opportunity_execution_quality "
        "(order_id,assessment_id,side,decision_at,tool_started_at,tool_completed_at,"
        "order_recorded_at,fill_date,fill_time_precision,decision_to_tool_ms,tool_latency_ms,"
        "tool_to_order_ms,order_to_fill_sessions,arrival_price,open_price,fill_price,"
        "gap_shortfall_bps,total_shortfall_bps,cost_bps,captured_at,quality_sha256,"
        "post_fill_position_qty,post_fill_cash,post_fill_equity,equity_as_of) VALUES ("
        "1,1,'buy',?,?,?,?, '2026-09-02','session_open_date',1,2,3,1,100,101,101.1,"
        "100,110,10,?,?,2,9797.8,NULL,NULL)",
        [NOW, NOW, NOW, NOW, NOW, "a" * 64],
    )

    report = agent_evaluation_reporting.build_report(con, generated_at=NOW)

    assert report["execution"]["fill_count"] == 1
    assert report["execution"]["mean_cost_bps"] == 10.0
    assert report["execution"]["turnover_notional"] == pytest.approx(202.2)


def test_report_cli_atomically_publishes_empty_forward_state(tmp_path):
    database, output = tmp_path / "market.duckdb", tmp_path / "report.json"
    p15_output = tmp_path / "agent-eval" / "p15.md"
    con = db.connect(database)
    agent_evaluation.init_schema(con)
    con.close()

    assert agent_evaluation_reporting.main([
        "--database", str(database), "--output", str(output),
        "--p15-output", str(p15_output),
        "--contamination", str(tmp_path / "absent.json"),
    ]) == 0

    report = json.loads(output.read_text())
    assert report["coverage"]["trace_count"] == 0
    assert report["contamination"]["status"] == "unavailable"
    assert report["promotion_authority"] == "none"
    assert report["data_provenance"]["historical_membership_authority"] is False
    assert report["schema_version"] == 2
    assert report["p15"]["status"] == "not_initialized"
    assert "Status: **not_initialized**" in p15_output.read_text()


def test_report_validates_p15_evidence_before_persisting_a_look(tmp_path, monkeypatch):
    database = tmp_path / "market.duckdb"
    output = tmp_path / "report.json"
    p15_output = tmp_path / "p15.md"
    events = []

    monkeypatch.setattr(
        agent_evaluation_reporting.p15_evaluation,
        "registration_sha256",
        lambda: "a" * 64,
    )
    monkeypatch.setattr(
        agent_evaluation_reporting.p15_evaluation,
        "publish_pending_look_anchors",
        lambda *_args, **_kwargs: events.append("publish"),
    )
    monkeypatch.setattr(
        agent_evaluation_reporting,
        "validate_p15_evidence",
        lambda *_args, **_kwargs: events.append("validate"),
    )
    monkeypatch.setattr(
        agent_evaluation_reporting.p15_evaluation,
        "primary",
        lambda *_args, **_kwargs: events.append("persist"),
    )
    monkeypatch.setattr(
        agent_evaluation_reporting,
        "build_report",
        lambda *_args, **_kwargs: (
            events.append("report") or {"coverage": {"trace_count": 0}}
        ),
    )
    monkeypatch.setattr(agent_evaluation_reporting, "p15_markdown", lambda _report: "")

    assert agent_evaluation_reporting.main([
        "--database", str(database), "--output", str(output),
        "--p15-output", str(p15_output),
    ]) == 0

    assert events == ["publish", "validate", "persist", "publish", "report"]


def test_report_returns_distinct_status_only_for_evidence_validation_failure(
    tmp_path, monkeypatch
):
    database = tmp_path / "market.duckdb"
    output = tmp_path / "report.json"
    p15_output = tmp_path / "p15.md"
    monkeypatch.setattr(
        agent_evaluation_reporting.p15_evaluation,
        "registration_sha256",
        lambda: "a" * 64,
    )
    monkeypatch.setattr(
        agent_evaluation_reporting.p15_evaluation,
        "publish_pending_look_anchors",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        agent_evaluation_reporting,
        "validate_p15_evidence",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            agent_evaluation.EvaluationError("tampered evidence")
        ),
    )

    assert agent_evaluation_reporting.main([
        "--database", str(database), "--output", str(output),
        "--p15-output", str(p15_output),
    ]) == agent_evaluation_reporting.VALIDATION_EXIT_STATUS
    assert not output.exists() and not p15_output.exists()


def test_report_uses_shared_w6_projection(con, monkeypatch):
    agent_evaluation.init_schema(con)
    projection = {
        "p15": {"status": "collecting"},
        "p8_evaluation": {"status": "collecting"},
    }
    trial_register = {"status": "capturing"}
    monkeypatch.setattr(
        agent_evaluation_reporting.p15_evaluation, "project",
        lambda *_args, **_kwargs: projection,
    )
    monkeypatch.setattr(
        agent_evaluation_reporting.agent_trial_register, "project",
        lambda *_args, **_kwargs: trial_register,
    )

    report = agent_evaluation_reporting.build_report(con, generated_at=NOW)
    assert all(report[key] == value for key, value in projection.items())
    assert report["trial_count_register"] == trial_register


def test_p15_projection_rejects_tampered_label_and_missing_decision(con):
    trace_id, decision_id = _p15_trace_with_label(con)
    agent_evaluation_reporting.build_report(con, generated_at=NOW)
    con.execute(
        "UPDATE agent_evaluation_labels_v2 SET net_excess_return=-9 WHERE decision_id=?",
        [decision_id],
    )
    with pytest.raises(agent_evaluation.EvaluationError, match="label evidence"):
        agent_evaluation_reporting.build_report(con, generated_at=NOW)
    con.execute("DELETE FROM agent_evaluation_labels_v2 WHERE decision_id=?", [decision_id])
    con.execute("DELETE FROM agent_evaluation_decisions WHERE id=?", [decision_id])
    with pytest.raises(agent_evaluation.EvaluationError, match="decision set"):
        agent_evaluation_reporting.build_report(con, generated_at=NOW)


def test_p15_projection_rejects_missing_sample_and_changed_source_refs(con):
    _p15_trace_with_label(con)
    con.execute("DELETE FROM p15_scoring_samples WHERE sample_index=2")
    with pytest.raises(agent_evaluation.EvaluationError, match="sample set"):
        agent_evaluation_reporting.build_report(con, generated_at=NOW)
    _trace_id = con.execute(
        "SELECT id FROM agent_evaluation_traces WHERE policy_id='p15-scoring-v1'"
    ).fetchone()[0]
    con.execute("UPDATE agent_evaluation_traces SET source_refs='[]' WHERE id=?", [_trace_id])
    with pytest.raises(agent_evaluation.EvaluationError, match="trace evidence"):
        agent_evaluation_reporting.build_report(con, generated_at=NOW)


def test_p15_projection_rejects_partial_schema(con):
    con.execute("CREATE TABLE p15_event_windows (id BIGINT)")
    with pytest.raises(agent_evaluation.EvaluationError, match="event schema is incomplete"):
        agent_evaluation.validate_p15_evidence(con)


def _terminal_label_store(con, *, unavailable: str | None = None, missing_entry=False):
    """A fixed post-cohort pair, a later window, and a P15 scoring decision."""
    agent_evaluation.init_schema(con)
    policies = (
        'nightly_opportunity_tool_v1', 'hourly_market_watch_v5',
        'hourly_market_watch_v5', 'four_hour_opportunity_review_v5', 'p15-scoring-v1',
    )
    ids = []
    for index, policy in enumerate(policies):
        trace = _trace(policy, 'buy', 0.7)
        trace.update(window_id=f'{policy}:{index}', market_date=date(2026, 9, 29))
        trace['decisions'][0]['ticker'] = 'FAST'
        if policy == 'p15-scoring-v1':
            trace['decisions'][0].update(decision='buy_candidate')
        if policy == unavailable:
            trace['decisions'][0].update(decision='unavailable', action='none', confidence=0.0)
        result = agent_evaluation.record_trace(con, trace)
        ids.append(con.execute(
            'SELECT id FROM agent_evaluation_decisions WHERE trace_id=?',
            [result['trace_id']],
        ).fetchone()[0])
    days = [date(2026, 10, 1) + timedelta(days=index) for index in range(33)]
    days = [day for day in days if day.weekday() < 5][:23 if missing_entry else 20]
    insert_bars(con, 'SPY', days, open_=100, close=101, high=102, low=99)
    insert_bars(con, 'FAST', days[1:] if missing_entry else days,
                open_=50, close=51, high=52, low=49)
    if missing_entry:
        insert_bars(con, 'FAST', [date(2026, 9, 29)], open_=49, close=50, high=51, low=48)
    con.execute('UPDATE prices SET fetched_at=?', [NOW.replace(tzinfo=None)])
    return ids, days, datetime(2026, 11, 4, tzinfo=timezone.utc)


def _label_tables(con):
    return {
        table: [[value.isoformat() if isinstance(value, (date, datetime)) else value
                 for value in row] for row in con.execute(f'SELECT * FROM {table} ORDER BY id').fetchall()]
        for table in ('agent_evaluation_labels', 'agent_evaluation_labels_v2')
    }


def test_late_prices_and_decisions_do_not_change_an_earlier_label_snapshot(con):
    agent_evaluation.init_schema(con)
    trace = _trace("nightly_opportunity_tool_v1", "buy", 0.7)
    trace.update(market_date=NOW.date())
    trace["decisions"][0]["ticker"] = "FAST"
    agent_evaluation.record_trace(con, trace)
    trade_day = NOW.date() + timedelta(days=1)
    cutoff = NOW + timedelta(days=1, hours=10)  # after the synthetic session close
    later = cutoff + timedelta(days=1)
    empty_bytes = json.dumps(_label_tables(con), sort_keys=True).encode()
    for ticker in ("SPY", "FAST"):
        insert_bars(con, ticker, [trade_day], open_=100, close=101)
    con.execute("UPDATE prices SET fetched_at=?", [later.replace(tzinfo=None)])
    assert agent_evaluation.label_mature(con, labeled_at=cutoff)["inserted"] == 0
    assert json.dumps(_label_tables(con), sort_keys=True).encode() == empty_bytes

    con.execute("UPDATE prices SET fetched_at=? WHERE ticker='SPY'", [cutoff.replace(tzinfo=None)])
    assert agent_evaluation.label_mature(con, labeled_at=cutoff)["inserted"] == 0
    future_trace = dict(trace, window_id="future", observed_at=later, completed_at=later,
                        information_cutoff_at=later)
    agent_evaluation.record_trace(con, future_trace)
    con.execute("UPDATE prices SET fetched_at=? WHERE ticker='FAST'", [cutoff.replace(tzinfo=None)])
    result = agent_evaluation.label_mature(con, labeled_at=cutoff)
    assert result["inserted"] == 1
    row, = con.execute("SELECT entry_date,exit_date,exit_close FROM agent_evaluation_labels").fetchall()
    assert row == (trade_day, trade_day, 101)
    known_bytes = json.dumps(_label_tables(con), sort_keys=True).encode()
    for ticker in ("SPY", "FAST"):
        insert_bars(con, ticker, [later.date()], open_=100, close=125)
    con.execute("UPDATE prices SET fetched_at=? WHERE date=?", [later.replace(tzinfo=None), later.date()])
    assert agent_evaluation.label_mature(con, labeled_at=cutoff)["inserted"] == 0
    assert json.dumps(_label_tables(con), sort_keys=True).encode() == known_bytes


@pytest.mark.parametrize("bar_not_closed", [False, True])
def test_no_label_basis_matures_before_the_trace_and_session_close(con, bar_not_closed):
    _, days, later = _terminal_label_store(con)
    instant = datetime.combine(days[0], datetime.min.time(), timezone.utc) + timedelta(hours=19)
    if not bar_not_closed:
        instant = later
        con.execute("UPDATE agent_evaluation_traces SET completed_at=?",
                    [(later + timedelta(hours=1)).replace(tzinfo=None)])
    before = _label_tables(con)
    agent_evaluation.label_mature(con, labeled_at=instant)
    assert _label_tables(con) == before


@pytest.mark.parametrize("missing", [20, 23])
def test_early_close_grace_sessions_and_confirming_price_must_both_be_closed(con, missing):
    days = {n: date(2026, 11, n) for n in (19, 20, 23, 24, 25, 27)}
    instant = datetime(2026, 11, 27, 17, 59, tzinfo=timezone.utc)
    insert_bars(con, "SPY", list(days.values()), open_=100, close=101)
    # For a missing Friday, the grace sessions exist but the only confirming
    # name print is today. For a missing Monday, today is the third grace session.
    insert_bars(con, "FAST", [days[19], days[27 if missing == 20 else 24]], open_=100, close=101)
    con.execute("UPDATE prices SET fetched_at=?", [instant.replace(tzinfo=None)])
    for explicit in (None, days[27]):
        assert agent_evaluation._label_outcome_when_ready(
            con, "FAST", [days[missing]], instant, grace_through=explicit) is None
    outcome = agent_evaluation._label_outcome_when_ready(
        con, "FAST", [days[missing]], instant + timedelta(minutes=1))
    assert outcome["missing_bar_status"] == "missing_entry_last_available_close"


def _old_label_fixture():
    from pathlib import Path

    # Captured by the unmodified label_mature at 36d91bb1 with _terminal_label_store.
    return json.loads((Path(__file__).parent / 'fixtures' / 'terminal_labels_old.json').read_text())


@pytest.mark.parametrize('prelabelled', [False, True])
def test_terminal_label_exact_rerun_and_old_store_identity(con, monkeypatch, prelabelled):
    _, _, labeled_at = _terminal_label_store(con)
    expected = _old_label_fixture()
    if prelabelled:
        for table, rows in expected.items():
            types = [str(column[1]) for column in con.execute(f'SELECT * FROM {table}').description]
            decoded = [[date.fromisoformat(value) if kind == 'DATE' else
                        datetime.fromisoformat(value) if kind == 'TIMESTAMP' else value
                        for value, kind in zip(row, types, strict=True)] for row in rows]
            con.executemany(f'INSERT INTO {table} VALUES ({",".join("?" for _ in types)})', decoded)
    first = agent_evaluation.label_mature(con, labeled_at=labeled_at)
    assert first['inserted'] == (0 if prelabelled else 16)
    assert first['v2_inserted'] == (0 if prelabelled else 20)
    assert _label_tables(con) == expected

    def unexpected_outcome(*args, **kwargs):
        pytest.fail('terminal labels must be skipped before outcome calculation')

    observed = agent_evaluation.observed_sessions

    def calendar(*args, **kwargs):
        assert 'after' not in kwargs, 'terminal labels must be skipped before calendar calculation'
        return observed(*args, **kwargs)

    monkeypatch.setattr(agent_evaluation, 'observed_sessions', calendar)
    monkeypatch.setattr(agent_evaluation, '_label_outcome_when_ready', unexpected_outcome)
    second = agent_evaluation.label_mature(con, labeled_at=labeled_at + timedelta(days=1))
    assert second['inserted'] == second['v2_inserted'] == 0
    assert _label_tables(con) == expected


@pytest.mark.parametrize('missing_id', [1, 2, 3, 4, 5])
@pytest.mark.parametrize('missing_entry', [False, True])
def test_terminal_label_partial_pairs_compute_only_missing_horizon(
    con, monkeypatch, missing_id, missing_entry,
):
    ids, _, labeled_at = _terminal_label_store(con, missing_entry=missing_entry)
    agent_evaluation.label_mature(con, labeled_at=labeled_at)
    retained = _label_tables(con)
    removed = next(row for row in retained['agent_evaluation_labels_v2']
                   if row[2] == ids[missing_id - 1] and row[3] == 5)
    assert removed[4] == ('missing_entry_last_available_close' if missing_entry else
                          'next_session_open' if missing_id == 5 else 'common_entry')
    con.execute('DELETE FROM agent_evaluation_labels_v2 WHERE id=?', [removed[0]])
    original = agent_evaluation._label_outcome_when_ready
    calls = []

    def outcome(*args, **kwargs):
        calls.append(args[2])
        return original(*args, **kwargs)

    monkeypatch.setattr(agent_evaluation, '_label_outcome_when_ready', outcome)
    result = agent_evaluation.label_mature(con, labeled_at=labeled_at)
    assert result['v2_inserted'] == 1
    assert [len(sessions) for sessions in calls] == [5]
    restored = _label_tables(con)
    # Re-appending gets the next ID, while the body, hash and timestamp stay exact.
    appended = next(row for row in restored['agent_evaluation_labels_v2']
                    if row[2:4] == removed[2:4])
    assert appended[1:] == removed[1:]
    assert [row for row in restored['agent_evaluation_labels_v2'] if row != appended] == [
        row for row in retained['agent_evaluation_labels_v2'] if row != removed
    ]
    assert restored['agent_evaluation_labels'] == retained['agent_evaluation_labels']


@pytest.mark.parametrize('unavailable', [
    'nightly_opportunity_tool_v1', 'hourly_market_watch_v5',
    'four_hour_opportunity_review_v5', 'p15-scoring-v1',
])
def test_terminal_label_unavailable_decisions_keep_existing_policy_behavior(con, unavailable):
    ids, _, labeled_at = _terminal_label_store(con, unavailable=unavailable)
    agent_evaluation.label_mature(con, labeled_at=labeled_at)
    common = {row[0] for row in con.execute(
        "SELECT DISTINCT decision_id FROM agent_evaluation_labels_v2 WHERE label_basis='common_entry'"
    ).fetchall()}
    expected = {
        'nightly_opportunity_tool_v1': set(),
        'hourly_market_watch_v5': {ids[0], ids[3]},
        'four_hour_opportunity_review_v5': set(ids[:3]),
        'p15-scoring-v1': set(ids[:4]),
    }[unavailable]
    assert common == expected
    # P15 deliberately labels candidates even when the model decision was unavailable.
    assert con.execute(
        "SELECT COUNT(*) FROM agent_evaluation_labels_v2 WHERE decision_id=?",
        [ids[4]],
    ).fetchone() == (4,)
    retained = _label_tables(con)
    agent_evaluation.label_mature(con, labeled_at=labeled_at + timedelta(days=1))
    assert _label_tables(con) == retained


def test_terminal_label_newly_mature_horizons_and_missing_entry_grace(con, monkeypatch):
    _, days, labeled_at = _terminal_label_store(con, missing_entry=True)
    # Receipt cutoffs expose four captured sessions: H1 has its three grace sessions;
    # H5 is still immature. A subsequent call must revisit only missing horizons.
    con.execute('UPDATE prices SET fetched_at=? WHERE date>?',
                [labeled_at.replace(tzinfo=None), days[3]])
    early = datetime(2026, 10, 7, tzinfo=timezone.utc)
    # Three available sessions leave only two sessions after H1: still in grace.
    con.execute('UPDATE prices SET fetched_at=? WHERE date=?',
                [early.replace(tzinfo=None), days[3]])
    before_grace = early - timedelta(days=1)
    assert agent_evaluation.label_mature(con, labeled_at=before_grace)['v2_inserted'] == 0
    result = agent_evaluation.label_mature(con, labeled_at=early)
    assert result['v2_inserted'] == 5
    h1 = [row for row in _label_tables(con)['agent_evaluation_labels_v2'] if row[3] == 1]
    assert all(row[4] == 'missing_entry_last_available_close' for row in h1)
    original = agent_evaluation._label_outcome_when_ready
    calls = []

    def outcome(*args, **kwargs):
        calls.append(len(args[2]))
        return original(*args, **kwargs)

    monkeypatch.setattr(agent_evaluation, '_label_outcome_when_ready', outcome)
    result = agent_evaluation.label_mature(con, labeled_at=labeled_at)
    assert result['v2_inserted'] == 15
    assert 1 not in calls and set(calls) == {5, 10, 20}
    assert [row for row in _label_tables(con)['agent_evaluation_labels_v2'] if row[3] == 1] == h1
